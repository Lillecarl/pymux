from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import show_listing


def show_hooks(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    One line per hook: the event, and the commands it runs.

    The commands run in the order they were given.
    Lillecarl/pyterm#299.
    """
    lines = ["%s: %s" % (name, "; ".join(commands)) for name, commands in sorted(pymux.hooks.commands.items())]
    show_listing(pymux, "show-hooks", "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, show_hooks, scope=CommandScope.SERVER)
