"""
The peer's side of a peer link: this server, holding mirrors of panes
another server owns.

One link per server, whatever number of its panes are mirrored here.
`link.py` is the other end.
"""

from __future__ import annotations

import base64
import math
import socket
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, cast

import anyio
from libpymux.connection import CommandResult, Reply, command_packet
from libpymux.protocol import (
    OLDEST_PEER_VERSION,
    PEER_VERSION,
    Capability,
    Field,
    Message,
    Packet,
    capabilities_in_common,
    capabilities_named,
    peer_upgrade,
)
from libpymux.wire import MSGPACK, MSGPACK_ZSTD, PacketReader, decode_value, encode_json, encode_value
from prompt_toolkit.application.current import set_app
from prompt_toolkit.clipboard import ClipboardData
from pyte.keep import Keep
from pyte.kitty_clipboard import ClipboardWrite
from pyte.osc import color_base_data
from pyte.program_status import parse_report
from pyte.sequences.file_transfer import Malformed as TransferMalformed
from pyte.sequences.file_transfer import TransferCommand
from pyte.sequences.kitty_clipboard import strict_b64decode
from pyte.sequences.kitty_dnd import DndPacket, Malformed
from tether.rpc import Calls
from tether.session import Channel, KeyedChannel, SessionLost

from ..client.defaults import is_ssh_url
from ..client.forwards import Forwards, Where
from ..client.reconnect import link_ended_notice, link_notice, peer_link_may_come_back, why
from ..client.relink import Relink, Restarting, Wait
from ..client.ssh_requests import added, forward_in, forwards_packet, removed
from ..commands import CommandException
from ..connection.log_asks import answer_log
from ..connection.uploads import UPLOAD_LABEL, NamesAsked, NamesListed
from ..core.forwarding import Direction, Forward, question
from ..enums import Clipboard, Woke
from ..graphics.kitty_frames import decoders
from ..log import logger
from ..options.tables import PeerCopyRow, PeerPlaceRow
from ..pipes.base import BrokenPipeError
from ..pipes.calls import Caller, Method, decode, encode
from ..pipes.channel import ChannelConnection
from ..pipes.keyed import ChannelKeyed, KeyedPipe
from ..polkit.remote import polkit_ident
from ..wayland.browsers import BrowserRefused
from ..wayland.window_pane import WindowWidget
from .clipboard_asks import clipboard_answerer
from .copying import place_of
from .dial import PeerStream, abort, dial, dial_beside, ssh_connection_of
from .files import Relays
from .plugin_messages import plugin_answerer
from .program import HOLD_FOR_FRESH, RemoteProgram
from .rows import server_label
from .source import PANE_LABEL
from .traffic import Side, Traffic
from .tree import SIZES_KEY, TERMINAL_KEY, TREE_LABEL, MirrorTree, chosen_routes
from .tunnel import Tunnels

if TYPE_CHECKING:
    from collections.abc import Callable

    from asyncssh import SSHClientConnection
    from prompt_toolkit.data_structures import Size
    from pyte.keys.events import KeyProfile
    from pyte.mouse import MouseInput
    from tether.rpc import Handler

    from ..connection.client_state import ClientState
    from ..core.main import Pymux
    from ..core.pane import Pane
    from ..core.session import Session
    from ..core.window_tree import Window
    from ..terminals import PeerTerminal
    from .copying import Place
    from .link import PeerLink
    from .sink import MirrorSink
    from .window import RemoteWindow

__all__ = ["RECORDING_PIECE", "Peer", "Peers", "Told"]

#: The most of a recording's file one `recording` packet carries, so a
#: long recording does not hold the link for one huge write.
RECORDING_PIECE = 1 << 20


class _Outgoing(NamedTuple):
    "One packet for the owner, encoded: its kind, and when it was queued (`Traffic`)."

    encoded: bytes
    kind: str
    at: float


def _clipboard_write_of(packet: Message) -> ClipboardWrite | None:
    "The write a `mirror-clipboard-write` carries, or None for one that does not decode."
    data, aliases = packet.get(Field.DATA), packet.get(Field.ALIASES) or {}
    if not isinstance(data, dict) or not isinstance(aliases, dict):
        return None
    try:
        decoded = {str(mime): strict_b64decode(str(content)) for mime, content in data.items()}
    except ValueError:
        logger.warning("Dropped a mirrored clipboard write whose data is not base64.")
        return None
    return ClipboardWrite(
        decoded,
        {str(alias): str(target) for alias, target in aliases.items()},
        primary=bool(packet.get(Field.PRIMARY)),
        password=str(packet.get(Field.PASSWORD) or ""),
        name=str(packet.get(Field.NAME) or ""),
    )


def _alone(error: Exception) -> Exception:
    "The one failure a task group wraps, so that whether to dial again and what the person reads are about it."
    while isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


