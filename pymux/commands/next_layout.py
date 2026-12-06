from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import the_window


def next_layout(pymux: Pymux, args: argparse.Namespace) -> None:
    "Select next layout."
    the_window(pymux, None).select_next_layout()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, next_layout, scope=CommandScope.TARGET)
