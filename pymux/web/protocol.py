"""
What one viewer of one pane has been sent, and what to send it next.

**A frame carries the rows that changed and nothing else.** A screen of
200x50 is about forty kilobytes of markup, and a viewer wants five a
second, so sending the screen is the thing to avoid. pyte counts writes
per row and the count only goes up, so the whole diff is a comparison of
numbers -- and the state of that comparison belongs to the viewer, not to
the screen, because one pane has several viewers and none of them may
empty a set the others read. Lillecarl/pyterm#128.

**A cell's spelling is sent once, not once per run.** A frame holds a
style table: the first time a way of drawing appears, its CSS
declarations go out with a number, and every run after that is the
number. So a client renders without knowing what bold is, `pyte.html`
stays the only place a cell's CSS is written, and a row of a hundred
styled runs costs a hundred small integers.

The table is keyed by **the declaration string**, never by the
`Appearance`. `pyte.cells.appearance_of` is a bounded cache, so an
appearance that falls out of it can be collected and a later one land on
the same address: a table keyed by `id()` would hand a viewer a style
that belongs to something else. Keying by the string also means two
appearances that spell alike share one number.

**An image is sent once, as a PNG, and placed by number.** Every frame
whose placements moved carries the whole list of them, in cells of the
screen and with the pixels of the image each one shows. The list is the
only truth about images: an image no placement names is dropped by both
ends, so the two never disagree about what the other holds.
Lillecarl/pyterm#482.

Nothing here does any I/O, imports no transport and holds no socket.
Lillecarl/pyterm#463.
"""

from __future__ import annotations

import base64
import functools
import json
from typing import TYPE_CHECKING, Any, NamedTuple

import anyio
from pyte.html import CSS, href_of, measured_runs_of_row, style_of, theme_css
from pyte.images import PixelFormat
from pyte.mouse import NO_MODIFIERS, MouseAction, MouseBits, MouseButton, MouseInput
from pyte.png import encode_png

from pymux.graphics import graphics, placements, sixel

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pyte.cells import Appearance
    from pyte.page import Row
    from pyte.screen import Screen

__all__ = [
    "FOCUS",
    "FRAME",
    "MOUSE",
    "PLAIN_STYLE",
    "PROBE",
    "WELCOME",
    "PaneView",
    "Typed",
    "base64_png",
    "encode_unsent",
    "mouse_of",
    "probe_line",
    "typed_of",
]

#: What a frame of rows is called on the wire.
FRAME = "frame"

#: The first message of a stream: what a client needs before any frame
#: means anything. The stylesheet is in it because a client that fetched
#: it separately would need a second route to pymux, and a relay would
#: have to carry that too.
WELCOME = "welcome"

#: **There is no message for "the pane ended".** The server closes the
#: connection, and a client reads that as the end. A frame saying it as
#: well would be a path that cannot be tested: the last pane of a server
#: takes the server down with it, so whatever was going to say so is
#: cancelled before it can. A client has to handle the close in any case,
#: so the close is the whole contract and a second answer would only be
#: the one nobody exercises.

#: The number of the way of drawing that needs no declarations at all.
#: It is never in the table, so a client starts knowing it.
PLAIN_STYLE = 0


class _StyleKey(NamedTuple):
    "One way of drawing, as a viewer is told it."

    classes: str
    style: str
    href: str


_PLAIN_KEY = _StyleKey("", "", "")


