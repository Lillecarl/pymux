from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from prompt_toolkit.clipboard import ClipboardData

from pymux.commands import CommandParser, CommandScope, add_command


def set_buffer(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Put text in a buffer.

    `-b` names one of the named buffers; without it the text lands in
    the session's one buffer, which `paste-buffer` pastes.
    Lillecarl/pyterm#305.
    """
    text = args.value or ""
    if args.buffer_name:
        pymux.named_buffers[args.buffer_name] = text
    else:
        pymux.clipboard.set_data(ClipboardData(text))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, set_buffer, scope=CommandScope.SERVER)
    parser.add_argument("-b", dest="buffer_name", metavar="<buffer-name>", help="The named buffer to fill.")
    parser.add_argument("value", metavar="<value>", nargs="?")
