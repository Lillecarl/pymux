from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, add_command


def delete_buffer(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Remove a named buffer. Lillecarl/pyterm#305.
    """
    name = args.buffer_name
    if name not in pymux.named_buffers:
        raise CommandException("Can't find buffer: %s" % (name,))
    del pymux.named_buffers[name]


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, delete_buffer, scope=CommandScope.SERVER)
    parser.add_argument(
        "-b", dest="buffer_name", metavar="<buffer-name>", required=True, help="The named buffer to remove."
    )
