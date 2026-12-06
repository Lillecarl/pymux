from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import the_window


def previous_layout(pymux: Pymux, args: argparse.Namespace) -> None:
    "Select previous layout."
    the_window(pymux, None).select_next_layout(count=-1)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, previous_layout, scope=CommandScope.TARGET)
