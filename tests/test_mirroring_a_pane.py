"""
A pane, lent to a peer over a peer link. Lillecarl/pyterm#761.

The peer here is a bare mirrored control fed by `MirrorSink`, which is
what a peer server puts behind its pane. It has to end up with the
owner's page through output, a resize, a pause and a resume, and a
link too slow for every frame. The link turns to msgpack the way a
real one does, so the frames cross the wire a peer reads.
"""

from __future__ import annotations

import math
import sys
from argparse import Namespace
from contextlib import suppress

import anyio
import pytest
from fairclock import anyio as fair_anyio
from libpymux.protocol import (
    CAPABILITY_SINCE,
    OLDEST_PEER_VERSION,
    PEER_VERSION,
    Capability,
    Field,
    Message,
    Packet,
    peer_upgrade,
)
from libpymux.wire import MSGPACK, decode_value, encode_json, encode_value
from prompt_toolkit.data_structures import Size
from ptterm.control import TerminalControl
from pyte.mouse import MouseAction

from pymux.answer import Answer, current_answer
from pymux.commands.send_keys import send_keys
from pymux.connection.server import ServerConnection
from pymux.core.main import Pymux
from pymux.mirror.peer import Peer
from pymux.mirror.sink import MirrorSink
from pymux.mirror.source import PANE_LABEL
from pymux.mirror.tree import SIZES_KEY
from pymux.pipes.base import BrokenPipeError
from pymux.pipes.keyed import MemoryKeyed
from pymux.pipes.memory import MemoryConnection, connect_in_memory

STAYS = '%s -c "import time; time.sleep(60)"' % (sys.executable,)


