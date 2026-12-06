from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.lock import lock


def lock_client(pymux: Pymux, args: argparse.Namespace):
    """
    Lock the calling client, and take the keyboard until it is done.

    The lock covers the screen with the program `lock-command` names.

    The overlay belongs to the session, so the other clients of that
    session see it too -- which is what lock-session says; there is no
    per-client screen to cover alone. Lillecarl/pyterm#326.
    """
    return lock(pymux, args)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, lock_client, scope=CommandScope.VIEW)
