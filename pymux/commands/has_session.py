from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target


def pane_matches_session_name(pymux: Pymux, target: str) -> bool:
    "Whether a target names a session of this server. (For has-session.)"
    # No target asks whether the server has a session at all, which is
    # what `has-session` with no `-t` means in tmux. A server with no
    # session left stops, so the answer is yes.
    if not target:
        return True

    return pymux.get_session(target) is not None


def has_session(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Check whether the session exists.

    A session that is not there answers a non-zero exit code on the
    command line, which is what a script reads.
    """
    target = args.target_session or ""
    if not pane_matches_session_name(pymux, target):
        raise CommandException("can't find session: %s" % (target,))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, has_session, scope=CommandScope.SERVER)
    add_target(parser, "-t", kind=Target.SESSION, dest="target_session", help="The session to look for.")