class Quiet:
    "A backend that starts nothing and takes whatever it is given."

    def __init__(self) -> None:
        self.written: list[str] = []
        self.closed = False
        self.ready_f = None

    def write_text(self, text: str) -> None:
        self.written.append(text)

    def add_input_ready_callback(self, callback) -> None:
        pass

    def set_size(self, width: int, height: int) -> None:
        pass

    async def start(self, task_group) -> None:
        pass

    def pause_reading(self) -> None:
        pass

    def resume_reading(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@pytest.fixture
async def pymux():
    mux = Pymux()
    mux.options.test_mode = True
    async with mux.running():
        await mux.panes.create_window(STAYS)
        try:
            yield mux
        finally:
            for window in list(mux.arrangement.windows):
                for pane in list(window.panes):
                    process = getattr(pane, "process", None)
                    if process is not None and not process.is_terminated:
                        process.kill()


def the_control(mux):
    pane = mux.arrangement.get_active_window().active_pane
    control = pane.terminal.terminal_control
    control.resize_screen(6, 30)
    return pane, control


def a_peer():
    told: list[None] = []
    sink = MirrorSink(TerminalControl(backend=Quiet()), lambda: told.append(None), lambda: None, lambda: None)
    sink.told = told  # type: ignore[attr-defined]
    return sink


def picture(control: TerminalControl):
    screen = control.screen
    top = screen.line_offset
    rows = [
        "".join(screen.page.data_buffer[top + y][x].char for x in range(screen.columns)) for y in range(screen.lines)
    ]
    cursor = screen.pt_cursor_position
    return rows, (cursor.x, cursor.y - top)


async def converge(client_end, sink: MirrorSink, owner: TerminalControl) -> None:
    "Apply what the link sends until the peer shows the owner's screen."
    with fair_anyio.fail_after(5):
        while picture(sink.control) != picture(owner):
            packet = await client_end.read()
            if packet.get(Field.CMD) == Packet.MIRROR_REFUSED:
                raise AssertionError(packet)
            sink.take(packet)


class PeerEnd:
    """
    The peer's end of a link: what it reads comes off the link and off
    each mirror's connection beside it, in the order it arrives.
    """

    def __init__(self, link: MemoryConnection, tasks) -> None:
        self.link = link
        self.tasks = tasks
        #: The label of each ordered connection the owner opened beside the link.
        self.beside: list[str] = []
        #: The tree's keyed pipe, once the owner opened it.
        self.keyed: MemoryKeyed | None = None
        self._send, self._receive = anyio.create_memory_object_stream[Message](math.inf)
        tasks.start_soon(self._pump, link)
        tasks.start_soon(self._accept)

    async def _pump(self, end: MemoryConnection) -> None:
        with suppress(BrokenPipeError):
            while True:
                self._send.send_nowait(await end.read())

    async def _pump_keyed(self, end: MemoryKeyed) -> None:
        with suppress(BrokenPipeError):
            while True:
                _key, value = await end.receive()
                if value is not None:
                    self._send.send_nowait(decode_value(value))

    async def _accept(self) -> None:
        with suppress(BrokenPipeError):
            while True:
                label, end = await self.link.accept_beside()
                if isinstance(end, MemoryKeyed):
                    self.keyed = end
                    self.tasks.start_soon(self._pump_keyed, end)
                    continue
                self.beside.append(label)
                self.tasks.start_soon(self._pump, end)

    async def read(self) -> Message:
        return await self._receive.receive()

    def write_nowait(self, frame: bytes) -> None:
        self.link.write_nowait(frame)


def open_link(mux, pane, version: int = PEER_VERSION):
    "The owner's end of a new peer link that mirrors `pane`, and the peer's end, for a peer of `version`."
    server_end, client_end = connect_in_memory()
    connection = ServerConnection(mux, server_end)
    # As `Serving` lists each connection it accepts.
    mux.connections.append(connection)
    client_end.write_nowait(encode_json({**HELLO, Field.VERSION: version, Field.WIRE: [MSGPACK]}))
    client_end.write_nowait(encode_json({Field.CMD: Packet.MIRROR, Field.PANE_ID: int(pane.pane_id)}))
    return connection, PeerEnd(client_end, mux.tasks)


#: The peer's first packet, from a build of this version.
HELLO = {Field.CMD: Packet.PEER, Field.VERSION: PEER_VERSION, Field.OLDEST: OLDEST_PEER_VERSION}


def source_of(connection):
    "The one mirror of a peer link."
    (source,) = connection.peer.sources.values()
    return source


def ask(client_end, kind: Packet, pane, **fields) -> None:
    client_end.write_nowait(encode_json({Field.CMD: kind, Field.PANE_ID: int(pane.pane_id), **fields}))


async def test_a_peer_follows_output_and_a_resize(pymux):
    pane, owner = the_control(pymux)
    owner.feed_output("before the mirror\r\n")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        assert sink.control.screen.lines == 6

        owner.feed_output("\x1b[31mred\x1b[0m and plain\r\n")
        owner.resize_screen(4, 20)
        owner.feed_output("after")
        await converge(client_end, sink, owner)
        assert sink.control.screen.lines == 4
        row = sink.control.screen.page.data_buffer
        assert any(cell.appearance.rendition.color for line in row.values() for cell in line.values())

        pymux.stop()


async def test_a_peer_takes_the_title_and_the_pointer(pymux):
    pane, owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        owner.feed_output("\x1b]2;the title\x1b\\\x1b]22;>wait\x1b\\")
        screen = sink.control.screen
        with fair_anyio.fail_after(5):
            while screen.pointer_shapes.shape != "wait":
                sink.take(await client_end.read())
        assert screen.titles.window == "the title"
        assert sink.told, "the pointer over the pane is drawn again"

        pymux.stop()


async def test_text_at_another_size_reaches_the_peer(pymux):
    "Lillecarl/pyterm#912."
    pane, owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        owner.feed_output("\x1b]66;s=2:w=3;big\x1b\\")
        blocks = sink.control.screen.text_sizes.blocks
        with fair_anyio.fail_after(5):
            while not blocks:
                sink.take(await client_end.read())
                blocks = sink.control.screen.text_sizes.blocks
        assert [(block.columns, block.rows, block.sent) for block in blocks] == [(6, 2, "s=2:w=3;big")]

        pymux.stop()


async def test_an_image_the_owner_shows_reaches_the_peer(pymux):
    pane, owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        owner.feed_output("\x1b_Ga=T,f=24,s=1,v=1,i=7,c=2,r=1;/wAA\x1b\\")
        graphics = sink.control.screen.graphics
        with fair_anyio.fail_after(5):
            while not graphics.placements:
                sink.take(await client_end.read())
        assert graphics.images_by_id[7].data == b"\xff\x00\x00"
        assert [(p.image_id, p.columns, p.rows) for p in graphics.placements] == [(7, 2, 1)]

        pymux.stop()


async def test_an_image_does_not_cross_again_after_copy_mode(pymux):
    pane, owner = the_control(pymux)
    pymux.handle_command("set-option -g mode-keys emacs")
    owner.feed_output("\x1b_Ga=T,f=24,s=1,v=1,i=7,c=2,r=1;/wAA\x1b\\")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        graphics = sink.control.screen.graphics
        await until(client_end, sink, lambda: bool(graphics.placements))
        frames: list[Message] = []
        sink_take = sink.take

        def take(packet: Message) -> None:
            frames.append(packet)
            sink_take(packet)

        sink.take = take  # type: ignore[method-assign]
        ask(client_end, Packet.MIRROR_COPY, pane)
        await until(client_end, sink, lambda: sink.copying is not None)
        assert not graphics.placements
        assert 7 in graphics.images_by_id
        ask(client_end, Packet.MIRROR_KEY, pane, data="q")
        await until(client_end, sink, lambda: sink.copying is None and bool(graphics.placements))
        assert not [frame for frame in frames if "images" in frame[Field.FRAME]]

        pymux.stop()


@pytest.mark.parametrize("version", [PEER_VERSION, OLDEST_PEER_VERSION])
async def test_an_image_back_from_the_alternate_page_crosses_by_hash(pymux, version):
    "A peer of the version that reads hashes stores the image; an older one is sent it again."
    pane, owner = the_control(pymux)
    owner.feed_output("\x1b_Ga=T,f=24,s=1,v=1,i=7,c=2,r=1;/wAA\x1b\\")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane, version)
        sink = a_peer()
        graphics = sink.control.screen.graphics
        await until(client_end, sink, lambda: bool(graphics.placements))
        owner.feed_output("\x1b[?1049hhelp")
        await until(client_end, sink, lambda: not graphics.placements and shows(sink, "help"))
        frames: list[Message] = []
        sink_take = sink.take

        def take(packet: Message) -> None:
            frames.append(packet)
            sink_take(packet)

        sink.take = take  # type: ignore[method-assign]
        owner.feed_output("\x1b[?1049l")
        await until(client_end, sink, lambda: bool(graphics.placements))
        (image,) = [image for frame in frames for image in frame[Field.FRAME].get("images", ())]
        assert ("data" in image) == (version < CAPABILITY_SINCE[Capability.IMAGES_BY_HASH])
        assert graphics.images_by_id[7].data == b"\xff\x00\x00"

        pymux.stop()


