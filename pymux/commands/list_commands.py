from __future__ import annotations

import argparse
from operator import attrgetter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command, add_commands_to
from pymux.commands.common import answer


def list_commands(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    One line per command: the name, and what it does.
    """
    parser = CommandParser()
    subparsers = parser.add_subparsers(dest="command")
    add_commands_to(subparsers)

    # argparse records the help of each command on a pseudo action of
    # the subparsers action, not on the parser it built.
    lines = [
        "%-24s %s" % (action.metavar, action.help or "")
        for action in sorted(subparsers._choices_actions, key=attrgetter("metavar"))
    ]
    answer(pymux, "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, list_commands, scope=CommandScope.PROCESS)
