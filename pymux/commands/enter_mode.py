from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, add_command


def enter_mode(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Enter a mode: from then on its table of keys answers this client.

    A key the table does not name goes to the pane, so the mode is
    transparent unless it binds `Any` itself. The name is the one
    `bind-key -T <name>` binds into. Lillecarl/pyterm#396.
    """
    try:
        pymux.key_bindings_manager.enter_mode(args.table)
    except KeyError:
        raise CommandException("no key table named %r" % (args.table,))
    except ValueError:
        raise CommandException("no client attached: a mode belongs to a client")


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, enter_mode, scope=CommandScope.VIEW)
    parser.add_argument("table", metavar="<key-table>", help="The mode to enter.")
