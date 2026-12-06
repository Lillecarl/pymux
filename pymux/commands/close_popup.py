from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command


def close_popup(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Close the overlay pane, and kill what runs in it.
    """
    pymux.overlays.close()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, close_popup, scope=CommandScope.VIEW)
