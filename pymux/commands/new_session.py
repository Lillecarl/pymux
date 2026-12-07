from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux
    from pymux.core.session import Session


from prompt_toolkit.data_structures import Size

from pymux.commands import CommandException, CommandParser, CommandScope, add_command
from pymux.commands.common import (
    add_format_arguments,
    add_pane_command_argument,
    add_tag_arguments,
    print_object_format,
)
from pymux.core.session import DEFAULT_SIZE
from pymux.enums import Woke
from pymux.pane_command import pane_command
from pymux.tags import parse_tags


def _axis(given: str | None, standing: int, watching: int) -> int:
    """
    One axis of the size a session has while nobody watches it.

    Nothing given keeps what the session already has. A number is that
    number. "-" is the size of the client that asked, and the standing
    answer when no client asked -- which is what tmux reads it as
    (`cmd-new-session.c`: `dsx = c->tty.sx` or 80).
    """
    if given is None:
        return standing
    if given == "-":
        return watching or standing
    try:
        wanted = int(given)
    except ValueError:
        raise CommandException("Expecting an integer: %s" % (given,))
    if wanted < 1:
        raise CommandException("A window is at least one cell.")
    return wanted


def _size_with_no_client(pymux: Pymux, args: argparse.Namespace) -> Size | None:
    """
    What `-x` and `-y` say about a session nobody is watching, or `None`
    when they say nothing: the clients' `window-size` decides then.
    """
    if args.columns is None and args.rows is None:
        return None
    watching = None
    try:
        client_state = pymux.get_client_state()
    except ValueError:
        pass
    else:
        if not client_state.temporary:
            watching = client_state.app.output.get_size()

    return Size(
        rows=_axis(args.rows, DEFAULT_SIZE.rows, watching.rows if watching else 0),
        columns=_axis(args.columns, DEFAULT_SIZE.columns, watching.columns if watching else 0),
    )


def new_session(pymux: Pymux, args: argparse.Namespace):
    """
    Create a session, here or on a linked server.

    `--server` makes it on the linked server it names, and the client
    moves to it there too.

    The client that asks moves to the new session, the way tmux
    attaches one. `-d` leaves the client where it is.

    A command that arrived over the socket runs under a client that
    draws nothing, so there is nothing to attach: the session is made
    and the command answers, which is `-d` in all but name.

    **`-x` and `-y` say how big a window of this session is while
    nobody is watching it**, which for a session nothing ever attaches
    to is how big it is. Without them it is eighty by twenty-four, and
    a program in a pane laid itself out at that whatever the caller
    meant. The size is set before the first pane starts, so the program
    is never told the wrong one. Lillecarl/pyterm#461.

    It is not `resize-window`: a manual size says a person means that
    size to stay, so a client that attaches keeps it and scrolls. This
    one gives way to the client, and tmux reads the same two flags the
    same way.

    `--tag` tags the session, as `set-tag -s` would, before its first
    pane starts.
    """
    name = args.session_name
    tags = parse_tags(args.tags)

    if name is not None and pymux.get_session(name) is not None:
        raise CommandException("duplicate session: %s" % (name,))

    # Read before anything is made, so that a size that cannot be read
    # leaves no half-made session behind.
    size = _size_with_no_client(pymux, args)

    session = pymux.create_session(name=name)
    session.default_size = size
    session.tags.update(tags)
    return _open(pymux, args, session)


async def _open(pymux: Pymux, args: argparse.Namespace, session: Session) -> None:
    await pymux.panes.create_window(
        command=pane_command(args.command),
        start_directory=args.start_directory,
        name=args.window_name,
        session=session,
    )
    pymux.invalidate(Woke.SESSION_OPENED)

    if not args.d:
        try:
            client_state = pymux.get_client_state()
        except ValueError:
            client_state = None

        # A person on a linked server is attached here first, and the
        # client there follows the move.
        if client_state is not None and (not client_state.temporary or client_state.stands_in):
            pymux.attach_client_to(client_state, session)

    if args.P:
        window = session.arrangement.get_active_window()
        if window is None:
            raise CommandException("no current window")
        pane = window.active_pane
        if pane is None:
            raise CommandException("no current pane")
        print_object_format(
            pymux,
            args,
            window=window,
            pane=pane,
            session=session,
        )


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, new_session, scope=CommandScope.PROCESS)
    parser.add_argument("-s", dest="session_name", metavar="<session-name>", help="The name of the session.")
    parser.add_argument("-n", dest="window_name", metavar="<window-name>", help="The name of the first window.")
    parser.add_argument(
        "-c", dest="start_directory", metavar="<start-directory>", help="The working directory of the first pane."
    )
    parser.add_argument("-d", dest="d", action="store_true", help="Do not attach.")
    parser.add_argument(
        "-x",
        dest="columns",
        metavar="<columns>",
        help='How many columns a window is while nobody watches it. "-" is the size of the client that asks.',
    )
    parser.add_argument(
        "-y",
        dest="rows",
        metavar="<rows>",
        help='How many rows a window is while nobody watches it. "-" is the size of the client that asks.',
    )
    parser.add_argument("-P", dest="P", action="store_true", help="Print information about the session.")
    add_format_arguments(parser, "The format to print with -P.")
    add_tag_arguments(parser, "session")
    add_pane_command_argument(
        parser, "What the first pane runs: one string through the shell, or a program and its arguments."
    )
