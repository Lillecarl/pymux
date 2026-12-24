"""
One pymux server shows the sessions of another, over the other's
socket. Lillecarl/pyterm#761.

Two servers in one loop: the owner listens on a socket in the test's
directory, and the peer runs `connect` on it. A client on the peer
switches to the mirrored session; the panes it shows stream, keys typed
there reach the owner's programs, and the owner answers for the
terminal at the peer.
"""

from __future__ import annotations

import base64
import contextlib
import io
import logging
import socket
import sys
from types import SimpleNamespace
from urllib.parse import urlparse

import anyio
import anyio.abc
import apsw
import pytest
from fairclock import anyio as fair_anyio
from libpymux.protocol import Capability, Field, Packet, capabilities_in_common
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from pyte.keys.events import DEFAULT_KEY_PROFILE
from pyte.mouse import MouseAction, MouseBits, MouseButton, MouseInput
from pyte.osc import ColorBase
from pyte.sequences.file_transfer import Action, TransferCommand
from pyte.sequences.kitty_clipboard import ClipboardPacket
from session import Client
from test_drag_a_border import DRAG, PRESS, _drawn, _mouse
from test_kittys_clipboard import PNG as KITTY_PNG
from test_kittys_clipboard import WRITE as KITTY_WRITE
from test_kittys_clipboard import b64 as kitty_b64
from test_kittys_clipboard import hear_the_pane
from test_kittys_clipboard import osc as kitty_osc
from test_snapshot import _Copied
from test_ssh_client import create_ssh_server
from test_the_link_comes_back import restart_as_an_exec

from pymux.answer import Answer, current_answer
from pymux.client import reconnect as reconnect_module
from pymux.client import relink
from pymux.commands import CommandScope, Target, add_command, add_target, handle_command, parser_tree
from pymux.commands.set_option import find_option
from pymux.connection import server as server_module
from pymux.core import kitty_transfers
from pymux.core.forwarding import with_port
from pymux.core.main import Pymux
from pymux.core.rich_clipboard import RichClipboardData
from pymux.core.snapshot.read import load, start
from pymux.core.snapshot.write import save
from pymux.core.upgrade import welcome_back
from pymux.enums import Clipboard, MessageRow, WindowSize
from pymux.format import format_pymux_string
from pymux.layout.geometry import plan_of, room_for_panes
from pymux.mirror import link as mirror_link
from pymux.mirror import peer as mirror_peer
from pymux.mirror.program import RemoteProgram
from pymux.mirror.tree import chosen_routes
from pymux.options.options import ALL_CLIENT_OPTIONS, Scope
from pymux.query import ask
from pymux.style.colors import theme_color_base
from pymux.terminals import PeerTerminal

STAYS = '%s -c "import time; time.sleep(60)"' % (sys.executable,)


def rows_of(control) -> list[str]:
    screen = control.screen
    return ["".join(screen.page.data_buffer[y][x].char for x in range(screen.columns)) for y in range(screen.lines)]


async def until(condition, what: str, seen=None) -> None:
    """
    Wait for `condition`, which the other server's packets make true. `seen` says what was there instead.
    Five seconds of fair time: every server of a test runs in its one loop, and a loaded machine
    held a test's loop still for 1.9 s. Lillecarl/pyterm#1000.
    """
    try:
        with fair_anyio.fail_after(5):
            while not condition():
                await anyio.sleep(0.01)
    except TimeoutError:
        raise AssertionError("never: %s%s" % (what, "" if seen is None else "; saw %r" % (seen(),))) from None


@pytest.fixture(autouse=True)
def the_probe_does_not_leave_this_machine(monkeypatch):
    "A link that is gone probes the internet for its notice; here it answers at once."

    async def answers(*arguments, **keywords):
        return True

    monkeypatch.setattr(reconnect_module, "internet_reachable", answers)


@pytest.fixture
async def two_servers(tmp_path):
    "The owner, and a peer with one client attached to its own session."
    owner = Pymux()
    owner.options.test_mode = True
    owner.serving.listen_on_socket(str(tmp_path / "owner.sock"))
    peer = Pymux()
    peer.options.test_mode = True
    # So the owner can link back, and the peer to itself.
    peer.serving.listen_on_socket(str(tmp_path / "peer.sock"))
    async with owner.running(), peer.running():
        # Started, so the first command from the peer opens no window.
        owner.startup_command = STAYS
        await owner.startup()
        await peer.panes.create_window(STAYS)
        output = Vt100_Output(stdout=io.StringIO(), get_size=lambda: Size(rows=24, columns=80))
        with create_pipe_input() as pipe:
            client = peer.add_client(
                output=output,
                input=pipe,
                color_depth=ColorDepth.DEPTH_8_BIT,
                client=Client("here", None, peer, "/dev/pts/8"),
            )
            try:
                yield owner, peer, client
            finally:
                for mux in (owner, peer):
                    for pane in list(mux.panes_by_id.values()):
                        process = getattr(pane, "process", None)
                        if process is not None and not process.is_terminated:
                            process.kill()
                peer.stop()
                owner.stop()


async def shown_here(owner, peer, client, link=None):
    """
    Connect the peer to the owner and put the client on the mirrored
    session. Answers the owner's active pane and its mirror here.
    `link` is a link made already, which `connect` would not make.
    """
    there = owner.arrangement.get_active_window().active_pane
    if link is None:
        peer.handle_command("connect %s" % (owner.socket_name,))
        (link,) = peer.peers.by_address.values()
    else:
        link.watch()
    await until(lambda: there.pane_id in link.tree.panes, "the owner's sessions arrive")
    (session,) = [session for session in peer.sessions if session.remote is not None]
    peer.attach_client_to(client, session)
    peer.invalidate()
    return there, link.tree.panes[there.pane_id]


@contextlib.contextmanager
def as_a_stale_tree(tree):
    """
    Write a mirror as a tree does: how a test makes the two servers
    disagree, as a tree still on its way leaves them. Nothing else may
    write what a tree carries (`core.tree_owned`).
    """
    tree._updating = True
    try:
        yield
    finally:
        tree._updating = False


@contextlib.contextmanager
def a_client_watching(mux, pane):
    """
    A client on `mux` that looks at `pane`, a mirror. A `seen(True)` by
    hand lasts until the next redraw there, whose sync asks the clients
    and finds none: under six suites C told B to pause before the copy
    place came. Lillecarl/pyterm#1000.
    """
    output = Vt100_Output(stdout=io.StringIO(), get_size=lambda: Size(rows=24, columns=80))
    with create_pipe_input() as pipe:
        client = mux.add_client(
            output=output,
            input=pipe,
            color_depth=ColorDepth.DEPTH_8_BIT,
            client=Client("watching", None, mux, "/dev/pts/9"),
        )
        (session,) = [
            session for session in mux.sessions if any(pane in window.panes for window in session.arrangement.windows)
        ]
        mux.attach_client_to(client, session)
        mux.invalidate()
        yield client


async def test_both_sides_of_a_link_hold_the_capabilities_both_named(two_servers):
    "Lillecarl/pyterm#961."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    (here,) = peer.peers.by_address.values()
    (there,) = owner.peer_links()
    # A unix socket carries no forward, so no browser. Lillecarl/pyterm#976, Lillecarl/pyterm#1068.
    assert here.capabilities == there.capabilities == frozenset(Capability) - {Capability.FORWARDS, Capability.BROWSERS}


async def test_a_capability_the_peer_does_not_name_is_not_used(two_servers, monkeypatch):
    "A side names what it has, and the other uses no more. Lillecarl/pyterm#961."
    owner, peer, client = two_servers
    monkeypatch.setattr(mirror_peer, "capabilities_named", lambda: [Capability.PINGS.value])
    await shown_here(owner, peer, client)
    (there,) = owner.peer_links()
    assert there.capabilities == {Capability.PINGS}
    assert not there.can(Capability.FILES)


def test_a_side_that_names_nothing_has_what_its_version_reached():
    "A build from before names, which has every capability its version had. Lillecarl/pyterm#961."
    assert capabilities_in_common(4, None) == {Capability.IMAGES_BY_HASH, Capability.PINGS, Capability.WINDOWS}
    assert capabilities_in_common(1, None) == frozenset()
    # These came after names, so no version implies them. Lillecarl/pyterm#976, #988, #992, #1068, #1094.
    assert capabilities_in_common(13, None) == frozenset(Capability) - {
        Capability.FORWARDS,
        Capability.PLUGIN_MESSAGES,
        Capability.CLIPBOARD_READS,
        Capability.BROWSERS,
        Capability.POLKIT,
    }
    assert capabilities_in_common(13, ["files", "a-name-nobody-knows"]) == {Capability.FILES}


async def test_a_session_there_shows_here(two_servers):
    owner, peer, client = two_servers
    there = owner.arrangement.get_active_window().active_pane
    owner_control = there.terminal.terminal_control
    owner_control.resize_screen(6, 30)
    owner_control.feed_output("hello from there\r\n")
    typed: list[str] = []
    owner_control.process.write_input = typed.append

    there, here = await shown_here(owner, peer, client)
    assert here_session(peer).name == "%s/%s" % (socket.gethostname().partition(".")[0], owner.sessions[0].name)
    assert isinstance(here.process, RemoteProgram)
    control = here.terminal.terminal_control

    await until(lambda: rows_of(control) == rows_of(owner_control), "the mirror shows the owner's screen")
    owner_control.feed_output("and more")
    await until(lambda: rows_of(control) == rows_of(owner_control), "the mirror follows the owner")

    control.process.write_input("ls\r")
    await until(lambda: typed == ["ls\r"], "a key typed here reaches the program there")


async def test_the_palette_a_program_there_set_reaches_the_mirror(two_servers):
    "The cells name a colour by number; the entries behind it follow. Lillecarl/pyterm#924."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    control = here.terminal.terminal_control

    def entries():
        palette = control.screen.colors.program_palette()
        return None if palette is None else palette.entries

    there.terminal.terminal_control.feed_output("\x1b]4;1;rgb:ff/00/ff\x1b\\\x1b[31mred")
    await until(lambda: entries() == ((1, "#ff00ff"),), "the entry reaches the mirror", entries)

    # This side's option decides, as for a pane of its own.
    assert control._program_palette() is None
    peer.handle_command("set-option -g allow-program-palette on")
    assert control._program_palette().words == {1: "#ff00ff"}

    there.terminal.terminal_control.feed_output("\x1b]104\x1b\\")
    await until(lambda: entries() is None, "the reset reaches the mirror", entries)


async def test_the_program_status_there_reaches_the_terminal_here(two_servers):
    "OSC 7501 records cross whole, and a prompt there takes the work here too. Lillecarl/pyterm#930."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    statuses = here.screen.program_status

    def held():
        return {id: record.state for id, record in statuses.records.items()}

    there.terminal.terminal_control.feed_output("\x1b]7501;state=working:app=claude-code\x1b\\")
    there.terminal.terminal_control.feed_output("\x1b]7501;state=done:id=job\x1b\\")
    await until(lambda: held() == {"": "working", "job": "done"}, "the records reach the mirror", held)
    assert peer.terminals.program_status()["pane%d" % here.pane_id].endswith(":app=claude-code")

    there.terminal.terminal_control.feed_output("\x1b]133;A\x1b\\")
    await until(lambda: held() == {"job": "done"}, "the prompt takes the work here", held)


async def test_a_copy_in_a_pane_there_reaches_the_clipboard_here(two_servers):
    "The owner passes the OSC on; the peer serves it under its own set-clipboard, though nobody looks at the pane."
    owner, peer, client = two_servers
    owner.options.set_clipboard = Clipboard.OFF
    peer.options.set_clipboard = Clipboard.ON
    there, here = await shown_here(owner, peer, client)
    own = next(session for session in peer.sessions if session.remote is None)
    peer.attach_client_to(client, own)
    peer.invalidate()

    payload = base64.b64encode(b"copied there").decode("ascii")
    there.terminal.terminal_control.feed_output("\x1b]52;c;%s\x07" % payload)
    await until(
        lambda: peer.clipboard.get_data().text == "copied there",
        "the copy reaches the paste buffer here",
        lambda: peer.clipboard.get_data().text,
    )


