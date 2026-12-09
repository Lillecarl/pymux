from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.connection.client_state import ClientState
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import add_format_arguments, chosen_format, show_listing
from pymux.format import format_pymux_string

#: What a line says when nobody asked for a format.
#: `LIST_CLIENTS_TEMPLATE` in tmux's `cmd-list-clients.c` is the shape,
#: which leads with the thing `detach-client -t` takes.
#:
#: The machine stays beside it although the name already carries one.
#: The name is there to be typed and the hostname to be read, and a
#: reader that wants one of them should not have to cut the other out
#: of it. Lillecarl/pyterm#337.
DEFAULT_FORMAT = (
    "#{client_name}: #{client_hostname} #{session_name} "
    "[#{client_width}x#{client_height} #{client_termname}]"
    "#{?client_flags, (}#{client_flags}#{?client_flags,)}"
)


def attached(pymux: Pymux) -> list[ClientState]:
    "The clients a person sits at, without those a socket command runs under."
    return [client for client in pymux.clients if client.session is not None and not client.temporary]


def client_line(pymux: Pymux, client: ClientState) -> str:
    "What `list-clients` says of a client, in its own format."
    session = client.session
    window = session.arrangement.get_active_window() if session is not None else None
    return format_pymux_string(
        pymux,
        DEFAULT_FORMAT,
        window=window,
        pane=window.active_pane if window is not None else None,
        session=session,
        client=client,
    )


def client_name(pymux: Pymux, client: ClientState) -> str:
    "The name `detach-client -t` takes for a client: the first word of its line."
    return format_pymux_string(pymux, "#{client_name}", client=client)


def list_clients(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    List the clients of this server, one to a line.

    With `-t`, only the clients of that session. With `-F` each line is
    that format, and with `-J` it is that template. Lillecarl/pyterm#332.
    """
    session = None
    if args.target_session:
        session = pymux.get_session(args.target_session)
        if session is None:
            raise CommandException("can't find session: %s" % (args.target_session,))

    chosen = chosen_format(args, DEFAULT_FORMAT)

    lines = []
    for client in pymux.clients:
        if session is not None and client.session is not session:
            continue

        window = client.session.arrangement.get_active_window()
        lines.append(
            format_pymux_string(
                pymux,
                chosen.string,
                window=window,
                pane=window.active_pane if window is not None else None,
                session=client.session,
                client=client,
                language=chosen.language,
            )
        )

    if chosen.asked:
        # One line to a client, the way tmux answers, so that a reader
        # that enumerates them splits on newlines.
        for line in lines:
            pymux.print_command_line(line)
    else:
        show_listing(pymux, "list-clients", "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, list_clients, scope=CommandScope.PROCESS, aliases=("lsc",), read_only=True)
    add_target(parser, "-t", kind=Target.SESSION, dest="target_session", help="Only the clients of this session.")
    add_format_arguments(parser, "Print this format for each client.")
