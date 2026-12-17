"""
What every client does with the terminal of the user.

A client has two sides. One side is the terminal: read the keys, write
the frames, ask what the terminal supports, put it back as it was. The
other side is the transport that carries the packets to the server.

This holds the first side. The transport is what a subclass adds: a
unix socket in `posix.py`, a pair of queues in `memory.py`. Both sides
speak the same packets, so a difference between the two routes is a
difference of the transport and nothing else.
"""

from __future__ import annotations

import base64
import contextlib
import os
import secrets
import select
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import anyio
import anyio.lowlevel
from libpymux.protocol import Field, Message, Mode, Packet
from libpymux.wire import MSGPACK, encode_json, encode_msgpack
from prompt_toolkit.input.posix_utils import PosixStdinReader
from prompt_toolkit.input.vt100 import cooked_mode, raw_mode
from prompt_toolkit.output.vt100 import Vt100_Output, _get_size
from pyte import escape
from pyte.keys.events import KeyboardFlag
from pyte.modes import PrivateMode
from pyte.sequences.csi import ask_mode, csi
from pyte.sequences.kitty_graphics import GRAPHICS_START, Action, Delete, GraphicsCommand, GraphicsKey, Quiet
from pyte.sequences.kitty_keyboard import ask_flags, pop_flags, push_flags, set_flags
from pywire.rpc import Calls
from pywire.session import Channel, LossyChannel, SessionLost

from pymux.audio import SOUND_LABEL, SOUND_OUTBOX
from pymux.config import client_options_in, find_configs
from pymux.files import ArrivingFiles, Whole
from pymux.graphics.graphics import CELL_SIZE_QUERY, RESTORE_CURSOR, SAVE_CURSOR, VERSION_QUERY
from pymux.graphics.graphics import QUERY_SEQUENCE as GRAPHICS_QUERY
from pymux.graphics.kitty_frames import Base64Carrier, Pictures, ShmCarrier, decoders, frame_commands, shm_probe
from pymux.notify.osc import PASSTHROUGH_VARIABLE, set_user_var
from pymux.style.colors import COLOR_QUERIES, TRUECOLOR_PROBE
from pymux.utils import nonblocking

from ..connection.client_io import DND_OFF, PASTE_EVENTS_OFF, PIXEL_MOUSE_OFF, REPORTS_OFF
from ..connection.log_asks import answer_log
from ..connection.packet_table import PacketTable
from ..connection.uploads import UPLOAD_LABEL
from ..pipes import base as pipes
from ..pipes.calls import Method
from ..pipes.channel import ChannelConnection
from ..pipes.lossy import LossyPipe
from .base import Client
from .browsers import Browsers
from .clipboard_image import clipboard_image, clipboard_image_now, pastes_an_image
from .downloads import save_whole
from .kitty_terminal import KittyTerminal
from .sending_files import SendingFiles
from .uploads import (
    LOCAL_CLIENT_OPTIONS,
)

if TYPE_CHECKING:
    from prompt_toolkit.output import ColorDepth
    from pywire.rpc import Handler
    from pywire.session import Session

    from pymux.graphics.kitty_frames import Rect

    from .audio import AudioClient

__all__ = [
    "TerminalClient",
    "keyboard_readable",
]


async def keyboard_readable(fd: int) -> None:
    """
    Until the person's input side has something to read, or has ended.

    **A file is always readable, and epoll refuses one.** `attach <
    /dev/null` gives the loop a descriptor it cannot watch, and the wait
    raised `PermissionError`: the client failed with code 1 where an
    ended stdin is a detach. `select` takes a file. Lillecarl/pyterm#421.
    """
    try:
        await anyio.wait_readable(fd)
    except PermissionError:
        await anyio.lowlevel.checkpoint()


#: Does the terminal hold a frame back until it is complete? A terminal
#: that does answers that it knows the mode; one that does not answers
#: that it does not, or nothing at all.
SYNCHRONIZED_OUTPUT_QUERY = ask_mode(PrivateMode.SYNCHRONIZED_OUTPUT).encode()

#: Every flag of the kitty keyboard protocol, which the detection asks
#: the terminal to take.
EVERY_KEYBOARD_FLAG = KeyboardFlag(sum(KeyboardFlag))

#: How often a client reads the size of its terminal, in seconds.
#: `Application.terminal_size_polling_interval` is the same number, and
#: for the same reason: it is short enough that a person who drags a
#: window does not wait for it, and one `ioctl` twice a second costs
#: nothing.
SIZE_INTERVAL = 0.5

#: What starts a kitty graphics command in a server's output.
KITTY_GRAPHICS = GRAPHICS_START

#: Take every image placement off the screen, quietly.
DELETE_EVERY_IMAGE = str(
    GraphicsCommand(
        {GraphicsKey.ACTION: Action.DELETE, GraphicsKey.DELETE: Delete.ALL_AND_FREE, GraphicsKey.QUIET: Quiet.NOTHING}
    )
).encode()

#: What a client shows while the next server starts, when the server
#: said no reason.
RESTARTING = "pymux is restarting."

#: The device attributes query, which closes the detection. The shared
#: memory probe goes in front of it, so its answer comes first.
DEVICE_ATTRIBUTES_QUERY = csi(escape.DA).encode()