async def test_a_copy_that_names_no_pane_there_reaches_the_person_here(two_servers):
    "A pane's wl-copy there, with nobody attached there: the person who looks through this peer gets it."
    owner, peer, client = two_servers
    owner.options.set_clipboard = Clipboard.ON
    peer.options.set_clipboard = Clipboard.ON
    await shown_here(owner, peer, client)
    owner.outward.write_user_clipboard("wl-copied there")
    await until(
        lambda: peer.clipboard.get_data().text == "wl-copied there",
        "the copy reaches the paste buffer here",
        lambda: peer.clipboard.get_data().text,
    )


async def test_a_kitty_copy_in_a_pane_there_reaches_the_paste_buffer_here_whole(two_servers):
    "Every MIME type of an OSC 5522 write, not only its text. Lillecarl/pyterm#904."
    owner, peer, client = two_servers
    owner.options.set_clipboard = Clipboard.ON
    peer.options.set_clipboard = Clipboard.ON
    there, _ = await shown_here(owner, peer, client)

    there.terminal.terminal_control.feed_output(KITTY_WRITE)
    await until(
        lambda: isinstance(peer.clipboard.get_data(), RichClipboardData),
        "the write reaches the paste buffer here",
        lambda: peer.clipboard.get_data().text,
    )
    data = peer.clipboard.get_data()
    assert data.text == "hello"
    assert data.types == {"text/plain": b"hello", "UTF8_STRING": b"hello", "image/png": KITTY_PNG}


async def test_a_kitty_read_in_a_pane_there_asks_the_terminal_here(two_servers, monkeypatch):
    "The person who pastes is at the peer: its terminal answers, and the answer reaches the pane. Lillecarl/pyterm#904."
    owner, peer, client = two_servers
    owner.options.set_clipboard = Clipboard.ON
    peer.options.set_clipboard = Clipboard.ON
    there, _ = await shown_here(owner, peer, client)
    monkeypatch.setattr(client.client.replies, "kitty_clipboard", True, raising=False)
    told: list[str] = []
    monkeypatch.setattr(client.client, "forward_osc", told.append)
    heard = hear_the_pane(there)

    there.terminal.terminal_control.feed_output(kitty_osc("type=read:id=nvim;%s" % (kitty_b64("text/plain"),)))
    await until(lambda: any("type=read:" in sequence for sequence in told), "the terminal here is asked", lambda: told)
    (asked,) = told
    our_id = ClipboardPacket.parse(asked).id

    data = "type=read:status=DATA:id=%s:mime=%s;%s" % (our_id, kitty_b64("text/plain"), kitty_b64("copied here"))
    for packet in ("type=read:status=OK:id=" + our_id, data, "type=read:status=DONE:id=" + our_id):
        peer.rich_clipboard.terminal_said(client.client, packet)
    await until(lambda: len(heard) == 3, "the answer reaches the pane there", lambda: heard)
    assert heard == [
        kitty_osc("type=read:status=OK:id=nvim"),
        kitty_osc("type=read:status=DATA:id=nvim:mime=%s;%s" % (kitty_b64("text/plain"), kitty_b64("copied here"))),
        kitty_osc("type=read:status=DONE:id=nvim"),
    ]


async def test_kitty_paste_events_reach_a_pane_there_and_its_read_comes_back_here(two_servers, monkeypatch):
    """
    The pane set ?5522 there: the terminal here is told, its paste event
    reaches the program, and the read under the event's password asks
    this terminal again, though a client there was used later.
    Lillecarl/pyterm#904.
    """
    owner, peer, client = two_servers
    owner.options.set_clipboard = Clipboard.ON
    peer.options.set_clipboard = Clipboard.ON
    there, _ = await shown_here(owner, peer, client)
    typed: list[str] = []
    monkeypatch.setattr(there.terminal.terminal_control.process, "write_input", typed.append)
    connection = client.client
    monkeypatch.setattr(connection.replies, "kitty_clipboard", True, raising=False)
    told: list[str] = []
    monkeypatch.setattr(connection, "forward_osc", told.append)
    raw: list[str] = []
    monkeypatch.setattr(connection, "write_output_raw", raw.append, raising=False)
    monkeypatch.setattr(connection, "flush_output", lambda: None, raising=False)

    there.terminal.terminal_control.feed_output("\x1b[?5522h")

    def told_to_send_events():
        peer.rich_clipboard.sync_paste_events(client)
        return "\x1b[?5522h" in raw

    await until(told_to_send_events, "the terminal here is told to send paste events", lambda: raw)

    event = [
        "type=read:status=OK:pw=%s" % kitty_b64("once"),
        "type=read:status=DATA:mime=%s:pw=%s;%s" % (kitty_b64("."), kitty_b64("once"), kitty_b64("text/plain")),
        "type=read:status=DONE:pw=%s" % kitty_b64("once"),
    ]
    for packet in event:
        peer.rich_clipboard.terminal_said(connection, packet)
    await until(
        lambda: "".join(typed) == "".join(map(kitty_osc, event)), "the event reaches the program", lambda: typed
    )

    output = Vt100_Output(stdout=io.StringIO(), get_size=lambda: Size(rows=24, columns=80))
    with create_pipe_input() as pipe:
        theirs = owner.add_client(
            output=output,
            input=pipe,
            color_depth=ColorDepth.DEPTH_8_BIT,
            client=Client("there", None, owner, "/dev/pts/9"),
        )
        monkeypatch.setattr(theirs.client.replies, "kitty_clipboard", True, raising=False)
        asked_there: list[str] = []
        monkeypatch.setattr(theirs.client, "forward_osc", asked_there.append)
        owner.client_was_used(theirs)

        read = "type=read:id=p:pw=%s;%s" % (kitty_b64("once"), kitty_b64("text/plain"))
        there.terminal.terminal_control.feed_output(kitty_osc(read))
        await until(
            lambda: any(":pw=" in sequence for sequence in told), "the read asks the terminal here", lambda: told
        )
        assert asked_there == []


#: Two machine ids, as kitty hashes them, so the test can tell whose was sent.
OWNERS_MACHINE = "1:" + "1" * 64
PEERS_MACHINE = "1:" + "2" * 64


def dnd(param: str) -> str:
    return "\x1b]72;%s\x1b\\" % param


async def kitty_here(owner, peer, client, monkeypatch):
    """
    The mirror shown on a client whose terminal speaks kitty's drag and
    drop. Answers the owner's pane, its mirror, where the client drew
    the mirror, what the owner's program hears and what the terminal is sent.
    """
    owner.drag_and_drop.machine_id = OWNERS_MACHINE
    peer.drag_and_drop.machine_id = PEERS_MACHINE
    there, here = await shown_here(owner, peer, client)
    heard: list[str] = []
    monkeypatch.setattr(there.terminal.screen, "write_process_input", heard.append)
    role = client.client
    raw: list[str] = []
    monkeypatch.setattr(role, "write_output_raw", raw.append, raising=False)
    monkeypatch.setattr(role, "flush_output", lambda: None, raising=False)
    peer.drag_and_drop.terminal_said(role, "t=q")
    await until(lambda: here in _drawn(client), "the mirror is drawn")
    return there, here, client.layout_manager.pane_write_positions[here], heard, raw


async def test_a_drop_here_reaches_the_registered_program_there(two_servers, monkeypatch):
    "Its moves, its drop and its data reach the program, and the program's answers this terminal. Lillecarl/pyterm#905."
    owner, peer, client = two_servers
    there, here, at, heard, raw = await kitty_here(owner, peer, client, monkeypatch)
    connection = client.client
    program = there.terminal.terminal_control

    program.feed_output(dnd("t=a:i=7;text/x-mine"))
    await until(
        lambda: "text/x-mine" in "".join(raw), "the terminal here registers for the program's type", lambda: raw
    )

    cell = "x=%d:y=%d" % (at.xpos + 2, at.ypos + 1)
    peer.drag_and_drop.terminal_said(connection, "t=m:%s:X=0:Y=0:o=3;text/plain text/x-mine" % cell)
    await until(lambda: heard, "the move reaches the program there")
    assert heard == [dnd("t=m:x=2:y=1:X=0:Y=0:o=3:i=7;text/plain text/x-mine")]
    # The program named no machine, so it runs on the owner's.
    assert dnd("t=a:x=1;" + OWNERS_MACHINE) in raw
    heard.clear()

    program.feed_output(dnd("t=m:o=1:i=7;text/x-mine"))
    await until(
        lambda: dnd("t=m:x=0:y=0:X=0:Y=0:o=1;text/x-mine") in raw, "its answer reaches the terminal", lambda: raw
    )

    peer.drag_and_drop.terminal_said(connection, "t=M:%s:X=0:Y=0:o=3;text/plain text/x-mine" % cell)
    program.feed_output(dnd("t=r:x=2:i=7"))
    await until(lambda: dnd("t=r:x=2") in raw, "its request reaches the terminal", lambda: raw)
    peer.drag_and_drop.terminal_said(connection, "t=r:x=2;aGk=")
    peer.drag_and_drop.terminal_said(connection, "t=r:x=2")
    await until(lambda: len(heard) == 3, "the drop and its data reach the program", lambda: heard)
    assert heard == [
        dnd("t=M:x=2:y=1:X=0:Y=0:o=3:i=7;text/plain text/x-mine"),
        dnd("t=r:x=2:i=7;aGk="),
        dnd("t=r:x=2:i=7"),
    ]

    program.feed_output(dnd("t=r:o=1:i=7"))
    await until(lambda: dnd("t=r:o=1") in raw, "the end of the drop reaches the terminal", lambda: raw)
    assert owner.drag_and_drop._peer_drops == {}


async def terminal_here(owner, peer, client, monkeypatch):
    """
    The mirror shown on a client whose terminal takes kitty's file
    transfer. Answers the owner's pane, what its program hears, what the
    terminal is sent, and the packets the client is sent.
    """
    there, _here = await shown_here(owner, peer, client)
    heard: list[str] = []
    monkeypatch.setattr(there.terminal.screen, "write_process_input", heard.append)
    connection = client.client.connection
    raw: list[str] = []
    monkeypatch.setattr(client.client, "write_output_raw", raw.append, raising=False)
    monkeypatch.setattr(client.client, "flush_output", lambda: None, raising=False)
    packets: list[dict] = []
    monkeypatch.setattr(connection, "send_packet", packets.append, raising=False)
    ALL_CLIENT_OPTIONS["file-transfer"].set_value(peer, "passthrough", target=client)
    return there, heard, raw, packets


async def test_a_file_transfer_there_is_answered_by_the_terminal_here(two_servers, monkeypatch):
    "A mirrored pane's session goes to the peer's terminal, and its answers back. Lillecarl/pyterm#914."
    owner, peer, client = two_servers
    there, heard, raw, _packets = await terminal_here(owner, peer, client, monkeypatch)
    send = TransferCommand(Action.SEND, id="s1")
    there.terminal.terminal_control.feed_output(str(send))
    await until(lambda: str(send) in raw, "the session reaches the terminal here", lambda: raw)

    ok = TransferCommand(Action.STATUS, id="s1", status="OK")
    peer.kitty_transfers.terminal_said(client.client.connection, ok.param())
    await until(lambda: heard, "the terminal's answer reaches the program there", lambda: heard)
    assert heard == [str(ok)]


async def test_the_pace_of_a_transfer_there_is_the_owners_to_say(two_servers, monkeypatch):
    "The peer asks the owner when the program took a part, and answers its own client after."
    owner, peer, client = two_servers
    there, _heard, raw, packets = await terminal_here(owner, peer, client, monkeypatch)
    there.terminal.terminal_control.feed_output(str(TransferCommand(Action.SEND, id="s1")))
    await until(lambda: raw, "the session reaches the terminal here", lambda: raw)
    with fair_anyio.fail_after(5):
        await peer.kitty_transfers.taken(client.client.connection, "s1")
    assert {Field.CMD: Packet.KITTY_TRANSFER_TAKEN, Field.DATA: "s1"} in packets