async def test_a_paused_mirror_gets_what_changed_on_resume(pymux):
    pane, owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        owner.feed_output("one\r\ntwo\r\n")
        await converge(client_end, sink, owner)

        ask(client_end, Packet.MIRROR_PAUSE, pane)
        with fair_anyio.fail_after(5):
            while not source_of(connection).paused:
                await anyio.sleep(0.01)
        owner.feed_output("\x1b[2J\x1b[Hwhile nobody watched")
        owner.resize_screen(5, 25)

        # Only the frame on resume can bring the peer to this page.
        ask(client_end, Packet.MIRROR_RESUME, pane)
        await converge(client_end, sink, owner)

        pymux.stop()


async def test_a_slow_link_holds_one_frame_and_sends_the_newest_page(pymux):
    pane, owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)

        # Nothing reads the link while these go in.
        for number in range(50):
            owner.feed_output("line %d of a program that writes fast\r\n" % number)
        frames = 0
        with fair_anyio.fail_after(5):
            while picture(sink.control) != picture(owner):
                packet = await client_end.read()
                frames += packet.get(Field.CMD) == Packet.MIRROR_FRAME
                sink.take(packet)
        assert frames <= 2

        owner.feed_output("live again")
        await converge(client_end, sink, owner)

        pymux.stop()


async def test_a_mirror_has_a_connection_of_its_own_that_a_stalled_link_holds_up_not(pymux):
    "Lillecarl/pyterm#1135."
    pane, owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        assert client_end.beside == [PANE_LABEL]

        flowing = anyio.Event()
        write_encoded = connection.write_encoded

        async def stalled(encoded, compress_after=False, for_time=False):
            await flowing.wait()
            await write_encoded(encoded, compress_after, for_time)

        connection.write_encoded = stalled
        owner.feed_output("while the link stalls")
        await converge(client_end, sink, owner)
        flowing.set()

        pymux.stop()


