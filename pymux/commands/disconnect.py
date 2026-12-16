from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from pymux.commands import CommandParser, CommandScope, add_command

if TYPE_CHECKING:
    from pymux.core.main import Pymux


def disconnect(pymux: Pymux, args: argparse.Namespace):
    """
    End a link `connect` made, and take its sessions away from here.

    The server is named by its address or by the name a list shows.
    Nothing dials it again, an upgrade included; `connect` links it anew.
    The programs there keep running.
    """
    peer = pymux.peers.drop(args.server)
    pymux.show_message("Unlinked %s." % (peer.address,))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, disconnect, scope=CommandScope.PROCESS)
    parser.add_argument("server", metavar="<server>", help="The linked server's address, or the name a list shows.")