async def test_a_terminal_here_waits_while_the_program_there_reads(two_servers, monkeypatch):
    "Past `HOLD_BYTES` the peer holds its terminal until the owner says the program took it. Lillecarl/pyterm#920."
    owner, peer, client = two_servers
    there, heard, raw, packets = await terminal_here(owner, peer, client, monkeypatch)
    there.terminal.terminal_control.feed_output(str(TransferCommand(Action.SEND, id="s1")))
    await until(lambda: raw, "the session reaches the terminal here", lambda: raw)
    data = TransferCommand(Action.DATA, id="s1", file_id="f1", data=b"x" * (2 * kitty_transfers.HOLD_BYTES))
    held = {Field.CMD: Packet.HOLD_INPUT}
    released = {Field.CMD: Packet.RELEASE_INPUT}
    async with anyio.create_task_group() as tasks:
        monkeypatch.setattr(
            client.client.connection, "spawn", lambda work: tasks.start_soon(lambda: work), raising=False
        )
        peer.kitty_transfers.terminal_said(client.client.connection, data.param())
        await until(lambda: released in packets, "the owner's answer lets the terminal go on", lambda: packets)
    assert packets.index(held) < packets.index(released)
    assert heard == [str(data)]
    assert peer.kitty_transfers._sessions, "a program that read keeps its session"


async def test_a_drag_a_program_there_offers_goes_through_the_terminal_here(two_servers, monkeypatch):
    "Lillecarl/pyterm#905."
    owner, peer, client = two_servers
    there, here, at, heard, raw = await kitty_here(owner, peer, client, monkeypatch)
    connection = client.client
    program = there.terminal.terminal_control

    program.feed_output(dnd("t=o:x=1:i=3"))
    await until(lambda: dnd("t=o:x=1;" + PEERS_MACHINE) in raw, "the terminal here offers drags", lambda: raw)

    peer.drag_and_drop.terminal_said(connection, "t=o:x=%d:y=%d:X=40:Y=40" % (at.xpos + 4, at.ypos + 2))
    await until(lambda: heard, "the gesture reaches the program there")
    assert heard == [dnd("t=o:x=4:y=2:X=40:Y=40:i=3")]
    assert dnd("t=o:x=1;" + OWNERS_MACHINE) in raw
    heard.clear()

    program.feed_output(dnd("t=o:o=1:i=3;text/plain") + dnd("t=p:x=0:i=3;aGk="))
    await until(lambda: dnd("t=p;aGk=") in raw, "its offer and data reach the terminal", lambda: raw)
    assert dnd("t=o:o=1;text/plain") in raw

    peer.drag_and_drop.terminal_said(connection, "t=e:x=4")
    await until(lambda: heard, "the end of the drag reaches the program")
    assert heard == [dnd("t=e:x=4:i=3")]
    assert owner.drag_and_drop._peer_drags == {}


async def test_a_drop_over_a_mirror_ends_here_when_the_link_goes(two_servers, monkeypatch):
    "The terminal is told nothing takes it, and the registration is back with the link. Lillecarl/pyterm#911."
    owner, peer, client = two_servers
    there, here, at, heard, raw = await kitty_here(owner, peer, client, monkeypatch)
    there.terminal.terminal_control.feed_output(dnd("t=a:i=7;text/x-mine"))
    await until(
        lambda: "text/x-mine" in "".join(raw), "the terminal here registers for the program's type", lambda: raw
    )
    peer.drag_and_drop.terminal_said(
        client.client, "t=m:x=%d:y=%d:X=0:Y=0:o=1;text/x-mine" % (at.xpos + 1, at.ypos + 1)
    )
    await until(lambda: heard, "the move reaches the program there")
    raw.clear()

    (link,) = links_of(owner)
    link.detach_and_close()
    await until(lambda: dnd("t=m:x=0:y=0:X=0:Y=0:o=0") in raw, "the terminal here hears nothing takes it", lambda: raw)
    await until(
        lambda: (
            [part for part in raw if part.startswith(dnd("t=a;")[:-2])][-1:]
            == [dnd("t=a;text/uri-list text/plain;charset=utf-8 text/plain text/x-mine")]
        ),
        "the terminal here registers for the program's type again",
        lambda: raw,
    )
    assert dnd("t=a;text/uri-list text/plain;charset=utf-8 text/plain") in raw


async def test_a_drop_on_a_pane_there_that_did_not_register_is_pasted(two_servers, monkeypatch):
    owner, peer, client = two_servers
    there, here, at, heard, raw = await kitty_here(owner, peer, client, monkeypatch)
    connection = client.client
    typed: list[str] = []
    monkeypatch.setattr(there.terminal.terminal_control.process, "write_input", typed.append)

    cell = "x=%d:y=%d" % (at.xpos + 1, at.ypos + 1)
    peer.drag_and_drop.terminal_said(connection, "t=M:%s:X=0:Y=0:o=3;text/plain" % cell)
    assert dnd("t=r:x=1") in raw
    peer.drag_and_drop.terminal_said(connection, "t=r:x=1;%s" % base64.b64encode(b"dropped here").decode())
    peer.drag_and_drop.terminal_said(connection, "t=r:x=1")
    await until(lambda: "dropped here" in "".join(typed), "the text is pasted there", lambda: typed)
    assert heard == []


async def test_a_pane_streams_only_while_seen(two_servers):
    "The client leaves for its own session: the mirror pauses, and catches up on its return."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    owner_control = there.terminal.terminal_control
    control = here.terminal.terminal_control
    (link,) = [connection.peer for connection in owner.connections if connection.peer is not None]
    await until(lambda: there.pane_id in link.sources, "the seen pane streams")

    own = next(session for session in peer.sessions if session.remote is None)
    peer.attach_client_to(client, own)
    peer.invalidate()
    await until(lambda: link.sources[there.pane_id].paused, "a pane nobody sees pauses")
    owner_control.feed_output("written meanwhile")
    assert "written meanwhile" not in "".join(rows_of(control))

    peer.attach_client_to(client, here_session(peer))
    peer.invalidate()
    await until(lambda: rows_of(control) == rows_of(owner_control), "the mirror catches up when seen again")


async def test_the_link_counts_what_crosses_it(two_servers):
    """
    `link_bytes_down` is every byte the owner wrote to the link, as the
    wire carried it. `client_bytes_down` counts the feed to the client
    here instead, which is not the network.
    """
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    there.terminal.terminal_control.feed_output("counted on the way\r\n")
    control = here.terminal.terminal_control
    await until(lambda: "counted on the way" in "".join(rows_of(control)), "the mirror follows the owner")
    (link,) = owner.peer_links()
    sent = link
    await until(
        lambda: peer.peers.bytes_down == sent.bytes_out,
        "every byte sent arrives",
        lambda: (peer.peers.bytes_down, sent.bytes_out),
    )
    assert peer.peers.bytes_up > 0
    counted = format_pymux_string(peer, "#{link_bytes_down} #{link_rate_down} #{link_rate_up}")
    assert counted.split()[0] == str(peer.peers.bytes_down)
    assert counted.split()[2] == "B/s"


async def test_the_owner_lays_out_at_the_size_of_the_peer(two_servers):
    """
    Nobody is attached to the owner, so the client at the peer decides
    the window's size. Both servers lay the window out from the same
    splits at that size, so the mirror's screen fills the box the peer
    draws it in.
    """
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    owner_window = owner.arrangement.get_active_window()
    (link,) = peer.peers.by_address.values()
    (mirror_window,) = link.tree.windows.values()

    await until(
        lambda: owner.planes.size(owner_window) == peer.planes.room(mirror_window),
        "the owner's window takes the room the peer has",
        lambda: (owner.planes.size(owner_window), peer.planes.room(mirror_window)),
    )
    await until(
        lambda: all(screen == box for screen, box in pane_sizes(peer, mirror_window).values()),
        "the mirror fills its box here",
        lambda: pane_sizes(peer, mirror_window),
    )


async def test_a_window_smaller_there_is_as_small_here(two_servers):
    """
    Something at the owner holds the window under the peer's room. The
    peer lays it out at the owner's size, so the room around it is the
    background, as for any client bigger than its window.
    Lillecarl/pyterm#932.
    """
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    owner_window = owner.arrangement.get_active_window()
    (link,) = peer.peers.by_address.values()
    (mirror_window,) = link.tree.windows.values()
    small = Size(rows=10, columns=40)
    owner_window.options.window_size = WindowSize.MANUAL
    owner_window.manual_size = small
    owner.invalidate()

    await until(
        lambda: peer.planes.size(mirror_window) == small,
        "the mirror takes the owner's size",
        lambda: peer.planes.size(mirror_window),
    )
    await until(
        lambda: all(screen == box for screen, box in pane_sizes(peer, mirror_window).values()),
        "the mirror fills its box here",
        lambda: pane_sizes(peer, mirror_window),
    )


def here_session(peer):
    (session,) = [session for session in peer.sessions if session.remote is not None]
    return session


def run_as(peer, client, line: str):
    "Run a line as the client at the peer does, and answer what is left to await."
    with set_app(client.app):
        return handle_command(peer, line)


async def test_a_split_here_splits_the_window_there(two_servers):
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    owner_window = owner.arrangement.get_active_window()
    (link,) = peer.peers.by_address.values()

    answer = run_as(peer, client, "split-window")
    assert answer is not None, "the command goes to the owner"
    await answer
    assert len(owner_window.panes) == 2, "the owner split the window the person is in"
    new = owner_window.active_pane
    await until(lambda: new.pane_id in link.tree.panes, "the tree brings the new pane")
    (mirror_window,) = link.tree.windows.values()
    await until(lambda: mirror_window.active_pane is link.tree.panes[new.pane_id], "the focus follows the owner")


def pane_sizes(mux, window) -> dict:
    "Each pane's screen, and the box the window's plan gives it."
    return {
        pane.pane_id: (
            (pane.terminal.terminal_control.screen.columns, pane.terminal.terminal_control.screen.lines),
            (rect.width, rect.height),
        )
        for slot, rect in plan_of(mux, window).rects.items()
        for pane in slot.panes
    }


async def test_a_split_here_lays_the_window_out_there_at_the_peers_size(two_servers):
    "A client bigger than the default: the owner's new pane and the old one both fill the peer's room."
    owner, peer, client = two_servers
    client.app.output.get_size = lambda: Size(rows=50, columns=200)
    peer.invalidate()
    there, here = await shown_here(owner, peer, client)
    owner_window = owner.arrangement.get_active_window()
    (link,) = peer.peers.by_address.values()
    (mirror_window,) = link.tree.windows.values()
    await until(
        lambda: owner.planes.size(owner_window) == peer.planes.room(mirror_window),
        "the owner's window takes the room the peer has",
        lambda: (owner.planes.size(owner_window), peer.planes.room(mirror_window)),
    )
    assert owner.planes.size(owner_window).columns == 200

    await run_as(peer, client, "split-window -h")
    await until(lambda: len(link.tree.panes) == 2, "the tree brings the new pane")
    await until(
        lambda: (
            all(screen == box for screen, box in pane_sizes(owner, owner_window).values())
            and owner.planes.size(owner_window).columns == 200
        ),
        "both panes there fill their boxes at the peer's size",
        lambda: (owner.planes.size(owner_window), pane_sizes(owner, owner_window)),
    )


async def test_a_new_window_here_is_laid_out_there_at_the_peers_size(two_servers):
    owner, peer, client = two_servers
    client.app.output.get_size = lambda: Size(rows=50, columns=200)
    peer.invalidate()
    await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()

    await run_as(peer, client, "new-window")
    await until(lambda: len(owner.arrangement.windows) == 2, "the owner opens the window")
    window = owner.arrangement.windows[-1]
    await until(
        lambda: (
            owner.planes.size(window).columns == 200
            and all(screen == box for screen, box in pane_sizes(owner, window).values())
        ),
        "the new pane there fills the peer's room",
        lambda: (owner.planes.size(window), pane_sizes(owner, window)),
    )


