from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import TYPE_CHECKING

from libpymux.protocol import Capability

from pymux.commands import CommandException, CommandParser, CommandScope, add_command
from pymux.commands.common import answer, find_pane, refuse_without_a_waiter
from pymux.connection.files import why_it_sends_no_file
from pymux.connection.uploads import receive_into

if TYPE_CHECKING:
    from pymux.connection.files import Files
    from pymux.core.main import Pymux
    from pymux.core.pane import Pane
    from pymux.mirror.files import PeerSender

    type Sender = Files | PeerSender


def receive(pymux: Pymux, args: argparse.Namespace):
    """
    Get files from the machine the person sits at.

    The pymux client there asks the person first, on its own terminal,
    unless a grant it holds or its own `upload-paths` lets the paths
    pass. Each file lands in the directory -d names, by default the
    one this command runs in, and never over a file that is there.
    The answer says where each one went, or why it did not.
    Lillecarl/pyterm#745.
    """
    refuse_without_a_waiter(pymux, "wait")
    pane, files = _sender(pymux)

    caller = pymux.caller
    here = caller.cwd if caller is not None else None
    directory = Path(here or os.getcwd()) / (args.directory or "")
    if not directory.is_dir():
        raise CommandException("%s is not a directory." % (directory,))

    return wait_for_files(files, list(args.paths), "%%%d" % (pane.pane_id,), directory, pymux)


def _sender(pymux: Pymux) -> tuple[Pane, Sender]:
    "The caller's pane, and what asks the person for its files: a client here, or a peer."
    pane = find_pane(pymux, None)
    if pane is None:
        raise CommandException("There is no pane to ask from.")
    client = pymux.outward.download_client(pane)
    # The person who used a mirror of this pane last sends, through
    # the peer they attach to. Lillecarl/pyterm#949.
    link = pymux.outward.peer_used_after(pane, client, Capability.FILES)
    if link is not None:
        return pane, link.files.sender(pane)
    refused = why_it_sends_no_file(client)
    if refused is not None or client is None:
        raise CommandException(refused or "")
    return pane, client.client.files


def list_person_files(pymux: Pymux, args: argparse.Namespace):
    """
    List a directory on the person's machine, for completing `receive`.

    One name a line, a directory's with `/` after it. The client answers inside a grant that `a` gave, and otherwise only
    with the names that lead into its `upload-paths`. It never asks the
    person. Lillecarl/pyterm#750.
    """
    refuse_without_a_waiter(pymux, "wait")
    _pane, files = _sender(pymux)
    return _print_listing(pymux, files, args.directory)


async def _print_listing(pymux: Pymux, files: Sender, directory: str) -> None:
    for name in await files.names_in(directory):
        answer(pymux, name)


async def wait_for_files(files: Sender, paths: list[str], pane: str, directory: Path, pymux: Pymux) -> None:
    "Ask for `paths`, for `pymux receive` in `pane`, and write each into `directory`; a stop withdraws the request."
    upload = await files.ask_for(paths, pane)
    try:
        failed = await receive_into(upload, directory, lambda text: answer(pymux, text))
    finally:
        files.stop_waiting(upload)
    if failed:
        raise CommandException("\n".join("Did not receive %s." % (why,) for why in failed))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, receive, scope=CommandScope.VIEW)
    parser.add_argument(
        "-d",
        dest="directory",
        metavar="<directory>",
        default=None,
        help="Write the files here. The directory this command runs in otherwise.",
    )
    parser.add_argument(
        "paths",
        nargs="+",
        metavar="<path>",
        help="A file on the person's machine. ~ is their home there, and so is a path that is not absolute.",
    )

    parser = add_command(subparsers, list_person_files, scope=CommandScope.VIEW)
    parser.add_argument(
        "directory",
        nargs="?",
        default="~",
        metavar="<directory>",
        help="A directory on the person's machine, ~ unless given.",
    )