#: What the client asks the outer terminal at attach time.
#:
#: The replies arrive as input and the server reads them: keyboard
#: flags, the kitty graphics protocol, the cell size, the terminal's
#: name and version, the colour depth, the two colours the terminal
#: draws with, and last the device attributes, which also say whether
#: sixel works. Every terminal answers the device attributes query, so
#: a feature that did not answer before it is not supported.
#:
#: The keyboard query asks for every flag first, so that the reply says
#: which ones the terminal took. A terminal that speaks a part of the
#: protocol only says so that way. The pop puts the terminal back as it
#: was.
DETECTION_QUERIES = (
    (push_flags(EVERY_KEYBOARD_FLAG) + ask_flags() + pop_flags()).encode()
    + SYNCHRONIZED_OUTPUT_QUERY
    + GRAPHICS_QUERY.encode("ascii")
    + CELL_SIZE_QUERY.encode("ascii")
    + VERSION_QUERY.encode("ascii")
    + TRUECOLOR_PROBE.encode("ascii")
    + COLOR_QUERIES.encode("ascii")
    + DEVICE_ATTRIBUTES_QUERY
)


#: What the client asks last as it leaves, and the answer it reads to.
#: DSR 5, "are you there": every VT100 answers it, in order with the
#: rest, and nothing else the client or the server asks uses it. Not
#: DA1, which the detection asks too, so its answer may still be on the way.
STATUS_QUERY = csi(escape.DSR, 5).encode()
STATUS_OK = csi(escape.DSR, 0).encode()

#: How long a leaving client reads the terminal's answers for. Past it,
#: the rest reach the shell, as they did before the client read any.
DRAIN_WITHIN = 0.5


def drain_replies(fd: int, write: Callable[[bytes], None], within: float = DRAIN_WITHIN) -> None:
    """
    Read away what the terminal still owes the client, up to the answer
    to one last question.

    A client that ends right after it starts asked the detection
    queries and left before the answers came. They then reached the
    shell as typed text: `^[[?31u^[[?2026;2$y^[_Gi=31;OK^[\\…`. The
    terminal answers in order, so everything before the answer to
    `STATUS_QUERY` is an answer to something the client sent.
    Lillecarl/pyterm#960.

    Raw mode has to be on: in cooked mode the terminal driver echoes
    the answers before anything reads them. A key pressed while the
    client leaves goes too, when it arrives with the answers: a tty has
    no way to put bytes back.
    """
    if not os.isatty(fd):
        return
    write(STATUS_QUERY)
    deadline = time.monotonic() + within
    tail = b""
    while (left := deadline - time.monotonic()) > 0:
        ready, _, _ = select.select((fd,), (), (), left)
        if not ready:
            return
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            continue
        except OSError:
            return
        if not chunk:
            return
        tail = tail[-len(STATUS_OK) :] + chunk
        if STATUS_OK in tail:
            return


def detection_queries(probe: str) -> bytes:
    "`DETECTION_QUERIES` with `probe` asked before the device attributes."
    return DETECTION_QUERIES[: -len(DEVICE_ATTRIBUTES_QUERY)] + probe.encode("ascii") + DEVICE_ATTRIBUTES_QUERY


def _write_all(fd: int, data: bytes) -> None:
    """
    Write every byte: a frame is megabytes, and a write may take part of
    it. stdin is non-blocking while attached, and on a terminal stdout
    is the same open file, so a full one waits here for room.
    """
    view = memoryview(data)
    while view:
        try:
            view = view[os.write(fd, view) :]
        except BlockingIOError:
            select.select((), (fd,), ())


def _ttyname() -> str:
    """
    The terminal this client draws on, or "" when it has none.

    A client with no terminal is not an error. A pymux command in a
    script or a cron job has its output on a pipe, and the tests run
    one with stdout replaced; the server names those by the process
    instead. Lillecarl/pyterm#337.
    """
    try:
        return os.ttyname(sys.stdout.fileno())
    except OSError, ValueError, AttributeError:
        return ""


#: The method of `TerminalClient` that handles each kind of packet.
_PACKETS: PacketTable[TerminalClient] = PacketTable()


