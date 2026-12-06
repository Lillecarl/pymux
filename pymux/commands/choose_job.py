from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.enums import Chooser


def choose_job(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Show the jobs of the server, newest first, to choose from.

    Enter shows the pointed job in this session's overlay,
    read-only; `o` opens it as a pane in a new window, and `t`
    runs its command again, interactively, in a new window. `/`
    searches the commands and the tags. Escape closes.

    The command line has no view to open a chooser on, so an asker
    that reads stdout gets nothing -- the same shape as the pop-ups.
    Lillecarl/pyterm#274. Lillecarl/pyterm#530.
    """
    if pymux.answer is not None:
        return
    pymux.get_client_state().layout_manager.chooser.display_box_chooser(Chooser.JOB)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, choose_job, scope=CommandScope.VIEW)