class PaneView:
    """
    One viewer's idea of one pane.

    A viewer is anything that draws: a browser over a websocket, a relay,
    a test. Each one holds its own instance and asks `frame` for what to
    send next; two viewers of one pane share nothing at all.
    """

    def __init__(self) -> None:
        #: The write count this viewer has drawn, per screen row. A row
        #: that is not in here has never been drawn.
        self._drawn_at: dict[int, int] = {}

        #: The declarations this viewer has been given, and the number
        #: each one went out as.
        self._styles: dict[_StyleKey, int] = {}
        self._next_style = PLAIN_STYLE + 1

        #: The screen-wide answers a row does not carry. Each one changes
        #: how every row draws, and pyte's per-row count does not move for
        #: any of them -- measured. So they are compared here, the way
        #: `ptterm` compares reverse video.
        self._size: tuple[int, int] | None = None
        self._reverse_video: bool | None = None
        self._palette: str | None = None

        self._cursor: tuple[int, int] | None = None
        self._welcomed = False

        #: The images this viewer holds, by the number each went out as,
        #: with the data it was sent: a program may give a new image the
        #: id of an old one, so neither the id nor the record says it is
        #: the same picture.
        self._images: dict[int, tuple[Any, bytes]] = {}
        self._next_image = 1
        self._placements: list[list[int]] | None = None

    # -- what to send --------------------------------------------------

    def welcome(self, screen: Screen, revision: int, writable: bool) -> dict[str, Any]:
        """
        The message that goes before any frame.

        It carries the whole stylesheet, because the custom properties the
        runs name have to be answered by something and a client that
        fetched them separately would need a second route to the server.

        **`css` here is everything; `palette` on a frame is only the
        sixteen colours and the two defaults.** They are named apart for
        that reason: a client that treated them as one field put both into
        one stylesheet and the first frame threw the rules away.
        """
        self._welcomed = True
        return {
            "type": WELCOME,
            "revision": revision,
            "writable": writable,
            "css": CSS + "\n" + theme_css(screen.colors),
            "size": {"columns": screen.columns, "rows": screen.lines},
        }

    def frame(self, screen: Screen, revision: int) -> dict[str, Any] | None:
        """
        What this viewer has not seen, or None when it has seen it all.

        **None is the answer that makes a stream cheap.** A pane whose
        revision moved for bytes that drew nothing gives every viewer
        None, so an animation that repaints one cell costs one row and a
        program writing invisible sequences costs nothing.
        """
        columns, lines = screen.columns, screen.lines
        size = (columns, lines)
        reverse_video = screen.has_reverse_video
        palette = theme_css(screen.colors)

        # Any of these changes how every row draws, so a viewer holding
        # rows under the old answer holds nothing worth keeping.
        whole = size != self._size or reverse_video != self._reverse_video or palette != self._palette
        if whole:
            self._drawn_at.clear()
            self._size = size
            self._reverse_video = reverse_video
            self._palette = palette

        page = screen.page
        assert page is not None
        data_buffer = page.data_buffer
        written_at = screen.written_at
        # A row with no count of its own carries the one that
        # `touch_everything` last set, so a page swap or a reflow moves
        # every row at once and costs one number to say.
        everything_at = screen.everything_at
        top = screen.line_offset

        styles: dict[str, dict[str, str]] = {}
        rows: dict[str, list[Any]] = {}

        for index in range(lines):
            number = top + index
            at = written_at.get(number, everything_at)
            if not whole and self._drawn_at.get(index) == at:
                continue
            self._drawn_at[index] = at
            rows[str(index)] = self._runs(data_buffer.get(number), columns, reverse_video, styles)

        cursor = self._cursor_of(screen)
        images, placements = self._pictures(screen)
        placed = whole or placements != self._placements

        if not rows and cursor == self._cursor and not placed:
            return None

        self._cursor = cursor
        self._placements = placements

        answer: dict[str, Any] = {
            "type": FRAME,
            "revision": revision,
            "rows": rows,
            "cursor": {"row": cursor[0], "column": cursor[1]},
        }
        if styles:
            answer["styles"] = styles
        if images:
            answer["images"] = images
        if placed:
            answer["placements"] = placements
        if whole:
            # A client that holds rows drawn under another size, another
            # reverse video or another palette throws them away: every
            # row is in this frame, and the ones outside it are gone.
            answer["whole"] = True
            answer["size"] = {"columns": columns, "rows": lines}
            answer["reverse"] = reverse_video
            # **`palette` and not `css`, because it is not the
            # stylesheet.** It was called `css` and the welcome's whole
            # stylesheet was called `css` too, so the first client put
            # both into one sheet: the first frame replaced every rule
            # with the palette block, and the screen lost its background,
            # `white-space: pre`, its font, its link rule and its blink.
            # A browser found it, and one field meaning two things was the
            # fault rather than anything the client did with it. Two
            # names, two sheets, and neither can eat the other.
            answer["palette"] = palette
        return answer

    # -- the pieces ----------------------------------------------------

    def _runs(
        self,
        row: Row | None,
        columns: int,
        reverse_video: bool,
        styles: dict[str, dict[str, str]],
    ) -> list[Any]:
        """
        One row as `[[style, text, cells], ...]`, filling `styles` on the
        way. `cells` is the columns the run covers, which a client pins
        it to (`measured_runs_of_row`).

        An absent row is an empty list. `pyte.html` decides where a row
        stops and what a blank is worth, for the markup too, so a browser
        and a document agree.
        """
        if row is None:
            return []

        answer: list[Any] = []
        for appearance, text, cells in measured_runs_of_row(row, columns, reverse_video):
            answer.append([self._style_number(appearance, reverse_video, styles), text, cells])
        return answer

    def _style_number(self, appearance: Appearance, reverse_video: bool, styles: dict[str, dict[str, str]]) -> int:
        "The number this way of drawing goes out as, naming it if it is new."
        drawn = style_of(appearance, reverse_video)
        key = _StyleKey(drawn.classes, drawn.style, href_of(appearance.hyperlink))
        if key == _PLAIN_KEY:
            return PLAIN_STYLE

        held = self._styles.get(key)
        if held is not None:
            return held

        held = self._next_style
        self._next_style += 1
        self._styles[key] = held

        # **The classes go out as a name and not as their rules.** Most
        # of a rendition carries no value, and the stylesheet the client
        # already fetched answers every one of those, so the wire holds
        # a word rather than the declarations again.
        # Lillecarl/pyterm#462.
        entry: dict[str, str] = {}
        if key.classes:
            entry["c"] = key.classes
        if key.style:
            entry["s"] = key.style
        if key.href:
            entry["h"] = key.href
        styles[str(held)] = entry
        return held

    def _pictures(self, screen: Screen) -> tuple[dict[str, str], list[list[int]]]:
        """
        The images this viewer has not been sent, and every placement the
        screen shows as `[image, row, column, rows, columns, x, y, width,
        height]`: the cells it covers, then the pixels of the image.

        Placeholder cells are fitted with the pane's own cell, which is
        what the program sized the image by. A browser's cell is its own
        and nobody here knows it.
        """
        held: dict[int, tuple[Any, bytes]] = {}
        sent: dict[str, str] = {}
        placements: list[list[int]] = []
        for _placement, image, columns, rows, x, y, source in _placed(screen):
            number = next(
                (
                    n
                    for n, (known, data) in [*held.items(), *self._images.items()]
                    if known is image and data is image.data
                ),
                None,
            )
            if number is None:
                png = base64_png(image.format, image.width, image.height, image.data)
                if png is None:
                    continue
                number = self._next_image
                self._next_image += 1
                sent[str(number)] = png
            held[number] = (image, image.data)
            left, top, width, height = source or (0, 0, image.width, image.height)
            placements.append([number, y, x, rows, columns, left, top, width, height])
        self._images = held
        return sent, placements

    def unsent(self, screen: Screen) -> list[Any]:
        "The images the screen places that this viewer has not been sent."
        return [
            image
            for _placement, image, *_where in _placed(screen)
            if not any(known is image and data is image.data for known, data in self._images.values())
        ]

    def _cursor_of(self, screen: Screen) -> tuple[int, int]:
        """
        Where the cursor is, in rows of the screen.

        A buffer row is not a screen row, and a client draws a screen.
        A cursor above or below the screen is a cursor a client does not
        draw, and `-1` says so rather than a row that is not there.
        """
        position = screen.pt_cursor_position
        row = position.y - screen.line_offset
        if not 0 <= row < screen.lines:
            return (-1, -1)
        return (row, position.x)


