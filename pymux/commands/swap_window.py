from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Role, Target, add_command, add_target
from pymux.commands.common import find_window, the_window


def swap_window(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Swap two windows of one session.

    `-s` names the first, and the active window is the default.

    The windows trade indexes, and without `-d` the window swapped
    into the first one's place takes the focus, the way tmux's does.
    A relative target, `+1` or `-1`, counts windows from the first
    one in the session's order, as tmux's does, so a gap in the
    indexes is no window: the tmux spell is `swap-window -t -1`.
    Lillecarl/pyterm#298.

    Both windows are in one session. The window chooser carries a
    window with `-s` and `-t` as window ids, so the owner of a
    mirrored session makes the same move.
    """
    dst = args.dst_window
    src_window = the_window(pymux, args.src_window)
    session = pymux.session_of_window(src_window)
    assert session is not None  # `the_window` only returns windows in an order.
    arrangement = session.arrangement

    if dst.startswith(("+", "-")):
        there = arrangement.windows.index(src_window) + int(dst)
        dst_window = arrangement.windows[there] if 0 <= there < len(arrangement.windows) else None
    else:
        dst_window = find_window(pymux, dst)

    if dst_window is None or dst_window is src_window:
        return
    if dst_window not in arrangement.windows:
        raise CommandException("swap-window: the two windows are in different sessions")

    arrangement.swap_window(src_window, dst_window)

    if not args.d:
        arrangement.set_active_window(dst_window)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, swap_window, scope=CommandScope.TARGET)
    parser.add_argument(
        "-d",
        dest="d",
        action="store_true",
        help="Keep the active window active. The windows trade places either way.",
    )
    add_target(
        parser,
        "-s",
        kind=Target.WINDOW,
        role=Role.SRC,
        dest="src_window",
        help="The window to swap; the active one is the default.",
    )
    add_target(
        parser,
        "-t",
        kind=Target.WINDOW,
        role=Role.DST,
        dest="dst_window",
        required=True,
        help="The index to swap with. `+1` and `-1` count from the active window.",
    )
