from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import the_window


def unlink_window(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Take a window out of the order, with its panes still running.

    tmux keeps an unlinked window for another session to take; here
    the window waits in the pen of its own session for link-window
    to put it back in an order -- its own or another session's --
    and no client can see it while it waits. The last window of the
    session refuses: there would be nothing left to watch.
    Lillecarl/pyterm#299.
    """
    window = the_window(pymux, args.target_window)

    if len(pymux.arrangement.windows) == 1:
        raise CommandException("Can't unlink the last window.")

    pymux.arrangement.unlink_window(window)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, unlink_window, scope=CommandScope.TARGET)
    add_target(parser, "-t", kind=Target.WINDOW, dest="target_window", help="The window to take out.")
