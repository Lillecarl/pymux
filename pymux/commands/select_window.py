from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target, this_client
from pymux.commands.common import the_window


def select_window(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Focus a window by index, by id, or by the pane that holds it.
    E.g:  select-window -t :3  or  select-window -t @1001

    A window of another session takes the client with it, which is
    what tmux does for a target that names one. Lillecarl/pyterm#325.
    """
    window_id = args.target_window

    w = the_window(pymux, window_id)

    session = pymux.session_of_window(w)
    if session is None:
        raise CommandException("can't find window: %s" % (window_id,))

    client_state = this_client(pymux)
    if client_state is not None:
        pymux.attach_client_to(client_state, session)

    session.arrangement.set_active_window(w)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, select_window, scope=CommandScope.VIEW)
    add_target(parser, "-t", kind=Target.WINDOW, dest="target_window", required=True, help="The window to focus.")
