from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import find_pane


def rename_pane(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Rename a pane.

    The one `-t` names, else the pane a socket command came from, else
    the active pane. Lillecarl/pyterm#508.
    """
    pane = find_pane(pymux, args.target_pane)
    if pane is None:
        raise CommandException("can't find pane: %s" % (args.target_pane,) if args.target_pane else "no current pane")
    pane.chosen_name = args.name


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, rename_pane, scope=CommandScope.TARGET)
    add_target(parser, "-t", kind=Target.PANE, dest="target_pane", help="The pane to rename.")
    parser.add_argument("name", metavar="<name>", help="The new name of the pane.")