async def test_a_mirror_started_again_sends_the_whole_page_on_a_new_connection(pymux):
    pane, owner = the_control(pymux)
    owner.feed_output("the first page\r\n")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        await converge(client_end, a_peer(), owner)
        ask(client_end, Packet.MIRROR_STOP, pane)
        ask(client_end, Packet.MIRROR, pane)
        with fair_anyio.fail_after(5):
            while len(client_end.beside) < 2:
                await anyio.sleep(0.01)
        # Only a whole page brings a peer with nothing to this one.
        await converge(client_end, a_peer(), owner)

        pymux.stop()


async def test_a_stalled_link_holds_up_no_tree(pymux):
    """
    The tree goes on a keyed pipe of its own, so a link that takes
    nothing still lets the newest tree through, and a key on the link
    waits behind no tree. An owner that queued a tree for each command a
    peer ran made keys there wait seconds.
    """
    pane, _owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        client_end.write_nowait(encode_json({Field.CMD: Packet.WATCH}))
        link = connection.peer
        with fair_anyio.fail_after(5):
            while link is None or not link.watching:
                await anyio.sleep(0.01)
                link = connection.peer

        # The wire takes nothing while these go in.
        flowing = anyio.Event()
        write_encoded = connection.write_encoded

        async def stalled(encoded, compress_after=False):
            await flowing.wait()
            await write_encoded(encoded, compress_after)

        connection.write_encoded = stalled
        (session,) = pymux.sessions
        for number in range(20):
            session.name = "renamed %d" % (number,)
            link.answer()
            await anyio.sleep(0.06)

        with fair_anyio.fail_after(5):
            while True:
                packet = await client_end.read()
                if packet.get(Field.CMD) == Packet.TREE:
                    names = [row["session_name"] for row in packet[Field.ROWS]["sessions"]]
                    if names == ["renamed 19"]:
                        break
        assert not flowing.is_set()
        flowing.set()
        pymux.stop()


async def test_the_owner_takes_the_peer_sizes_off_the_tree_pipe(pymux):
    "The peer puts the room each window has there on the tree's keyed pipe, and the owner lays the window out for it."
    pane, _owner = the_control(pymux)

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        with fair_anyio.fail_after(5):
            while connection.peer is None or client_end.keyed is None:
                await anyio.sleep(0.01)
        link, keyed = connection.peer, client_end.keyed
        (session,) = pymux.sessions
        (window,) = session.arrangement.windows
        window_id = int(window.window_id)
        keyed.put(
            SIZES_KEY,
            encode_value({Field.CMD: Packet.PEER_SIZES, Field.SIZES: [[window_id, 11, 33]]}, compress=False),
        )
        with fair_anyio.fail_after(5):
            while link not in pymux.planes.peer_rooms:
                await anyio.sleep(0.01)
        assert pymux.planes.peer_rooms[link] == {window.window_id: Size(rows=11, columns=33)}
        assert window.peer_watched

        keyed.put(SIZES_KEY, encode_value({Field.CMD: Packet.PEER_SIZES, Field.SIZES: []}, compress=False))
        with fair_anyio.fail_after(5):
            while link in pymux.planes.peer_rooms:
                await anyio.sleep(0.01)
        assert not window.peer_watched
        pymux.stop()


async def test_a_peer_drives_the_pane_in_the_modes_the_program_set(pymux):
    "The owner encodes: application cursor keys, a bracketed paste and an SGR mouse report."
    pane, owner = the_control(pymux)
    typed: list[str] = []
    owner.process.write_input = typed.append
    owner.feed_output("\x1b[?1h\x1b[?2004h\x1b[?1000;1006h")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        ask(client_end, Packet.MIRROR_KEY, pane, data="\x1b[A", **{Field.KEY_PROFILE: {"menu": True}})
        ask(client_end, Packet.MIRROR_PASTE, pane, data="pasted")
        ask(client_end, Packet.MIRROR_MOUSE, pane, mouse={"action": 1, "column": 3, "row": 1})
        with fair_anyio.fail_after(5):
            while len(typed) < 3:
                await anyio.sleep(0.01)
        assert typed == ["\x1bOA", "\x1b[200~pasted\x1b[201~", "\x1b[<0;4;2M"]

        pymux.stop()


