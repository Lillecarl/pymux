from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import the_pane


def kill_pane(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Kill a pane, or the active one.
    """
    pane = the_pane(pymux, args.target_pane)
    pymux.panes.kill_pane(pane)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, kill_pane, scope=CommandScope.TARGET)
    add_target(parser, "-t", kind=Target.PANE, dest="target_pane", help="The pane to kill.")
