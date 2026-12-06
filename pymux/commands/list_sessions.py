from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import add_format_arguments, add_tag_filter, chosen_format, show_listing
from pymux.format import format_pymux_string
from pymux.tags import carries, parse_tag

#: What a line says when nobody asked for a format. tmux writes the
#: name, the window count and whether anybody is on it.
DEFAULT_FORMAT = "#{session_name}: #{session_windows} windows"


def list_sessions(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    List the sessions of this server, one to a line.

    With `-F`, each line is that format. (Like tmux.) `-J` is the same
    line written as a jinja2 template. Lillecarl/pyterm#335. `--tag`
    keeps the sessions carrying every tag it names.
    """
    chosen = chosen_format(args, DEFAULT_FORMAT)
    wanted = [parse_tag(word) for word in args.tags]

    lines = []
    for session in pymux.sessions:
        if not carries(session.tags, wanted):
            continue
        windows = session.arrangement.windows
        window = windows[0] if windows else None
        lines.append(
            format_pymux_string(
                pymux,
                chosen.string,
                window=window,
                pane=window.active_pane if window is not None else None,
                session=session,
                language=chosen.language,
                windowless=True,
            )
        )

    if chosen.asked:
        # One line to a session, the way tmux answers. A reader that
        # enumerates the sessions splits the answer on newlines, so a
        # single string with newlines in it would read as one session
        # with a strange name.
        for line in lines:
            pymux.print_command_line(line)
    else:
        show_listing(pymux, "list-sessions", "\n".join(lines))


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, list_sessions, scope=CommandScope.PROCESS, aliases=("ls",))
    parser.add_argument(
        "-a", dest="a", action="store_true", help="Accepted for tmux. Every session of this server is listed anyway."
    )
    add_format_arguments(parser, "Print this format for each session.")
    add_tag_filter(parser, "sessions")