@pytest.mark.parametrize("default_size", [None, Size(rows=24, columns=80)], ids=["no-size", "new-session-x-y"])
async def test_a_window_the_peer_stops_watching_keeps_its_size_there(two_servers, default_size):
    "Looking away resizes nothing: the program keeps the size it had while somebody watched, though `-x -y` named one."
    owner, peer, client = two_servers
    owner.sessions[0].default_size = default_size
    client.app.output.get_size = lambda: Size(rows=50, columns=200)
    peer.invalidate()
    there, here = await shown_here(owner, peer, client)
    owner_window = owner.arrangement.get_active_window()
    (link,) = peer.peers.by_address.values()
    (mirror_window,) = link.tree.windows.values()
    await until(
        lambda: owner.planes.size(owner_window) == peer.planes.room(mirror_window),
        "the owner's window takes the room the peer has",
    )
    watched = owner.planes.size(owner_window)

    own = next(session for session in peer.sessions if session.remote is None)
    peer.attach_client_to(client, own)
    peer.invalidate()
    await until(lambda: not owner.planes.peer_rooms, "the peer stops watching")
    assert owner.planes.size(owner_window) == watched
    screen = there.terminal.terminal_control.screen
    assert screen.columns == watched.columns


async def test_a_window_the_peer_shows_is_seen_there(two_servers):
    "A mark the owner raised goes when a person at the peer looks, and none goes up while they do."
    owner, peer, client = two_servers
    owner_window = owner.arrangement.get_active_window()
    owner_window.bell = True
    there, here = await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    (mirror_window,) = link.tree.windows.values()
    await until(lambda: not owner_window.bell, "the owner's mark goes", seen=lambda: owner_window.bell)
    await until(lambda: not mirror_window.bell, "the mark here goes with it")

    assert not owner.arrangement.notify(owner_window, owner.apps)
    assert not owner_window.notified


async def test_a_drag_here_resizes_the_panes_there(two_servers):
    "The owner lays the window out, so the drag goes there as a resize. Lillecarl/pyterm#873."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    await run_as(peer, client, "split-window -h")
    await until(lambda: len(link.tree.panes) == 2, "the tree brings the new pane")
    owner_window = owner.arrangement.get_active_window()
    (mirror_window,) = link.tree.windows.values()
    left, right = mirror_window.panes
    await until(
        lambda: owner.planes.size(owner_window) == peer.planes.room(mirror_window),
        "the owner lays the window out at the peer's size",
    )
    drawn = _drawn(client)
    x, y = drawn[left].xpos + drawn[left].width, drawn[left].ypos + 1
    owner_left = owner.panes_by_id[left.process.pane_id]
    before = pane_sizes(owner, owner_window)[owner_left.pane_id][1][0]

    _mouse(client, PRESS, x, y)
    _mouse(client, DRAG, x - 5, y)
    _mouse(client, PRESS, x - 5, y, "m")

    await until(
        lambda: pane_sizes(owner, owner_window)[owner_left.pane_id][1][0] == before - 5,
        "the owner's left pane is five columns narrower",
        seen=lambda: pane_sizes(owner, owner_window),
    )
    await until(lambda: _drawn(client)[left].width == before - 5, "the tree that answers keeps the drag here")


async def test_only_the_tree_writes_what_the_owner_decides(two_servers):
    "Each write the next tree undoes is refused on a mirror. Lillecarl/pyterm#1106."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    await run_as(peer, client, "split-window -h")
    await until(lambda: len(link.tree.panes) == 2, "the tree brings the new pane")
    (mirror_window,) = link.tree.windows.values()
    (session,) = link.tree.sessions.values()
    left, _ = mirror_window.panes
    split = mirror_window.root

    writes = {
        "a weight": lambda: split.set_weight(left, 3),
        "a column's width": lambda: mirror_window.set_column_width(left, 0.75),
        "the session's name": lambda: setattr(session, "name", "elsewhere"),
        "the session's tags": lambda: setattr(session, "tags", {"a": "b"}),
        "a session option": lambda: setattr(session.options, "status", False),
        "a session option forgotten": lambda: session.options.forget("status"),
        "a pane's bell": lambda: setattr(left, "bell", True),
        "a pane replaced": lambda: session.arrangement.replace_pane(left, left),
    }
    taken = []
    for what, write in writes.items():
        try:
            write()
        except RuntimeError as e:
            assert "the next tree undoes" in str(e)
        else:
            taken.append(what)
    assert taken == []


async def test_a_click_here_selects_the_pane_there(two_servers):
    "Not only here: the owner's next tree would choose the old pane again. Lillecarl/pyterm#874."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    await run_as(peer, client, "split-window")
    await until(lambda: len(link.tree.panes) == 2, "the tree brings the new pane")
    owner_window = owner.arrangement.get_active_window()
    assert owner_window.active_pane is not there, "the split's new pane is active there"

    with set_app(client.app):
        here.terminal.terminal_control.on_mouse_focus()
    await until(lambda: owner_window.active_pane is there, "the owner selects the clicked pane")
    owner.handle_command("rename-window -t @%d after" % (owner_window.window_id,))
    await until(lambda: link.tree.windows[owner_window.window_id].chosen_name == "after", "another tree comes")
    assert link.tree.windows[owner_window.window_id].active_pane is here, "the tree keeps the click"


async def test_select_pane_moves_from_the_pane_the_person_is_in(two_servers):
    "The two servers disagree on the active pane: a key moves from the person's, and both agree after. Lillecarl/pyterm#874."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    await run_as(peer, client, "split-window -h")
    await until(lambda: len(link.tree.panes) == 2, "the tree brings the new pane")
    owner_window = owner.arrangement.get_active_window()
    mirror_window = link.tree.windows[owner_window.window_id]
    owner_left, owner_right = owner_window.panes
    left, right = (link.tree.panes[pane.pane_id] for pane in (owner_left, owner_right))

    owner_window.active_pane = owner_left
    await until(lambda: mirror_window.active_pane is left, "the tree says the left pane")
    # As a tree still on its way leaves them.
    with as_a_stale_tree(link.tree):
        mirror_window._active_pane = right

    await run_as(peer, client, "select-pane -R")
    assert owner_window.active_pane is owner_right, "the person is at the right edge, and stays there"
    await until(lambda: mirror_window.active_pane is right, "both say the right pane")

    with as_a_stale_tree(link.tree):
        mirror_window._active_pane = right
    owner_window._active_pane = owner_right
    await run_as(peer, client, "select-pane -L")
    await until(lambda: mirror_window.active_pane is left, "both say the left pane")
    assert owner_window.active_pane is owner_left


async def test_a_command_that_changes_nothing_there_still_ends_a_disagreement(two_servers):
    "The owner answers each command a peer sends with a tree, and the tree undoes what the peer only previewed. Lillecarl/pyterm#875."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    await run_as(peer, client, "split-window -h")
    await until(lambda: len(link.tree.panes) == 2, "the tree brings the new pane")
    owner_window = owner.arrangement.get_active_window()
    mirror_window = link.tree.windows[owner_window.window_id]
    owner_left, owner_right = owner_window.panes
    await until(lambda: mirror_window.active_pane is link.tree.panes[owner_right.pane_id], "both say the right pane")
    # A name of its own: the automatic one was still empty under six
    # suites, and the command went without its argument. Lillecarl/pyterm#1000.
    owner.handle_command("rename-window -t @%d unchanged" % (owner_window.window_id,))
    await until(lambda: mirror_window.name == "unchanged", "the tree brings the name")

    with as_a_stale_tree(link.tree):
        mirror_window._active_pane = link.tree.panes[owner_left.pane_id]
    await run_as(peer, client, "rename-window -t @%d unchanged" % (mirror_window.window_id,))
    await until(lambda: mirror_window.active_pane is link.tree.panes[owner_right.pane_id], "the owner's answer ends it")


async def test_move_window_takes_a_mirrored_sessions_name_here(two_servers):
    "`--session` names a session the way this server spells it, `server/name`. Lillecarl/pyterm#965."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    owner.handle_command("new-window -d")
    owner.handle_command("new-session -d -s other")
    other = owner.get_session("other")
    assert other is not None
    await until(
        lambda: any(session.name.endswith("/other") for session in link.tree.sessions.values()),
        "the tree brings the other session",
    )
    (here,) = (session.name for session in link.tree.sessions.values() if session.name.endswith("/other"))
    before = len(other.arrangement.windows)

    await run_as(peer, client, "move-window --session %s" % (here,))
    await until(lambda: len(other.arrangement.windows) == before + 1, "the window moves into the other session")


def test_every_command_says_where_it_runs():
    "Routing reads the scope and nothing else, so a command without one has no route. Lillecarl/pyterm#1100."
    _parser, subparsers = parser_tree()
    unsaid = sorted(
        name for name, parser in subparsers.choices.items() if type(parser.get_default("_scope")) is not CommandScope
    )
    assert unsaid == []


async def test_a_client_never_goes_to_the_owner(two_servers):
    "The owner has no name for a client of this server, so the command is refused, not sent as typed."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    ran = []
    _parser, subparsers = parser_tree()
    parser = add_command(
        subparsers, lambda pymux, args: ran.append(pymux), scope=CommandScope.TARGET, name="test-names-a-client"
    )
    add_target(parser, "-c", kind=Target.CLIENT, dest="target_client")
    try:
        assert run_as(peer, client, "test-names-a-client -c here") is None
    finally:
        subparsers.choices.pop("test-names-a-client")
        subparsers._name_parser_map.pop("test-names-a-client", None)
        subparsers._choices_actions = [a for a in subparsers._choices_actions if a.metavar != "test-names-a-client"]

    assert ran == []
    assert "test-names-a-client: a client of this server means nothing to " in peer.message_log[-1]


async def test_the_focus_here_follows_a_pane_selected_there(two_servers):
    "select-pane runs on the owner; the tree that answers it moves the client's focus, with no key after."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()
    await run_as(peer, client, "split-window")
    await until(lambda: len(link.tree.panes) == 2, "the tree brings the new pane")
    new = link.tree.panes[owner.arrangement.get_active_window().active_pane.pane_id]
    await until(lambda: client.app.layout.has_focus(new.terminal), "the client focuses the new pane")

    await run_as(peer, client, "select-pane -t %%%d" % (here.pane_id,))
    await until(
        lambda: client.app.layout.has_focus(here.terminal),
        "the client focuses the pane selected there",
        seen=lambda: client.app.layout.current_control,
    )


async def test_a_command_goes_over_ssh_beside_the_link(two_servers, tmp_path):
    "Over SSH a forwarded command is a second channel on the connection the link holds."
    owner, peer, client = two_servers
    server, port, client_key = await create_ssh_server(tmp_path, owner.socket_name)
    try:
        link = peer.peers.of(
            "ssh://127.0.0.1:%d%s" % (port, owner.socket_name),
            known_hosts=None,
            client_keys=[client_key],
            username="anybody",
        )
        there, here = await shown_here(owner, peer, client, link)
        owner_window = owner.arrangement.get_active_window()

        await run_as(peer, client, "split-window")
        assert len(owner_window.panes) == 2
        await run_as(peer, client, "split-window")
        assert len(owner_window.panes) == 3, "the link still holds after a channel beside it closed"
    finally:
        server.close()


@pytest.mark.parametrize("line", ["new-window", "new-window -a -t '{end}'"])
async def test_a_new_window_there_takes_the_client_along(two_servers, line):
    "With a target named too: the owner runs it as from the person's pane, and the client follows and focuses."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    session = here_session(peer)
    (link,) = peer.peers.by_address.values()

    await run_as(peer, client, line)
    assert len(owner.sessions[0].arrangement.windows) == 2
    shown = session.arrangement.get_active_window_for(client.app)
    assert shown is not None and shown.active_pane is not here, "the client moved to the new window"
    assert shown is link.tree.windows[link.tree.id_of_window(shown)]
    await until(
        lambda: client.app.layout.has_focus(shown.active_pane.terminal),
        "the client focuses the new pane",
        seen=lambda: client.app.layout.current_control,
    )


async def test_a_status_line_that_wraps_here_takes_its_rows_from_the_pane_there(two_servers):
    """
    The peer tells the owner its room with its own status rows off it,
    so a window list that wraps to a second row here makes the pane
    there a row shorter. Lillecarl/pyterm#956.
    """
    owner, peer, client = two_servers
    there, _here = await shown_here(owner, peer, client)
    shown = here_session(peer).arrangement.get_active_window_for(client.app)
    # The owner's default size first, then the room the peer tells it.
    await until(
        lambda: there.screen.lines == room_for_panes(peer, shown).rows,
        "the pane there takes the room here",
        seen=lambda: (there.screen.lines, room_for_panes(peer, shown).rows),
    )
    assert client.layout_manager.status.rows() == 1
    before = there.screen.lines

    for number in range(5):
        await run_as(peer, client, "new-window -d -n %s" % ("window-%d-" % number * 2))
    await until(lambda: client.layout_manager.status.rows() > 1, "the window list wraps")
    grown = client.layout_manager.status.rows() - 1

    await until(
        lambda: there.screen.lines == before - grown,
        "the pane there gives the status line its rows",
        seen=lambda: (there.screen.lines, before, grown),
    )


