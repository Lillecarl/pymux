"""
One pane, lent to one peer: the owner's side of a mirror.

The peer is sent the pane's page as frames (`pyte.grid`): the rows
that changed since the frame before, and the cursor. **Each mirror has
a connection of its own**, beside the link (`PANE_LABEL`), so a busy
pane holds up no other pane and no tree. **A frame is built once the
last one is on its way**, so it holds the page as it is then, and a
change while it waits needs no second frame. A peer that cannot keep
up gets fewer frames of newer pages, never a queue of old ones.
Lillecarl/pyterm#761, Lillecarl/pyterm#1135.

While the person at the peer is in copy mode, the frames show copy mode
instead, which runs here (`MirrorCopy`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import anyio
from libpymux.protocol import Capability, Field, Message, Packet
from pyte.grid import GridWriter

from ..log import logger
from ..pipes.base import BrokenPipeError
from .copying import MirrorCopy, Place

if TYPE_CHECKING:
    from collections.abc import Callable

    from ptterm.control import TerminalControl

    from pymux.core.pane import Pane

    from ..pipes.base import PipeConnection
    from .link import PeerLink

__all__ = ["PANE_LABEL", "MirrorSource"]

#: The label of the connection that carries one mirror's frames, which
#: the owner opens beside the link and the peer accepts.
PANE_LABEL: Final = "pymux-pane"


class MirrorSource:
    "A follower of one pane's control, which sends the peer its page."

    def __init__(self, link: PeerLink, pane: Pane, control: TerminalControl) -> None:
        self.link = link
        self.pane = pane
        self.control = control
        self.writer = GridWriter(by_hash=link.can(Capability.IMAGES_BY_HASH))
        #: The peer said nobody there watches this pane.
        self.paused = False
        #: Set when the page may have changed since the last frame.
        self.wanted = anyio.Event()
        #: This mirror's own connection, once open (`run`).
        self.pipe: PipeConnection | None = None
        self._stopped = False
        #: A terminal window with the focus shows the mirror (`Focus.sync_panes`).
        self.focused = False
        #: The copy mode the person at the peer is in, which the frames show.
        self.copying: MirrorCopy | None = None
        #: The peer resumed and holds its window until a frame comes,
        #: so the next frame goes out though nothing changed.
        self.answer_owed = False
        #: What the peer was last told the program registered for drag
        #: and drop, or None before it was told.
        self.registration: dict[str, Any] | None = None
        #: The palette entries the peer was last told the program set.
        self.palette: tuple[tuple[int, str], ...] = ()
        #: Where the peer was last told copy mode stands. A mirror of a
        #: mirror hears the place move in frames that change no cell.
        self.place: Place | None = None

    def start(self) -> None:
        self.control.followers.append(self)
        self.link.connection.spawn(self.run())
        self.queue()

    def stop(self) -> None:
        self.paused = True
        self._stopped = True
        self.wanted.set()
        if self.pipe is not None:
            self.pipe.close()
        if self in self.control.followers:
            self.control.followers.remove(self)
        if self.copying is not None:
            self.copying.end()

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        if self.paused:
            self.paused = False
            self.answer_owed = True
            self.queue()

    def copy(self, scroll: bool = False, at: Place | None = None) -> None:
        "Open copy mode for the peer, one wheel step up with `scroll` or at `at`, unless it is open."
        if self.copying is not None:
            return
        self.copying = MirrorCopy(self, self.control.terminal, at)
        # The peer keeps the pane's images under copy mode, for when it ends.
        self.writer = self.writer.after(keep=True)
        self.link.connection.spawn(self.copying.run(scroll))

    def copy_ended(self, copy: MirrorCopy) -> None:
        if self.copying is copy:
            self.copying = None
            self.writer = self.writer.after()
            self.queue()

    def changed(self) -> None:
        "The pane's picture may have changed (`Follower`)."
        if self.copying is not None:
            self.copying.page_changed()
        else:
            self.queue()

    def queue(self) -> None:
        "Ask for a frame, which `run` builds once the connection took the last one."
        if not self.paused:
            self.wanted.set()

    async def run(self) -> None:
        "Open this mirror's connection, and send a frame each time one is wanted, until the mirror stops."
        try:
            self.pipe = pipe = await self.link.connection.pipe_connection.open_beside(PANE_LABEL)
        except BrokenPipeError:
            return
        try:
            encode = await self.link.turn(pipe)
            while not self._stopped:
                await self.wanted.wait()
                if self._stopped:
                    break
                await pipe.writable()
                self.wanted = anyio.Event()
                encoded = self._encoded(encode)
                if encoded is not None:
                    self.link.traffic.sent(Packet.MIRROR_FRAME, len(encoded))
                    await pipe.write(encoded)
        except BrokenPipeError:
            pass
        finally:
            pipe.close()
            self.pipe = None
            self.link.mirrors_sent += pipe.bytes_out

    def _encoded(self, encode: Callable[[Message], bytes]) -> bytes | None:
        try:
            packet = self.frame()
            return None if packet is None else encode(packet)
        except Exception:
            # One pane whose page cannot be sent ends its own mirror, not the link.
            logger.exception("Sending pane %s to a peer failed.", self.pane.pane_id)
            self.link.lost(self)
            return None

    def frame(self) -> Message | None:
        "The packet of the next frame, as the page stands now, or `None` when nothing changed."
        if self.paused:
            return None
        screen = self.control.screen
        place = None if self.control.mirror is None else self.control.mirror.copying
        if self.copying is not None:
            # The pane's title stays over its copy mode.
            self.copying.screen.titles.window = screen.titles.window
            screen = self.copying.screen
            place = self.copying.place
        frame: dict[str, Any] | None = self.writer.frame(screen)
        owed, self.answer_owed = self.answer_owed, False
        if self.link.can(Capability.DND):
            # The pane's own screen holds it, and copy mode's holds none.
            registration = self.control.screen.kitty_dnd.registration(
                self.link.connection.pymux.drag_and_drop.machine_id
            )
            if registration != self.registration:
                self.registration = registration
                frame = {**(frame or {}), "dnd": registration}
        # The program's OSC 4 entries, which the frames' cells only name
        # by number. The peer's own `allow-program-palette` decides
        # whether it draws them. An older peer ignores the field.
        # Lillecarl/pyterm#924.
        program_palette = self.control.screen.colors.program_palette()
        palette = () if program_palette is None else program_palette.entries
        if palette != self.palette:
            self.palette = palette
            frame = {**(frame or {}), "palette": [list(entry) for entry in palette]}
        if frame is None:
            if not owed and place == self.place:
                return None
            frame = {}
        self.place = place
        return {
            Field.CMD: Packet.MIRROR_FRAME,
            Field.PANE_ID: int(self.pane.pane_id),
            Field.FRAME: frame,
            Field.COPYING: None if place is None else list(place),
        }