def _placed(screen: Screen) -> Iterator[placements.Placed]:
    view = graphics.PaneView(
        pane_id=0,
        x=0,
        y=0,
        width=screen.columns,
        height=screen.lines,
        vertical_scroll=screen.line_offset,
        horizontal_scroll=0,
        graphics=screen.graphics,
        screen=screen,
    )
    return placements.pane_placements(view, screen.cell_width, screen.cell_height)


@functools.lru_cache(maxsize=64)
def base64_png(format: int, width: int, height: int, data: bytes) -> str | None:
    """
    An image as a browser reads one, in base64, or None when it does not
    decode.

    **Keyed by the pixels, so every viewer of a pane shares one encode.**
    A `GraphicsImage` has slots and no weak reference, and a program may
    give an old image new data, so the image itself is no key.
    """
    if format == PixelFormat.PNG:
        png = data
    else:
        pixels = sixel.to_rgba(format, width, height, data)
        if pixels is None:
            return None
        png = encode_png(width, height, pixels)
    return base64.b64encode(png).decode("ascii")


async def encode_unsent(view: PaneView, screen: Screen) -> None:
    """
    Encode in a thread the images `view.frame` would send, so the frame
    finds them in `base64_png`'s cache.

    A zlib pass over a large sixel holds the loop, and every client of the
    server waits for it. The loop repeats for an image that arrived while
    a thread ran, and nothing awaits between the last pass and the frame.
    Lillecarl/pyterm#721.
    """
    done: list[Any] = []
    while todo := [image for image in view.unsent(screen) if not any(image.data is data for data in done)]:
        await anyio.to_thread.run_sync(
            lambda: [base64_png(image.format, image.width, image.height, image.data) for image in todo]
        )
        done.extend(image.data for image in todo)