#: Carl's status line (croshome's home/pymux.nix): a jinja2 status-right
#: that holds the program's message, and an entry with its state.
CARLS_STATUS = {
    "status-right": (
        "{% if pane_program_state %} {{ pane_program_state }}"
        "{% if pane_program_message and client_width|int >= 100 %}:"
        " {{ pane_program_message|truncate(40, true, '…') }}{% endif %} ·{% endif %}"
        " {{ client_fps }}{% if client_window_fps %} · {{ client_window_fps|replace(' fps', '') }} wl{% endif %}"
        " ↓{{ client_bytes_down|int|filesizeformat }} ↑{{ client_bytes_up|int|filesizeformat }}"
        " {{ client_rate_down }} {{ now.strftime('%H:%M') }} "
    ),
    "status-right-length": "110",
    "window-status-format": "#I:#W#F#{?pane_program_state, #{pane_program_state},}",
    "window-status-current-format": "#I:#W#F#{?pane_program_state, #{pane_program_state},}",
}


@pytest.mark.parametrize(
    "status",
    [
        {"status-right": "#{pane_program_message}", "status-right-length": "200"},
        CARLS_STATUS,
    ],
    ids=["message", "carls"],
)
async def test_a_program_status_that_wraps_the_window_list_here_takes_its_rows_from_the_pane_there(two_servers, status):
    """
    Carl's case: Claude Code's OSC 7501 there lengthens the status line
    here, the window list wraps, and the pane there gives up the row.
    Lillecarl/pyterm#956.
    """
    owner, peer, client = two_servers
    client.app.output.get_size = lambda: Size(rows=40, columns=120)
    # Long enough that four entries fill one row, and the state wraps it.
    for number in range(3):
        owner.handle_command("new-window -d -n window-%d-pane" % number)
    there, _here = await shown_here(owner, peer, client)
    shown = here_session(peer).arrangement.get_active_window_for(client.app)
    await until(lambda: len(here_session(peer).arrangement.windows) == 4, "the windows arrive here")
    # The message's own row takes one more; this judges the status line's.
    for server in (owner, peer):
        for window in server.arrangement.windows:
            window.options.pane_message_row = MessageRow.OFF
    for name, value in status.items():
        option = find_option(peer, name, Scope.SESSION)
        assert option is not None, name
        option.set_value(peer, value, peer)
    peer.invalidate()
    await until(
        lambda: there.screen.lines == room_for_panes(peer, shown).rows,
        "the pane there takes the room here",
        seen=lambda: (there.screen.lines, room_for_panes(peer, shown).rows),
    )
    assert client.layout_manager.status.rows() == 1
    before = there.screen.lines

    message = base64.b64encode(b"x" * 60).decode("ascii")
    there.terminal.terminal_control.feed_output("\x1b]7501;state=working:msg=%s\x1b\\" % message)
    status_line = client.layout_manager.status
    await until(
        lambda: status_line.rows() > 1,
        "the window list wraps",
        seen=lambda: (status_line.left(), status_line.right(), status_line._lines()),
    )
    grown = status_line.rows() - 1

    await until(
        lambda: there.screen.lines == before - grown,
        "the pane there gives the status line its rows",
        seen=lambda: (there.screen.lines, before, grown),
    )


async def test_a_status_line_that_time_wraps_here_takes_its_rows_from_the_pane_there(two_servers):
    """
    A frame rate, a byte count or the clock in the status line grows by
    itself, and only the clock's refresh draws it: nothing passes
    `Pymux.invalidate`. The owner still hears the room left here.
    Lillecarl/pyterm#956.
    """
    owner, peer, client = two_servers
    client.app.output.get_size = lambda: Size(rows=40, columns=120)
    for number in range(3):
        owner.handle_command("new-window -d -n window-%d-pane" % number)
    there, _here = await shown_here(owner, peer, client)
    shown = here_session(peer).arrangement.get_active_window_for(client.app)
    await until(lambda: len(here_session(peer).arrangement.windows) == 4, "the windows arrive here")
    await until(
        lambda: there.screen.lines == room_for_panes(peer, shown).rows,
        "the pane there takes the room here",
        seen=lambda: (there.screen.lines, room_for_panes(peer, shown).rows),
    )
    status_line = client.layout_manager.status
    assert status_line.rows() == 1
    before = there.screen.lines

    peer.session_defaults.status_right = "x" * 60
    peer.session_defaults.status_right_length = 110
    assert status_line.rows() > 1
    grown = status_line.rows() - 1
    # The frame the clock's refresh asks for. This client's application
    # does not run, so its two hooks stand for the render.
    client.app.before_render.fire()
    client.app.after_render.fire()

    await until(
        lambda: there.screen.lines == before - grown,
        "the pane there gives the status line its rows",
        seen=lambda: (there.screen.lines, before, grown),
    )


async def test_receive_there_asks_the_person_who_attaches_here(two_servers, tmp_path):
    """
    `pymux receive` in a pane there gets its files from the client here:
    the person attaches through this peer, and nobody attaches there.
    Lillecarl/pyterm#949.
    """
    from libpymux.objects import Server
    from libpymux.wire import encode_json
    from test_a_pane_asks_for_a_file import parts_of

    from pymux.connection.files import Files
    from pymux.connection.uploads import UPLOAD_LABEL, done_packet
    from pymux.pipes.memory import connect_in_memory

    owner, peer, client = two_servers
    there, _here = await shown_here(owner, peer, client)
    client.client.sends_files = True
    client.client.files = Files(client.client)
    client.client.connection.pipe_connection, person = connect_in_memory()

    source = tmp_path / "report.txt"
    source.write_bytes(b"from the person's machine")
    into = tmp_path / "into"
    into.mkdir()

    async def the_person() -> None:
        label, pipe = await person.accept_beside()
        assert label == UPLOAD_LABEL
        packet = await pipe.read()
        assert packet[Field.CMD] == Packet.SEND_FILES and packet[Field.PATHS] == ["~/report.txt"]
        for part in [*parts_of(source, "~/report.txt"), done_packet()]:
            await pipe.write(encode_json(part))
        pipe.close()

    with fair_anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(the_person)
            said = await Server(owner.socket_name).cmd(
                ["receive", "-d", str(into), "~/report.txt"], pane_id=str(there.pane_id)
            )
    assert said.exit_code == 0, said
    assert (into / "report.txt").read_bytes() == b"from the person's machine"
    assert not peer.peers.by_address[owner.socket_name].relays.held


async def test_a_receive_there_that_stops_withdraws_the_question_here(two_servers):
    "The owner closes the request's connection, and the peer closes the one to its client. Lillecarl/pyterm#1135."
    from pymux.connection.files import Files
    from pymux.connection.uploads import UPLOAD_LABEL
    from pymux.pipes.base import BrokenPipeError
    from pymux.pipes.memory import connect_in_memory

    owner, peer, client = two_servers
    there, _here = await shown_here(owner, peer, client)
    client.client.sends_files = True
    client.client.files = Files(client.client)
    client.client.connection.pipe_connection, person = connect_in_memory()
    (link,) = owner.peer_links()
    sender = link.files.sender(there)
    with fair_anyio.fail_after(10):
        upload = await sender.ask_for(["~/report.txt"], "%1")
        label, pipe = await person.accept_beside()
        assert label == UPLOAD_LABEL
        assert (await pipe.read())[Field.PATHS] == ["~/report.txt"]
        sender.stop_waiting(upload)
        with pytest.raises(BrokenPipeError):
            await pipe.read()
        await until(
            lambda: not peer.peers.by_address[owner.socket_name].relays.held and not client.client.files.uploads,
            "the peer lets the request go",
        )


async def test_a_completion_of_receive_there_lists_the_directory_of_the_person_here(two_servers):
    "The owner calls the peer, and the peer asks the client of the pane. Lillecarl/pyterm#949, Lillecarl/pyterm#1135."
    from pymux.connection.files import Files

    owner, peer, client = two_servers
    there, _here = await shown_here(owner, peer, client)
    client.client.sends_files = True
    client.client.files = Files(client.client)
    asked: list[str] = []

    async def names_in(path: str) -> list[str]:
        asked.append(path)
        return ["a/", "b"]

    client.client.files.names_in = names_in
    (link,) = owner.peer_links()
    with fair_anyio.fail_after(10):
        assert await link.files.sender(there).names_in("~/x") == ["a/", "b"]
    assert asked == ["~/x"]


async def test_a_window_shown_again_draws_once_its_mirror_caught_up(two_servers, monkeypatch):
    "Nothing changed there either: the owner answers the resume, and the client draws then, not at the hold's end."
    monkeypatch.setattr(mirror_peer, "HOLD_FOR_FRESH", 30.0)
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    session = here_session(peer)
    first = session.arrangement.get_active_window_for(client.app)
    await run_as(peer, client, "new-window")
    await until(lambda: not client.frame_holds.waiting(), "the new window's first frame comes")
    await until(lambda: not here.process._streaming, "the window left behind pauses")

    with set_app(client.app):
        session.arrangement.set_active_window(first)
    peer.invalidate()
    assert here.process.stale
    assert client.should_skip_render(), "the old page is not drawn"
    await until(lambda: not client.frame_holds.waiting(), "the owner answers the resume")


async def test_a_target_here_names_the_pane_there(two_servers):
    owner, peer, client = two_servers
    await owner.panes.create_window(STAYS)
    gone = owner.arrangement.get_active_window().active_pane
    there, here = await shown_here(owner, peer, client)
    assert there is gone
    (link,) = peer.peers.by_address.values()

    # The id the pane has here, which the owner knows by another.
    await run_as(peer, client, "kill-pane -t %%%d" % (here.pane_id,))
    assert owner.session_holding(gone) is None
    await until(lambda: gone.pane_id not in link.tree.panes, "the tree loses the pane")


async def test_record_pane_records_there_and_says_so_here(two_servers, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)

    await run_as(peer, client, "record-pane")
    assert there.recording is not None and here.recording is None
    assert client.message.startswith("Recording "), "the owner's message reaches the person here"

    await run_as(peer, client, "record-pane")
    assert there.recording is None
    assert client.message.startswith("Recorded ")
    assert list((tmp_path / "pymux" / "recordings").glob("*.bin"))


async def test_a_clipboard_image_here_goes_to_the_owner_of_the_pane(two_servers):
    """
    The image a client sends ahead of Ctrl-V goes where the key goes: to
    the owner of the mirrored pane, for its compositor to offer, and an
    empty one withdraws it. Lillecarl/pyterm#958.
    """
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    image = b"\x89PNG not really"

    peer.wayland.take_client_image(client, base64.b64encode(image).decode("ascii"))
    await until(lambda: owner.wayland.image == image, "the owner holds the image")
    assert peer.wayland.image is None, "and this server does not"

    peer.wayland.take_client_image(client, "")
    await until(lambda: owner.wayland.image is None, "an empty one withdraws it")


@pytest.mark.parametrize("local", [False, True])
async def test_record_client_writes_on_the_owner_unless_kept_here(two_servers, tmp_path, monkeypatch, local):
    """
    A client on a mirrored session records to the owner, where the work
    is; `-l` keeps it here. Lillecarl/pyterm#957.

    Both servers run in this process and read one `XDG_STATE_HOME`, so
    the owner is told apart by its own state directory.
    """
    here_state, there_state = tmp_path / "here", tmp_path / "there"
    monkeypatch.setenv("XDG_STATE_HOME", str(here_state))
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    # The owner writes where its own recordings go.
    monkeypatch.setattr(mirror_link, "recordings_directory", lambda: there_state / "pymux" / "recordings")

    # It runs here, where the client is, and leaves nothing to await.
    assert run_as(peer, client, "record-client -l mine" if local else "record-client mine") is None
    assert client.client.recording is not None
    assert run_as(peer, client, "record-client") is None
    assert client.client.recording is None
    assert client.message.startswith("Recorded "), client.message

    written = here_state if local else there_state
    other = there_state if local else here_state
    await until(
        lambda: (
            {one.name for one in (written / "pymux" / "recordings").glob("mine*")}
            == {"mine.bin", "mine.reads.json", "mine.session.json"}
        ),
        "the three files land on the chosen server",
        seen=lambda: sorted(p.name for p in written.rglob("*")),
    )
    assert not list(other.rglob("mine*")), "and nowhere else"
    # The answer says where the files went: the owner's name, or here.
    assert (" on " in client.message) is not local, client.message


