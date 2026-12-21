from __future__ import annotations

import contextlib
import errno
import fcntl
import getpass
import os
import socket
import stat
from contextlib import AbstractAsyncContextManager
from typing import Final

import anyio
import anyio.abc
from libpymux.sockets import nobody_answers, socket_directory
from tether.mux import Mux, Side

from ..log import logger

__all__ = [
    "PosixSocketListener",
    "bind_and_listen_on_posix_socket",
]


#: The clients that may wait to be taken. tmux's number.
#:
#: **An upgrade takes no client for about a second**, from the pause to
#: the new image's first accept, and every client comes back in that
#: second. At 0 the kernel queued one: the rest were refused, and an
#: SSH client heard "open failed" and left. Lillecarl/pyterm#752.
BACKLOG = 128

#: What `accept` raises when this process or the system has no
#: descriptor to give the client.
OUT_OF_DESCRIPTORS: Final = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})

#: How long to wait before taking clients again, out of descriptors.
ACCEPT_RETRY_SECONDS: Final = 0.5


def open_descriptors() -> int:
    "How many descriptors this process holds, or -1 where that cannot be read."
    for directory in ("/proc/self/fd", "/dev/fd"):
        with contextlib.suppress(OSError):
            return len(os.listdir(directory))
    return -1


def bind_and_listen_on_posix_socket(socket_name: str | None) -> PosixSocketListener:
    """
    Bind a unix socket, and answer with the listener that serves it.

    **The bind and the accepting are two steps, and they happen in two
    places.** A server binds before `daemonize` forks, because the name
    is what the client that started it connects to; it accepts in the
    task group of `Pymux.running`, which exists only once the loop
    turns. Lillecarl/pyterm#89.
    """
    # Set umask for the socket file.
    #
    # **Put back even when the bind fails.** The umask belongs to the
    # process, so a bind that raised and left it would put every file
    # this process writes afterwards at 0027. A suite that expects a
    # directory it makes to be group readable is where that shows.
    old_umask = os.umask(int("0027", 8))
    try:
        socket_name, sock = _bind_posix_socket(socket_name)
    finally:
        _ = os.umask(old_umask)

    sock.listen(BACKLOG)

    logger.info("Listening on %r." % socket_name)
    return PosixSocketListener(socket_name, sock)


class PosixSocketListener:
    """
    A bound socket, as tether `Arrivals`: each client that connects is a
    carrier, HTTP/2 over its socket. Lillecarl/pyterm#1135.

    The listener owns the descriptor, because an upgrade carries it across
    `exec` (Lillecarl/pyterm#410).
    """

    def __init__(self, socket_name: str, sock: socket.socket) -> None:
        self.socket_name = socket_name
        self.socket = sock
        #: Set while clients are taken. `pause` leaves them waiting in the
        #: backlog, for whoever takes clients on this socket next.
        self._taking = anyio.Event()
        self._taking.set()

    def pause(self) -> None:
        "Take no client until `resume`. An upgrade's new server takes them instead."
        self._taking = anyio.Event()

    def resume(self) -> None:
        self._taking.set()

    async def accept(self) -> AbstractAsyncContextManager[Mux]:
        "The next client, as a carrier. `BrokenResourceError` once `close` stopped the listening."
        while True:
            await self._taking.wait()
            try:
                await anyio.wait_readable(self.socket)
            except anyio.ClosedResourceError, OSError:
                raise anyio.BrokenResourceError("the listener closed") from None
            if not self._taking.is_set():
                continue  # paused while it waited: the client is not this server's
            try:
                connection, _client_address = self.socket.accept()
            except BlockingIOError, InterruptedError, ConnectionAbortedError:
                continue  # the client went before it was taken
            except OSError as error:
                if error.errno not in OUT_OF_DESCRIPTORS:
                    raise anyio.BrokenResourceError("the listener closed") from None
                # One client refused, not the server ended: raised from
                # here, this error ends every pane. Nothing says when a
                # descriptor is free again, so this waits a moment.
                logger.error("Could not take a client: %s, with %d open.", error, open_descriptors())
                await anyio.sleep(ACCEPT_RETRY_SECONDS)
                continue
            try:
                stream = await anyio.abc.UNIXSocketStream.from_socket(connection)
            except ValueError:
                # macOS: a client that hung up before this took it fails
                # `getpeername` with ENOTCONN, which anyio raises as
                # ValueError. Raised from here it ended the server, panes
                # and all, at the first such probe. Lillecarl/pyterm#1125.
                connection.close()
                continue
            return Mux.over(stream, Side.LISTENER)

    def close(self) -> None:
        """
        Stop taking clients. A client that connects after this is
        refused at once: a restart closes the listening first, so a
        waiting client never reaches the server that is going.
        Lillecarl/pyterm#411.
        """
        with contextlib.suppress(OSError, RuntimeError):
            # Wakes `accept` with `ClosedResourceError`. Outside the loop
            # there is no waiter to wake.
            anyio.notify_closing(self.socket)
        with contextlib.suppress(OSError):
            self.socket.close()