#: The longest `keys` of one input message. A viewer names a key or a
#: few at a time; a thousand is a script, not a person.
LONGEST_KEYS = 1000

#: What a client may say. Anything else is refused by name, so a typo in
#: a client is an error and not silence.
_INPUT = "input"
_TEXT = "text"
_PASTE = "paste"


class Typed(NamedTuple):
    "What one message from a viewer asks to put into the pane."

    text: str

    #: Whether the words are the **names** of keys for the server to
    #: spell: `C-c`, `Escape`, `Enter`.
    named: bool

    #: Whether to mark it as a paste, for a program that asked to know.
    bracketed: bool


def typed_of(message: dict[str, Any]) -> Typed:
    """
    What a viewer's message asks to put into the pane.

    Three kinds, and the reason there are three is composition.

    - `input` carries the **names** of keys. **A client never spells
      bytes**: the server owns the three keyboard modes and the
      translation table, so a browser that sent an escape sequence would
      have to know which mode the program asked for and would be wrong
      the moment it changed.
    - `text` carries characters a viewer has finished composing, written
      as typed. A browser draws a composition itself -- the preedit and
      the candidate window belong in the element, and a real terminal
      shows nothing until the commit either -- so the intermediate state
      never reaches the wire.
    - `paste` carries text that becomes a bracketed paste when the
      program asked for one. Not the same as `text`: a shell that reads
      a paste as keys runs the lines in it, and a typed character must
      not be wrapped in markers a program would draw.

    **`text` is not only for CJK.** The first caller measured this and it
    is the reason the message exists: a dead key on a European layout
    fires the same composition events, and so do an emoji picker and
    dictation. A design with keys alone breaks on a Latin keyboard.

    Raises `ValueError` with the reason, so a transport answers rather
    than dropping it.
    """
    kind = message.get("type")
    if kind == _INPUT:
        keys = message.get("keys")
        if not isinstance(keys, str) or not keys:
            raise ValueError("an input message needs a keys string")
        # The server spells each name on its event loop, every client
        # waiting, and a message may be a megabyte.
        if len(keys) > LONGEST_KEYS:
            raise ValueError("an input message names at most %d characters of keys" % LONGEST_KEYS)
        return Typed(keys, named=True, bracketed=False)
    if kind == _TEXT:
        text = message.get("text")
        if not isinstance(text, str):
            raise ValueError("a text message needs a text string")
        return Typed(text, named=False, bracketed=False)
    if kind == _PASTE:
        text = message.get("text")
        if not isinstance(text, str):
            raise ValueError("a paste message needs a text string")
        return Typed(text, named=False, bracketed=True)
    raise ValueError("%r is not something a client may say" % (kind,))


