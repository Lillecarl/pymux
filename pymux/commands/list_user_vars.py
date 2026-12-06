from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import answer, the_pane


def list_user_vars(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    One line per user variable of a pane: the name and the value.

    A shell publishes these with "OSC 1337 ; SetUserVar", and this
    reads them back: the git branch, the venv, whatever the program
    named. The active pane answers when no target names one.
    """
    pane = the_pane(pymux, args.target_pane)
    lines = ["%s=%s" % (name, value) for name, value in sorted(pane.user_vars.items())]
    answer(pymux, "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, list_user_vars, scope=CommandScope.SERVER)
    add_target(parser, "-t", kind=Target.PANE, dest="target_pane", help="The pane whose variables to list.")
