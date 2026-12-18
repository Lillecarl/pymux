"""
A pymux client whose terminal is a pyte screen.

A pane stream shows a pane's own screen, and what pymux draws over a pane
is not on it: copy mode, the clock, a popup, a prompt, the status line.
A client draws all of those, so this is a client -- the same `start-gui`
a terminal's client sends -- and pyte stands where the terminal would.
`PaneView` then sends that screen to a browser exactly as it sends a
pane's. Lillecarl/pyterm#483.

**pyte is the outer terminal, in both directions.** pymux's client sets
the keyboard modes it wants on its terminal, so a key a browser names is
spelled by this screen's `encode_key_event`, and the answers a terminal
gives to a query go back as input. Nothing here knows an escape sequence.

**It is a client, so it counts as one.** It sits in `list-clients`, and
unless it is read-only it votes on the size of a window. A pane stream is
the thing to use for a viewer that should leave no mark.

It holds no socket: `send` is how a packet leaves, and `take_packet` is
how one arrives, so a unix socket, a test's pipe and a relay are three
callers of one thing.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import AsyncIterable, Awaitable, Callable
from typing import Any
from urllib.parse import unquote

import anyio
from libpymux.protocol import Field, Packet
from pyte.keys.unhearable import Unhearable
from pyte.mouse import mouse_report
from pyte.osc import Osc
from pyte.screen import Screen
from pyte.sequences.reports import FocusReport
from pyte.streams import GroundTimer, Stream

from pymux.client.terminal import DETECTION_QUERIES
from pymux.keys.key_spelling import event_however_it_is_written
from pymux.log import logger
from pymux.web.notices import NOTIFICATION_CLICK, Notices, click_report
from pymux.web.protocol import (
    FOCUS,
    MOUSE,
    PROBE,
    PaneView,
    Typed,
    encode_unsent,
    mouse_of,
    probe_line,
    typed_of,
)

__all__ = ["CLIENT_OPTIONS", "SessionScreen", "client_options_of", "run_session"]

#: What this terminal says it is. pyte answers as xterm does, and holds
#: 24-bit colour, so the client need not guess down to 256.
TERM = "xterm-256color"
COLORTERM = "truecolor"
COLOR_DEPTH = "DEPTH_24_BIT"

#: What a viewer says when its element changed size.
SIZE = "size"

#: The most rows or columns a viewer may ask for. A screen of a thousand
#: by a thousand is a million cells, and a number past that is a mistake
#: or somebody seeing what happens.
LARGEST = 1000

#: How long a sequence may stay open before the next bytes drop it, the
#: same five seconds a pane uses. Lillecarl/pyterm#487.
_GROUND_TIMEOUT = 5

#: What a viewer is told when the client options set on its client
#: change, so the page keeps them for its next connection.
CLIENT_OPTIONS = "client-options"

#: What a viewer is told to do, under `action` (`PageAction`), by
#: `web-page`. Lillecarl/pyterm#1076.
PAGE = "page"

#: The most client options a page may name. ClientOptions holds about
#: thirty; this only stops a query from growing without bound.
_MOST_OPTIONS = 200


def client_options_of(text: str) -> list[list[str]]:
    """
    The `[name, value]` pairs a page kept, out of its query: URL-quoted
    JSON. What is not such a pair is left out; the server says what is
    wrong with a name or a value it gets.
    """
    if not text:
        return []
    try:
        found = json.loads(unquote(text))
    except ValueError:
        return []
    if not isinstance(found, list):
        return []
    return [
        [name, value]
        for name, value in (one for one in found[:_MOST_OPTIONS] if isinstance(one, list) and len(one) == 2)
        if isinstance(name, str) and isinstance(value, str)
    ]


class SessionScreen:
    """
    One client of a pymux server, drawn on a pyte screen.

    `send` takes a packet as the server reads it: a dict with `cmd`.
    """

    def __init__(
        self,
        rows: int,
        columns: int,
        send: Callable[[dict[str, Any]], None],
        read_only: bool = False,
        client_options: list[list[str]] | None = None,
    ) -> None:
        self._send = send
        self.read_only = read_only
        #: The client options set on this client, as the server last
        #: said them, and whether the viewer has heard them since.
        self.client_options: list[list[str]] = list(client_options or [])
        self.client_options_told = True
        self.screen = Screen(rows, columns, write_process_input=self._answer, osc_func=self._osc)
        self._stream = Stream(self.screen)
        self._ground_timer = GroundTimer(self._stream, _GROUND_TIMEOUT, time.monotonic)
        self._view = PaneView()
        self._notices = Notices()
        #: Messages for the viewer that are not frames, oldest first.
        self.told: list[dict[str, Any]] = []

    # -- the client side of the wire -----------------------------------

    def start(self) -> None:
        "Ask for the user interface, the way a terminal's client does."
        self._send_size()
        self._send(
            {
                Field.CMD: Packet.START_GUI,
                Field.DETACH_OTHERS: False,
                Field.READ_ONLY: self.read_only,
                Field.COLOR_DEPTH: COLOR_DEPTH,
                Field.TERM: TERM,
                Field.COLORTERM: COLORTERM,
                Field.CLIENT_OPTIONS: self.client_options,
                Field.KEEPS_OPTIONS: True,
                Field.WEB_PAGE: True,
            }
        )
        # The server reads the answers only after this packet, and this
        # screen answers as it is fed, so the packet goes first. Without
        # the queries the server never learns that this terminal draws
        # images. Lillecarl/pyterm#720.
        self._send({Field.CMD: Packet.DETECT})
        self._ground_timer.feed(DETECTION_QUERIES.decode("ascii"))

    def take_packet(self, packet: dict[str, Any]) -> bool:
        """
        Read one packet from the server. True when the connection ends.

        Output is fed and nothing else: a frame is asked for separately,
        because a server writes a frame as several packets and one frame
        a viewer sees per packet would be most of them half drawn.
        """
        kind = packet.get(Field.CMD)
        if kind == Packet.OUT:
            # No loop schedules this viewer, so a sequence expires at
            # the next packet instead of at its deadline.
            self._ground_timer.expire()
            self._ground_timer.feed(packet[Field.DATA])
        elif kind == Packet.CLIENT_OPTIONS:
            told = packet.get(Field.CLIENT_OPTIONS)
            if isinstance(told, list) and told != self.client_options:
                self.client_options = told
                self.client_options_told = False
        elif kind == Packet.PAGE:
            # `web-page`: the page acts. Lillecarl/pyterm#1076.
            self.told.append({"type": PAGE, "action": str(packet.get(Field.DATA, ""))})
        elif kind in (Packet.EXIT, Packet.ERR):
            return True
        return False

    def resize(self, rows: int, columns: int) -> None:
        "The viewer's element took another size."
        self.screen.resize(rows, columns)
        self._send_size()

    def _send_size(self) -> None:
        self._send({Field.CMD: Packet.SIZE, Field.DATA: [self.screen.lines, self.screen.columns]})

    def _answer(self, data: str) -> None:
        "What the terminal says back to a query goes in as input."
        self._send({Field.CMD: Packet.IN, Field.DATA: data})

    def _osc(self, code: str, param: str) -> None:
        "An OSC the server wrote for this terminal: a notification goes to the viewer (`notices.py`)."
        if code != Osc.NOTIFICATION:
            return
        taken = self._notices.take(param)
        if taken.answer is not None:
            self._answer(taken.answer)
        if taken.message is not None:
            self.told.append(taken.message)

    # -- the viewer side -----------------------------------------------

    def welcome(self) -> dict[str, Any]:
        return self._view.welcome(self.screen, self.screen.writes, not self.read_only)

    def take_told(self) -> list[dict[str, Any]]:
        "The messages for the viewer that are not frames, which are then sent."
        told = self.told.copy()
        self.told.clear()
        return told

    def options_untold(self) -> dict[str, Any] | None:
        "The client options, when they changed since the viewer heard them."
        if self.client_options_told:
            return None
        self.client_options_told = True
        return {"type": CLIENT_OPTIONS, "options": self.client_options}

    async def frame(self) -> dict[str, Any] | None:
        "What the viewer has not seen, or None."
        await encode_unsent(self._view, self.screen)
        return self._view.frame(self.screen, self.screen.writes)

    def take(self, data: str | bytes) -> str | None:
        """
        Read one message from the viewer, and answer why not if refused.

        The same messages a pane stream takes. They become input of this
        client, which pymux reads as it reads a person's keyboard, so its
        bindings, its prefix and copy mode all answer.
        """
        try:
            message = json.loads(data)
        except ValueError:
            return "that is not JSON"
        if not isinstance(message, dict):
            return "a message is an object"

        # A pane has a size of its own, and a client does not: only the
        # viewer knows how many cells its element holds.
        if message.get("type") == SIZE:
            rows, columns = message.get("rows"), message.get("columns")
            if (
                not isinstance(rows, int)
                or not isinstance(columns, int)
                or not 0 < rows <= LARGEST
                or not 0 < columns <= LARGEST
            ):
                return "a size message needs rows and columns from 1 to %d" % LARGEST
            self.resize(rows, columns)
            return None

        if message.get("type") == PROBE:
            print(probe_line(message), file=sys.stderr, flush=True)
            return None

        if message.get("type") == FOCUS:
            # A focused client keeps back the notifications of the window
            # it shows, so a page in a pocket says it lost the focus.
            if self.screen.reports_focus:
                self._answer(str(FocusReport(bool(message.get("focused")))))
            return None

        if message.get("type") == NOTIFICATION_CLICK:
            report = click_report(message.get("id"))
            if report is None:
                return "a notification-click message needs the id of a notification"
            self._answer(report)
            return None

        if message.get("type") == MOUSE:
            try:
                mouse = mouse_of(message)
            except ValueError as refused:
                return str(refused)
            if self.read_only:
                return "this client only watches"
            # pymux's client asked this screen for mouse reports, as it
            # asks a terminal; a viewer of a client with the mouse off
            # sends nothing. Lillecarl/pyterm#952.
            report = mouse_report(self.screen, mouse)
            if report is not None:
                self._send({Field.CMD: Packet.IN, Field.DATA: self.screen.encode_report(report)})
            return None

        try:
            typed = typed_of(message)
        except ValueError as refused:
            return str(refused)

        # A read-only client refuses keys in the server as well; this says
        # why instead of dropping them.
        if self.read_only:
            return "this client only watches"

        try:
            self._send({Field.CMD: Packet.IN, Field.DATA: self._spelled(typed)})
        except Unhearable as refused:
            return str(refused)
        return None

    def _spelled(self, typed: Typed) -> str:
        """
        The bytes a terminal would send for what the viewer typed.

        **This screen spells them, because it is the terminal.** pymux's
        client asks its terminal for a keyboard protocol, and the answer
        is held here and nowhere else.
        """
        if not typed.named:
            return self.screen.wrap_paste(typed.text) if typed.bracketed else typed.text

        spelled = []
        for name in typed.text.split():
            try:
                event = event_however_it_is_written(name)
            except ValueError:
                # Not a key anybody names; `send-keys` types it as text.
                spelled.append(name)
                continue
            spelled.append(self.screen.encode_key_event(event, exactly=True))
        return "".join(spelled)


async def run_session(
    stream: anyio.abc.ByteStream,
    to_viewer: Callable[[dict[str, Any]], Awaitable[None]],
    from_viewer: AsyncIterable[str | bytes],
    rows: int,
    columns: int,
    read_only: bool = False,
    client_options: list[list[str]] | None = None,
) -> None:
    """
    Be one client of the server at the other end of `stream`, for one
    viewer, until either of them stops.

    **A frame goes out per read of the socket, not per packet.** The
    server writes one frame as several packets, and a viewer sent one
    frame each would be shown most of them half drawn. A read takes what
    has arrived, which is usually the whole frame.

    **The packets queue before they are sent.** `SessionScreen` takes a
    synchronous `send`, the way a terminal answers a query while it is
    parsed, so what it writes waits here and one flush sends it.
    """

    outgoing: list[bytes] = []

    def send(packet: dict[str, Any]) -> None:
        outgoing.append(json.dumps(packet).encode("utf-8") + b"\0")

    # Both directions flush, and two sends at once on one socket raise
    # BusyResourceError: a long paste fills the socket while the other
    # task answers a query.
    sending = anyio.Lock()

    async def flush() -> None:
        async with sending:
            while outgoing:
                await stream.send(outgoing.pop(0))

    session = SessionScreen(rows, columns, send, read_only=read_only, client_options=client_options)
    session.start()
    await flush()
    await to_viewer(session.welcome())

    async with anyio.create_task_group() as both:

        async def from_the_server() -> None:
            buffer = b""
            while True:
                try:
                    data = await stream.receive()
                except anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError:
                    break
                buffer += data
                ended = False
                while b"\0" in buffer:
                    raw, buffer = buffer.split(b"\0", 1)
                    if raw and session.take_packet(json.loads(raw.decode("utf-8"))):
                        ended = True
                await flush()
                options = session.options_untold()
                if options is not None:
                    await to_viewer(options)
                for message in session.take_told():
                    await to_viewer(message)
                frame = await session.frame()
                if frame is not None:
                    await to_viewer(frame)
                if ended:
                    break
            both.cancel_scope.cancel()

        async def from_the_viewer() -> None:
            async for message in from_viewer:
                refused = session.take(message)
                if refused is not None:
                    logger.info("A viewer's message was refused: %s", refused)
                await flush()
            both.cancel_scope.cancel()

        both.start_soon(from_the_server)
        both.start_soon(from_the_viewer)
