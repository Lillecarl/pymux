from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command


def suspend_client(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Suspend this client, the way ctrl+z suspends a program in a shell.
    """
    pymux.get_client_state().client.suspend_client_to_background()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, suspend_client, scope=CommandScope.VIEW)
