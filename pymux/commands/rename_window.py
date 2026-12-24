from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux
    from pymux.core.pane import Pane


from pymux.commands import CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import the_window
from pymux.options.options import ALL_WINDOW_OPTIONS


def rename_window(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Rename a window: the active one when -t names none.

    As in tmux, its `automatic-rename` goes off.
    """
    window = the_window(pymux, args.target_window)
    window.chosen_name = args.name
    window.options.automatic_rename = False


def named_by_program(pymux: Pymux, pane: Pane, name: str) -> None:
    """
    A program in `pane` named its window with `ESC k <name> ST`, which
    its window's `allow-rename` may let through. As tmux's
    `input_exit_rename`: a name is `rename-window`, and an empty one
    gives the window back the `automatic-rename` a new window has.
    """
    window = pymux._window_holding(pane)
    # A mirror's name is the owner's, whose own pane read the same name.
    if window is None or window.tree is not None or not window.options.allow_rename or not name.isprintable():
        return
    if name:
        window.chosen_name = name
        window.options.automatic_rename = False
    else:
        ALL_WINDOW_OPTIONS["automatic-rename"].unset(pymux, window)
        window.chosen_name = None
    pymux.invalidate()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, rename_window, scope=CommandScope.TARGET)
    add_target(parser, "-t", kind=Target.WINDOW, dest="target_window", help="The window to rename.")
    parser.add_argument("name", metavar="<name>", help="The new name of the window.")
