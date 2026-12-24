from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, add_command
from pymux.commands.common import answer, option_as_written
from pymux.commands.show_options import show_user_option
from pymux.options import user_options
from pymux.options.options import ALL_WINDOW_OPTIONS, Scope


def show_window_options(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Read a window option, or list the ones there are.

    A name says what the active window holds; `-g` reads what every
    new window starts with, where a default nobody set reads as not
    set and shows as such. Without a name, one `name value` line per
    option, sorted. Lillecarl/pyterm#300.
    """
    name = args.option
    if name and user_options.is_user_option(name):
        show_user_option(pymux, args, Scope.WINDOW, name)
        return
    if name:
        option = ALL_WINDOW_OPTIONS.get(name)
        if option is None:
            raise CommandException("Unknown option: %s" % (name,))
        answer(pymux, option_as_written(pymux, option, args))
        return

    lines = [
        "%s %s" % (key, option_as_written(pymux, option, args)) for key, option in sorted(ALL_WINDOW_OPTIONS.items())
    ]
    answer(pymux, "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, show_window_options, scope=CommandScope.SERVER)
    parser.add_argument("-g", dest="g", action="store_true", help="Read what every new window starts with.")
    parser.add_argument("option", metavar="<option>", nargs="?")
