from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.enums import Chooser


def choose_buffer(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Show the named buffers, to choose from.

    Enter makes the chosen buffer the session's one buffer, which is
    what `paste-buffer` pastes. The chooser runs the keys of the
    window chooser: `/` searches, j and k with the arrows move, q and
    Escape leave. Lillecarl/pyterm#306.

    The command line has no view to open a chooser on, so an asker
    that reads stdout gets nothing. Lillecarl/pyterm#274.
    """
    if pymux.answer is not None:
        return
    pymux.get_client_state().layout_manager.chooser.display_box_chooser(Chooser.BUFFER)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, choose_buffer, scope=CommandScope.VIEW)
