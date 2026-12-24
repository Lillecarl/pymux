"""
What the panes and the clients are told about each other's terminal.

A pane learns the cell size, the keyboard and the colours of the
clients that look at it; a client learns the pointer shape and the
keyboard flags of the pane it looks at. Each `sync_` sends only when the
answer changed since it last sent. Lillecarl/pyterm#777.

**A server that mirrors panes of this one is a viewer too.** It sends
what its own clients' terminals say (`PeerTerminal`), and this server
weighs that with its own clients, by the same rules, for the panes the
peer mirrors. A mirrored pane here is told nothing: its owner settles
its surroundings, and they arrive with its reads. Lillecarl/pyterm#761.
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from libpymux.protocol import Field, Packet
from pyte.images import ASSUMED_CELL_HEIGHT, ASSUMED_CELL_WIDTH
from pyte.keep import Keep
from pyte.keys.events import FormatOtherKeys, KeyboardFlag
from pyte.program_status import valid_id

from .enums import ExtendedKeys, ExtendedKeysFormat
from .log import logger
from .mirror.program import RemoteProgram
from .notify.osc import NO_PROGRESS
from .style.colors import theme_color_base
from .style.style import DEFAULT_THEME
from .wayland.portal import color_scheme_of, theme_background

if TYPE_CHECKING:
    from pyte.osc import ColorBase

    from .connection.client import ClientRole
    from .connection.client_state import ClientState
    from .core.main import Pymux
    from .core.pane import Pane
    from .core.session import Session
    from .ids import SessionId
    from .mirror.link import PeerLink

__all__ = ["PeerTerminal", "Terminals", "pointer_shape_of"]

#: What `extended-keys-format` tells a pane's screen.
OTHER_KEYS_FORMS = {
    ExtendedKeysFormat.XTERM: FormatOtherKeys.TILDE,
    ExtendedKeysFormat.CSI_U: FormatOtherKeys.CSI_U,
}


class KeyboardTold(NamedTuple):
    "What the panes were last told about the keyboard, so a sync that changes nothing walks no pane."

    #: The kitty flags every client's terminal reports (`Terminals.keyboard_source_flags`).
    source_flags: int
    #: Each session's `synthesize-key-events`.
    synthesize: tuple[tuple[SessionId, bool], ...]
    extended_keys: ExtendedKeys
    extended_keys_format: ExtendedKeysFormat


class PeerTerminal(NamedTuple):
    "What a peer's clients' terminals say, as the peer weighed them (`Terminals.peer_terminal`)."

    #: One cell in pixels, or None when no terminal there said.
    cell_size: tuple[int, int] | None
    #: The colours of the terminal there used last, or None.
    color_base: ColorBase | None
    #: What every keyboard there can report, in kitty's flags.
    keyboard_source_flags: int
    #: The theme of the client used last there, which a painted screen
    #: answers colour queries with.
    theme: str


def pointer_shape_of(pane: Pane | None) -> str:
    """
    The shape of the pointer that the program in a pane asks for.

    An empty string means that it asked for none, and that the
    terminal of the user picks the shape itself.
    """
    if pane is None:
        return ""
    return pane.screen.pointer_shapes.shape


def _mirrored(pane: Pane) -> bool:
    """
    Whether another server owns this pane. The owner answers its
    program, so it alone settles the pane's surroundings: two screens
    that place an image with two cell sizes reserve different cells.
    """
    return isinstance(pane.process, RemoteProgram)


class _Viewer(NamedTuple):
    "A terminal that said its cell size."

    last_used: int
    cell_size: tuple[int, int]
    #: Whether it watches the session asked about.
    watches: bool


class Terminals:
    "What each pane and each client was last told; the server's registry says the rest."

    #: What a hot upgrade does with each attribute; `pyte.keep` says.
    #: Every field is rebuilt: the next sync tells everybody again.
    KEEP: ClassVar[dict[str, Keep]] = {
        "pymux": Keep.REBUILT,
        "_kitty_flags_sent": Keep.REBUILT,
        "_keyboard_told": Keep.REBUILT,
        "_cell_size_sent": Keep.REBUILT,
        "_scheme_from": Keep.REBUILT,
    }

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux

        #: Kitty keyboard protocol flags last sent to the clients. (The
        #: flags of the focused pane; clients enable the protocol on
        #: their outer terminals accordingly.)
        self._kitty_flags_sent: int | None = None

        #: None: nothing was told yet.
        self._keyboard_told: KeyboardTold | None = None

        # The cell size the panes were last told. (None: nothing yet.)
        self._cell_size_sent: tuple[int, int] | None = None

        # What the portal's scheme was last worked out from.
        self._scheme_from: tuple[object, ...] | None = None

    def sync_pointer_shape(self) -> None:
        """
        Give every client the shape of the pointer that the pane it
        looks at asks for.

        Two clients can look at two panes, so this is answered for each
        of them. A client that moves to a pane which asks for no shape
        is told so, or the pointer keeps the shape of a pane that the
        user left.
        """
        try:
            for client, client_state in self.pymux._client_states.items():
                client.set_pointer_shape(self._pointer_shape_for(client, client_state))
        except Exception:
            logger.exception("Sending the shape of the pointer failed.")

    def pointer_moved(self, client: ClientRole) -> None:
        """
        One client's pointer moved, or left the window of its terminal.
        What it was over is told that it left, when it asked to be told,
        and the pointer takes the shape of what it is over now.
        Lillecarl/pyterm#901.
        """
        client_state = self.pymux._client_states.get(client)
        if client_state is not None:
            left = getattr(self._handler_under(client, client_state), "pointer_left", None)
            previous, client_state.pointer_left = client_state.pointer_left, left
            if previous is not None and previous != left:
                try:
                    previous()
                except Exception:
                    logger.exception("Telling a pane that the pointer left it failed.")
        self.sync_pointer_shape_of(client)

    def sync_pointer_shape_of(self, client: ClientRole) -> None:
        "The same for one client, whose pointer moved."
        client_state = self.pymux._client_states.get(client)
        if client_state is None:
            return
        try:
            # A move draws nothing, so a frame is asked for to carry the shape.
            if client.set_pointer_shape(self._pointer_shape_for(client, client_state)):
                client_state.app.invalidate()
        except Exception:
            logger.exception("Sending the shape of the pointer failed.")

    def _pointer_shape_for(self, client: ClientRole, client_state: ClientState) -> str:
        """
        A line's resize shape while the client drags it or the pointer is
        over it, else the shape the pane asks for. The mouse handler
        under the pointer says which line, so a line under a menu has
        none. Lillecarl/pyterm#821.
        """
        drag = client_state.border_drag
        if drag is not None:
            return drag.seam.pointer_shape
        shape = getattr(self._handler_under(client, client_state), "pointer_shape", None)
        if shape:
            return shape
        return pointer_shape_of(self.pymux.focus.pane_of(client_state))

    def _handler_under(self, client: ClientRole, client_state: ClientState) -> object | None:
        "The mouse handler under the client's pointer, or None outside its window."
        cell = client.pointer_cell
        if cell is None:
            return None
        column, row = cell
        handlers = client_state.app.renderer.mouse_handlers.mouse_handlers.get(row)
        return handlers.get(column) if handlers is not None else None

    def sync_progress(self) -> None:
        """
        Give every client the progress of the pane it looks at, as the
        pointer's shape above. Lillecarl/pyterm#790.
        """
        try:
            for client, client_state in self.pymux._client_states.items():
                pane = self.pymux.focus.pane_of(client_state)
                client.set_progress(pane.progress if pane is not None else NO_PROGRESS)
        except Exception:
            logger.exception("Sending the progress failed.")

    def program_status(self) -> dict[str, str]:
        """
        The OSC 7501 records of every pane, as report payloads by the id
        a client's terminal holds them under: `pane<N>` and then the
        program's own. Two panes would share a root record otherwise,
        and the spec has a record say which terminal it came from. One
        that no longer fits the limits under the prefix stays inside.
        """
        records: dict[str, str] = {}
        for pane in list(self.pymux.panes_by_id.values()):
            statuses = getattr(pane.screen, "program_status", None)
            if statuses is None or not statuses.records or self.pymux._place_of(pane) is None:
                continue
            prefix = "pane%d" % pane.pane_id
            for id, record in statuses.records.items():
                relay = prefix + "/" + id if id else prefix
                if valid_id(relay):
                    records[relay] = record.payload(relay)
        return records

    def sync_program_status(self) -> None:
        "Give every client's terminal the records of the panes. Lillecarl/pyterm#929."
        try:
            records = self.program_status()
            for client in self.pymux._client_states:
                client.set_program_status(records)
        except Exception:
            logger.exception("Sending the program status failed.")

    def keyboard_source_flags(self) -> int:
        """
        What the terminals of the clients can report of the keyboard
        protocol, in the flags of that protocol.

        A pane may be looked at by several clients at once, and a key
        can come from any of them. So only what every attached client
        can report counts. No client at all reports nothing.

        Only an attached client counts. A connection that runs one
        command and leaves has no terminal of the user behind it, and
        it never asked one what it does.
        """
        # **The temporary client of a socket command is not here.** It
        # never asked a terminal anything, so its report of nothing
        # would drag the mask of every real client down with it for as
        # long as the command runs. Lillecarl/pyterm#422.
        masks = [
            client.replies.kitty_source_flags
            for client, client_state in self.pymux._client_states.items()
            if not client_state.nobody_there
        ]
        masks += [terminal.keyboard_source_flags for _link, terminal in self.viewing_peers()]
        if not masks:
            return 0
        common = masks[0]
        for mask in masks[1:]:
            common &= mask
        return common

    def sync_keyboard_source_flags(self) -> None:
        """
        Tell every pane what the keyboards of the clients can report.

        A pane answers the query of its program with the flags that it
        really gets, and that answer needs this. (Only walks the panes
        when something changed.)
        """
        told = KeyboardTold(
            source_flags=self.keyboard_source_flags(),
            synthesize=tuple(
                (session.session_id, session.options.synthesize_key_events) for session in self.pymux.sessions
            ),
            extended_keys=self.pymux.options.extended_keys,
            extended_keys_format=self.pymux.options.extended_keys_format,
        )
        if told == self._keyboard_told:
            return
        self._keyboard_told = told
        for pane in list(self.pymux.panes_by_id.values()):
            self.tell_pane_about_keyboard(pane)
        self.tell_peers()

    def viewing_peers(self) -> list[tuple[PeerLink, PeerTerminal]]:
        "The servers that mirror a pane of this one, each with what its terminals say."
        viewing = []
        for link in self.pymux.peer_links():
            if link.sources and link.terminal is not None:
                viewing.append((link, link.terminal))
        return viewing

    def peer_terminal(self) -> PeerTerminal:
        """
        What this server's viewers' terminals say, for a server whose
        panes it mirrors: the answers its own panes get.
        """
        return PeerTerminal(
            self._known_cell_size(), self.latest_client_color_base(), self.keyboard_source_flags(), self.latest_theme()
        )

    def tell_peers(self) -> None:
        "Tell every server this one mirrors panes of what the terminals here say, when it changed."
        if not self.pymux.peers.by_address:
            return
        terminal = self.peer_terminal()
        for peer in self.pymux.peers.by_address.values():
            peer.tell_terminal(terminal)

    def sync_viewers(self) -> None:
        "Tell every pane again what its viewers' terminals are: a peer's changed, came or went."
        self.sync_cell_size()
        self.sync_keyboard_source_flags()
        self.sync_color_bases()

    def cell_size(self, session: Session | None = None) -> tuple[int, int]:
        """
        How big one cell is, in pixels, for the panes of this server, or
        for those of `session`.

        **The cell of the client a person used last**, of `session` when
        one watches it. A pane serves several clients and they do not
        share a cell size, so one of them has to speak for the pane, and
        every other terminal stretches a picture drawn for that cell. The
        terminal in front of the person draws it pixel for pixel: a
        Wayland window drawn for a 7x16 cell was grainy and 1.4 times too
        wide in a kitty with a 10x18 one. Lillecarl/pyterm#755. Clients
        nobody typed in tie, and the first to attach wins.

        A client that never answered "CSI 16 t" is passed over rather
        than counted at its default, and a connection that runs one
        command and leaves is not a terminal anybody is looking at.
        With nobody to ask, the panes keep the size `pyte` assumes.
        Lillecarl/pyterm#371.

        A peer that mirrors a pane of `session` watches it, and a peer
        is used when a person there types into a mirror.
        """
        return self._known_cell_size(session) or (ASSUMED_CELL_WIDTH, ASSUMED_CELL_HEIGHT)

    def _known_cell_size(self, session: Session | None = None) -> tuple[int, int] | None:
        "`cell_size` when some terminal said one, else None."
        known: list[_Viewer] = [
            _Viewer(
                client_state.last_used,
                (client.graphics.cell_width, client.graphics.cell_height),
                client_state.session is session,
            )
            for client, client_state in self.pymux._client_states.items()
            if not client_state.nobody_there and client.graphics.cell_size_known
        ]
        for link, terminal in self.viewing_peers():
            if terminal.cell_size is not None:
                watches = any(self.pymux.session_holding(source.pane) is session for source in link.sources.values())
                known.append(_Viewer(link.last_used, terminal.cell_size, watches))
        watching = [viewer for viewer in known if viewer.watches] or known
        if not watching:
            return None
        return max(watching, key=lambda viewer: viewer.last_used).cell_size

    def sync_cell_size(self) -> None:
        """
        Tell every pane how big a cell is. (Only walks the panes when
        the answer changed.)

        A client attaching, a client leaving and a terminal answering
        the query all reach this. The answer moves rarely: it takes the
        client that speaks for the panes going away, or the first one
        ever to answer.
        """
        size = self.cell_size()
        if size == self._cell_size_sent:
            return
        self._cell_size_sent = size
        for pane in list(self.pymux.panes_by_id.values()):
            self.tell_pane_about_cell_size(pane)
        self.tell_peers()

    def tell_pane_about_cell_size(self, pane: Pane) -> None:
        """
        Tell one pane how big a cell is. Never raises: this runs when a
        client attaches and when a pane starts, and neither may stop
        for it.
        """
        # A window pane's screen, or an older ptterm's, cannot be told.
        # It then keeps the size `pyte` assumes.
        with suppress(AttributeError):
            screen: Any = pane.screen
            if not _mirrored(pane):
                screen.set_cell_size(*self.cell_size())

    def sync_keyboard(self) -> None:
        """
        Tell the panes and the clients everything about the keyboard.

        `set-option extended-keys` calls this, because that option
        moves both halves at once: what a pane may ask for, and what
        the terminal of a client is put into. Lillecarl/pyterm#175.
        """
        self.sync_keyboard_source_flags()
        self.sync_kitty_flags()

    def tell_pane_about_keyboard(self, pane: Pane) -> None:
        """
        Tell one pane what the keyboards of the clients can report.

        Never raises: this runs when a client attaches and when a pane
        starts, and neither may stop for it.
        """
        try:
            screen: Any = pane.screen
            if _mirrored(pane):
                return
        except Exception:
            return
        # A window pane's screen knows nothing about the keyboard of the
        # host. It then claims what a pane asks for.
        with suppress(AttributeError):
            screen.set_keyboard_source(
                self.keyboard_source_flags(),
                self.pymux.options_of_pane(pane).synthesize_key_events,
                self.pymux.options.extended_keys is not ExtendedKeys.OFF,
                OTHER_KEYS_FORMS[self.pymux.options.extended_keys_format],
            )

    def tell_pane_about_colours(self, pane: Pane) -> None:
        """
        Tell one pane what the colours around it are: the theme's,
        when the theme owns the whole screen, and the terminal of the
        latest client otherwise. Never raises: a pane that starts
        without either, or whose embedder knows no `set_color_base`,
        answers from the table `pyte` reports, as before.
        Lillecarl/pyterm#285.
        """
        try:
            if _mirrored(pane):
                return
            # The theme colours the whole screen, and the palette
            # a program asks for is part of that screen.
            #
            # **A pane has one palette and its clients may have two
            # themes.** So this takes the theme of the client a
            # person used last, which is the rule the line below
            # already follows for a terminal's own colours, and the
            # one that decides where a browser opens.
            # Lillecarl/pyterm#225.
            painted = self.pymux.options_of_pane(pane).paint_screen
            base = theme_color_base(self.latest_theme()) if painted else self.latest_client_color_base()
            if base is None:
                return
            pane.screen.set_color_base(base)
        except Exception:
            # The pane keeps the base it had, and the log says what
            # was swallowed: a pane that answers from the wrong table
            # is a fault nobody sees otherwise.
            logger.exception("Telling a pane about the colours failed.")

    def sync_color_bases(self) -> None:
        """
        Tell every pane what the terminal of the latest client draws
        with.

        A pane answers the colour queries of its program with the
        theme of that terminal, so what a program learns is what the
        person in front of it sees. The latest is the client a person
        used last, by the stamp that `window-size latest` reads -- the
        same rule that decides where a browser opens.

        Nothing attached, or a client that answered nothing, leaves
        every pane on the table `pyte` reports. Lillecarl/pyterm#285.
        """
        for pane in list(self.pymux.panes_by_id.values()):
            self.tell_pane_about_colours(pane)
        self.sync_color_scheme()
        self.tell_peers()

    def sync_color_scheme(self) -> None:
        """
        Tell the portal whether the screen of the client used last is
        light or dark, for the programs in window panes.
        Lillecarl/pyterm#814.

        The background decides: the theme's under `paint-screen`, drawn
        swapped under `swap-light-and-dark-colors`, and the terminal's own
        otherwise, since that is what shows behind the panes. Nothing
        attached leaves the last answer standing. A client's every key
        reaches this, so the answer is worked out again only when what it
        is worked out from moved.
        """
        latest = self.pymux.latest_client()
        if latest is None:
            return
        painted = latest.session.options.paint_screen
        theme = latest.theme_in_use
        swapped = painted and latest.options.swap_light_and_dark_colors
        background = None
        if not painted:
            # The in-process connection never asked its terminal.
            with suppress(AttributeError):
                background = latest.default_colors.background
        source = (theme, painted, swapped, background)
        if source == self._scheme_from:
            return
        self._scheme_from = source
        self.pymux.portal.scheme_is(color_scheme_of(background or theme_background(theme), swapped))

    def latest_theme(self) -> str:
        """
        The theme of the client a person used last.

        What a pane answers a colour query with, when the theme owns
        the screen. A theme belongs to one client now, and a pane
        belongs to all of them, so this is the tie break; nothing
        attached falls back to the theme a new client starts on.
        Lillecarl/pyterm#225.
        """
        peer = self._latest_peer()
        if peer is not None:
            return peer.theme
        latest = self.pymux.latest_client()
        return DEFAULT_THEME if latest is None else latest.theme_in_use

    def _latest_peer(self) -> PeerTerminal | None:
        "What a peer's terminals say, when a person used it after every client here; else None."
        latest = self.pymux.latest_client()
        peer = max(self.viewing_peers(), key=lambda viewing: viewing[0].last_used, default=None)
        if peer is not None and (latest is None or peer[0].last_used > latest.last_used):
            return peer[1]
        return None

    def latest_client_color_base(self) -> ColorBase | None:
        """
        The colour base of the client a person used last, or `None`
        when nobody is attached, or when that client asked its terminal
        nothing. A peer used after every client here speaks for its own
        terminals.
        """
        peer = self._latest_peer()
        if peer is not None:
            return peer.color_base
        latest = self.pymux.latest_client()
        if latest is None:
            return None
        try:
            return latest.default_colors.color_base()
        except AttributeError:
            # A connection that never asked its terminal -- the
            # in-process one -- has no colours to hand over.
            return None

    def keyboard_flags_for_client(self) -> int:
        """
        What the terminal of a client is asked to report.

        Two things ask. The pane in front of the person asks for what
        its program pushed, and that has to reach the terminal or the
        program does not get the keys it wants. **pymux asks as well.**
        A bare Escape is also the first byte of every escape sequence,
        so a terminal that does not disambiguate leaves the parser
        holding it until a timeout says no more is coming: half a
        second before the command line closes, and the same half second
        before any alt key does anything. A terminal that
        disambiguates sends "CSI 27 u", which starts nothing, so the
        key arrives on the press.

        The two are one set of flags, because one terminal sends the
        keys of both. A pane reads what it asked for all the same: the
        key data reaches it as the terminal wrote it, and
        `Screen.encode_key` writes it again in the encoding of that
        pane. Lillecarl/pyterm#166.

        `set-option extended-keys off` asks for nothing at all, and
        the client then writes "CSI = 0 ; 1 u" to put the terminal
        back in the legacy encoding. Lillecarl/pyterm#175.
        """
        if self.pymux.options.extended_keys is ExtendedKeys.OFF:
            return 0
        return KeyboardFlag.DISAMBIGUATE | self.pymux.focus.focused_kitty_flags()

    def sync_kitty_flags(self) -> None:
        """
        Send the kitty keyboard protocol flags to all clients, so that
        they can enable the protocol on their outer terminals. (Only
        sends when the value changed.)
        """
        flags = self.keyboard_flags_for_client()
        if flags == self._kitty_flags_sent:
            return
        self._kitty_flags_sent = flags
        try:
            for connection in self.pymux.connections:
                connection.send_packet({Field.CMD: Packet.KITTY_KEYBOARD, Field.DATA: {"flags": flags}})
        except Exception:
            logger.exception("Sending kitty keyboard flags failed.")
