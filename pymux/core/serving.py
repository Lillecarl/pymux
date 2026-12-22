"""
How clients reach a server: the socket it listens on, the listener an
upgrade hands over, and the two ways a server runs, on its own or with
one terminal in the same process.
"""

from __future__ import annotations

import contextvars
import errno
import gc
import os
import signal
import socket
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

import anyio
from libpymux.protocol import LABEL
from tether.rpc import Calls
from tether.session import AnyChannel, Channel, Session, SessionLost, SessionServer

from .. import introspect
from ..client.memory import MemoryClient
from ..connection.log_asks import answer_log
from ..connection.server import ServerConnection
from ..log import logger
from ..mirror.plugin_messages import plugin_answerer
from ..mirror.tunnel import TUNNEL_LABEL, serve_tunnel
from ..pipes import bind_and_listen_on_socket
from ..pipes.calls import Caller, Method
from ..pipes.channel import ChannelConnection
from ..pipes.memory import connect_in_memory

if TYPE_CHECKING:
    from prompt_toolkit.output import ColorDepth
    from tether.rpc import Handler

    from ..pipes.base import PipeConnection
    from ..pipes.posix import PosixSocketListener
    from .main import Pymux

__all__ = ["DELIVER_SECONDS", "Serving"]

#: How long a server that stops, or execs, waits for its clients to read
#: what it sent them last: the exit packet, the notice of a restart.
DELIVER_SECONDS = 2.0


@contextmanager
def freeze_what_started() -> Iterator[None]:
    """
    Keep the heap the server started with out of every later scan, while it serves.

    A full collection scans every tracked object. On dynhetz the live
    server tracked 216 000 after an upgrade, and each full collection
    held the loop for up to 66 ms: four frames at 60 Hz. What exists
    once the modules are imported and a snapshot is loaded mostly lives
    as long as the server. A frozen object that dies is still freed by
    its reference count; only a cycle among frozen ones stays.

    The way out thaws and collects. A frozen cycle is otherwise
    finalized in interpreter teardown, where an import fails and a
    `__del__` prints on the terminal a detach leaves: every
    `check_detach_ends_client` run did. Lillecarl/pyterm#1016.
    """
    gc.collect()
    gc.freeze()
    logger.info("Froze %d objects out of the cycle collector.", gc.get_freeze_count())
    try:
        yield
    finally:
        gc.unfreeze()
        gc.collect()


def _listens(sock: socket.socket) -> bool:
    """
    Whether a stream socket listens.

    Linux says so through `SO_ACCEPTCONN`; macOS has no such option for
    a unix socket. There a `listen` answers instead: it changes nothing
    on a socket that listens already, and fails on a connected one.
    """
    try:
        return bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
    except OSError as error:
        if error.errno != errno.ENOPROTOOPT:
            raise
    try:
        sock.listen()
    except OSError:
        return False
    return True


