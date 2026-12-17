from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import sys
import threading
from typing import TYPE_CHECKING, override

import anyio
import anyio.abc
from libpymux.dialing import dialing_unix
from libpymux.protocol import Field, Message, Packet
from libpymux.sockets import servers_newest_first
from libpymux.wire import PacketReader
from prompt_toolkit.input.vt100 import raw_mode
from prompt_toolkit.output.vt100 import Vt100_Output

from .audio import AudioClient, sound_devices
from .reconnect import draw
from .sender import Sender
from .terminal import DELETE_EVERY_IMAGE, TerminalClient, keyboard_readable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from prompt_toolkit.output import ColorDepth

#: How often a client waiting for a restarted server tries the socket,
#: in seconds.
RETRY_EVERY = 0.1

__all__ = [
    "PosixClient",
    "list_clients",
]


class PosixClient(TerminalClient):
    """
    A client that reaches the server over a unix socket, on a pywire
    session (`libpymux.dialing`). Lillecarl/pyterm#1135.

    The socket is what makes a client and a server two processes. See
    `pymux.client.memory` for the other route, where they are one.
    """

    def __init__(self, socket_name: str, connected: socket.socket | None = None) -> None:
        super().__init__()
        self.socket_name = socket_name

        # Connected here, before any loop: `list_clients` reads the
        # `OSError` of a socket nobody listens on as "no server". The
        # session takes it as its first carrier. `connected` is one a
        # caller connected already.
        if connected is None:
            connected = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connected.connect(socket_name)
        self.socket: socket.socket | None = connected

        self._sender = Sender()
        #: The loop's thread and token, for a send from another thread.
        self._loop_thread: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        #: Sound, where this machine can play it. Lillecarl/pyterm#659.
        devices = sound_devices()
        self.audio = AudioClient(devices, self.send_packet) if devices is not None else None

    @override
    def attach(self, detach_other_clients: bool = False, color_depth: ColorDepth | None = None) -> None:
        anyio.run(self._attach, detach_other_clients, color_depth)

    async def _attach(self, detach_other_clients: bool, color_depth: ColorDepth | None) -> None:
        """
        Attach the user interface, and return when the server closes the
        socket or the person's input side ends.

        The same shape as `client/memory.py` and `client/ssh.py`: the
        socket and the keyboard are read through the loop.
        """

        self._loop_thread = threading.get_ident()
        self._loop = asyncio.get_running_loop()
        stdin_fd = sys.stdin.fileno()
        # Before `start-gui`, which carries the size: a resize between the
        # two was lost for good, and the pane kept the old size. The
        # receiver takes SIGWINCH from here on. Lillecarl/pyterm#613.
        with anyio.open_signal_receiver(signal.SIGWINCH) as resizes, raw_mode(stdin_fd):
            try:
                async with anyio.create_task_group() as tasks:
                    self.tasks = tasks
                    tasks.start_soon(self._follow_the_size, resizes)
                    while await self._attachment(tasks, stdin_fd, detach_other_clients, color_depth):
                        # A server that said it is restarting is waited
                        # for; any other is gone, and the way out through
                        # the `finally` puts the terminal back -- once,
                        # whatever ended the loop. Lillecarl/pyterm#406.
                        if self.restart_wait is None or not await self._wait_for_the_next_server(stdin_fd):
                            break
                        if self.audio is not None:
                            self.audio.close()
                    tasks.cancel_scope.cancel()
            finally:
                self.tasks = None
                self._loop = None
                if self.audio is not None:
                    self.audio.close()
                self.browsers.stop_all()
                self._leave_the_terminal()

    async def _follow_the_size(self, resizes: AsyncIterator[int]) -> None:
        async for _signal in resizes:
            self._send_size()

    async def _attachment(
        self,
        tasks: anyio.abc.TaskGroup,
        stdin_fd: int,
        detach_other_clients: bool,
        color_depth: ColorDepth | None,
    ) -> bool:
        """
        Serve one session until its connection ends, and say whether it
        did: False is the person's input side ending. The keyboard is
        read only here, so a person waiting for a restarted server types
        to nothing.
        """
        connected, self.socket = self.socket, None
        ended = False
        async with dialing_unix(self.socket_name, connected) as stream, anyio.create_task_group() as attachment:
            self._sender.open(stream)
            attachment.start_soon(self._sender.run)
            attachment.start_soon(self._read_keyboard, stdin_fd, attachment.cancel_scope)
            # Inside raw mode: `start-gui` asks the terminal what it does,
            # and in cooked mode the driver echoes the answers onto the
            # screen the person goes back to. Lillecarl/pyterm#1098.
            self._start_gui(detach_other_clients, color_depth)
            await self._read_server(stream, tasks)
            ended = True
            attachment.cancel_scope.cancel()
        return ended

    async def _read_server(self, stream: anyio.abc.ByteStream, tasks: anyio.abc.TaskGroup) -> None:
        "Handle the server's packets until the connection ends."
        reader = PacketReader()
        while True:
            try:
                data = await stream.receive()
            except anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError:
                # The server closed, or went. (E.g. the server process died.)
                return
            for packet in reader.feed(data):
                if packet[Field.CMD] == Packet.BROWSER:
                    # Held until the browser ends, which then says so.
                    tasks.start_soon(self.browsers.run, packet, None)
                    continue
                self._process(packet)

    async def _read_keyboard(self, stdin_fd: int, attachment: anyio.CancelScope) -> None:
        """
        Give the server what the person types. An ended stdin is the
        person's input side going away, and the attachment ends on it,
        the same way an ended socket does. Lillecarl/pyterm#421.
        """
        while True:
            await self.input_released()
            await keyboard_readable(stdin_fd)
            if not self._process_stdin():
                attachment.cancel()
                return

    async def _wait_for_the_next_server(self, stdin_fd: int) -> bool:
        """
        Connect to the server that follows a restart, on the same socket.

        Waits `restart_wait` seconds at most, and says so on the screen
        with a way out: q leaves. Returns whether a server answered.
        The modes and keyboard flags the old server pushed come off
        first; the new one pushes its own. Lillecarl/pyterm#411.
        """
        wait = self.restart_wait
        if wait is None:
            return False
        self.restart_wait = None
        self._restore_modes()
        self._pop_kitty_flags()
        # The old server's images, which the next server knows nothing
        # of and would draw its own over. Lillecarl/pyterm#401.
        if self.placed_images:
            os.write(sys.stdout.fileno(), DELETE_EVERY_IMAGE)
            self.placed_images = False

        output = Vt100_Output.from_pty(sys.stdout)
        size = output.get_size()
        draw(
            output,
            size.rows,
            size.columns,
            [
                self.restart_why,
                "Waiting up to %d seconds for it on %s." % (wait, self.socket_name),
                "",
                "Press q to leave.",
            ],
        )

        # Nothing says when a server takes the socket again, so the
        # connect is tried every `RETRY_EVERY` seconds.
        with anyio.move_on_after(wait):
            while True:
                attempt = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    attempt.connect(self.socket_name)
                except OSError:
                    attempt.close()
                else:
                    self.socket = attempt
                    return True

                with anyio.move_on_after(RETRY_EVERY):
                    await keyboard_readable(stdin_fd)
                    pressed = os.read(stdin_fd, 1024)
                    if not pressed or b"q" in pressed:
                        break

        self.exit_code = 1
        return False

    @override
    def send_packet(self, data: Message) -> None:
        """
        Send to server, and say nothing when the server has gone.

        **A server that refuses an attach writes the reason and closes.**
        `pymux.connection.attach.refuse_the_attach` awaits both writes first,
        so the reason is on its way; the client is still in its
        handshake at that moment, and its next packet meets a socket
        with no reader. Raising there loses the reason: the person reads
        "BrokenPipeError: [Errno 32] Broken pipe" where "that terminal
        is taken" belongs, and on a loaded machine the close wins that
        race. Lillecarl/pyterm#481.

        Nothing is lost by saying nothing here. The read loop is what
        learns that a connection ended, and it already treats an ended
        socket as the end of the attachment; what the server sent before
        it closed is in the buffer on this side, waiting to be read.

        **A send from another thread goes through the loop**: the
        microphone sends from a thread of its own, and the session is the
        loop's.
        """
        if threading.get_ident() != self._loop_thread:
            # Not `anyio.from_thread`, which waits for the loop: closing
            # the sound joins this thread from the loop, and the two would
            # wait on each other. A send the closing loop never runs is
            # dropped, as one to a server that went.
            loop = self._loop
            if loop is not None:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self.send_packet, data)
            return
        if self._sender.stream is not None:
            self._sender.send(self._encode(data))


def list_clients():
    """
    A client for every server that is running, the newest one first.

    A server that no longer answers is left out. `servers_newest_first`
    says why that order and not another, and it is where the room is
    read: this globbed the same two patterns for itself, and the two
    answers differed in the order and in whether they asked if a name
    was a socket at all. Lillecarl/pyterm#453.
    """
    for path in servers_newest_first():
        with contextlib.suppress(OSError):
            yield PosixClient(path)