async def test_capture_pane_reads_the_pane_there_while_nobody_sees_it(two_servers):
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    own = next(session for session in peer.sessions if session.remote is None)
    peer.attach_client_to(client, own)
    peer.invalidate()
    there.terminal.terminal_control.feed_output("written while paused")

    with set_app(client.app):
        reply = Answer()
        current_answer.set(reply)
        try:
            answer = handle_command(peer, "capture-pane -p -t %%%d" % (here.pane_id,))
        finally:
            current_answer.set(None)
    await answer
    assert "written while paused" in "\n".join(reply.output)


async def test_a_pane_cannot_move_between_servers(two_servers):
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    own = next(session for session in peer.sessions if session.remote is None)
    own_window = own.arrangement.windows[0]

    assert run_as(peer, client, "move-pane -s %%%d -t @%d" % (here.pane_id, own_window.window_id)) is None
    assert any("different servers" in line for line in peer.message_log)
    assert len(owner.arrangement.get_active_window().panes) == 1


async def test_sql_says_which_server_a_session_is_on(two_servers):
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    answer = await ask(peer, "SELECT server, server_ids FROM live.sessions ORDER BY position", {}, 0, 0)
    assert answer.rows == [("", ""), (socket.gethostname().partition(".")[0], owner.server_id)]


async def test_a_link_back_brings_no_session_home(two_servers):
    "Each server mirrors the other's own session, and not its mirror of its own."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    owner.handle_command("connect %s" % (peer.socket_name,))

    def mirrored():
        return [session for session in owner.sessions if session.remote is not None]

    # One tree carries both of the peer's sessions, so one seen is both read.
    await until(lambda: mirrored(), "the peer's session arrives", seen=lambda: owner.sessions)
    (session,) = mirrored()
    assert session.remote.server_ids == (peer.server_id,)
    assert [session.remote.server_ids for session in peer.sessions if session.remote is not None] == [
        (owner.server_id,)
    ]


def links_of(owner) -> list:
    "The owner's connections that are peer links."
    return [connection for connection in owner.connections if connection.peer is not None]


async def test_a_pane_says_the_owner_restarts_until_its_link_is_back(two_servers):
    "What a client draws over its terminal while its server upgrades, a mirror draws over its pane. Lillecarl/pyterm#871."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    owner_control = there.terminal.terminal_control
    await until(lambda: rows_of(here.terminal.terminal_control) == rows_of(owner_control), "the mirror shows the page")
    (link,) = links_of(owner)
    (dialled,) = peer.peers.by_address.values()

    await link.say_restarting(30.0, "pymux is being upgraded.")
    await until(lambda: dialled.restart is not None, "the peer hears the owner restarts")
    link.detach_and_close()
    # A next server that knows not the session, as after `kill-server -r`.
    await restart_as_an_exec(owner, keeping_sessions=False)
    await until(lambda: here.notice is not None, "the pane says the link is gone")
    assert here.notice[0] == "pymux lost the server on %s." % (dialled.server,)
    assert here.notice[1] == "pymux is being upgraded."
    assert rows_of(here.terminal.terminal_control) == rows_of(owner_control), "the page under the notice stays"

    await until(lambda: here.notice is None, "the first frame back takes the notice away")


async def test_a_link_that_goes_is_dialled_again_with_copy_mode_where_it_was(two_servers):
    "As when the owner upgrades: the peer links again, and copy mode opens where the person left it."
    owner, peer, client = two_servers
    owner.handle_command("set-option -g mode-keys emacs")
    owner_control = owner.arrangement.get_active_window().active_pane.terminal.terminal_control
    owner_control.feed_output("".join("line %d\r\n" % number for number in range(10)))
    there, here = await shown_here(owner, peer, client)
    control = here.terminal.terminal_control
    await until(lambda: rows_of(control) == rows_of(owner_control), "the mirror shows the owner's screen")

    sink = here.process.sink
    here.terminal.enter_copy_mode()
    await until(lambda: sink.copying is not None, "copy mode opens on the owner")
    # Each key's move before the next: a wait for any move took the place
    # after one key of three under six suites. Lillecarl/pyterm#1000.
    for _ in range(3):
        before = sink.copying[0]
        here.process.key("\x1b[A", DEFAULT_KEY_PROFILE)
        await until(
            lambda before=before: sink.copying is not None and sink.copying[0] < before,
            "the caret moves up",
            seen=lambda: sink.copying,
        )
    left_at = sink.copying

    (link,) = links_of(owner)
    link.detach_and_close()

    def mirrors_again():
        return [source for one in links_of(owner) if one is not link for source in one.peer.sources.values()]

    await until(mirrors_again, "the peer dials again and asks for the pane")
    (source,) = mirrors_again()
    await until(
        lambda: source.copying is not None and source.copying.place == left_at,
        "copy mode opens where it was",
        seen=lambda: source.copying and source.copying.place,
    )

    source.copying.end()
    owner_control.feed_output("after the link came back")
    await until(lambda: rows_of(control) == rows_of(owner_control), "the mirror follows the new link")


async def test_connect_again_dials_a_link_that_never_came(two_servers, tmp_path):
    "A link whose first dial failed is not left dead: `connect` again dials it, and says so. Lillecarl/pyterm#876."
    owner, peer, client = two_servers
    later = tmp_path / "later.sock"
    peer.handle_command("connect %s" % (later,))
    (link,) = peer.peers.by_address.values()
    await until(lambda: not link.running, "the first dial fails")
    assert any(line.startswith("Could not reach %s" % (later,)) for line in peer.message_log)

    later.symlink_to(owner.socket_name)
    peer.handle_command("connect %s" % (later,))
    assert peer.message_log[-1] == "Linking to %s." % (later,)
    there = owner.arrangement.get_active_window().active_pane
    await until(lambda: there.pane_id in link.tree.panes, "the owner's sessions arrive")

    peer.handle_command("connect %s" % (later,))
    assert peer.message_log[-1] == "%s is linked already." % (later,)


async def test_a_link_to_a_socket_with_no_tether_says_why_it_went(two_servers, tmp_path, caplog):
    """
    The socket hangs up on each connection, as nothing pymux does, nor a
    pymux built before tether. The log names that, not a server that
    closed the link: there was none. Lillecarl/pyterm#1135.
    """
    owner, peer, client = two_servers
    silent = tmp_path / "silent.sock"

    async def hang_up(stream) -> None:
        await stream.aclose()

    async with await anyio.create_unix_listener(silent) as listener, anyio.create_task_group() as tasks:
        tasks.start_soon(listener.serve, hang_up)
        with caplog.at_level(logging.INFO, logger="pymux"):
            peer.handle_command("connect %s" % (silent,))
            await until(
                lambda: any("The link to %s went" % (silent,) in line for line in caplog.messages),
                "the link goes",
                seen=lambda: caplog.messages,
            )
        (went,) = [line for line in caplog.messages if "The link to %s went" % (silent,) in line][:1]
        assert "the peer never answered" in went, went
        peer.handle_command("disconnect %s" % (silent,))
        tasks.cancel_scope.cancel()


async def test_connect_names_the_form_a_machine_takes(two_servers):
    "`user@host` is no path, so it never becomes a peer that fails as a missing file. Lillecarl/pyterm#1025."
    owner, peer, client = two_servers
    peer.handle_command("connect lillecarl@192.0.2.1")
    assert "no socket at lillecarl@192.0.2.1; a machine is ssh://[user@]host" in peer.message_log[-1]
    assert not peer.peers.by_address


async def test_a_sleep_here_ends_the_link_and_dials_again(two_servers, tmp_path, monkeypatch):
    "The peer's loop clock stops while its machine sleeps; the wall clock does not. Lillecarl/pyterm#877."
    owner, peer, client = two_servers
    monkeypatch.setattr(relink, "SUSPEND_POLL", 0.01)
    server, port, client_key = await create_ssh_server(tmp_path, owner.socket_name)
    try:
        dialled = peer.peers.of(
            "ssh://127.0.0.1:%d%s" % (port, owner.socket_name),
            known_hosts=None,
            client_keys=[client_key],
            username="anybody",
        )
        await shown_here(owner, peer, client, dialled)
        (link,) = links_of(owner)

        real = dialled.relink.clocks
        dialled.relink.clocks = lambda: (real()[0] + 3600.0, real()[1])
        await until(lambda: dialled.error == "This machine was asleep for 60 minutes.", "the peer sees it slept")
        dialled.relink.clocks = real
        await until(lambda: any(one is not link for one in links_of(owner)), "the peer dials again")
    finally:
        server.close()


async def test_a_sleep_leaves_a_link_on_this_machine_alone(two_servers, monkeypatch):
    "Both ends of a unix socket slept together, so the link is still good. Lillecarl/pyterm#882."
    owner, peer, client = two_servers
    monkeypatch.setattr(relink, "SUSPEND_POLL", 0.01)
    await shown_here(owner, peer, client)
    (link,) = links_of(owner)
    (dialled,) = peer.peers.by_address.values()

    read: list[float] = []

    def asleep_an_hour():
        read.append(1)
        return (anyio.current_time() + 3600.0 * len(read), anyio.current_time())

    dialled.relink.clocks = asleep_an_hour
    await anyio.sleep(0.3)
    assert read == [], "nothing watches the clocks of a local link"
    assert links_of(owner) == [link] and dialled.connected


async def test_a_refused_key_stops_the_redial(two_servers):
    "After a link was up, a failure that never comes back ends the retries, and the panes say how to start again. Lillecarl/pyterm#881."
    import asyncssh

    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    (link,) = links_of(owner)
    (dialled,) = peer.peers.by_address.values()
    tries: list[float] = []

    async def refused(timeout):
        tries.append(timeout)
        raise asyncssh.PermissionDenied("Permission denied")

    dialled.relink.dial = refused
    link.detach_and_close()
    await until(lambda: not dialled.running, "the peer stops trying", seen=lambda: tries)
    assert len(tries) == 1
    assert here.notice is not None and here.notice[1] == "Permission denied"
    assert here.notice[-1] == "`connect %s` tries again." % (owner.socket_name,)


async def test_a_link_goes_on_on_the_session_an_upgraded_owner_kept(two_servers):
    "The next server serves the link's session on and ends the connection: the peer links again beside it. Lillecarl/pyterm#1135."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    (link,) = links_of(owner)
    (dialled,) = peer.peers.by_address.values()
    session = dialled._last_session

    await link.say_restarting(30.0, "pymux is being upgraded.")
    await until(lambda: dialled.restart is not None, "the peer hears the owner restarts")
    await restart_as_an_exec(owner, keeping_sessions=True)

    await until(lambda: any(one is not link for one in links_of(owner)), "the peer links again")
    assert dialled._last_session == session, "the peer dialed a new session"
    there.terminal.terminal_control.feed_output("after the upgrade")
    await until(
        lambda: rows_of(here.terminal.terminal_control) == rows_of(there.terminal.terminal_control),
        "the mirror follows the owner again",
    )


async def test_a_peer_waits_out_an_owner_that_restarts(two_servers):
    "The owner's socket refuses the channel until its next server takes it: the peer tries again and links. Lillecarl/pyterm#1092."
    import asyncssh

    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    (link,) = links_of(owner)
    (dialled,) = peer.peers.by_address.values()
    real = dialled.relink.dial
    tries: list[float] = []

    async def restarting(timeout):
        tries.append(timeout)
        if len(tries) < 3:
            raise asyncssh.ChannelOpenError(2, "open failed")
        return await real(timeout)

    dialled.relink.dial = restarting
    link.detach_and_close()
    await until(lambda: any(one is not link for one in links_of(owner)), "the peer links again", seen=lambda: tries)
    assert dialled.running and len(tries) == 3


