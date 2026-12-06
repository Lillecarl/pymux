from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, Role, Target, add_command, add_target
from pymux.commands.common import follow, the_pane, the_window


def move_pane(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Move a pane into another window, beside or above the pane focused there.

    -s names the pane; the active one is the default. -t names the
    window the pane goes to; the active one is the default, and a
    window that holds the pane already answers nothing, the way
    tmux's does. -h lays the panes side by side and -v stacks them.
    A window the pane leaves empty is gone. Lillecarl/pyterm#299.

    Without -d the pane is the active one where it lands, and the
    client that asked goes there, to another session too. -d leaves
    the focus where it was. Lillecarl/pyterm#972.
    """
    pane = the_pane(pymux, args.s)
    window = the_window(pymux, args.t)

    holder = pymux._window_holding(pane)
    if holder is window:
        return

    # The session that holds the pane, which need not be the caller's:
    # an arrangement takes a pane out only of its own windows.
    src = pymux.session_of_window(holder) if holder is not None else None
    arrangement = src.arrangement if src is not None else pymux.arrangement
    arrangement.move_pane_to_window(pane, window, vsplit=args.h, select=not args.d)
    if not args.d:
        follow(pymux, window)


def add_arguments(parser: argparse.ArgumentParser):
    "What a command that moves a pane between windows takes."
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-v", dest="v", action="store_true", help="Stack the panes.")
    group.add_argument("-h", dest="h", action="store_true", help="Lay the panes side by side.")
    parser.add_argument("-d", dest="d", action="store_true", help="Leave the focus where it was.")
    add_target(parser, "-s", kind=Target.PANE, role=Role.SRC, dest="s", help="The pane to move.")
    add_target(parser, "-t", kind=Target.WINDOW, role=Role.DST, dest="t", help="The window the pane goes to.")


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_arguments(add_command(subparsers, move_pane, scope=CommandScope.TARGET))
