from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command


def last_window(pymux: Pymux, args: argparse.Namespace) -> None:
    "Go to previous active window."
    w = pymux.arrangement.get_previous_active_window()

    if w:
        pymux.arrangement.set_active_window(w)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, last_window, scope=CommandScope.VIEW, name="last-window")