class TerminalClient(Client):
    """
    The terminal side of a client. A subclass adds the transport.

    A subclass has to give `send_packet`, and an `attach` that reads
    the transport and the keyboard until one of them ends.
    """

    #: Whether this client can forward a port. Only `SshClient` can:
    #: forwarding needs an SSH connection, and a client on a unix
    #: socket is already on the machine the server runs on.
    #: Lillecarl/pyterm#438.
    can_forward = False

    #: How a packet to the server is encoded. `_start_gui` sets it back
    #: to JSON for each connection, and a `wire` packet from the server
    #: turns it to msgpack. Lillecarl/pyterm#635.
    _encode = staticmethod(encode_json)

    #: The formats this client reads, best first. Compression pays only
    #: on a link that crosses a network, so only `SshClient` asks for it.
    wire_formats: tuple[str, ...] = (MSGPACK,)

    #: The sound of the server, where this machine can play it. A
    #: subclass that carries it sets it. Lillecarl/pyterm#659.
    audio: AudioClient | None = None
    #: The lossy channel the server carries sound and echoes on, while
    #: one is open (`accept_channels`). Lillecarl/pyterm#1135.
    sound: LossyPipe | None = None

    #: Every real client answers the server's ping. The server drops a
    #: client that stops answering, and only one that said it answers,
    #: so this is what makes that safe. Lillecarl/pyterm#448.
    answers_ping = True

    def __init__(self) -> None:
        self._mode_context_managers = []

        # Kitty keyboard protocol state of the outer terminal. Whether
        # the terminal supports the protocol is detected at attach time
        # ("CSI ? u" query + device attributes). The currently enabled
        # flags follow the focused pane.
        self._kitty_supported = False
        self.kitty_flags: int | None = None

        self.__stdin_reader: PosixStdinReader | None = None
        #: The server said to stop reading the terminal: a pane's program
        #: is behind on a file the terminal sends it. Lillecarl/pyterm#917.
        self.input_held = False
        self._input_released: anyio.Event | None = None

        #: What this client leaves with when it is attached. The server
        #: names it in an `exit` packet, which it sends before it closes
        #: a connection it will not serve: a refused attach is not the
        #: same as a person who detached, and a script has only the
        #: code to tell them apart. Lillecarl/pyterm#334.
        self.exit_code = 0

        #: How many seconds to wait for the next server when this one
        #: goes, or `None`. Only a `restarting` packet sets it: a server
        #: that ends without one is gone, and the client leaves.
        #: Lillecarl/pyterm#411.
        self.restart_wait: float | None = None
        #: Why, as the server said it, for the screen drawn meanwhile.
        self.restart_why = RESTARTING

        #: Whether a server put a kitty image on this terminal. The
        #: next server knows none of them, so a restart takes them off,
        #: and a terminal that never had one is never sent the APC.
        self.placed_images = False

        #: Who this client is, for as long as its process runs. It goes
        #: out with every attach, so a server that comes back after an
        #: upgrade knows a client it served before and can give it its
        #: windows back. Lillecarl/pyterm#401.
        self.client_id = secrets.token_hex(8)

        #: Whether this client has attached once already. **Only the
        #: first attach detaches or hangs up the others.** `attach -d`
        #: and `-x` name the clients that were there when the person
        #: typed it; the ones that reattach beside this one after an
        #: upgrade or a dropped link did not.
        self._attached_before = False

        #: How a window pane's frame reaches the terminal: base64 until
        #: the terminal answers the shared memory probe, which `_shm`
        #: makes. Lillecarl/pyterm#636.
        self._carrier: Base64Carrier | ShmCarrier = Base64Carrier()
        self._shm: ShmCarrier | None = None
        #: The bands of the frames that have not had their last part, by
        #: outer image id.
        self._frame_parts: dict[int, list[Any]] = {}
        #: What makes a decoder of each codec this client decodes, and
        #: the decoder of each window pane's stream, by outer image id.
        #: Lillecarl/pyterm#641.
        self._decoder_kinds = decoders()
        self._decoders: dict[int, Any] = {}
        #: Each window pane's picture, so a frame goes as one edit.
        #: Lillecarl/pyterm#646.
        self._pictures = Pictures()
        #: The browsers a program on the server drives.
        self.browsers = Browsers(self)
        #: The files a pane sends the person, until each is whole.
        #: Lillecarl/pyterm#745.
        self.downloads = ArrivingFiles()
        #: The attachment's task group, for a client that runs on a loop.
        #: A download is written from it, and from a thread without it.
        self.tasks: anyio.abc.TaskGroup | None = None
        #: The files a pane asks for: `pymux receive`. Lillecarl/pyterm#745.
        self.sending_files = SendingFiles(self)
        #: kitty's file transfer, answered as the terminal.
        #: Lillecarl/pyterm#914.
        self.kitty_terminal = KittyTerminal(self)
        #: What was typed from a Ctrl-V on, while the clipboard's image is
        #: read; None when nothing waits. Lillecarl/pyterm#958.
        self._behind_an_image: list[str] | None = None
        #: One write to the terminal at a time: the socket client draws
        #: a question from a thread.
        self._terminal_lock = threading.Lock()

    def server_host(self) -> str:
        "The machine the server runs on, as this client knows it, for the person to read."
        return socket.gethostname()

    @property
    def stdin_reader(self) -> PosixStdinReader:
        """
        The keyboard, opened when something first reads it.

        **Not in `__init__`.** A client that only runs a command never
        reads the keyboard, and asking for `sys.stdin.fileno()` is not
        free: a pymux command in a script, in a cron job, or under a
        test runner that replaced stdin has no such file, and building
        the client raised before it had sent anything.

        Some terminals, like lxterminal, send non UTF-8 input sequences
        even when the input encoding is supposed to be UTF-8. This
        happens for mouse clicks in the right area of a wide terminal:
        binary blobs in between the UTF-8. They must not be replaced,
        because that breaks the decoding of what follows, and
        `errors="ignore"` does not work either, because a mouse
        sequence is a fixed number of bytes.
        """
        if self.__stdin_reader is None:
            self.__stdin_reader = PosixStdinReader(sys.stdin.fileno(), errors="replace")
        return self.__stdin_reader

    def send_packet(self, data: Message) -> None:
        "Send one packet to the server. (The transport gives this.)"
        raise NotImplementedError

    def _start_gui(self, detach_other_clients: bool, color_depth: ColorDepth | None) -> None:
        """
        Tell the server that this client wants the user interface, and
        ask the outer terminal what it supports.
        """
        first = not self._attached_before
        self._attached_before = True
        # A new connection, to this server or the next: JSON until it
        # answers the offer below.
        self._encode = encode_json
        # And the rest of a file the last connection was sending never
        # arrives.
        self.downloads.clear()
        self.sending_files.connection_started()
        self.kitty_terminal.connection_started()
        self._release_input()
        self._send_size()
        self.send_packet(
            {
                Field.CMD: Packet.START_GUI,
                Field.DETACH_OTHERS: detach_other_clients and first,
                # `-x`: the other clients of the session leave, and the
                # terminals they were in close. Lillecarl/pyterm#349.
                Field.HANG_UP_OTHERS: self.hang_up_others and first,
                # `-r`: this client only watches. Lillecarl/pyterm#469.
                Field.READ_ONLY: self.read_only,
                Field.COLOR_DEPTH: color_depth,
                Field.TERM: os.environ.get("TERM", ""),
                Field.COLORTERM: os.environ.get("COLORTERM", ""),
                # The machine this client runs on. Only the client can
                # say it: over ssh the server answers `gethostname`
                # with another machine's name. Lillecarl/pyterm#289.
                Field.HOSTNAME: socket.gethostname(),
                # Whether this client can forward a port. Only the one
                # that reached the server over SSH holds a connection
                # that carries one, and the server cannot tell from its
                # end: a unix socket is a unix socket either way.
                # Lillecarl/pyterm#438.
                Field.FORWARDS: self.can_forward,
                Field.REPORTS: self.can_forward,
                Field.SOCKS: self.can_forward,
                Field.BROWSERS: True,
                Field.SAVES_FILES: True,
                Field.SENDS_FILES: True,
                Field.KITTY_TRANSFERS: True,
                # Whether this client answers a ping. A server drops a
                # client that stops answering, and never one that did
                # not say it would. Lillecarl/pyterm#448.
                Field.PINGS: self.answers_ping,
                # A real terminal answers a status report, and its
                # answer is what says a frame arrived: over ssh the
                # bytes wait in buffers this client cannot see.
                # Lillecarl/pyterm#261.
                Field.PACED: True,
                # The whole environment of this client, of which the
                # server keeps the names "update-environment" lists and
                # drops the rest. The client cannot do the filtering: it
                # is the server that holds the option, and asking for it
                # first would be a round trip at every attach. tmux
                # sends the whole environment too, one message per
                # variable. Lillecarl/pyterm#273.
                Field.ENVIRONMENT: dict(os.environ),
                # The terminal this client draws on, and the process it
                # runs as. Both belong to this machine, which is why
                # the server keeps the hostname in front of them: two
                # people can each be on their own `/dev/pts/3`. The
                # process is the fallback for a client with no terminal
                # at all, the way tmux falls back for a control client.
                # Lillecarl/pyterm#337.
                Field.TTYNAME: _ttyname(),
                Field.PID: os.getpid(),
                Field.CLIENT_ID: self.client_id,
                # What this client's own configuration file says about
                # this client. A theme belongs to the terminal a
                # person is sitting at, and only this side can read
                # the file that names it: over SSH the server's
                # configuration is another machine's.
                # Lillecarl/pyterm#225.
                Field.CLIENT_OPTIONS: self._client_options(),
                # What this client reads besides JSON. A server that
                # takes one says which with a `wire` packet.
                # Lillecarl/pyterm#635.
                Field.WIRE: list(self.wire_formats),
                # This client plays the server's sound, on this
                # connection. Lillecarl/pyterm#659.
                Field.AUDIO: self.audio is not None,
                # This client encodes a window pane's frames for its
                # own terminal: the server sends the raw pixels.
                # Lillecarl/pyterm#636.
                Field.FRAMES: True,
                # And can take them in these codecs. Lillecarl/pyterm#641.
                Field.CODECS: [str(codec) for codec in self._decoder_kinds],
                # And says when it wrote each. Lillecarl/pyterm#643.
                Field.SHOWS: True,
                Field.DATA: "",
            }
        )

        # Frames go in base64 until this terminal reads the probe; a new
        # connection asks again, and drops the parts of a frame it had.
        self._carrier = Base64Carrier()
        self._frame_parts.clear()
        self._decoders.clear()
        self._pictures.clear()
        self.write_terminal(detection_queries(self._shm_probe()))
        self.send_packet({Field.CMD: Packet.DETECT})

    def _shm_probe(self) -> str:
        "The shared memory probe, or nothing where no shared memory can be made."
        if self._shm is None:
            self._shm = ShmCarrier()
        try:
            return shm_probe(self._shm)
        except OSError:
            return ""

    def _restore_modes(self) -> None:
        """
        Put back every raw or cooked mode the server asked for.

        The server asks for cooked mode while a pane reads a password,
        and asks for it back afterwards. An attachment that ends in
        between leaves the terminal as the pane wanted it, which means
        the keys a person presses next are echoed and held for a line.
        Lillecarl/pyterm#258.
        """
        while self._mode_context_managers:
            with contextlib.suppress(Exception):
                self._mode_context_managers.pop().__exit__()

    def _client_options(self) -> list[tuple[str, str]]:
        """
        What this client announces about itself, in the order the
        server applies it.

        The configuration file first and the command line after, so a
        flag wins: a file belongs to one machine and a flag to the one
        terminal it was typed in. Lillecarl/pyterm#225,
        Lillecarl/pyterm#342.
        """
        # The upload options stay here: they are this client's to read,
        # and the server is not to learn the allow-list.
        announced = [
            one
            for one in client_options_in(find_configs() if self.config_files is None else self.config_files)
            if one[0] not in LOCAL_CLIENT_OPTIONS
        ]
        if self.chosen_name:
            announced.append(("name", self.chosen_name))
        return announced

    def _reset_terminal(self) -> None:
        """
        Put the terminal of the user back as it was. (The server is
        gone, or the client is leaving.)
        """
        output = Vt100_Output.from_pty(sys.stdout)
        self._pop_kitty_flags()
        # DECTCEM is not part of what the alternate screen puts back,
        # so a cursor that pymux hid stays hidden in the shell the
        # person returns to.
        output.show_cursor()
        output.quit_alternate_screen()
        output.disable_mouse_support()
        # SGR pixel mouse, which the server may have turned on: the next
        # program would read pixels as cells. Lillecarl/pyterm#650.
        output.write_raw(PIXEL_MOUSE_OFF)
        # Focus, theme and size reports, which the server turns on.
        # Lillecarl/pyterm#796, Lillecarl/pyterm#798, Lillecarl/pyterm#799.
        output.write_raw(REPORTS_OFF)
        # kitty's paste events: the next program would get no paste.
        # Lillecarl/pyterm#895.
        output.write_raw(PASTE_EVENTS_OFF)
        # kitty's drops and drags, which the server registers for.
        # Lillecarl/pyterm#894.
        output.write_raw(DND_OFF)
        # The user variable passthrough sets, which a terminal may hold
        # its own shortcuts back on. Cleared whatever mode the client
        # was in, because a detach in passthrough leaves no leave-mode.
        # Lillecarl/pyterm#532.
        output.write_raw(set_user_var(PASSTHROUGH_VARIABLE, None))
        output.disable_bracketed_paste()
        output.reset_attributes()
        output.flush()

    def write_terminal(self, data: bytes) -> None:
        "Write a frame of the server, or a sequence of this client's, to the terminal."
        with self._terminal_lock:
            _write_all(sys.stdout.fileno(), data)

    def _leave_the_terminal(self) -> None:
        """
        Put back everything an attachment changed, however it ended.

        Raw or cooked mode the server pushed over ours
        (Lillecarl/pyterm#413), then what the server's bytes set: the
        alternate screen, the mouse, the cursor, the attributes and
        our kitty push. stdout may be the thing that failed, so the
        error that ended the attachment outranks anything this raises.
        Lillecarl/pyterm#406.
        """
        self._restore_modes()
        with contextlib.suppress(Exception):
            self._reset_terminal()
        # After the reset, which turns the reports off: one sent before
        # it is drained too. Inside the caller's raw mode.
        with contextlib.suppress(Exception):
            drain_replies(sys.stdin.fileno(), self.write_terminal)
        # The objects of frames the terminal never got to read.
        if self._shm is not None:
            with contextlib.suppress(Exception):
                self._shm.close()

    def _window_frame(self, packet: Message) -> bool:
        """
        Gather a window pane's frame, and at its last part write it to
        the terminal, encoded the way the terminal reads it.

        A whole frame goes as one image, so its bands are put back
        together; the bands of an edit are edits each. Lillecarl/pyterm#636.
        A frame in a codec is decoded first, and what changed is taken
        from it. Lillecarl/pyterm#641.

        True when the terminal was asked to answer the frame, which then
        stands for `frame-shown`. Lillecarl/pyterm#645.
        """
        image = packet[Field.IMAGE]
        codec = packet.get(Field.CODEC)
        parts = self._frame_parts.setdefault(image, [])
        if codec:
            parts.append(packet.get(Field.VIDEO) or b"")
        else:
            parts.extend(packet.get(Field.RECTS) or [])
        if not packet.get(Field.LAST):
            return False
        del self._frame_parts[image]
        whole, width, height = packet[Field.WHOLE], packet[Field.WIDTH], packet[Field.HEIGHT]
        if codec:
            rects = self._decoded(image, codec, b"".join(parts), packet.get(Field.RECTS) or [])
            if rects is None:
                return False
        elif whole and parts:
            rects = [(0, 0, width, height, b"".join(band[4] for band in parts))]
        else:
            rects = [tuple(band) for band in parts]
        rects = self._pictures.merged(image, whole, width, height, rects)
        answer = bool(packet.get(Field.ANSWER)) and bool(rects)
        try:
            commands = frame_commands(image, whole, width, height, rects, self._carrier, answer)
        except OSError:
            # Shared memory ran out, or went: base64 from here on.
            self._carrier = Base64Carrier()
            commands = frame_commands(image, whole, width, height, rects, self._carrier, answer)
        text = commands + packet.get(Field.AFTER, "")
        if text:
            self.write_terminal((SAVE_CURSOR + text + RESTORE_CURSOR).encode("ascii"))
            self.placed_images = True
        return answer

    def _decoded(self, image: int, codec: str, data: bytes, rects: list[list[int]]) -> list[Rect] | None:
        "What changed in a window pane's encoded frame, as RGB rectangles; None when it would not decode."
        if not data:
            return []
        decoder = self._decoders.get(image)
        if decoder is None:
            make = self._decoder_kinds.get(codec)
            if make is None:
                return None
            decoder = self._decoders[image] = make()
        try:
            _width, _height, decoded = decoder.decode(data, [tuple(rect) for rect in rects])
        except ValueError:
            # A stream this decoder cannot follow. Each connection and
            # each switch to the codec starts with a keyframe, which a
            # new decoder takes.
            del self._decoders[image]
            return None
        return decoded

    def _process(self, packet: Message) -> None:
        "Hand a packet from the server to the method that handles its kind."
        _PACKETS.handle(self, packet)

    @_PACKETS.handles(Packet.WIRE)
    def _on_wire(self, packet: Message) -> None:
        # The server writes msgpack from here on, and the reader has
        # turned already. This side turns too, saying so first. Its
        # packets are keystrokes, too small for zstd to win on.
        self.send_packet({Field.CMD: Packet.WIRE, Field.WIRE: MSGPACK})
        self._encode = encode_msgpack

    @_PACKETS.handles(Packet.OUT)
    def _on_output(self, packet: Message) -> None:
        data = packet[Field.DATA]
        self.write_terminal(data.encode("utf-8"))
        if KITTY_GRAPHICS in data:
            self.placed_images = True
        # The frame drew over the question.
        self.sending_files.draw_question()

    @_PACKETS.handles(Packet.WINDOW_FRAME)
    def _on_window_frame(self, packet: Message) -> None:
        answered = False
        try:
            answered = self._window_frame(packet)
        finally:
            # Whatever came of it, the server waits for an answer:
            # the terminal's, or this one.
            if packet.get(Field.LAST) and not answered:
                self.send_packet({Field.CMD: Packet.FRAME_SHOWN})
        if packet.get(Field.LAST):
            self.sending_files.draw_question()

    @_PACKETS.handles(Packet.SHM)
    def _on_shm(self, packet: Message) -> None:
        if self._shm is not None:
            self._carrier = self._shm

    @_PACKETS.handles(Packet.EXIT)
    def _on_exit(self, packet: Message) -> None:
        # The server is about to close this connection, and says
        # what this client leaves with. The read loop ends on the
        # close itself.
        self.exit_code = packet[Field.CODE]
        # And whether to hang up the process that started this
        # client on the way out, which is `attach -x`. The signal
        # goes after the terminal is back, so it is remembered
        # here and sent there. Lillecarl/pyterm#349.
        if packet.get(Field.HANG_UP):
            self.hang_up_asked = True

    @_PACKETS.handles(Packet.RESTARTING)
    def _on_restarting(self, packet: Message) -> None:
        self.restart_wait = float(packet[Field.WAIT])
        # An older server says no reason.
        self.restart_why = str(packet.get(Field.MESSAGE) or RESTARTING)

    @_PACKETS.handles(Packet.AUDIO, Packet.LATENCY, Packet.MICROPHONE)
    def _on_sound(self, packet: Message) -> None:
        if self.audio is not None:
            self.audio.heard(packet)

    def answers(self) -> dict[str, Handler]:
        """
        The calls the server makes of this client: what only this machine
        reads. `show-log -t` reads its log (Lillecarl/pyterm#936), and a
        completion of `pymux receive` lists a directory (Lillecarl/pyterm#747).
        """
        return {Method.LOG: answer_log, Method.LIST_FILES: self.sending_files.answer_names}

    async def answer_calls(self, session: Session) -> None:
        "Answer the server's calls on `session` until the attachment ends."
        async with Calls.running(session, self.answers()):
            await anyio.sleep_forever()

    async def accept_channels(self, session: Session) -> None:
        """
        Take each channel the server opens on `session` until the
        attachment ends: a sound channel, whose newest one carries what
        this side sends, or a request for files (`SendingFiles.serve`).
        Any other closes.
        """
        async with anyio.create_task_group() as tasks:
            while True:
                try:
                    channel = await session.accept()
                except anyio.EndOfStream, SessionLost:
                    return
                if channel.label == SOUND_LABEL and isinstance(channel, LossyChannel) and self.audio is not None:
                    channel.hold(SOUND_OUTBOX)
                    tasks.start_soon(self._read_sound, LossyPipe(channel))
                elif channel.label == UPLOAD_LABEL and type(channel) is Channel:
                    tasks.start_soon(self.sending_files.serve, ChannelConnection(channel))
                else:
                    channel.close()

    async def _read_sound(self, pipe: LossyPipe) -> None:
        self.sound = pipe
        try:
            while True:
                packet = await pipe.receive()
                if packet.get(Field.CMD) == Packet.ECHO:
                    # The server measures the round trip that sizes the
                    # sound buffers: the answer goes at once.
                    pipe.send({Field.CMD: Packet.ECHO, Field.TIME: packet.get(Field.TIME)})
                elif self.audio is not None:
                    self.audio.heard(packet)
        except pipes.BrokenPipeError:
            pass
        finally:
            if self.sound is pipe:
                self.sound = None
            pipe.close()

    def _sent_as_sound(self, packet: Message) -> bool:
        """
        Whether `packet` is the microphone's sound, which goes on the sound
        channel or nowhere. Call it on the loop's thread.
        """
        if packet.get(Field.CMD) != Packet.SOUND:
            return False
        pipe = self.sound
        if pipe is not None:
            with contextlib.suppress(pipes.BrokenPipeError):
                pipe.send(packet)
        return True

    @_PACKETS.handles(Packet.PING)
    def _on_ping(self, packet: Message) -> None:
        # The server is asking whether anybody is still here. An
        # answer costs one packet and keeps this client's place;
        # silence is what tells the server the person is gone.
        # Lillecarl/pyterm#448.
        self.send_packet({Field.CMD: Packet.PONG})

    @_PACKETS.handles(Packet.SUSPEND)
    def _on_suspend(self, packet: Message) -> None:
        # Suspend client process to background.
        os.kill(os.getpid(), signal.SIGTSTP)

    @_PACKETS.handles(Packet.OPEN)
    def _on_open(self, packet: Message) -> None:
        # The server asks this machine, not the machine of the
        # server, to open the URL. A machine with no browser says
        # so back, where the request was made visible.
        url = packet[Field.DATA]
        if not self.browsers.open_url(url):
            self.send_packet({Field.CMD: Packet.OPEN_FAILED, Field.DATA: url})

    @_PACKETS.handles(Packet.BROWSER)
    def _on_browser(self, packet: Message) -> None:
        self.browsers.start(packet)

    @_PACKETS.handles(Packet.FILE)
    def _on_file(self, packet: Message) -> None:
        # A pane's download, saved on this machine. The server
        # shows where it went: only this side knows the path.
        arrived = self.downloads.receive(packet)
        if isinstance(arrived, Whole):
            self._save(arrived)
        elif arrived is not None:
            self.send_packet({Field.CMD: Packet.FILE_SAVED, Field.MESSAGE: arrived})

    @_PACKETS.handles(Packet.KITTY_TRANSFER)
    def _on_kitty_transfer(self, packet: Message) -> None:
        self.kitty_terminal.said(packet)

    @_PACKETS.handles(Packet.KITTY_TRANSFER_TAKEN)
    def _on_kitty_transfer_taken(self, packet: Message) -> None:
        self.kitty_terminal.taken(packet)

    @_PACKETS.handles(Packet.HOLD_INPUT)
    def _on_hold_input(self, packet: Message) -> None:
        self.input_held = True

    @_PACKETS.handles(Packet.RELEASE_INPUT)
    def _on_release_input(self, packet: Message) -> None:
        self._release_input()

    def _release_input(self) -> None:
        self.input_held = False
        if self._input_released is not None:
            self._input_released.set()
            self._input_released = None

    async def input_released(self) -> None:
        "Return once the server lets this client read its terminal."
        while self.input_held:
            if self._input_released is None:
                self._input_released = anyio.Event()
            await self._input_released.wait()

    @_PACKETS.handles(Packet.BROWSER_STOP)
    def _on_browser_stop(self, packet: Message) -> None:
        self.browsers.stop(packet[Field.BROWSER])

    @_PACKETS.handles(Packet.KITTY_KEYBOARD)
    def _on_kitty_keyboard(self, packet: Message) -> None:
        # Kitty keyboard protocol instructions for the outer
        # terminal.
        data = packet[Field.DATA]
        if "supported" in data:
            self._kitty_supported = data["supported"]
        if "flags" in data:
            if not self.sending_files.hold_flags(data["flags"]):
                self.set_kitty_flags(data["flags"])

    @_PACKETS.handles(Packet.MODE)
    def _on_mode(self, packet: Message) -> None:
        # Set terminal to raw/cooked.
        action = packet[Field.DATA]

        if action == Mode.RAW:
            cm = raw_mode(sys.stdin.fileno())
            cm.__enter__()
            self._mode_context_managers.append(cm)

        elif action == Mode.COOKED:
            cm = cooked_mode(sys.stdin.fileno())
            cm.__enter__()
            self._mode_context_managers.append(cm)

        elif action == Mode.RESTORE and self._mode_context_managers:
            cm = self._mode_context_managers.pop()
            cm.__exit__()

    def set_kitty_flags(self, flags: int) -> None:
        """
        Put the outer terminal in the keyboard encoding the focused
        pane wants. (Ignored when the terminal does not support the
        protocol.)

        The first enable is a push, the protocol's own way to hold the
        state that was there: a shell's flags, most of all a nested
        pymux's. A later pane asks for different flags and gets a set
        -- our push still holds the restore point, and the value over
        it is ours to change. The way out pops what we pushed
        (`_pop_kitty_flags`), and that is how the nested case gives
        the outer session its encoding back. Lillecarl/pyterm#405.
        """
        if not self._kitty_supported and flags != 0:
            return
        if flags == self.kitty_flags:
            return
        if self.kitty_flags is None:
            if flags == 0:
                return  # Nothing of ours is on the stack; 0 changes nothing.
            self.write_terminal(push_flags(KeyboardFlag(flags)).encode())
        else:
            self.write_terminal(set_flags(KeyboardFlag(flags)).encode())
        self.kitty_flags = flags

    def _pop_kitty_flags(self) -> None:
        """
        Take our push off the outer terminal's stack. The state
        beneath it comes back: the shell's, or a nested pymux's.
        """
        if self.kitty_flags is None:
            return  # Never enabled anything.
        os.write(sys.stdout.fileno(), pop_flags().encode())
        self.kitty_flags = None

    def _save(self, whole: Whole) -> None:
        """
        Write a download off the loop, and tell the server where it went.
        A write of 64 MiB here stopped drawing and typing. Lillecarl/pyterm#749.

        A client on a loop answers from it: asyncssh's writer and the
        memory stream are not safe from a thread. The socket client has
        no loop, and its send takes a lock.
        """
        if self.tasks is not None:
            self.tasks.start_soon(self._save_and_say, whole)
            return

        def save_and_say() -> None:
            self.send_packet({Field.CMD: Packet.FILE_SAVED, Field.MESSAGE: save_whole(whole)})

        threading.Thread(target=save_and_say, name="pymux-download", daemon=True).start()

    async def _save_and_say(self, whole: Whole) -> None:
        said = await anyio.to_thread.run_sync(save_whole, whole)
        with contextlib.suppress(BrokenPipeError):
            self.send_packet({Field.CMD: Packet.FILE_SAVED, Field.MESSAGE: said})

    def _process_stdin(self) -> bool:
        """
        Received data on stdin. Read and send to server.

        Returns False when stdin is over: the person's input side is
        gone, and there is nothing left this client can be given.

        An empty read is not the thing to judge by -- the reader
        returns "" also when nothing was ready to read, and when a
        paste of junk decoded to nothing at all. Its docstring says
        only the `closed` attribute is the end of the file, and that
        is what is reported here.
        """
        with nonblocking(sys.stdin.fileno()):
            data = self.stdin_reader.read()
        self._take_input(data)
        return not self.stdin_reader.closed

    def _take_input(self, data: str) -> None:
        """
        What the person typed: the answer to this client's question
        while one shows, and the server's otherwise.
        """
        if data and self.sending_files.asking is not None and self.sending_files.answer(data):
            return

        # **A Ctrl-V waits for the clipboard's image**, and what is typed
        # meanwhile waits behind it, so the image reaches the pane's
        # compositor before the key that pastes it. Lillecarl/pyterm#958.
        if self._behind_an_image is not None:
            self._behind_an_image.append(data)
            return
        if pastes_an_image(data):
            if self.tasks is not None:
                self._behind_an_image = [data]
                self.tasks.start_soon(self._send_the_image_then_the_keys)
                return
            # The socket client runs no loop: it reads the image here,
            # and nothing else runs until it has.
            self._send_image(clipboard_image_now())
        self._send_input(data)

    async def _send_the_image_then_the_keys(self) -> None:
        self._send_image(await clipboard_image())
        held, self._behind_an_image = self._behind_an_image or [], None
        for data in held:
            self._send_input(data)

    def _send_image(self, image: bytes | None) -> None:
        with contextlib.suppress(BrokenPipeError):
            self.send_packet(
                {Field.CMD: Packet.CLIPBOARD_IMAGE, Field.DATA: base64.b64encode(image or b"").decode("ascii")}
            )

    def _send_input(self, data: str) -> None:
        # Send the input in chunks, so that a long paste reaches the
        # server as keystrokes rather than as one packet the server
        # only dispatches when the whole of it has arrived.
        #
        # Nothing enforces the size. `send_packet` sets the socket
        # blocking and hands `send` whatever it is given, so this is a
        # choice and not a limit. Four thousand and ninety six is a
        # page, and the forty bytes under it are room for the JSON
        # around the data: `{"cmd": "in", "data": ""}` is twenty five
        # of them.
        #
        # The forty do not bound the packet. JSON escapes a control
        # character as six bytes, and a paste is mostly control
        # characters in no case at all, so a full chunk can still pass
        # a page. It bounds how much arrives at once, which is what it
        # is for.
        step = 4096 - 40
        for i in range(0, len(data), step):
            self.send_packet(
                {
                    Field.CMD: Packet.IN,
                    Field.DATA: data[i : i + step],
                }
            )

    def size(self):
        "The rows and columns of the terminal this client draws on."
        return _get_size(sys.stdout.fileno())

    def _send_size(self):
        "Report terminal size to server."
        rows, cols = self.size()
        self.send_packet({Field.CMD: Packet.SIZE, Field.DATA: [rows, cols]})

    async def _watch_signal(self) -> None:
        """
        Report the size when the terminal says it changed.

        A signal that this platform does not have is one this client
        does without: `_watch_size` reads the size on a timer as well.
        """
        try:
            with anyio.open_signal_receiver(signal.SIGWINCH) as signals:
                async for _signum in signals:
                    self._send_size()
        except NotImplementedError, ValueError, RuntimeError:
            pass  # No signals here. The size stays as it was.

    async def _watch_size(self) -> None:
        """
        Tell the server whenever the terminal has a new size.

        The signal does this at once. The timer covers a terminal that
        sends no signal, and the memory client, whose server's
        application takes the signal away in the same process.

        Only a change is sent. A packet on every turn would ask the
        server to lay every window out twice a second.
        """
        last = self.size()

        while True:
            await anyio.sleep(SIZE_INTERVAL)

            size = self.size()
            if size != last:
                last = size
                self._send_size()
