from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import the_window


def swap_pane(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Swap the active pane with the one above or below.
    """
    # -U takes the pane below and -D the one above: the pair is the
    # mirror of tmux's, which sends -U up. The inversion is deliberate
    # and recorded: tests/reference/tmux_compat/divergences.toml.
    # Lillecarl/pyterm#402. Each flag passes exactly one of the two:
    # with neither, `rotate` turns every pane of the window.
    the_window(pymux, None).rotate(with_pane_before_only=args.D, with_pane_after_only=args.U)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, swap_pane, scope=CommandScope.TARGET)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("-D", dest="D", action="store_true", help="Swap with the pane above.")
    group.add_argument("-U", dest="U", action="store_true", help="Swap with the pane below.")