async def test_a_reply_from_the_peer_reaches_the_program_as_it_is(pymux):
    "Under the kitty keyboard protocol a key would be encoded again; a reply is not a key."
    pane, owner = the_control(pymux)
    typed: list[str] = []
    owner.process.write_input = typed.append
    owner.feed_output("\x1b[>31u")
    reply = "\x1b]99;i=1;\x1b\\"

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        ask(client_end, Packet.MIRROR_WRITE, pane, data=reply)
        with fair_anyio.fail_after(5):
            while not typed:
                await anyio.sleep(0.01)
        assert typed == [reply]

        pymux.stop()


def shows(sink: MirrorSink, text: str) -> bool:
    return any(text in row for row in picture(sink.control)[0])


async def until(client_end, sink: MirrorSink, seen) -> list[Message]:
    "Apply what the link sends until `seen()` holds, and give what was not a frame."
    others = []
    with fair_anyio.fail_after(5):
        while not seen():
            packet = await client_end.read()
            if packet.get(Field.CMD) == Packet.MIRROR_FRAME:
                sink.take(packet)
            else:
                others.append(packet)
    return others


#: Page up, in either table of copy mode's keys.
PAGE_UP = "\x1b[5~"


async def test_copy_mode_of_a_mirror_runs_on_the_owner_and_reads_its_history(pymux):
    pane, owner = the_control(pymux)
    owner.feed_output("".join("line %d\r\n" % number for number in range(40)))
    pymux.handle_command("set-option -g mode-keys emacs")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        assert not shows(sink, "line 0 ")

        ask(client_end, Packet.MIRROR_COPY, pane)
        # A page up moves by the window as last drawn, so a person sees
        # each page before the next.
        with fair_anyio.fail_after(5):
            while not shows(sink, "line 0 "):
                ask(client_end, Packet.MIRROR_KEY, pane, data=PAGE_UP)
                packet = await client_end.read()
                while packet.get(Field.CMD) != Packet.MIRROR_FRAME:
                    packet = await client_end.read()
                sink.take(packet)

        ask(client_end, Packet.MIRROR_KEY, pane, data="q")
        with fair_anyio.fail_after(5):
            while source_of(connection).copying is not None:
                await anyio.sleep(0.01)
        await converge(client_end, sink, owner)

        pymux.stop()


async def test_a_forwarded_copy_mode_command_acts_in_the_peers_copy_mode(pymux):
    "`send-keys -X` typed at the peer runs here (`mirror.forward`), in the copy mode that peer reads."
    pane, owner = the_control(pymux)
    owner.feed_output("\x1b]133;A\x07$ one\r\nout\r\n\x1b]133;A\x07$ two\r\nout\r\n")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        ask(client_end, Packet.MIRROR_COPY, pane)
        source = source_of(connection)
        await until(client_end, sink, lambda: source.copying is not None and source.copying.place is not None)
        opened_at = source.copying.place

        token = current_answer.set(Answer(forwarded=True))
        try:
            send_keys(pymux, Namespace(X=True, keys=["previous-prompt"], target_pane="%%%d" % pane.pane_id))
        finally:
            current_answer.reset(token)
        assert source.copying.place != opened_at

        pymux.stop()


async def test_what_a_peer_copies_in_copy_mode_goes_to_the_peer(pymux):
    pane, owner = the_control(pymux)
    owner.feed_output("the words to copy\r\n")
    # The keys are tmux's emacs table, whatever $EDITOR says.
    pymux.handle_command("set-option -g mode-keys emacs")

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)

        ask(client_end, Packet.MIRROR_COPY, pane)
        await until(client_end, sink, lambda: source_of(connection).copying is not None)
        # To the top, a selection, to the end of the line, and copy.
        for key in (PAGE_UP, "\x00", "\x05", "\x17"):
            ask(client_end, Packet.MIRROR_KEY, pane, data=key)
        copied = []
        with fair_anyio.fail_after(5):
            while not copied:
                packet = await client_end.read()
                if packet.get(Field.CMD) == Packet.MIRROR_COPIED:
                    copied.append(packet[Field.DATA])
        assert copied == ["the words to copy"]

        pymux.stop()


