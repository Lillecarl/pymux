from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import answer


def list_buffers(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    One line per named buffer: the name, and how much it holds.
    Lillecarl/pyterm#305.
    """
    lines = ["%s %i" % (name, len(text)) for name, text in sorted(pymux.named_buffers.items())]
    answer(pymux, "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, list_buffers, scope=CommandScope.SERVER)
