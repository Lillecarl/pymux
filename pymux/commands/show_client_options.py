from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import answer, clients_named, option_as_written
from pymux.options.options import ALL_CLIENT_OPTIONS


def show_client_options(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Read a client option, or list the ones there are.

    A name says what that client holds; without a name, one
    `name value` line per option, sorted. `-t` names the client, and
    without it this is the client the command came from. Nobody
    attached reads as not set, the way a window option with no window
    does. Lillecarl/pyterm#225, Lillecarl/pyterm#300.
    """
    target = None
    if args.target_client is not None:
        target = clients_named(pymux, args.target_client)[0]

    name = args.option
    if name:
        option = ALL_CLIENT_OPTIONS.get(name)
        if option is None:
            raise CommandException("Unknown option: %s" % (name,))
        answer(pymux, option_as_written(pymux, option, args, target))
        return

    lines = [
        "%s %s" % (key, option_as_written(pymux, option, args, target))
        for key, option in sorted(ALL_CLIENT_OPTIONS.items())
    ]
    answer(pymux, "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, show_client_options, scope=CommandScope.VIEW)
    add_target(
        parser,
        "-t",
        kind=Target.CLIENT,
        dest="target_client",
        help="The client of this name, as list-clients prints it.",
    )
    parser.add_argument("option", metavar="<option>", nargs="?")