async def test_a_new_link_hears_which_pane_has_the_focus(two_servers):
    "What the peer told the owner, a new link hears again: here, that a terminal with the focus shows the pane. Lillecarl/pyterm#885."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    client.terminal_focused = True
    peer.focus.sync_panes()

    def focused_sources(old=None):
        return [
            source
            for one in links_of(owner)
            if one is not old
            for source in one.peer.sources.values()
            if source.focused
        ]

    await until(focused_sources, "the owner hears the pane has the focus")
    (link,) = links_of(owner)
    link.detach_and_close()
    await until(lambda: focused_sources(old=link), "the new link hears it again")


async def test_an_owner_drops_a_peer_link_that_stops_answering(two_servers, monkeypatch):
    "A peer whose machine slept leaves a ghost link that still sizes the owner's panes. Lillecarl/pyterm#879."
    owner, peer, client = two_servers
    monkeypatch.setattr(server_module, "PING_INTERVAL", 0.2)
    await shown_here(owner, peer, client)
    (link,) = links_of(owner)
    (dialled,) = peer.peers.by_address.values()

    await anyio.sleep(1.0)
    assert links_of(owner) == [link], "a peer that answers keeps its link"

    take = dialled._take
    dialled._take = lambda packet: None if packet.get(Field.CMD) == Packet.PING else take(packet)
    await until(lambda: link.closed, "the owner drops the link nobody answers on")


async def test_a_chain_of_three_encodes_input_once_on_the_owner(two_servers):
    "C mirrors B's mirror of A's pane: B's screen holds none of the program's modes, so B passes all on."
    owner, peer, client = two_servers
    owner_control = owner.arrangement.get_active_window().active_pane.terminal.terminal_control
    owner_control.feed_output("\x1b[?2004h\x1b[?1000;1006h")
    typed: list[str] = []
    owner_control.process.write_input = typed.append
    there, middle = await shown_here(owner, peer, client)

    third = Pymux()
    third.options.test_mode = True
    watching = contextlib.ExitStack()
    async with third.running():
        try:
            third.handle_command("connect %s" % (peer.socket_name,))
            (link,) = third.peers.by_address.values()
            await until(lambda: middle.pane_id in link.tree.panes, "B's mirror of A's pane reaches C")
            last = link.tree.panes[middle.pane_id].process
            watching.enter_context(a_client_watching(third, link.tree.panes[middle.pane_id]))
            await until(lambda: links_of(peer) and links_of(peer)[0].peer.sources, "C mirrors B's pane")

            last.paste("pasted")
            # The button and the modifiers cross both links. Lillecarl/pyterm#902.
            last.mouse(MouseInput(MouseAction.PRESS, 3, 1, MouseButton.RIGHT, MouseBits.CONTROL))
            await until(lambda: len(typed) >= 2, "C's input reaches A", seen=lambda: typed)
            assert typed == ["\x1b[200~pasted\x1b[201~", "\x1b[<18;4;2M"]

            last.copy_mode()
            (a_to_b,) = links_of(owner)
            (source,) = a_to_b.peer.sources.values()
            await until(lambda: source.copying is not None and source.copying.place is not None, "copy mode opens on A")
            # Failed so under six suites with the source's place kept; what
            # B held and sent says which hop lost it. Lillecarl/pyterm#1000.
            await until(
                lambda: last.copying is not None,
                "C learns where copy mode on A stands",
                seen=lambda: {
                    "A": source.copying and source.copying.place,
                    "B holds": middle.terminal.terminal_control.mirror.copying,
                    "B to C": [
                        (one.paused, one.queued, one.place)
                        for b_link in links_of(peer)
                        for one in b_link.peer.sources.values()
                    ],
                },
            )
            assert a_to_b.peer.copied(source.copying.app, "copied at C")
            await until(
                lambda: third.clipboard.get_data().text == "copied at C",
                "A's copy reaches C, whose person made it",
                seen=lambda: (third.clipboard.get_data().text, peer.clipboard.get_data().text),
            )
            source.copying.end()
        finally:
            watching.close()
            third.stop()


async def test_a_chain_of_three_shows_with_nobody_attached_in_the_middle(two_servers):
    """
    C watches B's mirror of A's pane, and B's one client is on a session
    of its own. B counts C as a viewer: A streams to B, so C reads what
    A writes, and A lays the window out at the size C gives it.
    """
    owner, peer, client = two_servers
    there, middle = await shown_here(owner, peer, client)
    (a_to_b,) = links_of(owner)
    await until(lambda: there.pane_id in a_to_b.peer.sources, "the seen pane streams")
    own = next(session for session in peer.sessions if session.remote is None)
    peer.attach_client_to(client, own)
    peer.invalidate()
    await until(lambda: a_to_b.peer.sources[there.pane_id].paused, "nobody at B: A pauses")

    third = Pymux()
    third.options.test_mode = True
    watching = contextlib.ExitStack()
    async with third.running():
        try:
            third.handle_command("connect %s" % (peer.socket_name,))
            (link,) = third.peers.by_address.values()
            await until(lambda: middle.pane_id in link.tree.panes, "B's mirror of A's pane reaches C")
            last = link.tree.panes[middle.pane_id]
            watching.enter_context(a_client_watching(third, last))

            await until(lambda: not a_to_b.peer.sources[there.pane_id].paused, "C watching B resumes A")
            there.terminal.terminal_control.feed_output("written at A")
            await until(
                lambda: "written at A" in "".join(rows_of(last.terminal.terminal_control)),
                "A's output reaches C",
                seen=lambda: rows_of(last.terminal.terminal_control),
            )
            window = owner.arrangement.get_active_window()
            await until(
                lambda: window.window_id in owner.planes.peer_rooms.get(a_to_b.peer, {}),
                "B tells A the room C gives the window",
                seen=lambda: owner.planes.peer_rooms,
            )
        finally:
            watching.close()
            third.stop()


async def test_a_chain_of_three_passes_on_a_copy_place_that_moves_no_cell(two_servers):
    """
    A's frame can carry where copy mode stands and change no cell of B's
    page: under six suites the place came in a frame of its own. B's
    frame to C was then empty, and C never heard it. Lillecarl/pyterm#1000.
    """
    owner, peer, client = two_servers
    _there, middle = await shown_here(owner, peer, client)

    third = Pymux()
    third.options.test_mode = True
    watching = contextlib.ExitStack()
    async with third.running():
        try:
            third.handle_command("connect %s" % (peer.socket_name,))
            (link,) = third.peers.by_address.values()
            await until(lambda: middle.pane_id in link.tree.panes, "B's mirror of A's pane reaches C")
            last = link.tree.panes[middle.pane_id].process
            watching.enter_context(a_client_watching(third, link.tree.panes[middle.pane_id]))
            await until(lambda: links_of(peer) and links_of(peer)[0].peer.sources, "C mirrors B's pane")

            # A redraw on C asks its clients who looks, as one under load did.
            third.invalidate()
            await anyio.sleep(0.2)
            sink = middle.terminal.terminal_control.mirror.sink
            sink.take({Field.CMD: Packet.MIRROR_FRAME, Field.FRAME: {}, Field.COPYING: [3, None, None]})
            await until(lambda: last.copying == (3, None, None), "C hears the place", seen=lambda: last.copying)
        finally:
            watching.close()
            third.stop()


async def test_an_upgrade_saves_no_mirror_and_links_again(two_servers, tmp_path):
    "The snapshot holds the owner's address and none of its sessions; the next server links again."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    path = tmp_path / "peer.sqlite"
    save(peer, path)
    db = apsw.Connection(str(path), flags=apsw.SQLITE_OPEN_READONLY)
    assert list(db.execute("SELECT session_name FROM sessions")) == [(peer.sessions[0].name,)]
    db.close()

    fresh = Pymux()
    fresh.options.test_mode = True
    async with fresh.running():
        try:
            load(fresh, path, _Copied())
            await start(fresh)
            await until(
                lambda: [session.remote is not None for session in fresh.sessions] == [False, True],
                "the owner's session comes back",
                seen=lambda: [session.name for session in fresh.sessions],
            )
            assert list(fresh.peers.by_address) == [owner.socket_name]
        finally:
            fresh.stop()


async def test_an_upgrade_of_the_peer_opens_copy_mode_where_it_was(two_servers, tmp_path):
    owner, peer, client = two_servers
    owner.handle_command("set-option -g mode-keys emacs")
    owner_control = owner.arrangement.get_active_window().active_pane.terminal.terminal_control
    owner_control.feed_output("".join("line %d\r\n" % number for number in range(10)))
    there, here = await shown_here(owner, peer, client)
    sink = here.process.sink
    here.terminal.enter_copy_mode()
    await until(lambda: sink.copying is not None, "copy mode opens on the owner")
    here.process.key("\x1b[A", DEFAULT_KEY_PROFILE)
    opened_at = sink.copying
    await until(lambda: sink.copying != opened_at, "the caret moves up")
    left_at = sink.copying
    path = tmp_path / "peer.sqlite"
    save(peer, path)
    (old_link,) = links_of(owner)

    fresh = Pymux()
    fresh.options.test_mode = True
    async with fresh.running():
        try:
            load(fresh, path, _Copied())
            await start(fresh)
            (link,) = fresh.peers.by_address.values()
            await until(lambda: there.pane_id in link.tree.panes, "the owner's sessions come back")
            link.tree.panes[there.pane_id].process.seen(True)

            def sources_again():
                return [s for one in links_of(owner) if one is not old_link for s in one.peer.sources.values()]

            await until(sources_again, "the fresh peer mirrors the pane")
            (source,) = sources_again()
            await until(
                lambda: source.copying is not None and source.copying.place == left_at,
                "copy mode opens where it was",
                seen=lambda: source.copying and source.copying.place,
            )
            source.copying.end()
        finally:
            fresh.stop()


async def test_a_client_on_a_mirrored_window_is_back_there_after_an_upgrade(two_servers, tmp_path):
    "A snapshot holds no mirrored session: the client goes back once the link's tree brings it. Lillecarl/pyterm#872."
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    await run_as(peer, client, "new-window")
    session = here_session(peer)
    (link,) = peer.peers.by_address.values()
    left_on = link.tree.id_of_window(session.arrangement.get_active_window_for(client.app))
    assert left_on is not None and left_on != link.tree.id_of_window(session.arrangement.windows[0])
    client.client.client_id = "macbook"
    path = tmp_path / "peer.sqlite"
    save(peer, path)

    fresh = Pymux()
    fresh.options.test_mode = True
    async with fresh.running():
        try:
            load(fresh, path, _Copied())
            await start(fresh)
            output = Vt100_Output(stdout=io.StringIO(), get_size=lambda: Size(rows=24, columns=80))
            with create_pipe_input() as pipe:
                back = fresh.add_client(
                    output=output,
                    input=pipe,
                    color_depth=ColorDepth.DEPTH_8_BIT,
                    client=Client("here", None, fresh),
                )
                back.client.client_id = "macbook"
                welcome_back(fresh, back, "macbook")
                (relinked,) = fresh.peers.by_address.values()

                def where():
                    if back.session.remote is None:
                        return None
                    return relinked.tree.id_of_window(back.session.arrangement.get_active_window_for(back.app))

                await until(lambda: where() == left_on, "the client is back on the window it left", seen=where)
        finally:
            fresh.stop()


async def test_a_loopback_url_there_opens_through_a_port_here(two_servers, monkeypatch):
    "The program's port is taken here, by the program itself: the URL moves, and its bytes still reach it."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)

    async def shout(stream):
        async with stream:
            async for data in stream:
                await stream.send(data.upper())

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    packets: list[dict] = []
    monkeypatch.setattr(client.client.connection, "send_packet", packets.append)

    def opened():
        return [packet[Field.DATA] for packet in packets if packet.get(Field.CMD) == Packet.OPEN]

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(listener.serve, shout)
        url = "http://127.0.0.1:%d/callback" % (port,)
        peer.outward.forward_osc(here, "1337", "OpenURL=:" + base64.b64encode(url.encode()).decode())
        await until(lambda: opened(), "the URL opens here", seen=lambda: packets)
        (moved,) = opened()
        assert moved == with_port(url, urlparse(moved).port) and urlparse(moved).port != port
        async with await anyio.connect_tcp("127.0.0.1", urlparse(moved).port) as stream:
            await stream.send(b"hello")
            with fair_anyio.fail_after(5):
                assert await stream.receive() == b"HELLO"
        tasks.cancel_scope.cancel()


