from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from prompt_toolkit.data_structures import Size

from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import the_window
from pymux.enums import WindowSize
from pymux.layout.geometry import size_the_panes_of


def resize_window(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Say how big a window is, and stop following the clients.

    -t: which window. Without it, the one the calling client is
        looking at.

    -x: how many columns. -y: how many rows.

    -L, -R: that many columns narrower or wider. -U, -D: that many
    rows shorter or taller.

    **This is the `manual` half of `window-size`**, and running it
    turns that option on: a person who names a size means it to stay.
    Decision 11 of `docs/layout-engine-plan.md`.

    A client bigger than the window draws background around it, and a
    client smaller than it moves its view over it, which is what every
    policy does. So a window may be made bigger than any terminal
    watching, and every pane of it is still reachable.

    **The size is the window's own**, so nothing comes off it for the
    status line: `-x 100 -y 40` is a hundred cells by forty. An axis
    that is not given keeps what it has. The titlebar of a pane is not
    the status line: it draws inside the window, so a pane of a
    forty-row window is thirty-nine rows while that option is on.

    **A nudge counts from the size the window has now**, which is why
    it is the one a person binds to a key: naming an absolute size
    means knowing what the size is, so "a little wider" would be a
    look at the status line and then a command.

    An absolute and a nudge together are read in that order, so
    `-x 80 -R 10` is ninety columns. tmux takes one nudge at a time;
    several here cost nothing and say more.

    **A nudge stops at one cell and does not complain.** A key held
    down at the edge does nothing, the way it does nothing in
    `move-column`. An absolute size below one is a person asking for
    something that cannot exist, and that raises.

    **A window no client owns needs `-t`.** With nobody attached there
    is no active window to take: a command over the socket runs under a
    client that draws nothing, and the size it named went to whichever
    window that one happened to point at, or to none. So `-t` is what
    makes this reach a detached session, which is the shape an
    automated caller and a web front end both have. tmux spells the
    same flag. Lillecarl/pyterm#461.

    tmux also takes `-A` and `-a` for the largest and smallest client.
    The four policies of `window-size` already say that and keep
    saying it, so whether those are worth having at all is
    Lillecarl/pyterm#227.
    """
    window = the_window(pymux, args.target_window)

    now = cast(Size, pymux.planes.size(window))

    def number(given: str | None, instead: int):
        if given is None:
            return instead
        try:
            return int(given)
        except ValueError:
            raise CommandException("Expecting an integer.")

    def asked_for(given: str, then: int):
        wanted = number(given, then)
        if wanted < 1:
            raise CommandException("A window is at least one cell.")
        return wanted

    columns = asked_for(args.columns, now.columns) + number(args.right, 0)
    rows = asked_for(args.rows, now.rows) + number(args.down, 0)
    columns -= number(args.left, 0)
    rows -= number(args.up, 0)

    window.manual_size = Size(rows=max(1, rows), columns=max(1, columns))
    window.options.window_size = WindowSize.MANUAL

    # A frame is what tells a pane its size, and a window nobody
    # watches gets no frame. Without this the plane answered the new
    # number and every pty kept the old one. Lillecarl/pyterm#461.
    size_the_panes_of(pymux, window)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, resize_window, scope=CommandScope.TARGET)
    add_target(
        parser,
        "-t",
        kind=Target.WINDOW,
        dest="target_window",
        help="The window to resize. Without it, the one this client is looking at.",
    )
    parser.add_argument("-x", dest="columns", metavar="<columns>", help="How many columns the window is.")
    parser.add_argument("-y", dest="rows", metavar="<rows>", help="How many rows the window is.")
    parser.add_argument("-L", dest="left", metavar="<left>", help="That many columns narrower.")
    parser.add_argument("-U", dest="up", metavar="<up>", help="That many rows shorter.")
    parser.add_argument("-D", dest="down", metavar="<down>", help="That many rows taller.")
    parser.add_argument("-R", dest="right", metavar="<right>", help="That many columns wider.")
