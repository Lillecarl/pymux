"""
The options of one window, each declared once. `set-window-option`
writes them, and `-g` says what a new window starts with.
`pymux/options/option_fields.py` says what the declaration gives.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyte.keep import Keep

from ..enums import MessageRow, WindowCodec, WindowSize
from ..wayland.wayland_scale import DEFAULT_WAYLAND_SCALE, parse_scale
from .option_fields import Options, option, options

if TYPE_CHECKING:
    from ..core.main import Pymux
    from ..core.window_tree import Window

__all__ = ["DEFAULT_FRAME_RATE", "WindowOptions"]

#: The most frames a second a client draws, until somebody says
#: otherwise. Zero means as many as it can.
#:
#: **Thirty, because a frame is expensive and an eye is not fast.** A
#: frame at 187x59 costs about 19 ms of CPU, nearly all of it building
#: cells that a diff then throws away (Lillecarl/pyterm#256). A pane
#: that animates asks for one on every write, and three of them
#: together asked for seventeen a second. Thirty is above what a person
#: reads text at and below what a program writes at, so it costs
#: nothing anybody sees and refuses the frames nobody does.
#:
#: It is not a latency cap. A keystroke's frame is drawn at once
#: whenever the last one was more than a thirtieth of a second ago,
#: which at a human typing speed is always.
DEFAULT_FRAME_RATE = 30


def _shape_for_strip(window: Window) -> None:
    window.shape_for_strip()


def _freeze_manual(pymux: Pymux, window: Window) -> None:
    # **`manual` with no size freezes the window as it is.** A person
    # who says it and nothing else means "stop following the clients",
    # not "pick a size for me", and tmux does the same. `resize-window`
    # is how a size is named.
    if window.options.window_size is WindowSize.MANUAL and window.manual_size is None:
        window.manual_size = pymux.planes.size(window)


def _frame_rate_chosen(pymux: Pymux, window: Window) -> None:
    window.frame_rate_set = True


def _rescale(pymux: Pymux, window: Window) -> None:
    pymux.wayland.rescale()


def _only_on(value: str) -> bool:
    if value.lower() != "on":
        raise ValueError(
            'Expecting "on": pymux always sizes a window by the clients that show it. `window-size` says which of them.'
        )
    return True


def _name_follows(pymux: Pymux, window: Window) -> None:
    # As in tmux, turning it on takes the window back from a name rename-window gave.
    if window.options.automatic_rename:
        window.chosen_name = None
    pymux.invalidate()


def _redraw(pymux: Pymux, window: Window) -> None:
    # The next frame of each client goes the new way.
    pymux.invalidate()


@options
class WindowOptions(Options):
    synchronize_panes: bool = option(False, doc="Send what is typed to every pane of the window.")
    pane_title_format: str = option(
        " {{ pane_title }}  {{ pane_current_path_compact }} ",
        doc=(
            "What the bar over each pane says, after its marks and its name: its title, and its "
            "directory the way fish's prompt writes it, which stays after the program ends."
        ),
        on_set=_redraw,
    )
    pane_message_row: MessageRow = option(
        MessageRow.COVER,
        doc=(
            "Where the message of an agent in the pane shows, on a row under its bar (OSC 7501, such as "
            '"blocked: Approve edit?"): "cover" draws it over the first row of the pane, so the program '
            'keeps its size; "take" makes the program one row shorter while it shows; "off" shows none. '
            "Lillecarl/pyterm#933."
        ),
        on_set=_redraw,
    )
    pane_message_format: str = option(
        "{% if pane_program_message %} {{ pane_program_state }}: {{ pane_program_message }} {% endif %}",
        doc="What the message row says. It shows only while this draws something.",
        on_set=_redraw,
    )
    pane_base_index: int = option(
        0,
        doc="The number of the first pane, as tmux has it: `#{pane_index}` and a target's `.N`. Lillecarl/pyterm#1035.",
        choices=[0, 1],
    )
    automatic_rename: bool = option(
        True,
        doc="Name the window after the program in its active pane. Off, it keeps the name it has. rename-window turns it off.",
        on_set=_name_follows,
    )
    allow_rename: bool = option(
        False,
        doc=(
            "May a program name its window with `ESC k <name> ST`? A name turns automatic-rename off, "
            "and an empty one turns it back on. Off, the sequence is read and dropped. Lillecarl/pyterm#1045."
        ),
    )
    aggressive_resize: bool = option(
        True,
        doc="tmux's switch; pymux is always on: a window takes the size of the clients that show it.",
        parse=_only_on,
        keep=Keep.REBUILT,
    )
    window_status_separator: str = option(
        " ", doc="What the status line writes after this window when another follows it on the row: a format."
    )
    display_panes_time: int = option(
        1000, doc="Milliseconds `display-panes` shows the pane numbers, as tmux has it; 0 keeps them until a key."
    )
    monitor_bell: bool = option(
        True,
        doc="Whether a bell nobody saw flags the window and the pane it rang in. Lillecarl/pyterm#503.",
    )
    monitor_activity: bool = option(
        True,
        doc="Whether output in a window nobody looks at flags it. On, where tmux has it off. Lillecarl/pyterm#769.",
    )
    monitor_silence: int = option(
        0,
        doc="Flag a window nobody looks at after so many quiet seconds that follow output. Zero is off.",
        choices=[0, 10, 30, 60],
    )
    monitor_notification: bool = option(
        True, doc="Whether a notification from a window nobody looks at flags it. Lillecarl/pyterm#769."
    )
    strip: bool = option(
        False,
        doc=(
            "Lay the panes out as a strip that may run past the edge of the screen, the way niri's "
            "scrollable tiling works, instead of dividing the window between them. "
            "`select-layout` turns it off. Lillecarl/pyterm#200."
        ),
        on_write=_shape_for_strip,
    )
    window_size: WindowSize = option(
        WindowSize.SMALLEST,
        doc=(
            "Which client's terminal decides how big the window's plane is, when more than one watches it. "
            '"smallest" shows every client the whole window; "largest" gives it to the biggest client, '
            "and a smaller one moves its view over it. Lillecarl/pyterm#219."
        ),
        on_set=_freeze_manual,
    )
    frame_rate: int = option(
        DEFAULT_FRAME_RATE,
        doc=(
            "The most frames a second a client draws while it looks at the window. Zero is as many as "
            "it can. Setting it also caps the Wayland windows in it. Lillecarl/pyterm#256, Lillecarl/pyterm#638."
        ),
        choices=[0, 10, 30, 60, 120],
        on_set=_frame_rate_chosen,
    )
    wayland_scale: str = option(
        DEFAULT_WAYLAND_SCALE,
        doc="How dense the Wayland windows in it draw: `auto` reads it off the client's cell. Lillecarl/pyterm#639.",
        choices=["auto", "auto+0.5", "auto*1.5", "1", "2"],
        parse=parse_scale,
        on_set=_rescale,
    )
    window_codec: WindowCodec = option(
        WindowCodec.LOSSLESS,
        doc="Whether its Wayland windows reach a client as the pixels that changed or as VP9. Lillecarl/pyterm#641.",
        on_set=_redraw,
    )
