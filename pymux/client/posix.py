from __future__ import annotations

import contextlib
import os
import signal
import socket
import sys
import threading
import time
from select import select
from typing import TYPE_CHECKING, override

from libpymux.protocol import READ_SIZE, Message
from libpymux.sockets import servers_newest_first
from libpymux.wire import PacketReader
from prompt_toolkit.input.vt100 import raw_mode
from prompt_toolkit.output.vt100 import Vt100_Output

from .audio import AudioClient, sound_devices
from .reconnect import draw
from .terminal import DELETE_EVERY_IMAGE, TerminalClient

if TYPE_CHECKING:
    from types import FrameType

    from prompt_toolkit.output import ColorDepth

#: How often a client waiting for a restarted server tries the socket,
#: in seconds.
RETRY_EVERY = 0.1

#: How often the client looks whether a browser it started ended, in
#: seconds. Lillecarl/pyterm#655.
BROWSER_POLL = 1.0

__all__ = [
    "PosixClient",
    "list_clients",
]


class PosixClient(TerminalClient):
    """
    A client that reaches the server over a unix socket.

    The socket is what makes a client and a server two processes. See
    `pymux.client.memory` for the other route, where they are one.
    """

    #: One send at a time: the microphone sends from a thread of its own.
    _sending = threading.Lock()

    def __init__(self, socket_name: str) -> None:
        super().__init__()
        self.socket_name = socket_name

        # Connect to socket.
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.connect(socket_name)
        self.socket.setblocking(True)

        #: Sound, where this machine can play it. Lillecarl/pyterm#659.
        devices = sound_devices()
        self.audio = AudioClient(devices, self.send_packet) if devices is not None else None

    @override
    def attach(self, detach_other_clients: bool = False, color_depth: ColorDepth | None = None) -> None:
        """
        Attach client user interface.
        """

        def winch_handler(signum: int, frame: FrameType | None) -> None:
            self._send_size()

        # Before `start-gui`, which carries the size: SIGWINCH is ignored
        # until a handler takes it, so a resize between the two was lost
        # for good, and the pane kept the old size. Lillecarl/pyterm#613.
        signal.signal(signal.SIGWINCH, winch_handler)

        with raw_mode(sys.stdin.fileno()):
            # Inside raw mode: `start-gui` asks the terminal what it
            # does, and in cooked mode the driver echoes the answers onto
            # the screen the person goes back to. Lillecarl/pyterm#1098.
            self._start_gui(detach_other_clients, color_depth)
            reader = PacketReader()

            stdin_fd = sys.stdin.fileno()

            try:
                while True:
                    socket_fd = self.socket.fileno()
                    # A browser that ends says nothing on either fd, so
                    # the loop looks once a second while one runs.
                    readers = [socket_fd] if self.input_held else [stdin_fd, socket_fd]
                    r, _, _ = select(readers, (), (), BROWSER_POLL if self.browsers.held else None)
                    self.browsers.reap()

                    if socket_fd in r:
                        # Received packet from server.
                        try:
                            data = self.socket.recv(READ_SIZE)
                        except OSError:
                            # Connection lost. (E.g. the server process
                            # died.) Same as end of file.
                            data = b""

                        if data == b"":
                            # End of file. A server that said it is
                            # restarting is waited for; any other is
                            # gone, and the way out through the
                            # `finally` puts the terminal back -- once,
                            # whatever ended the loop. Lillecarl/pyterm#406.
                            if self.restart_wait is not None and self._wait_for_the_next_server(stdin_fd):
                                reader = PacketReader()
                                if self.audio is not None:
                                    self.audio.close()
                                self._start_gui(detach_other_clients, color_depth)
                                continue
                            return
                        for packet in reader.feed(data):
                            self._process(packet)

                    elif stdin_fd in r:
                        # Got user input. An ended stdin is the
                        # person's input side going away, and the
                        # client leaves on it, the same way an ended
                        # socket above ends the loop: `select` reports
                        # an ended fd ready forever, and left alone the
                        # loop spun at full CPU on empty reads.
                        # Lillecarl/pyterm#421.
                        if not self._process_stdin():
                            return

            finally:
                signal.signal(signal.SIGWINCH, signal.SIG_IGN)
                if self.audio is not None:
                    self.audio.close()
                self.browsers.stop_all()
                self._leave_the_terminal()

    def _wait_for_the_next_server(self, stdin_fd: int) -> bool:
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
        # The old socket stays open until a new one replaces it: a
        # resize sends on it meanwhile, and a send to a closed peer is
        # a broken pipe `send_packet` ignores, where a closed socket
        # raises.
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

        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            attempt = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                attempt.connect(self.socket_name)
            except OSError:
                attempt.close()
            else:
                attempt.setblocking(True)
                self.socket.close()
                self.socket = attempt
                return True

            if select([stdin_fd], [], [], RETRY_EVERY)[0]:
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
        """
        with self._sending:
            frame = self._encode(data)

            # Be sure that our socket is blocking, otherwise, the send() call could
            # raise `BlockingIOError` if the buffer is full.
            self.socket.setblocking(True)

            # All of it: half a msgpack frame is not a packet the server can
            # skip, the way a cut JSON one was.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.socket.sendall(frame)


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