async def test_a_copy_from_the_owner_fills_the_paste_buffer_at_the_peer(pymux):
    link = Peer(pymux, "owner")
    link._take({Field.CMD: Packet.MIRROR_COPIED, Field.PANE_ID: 1, Field.DATA: "copied there"})
    assert pymux.clipboard.get_data().text == "copied there"


async def test_the_wheel_over_a_program_that_wants_no_mouse_opens_copy_mode_on_the_owner(pymux):
    pane, owner = the_control(pymux)
    owner.feed_output("".join("line %d\r\n" % number for number in range(40)))

    async with pymux.running():
        connection, client_end = open_link(pymux, pane)
        sink = a_peer()
        await converge(client_end, sink, owner)
        ask(client_end, Packet.MIRROR_MOUSE, pane, mouse={"action": int(MouseAction.WHEEL_UP), "column": 1, "row": 1})
        await until(client_end, sink, lambda: not shows(sink, "line 39"))
        assert source_of(connection).copying is not None

        pymux.stop()


async def test_a_pane_nobody_has_is_refused(pymux):
    async with pymux.running():
        server_end, client_end = connect_in_memory()
        ServerConnection(pymux, server_end)
        client_end.write_nowait(encode_json(HELLO))
        client_end.write_nowait(encode_json({Field.CMD: Packet.MIRROR, Field.PANE_ID: 99999}))
        with fair_anyio.fail_after(5):
            packet = await client_end.read()
            while packet[Field.CMD] == Packet.PEER_ACCEPTED:
                packet = await client_end.read()
        assert packet[Field.CMD] == Packet.MIRROR_REFUSED
        assert packet[Field.PANE_ID] == 99999

        pymux.stop()


@pytest.mark.parametrize(
    ("hello", "side"),
    [
        ({Field.CMD: Packet.PEER}, "the server that connects"),
        ({**HELLO, Field.VERSION: PEER_VERSION + 5, Field.OLDEST: PEER_VERSION + 1}, "the server on"),
    ],
    ids=["a peer older than any version", "a peer that left this version behind"],
)
async def test_a_peer_of_no_common_version_is_told_which_side_to_upgrade(pymux, hello, side):
    async with pymux.running():
        server_end, client_end = connect_in_memory()
        ServerConnection(pymux, server_end)
        client_end.write_nowait(encode_json(hello))
        with fair_anyio.fail_after(5):
            packet = await client_end.read()
        assert packet[Field.CMD] == Packet.PEER_REFUSED
        assert packet[Field.ERROR].startswith("upgrade pymux on " + side)

        pymux.stop()


async def test_a_peer_names_the_side_to_upgrade_from_the_owners_answer(pymux):
    link = Peer(pymux, "owner")
    assert link._refusal({Field.CMD: Packet.TREE}).startswith("upgrade pymux on owner"), "an owner too old to say"
    assert link._refusal({Field.CMD: Packet.PEER_REFUSED, Field.ERROR: "upgrade pymux on here"}) == (
        "upgrade pymux on here"
    )
    left_behind = {Field.CMD: Packet.PEER_ACCEPTED, Field.VERSION: PEER_VERSION + 2, Field.OLDEST: PEER_VERSION + 1}
    assert link._refusal(left_behind).startswith("upgrade pymux on this server")
    assert not link.accepted
    assert link._refusal({Field.CMD: Packet.WIRE}) is None
    assert link._refusal({Field.CMD: Packet.PEER_ACCEPTED, Field.VERSION: PEER_VERSION}) is None
    assert link.accepted


@pytest.mark.parametrize(
    ("version", "oldest", "upgrade"),
    [
        (PEER_VERSION, OLDEST_PEER_VERSION, None),
        (None, None, "there"),
        (OLDEST_PEER_VERSION - 1, OLDEST_PEER_VERSION - 1, "there"),
        (PEER_VERSION + 3, PEER_VERSION + 1, "here"),
        (PEER_VERSION + 3, OLDEST_PEER_VERSION, None),
    ],
)
def test_two_versions_meet_or_name_the_side_to_upgrade(version, oldest, upgrade):
    assert peer_upgrade(version, oldest) == upgrade