def _bind_or_take_over(sock: socket.socket, socket_name: str) -> None:
    """
    Bind the name, taking it from a server that has gone.

    **A killed server leaves its socket file behind**, and a bind on
    that name answers EADDRINUSE for as long as the file is there --
    for ever, because nothing takes it away. So `pymux -S <path>
    new-session` could not start a server on the path its own last
    server had used. tmux answers this by unlinking a socket that
    nobody is listening on, and this is that answer.

    **The lock is what makes the unlink safe.** Between the question
    "does anybody answer" and the bind, another process may start a
    server on the same name, and unlinking then would take the name
    away from a server that is alive. So the question is asked again
    under `<path>.lock`, and the lock is held until this socket is
    bound. tmux holds the same lock over the same two steps, and its
    comment says why it re-asks even when the lock was free.

    A name that something answers on stays where it is: the caller
    sees the EADDRINUSE it would have seen. So does a name that holds
    anything but a socket -- a file somebody else put there is not
    ours to delete. Lillecarl/pyterm#455.
    """
    try:
        sock.bind(socket_name)
        return
    except OSError as busy:
        if busy.errno != errno.EADDRINUSE:
            raise
        in_use = busy

    # **`O_NOFOLLOW`, because the lock file is a name beside the socket
    # and a name is something another account can get there first.**
    # `os.open` follows a symlink, so for `pymux -S /tmp/shared.sock`
    # somebody else could make `/tmp/shared.sock.lock` point at a file
    # of their choosing and pymux would flock that -- and hold a server
    # start for as long as it liked. Nothing is written and there is no
    # `O_TRUNC`, so no content was ever at risk; the lock was.
    #
    # It costs nothing honest: nobody symlinks their own lock file, and
    # a real one still opens. A symlink answers ELOOP, which the
    # explicit path reports and the room's loop reads as a name to step
    # past. The per-UID room is 0700 so only an explicitly named socket
    # in a directory somebody else can write is exposed at all, which
    # is the shape of Lillecarl/pyterm#407 again. Lillecarl/pyterm#457.
    lock = os.open(
        socket_name + ".lock",
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)

        if not nobody_answers(socket_name):
            raise in_use

        try:
            left_behind = os.lstat(socket_name)
        except FileNotFoundError:
            # Somebody took it away while this waited for the lock, so
            # there is nothing to take and the bind below has the name.
            pass
        else:
            if not stat.S_ISSOCK(left_behind.st_mode):
                raise in_use
            os.unlink(socket_name)
            logger.info("Took %r from a server that has gone.", socket_name)

        sock.bind(socket_name)
    finally:
        os.close(lock)


def _bind_posix_socket(socket_name: str | None = None):
    """
    Find a socket to listen on and return it.

    Returns (socket_name, sock_obj)
    """
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    if socket_name:
        # Absolute, always. The name this returns is the one the server
        # keeps, and it outlives the directory it was typed in: the bind
        # happens before `daemonize`, which does `os.chdir("/")`, so a
        # relative name means one thing here and another everywhere after.
        #
        # Two things went wrong with `pymux -S pymux.sock`. The server
        # could not take its own socket file away when it stopped --
        # `os.remove` looked for it under `/` and the `except OSError`
        # there swallowed the miss, so the file stayed. And a pane was
        # given `PYMUX=pymux.sock,%1`, so a program inside it could not
        # find the server it runs in unless it happened to share the
        # directory pymux was started from. tmux writes `TMUX` absolute
        # for that reason. Lillecarl/pyterm#324.
        socket_name = os.path.abspath(socket_name)
        _bind_or_take_over(s, socket_name)
        return socket_name, s
    room = socket_directory()
    i = 0
    while True:
        try:
            socket_name = "%s/pymux.sock.%s.%i" % (
                room,
                getpass.getuser(),
                i,
            )
            # **A dead name is taken and not stepped over.** A
            # killed server leaves its file behind and nothing ever
            # took one away, so the numbers only ever went up: a
            # person read a bigger one in `PYMUX` every time, and
            # after a hundred of them no server could start at all.
            # The explicit path has answered this since
            # Lillecarl/pyterm#455 and the room gets the same answer.
            # A name something answers on raises EADDRINUSE here,
            # which is the next index. Lillecarl/pyterm#456.
            _bind_or_take_over(s, socket_name)
            return socket_name, s
        except OSError:
            i += 1

            # When 100 times failed, cancel server
            if i == 100:
                logger.warning("100 times failed to listen on posix socket. Please clean up old sockets.")
                raise
