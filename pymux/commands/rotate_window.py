from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command


def rotate_window(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Rotate the panes of the window.
    """
    if args.D:
        pymux.arrangement.rotate_window(count=-1)
    else:
        pymux.arrangement.rotate_window()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, rotate_window, scope=CommandScope.TARGET)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-D", dest="D", action="store_true", help="Rotate the other way.")
    group.add_argument("-U", dest="U", action="store_true")