async def test_a_tunnel_passes_a_server_that_only_mirrors_the_pane(two_servers):
    "A third server mirrors the peer's mirror: its tunnel goes through the peer to the owner's machine."
    owner, peer, client = two_servers
    there, _ = await shown_here(owner, peer, client)

    async def shout(stream):
        async with stream:
            async for data in stream:
                await stream.send(data.upper())

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    leaf = Pymux()
    leaf.options.test_mode = True
    async with leaf.running(), anyio.create_task_group() as tasks:
        tasks.start_soon(listener.serve, shout)
        try:
            await leaf.panes.create_window(STAYS)
            link = leaf.peers.of(peer.socket_name)
            link.watch()
            # The peer's mirror of `there`, as the leaf mirrors it in turn.
            middle = peer.peers.by_address[owner.socket_name].tree.panes[there.pane_id]
            await until(lambda: middle.pane_id in link.tree.panes, "the peer's mirror arrives at the leaf")
            far = link.tree.panes[middle.pane_id]
            moved = await leaf.peers.tunnels.opened(far.process, "http://127.0.0.1:%d/" % (port,), 60)
            async with await anyio.connect_tcp("127.0.0.1", urlparse(moved).port) as stream:
                await stream.send(b"hello")
                with fair_anyio.fail_after(5):
                    assert await stream.receive() == b"HELLO"
        finally:
            tasks.cancel_scope.cancel()
            for pane in list(leaf.panes_by_id.values()):
                process = getattr(pane, "process", None)
                if process is not None and not process.is_terminated:
                    process.kill()
            leaf.stop()


async def test_a_loopback_url_keeps_its_port_when_it_is_free_here(two_servers):
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    probe = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = probe.extra(anyio.abc.SocketAttribute.local_port)
    await probe.aclose()
    url = "http://127.0.0.1:%d/callback" % (port,)

    assert await peer.peers.tunnels.opened(here.process, url, 60) == url
    assert await peer.peers.tunnels.opened(here.process, url, 60) == url
    assert list(peer.peers.tunnels.listening) == [port]


async def test_a_sign_in_url_there_listens_here_on_the_port_of_its_redirect(two_servers):
    "`aws login` in a mirrored pane: the redirect's port is the CLI's, so the tunnel listens on that one."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    probe = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
    port = probe.extra(anyio.abc.SocketAttribute.local_port)
    await probe.aclose()
    url = "https://signin.example.com/?redirect_uri=http%%3A%%2F%%2F127.0.0.1%%3A%d%%2Fcb" % (port,)

    assert await peer.peers.tunnels.opened(here.process, url, 60) == url
    assert list(peer.peers.tunnels.listening) == [port]


async def test_a_sign_in_url_whose_port_is_taken_here_does_not_move(two_servers):
    "The page cannot be rewritten to another port, so a taken one is an error."
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    async with await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0) as holder:
        port = holder.extra(anyio.abc.SocketAttribute.local_port)
        url = "https://signin.example.com/?redirect_uri=http%%3A%%2F%%2F127.0.0.1%%3A%d%%2Fcb" % (port,)
        with pytest.raises(OSError):
            await peer.peers.tunnels.opened(here.process, url, 60)
    assert not peer.peers.tunnels.listening


@pytest.mark.parametrize("used_last", ["here", "there"])
async def test_a_url_of_a_mirrored_pane_opens_once_where_a_person_was_last(two_servers, monkeypatch, used_last):
    "A person at both servers gets the URL once, on the terminal they used last. Lillecarl/pyterm#856."
    owner, peer, client = two_servers
    owner.options.set_clipboard = Clipboard.OFF
    peer.options.set_clipboard = Clipboard.ON
    there, _ = await shown_here(owner, peer, client)
    (link,) = owner.peer_links()
    output = Vt100_Output(stdout=io.StringIO(), get_size=lambda: Size(rows=24, columns=80))
    with create_pipe_input() as pipe:
        theirs = owner.add_client(
            output=output,
            input=pipe,
            color_depth=ColorDepth.DEPTH_8_BIT,
            client=Client("there", None, owner, "/dev/pts/9"),
        )
        opened: dict[str, list[str]] = {"here": [], "there": []}
        for name, state in (("here", client), ("there", theirs)):

            def send(packet, name=name):
                if packet.get(Field.CMD) == Packet.OPEN:
                    opened[name].append(packet[Field.DATA])

            monkeypatch.setattr(state.client.connection, "send_packet", send)
        if used_last == "here":
            owner.client_was_used(theirs)
            owner.peer_was_used(link)
        else:
            owner.peer_was_used(link)
            owner.client_was_used(theirs)

        url = "https://example.com/"
        control = there.terminal.terminal_control
        control.feed_output("\x1b]1337;OpenURL=:%s\x07" % (base64.b64encode(url.encode()).decode(),))
        # The copy goes behind the URL, so once it is here the peer has
        # had its chance to open the URL too.
        control.feed_output("\x1b]52;c;%s\x07" % (base64.b64encode(b"behind it").decode(),))
        await until(lambda: peer.clipboard.get_data().text == "behind it", "the copy behind the URL arrives")
        assert opened == {used_last: [url], "there" if used_last == "here" else "here": []}


async def test_open_url_from_a_pane_opens_at_the_peer_when_nobody_is_here(two_servers, monkeypatch):
    "A person who sees the owner only through a peer. Lillecarl/pyterm#946."
    owner, peer, client = two_servers
    there, _ = await shown_here(owner, peer, client)
    opened: list[str] = []

    def send(packet):
        if packet.get(Field.CMD) == Packet.OPEN:
            opened.append(packet[Field.DATA])

    monkeypatch.setattr(client.client.connection, "send_packet", send)
    assert owner.clients == []

    url = "https://example.com/"
    # A socket command typed in `there`, as `pymux open-url` sends it.
    asking = SimpleNamespace(
        temporary=True, nobody_there=True, caller_pane_id=there.pane_id, session=owner.current_session
    )
    monkeypatch.setattr(owner, "get_client_state", lambda: asking)
    owner.handle_command("open-url %s" % (url,))
    await until(lambda: opened == [url], "the peer opens the URL")
    assert not [line for line in owner.message_log if "Nobody is attached" in line]


async def test_a_link_to_itself_mirrors_nothing(two_servers):
    owner, peer, client = two_servers
    link = peer.peers.of(peer.socket_name)
    updated = link.tree._updated
    link.watch()
    with fair_anyio.fail_after(5):
        await updated.wait()
    assert [session.remote for session in peer.sessions] == [None]


def test_a_connected_link_is_chosen_first_and_then_the_shortest():
    "Lillecarl/pyterm#1124."
    near, far, gone = (SimpleNamespace(address=address) for address in ("b", "a", "c"))
    chosen = chosen_routes(
        [
            (near, True, {"x": 1, "y": 2}),
            (far, True, {"x": 2, "y": 2}),
            (gone, False, {"x": 1, "z": 1}),
        ]
    )
    assert chosen == {"x": near, "y": far, "z": gone}


async def test_a_session_reached_over_two_links_shows_once(two_servers, tmp_path):
    """
    The peer links to the owner and to a third server that links to the
    owner too. The owner's session shows once, over the direct link, and
    over the third while the direct link is down. Lillecarl/pyterm#1124.
    """
    owner, peer, client = two_servers
    third = Pymux()
    third.options.test_mode = True
    third.serving.listen_on_socket(str(tmp_path / "third.sock"))
    async with third.running():
        await third.panes.create_window(STAYS)
        try:
            third.handle_command("connect %s" % (owner.socket_name,))
            peer.handle_command("connect %s" % (owner.socket_name,))
            peer.handle_command("connect %s" % (third.socket_name,))
            direct = peer.peers.by_address[owner.socket_name]
            through = peer.peers.by_address[third.socket_name]

            def paths() -> list[tuple[str, ...]]:
                return sorted(session.remote.server_ids for session in peer.sessions if session.remote is not None)

            await until(
                lambda: owner.server_id in through.tree.origins and direct.tree.sessions and through.tree.sessions,
                "both links bring their trees",
                seen=paths,
            )
            assert paths() == sorted([(owner.server_id,), (third.server_id,)])

            direct.connected = False
            peer.peers.reroute()
            assert paths() == sorted([(third.server_id,), (third.server_id, owner.server_id)])

            direct.connected = True
            peer.peers.reroute()
            assert paths() == sorted([(owner.server_id,), (third.server_id,)])
        finally:
            for pane in list(third.panes_by_id.values()):
                if not pane.process.is_terminated:
                    pane.process.kill()
            third.stop()


async def test_a_pane_that_ends_there_ends_here(two_servers):
    owner, peer, client = two_servers
    await owner.panes.create_window(STAYS)
    gone = owner.arrangement.get_active_window().active_pane
    there, here = await shown_here(owner, peer, client)
    assert there is gone
    (link,) = peer.peers.by_address.values()
    window_count = len(here_session(peer).arrangement.windows)

    owner.panes.kill_pane(gone)
    await until(lambda: gone.pane_id not in link.tree.panes, "the tree loses the pane")
    assert here.process.is_terminated
    assert len(here_session(peer).arrangement.windows) == window_count - 1


async def test_the_owner_reports_the_focus_of_a_mirror(two_servers):
    "The program hears the focus from its owner once, never as keys from the peer."
    owner, peer, client = two_servers
    there = owner.arrangement.get_active_window().active_pane
    owner_control = there.terminal.terminal_control
    owner_control.feed_output("\x1b[?1004h")
    typed: list[str] = []
    owner_control.process.write_input = typed.append

    there, here = await shown_here(owner, peer, client)
    (link,) = [connection.peer for connection in owner.connections if connection.peer is not None]
    await until(lambda: there.pane_id in link.sources, "the seen pane streams")
    here.process.focus(True)
    await until(lambda: typed == ["\x1b[I"], "the program hears the focus come", lambda: typed)
    here.process.focus(False)
    await until(lambda: typed == ["\x1b[I", "\x1b[O"], "the program hears the focus go", lambda: typed)

    here.process.focus(True)
    await until(lambda: len(typed) == 3, "the focus comes again", lambda: typed)
    here.process.kill()
    await until(lambda: typed[3:] == ["\x1b[O"], "a mirror that stops takes its focus along", lambda: typed)


async def test_the_owner_answers_for_the_terminal_at_the_peer(two_servers):
    """
    Nobody is attached to the owner, so the terminal at the peer is the
    only one looking: the owner's pane takes its cell, colours and
    keyboard. The owner answers the program, so the mirror needs none
    of them.
    """
    owner, peer, client = two_servers
    there = owner.arrangement.get_active_window().active_pane
    owner_screen = there.terminal.terminal_control.screen
    # A painted screen answers with the theme's colours, whoever looks.
    owner.options_of_pane(there).paint_screen = False
    base = owner_screen.color_base
    theirs = PeerTerminal((7, 15), ColorBase(list(reversed(base.palette)), base.defaults), 1, "pygments:dracula")
    peer.terminals.peer_terminal = lambda: theirs

    there, here = await shown_here(owner, peer, client)

    def surroundings(screen) -> tuple[int, int, bool, int]:
        return (
            screen.cell_width,
            screen.cell_height,
            screen.color_base == theirs.color_base,
            screen.keyboard_source_flags,
        )

    def told(screen) -> bool:
        return surroundings(screen) == (7, 15, True, 1)

    await until(
        lambda: told(owner_screen), "the owner's pane takes the peer's terminal", lambda: surroundings(owner_screen)
    )

    # A painted screen answers with the theme the person at the peer sees.
    owner.options_of_pane(there).paint_screen = True
    owner.terminals.sync_color_bases()
    assert owner_screen.color_base == theme_color_base("pygments:dracula")

    here.process.kill()
    (link,) = [connection.peer for connection in owner.connections if connection.peer is not None]
    await until(lambda: not link.sources, "the mirror stops")
    assert owner_screen.keyboard_source_flags == 0, "a peer that watches nothing stops counting"