class Peers:
    "This server's links to other servers, one per address."

    KEEP: ClassVar[dict[str, Keep]] = {
        "pymux": Keep.REBUILT,
        # A link ends with the server; the snapshot holds its address
        # in `peers`, and a load reconnects (`reconnect`).
        "by_address": Keep.DROPPED,
        "returning": Keep.DROPPED,
        "returning_copies": Keep.DROPPED,
        "returning_places": Keep.DROPPED,
        "tunnels": Keep.DROPPED,
        "bytes_down": Keep.DROPPED,
        "bytes_up": Keep.DROPPED,
        "rate_down": Keep.DROPPED,
        "rate_up": Keep.DROPPED,
    }

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux
        self.by_address: dict[str, Peer] = {}
        #: What every link this server dialled carried, as the wire
        #: carries it: after zstd, before ssh. `#{link_bytes_down}`.
        self.bytes_down = 0
        self.bytes_up = 0
        #: What `#{link_rate_down}` and `#{link_rate_up}` read.
        self.rate_down = pymux.meters.meter(lambda: self.bytes_down)
        self.rate_up = pymux.meters.meter(lambda: self.bytes_up)
        #: The addresses a loaded snapshot was linked to.
        self.returning: list[str] = []
        #: Each mirror a loaded snapshot was in copy mode on (`copy_rows`).
        self.returning_copies: list[PeerCopyRow] = []
        #: Each client a loaded snapshot had on a mirrored session (`place_rows`).
        self.returning_places: list[PeerPlaceRow] = []
        #: The ports here for loopback URLs of mirrored panes.
        self.tunnels = Tunnels(pymux)

    def named(self, name: str) -> Peer:
        """
        The linked server a person names: by the address `connect` took,
        or by the name a list shows when no other linked server has it.
        """
        peer = self.by_address.get(name)
        if peer is not None:
            return peer
        labelled = [peer for peer in self.by_address.values() if server_label(peer) == name]
        if len(labelled) == 1:
            return labelled[0]
        if labelled:
            raise CommandException(
                "%s names %s; give the address" % (name, ", ".join(sorted(peer.address for peer in labelled)))
            )
        known = sorted(self.by_address)
        raise CommandException("no linked server %s%s" % (name, "; linked: %s" % (", ".join(known),) if known else ""))

    def drop(self, name: str) -> Peer:
        """
        End the link a person names, and take its sessions away. Nothing
        dials it again: a snapshot leaves it out, so an upgrade does too.
        """
        peer = self.named(name)
        del self.by_address[peer.address]
        if peer.scope is not None:
            peer.scope.cancel()
        peer.tree.clear()
        self.reroute()
        return peer

    def routes(self) -> dict[str, Peer]:
        "The link each server's sessions are mirrored over, by the server's id. Lillecarl/pyterm#1124."
        return chosen_routes((peer, peer.connected, peer.tree.origins) for peer in self.by_address.values())

    def reroute(self) -> None:
        "Apply each link's tree again whose sessions another link now carries, or no longer does."
        for peer in list(self.by_address.values()):
            peer.tree.reroute()

    def reconnect(self) -> None:
        """
        Link again to every server a loaded snapshot was linked to. The
        owners send their trees again, so nothing of theirs is saved.
        """
        returning = self.returning
        self.returning = []
        for address in returning:
            self.of(address).watch()
        for copy in self.returning_copies:
            peer = self.by_address.get(copy.address)
            place = place_of((copy.caret, copy.selection_start, copy.selection_kind))
            if peer is not None and place is not None:
                peer.copies[copy.pane_id] = place
        self.returning_copies = []
        until = anyio.current_time() + PLACE_KEPT
        for row in self.returning_places:
            peer = self.by_address.get(row.address)
            if peer is not None:
                peer.places[row.client_id] = ReturningPlace(row.session_id, row.window_id, until)
        self.returning_places = []

    def place_rows(self) -> list[PeerPlaceRow]:
        "Each client on a mirrored session, by its id, with the link and the owner's session and window."
        found = []
        for client_state in self.pymux._client_states.values():
            client_id = client_state.client.client_id
            if client_state.temporary or not client_id:
                continue
            remote = client_state.session.remote
            if remote is None or remote.peer.address not in self.by_address:
                continue
            window = client_state.session.arrangement.get_active_window_for(client_state.app)
            window_id = remote.peer.tree.id_of_window(window) if window is not None else None
            if window_id is not None:
                found.append(PeerPlaceRow(client_id, remote.peer.address, remote.session_id, window_id))
        return found

    def return_clients(self) -> None:
        "Put each returning client back on its mirrored session, once both are here."
        for peer in self.by_address.values():
            peer.return_clients()

    def copy_rows(self) -> list[PeerCopyRow]:
        "Each mirror here in copy mode, by address and the owner's pane id, with where it stands."
        return [
            PeerCopyRow(address, pane_id, *sink.copying)
            for address, peer in self.by_address.items()
            for pane_id, sink in sorted(peer.sinks.items())
            if sink.copying is not None
        ]

    def of(self, address: str, **connect_with: Any) -> Peer:
        "The link to `address`, opened in the server's scope if there is none yet."
        peer = self.by_address.get(address)
        if peer is None:
            peer = self.by_address[address] = Peer(self.pymux, address, **connect_with)
            peer.tell_terminal(self.pymux.terminals.peer_terminal())
        if not peer.running:
            # A link that ended, because its first dial failed or the
            # owner refused it, is tried again when asked for again.
            if self.pymux.tasks is None:
                raise RuntimeError("A peer link was asked for outside `Pymux.running`, so nothing would hold it.")
            peer.running = True
            self.pymux.tasks.start_soon(peer.run)
        return peer

    def sync_sight(self) -> None:
        """
        Tell every mirrored pane whether a client here shows it: the
        panes of the window each client looks at, in a mirrored session.
        And tell each owner how much room those windows have here, so
        it lays them out at that size. `Pymux.invalidate` calls this,
        since a switch, a split and a resize all reach it, and so does a
        frame that draws a status line of another height.
        """
        if not self.by_address:
            return
        seen: dict[int, list[ClientState]] = {}
        windows: list[Window] = []
        for client_state in self.pymux._client_states.values():
            session = client_state.session
            if client_state.temporary or session.remote is None:
                continue
            window = session.arrangement.get_active_window_for(client_state.app)
            if window is not None:
                for pane in window.panes:
                    seen.setdefault(id(pane), []).append(client_state)
                windows.append(window)
        # A server that mirrors this one's mirror looks at it as a client
        # does. Without this a chain shows nothing while nobody is
        # attached in the middle.
        for session in self.pymux.sessions:
            if session.remote is None:
                continue
            for window in session.arrangement.windows:
                if window.peer_watched and not any(window is one for one in windows):
                    for pane in window.panes:
                        seen.setdefault(id(pane), [])
                    windows.append(window)
        for peer in self.by_address.values():
            for pane in peer.tree.panes.values():
                if isinstance(pane.terminal, WindowWidget):
                    cast("RemoteWindow", pane.terminal.host).seen(id(pane) in seen)
                    continue
                program = cast(RemoteProgram, pane.process)
                if program.seen(id(pane) in seen):
                    # Its page is old: the clients that show it wait for
                    # the frame that catches it up.
                    for client_state in seen[id(pane)]:
                        client_state.frame_holds.hold(
                            ("mirror", pane.pane_id), lambda program=program: not program.stale, HOLD_FOR_FRESH
                        )
            peer.tell_sizes(
                {
                    remote_id: self.pymux.planes.room(window)
                    for remote_id, window in peer.tree.windows.items()
                    if any(window is one for one in windows)
                }
            )


#: How long a client's place on a mirrored session waits, after this
#: server loaded a snapshot, for the client and the owner's tree.
PLACE_KEPT = 30.0


class _Kept:
    "The owner serves the link's session on after an upgrade: the next connection goes on it."


_KEPT = _Kept()


class ReturningPlace:
    "Where a client was on a mirrored session before this server upgraded: the owner's ids."

    def __init__(self, session_id: int, window_id: int, until: float) -> None:
        self.session_id = session_id
        self.window_id = window_id
        self.until = until
        #: The session the client came back on, as first seen. A client
        #: a person moved since stays where they put it.
        self.landed: Session | None = None


class Told:
    """
    What a peer told its owner and still holds, by key: each entry is
    the packet that says it, or what makes that packet when a link
    starts. A new link hears every entry again, in the order each was
    first said, so state added here cannot be left out of a reconnect.
    Lillecarl/pyterm#885.
    """

    def __init__(self, send: Callable[[Message], None]) -> None:
        self._send = send
        self._held: dict[tuple[object, ...], Message | Callable[[], Message | None]] = {}

    def say(self, key: tuple[object, ...], packet: Message) -> None:
        "Hold `packet` under `key`, and send it unless it is what was said already."
        if self._held.get(key) == packet:
            return
        self._held[key] = packet
        self._send(packet)

    def hold(self, key: tuple[object, ...], make: Callable[[], Message | None]) -> None:
        "Hold what makes a packet when a link starts, and send nothing now."
        self._held[key] = make

    def holds(self, key: tuple[object, ...]) -> bool:
        return key in self._held

    def again(self, *keys: tuple[object, ...]) -> None:
        """
        Say these again, after everything held: what was said of a pane
        before its mirror reached the owner found nothing there to hear it.
        """
        for key in keys:
            entry = self._held.pop(key, None)
            if entry is not None:
                self._held[key] = entry
                packet = entry() if callable(entry) else entry
                if packet is not None:
                    self._send(packet)

    def forget(self, *keys: tuple[object, ...]) -> None:
        for key in keys:
            self._held.pop(key, None)

    def replay(self) -> None:
        "Say it all again, on a new link."
        for entry in list(self._held.values()):
            packet = entry() if callable(entry) else entry
            if packet is not None:
                self._send(packet)


