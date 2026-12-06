from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import add_pane_command_argument
from pymux.pane_command import pane_command


def display_popup(pymux: Pymux, args: argparse.Namespace):
    """
    Open an overlay pane in the middle of the screen.

    It runs the given program, or the default shell, and closes itself
    when that finishes. `-w` and `-h` take a number of cells or a share
    of the screen, like "80" or "60%". `-T` names the title bar.

    A session has one overlay at a time, so a second call replaces the
    first. `-E` is accepted for the tmux command line and changes
    nothing: an overlay of pymux always closes when its program ends.
    """
    return pymux.overlays.display(
        command=pane_command(args.command),
        width=args.width,
        height=args.height,
        title=args.title,
    )


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, display_popup, scope=CommandScope.VIEW)
    parser.add_argument(
        "-E", dest="E", action="store_true", help="Accepted for tmux. The overlay always closes when its program ends."
    )
    parser.add_argument("-w", dest="width", metavar="<width>", help="How many cells wide, or a share like '60%%'.")
    parser.add_argument("-h", dest="height", metavar="<height>", help="How many cells high, or a share like '60%%'.")
    parser.add_argument("-T", dest="title", metavar="<title>", help="The name on the title bar.")
    add_pane_command_argument(parser, "What to run: one string through the shell, or a program and its arguments.")
