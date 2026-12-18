"""
A client that reaches a server on another machine, over SSH.

`pymux -S ssh://carl@dynhetz/tmp/pymux.sock.carl.0 attach` draws the
panes here and runs them there.

**The server gains nothing and knows nothing about this.** It keeps its
unix socket. openssh carries a unix socket over a channel of its own,
`direct-streamlocal@openssh.com`, and `asyncssh` opens one with
`conn.open_unix_connection(path)`. So the far side is a normal sshd and
the packets are the same packets. Lillecarl/pyterm#92.

**Why not `ssh host -t pymux attach`.** That starts a shell to start a
client to reach a socket on the far side, and the terminal in the
middle is openssh's. With the client opening the socket itself the pane
is drawn here, so everything this machine has stays reachable: its
clipboard, its files, and the keyboard that is really attached.

**One command runs on the other machine, and it only prints.** Which
socket to open when the address named none is the far side's own
knowledge: the room a server binds in, and which of them is newest,
is what `pymux attach` answers on that machine. So the client runs
`pymux find` there -- a command that prints a path and exits, not a
client that owns a terminal -- and opens the channel to the path it
was given. A discovery that lived here would drift from the one
that binds there, which is how the room changed and this client
kept looking in `/tmp`. Lillecarl/pyterm#407.

**It connects when it attaches, not when it is made.** The connection
has to live in the loop that reads it, and `create_client` is called
outside one.

This does not start a server. `ssh://` names a machine that is already
running one; spawning one is the other half of Lillecarl/pyterm#92.

**A link that drops is a pause and not the end.** The panes are on the
other machine, so this client shows a notice and opens the link again.
`client/relink.py` and `client/reconnect.py` hold that part.
Lillecarl/pyterm#258.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, override
from urllib.parse import urlparse

import anyio
import anyio.abc
from libpymux.agentic import caller_fields
from libpymux.dialing import ChannelStream, OpenLink, hosted
from libpymux.protocol import READ_SIZE, Field, Message, Packet
from libpymux.wire import MSGPACK, MSGPACK_ZSTD, PacketReader
from prompt_toolkit.input.vt100 import raw_mode
from tether.session import SessionLost, Settings

from .audio import AudioClient, sound_devices
from .command import NO_ANSWER
from .defaults import is_ssh_url as is_ssh_url
from .forwards import Forwards
from .reconnect import why
from .relink import COUNTDOWN_STEP, Relink, Restarting, TerminalWaiting, Wait
from .sender import Sender
from .ssh_requests import (
    browser_asked,
    forward_asked,
    forward_url_asked,
    open_asked,
    reap_forwards,
    report_forwards,
)
from .terminal import DELETE_EVERY_IMAGE, TerminalClient, keyboard_readable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from asyncssh import SSHClientConnection, SSHReader, SSHWriter
    from prompt_toolkit.output import ColorDepth

    #: An open link: the SSH connection, and the connection to the server over a session on it.
    type Link = tuple[SSHClientConnection, ChannelStream]

__all__ = [
    "SshClient",
    "SshTarget",
    "find_socket",
    "open_socket",
    "ssh_target",
]

#: How often to ask the far machine whether it is still there, in
#: seconds, and how many misses end the connection.
#:
#: **Without this a dropped link never ends.** TCP says nothing about a
#: link that stopped carrying: a NAT box that forgot the flow, a laptop
#: that slept, a network that changed. The read waits for ever, so the
#: notice never comes and there is nothing to retry. asyncssh sends
#: `keepalive@openssh.com`, which is what `ssh -o ServerAliveInterval`
#: sends. Lillecarl/pyterm#258.
#:
#: **The wait is four intervals, not three.** asyncssh counts up and
#: ends the connection when the count passes the maximum, so the
#: timers at 5, 10, 15 and 20 seconds make the fourth the one that
#: gives up. Twenty seconds of a frozen screen is the cost of a link
#: that went, and the keepalive costs one small packet per five
#: seconds of silence. openssh's own habit is fifteen, which is
#: chosen for a login session that may sit idle for hours, not for a
#: screen somebody is looking at. Lillecarl/pyterm#447.
KEEPALIVE_INTERVAL = 5
KEEPALIVE_MISSES = 3

#: How long a way out waits for a closed connection to finish closing.
#: asyncssh closes through loop callbacks, and one that ran after the
#: scope it belonged to completed a future whose waiter was gone.
#: Lillecarl/pyterm#589.
CLOSE_SECONDS = 2.0

#: What runs on the other machine when the address named no path. It
#: prints the socket a local `pymux attach` would take: the newest
#: server of that user, found by the same code that binds one. One
#: command, one line back.
FIND_COMMAND = "pymux find"

#: Where `ssh` looks for host keys when `~/.ssh/config` names no file.
#: asyncssh reads only the first, so a key pinned for the whole machine,
#: as nix-darwin and NixOS write `programs.ssh.knownHosts`, is not trusted.
OPENSSH_KNOWN_HOSTS = (
    "~/.ssh/known_hosts",
    "~/.ssh/known_hosts2",
    "/etc/ssh/ssh_known_hosts",
    "/etc/ssh/ssh_known_hosts2",
)


class SshTarget(NamedTuple):
    """
    A machine, and the path of a socket on it.

    `path` is `None` when the address named none. It is filled in after
    connecting, because finding it means asking the other machine.
    """

    host: str
    path: str | None
    username: str | None
    port: int | None


def default_socket(username: str) -> str:
    """
    Where the first server of a user listens.

    The guess that is left when `pymux find` gave nothing: no exec
    channel, or a pymux over there that predates it and answered
    with an error. A server with no name takes the lowest free
    number, so the first one is always `.0`, and most machines have
    exactly one. `find_socket` is what asks rather than
    guesses.
    """
    return "/tmp/pymux.sock.%s.0" % (username,)


def known_hosts_files(candidates: tuple[str, ...] = OPENSSH_KNOWN_HOSTS) -> list[str]:
    "The files of `candidates` that exist and can be read: asyncssh refuses a missing one."
    found = []
    for candidate in candidates:
        path = os.path.expanduser(candidate)
        if os.path.isfile(path) and os.access(path, os.R_OK):
            found.append(path)
    return found


async def with_openssh_known_hosts(host: str, asking: dict[str, Any]) -> dict[str, Any]:
    """
    `asking`, with the host keys `ssh` would read when neither the
    caller nor `~/.ssh/config` names any. asyncssh answers that case
    with an empty list, and a `UserKnownHostsFile none` with `None`.
    """
    import asyncssh

    if "known_hosts" in asking:
        return asking
    # `config=()` reads `~/.ssh/config`, as `asyncssh.connect` does; the
    # options' own default, `None`, reads no file.
    options = await asyncssh.SSHClientConnectionOptions.construct(host=host, **{"config": (), **asking})
    if options.known_hosts != []:
        return asking
    return {**asking, "known_hosts": known_hosts_files()}


def ssh_target(url: str) -> SshTarget:
    """
    Read `ssh://[user@]host[:port][/path/to/socket]`.

    With no path the socket is found after connecting, so the path is
    `None` here and `find_socket` fills it in.
    """
    parsed = urlparse(url)

    if parsed.scheme != "ssh":
        raise ValueError("%r is not an ssh:// address." % (url,))
    if not parsed.hostname:
        raise ValueError("%r names no machine." % (url,))

    path = parsed.path
    if not path or path == "/":
        path = None

    return SshTarget(
        host=parsed.hostname,
        path=path,
        username=parsed.username,
        port=parsed.port,
    )


async def open_socket(
    target: SshTarget, connect_with: dict[str, Any], connect_timeout: float | None = None
) -> tuple[SSHClientConnection, SSHReader[bytes], SSHWriter[bytes], str]:
    """
    Connect to `target` and open a channel to its pymux socket: the
    connection, the channel's two ends, and the path it opened.

    A client and a server that mirrors another's panes both reach a
    server this way. `connect_timeout` bounds the attempt, and only a
    reconnection passes one: `relink.CONNECT_TIMEOUT` says why.
    """
    import asyncssh

    # Only what the address actually said. asyncssh reads its own
    # defaults -- the agent, `~/.ssh`, `known_hosts`, and the
    # config -- for everything left out, which is what makes this
    # behave like `ssh` without configuring anything twice.
    #
    # The keepalive is the one exception, and it is deliberate: a
    # caller that can wait for its link to come back has to learn
    # that the link went, and `ServerAliveInterval` is off by
    # default. So this overrides that key of `~/.ssh/config`.
    asking = dict(connect_with)
    asking.setdefault("keepalive_interval", KEEPALIVE_INTERVAL)
    asking.setdefault("keepalive_count_max", KEEPALIVE_MISSES)
    # A bound, when the caller named one, for the reason
    # `CONNECT_TIMEOUT` gives. `setdefault`, so a person who named
    # one in the address or their `~/.ssh/config` keeps it.
    if connect_timeout is not None:
        asking.setdefault("connect_timeout", connect_timeout)
    if target.port is not None:
        asking.setdefault("port", target.port)
    if target.username is not None:
        asking.setdefault("username", target.username)
    asking = await with_openssh_known_hosts(target.host, asking)

    connection = await asyncssh.connect(target.host, **asking)
    try:
        path = target.path or await find_socket(connection)
        reader, writer = await connection.open_unix_connection(path)
    except Exception:
        connection.close()
        raise
    return connection, reader, writer, path


async def find_socket(connection: SSHClientConnection) -> str:
    """
    Which socket to open, when the address named none.

    **One command runs on the other machine, and it only prints.**
    `pymux find` answers with the socket a local attach would
    take, found by the same `servers_newest_first` that binds and
    attaches on that machine -- the room of Lillecarl/pyterm#407
    and the flat place before it, newest first. The client
    guesses no shape at all: a discovery that lived here would
    drift from the one that binds there, which is how the room
    changed and this client kept looking in `/tmp`.

    The channel to the socket is `direct-streamlocal@openssh.com`,
    which is sshd itself. So the far side needs a pymux server, an
    sshd, and a `pymux` on the PATH this session's login shell
    gives -- or a path named in the address.

    The user is the one that was really authenticated, which is
    better than a guess here: `~/.ssh/config` can name a different
    one, and asyncssh has already applied it.
    """
    username = connection.get_extra_info("username")

    try:
        result = await connection.run(FIND_COMMAND)
    except Exception:
        # No exec channel: some servers refuse sessions entirely.
        return default_socket(username)

    # `run` decodes as UTF-8 unless told otherwise.
    assert not isinstance(result.stdout, bytes)
    found = (result.stdout or "").splitlines()
    if result.exit_status == 0 and found:
        return found[0].strip()

    # `find` found nothing, or the pymux over there predates it
    # and answered with an error. The flat first server is the
    # guess that is left; naming the path in the address is the
    # answer that always works.
    return default_socket(username)


def _gone() -> tuple[type[Exception], ...]:
    "What a channel raises when its connection went away: a missed keepalive is `ConnectionLost`, no `OSError`."
    import asyncssh

    return (OSError, asyncssh.ConnectionLost)


class SshStream(anyio.abc.ByteStream):
    "One SSH channel to a unix socket. The connection it lives on is the caller's to close."

    def __init__(self, connection: SSHClientConnection, reader: SSHReader[bytes], writer: SSHWriter[bytes]) -> None:
        self.connection = connection
        self._reader = reader
        self._writer = writer

    async def receive(self, max_bytes: int = READ_SIZE) -> bytes:
        try:
            data = await self._reader.read(max_bytes)
        except _gone() as error:
            raise anyio.BrokenResourceError from error
        if not data:
            raise anyio.EndOfStream
        return data

    async def send(self, item: bytes) -> None:
        try:
            self._writer.write(item)
            await self._writer.drain()
        except _gone() as error:
            raise anyio.BrokenResourceError from error

    async def send_eof(self) -> None:
        with contextlib.suppress(OSError):
            self._writer.write_eof()

    async def aclose(self) -> None:
        self._writer.close()


def _why_the_link_went(broken: anyio.BrokenResourceError) -> BaseException:
    "The error under a lost session: what the redial raised, or the loss itself."
    lost = broken.__cause__
    if lost is None:
        return broken
    return lost.__cause__ or lost


def ssh_opener(
    connection: SSHClientConnection, path: str, first: tuple[SSHReader[bytes], SSHWriter[bytes]] | None = None
) -> OpenLink:
    """
    A channel to the socket at `path` on the far side of `connection`,
    once per carrier. `first` is a channel opened already.

    **A channel that does not open ends the session.** The far server
    keeps its listening socket across an upgrade, so a refusal means it is
    gone, or the connection is: a new connection, and a new session, is
    `Relink`'s to try.
    """
    opened: list[tuple[SSHReader[bytes], SSHWriter[bytes]]] = [] if first is None else [first]

    async def open_link() -> anyio.abc.ByteStream:
        if opened:
            reader, writer = opened.pop()
            return SshStream(connection, reader, writer)
        try:
            reader, writer = await connection.open_unix_connection(path)
        except Exception as error:
            if connection.is_closed():
                # The channel failed because the connection went: that is
                # the reason, and a lost connection may come back.
                import asyncssh

                raise SessionLost("the SSH connection went") from asyncssh.ConnectionLost(why(error))
            raise SessionLost("no channel to %s: %s" % (path, why(error))) from error
        return SshStream(connection, reader, writer)

    return open_link


class SshClient(TerminalClient):
    """
    The terminal side here, the server on another machine.

    Everything but the transport is `TerminalClient`'s, and the
    transport is one SSH channel carrying the same packets a unix
    socket carries.

    **The bodies are coroutines and the two entry points are not.**
    `run_pymux.py` calls `attach` and `run_command` from no loop at
    all, the way it does for a client on a socket. So each one starts a
    loop and runs the coroutine in it, and everything inside -- the
    connection, the reader, the writer and the tasks -- lives in that
    one loop.
    """

    #: This client can forward a port, because it holds the SSH
    #: connection that carries one. The server reads it from the
    #: `start-gui` packet, so that `forward-port` on a session nobody
    #: reaches over SSH says so rather than sending into the void.
    can_forward = True

    #: This link crosses a network, so the frames come compressed:
    #: zstd makes text 6.5x smaller. Lillecarl/pyterm#635.
    wire_formats = (MSGPACK_ZSTD, MSGPACK)

    def __init__(self, socket_name: str, **connect_with: Any) -> None:
        super().__init__()
        self.target = ssh_target(socket_name)
        #: What a test overrides: a key to use, and no `known_hosts`.
        #: Nothing here passes any, so a real run reads the agent, the
        #: keys in `~/.ssh` and `known_hosts`, the way `ssh` does.
        self.connect_with = connect_with
        #: The socket that was really opened, once it has been. It is
        #: the address's path, or the one the listing found.
        self.path = self.target.path
        self._sender = Sender()
        #: Where a link's session runs: the scope of `attach` or `run_command`.
        self._hosting: anyio.abc.TaskGroup | None = None
        #: The session of the last link: the next one replaces it, so the
        #: server lets go of this client's seat at once.
        self._last_session: str | None = None
        #: The session's: its linger is how long the server keeps the
        #: seat of a client whose link went and never came back.
        self.settings = Settings()
        #: What changed about the forwards when the link came back, for
        #: `_attached` to say once it has a client to say it to.
        #: Lillecarl/pyterm#444.
        self._forwards_moved = ""
        #: How many carriers the session had run over when the server said
        #: it restarts: a later one is the next server's.
        self._carriers_at_notice: int | None = None
        #: Set when that count is taken.
        self._notice_heard = anyio.Event()
        #: The link while it is gone. Lambdas, so a test that replaces
        #: `connect` is the one dialled. Lillecarl/pyterm#258.
        self.relink: Relink[Link] = Relink(
            TerminalWaiting(self),
            dial=lambda timeout: self.connect(timeout),
            abort=lambda link: link[0].abort(),
        )
        #: The ports this client was asked to forward. It outlives a
        #: connection on purpose: `connect` opens the wanted set again
        #: on the new one, so a link that dropped gives the tunnels
        #: back with the panes. Lillecarl/pyterm#438.
        self.forwards = Forwards()
        #: The loop that writes to the server, for sound from a thread.
        self._loop: asyncio.AbstractEventLoop | None = None
        #: Sound, where this machine can play it. Lillecarl/pyterm#659.
        devices = sound_devices()
        self.audio = AudioClient(devices, self._send_from_a_thread) if devices is not None else None

    # ------------------------------------------------------------------
    # The transport.

    @override
    def server_host(self) -> str:
        "The host this client dialed, and not a name the server gives itself."
        return self.target.host

    @override
    def send_packet(self, data: Message) -> None:
        "Send to the server. A link that went raises `BrokenPipeError`, which the tasks of an attachment read."
        if self._sent_as_sound(data):
            return
        if self._sender.stream is None:
            raise BrokenPipeError("This client is not connected.")
        if not self._sender.send(self._encode(data)):
            raise BrokenPipeError("The link to the server went.")

    async def connect(self, connect_timeout: float | None = None) -> Link:
        """
        Open the channel to the socket on the far side.

        Returns the connection, so that the caller closes it. It is a
        context manager, and asyncssh closes the channel with it.

        `connect_timeout` bounds the attempt, and only a reconnection
        passes one: `relink.CONNECT_TIMEOUT` says why.
        """
        connection, reader, writer, path = await open_socket(self.target, self.connect_with, connect_timeout)
        try:
            if self._hosting is None:
                raise RuntimeError("A link is opened inside `hosting`.")
            stream = await hosted(
                self._hosting, ssh_opener(connection, path, (reader, writer)), self.settings, self._last_session
            )
        except BaseException:
            connection.close()
            raise
        self.path = path
        self._last_session = stream.session.ident

        # The listeners of the previous connection died with it, so the
        # wanted set opens again on this one. It raises nothing: a port
        # that has since been taken is a line in `list-forwards`, not a
        # reason to keep the person off their panes.
        #
        # What moved is kept for `_attached` to report, because the
        # server has no client to hang a message on until `start-gui`
        # has been sent. Lillecarl/pyterm#444.
        self._forwards_moved = await self.forwards.reopen(connection)

        return connection, stream

    # ------------------------------------------------------------------
    # What a person runs.

    @override
    def run_command(self, command: str, pane_id: str | None = None) -> int:
        return anyio.run(self._run_command, command, pane_id)

    @asynccontextmanager
    async def hosting(self) -> AsyncIterator[None]:
        "A scope for the sessions of the links `connect` opens in the block."
        async with anyio.create_task_group() as hosting:
            self._hosting = hosting
            try:
                yield
            finally:
                self._hosting = None
                hosting.cancel_scope.cancel()

    async def _run_command(self, command: str, pane_id: str | None = None) -> int:
        """
        Ask the server to run this command, print what it says, and
        return the exit code. `client/posix.py` reads the same packets.

        **A command does not wait for a link to come back.** A person
        ran one thing and wants the answer or the reason. Only an
        attachment retries, because only an attachment has work on the
        other machine to go back to.
        """
        async with self.hosting():
            return await self._one_command(command, pane_id)

    async def _one_command(self, command: str, pane_id: str | None) -> int:
        connection, stream = await self.connect()

        try:
            await stream.send(
                self._encode(
                    {
                        Field.CMD: Packet.RUN_COMMAND,
                        Field.DATA: command,
                        Field.PANE_ID: pane_id,
                        # Resolved on this machine, where the agent's
                        # environment is: the far side only forwards it.
                        # `libpymux/agentic.py` holds the names.
                        **caller_fields(),
                    }
                )
            )

            exit_code = None
            try:
                async for packet in self._packets(stream):
                    if packet[Field.CMD] == Packet.OUT:
                        sys.stdout.write(packet[Field.DATA])
                        sys.stdout.flush()
                    elif packet[Field.CMD] == Packet.ERR:
                        sys.stderr.write(packet[Field.DATA])
                        sys.stderr.flush()
                    elif packet[Field.CMD] == Packet.EXIT:
                        exit_code = packet[Field.CODE]
            except Exception as error:
                # The link went before the answer arrived. Nothing here
                # knows whether the command ran, so the code has to say
                # that it does not.
                sys.stderr.write("pymux lost the server on %s: %s\n" % (self.target.host, why(error)))
                return 1
            if exit_code is None:
                sys.stderr.write(NO_ANSWER % ("%s:%s" % (self.target.host, self.target.path),))
                return 1
            return exit_code
        finally:
            with anyio.move_on_after(CLOSE_SECONDS, shield=True):
                await stream.aclose()
            connection.close()
            with anyio.move_on_after(CLOSE_SECONDS, shield=True):
                await connection.wait_closed()

    @override
    def attach(self, detach_other_clients: bool = False, color_depth: ColorDepth | None = None) -> None:
        anyio.run(self._attach, detach_other_clients, color_depth)

    async def _attach(self, detach_other_clients: bool = False, color_depth: ColorDepth | None = None) -> None:
        """
        Attach the user interface, and return when the person is done
        with it.

        **The first connection is not covered by the retries.** A
        person who has just typed the command is waiting for it and
        wants to read what went wrong, not a countdown. Everything
        after that one interrupts work that is already running, which
        is what makes it worth waiting for.
        """
        async with self.hosting():
            await self._attach_hosted(detach_other_clients, color_depth)

    async def _attach_hosted(self, detach_other_clients: bool, color_depth: ColorDepth | None) -> None:
        stdin_fd = sys.stdin.fileno()
        self._loop = asyncio.get_running_loop()
        link = await self.connect()
        cannot = None

        async def hold_one(link: Link) -> Exception | None:
            connection, first = link
            stream = first
            try:
                while True:
                    lost = await self._attached(connection, stream, stdin_fd, detach_other_clients, color_depth)
                    if self.restart_wait is not None:
                        # The server said it is restarting. The old
                        # server's images go: the next one knows none of
                        # them. Lillecarl/pyterm#411.
                        until = anyio.current_time() + self.restart_wait
                        self.restart_wait = None
                        if self.placed_images:
                            os.write(sys.stdout.fileno(), DELETE_EVERY_IMAGE)
                            self.placed_images = False
                        if lost is None:
                            kept = await self._next_on_the_session(stream, until)
                            if kept is Wait.LEAVE:
                                return None
                            if kept is not None:
                                stream = kept
                                self._forwards_moved = await self.forwards.reopen(connection)
                                continue
                        # The session ended: the next server knows it
                        # not. The next one takes over the socket, so this
                        # is a link to open again and not a detach.
                        lost = Restarting(self.restart_why, until)
                    if self.hang_up_asked:
                        # `attach -x` on another terminal told this client to
                        # leave. The link going while that packet was on its way
                        # is still the end of this attachment: coming back would
                        # be coming back uninvited. Lillecarl/pyterm#349.
                        return None
                    # None is the server closing the connection: a detach.
                    return lost
            finally:
                with anyio.move_on_after(CLOSE_SECONDS, shield=True):
                    await stream.aclose()
                    # The first stream holds the session: its close ends it.
                    await first.aclose()
                connection.close()
                with anyio.move_on_after(CLOSE_SECONDS, shield=True):
                    await connection.wait_closed()

        with raw_mode(stdin_fd):
            try:
                await self.relink.hold(link, hold_one)
            except Exception as error:
                cannot = error
            finally:
                self._leave_the_terminal()

        if cannot is not None:
            sys.stderr.write("pymux cannot reach the server on %s: %s\n" % (self.target.host, why(cannot)))
            self.exit_code = 1

    async def _attached(
        self,
        connection: SSHClientConnection,
        stream: ChannelStream,
        stdin_fd: int,
        detach_other_clients: bool,
        color_depth: ColorDepth | None,
    ) -> Exception | None:
        """
        Draw one attachment, until it ends.

        The failure that ended the link, or `None` when the server
        closed the connection. Those two are what a client has to tell
        apart: a server that closes says the person detached, or that
        it is gone, and neither comes back.

        The loop is the same shape as `client/memory.py`: the keyboard
        is read through the loop rather than through `select`, because
        the packets are awaited and one thread cannot do both.
        """
        lost = None
        self._carriers_at_notice = None

        async with anyio.create_task_group() as tasks:

            async def read_keyboard() -> None:
                """
                Give the server what the person types, until their
                input side is gone.

                An ended stdin is the end of this attachment: the
                person's terminal is what they see and type on, and
                with its input gone there is nothing left to serve.
                The attachment ends as a detach does, through the
                `finally` that restores the terminal. Lillecarl/pyterm#421.
                """
                while True:
                    await self.input_released()
                    await keyboard_readable(stdin_fd)
                    if not self._process_stdin():
                        tasks.cancel_scope.cancel()
                        return

            self.tasks = tasks
            self._sender.open(stream)
            tasks.start_soon(self._sender.run)
            tasks.start_soon(self._while_the_link_holds, read_keyboard)
            tasks.start_soon(self._while_the_link_holds, self._watch_signal)
            tasks.start_soon(self._while_the_link_holds, self._watch_size)
            tasks.start_soon(self._while_the_link_holds, reap_forwards, self)
            tasks.start_soon(self.accept_channels, stream.session)
            tasks.start_soon(self.answer_calls, stream.session)

            try:
                # Inside the try, because the link can go between the
                # connection and the first packet. A failure there is
                # the same failure, and it has to reach the retries
                # rather than leave the terminal on the other screen.
                self._start_gui(detach_other_clients, color_depth)
                # What the table holds after `connect` opened it
                # again. The server's copy is drawn from this, and it
                # has to arrive after `start-gui`, because until then
                # the connection has no client to hang it on.
                #
                # It carries a message only when something moved, so a
                # first attach and a reconnect that changed nothing are
                # both silent. Lillecarl/pyterm#444.
                report_forwards(self, self._forwards_moved)
                self._forwards_moved = ""

                # The carrier of a server that said it restarts going ends
                # the reading, as the connection's end does: the next
                # server ends it only once it serves.
                reading = anyio.CancelScope()
                self._notice_heard = anyio.Event()
                tasks.start_soon(self._until_the_old_server_goes, stream, reading)
                with reading:
                    await self._read(stream, connection, tasks)
            except Exception as error:
                lost = error
            finally:
                # The three readers above end with this scope.
                tasks.cancel_scope.cancel()
                self.tasks = None
                # Restore the keyboard mode of the outer terminal, also
                # when the loop ends through an exception.
                self.set_kitty_flags(0)
                self._restore_modes()
                self._sender.stream = None
                # The listeners are this table's own, so nothing else
                # closes them. Left open they would accept a browser
                # and then carry nothing, which is a worse answer than
                # a refused connection while the link is down. The
                # wanted set stays, and `connect` opens it again.
                self.forwards.close()
                # The program that drove them is on the other side of
                # the link that went.
                self.browsers.stop_all()
                if self.audio is not None:
                    self.audio.close()

        return lost

    async def _until_the_old_server_goes(self, stream: ChannelStream, reading: anyio.CancelScope) -> None:
        await self._notice_heard.wait()
        marker = self._carriers_at_notice
        if marker is None:
            return
        with contextlib.suppress(SessionLost):
            await stream.session.wait_for_carrier_end(marker)
        reading.cancel()

    async def _read(self, stream: ChannelStream, connection: SSHClientConnection, tasks: anyio.abc.TaskGroup) -> None:
        "Handle the server's packets until the connection ends."
        async for packet in self._packets(stream):
            if packet[Field.CMD] == Packet.FORWARD:
                # Opening one is a coroutine and `_process` is
                # not, so it goes to the scope that owns this
                # attachment rather than blocking the reader.
                tasks.start_soon(
                    self._while_the_link_holds,
                    forward_asked,
                    self,
                    connection,
                    packet,
                )
                continue

            if packet[Field.CMD] == Packet.OPEN and packet.get(Field.FORWARD):
                # A URL that names loopback, which is this
                # machine to the browser and the other machine
                # to the pane that printed it. The port has to
                # be here before the page is.
                # Lillecarl/pyterm#439.
                tasks.start_soon(
                    self._while_the_link_holds,
                    open_asked,
                    self,
                    connection,
                    packet,
                )
                continue

            if packet[Field.CMD] == Packet.FORWARD_URL:
                tasks.start_soon(self._while_the_link_holds, forward_url_asked, self, connection, packet)
                continue

            if packet[Field.CMD] == Packet.REPORT_FORWARDS:
                report_forwards(self)
                continue

            if packet[Field.CMD] == Packet.BROWSER:
                tasks.start_soon(self._while_the_link_holds, browser_asked, self, connection, packet)
                continue

            self._process(packet)
            if self.restart_wait is not None and self._carriers_at_notice is None:
                self._carriers_at_notice = stream.session.carriers
                self._notice_heard.set()

    async def _next_on_the_session(
        self, stream: ChannelStream, until: float
    ) -> ChannelStream | Literal[Wait.LEAVE] | None:
        """
        The next connection on the session a restarting server ended this
        one on, once the next server serves the session on: a carrier
        newer than the one the notice came on says so. None when the
        session is lost, or the next server takes longer than `until`;
        `Wait.LEAVE` when the person left. Lillecarl/pyterm#1135.
        """
        marker = self._carriers_at_notice
        if marker is None:
            return None
        # This side's end too, for the session to let the connection go.
        await stream.send_eof()
        waiting = self.relink.waiting
        waiting.show(self.restart_why, max(0.0, until - anyio.current_time()), None, True)
        kept: ChannelStream | Literal[Wait.LEAVE] | None = None
        try:
            with anyio.move_on_after(until - anyio.current_time()):
                async with anyio.create_task_group() as race:

                    async def leave_when_asked() -> None:
                        nonlocal kept
                        # A key but q is a person who wants a new link now.
                        while (answer := await waiting.wait(COUNTDOWN_STEP)) is Wait.ON:
                            pass
                        if answer is Wait.LEAVE:
                            kept = Wait.LEAVE
                        race.cancel_scope.cancel()

                    race.start_soon(leave_when_asked)
                    with contextlib.suppress(SessionLost, anyio.BrokenResourceError):
                        await stream.session.wait_for_carrier(marker + 1)
                        kept = await stream.beside()
                    race.cancel_scope.cancel()
        finally:
            waiting.done()
        return kept

    def _send_from_a_thread(self, packet: Message) -> None:
        """
        Send from the microphone's thread. asyncssh's writer belongs to
        the loop, so the write goes there; a link that went drops it.
        """
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._send_quietly, packet)

    def _send_quietly(self, packet: Message) -> None:
        with contextlib.suppress(BrokenPipeError):
            self.send_packet(packet)

    async def _while_the_link_holds(self, work: Callable[..., Awaitable[None]], *arguments: object) -> None:
        """
        Run one task of an attachment, and end it quietly when the link
        stops taking packets.

        All three of them write, and the link can go between any two
        writes. Without this the one that loses the race raises out of
        the task group, which is not a fault: the read loop has seen
        the same end and is about to cancel these anyway.
        """
        with contextlib.suppress(BrokenPipeError):
            await work(*arguments)

    async def _packets(self, stream: ChannelStream) -> AsyncIterator[Message]:
        """
        The packets of the server, one at a time.

        A packet ends at a zero byte and a read can hold any part of
        one, so the tail of a read is the head of the next packet.
        `client/posix.py` splits the same stream the same way.

        **A read that fails is not the end of the stream.** A session
        that ends raises `BrokenResourceError`, and the server's close is
        a clean end of the channel, and those two mean opposite things to
        a client that can reconnect. Lillecarl/pyterm#258.
        """
        packets = PacketReader()

        while True:
            try:
                data = await stream.receive()
            except anyio.EndOfStream:
                return
            except anyio.BrokenResourceError as broken:
                # What ended the session is what `Relink` judges: a
                # connection lost comes back, a refused key does not.
                raise _why_the_link_went(broken) from broken

            for packet in packets.feed(data):
                yield packet