class _PaneWaiting:
    """
    A peer's wait (`relink.Waiting`): the notice lies over each pane of
    the link, and `connect` on its address dials at once.
    """

    def __init__(self, peer: Peer) -> None:
        self.peer = peer
        self._now: anyio.Event | None = None

    def show(self, said: str, seconds: float, internet: bool | None, trying: bool) -> None:
        self.peer.error = said
        self.peer.say(tuple(link_notice(self.peer.server or self.peer.address, said, seconds, internet, trying)))

    async def wait(self, seconds: float) -> Wait:
        self._now = now = anyio.Event()
        try:
            with anyio.move_on_after(seconds):
                await now.wait()
        finally:
            self._now = None
        return Wait.NOW if now.is_set() else Wait.ON

    def dial_now(self) -> None:
        if self._now is not None:
            self._now.set()

    def done(self) -> None:
        "The notice stays until the first frame of the new link takes it off its pane (`Peer._take`)."


class Peer:
    """
    A link to the server at `address`, and the mirrors on it.

    **A link that goes is dialled again**, unless the owner refused it,
    so a mirror outlives the owner's upgrade. Each link starts from what
    this side holds: the hello, then the watch, the terminal, the sizes
    and each mirror with its pause and its copy mode. A packet sent
    while no link is up is dropped, since the next link says it all.
    """

    KEEP: ClassVar[dict[str, Keep]] = {
        # A mirror is rebuilt by its program after an upgrade, and asks
        # the next link for the whole page.
        "address": Keep.REBUILT,
        "connect_with": Keep.REBUILT,
        "sinks": Keep.DROPPED,
        "_panes": Keep.DROPPED,
        "_held_status": Keep.DROPPED,
        "_tree_pipe": Keep.DROPPED,
        "_puts": Keep.DROPPED,
        "told": Keep.DROPPED,
        "copies": Keep.DROPPED,
        "connected": Keep.DROPPED,
        "error": Keep.DROPPED,
        "_send": Keep.DROPPED,
        "_receive": Keep.DROPPED,
        # The server after an upgrade counts from nothing.
        "traffic": Keep.DROPPED,
        "accepted": Keep.DROPPED,
        "version": Keep.DROPPED,
        "capabilities": Keep.DROPPED,
        "stream": Keep.DROPPED,
        "tree": Keep.DROPPED,
        "server": Keep.DROPPED,
        "restart": Keep.DROPPED,
        "places": Keep.DROPPED,
        "running": Keep.DROPPED,
        "scope": Keep.DROPPED,
        "relink": Keep.DROPPED,
        "_waiting": Keep.DROPPED,
        "caller": Keep.DROPPED,
        "relays": Keep.DROPPED,
        "_tasks": Keep.DROPPED,
        "_sessions": Keep.DROPPED,
        "_last_session": Keep.DROPPED,
        # The listeners end with this process; `browser.open` asks again.
        "forwards": Keep.REBUILT,
        "browsers": Keep.DROPPED,
    }

    def __init__(self, pymux: Pymux, address: str, **connect_with: Any) -> None:
        self.address = address
        self.connect_with = connect_with
        self.sinks: dict[int, MirrorSink | RemoteWindow] = {}
        #: The connection that carries each mirror's frames now (`_read_pane`).
        self._panes: dict[int, ChannelConnection] = {}
        #: Program status the owner sent for a pane the tree does not hold yet (`_read_tree`).
        self._held_status: dict[int, Message] = {}
        #: The tree's pipe of the link now, which carries `_puts` back.
        self._tree_pipe: KeyedPipe | None = None
        #: What this side put on the tree's pipe, by key: each new tree pipe gets it all.
        self._puts: dict[str, Message] = {}
        #: What this side told the owner and still holds, which every
        #: new link hears again (`_hello`).
        self.told = Told(self.send)
        #: Where copy mode stood on each pane before this server upgraded,
        #: for the first time the pane is mirrored again.
        self.copies: dict[int, Place] = {}
        #: The owner's sessions as built here, once this side watches.
        self.tree = MirrorTree(pymux, self)
        #: Whether the link is up.
        self.connected = False
        #: Why the link went or never came, for the person to read.
        self.error: str | None = None
        self._send, self._receive = anyio.create_memory_object_stream[_Outgoing](math.inf)
        #: What the link carried, by kind (`link_traffic`).
        self.traffic = Traffic(address, Side.DIALLED)
        #: The link's stream while it is up, which a stream beside it starts from.
        self.stream: PeerStream | None = None
        #: The owner said which versions of the link it speaks, and they meet ours.
        self.accepted = False
        #: The version of the link both sides speak, once accepted.
        self.version = 0
        #: What the link carries, once accepted (`capabilities_in_common`).
        self.capabilities: frozenset[Capability] = frozenset()
        #: What the owner calls itself, as its trees say.
        self.server: str | None = None
        #: The owner said it restarts: why, and until when on the loop's clock.
        self.restart: tuple[str, float] | None = None
        #: Where each client was on this link's sessions before this
        #: server upgraded, by client id, until it is back there.
        self.places: dict[str, ReturningPlace] = {}
        #: `run` holds or dials the link. It ends when the owner refuses
        #: the link, the first dial fails or a failure cannot come back,
        #: and `Peers.of` starts it again.
        self.running = False
        #: What `disconnect` cancels to end `run`, while it runs.
        self.scope: anyio.CancelScope | None = None
        self._waiting = _PaneWaiting(self)
        #: The calls this side makes of the owner, over the current connection.
        self.caller = Caller(None)
        #: The owner's `pymux receive` requests that a client here answers. Lillecarl/pyterm#949.
        self.relays = Relays(pymux, lambda pane_id: self.tree.panes.get(pane_id))
        #: The ports the owner asked this side to forward, on the SSH
        #: connection of the link, as an SSH client holds its own.
        #: Lillecarl/pyterm#976.
        self.forwards = Forwards()
        #: The launch here of each browser the owner asked for, by the
        #: owner's id. Lillecarl/pyterm#1068.
        self.browsers: dict[str, str] = {}
        #: The scope of the link while it is up.
        self._tasks: anyio.abc.TaskGroup | None = None
        #: Where the session of each link runs, while `run` holds them.
        self._sessions: anyio.abc.TaskGroup | None = None
        #: The session of the last link: the next one replaces it.
        self._last_session: str | None = None
        #: How many carriers the session had run over when the owner said
        #: it restarts: a later one is the next server's.
        self._carriers_at_restart = 0
        #: Set when that count is taken.
        self._restart_heard = anyio.Event()
        #: The link while it is gone, as an SSH client's (`relink`). A
        #: sleep here breaks only a link that crosses the network.
        self.relink: Relink[PeerStream] = Relink(
            self._waiting,
            dial=lambda timeout: dial(self.address, timeout, self._hosting(), self._last_session, **self.connect_with),
            abort=abort,
            watch_sleep=is_ssh_url(address),
            may_come_back=peer_link_may_come_back,
        )

    def dial_now(self) -> None:
        "Dial at once when the link is down, rather than at the end of the wait."
        self._waiting.dial_now()

    def return_clients(self) -> None:
        """
        Put each client back where it was on this link's sessions before
        this server upgraded, once the client attached again and the tree
        brought the session. A snapshot holds no mirrored session, so the
        client came back on one of this server's. Lillecarl/pyterm#872.
        """
        if not self.places:
            return
        pymux = self.tree.pymux
        now = anyio.current_time()
        by_id = {
            client_state.client.client_id: client_state
            for client_state in pymux._client_states.values()
            if client_state.client.client_id and not client_state.temporary
        }
        for client_id, place in list(self.places.items()):
            client_state = by_id.get(client_id)
            if now > place.until or (client_state is not None and place.landed not in (None, client_state.session)):
                del self.places[client_id]
                continue
            if client_state is None:
                continue
            if place.landed is None:
                place.landed = client_state.session
            session = self.tree.sessions.get(place.session_id)
            if session is None:
                continue
            del self.places[client_id]
            pymux.attach_client_to(client_state, session)
            window = self.tree.windows.get(place.window_id)
            if window is not None and window in session.arrangement.windows:
                with set_app(client_state.app):
                    session.arrangement.set_active_window(window)
            pymux.invalidate(Woke.SESSION_CHANGED)

    def send(self, packet: Message) -> None:
        if self.connected:
            encoded = encode_json(packet)
            kind = str(packet.get(Field.CMD))
            self.traffic.queued(kind, len(encoded))
            self._send.send_nowait(_Outgoing(encoded, kind, time.monotonic()))

    def send_recording(self, files: list[Path]) -> None:
        """
        Give the owner the files of a client recording made on one of its
        sessions, a piece at a time, in order behind everything sent
        before. Lillecarl/pyterm#957.

        **They travel as their own packets**, never as anything a client
        draws or types, so a recording can never take in the channel that
        carries recordings and feed on itself.
        """
        for path in files:
            data = path.read_bytes()
            for start in range(0, max(1, len(data)), RECORDING_PIECE):
                piece = data[start : start + RECORDING_PIECE]
                self.send(
                    {
                        Field.CMD: Packet.RECORDING,
                        Field.NAME: path.name,
                        Field.DATA: base64.b64encode(piece).decode("ascii"),
                        Field.OFFSET: start,
                        Field.LAST: start + RECORDING_PIECE >= len(data),
                    }
                )

    def dnd(self, pane_id: int, param: str) -> None:
        "A drag and drop packet from a terminal here, for the program in the owner's pane `pane_id`."
        self.send({Field.CMD: Packet.MIRROR_DND, Field.PANE_ID: pane_id, Field.DATA: param})

    def kitty_transfer(self, pane_id: int, param: str) -> None:
        "One OSC 5113 command from a terminal here, for the program in the owner's pane `pane_id`."
        self.send({Field.CMD: Packet.MIRROR_KITTY_TRANSFER, Field.PANE_ID: pane_id, Field.DATA: param})

    def kitty_transfer_taken(self, pane_id: int, session_id: str) -> None:
        "Ask the owner to say when the program in pane `pane_id` took what session `session_id` sent it."
        self.send({Field.CMD: Packet.MIRROR_KITTY_TRANSFER_TAKEN, Field.PANE_ID: pane_id, Field.DATA: session_id})

    def send_clipboard_answer(self, sequence: str) -> None:
        "One packet of this side's answer to the owner's clipboard read (`RichClipboard.read_for_owner`)."
        self.send({Field.CMD: Packet.MIRROR_CLIPBOARD_ANSWER, Field.DATA: sequence})

    def _hello(self) -> None:
        "Start a new link from what this side holds."
        # Zstd only across a network, as a client offers it.
        offer = [MSGPACK_ZSTD, MSGPACK] if is_ssh_url(self.address) else [MSGPACK]
        named = self._named()
        self.send(
            {
                Field.CMD: Packet.PEER,
                Field.WIRE: offer,
                Field.VERSION: PEER_VERSION,
                Field.OLDEST: OLDEST_PEER_VERSION,
                Field.CAPABILITIES: named,
                Field.SERVER: socket.gethostname().partition(".")[0],
            }
        )
        self.told.replay()

    def _named(self) -> list[str]:
        "What this side names under `capabilities`: a unix socket carries no forward, so no browser either."
        named = capabilities_named()
        if is_ssh_url(self.address):
            return named
        return [name for name in named if name not in (Capability.FORWARDS, Capability.BROWSERS)]

    # -- what a mirror asks --------------------------------------------

    def mirror(self, pane_id: int, sink: MirrorSink | RemoteWindow) -> None:
        self.sinks[pane_id] = sink
        # The codecs this side decodes, for a window pane. Lillecarl/pyterm#890.
        self.told.say(
            ("mirror", pane_id), {Field.CMD: Packet.MIRROR, Field.PANE_ID: pane_id, Field.CODECS: sorted(decoders())}
        )
        # Where the owner's frames last put copy mode, which is the
        # owner's to move, so a new link reads it when it starts.
        self.told.hold(("copy", pane_id), lambda: self._copy_packet(pane_id, sink.copying) if sink.copying else None)
        self.told.again(("paused", pane_id), ("focus", pane_id))
        place = self.copies.pop(pane_id, None)
        if place is not None:
            sink.copying = place
            self.copy_mode(pane_id, place)

    def stop(self, pane_id: int) -> None:
        self.told.forget(("mirror", pane_id), ("paused", pane_id), ("copy", pane_id), ("focus", pane_id))
        if self.sinks.pop(pane_id, None) is not None:
            self.send({Field.CMD: Packet.MIRROR_STOP, Field.PANE_ID: pane_id})

    def pause(self, pane_id: int) -> None:
        self.told.say(("paused", pane_id), {Field.CMD: Packet.MIRROR_PAUSE, Field.PANE_ID: pane_id})

    def resume(self, pane_id: int) -> None:
        self.told.forget(("paused", pane_id))
        self.send({Field.CMD: Packet.MIRROR_RESUME, Field.PANE_ID: pane_id})

    def key(self, pane_id: int, data: str, profile: KeyProfile) -> None:
        self.send(
            {
                Field.CMD: Packet.MIRROR_KEY,
                Field.PANE_ID: pane_id,
                Field.DATA: data,
                Field.KEY_PROFILE: profile._asdict(),
            }
        )

    def write(self, pane_id: int, data: str) -> None:
        self.send({Field.CMD: Packet.MIRROR_WRITE, Field.PANE_ID: pane_id, Field.DATA: data})

    def paste(self, pane_id: int, text: str) -> None:
        self.send({Field.CMD: Packet.MIRROR_PASTE, Field.PANE_ID: pane_id, Field.DATA: text})

    def mouse(self, pane_id: int, mouse: MouseInput) -> None:
        self.send(
            {
                Field.CMD: Packet.MIRROR_MOUSE,
                Field.PANE_ID: pane_id,
                Field.MOUSE: {
                    "action": int(mouse.action),
                    "column": mouse.column,
                    "row": mouse.row,
                    "button": int(mouse.button),
                    "modifiers": int(mouse.modifiers),
                    "across": mouse.across,
                    "down": mouse.down,
                },
            }
        )

    def copy_mode(self, pane_id: int, at: Place | None = None) -> None:
        self.send(self._copy_packet(pane_id, at))

    def _copy_packet(self, pane_id: int, at: Place | None) -> Message:
        packet: Message = {Field.CMD: Packet.MIRROR_COPY, Field.PANE_ID: pane_id}
        if at is not None:
            packet[Field.COPYING] = list(at)
        return packet

    def tell_sizes(self, sizes: dict[int, Size]) -> None:
        "Tell the owner the room each of its windows has here, when that changed."
        self.say_keyed(
            SIZES_KEY,
            {
                Field.CMD: Packet.PEER_SIZES,
                Field.SIZES: [[window_id, size.rows, size.columns] for window_id, size in sorted(sizes.items())],
            },
        )

    def say_keyed(self, key: str, packet: Message) -> None:
        "Put `packet` under `key` on the tree's pipe, and on each tree pipe after, unless it is what was put already."
        if self._puts.get(key) == packet:
            return
        self._puts[key] = packet
        self._put(key, packet)

    def _put(self, key: str, packet: Message) -> None:
        pipe = self._tree_pipe
        if pipe is None:
            return
        encoded = encode_value(packet, compress=False)
        with suppress(BrokenPipeError):
            pipe.put(key, encoded)
            self.traffic.sent(packet.get(Field.CMD), len(encoded))
            self.tree.pymux.peers.bytes_up += len(key) + len(encoded)

    @property
    def watching(self) -> bool:
        "This side asked for the owner's sessions."
        return self.told.holds(("watch",))

    def watch(self) -> None:
        "Ask the owner for its sessions, now and on every change."
        self.told.say(("watch",), {Field.CMD: Packet.WATCH})

    def focus(self, pane_id: int, focused: bool) -> None:
        packet: Message = {Field.CMD: Packet.MIRROR_FOCUS, Field.PANE_ID: pane_id, Field.FOCUSED: focused}
        if focused:
            self.told.say(("focus", pane_id), packet)
        else:
            self.told.forget(("focus", pane_id))
            self.send(packet)

    def tell_terminal(self, terminal: PeerTerminal) -> None:
        "Tell the owner what the terminals here say, when it changed (`Terminals.tell_peers`)."
        self.say_keyed(
            TERMINAL_KEY,
            {
                Field.CMD: Packet.PEER_TERMINAL,
                Field.CELL_SIZE: None if terminal.cell_size is None else list(terminal.cell_size),
                Field.COLOR_BASE: None if terminal.color_base is None else color_base_data(terminal.color_base),
                Field.KEYBOARD: terminal.keyboard_source_flags,
                Field.THEME: terminal.theme,
            },
        )

    async def run_command(
        self, text: str, pane_id: int | None, targets: dict[str, str], for_a_person: bool = True
    ) -> CommandResult:
        """
        Run one command on the owner, as a command typed in its pane
        `pane_id` runs there, and read what it says. It goes on a
        stream of its own, because the owner answers a command and
        closes the connection it came on.

        `for_a_person` says a person here ran it and may preview what it
        does. The owner then answers every link that watches it with a
        whole tree (`PeerLink.answer`), so a question this server asks
        for itself, such as a linked list's rows, says False.
        """
        if self.stream is None:
            raise CommandException("the link to %s is down" % (self.address,))
        reply = Reply()
        async with await dial_beside(self.stream) as stream:
            await stream.send(
                command_packet(text, None if pane_id is None else str(pane_id), None, targets, forwarded=for_a_person)
            )
            while True:
                try:
                    data = await stream.receive()
                except anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError:
                    break
                reply.feed(data)
        return reply.result()

    # -- the link ------------------------------------------------------

    async def run(self) -> None:
        """
        Hold the link, and dial again each time it goes (`Relink`). A
        server that was never reached, one that refused the link, and a
        failure that does not come back end it. A mirror keeps the last
        screen it was sent while no link is up.
        """
        self.running = True
        try:
            with anyio.CancelScope() as self.scope:
                async with anyio.create_task_group() as sessions:
                    self._sessions = sessions
                    try:
                        await self._dial_and_hold()
                    finally:
                        self._sessions = None
                        sessions.cancel_scope.cancel()
        finally:
            self.scope = None
            self.running = False

    def _hosting(self) -> anyio.abc.TaskGroup:
        if self._sessions is None:
            raise RuntimeError("A link is dialed inside `run`.")
        return self._sessions

    async def _dial_and_hold(self) -> None:
        try:
            stream = await dial(self.address, None, self._hosting(), **self.connect_with)
        except Exception as error:
            self.error = why(error)
            logger.warning("Could not reach the server at %s: %s", self.address, self.error)
            self.tree.pymux.show_message("Could not reach %s: %s" % (self.address, self.error))
            return
        try:
            await self.relink.hold(stream, self._hold)
        except Exception as error:
            # Lillecarl/pyterm#881: a refused key is asked again only
            # when a person asks.
            self.error = why(error)
            logger.warning("The link to %s stops trying: %s", self.address, self.error)
            self.tree.pymux.show_message("%s: %s" % (self.address, self.error))
            self.say(tuple(link_ended_notice(self.server or self.address, self.error, self.address)))

    def say(self, lines: tuple[str, ...] | None) -> None:
        "Put a notice over each pane of this link, or take it away."
        for pane in self.tree.panes.values():
            pane.notice = lines
        self.tree.pymux.invalidate(Woke.TREE_MIRRORED)

    async def _hold(self, stream: PeerStream) -> Exception | None:
        """
        Hold one link until it goes: why it went, or None when the owner
        refused it, so dialling again is no use. An owner that upgrades
        serves the session on and ends the connection: the next one goes
        beside it. Lillecarl/pyterm#1135.
        """
        try:
            while True:
                lost = await self._hold_connection(stream)
                if not isinstance(lost, _Kept):
                    return lost
        finally:
            await stream.aclose()

    async def _hold_connection(self, stream: PeerStream) -> Exception | _Kept | None:
        "Hold the link's current connection until it goes: what `_hold` answers, or `_Kept`."
        self._send, self._receive = anyio.create_memory_object_stream[_Outgoing](math.inf)
        self.accepted = False
        self.error = None
        self.restart = None
        self.connected = True
        self.stream = stream
        self.tree.pymux.peers.reroute()
        self._last_session = stream.stream.session.ident
        self._hello()
        refused: str | None = None
        lost: Exception = ConnectionResetError("the server closed the link")
        ended = False
        # This runs in the server's own scope: what it raises would end
        # every client, so the link's trouble stays the link's.
        try:
            async with (
                Calls.running(stream.stream.session, self._answers()) as calls,
                anyio.create_task_group() as tasks,
            ):
                self.caller = Caller(calls)
                self._tasks = tasks
                tasks.start_soon(self._write, stream)
                tasks.start_soon(self._accept_panes, stream, tasks)
                # The carrier of an owner that said it restarts going ends the
                # reading, as the connection's end does: the next server ends
                # it only once it serves.
                self._restart_heard = anyio.Event()
                reading = anyio.CancelScope()
                tasks.start_soon(self._until_the_old_owner_goes, stream, reading)
                with reading:
                    reader = PacketReader()
                    while refused is None:
                        try:
                            data = await stream.receive()
                        except anyio.EndOfStream:
                            ended = True
                            break
                        except (anyio.BrokenResourceError, anyio.ClosedResourceError) as error:
                            # A lost session says why only in its cause: the peer never
                            # answered is a socket with no tether, not a server that closed.
                            if said := str(error) or str(error.__cause__ or ""):
                                lost = ConnectionResetError(said)
                            break
                        self.tree.pymux.peers.bytes_down += len(data)
                        for packet in reader.feed(data):
                            self.traffic.received(packet.get(Field.CMD))
                            if self.accepted:
                                self._take(packet)
                                continue
                            refused = self._refusal(packet)
                            if refused is not None:
                                break
                            if self.accepted and self.can(Capability.FORWARDS):
                                tasks.start_soon(self._forwards_back, stream)
                            if self.accepted:
                                # Whether anybody here answers the owner's polkit requests.
                                self.tree.pymux.polkit.tell_owners()
                if reading.cancelled_caught:
                    ended = True
                if refused is not None:
                    self.error = refused
                    logger.warning("The link to %s cannot work: %s", self.address, refused)
                    self.tree.pymux.show_message("%s: %s" % (self.address, refused))
                tasks.cancel_scope.cancel()
        except Exception as error:
            lost = _alone(error)
            logger.exception("The link to %s failed.", self.address)
        finally:
            self.connected = False
            self.tree.pymux.peers.reroute()
            self.stream = None
            self._tasks = None
            self.caller.gone()
            self.relays.gone()
            self.tree.pymux.polkit.owner_gone(self)
            self._send.close()
            self.tree.pymux.drag_and_drop.cut_off(
                [pane for pane in self.tree.panes.values() if not isinstance(pane.terminal, WindowWidget)]
            )
        if refused is not None:
            self.say(None)
            return None
        if self.restart is not None:
            if ended:
                # Over each pane, as a client draws it, until the first frame of the next connection.
                self._waiting.show(self.restart[0], max(0.0, self.restart[1] - anyio.current_time()), None, True)
            if ended and await stream.next_connection(self._carriers_at_restart, self.restart[1]):
                logger.info("The link to %s goes on, on the session the server kept.", self.address)
                return _KEPT
            # An owner that said it restarts is waited for until its window ends.
            lost = Restarting(*self.restart)
        logger.info("The link to %s went: %s", self.address, why(lost))
        return lost

    async def _until_the_old_owner_goes(self, stream: PeerStream, reading: anyio.CancelScope) -> None:
        await self._restart_heard.wait()
        with suppress(SessionLost):
            await stream.stream.session.wait_for_carrier_end(self._carriers_at_restart)
        reading.cancel()

    async def _accept_panes(self, stream: PeerStream, tasks: anyio.abc.TaskGroup) -> None:
        """
        Read each connection the owner opens beside the link: a mirror's
        (`MirrorSource.run`), the tree's, or a request for the files of
        the person here (`Relays`).
        """
        with suppress(SessionLost, anyio.EndOfStream):
            while True:
                channel = await stream.stream.session.accept()
                if channel.label == PANE_LABEL and type(channel) is Channel:
                    tasks.start_soon(self._read_pane, ChannelConnection(channel))
                elif channel.label == UPLOAD_LABEL and type(channel) is Channel:
                    tasks.start_soon(self.relays.relay, ChannelConnection(channel))
                elif channel.label == TREE_LABEL and type(channel) is KeyedChannel:
                    tasks.start_soon(self._read_tree, ChannelKeyed(channel))
                else:
                    channel.close()

    async def _read_tree(self, pipe: KeyedPipe) -> None:
        """
        Take the tree and each pane's program status until the pipe ends.
        A status can arrive before a tree that has its pane, so it waits
        in `_held_status` for the tree. This side's `_puts` go back on it.
        """
        self._tree_pipe = pipe
        for key, packet in list(self._puts.items()):
            self._put(key, packet)
        try:
            while True:
                before = pipe.bytes_in
                key, value = await pipe.receive()
                self.tree.pymux.peers.bytes_down += pipe.bytes_in - before
                if value is None:
                    ended = polkit_ident(key)
                    if ended is not None:
                        self.tree.pymux.polkit.remote_done(self, ended)
                    continue
                packet = decode_value(value)
                if not isinstance(packet, dict):
                    continue
                self.traffic.received(packet.get(Field.CMD))
                if packet.get(Field.CMD) == Packet.MIRROR_PROGRAM_STATUS:
                    pane_id = packet.get(Field.PANE_ID)
                    if isinstance(pane_id, int) and pane_id not in self.tree.panes:
                        self._held_status[pane_id] = packet
                        continue
                self._take(packet)
                if packet.get(Field.CMD) == Packet.TREE:
                    for pane_id in [each for each in self._held_status if each in self.tree.panes]:
                        self._take(self._held_status.pop(pane_id))
        except BrokenPipeError:
            pass
        finally:
            pipe.close()
            if self._tree_pipe is pipe:
                self._tree_pipe = None

    async def _read_pane(self, pipe: ChannelConnection) -> None:
        """
        Take one mirror's frames until its connection ends. Its first frame
        names the pane, and a newer connection of that pane wins: the
        mirror stopped and started again, and the newer one sends the
        whole page.
        """
        pane_id: int | None = None
        try:
            while True:
                before = pipe.bytes_in
                packet = await pipe.read()
                self.tree.pymux.peers.bytes_down += pipe.bytes_in - before
                self.traffic.received(packet.get(Field.CMD))
                named = packet.get(Field.PANE_ID)
                if pane_id is None and isinstance(named, int):
                    pane_id = named
                    self._panes[pane_id] = pipe
                if pane_id is not None and self._panes.get(pane_id) is pipe:
                    self._take(packet)
        except BrokenPipeError:
            pass
        finally:
            pipe.close()
            if pane_id is not None and self._panes.get(pane_id) is pipe:
                del self._panes[pane_id]

    async def _write(self, stream: anyio.abc.ByteStream) -> None:
        # A send that fails ends the link the read loop is holding.
        with suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
            async for outgoing in self._receive:
                self.traffic.sent(outgoing.kind, len(outgoing.encoded))
                await stream.send(outgoing.encoded)
                self.tree.pymux.peers.bytes_up += len(outgoing.encoded)
                waiting = self._receive.statistics().current_buffer_used
                self.traffic.written(time.monotonic() - outgoing.at, waiting, None)
        await stream.aclose()

    def _answers(self) -> dict[str, Handler]:
        "The calls the owner makes of this side."
        return {
            Method.PLUGIN: plugin_answerer(self.tree.pymux, lambda: self.address, dialled=True),
            Method.LOG: answer_log,
            Method.CLIPBOARD: clipboard_answerer(self.tree.pymux),
            Method.LIST_FILES: self._answer_names,
        }

    async def _answer_names(self, payload: bytes) -> bytes:
        "The owner completes `pymux receive` in a mirrored pane: its client here lists the directory."
        asked = decode(payload, NamesAsked)
        pane = self.tree.panes.get(asked.pane_id) if asked.pane_id is not None else None
        return encode(NamesListed(await self.relays.names_in(pane, asked.path)))

    def _refusal(self, packet: Message) -> str | None:
        """
        Read the owner's first packet: why the link cannot work, or
        `None` once the two speak a version in common. An owner too old
        to say a version sends something else first.
        """
        kind = packet.get(Field.CMD)
        if kind == Packet.WIRE:
            # The reader turned to the format this names; the answer is next.
            return None
        if kind == Packet.PEER_REFUSED:
            return str(packet.get(Field.ERROR) or "the server refused the link")
        if kind != Packet.PEER_ACCEPTED:
            return "upgrade pymux on %s: it names no version of the peer link" % (self.address,)
        upgrade = peer_upgrade(packet.get(Field.VERSION), packet.get(Field.OLDEST))
        if upgrade == "there":
            return "upgrade pymux on %s: it speaks the peer link up to version %s, and this server needs %s" % (
                self.address,
                packet.get(Field.VERSION),
                OLDEST_PEER_VERSION,
            )
        if upgrade == "here":
            return "upgrade pymux on this server: %s speaks the peer link from version %s, and this one up to %s" % (
                self.address,
                packet.get(Field.OLDEST),
                PEER_VERSION,
            )
        self.accepted = True
        theirs = packet.get(Field.VERSION)
        self.version = min(PEER_VERSION, theirs if isinstance(theirs, int) else 0)
        self.capabilities = capabilities_in_common(self.version, packet.get(Field.CAPABILITIES)) & frozenset(
            Capability(name) for name in self._named()
        )
        return None

    def can(self, capability: Capability) -> bool:
        "Whether the link to the owner carries `capability`."
        return capability in self.capabilities

    def _take(self, packet: Message) -> None:
        if packet.get(Field.CMD) == Packet.PING:
            self.send({Field.CMD: Packet.PONG})
            return
        if packet.get(Field.CMD) == Packet.POLKIT_ASK:
            self.tree.pymux.polkit.remote_asked(self, packet)
            return
        if packet.get(Field.CMD) == Packet.RESTARTING:
            self.restart = (
                str(packet.get(Field.MESSAGE) or "the server restarts"),
                anyio.current_time() + float(packet.get(Field.WAIT) or 0),
            )
            if self.stream is not None:
                self._carriers_at_restart = self.stream.stream.session.carriers
                self._restart_heard.set()
            return
        if packet.get(Field.CMD) == Packet.TREE:
            if packet.get(Field.SERVER):
                self.server = str(packet[Field.SERVER])
            try:
                self.tree.update(
                    str(packet.get(Field.SERVER) or self.address),
                    str(packet.get(Field.SERVER_ID) or ""),
                    packet.get(Field.ROWS) or {},
                    packet.get(Field.SIZES),
                )
            except Exception:
                # A tree this side cannot build leaves the last one standing.
                logger.exception("The sessions of %s could not be mirrored.", self.address)
                return
            self.tree.pymux.peers.reroute()
            return
        pane_id = packet.get(Field.PANE_ID)
        if packet.get(Field.CMD) == Packet.FORWARD:
            self._forward_asked(packet)
            return
        if packet.get(Field.CMD) == Packet.BROWSER:
            if self._tasks is not None:
                self._tasks.start_soon(self._browse, packet)
            return
        if packet.get(Field.CMD) == Packet.BROWSER_STOP:
            launch_id = self.browsers.get(str(packet.get(Field.BROWSER, "")))
            if launch_id is not None:
                self.tree.pymux.browsers.stop(launch_id)
            return
        if packet.get(Field.CMD) == Packet.MIRROR_OSC:
            pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
            if pane is not None:
                self.tree.pymux.outward.forward_osc(
                    pane,
                    str(packet.get(Field.CODE, "")),
                    str(packet.get(Field.DATA, "")),
                    acts=bool(packet.get(Field.ACTS, True)),
                )
            return
        if packet.get(Field.CMD) == Packet.MIRROR_PROGRAM_STATUS:
            pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
            statuses = getattr(pane.screen, "program_status", None) if pane is not None else None
            payloads = packet.get(Field.DATA)
            if pane is not None and statuses is not None and isinstance(payloads, list):
                # Checked as a pane's own report is: it came from a program.
                reports = [parse_report(payload) for payload in payloads if isinstance(payload, str)]
                statuses.replace([report for report in reports if report is not None])
                # A server that mirrors this one hears it too.
                for link in self.tree.pymux.peer_links():
                    link.send_program_status(pane)
                self.tree.pymux.terminals.sync_program_status()
                self.tree.pymux.invalidate(Woke.PANE_PROGRAM_STATUS)
            return
        if packet.get(Field.CMD) == Packet.MIRROR_CLIPBOARD_WRITE:
            pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
            write = _clipboard_write_of(packet)
            # Served under this server's own `set-clipboard`, as a
            # pane's OSC 52 is.
            if pane is not None and write is not None and self.tree.pymux.options.set_clipboard is Clipboard.ON:
                self.tree.pymux.rich_clipboard.serve_write(pane, write)
            return
        if packet.get(Field.CMD) == Packet.MIRROR_DND:
            pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
            if pane is not None:
                try:
                    dnd = DndPacket.decode(str(packet.get(Field.DATA, "")))
                except Malformed:
                    return
                self.tree.pymux.drag_and_drop.pane_said(pane, dnd)
            return
        if packet.get(Field.CMD) == Packet.MIRROR_KITTY_TRANSFER:
            pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
            if pane is not None:
                try:
                    command = TransferCommand.decode(str(packet.get(Field.DATA, "")))
                except TransferMalformed:
                    return
                self.tree.pymux.kitty_transfers.pane_said(pane, command)
            return
        if packet.get(Field.CMD) == Packet.MIRROR_KITTY_TRANSFER_TAKEN:
            pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
            if pane is not None:
                self.tree.pymux.kitty_transfers.owner_took(pane, str(packet.get(Field.DATA, "")))
            return
        if packet.get(Field.CMD) == Packet.MIRROR_CLIPBOARD_READ:
            self.tree.pymux.rich_clipboard.read_for_owner(self, str(packet.get(Field.DATA, "")))
            return
        if packet.get(Field.CMD) == Packet.MIRROR_COPIED:
            # A person's copy: the paste buffer of the sessions here, as a
            # copy mode here fills it (without the selection type), and
            # the terminal of the client a person here used last.
            pymux = self.tree.pymux
            text = str(packet.get(Field.DATA, ""))
            pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
            lender = None if pane is None else self._lender_used_last(pane)
            if pane is not None and lender is not None:
                # A person at a server further on reads copy mode through
                # this one, and the copy is theirs.
                lender.queue({Field.CMD: Packet.MIRROR_COPIED, Field.PANE_ID: int(pane.pane_id), Field.DATA: text})
                return
            if text:
                pymux.clipboard.set_data(ClipboardData(text))
            pymux.outward.write_user_clipboard(text, client=pymux.the_client_to_tell())
            return
        sink = self.sinks.get(pane_id) if isinstance(pane_id, int) else None
        if sink is None:
            return
        pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
        if pane is not None and pane.notice is not None:
            # The link is back for this pane, and the page under the notice is the owner's again.
            pane.notice = None
        try:
            sink.take(packet)
        except Exception:
            # One mirror that cannot take what it was sent must not end
            # the link for the others.
            logger.exception("Mirror of pane %s on %s failed a packet.", pane_id, self.address)

    # -- forwards through the link --------------------------------------

    async def forward(self, forward: Forward) -> str:
        "Open `forward` on the SSH connection of the link, tell the owner, and say what happened."
        said = await added(self.forwards, self._ssh_connection(), forward)
        self.send(forwards_packet(self.forwards, said))
        return said

    async def unforward(self, packet: Message) -> str:
        "Close the forward a `forward` packet with `remove` names, tell the owner, and say what happened."
        said = removed(self.forwards, packet)
        self.send(forwards_packet(self.forwards, said))
        return said

    def _ssh_connection(self) -> SSHClientConnection:
        if self.stream is None:
            raise CommandException("The link to %s is down." % (self.address,))
        connection = ssh_connection_of(self.stream)
        if connection is None:
            raise CommandException("The link to %s is no SSH connection, so it forwards nothing." % (self.address,))
        return connection

    async def _forwards_back(self, stream: PeerStream) -> None:
        "Open what was forwarded on the link's new connection, and tell the owner, which keeps no copy across a link."
        connection = ssh_connection_of(stream)
        if connection is None:
            return
        said = await self.forwards.reopen(connection)
        if said:
            self.tree.pymux.show_message("%s: %s" % (self.server or self.address, said))
        self.send(forwards_packet(self.forwards, said))

    def _forward_asked(self, packet: Message) -> None:
        """
        The owner asks for a forward, as a server asks an SSH client.

        **A new one is always asked of a person here.** Nobody here
        chose it: a program on the owner did, or a person there whose
        client cannot forward. So it goes to the client that shows the
        owner's pane that asked, or the one a person used last, and a
        yes runs `forward-port -p` here. Lillecarl/pyterm#442.
        """
        if packet.get(Field.REMOVE):
            if self._tasks is not None:
                self._tasks.start_soon(self.unforward, packet)
            return
        pymux = self.tree.pymux
        forward = forward_in(packet)
        pane_id = packet.get(Field.PANE_ID)
        pane = self.tree.panes.get(pane_id) if isinstance(pane_id, int) else None
        asking = (pymux.outward.download_client(pane) if pane is not None else None) or pymux.latest_client()
        if asking is None:
            logger.info("Nobody here confirms the forward %s that %s asked for.", forward.spell(), self.address)
            self.send(forwards_packet(self.forwards, "Nobody is attached to confirm %s." % (forward.spell(),)))
            return
        # Here and not at the top: the commands reach this module.
        from ..commands.forward_port import confirm_through

        asking.ask(
            "%s asks: %s" % (self.server or self.address, question(forward)),
            confirm_through(self, forward),
        )
        pymux.invalidate(Woke.FORWARDS_CHANGED)

    async def _browse(self, packet: Message) -> None:
        """
        The owner asks for a browser a program there drives
        (`Capability.BROWSERS`). This server's own launch asks the person
        here and starts it on their client, at the owner's port; then
        `-R` makes that port the same number on the owner's machine,
        which Chrome's `/json/version` needs. The browser and the forward
        go together: when the browser ends, when the owner stops it, and
        when the link goes. Lillecarl/pyterm#1068.
        """
        owners_id = str(packet.get(Field.BROWSER, ""))
        port = packet.get(Field.PORT)
        arguments = packet.get(Field.ARGUMENTS)

        def answer(fields: Message) -> None:
            self.send({Field.CMD: Packet.BROWSER_STARTED, Field.BROWSER: owners_id, **fields})

        if not isinstance(port, int) or port <= 0 or not isinstance(arguments, list):
            answer({Field.ERROR: "the peer could not read the launch"})
            return
        pymux = self.tree.pymux
        label = "%s: %s" % (self.server or self.address, packet.get(Field.NAME) or "a program")
        try:
            launch = await pymux.browsers.launch([str(one) for one in arguments], label, port=port)
        except BrowserRefused as refused:
            answer({Field.ERROR: str(refused)})
            return
        self.browsers[owners_id] = launch.launch_id
        where = Where(Direction.REMOTE, "127.0.0.1", port)
        try:
            try:
                connection = self._ssh_connection()
            except CommandException as error:
                answer({Field.ERROR: str(error)})
                return
            opened = await self.forwards.add(connection, Forward(*where, "127.0.0.1", port))
            if opened.error:
                answer({Field.ERROR: "cannot forward port %d to %s: %s" % (port, self.address, opened.error)})
                return
            answer({Field.PATH: launch.path, Field.REMOTE: launch.remote})
            await launch.ended.wait()
            self.send({Field.CMD: Packet.BROWSER_ENDED, Field.BROWSER: owners_id})
        finally:
            del self.browsers[owners_id]
            self.forwards.remove(where)
            pymux.browsers.stop(launch.launch_id)

    def _lender_used_last(self, pane: Pane) -> PeerLink | None:
        "The server that mirrors `pane` from here, when a person there used it after every client here."
        pymux = self.tree.pymux
        lenders = [link for link in pymux.peer_links() if any(source.pane is pane for source in link.sources.values())]
        lender = max(lenders, key=lambda link: link.last_used, default=None)
        latest = pymux.latest_client()
        if lender is None or (latest is not None and latest.last_used >= lender.last_used):
            return None
        return lender
