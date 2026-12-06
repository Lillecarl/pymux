from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.arrangement import Arrangement
    from pymux.core.main import Pymux
    from pymux.core.session import Session
    from pymux.core.window_tree import Window
    from pymux.tags import Tags


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import (
    add_format_arguments,
    add_pane_command_argument,
    add_tag_arguments,
    print_object_format,
    session_part,
)
from pymux.ids import WindowIndex
from pymux.pane_command import pane_command
from pymux.tags import parse_tags


def index(target: str | None) -> WindowIndex | None:
    """
    The window number a target names, or None for one that is not a
    number.

    tmux takes a window by number, by name, or by one of its own
    shorthands. Only a number can be an index to create at, so the
    rest read as "no number" here, and the placement goes to the
    window they name -- a word (`word_window`) or the active one.
    """
    if target is None:
        return None
    try:
        return WindowIndex(int(target))
    except ValueError:
        return None


def word_window(session: Session, target: str | None):
    """
    The window one of tmux's target words names, or None for a target
    that is not one.

    `{start}` and `{end}` are the first and the last window of the
    stack, which is the order the status line shows and
    `focus_next_window` walks. They name a window and not a number,
    so they never take the bare-target rule that creates at an index:
    `-a -t '{end}'` is how a person asks for a window at the end of the
    stack. Lillecarl/pyterm#383.
    """
    windows = session.arrangement.windows
    if target == "{start}":
        return windows[0] if windows else None
    if target == "{end}":
        return windows[-1] if windows else None
    return None


def which_session(pymux: Pymux, args: argparse.Namespace) -> tuple[Session, str | None]:
    """
    The session a new window goes in, and the target with its session
    part taken off.

    `new-window -t work:` opens a window in `work`. Without a session
    part it is the session of the client that asks.
    Lillecarl/pyterm#325.
    """
    target = args.target_window
    if target is None:
        return pymux.current_session, None

    session, rest = session_part(pymux, target)
    if session is None:
        raise CommandException("can't find session: %s" % (target,))
    return session, rest


def where_new_window_goes(
    pymux: Pymux, args: argparse.Namespace, session: Session, target: str | None
) -> WindowIndex | None:
    """
    The index a new window takes, from the options it was given.

    Four answers, and the first that applies wins:

    - `-b`, before the target: the target's own index. What is there
      moves up.
    - `-a`, after the target: one past it.
    - `-t` on its own: the index to create at, which is how tmux reads
      a bare target for this command.
    - Nothing: after the active window, which is the one a person is
      looking at.

    The target may be a number, a name, or one of tmux's words. A
    word names an end of the stack, so `-a -t '{end}'` puts a window
    after the last one whatever window a person is on -- the answer
    the default gives only while the numbering has no gaps.
    Lillecarl/pyterm#383.

    `None` means the lowest free index, and nothing returns it any
    more. It is still what `Arrangement.create_window` does without an
    index, because a session that is restored builds its windows by
    number and asks for none.

    A target nobody can find is the active window. tmux errors there,
    and a person who mistypes a window number while opening one does
    not want the window not to open.
    """
    number = index(target)

    where = word_window(session, target)
    if where is None and number is not None:
        where = session.arrangement.get_window_by_index(number)
    if where is None:
        where = session.arrangement.get_active_window()
    if where is None:
        return None

    if args.b:
        return where.index
    if args.a:
        return where.index + 1
    if number is not None:
        return number
    return where.index + 1


def new_window(pymux: Pymux, args: argparse.Namespace):
    """
    Open a window, next to the one a person is on.

    **Next to it, and not in the lowest gap.** A new window took the
    first free index from `base-index` up, whatever window a person
    was looking at: on window five of one, two, five, `ctrl+b c` gave
    window three. A person who works across windows builds a map of
    what is where, and a new window arriving at the far end of it is a
    window they then have to go and find. Lillecarl/pyterm#193.

    With no gaps the two rules agree, which is why this went so long
    without being noticed: the lowest free index is the one after the
    last window.

    `-a` and `-b` are tmux's, and name the side. `-t` names the window
    to sit next to, and the active one is the default. tmux reads a
    bare `-t` as the index to create at instead, and so does this. A
    session part in the target -- `-t work:` -- opens the window in
    that session. Lillecarl/pyterm#325. `--tag` tags the new window, as
    `set-tag -w` would.
    """
    tags = parse_tags(args.tags)
    session, target = which_session(pymux, args)
    arrangement = session.arrangement

    window = arrangement.get_active_window()
    return _open(pymux, args, session, target, arrangement, window, tags)


async def _open(
    pymux: Pymux,
    args: argparse.Namespace,
    session: Session,
    target: str | None,
    arrangement: Arrangement,
    window: Window | None,
    tags: Tags,
) -> None:
    made = await pymux.panes.create_window(
        pane_command(args.command),
        start_directory=args.start_directory,
        name=args.name,
        index=where_new_window_goes(pymux, args, session, target),
        session=session,
    )
    made.tags.update(tags)

    # **The one that is active, and not the last of the list.** A new
    # window went at the end while it always took the highest index,
    # and it can go anywhere now. `create_window` focuses it, which is
    # the only thing that says which one it is.
    new_window = arrangement.get_active_window()

    if args.d:
        # Don't make the new window active.
        if window is not None:
            arrangement.set_active_window(window)

    if args.P:
        if new_window is None:
            raise CommandException("no current window")
        pane = new_window.active_pane
        if pane is None:
            raise CommandException("no current pane")
        print_object_format(
            pymux,
            args,
            window=new_window,
            pane=pane,
            session=session,
        )


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, new_window, scope=CommandScope.TARGET)
    parser.add_argument("-a", dest="a", action="store_true", help="After the target window.")
    parser.add_argument("-b", dest="b", action="store_true", help="Before the target window.")
    add_target(
        parser,
        "-t",
        kind=Target.SLOT,
        dest="target_window",
        help="The window to sit next to, or the index to create at.",
    )
    parser.add_argument("-n", dest="name", metavar="<name>", help="The name of the window.")
    parser.add_argument("-c", dest="start_directory", metavar="<start-directory>", help="Where the program starts.")
    parser.add_argument("-d", dest="d", action="store_true", help="Leave the new window unfocused.")
    parser.add_argument("-P", dest="P", action="store_true", help="Print information about the new window.")
    add_format_arguments(parser, "The format to print with -P.")
    add_tag_arguments(parser, "window")
    add_pane_command_argument(
        parser, "What the new pane runs: one string through the shell, or a program and its arguments."
    )