class Serving:
    "Listens for clients and runs the server until it stops."

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux
        #: The sessions clients dialed on the socket, while it is served.
        self.sessions: SessionServer | None = None
        self._serving: anyio.CancelScope | None = None

    def serve_listener(self, handover: bytes | None = None) -> None:
        """
        Take clients on `listener`, in the server's task group. With
        `handover`, from the server before an upgrade (`hand_over`), its
        clients' sessions go on here.
        """
        if self.pymux.tasks is None or self.pymux.listener is None:
            raise RuntimeError("A listener is served inside `Pymux.running`, once there is one.")
        from ..pipes.posix import BACKLOG

        # Again, in the process that serves: the kernel names the last
        # process to call `listen()` as each client's peer (SO_PEERCRED),
        # and the one that bound the socket forked this server and left
        # (`daemonize`). A suite's fair timeouts watch that peer.
        # Lillecarl/pyterm#1147.
        self.pymux.listener.socket.listen(BACKLOG)
        self.pymux.tasks.start_soon(self._serve_sessions, self.pymux.listener, handover)

    async def _serve_sessions(self, listener: PosixSocketListener, handover: bytes | None) -> None:
        "Serve each session a client dials on `listener`. Lillecarl/pyterm#1135."
        with anyio.CancelScope() as self._serving:
            await self._serve(listener, handover)

    async def _serve(self, listener: PosixSocketListener, handover: bytes | None) -> None:
        async with SessionServer.running(handover=handover) as server, anyio.create_task_group() as tasks:
            self.sessions = server
            try:
                for session in [session for session in server.sessions.values() if session.accepted]:
                    for channel in list(session.channels.values()):
                        if channel.accepted:
                            tasks.start_soon(_end_handed_over, channel)
                    tasks.start_soon(self._accept_channels, session, True)
                if server.sessions:
                    logger.info("Serving %d sessions on from the server before.", len(server.sessions))
                tasks.start_soon(server.serve_all, listener)
                while True:
                    tasks.start_soon(self._accept_channels, await server.accept())
            finally:
                # `take_back` may have started the next one already.
                if self.sessions is server:
                    self.sessions = None

    def freeze(self) -> bytes | None:
        "What `hand_over` would give now, changing nothing: for the new build's check to read."
        return None if self.sessions is None else self.sessions.freeze()

    async def announce_handover(self) -> None:
        """
        Ask each client and peer to wait for the next build past its
        linger (`SessionServer.announce_handover`), for at most
        `DELIVER_SECONDS`. A new build can take long to start, on a cold
        store or a loaded machine. Lillecarl/pyterm#1140.
        """
        if self.sessions is None:
            return
        with anyio.move_on_after(DELIVER_SECONDS):
            await self.sessions.announce_handover()

    def hand_over(self) -> bytes | None:
        """
        End every session here, and say what the next server needs to
        serve them on: give it to `serve_listener`. **No `await` may
        follow before the exec**: a message sent after this is lost.
        """
        return None if self.sessions is None else self.sessions.hand_over()

    def take_back(self, handover: bytes | None) -> None:
        "Serve again the sessions `hand_over` gave up, when the exec they were for failed."
        if self._serving is not None:
            self._serving.cancel()
        self.serve_listener(handover)

    async def _accept_channels(self, session: Session, handed_over: bool = False) -> None:
        """
        Each channel labelled `LABEL` is one client, and each labelled
        `TUNNEL_LABEL` one tunnel; anything else is no channel of ours.
        The session's calls are answered meanwhile.
        """
        with suppress(SessionLost, anyio.EndOfStream):
            async with Calls.running(session, self._answers(session)) as calls:
                while True:
                    channel = await session.accept()
                    if channel.label == TUNNEL_LABEL and type(channel) is Channel and self.pymux.tasks is not None:
                        self.pymux.tasks.start_soon(serve_tunnel, self.pymux, channel)
                        continue
                    if channel.label != LABEL or type(channel) is not Channel:
                        channel.close()
                        continue
                    if handed_over:
                        logger.info("A client connects again on its session %s from the server before.", session.ident)
                        handed_over = False
                    self.accept_connection(ChannelConnection(channel, Caller(calls)))

    def _answers(self, session: Session) -> dict[str, Handler]:
        "The calls a peer link on `session` makes of this server, which answers them as the link's owner."
        return {
            Method.PLUGIN: plugin_answerer(self.pymux, lambda: self._host_on(session), dialled=False),
            Method.LOG: answer_log,
        }

    def _host_on(self, session: Session) -> str | None:
        "The host the peer link on `session` names, or None when no link is on it."
        for link in self.pymux.peer_links():
            pipe = link.connection.pipe_connection
            if isinstance(pipe, ChannelConnection) and pipe.channel.session is session:
                return link.host
        return None

    async def deliver(self) -> None:
        """
        Until each client read what it was sent, for at most
        `DELIVER_SECONDS`. A send ends once the session holds the
        message, and a process that exits or execs drops what it holds.
        """
        server = self.sessions
        if server is None:
            return
        with anyio.move_on_after(DELIVER_SECONDS):
            async with anyio.create_task_group() as tasks:
                for session in list(server.sessions.values()):
                    for channel in list(session.channels.values()):
                        tasks.start_soon(_delivered, channel)

    def serve_connection(self, connection: ServerConnection) -> None:
        """
        Put a connection's own read loop in the server's task group.

        A `ServerConnection` is built in a sync callback -- the accept
        of a socket, or the harness -- and everything it then does is
        async. This is the one line between the two.
        """
        if self.pymux.tasks is None:
            raise RuntimeError("A connection was made outside `Pymux.running`, so nothing would read it.")
        self.pymux.tasks.start_soon(connection.serve)

    def listen_on_socket(self, socket_name: str | None = None) -> str:
        """
        Bind the socket that clients connect to, and say its name.

        **The clients are taken later.** The bind has to happen before
        `daemonize` forks, because the name is what the client that
        started this server connects to, and the accepting needs the
        loop that the child starts. `running()` runs the listener.
        """
        self.pymux.listener = bind_and_listen_on_socket(socket_name)
        self.pymux.socket_name = self.pymux.listener.socket_name

        # Set session_name according to socket name.
        #        if '.' in self.socket_name:
        #            self.session_name = self.socket_name.rpartition('.')[-1]

        # `bind_and_listen_on_socket` already said it. Two lines were
        # half the log of a server that started well.
        return self.pymux.socket_name

    def adopt_listener(self, fd: int) -> None:
        """
        Serve the listening socket the server before an upgrade bound.

        `socket_name` is the snapshot's, and the fd has to be listening
        on that name: a number is only what the old server wrote down.
        Binding again is no answer, because this process still listens
        there. Lillecarl/pyterm#410.
        """
        from ..pipes.posix import BACKLOG, PosixSocketListener

        sock = socket.socket(fileno=fd)
        if sock.family != socket.AF_UNIX or not _listens(sock):
            sock.detach()
            raise OSError(errno.ENOTSOCK, "fd %d is not a listening unix socket" % fd)
        socket_name = self.pymux.socket_name
        if socket_name is None or sock.getsockname() != socket_name:
            sock.detach()
            raise OSError(errno.EADDRNOTAVAIL, "fd %d does not listen on %r" % (fd, socket_name))
        # The backlog is the socket's, and a server bound by an older
        # build carries that build's number across every exec.
        sock.listen(BACKLOG)
        self.pymux.listener = PosixSocketListener(socket_name, sock)

    def accept_connection(self, pipe_connection: PipeConnection) -> None:
        # We have to create a new `context`, because this will be the scope for
        # a new prompt_toolkit.Application to become active.
        #
        # **A client that arrives here may not always attach.** An
        # integrated server draws on the terminal it runs in, and
        # this socket is for commands. The question is asked at the
        # moment a client arrives, because the route is chosen after
        # the bind. Lillecarl/pyterm#161.
        may_attach = not self.pymux._serves_one_terminal
        context = contextvars.copy_context()
        connection = context.run(lambda: ServerConnection(self.pymux, pipe_connection, may_attach=may_attach))

        self.pymux.connections.append(connection)

    def run_server(self, first: Callable[[], Awaitable[None]] | None = None):
        """
        Serve on the socket until the server stops.

        `first` runs first inside `running()`: an upgrade's new build
        loads its snapshot there (`pymux.core.upgrade.resume`), and a
        detached start opens its first window there. An exception from it
        ends the server with a crash report, as any other does.
        """

        # Ignore keyboard. (When people run "pymux server" and press Ctrl-C.)
        # Pymux has to be terminated by termining all the processes running in
        # its panes.
        def handle_sigint(*a: object) -> None:
            print("Ignoring keyboard interrupt.")

        signal.signal(signal.SIGINT, handle_sigint)

        self.pymux.server_starts()

        async def serve() -> None:
            try:
                # This server forks its programs, and an upgrade execs in
                # place to keep them. Lillecarl/pyterm#738.
                async with self.pymux.running():
                    if first is not None:
                        await first()
                    with freeze_what_started():
                        await self.pymux.done.wait()
            finally:
                # `stop()` is what set `done`, so this is usually a
                # second call that finds nothing. It is here for the
                # way out that nobody asked for: a pane that still runs
                # holds a `waitpid` in the executor, and the loop waits
                # for that thread when it closes.
                self.pymux.stop()

        # Run eventloop.
        started = time.monotonic()
        try:
            anyio.run(serve)
            # A log that ends without this line, a crash or "Ended by"
            # ended with SIGKILL or with no Python left to say it.
            # Lillecarl/pyterm#1002.
            logger.info("The server stopped after %.1f s.", time.monotonic() - started)
        except BaseException as error:
            # A daemon's stderr is /dev/null, so a crash that is not
            # written down is a crash nobody can read. The report goes
            # beside the log, and the log's last line names it.
            # Lillecarl/pyterm#738.
            report = introspect.write_crash_report(error, started)
            logger.critical("Pymux crashed: %r. The report is %s.", error, report, exc_info=error)
            raise

        finally:
            # Clean up socket.
            self._remove_socket()

    def _remove_socket(self) -> None:
        "Take away the socket file of this server, if it bound one."
        if self.pymux.listener is not None:
            self.pymux.listener.close()
        if not self.pymux.socket_name:
            return
        with suppress(OSError):
            os.remove(self.pymux.socket_name)

    def run_integrated(
        self,
        color_depth: ColorDepth | None,
        detach_other_clients: bool = False,
        chosen_name: str | None = None,
        hang_up_others: bool = False,
        read_only: bool = False,
    ):
        """
        Run the server and one client in this process.

        The client reaches the server through a pair of queues, not
        through a socket, so it reaches the server that this call
        started and nothing else. Both halves of the protocol run, so
        this route proves what the socket route proves.

        A socket is bound as well when one was asked for. Nothing of
        the user interface reads it. It is there so that
        `pymux -S <socket> <command>` and libpymux reach this server.

        **A client cannot attach over that socket.** This server draws
        on the terminal it runs in, and a second terminal would hold
        half a session that the first one ends: `ctrl+b d` here takes
        the process with it. So `start-gui` on that socket is answered
        with `server.CANNOT_ATTACH` and the connection closes, and
        commands are what the socket serves. Lillecarl/pyterm#161.

        The call returns when the server closes the connection: the
        last pane exited, somebody ran `kill-server`, or the client
        detached. The process ends with it, because both halves are in
        it.
        """
        self.pymux._serves_one_terminal = True
        self.pymux.server_starts()

        #: The client, kept so that the hangup of `attach -x` can be
        #: sent after the loop has gone. Lillecarl/pyterm#349.
        attached: list[MemoryClient] = []

        async def run() -> None:
            try:
                async with self.pymux.running():
                    with freeze_what_started():
                        await self._serve_one_terminal(
                            attached, color_depth, detach_other_clients, chosen_name, hang_up_others, read_only
                        )
            finally:
                # The client has gone, and the server is in this
                # process, so nothing is left for the session to live
                # on. `ctrl+b d` means quit here, and that is the one
                # honest reading.
                #
                # It is also what lets the process exit at all, and
                # **it has to happen inside the loop**: a pane that is
                # still running holds a `waitpid` in the executor of
                # the loop, and `anyio.run` waits for the executor
                # threads on its way out. Without this the client put
                # the terminal back and the person was left looking at
                # their shell with no prompt. Lillecarl/pyterm#111, and
                # the place it is written is Lillecarl/pyterm#89.
                self.pymux.stop()

        try:
            anyio.run(run)
        finally:
            self._remove_socket()
            # After the loop, so the terminal is back before the
            # process that started this one hears about it.
            for client in attached:
                client.hang_up_the_parent()

    async def _serve_one_terminal(
        self,
        attached: list[MemoryClient],
        color_depth: ColorDepth | None,
        detach_other_clients: bool,
        chosen_name: str | None,
        hang_up_others: bool,
        read_only: bool,
    ) -> None:
        "The integrated route's one client, over a pair of queues, until it leaves."
        server_end, client_end = connect_in_memory()

        # A context of its own, the same as for a client that arrives
        # over the socket. A `prompt_toolkit.Application` becomes
        # active in it.
        context = contextvars.copy_context()
        connection = context.run(lambda: ServerConnection(self.pymux, server_end))
        self.pymux.connections.append(connection)

        client = MemoryClient(client_end)
        # One process reads the file twice: as the server, for
        # everything, and as the client, for the lines that are about
        # this terminal. Lillecarl/pyterm#225.
        client.config_files = self.pymux.source_files
        client.chosen_name = chosen_name
        client.hang_up_others = hang_up_others
        # `-r` here is a watcher of a session nobody else can reach,
        # which is a thin thing to want; it is passed on all the same,
        # because the flag means the same wherever it is written and
        # `ctrl+b d` is still the way out. Lillecarl/pyterm#469.
        client.read_only = read_only
        attached.append(client)
        await client.attach(
            detach_other_clients=detach_other_clients,
            color_depth=color_depth,
        )


async def _end_handed_over(channel: AnyChannel) -> None:
    """
    End a connection the server before an upgrade held. What it knew of
    the client went with it, so the client attaches again, on a new
    channel. Read to the client's end, for the session to let it go.
    """
    channel.close()
    with suppress(SessionLost, anyio.EndOfStream):
        while True:
            await channel.receive()


async def _delivered(channel: object) -> None:
    if isinstance(channel, Channel):
        with suppress(SessionLost):
            await channel.delivered()
