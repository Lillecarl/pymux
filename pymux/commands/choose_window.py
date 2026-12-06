from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command


def choose_window(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Show the windows of the session, to choose from.

    tmux spells the view choose-tree, and prefix w opens it there. The
    chooser lists the windows of every session of the server as one
    flat list, `/` searches the names, and Enter switches to one --
    moving this client to that window's session when it is not the one
    it is on. With a command as its argument, the chooser runs that
    command on the chosen window instead of switching to it, with `%%`
    in the command standing for the `session:index` target of the
    window, the way the command-prompt does. Lillecarl/pyterm#297.
    Lillecarl/pyterm#325.

    The command line has no view to open a chooser on, so an asker
    that reads stdout gets nothing -- the same shape as the pop-ups.
    Lillecarl/pyterm#274.
    """
    if pymux.answer is not None:
        return
    pymux.get_client_state().layout_manager.chooser.display_chooser(template=args.command)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, choose_window, scope=CommandScope.VIEW)
    parser.add_argument(
        "command",
        metavar="<command>",
        nargs="?",
        help="Run this command on the chosen window instead of switching to it. `%%` stands for the target of the window.",
    )