#: Whether the page has the focus, under `focused`: hidden or in the
#: background, it does not. A session view says so as a terminal does
#: (DEC 1004); a pane stream has no client to tell. Lillecarl/pyterm#1073.
FOCUS = "focus"

#: One keyboard event the page's `?probe` saw, under `event`. `pymux web`
#: prints it, so the events of a phone's keyboard reach whoever reads the
#: output, not only the phone's screen. Lillecarl/pyterm#1069.
PROBE = "probe"

#: The most of one probe event that is printed.
LONGEST_PROBE = 2000


def probe_line(message: dict[str, Any]) -> str:
    "What `pymux web` prints for a probe message."
    return "probe: %s" % (json.dumps(message.get("event"), ensure_ascii=False)[:LONGEST_PROBE],)


#: What a viewer says the mouse did. Lillecarl/pyterm#952.
MOUSE = "mouse"

_MOUSE_ACTIONS = {
    "press": MouseAction.PRESS,
    "release": MouseAction.RELEASE,
    "move": MouseAction.MOVE,
    "wheel-up": MouseAction.WHEEL_UP,
    "wheel-down": MouseAction.WHEEL_DOWN,
}
_MOUSE_BUTTONS = {
    "left": MouseButton.LEFT,
    "middle": MouseButton.MIDDLE,
    "right": MouseButton.RIGHT,
    "none": MouseButton.NONE,
}
_MOUSE_MODIFIERS = {"shift": MouseBits.SHIFT, "alt": MouseBits.ALT, "control": MouseBits.CONTROL}

#: The furthest cell a mouse message may name, either way.
_FURTHEST_CELL = 10_000


def mouse_of(message: dict[str, Any]) -> MouseInput:
    """
    What a viewer's `mouse` message says the mouse did, at a cell counted
    from zero.

    **A viewer never sends a report's bytes**, for the reason it never
    spells a key: the program's mouse modes live on the server, and a
    report spelled in the browser would be wrong the moment one changed.

    Raises `ValueError` with the reason.
    """
    # `str()` of a list is a string no table holds, where the list itself
    # is unhashable and would raise TypeError past every caller.
    action = _MOUSE_ACTIONS.get(str(message.get("action")))
    if action is None:
        raise ValueError("a mouse message needs an action of %s" % ", ".join(_MOUSE_ACTIONS))
    column, row = message.get("column"), message.get("row")
    if (
        not isinstance(column, int)
        or not isinstance(row, int)
        or not 0 <= column < _FURTHEST_CELL
        or not 0 <= row < _FURTHEST_CELL
    ):
        raise ValueError("a mouse message needs a column and a row from 0 to %d" % (_FURTHEST_CELL - 1))
    button = _MOUSE_BUTTONS.get(str(message.get("button", "left")))
    if button is None:
        raise ValueError("a mouse button is one of %s" % ", ".join(_MOUSE_BUTTONS))
    named = message.get("modifiers", [])
    if not isinstance(named, list) or any(not isinstance(name, str) or name not in _MOUSE_MODIFIERS for name in named):
        raise ValueError("mouse modifiers are a list of %s" % ", ".join(_MOUSE_MODIFIERS))
    modifiers = NO_MODIFIERS
    for name in named:
        modifiers |= _MOUSE_MODIFIERS[name]
    return MouseInput(action, column, row, button, modifiers)
