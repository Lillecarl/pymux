from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from ptyhost.process import Process

from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import terminal_of, the_pane
from pymux.connection.recording import recording_of_process, recordings_directory

if TYPE_CHECKING:
    from pymux.core.main import Pymux


def seconds(text: str) -> float:
    "A time a recording holds: a number of seconds above nothing."
    value = float(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("a time is a number of seconds above 0")
    return value


def record_pane(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Start recording a pane, or stop and write what was recorded.

    The files go to `~/.local/state/pymux/recordings`, and they are the
    three that `ptyhost-record` writes: `<name>.bin`, `<name>.reads.json`
    and `<name>.session.json`. Without a name the program's name and the
    time make one. `-i` is the longest pause a player shows, which
    `record-export` carries into what it writes.

    On a session another server owns, that server records its pane,
    and the files land there.
    """
    pane = the_pane(pymux, args.target_pane)
    if pane.recording is not None:
        recording, pane.recording = pane.recording, None
        try:
            written = recording.finish()
        except OSError as e:
            raise CommandException("record-pane: %s" % e)
        pymux.show_message("Recorded %s" % written)
    else:
        terminal = terminal_of(pane)
        if not isinstance(terminal.process, Process):
            raise CommandException("record-pane: this pane runs no program on a pty")
        screen = terminal.screen
        pane.recording = recording_of_process(
            terminal.process,
            args.name or "",
            screen.lines,
            screen.columns,
            pymux.options.default_terminal,
            args.idle_time_limit,
        )
        pymux.show_message("Recording %s to %s" % (pane.recording.name, recordings_directory()))
    pymux.invalidate()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, record_pane, scope=CommandScope.TARGET)
    add_target(parser, "-t", kind=Target.PANE, dest="target_pane", help="The pane to record.")
    parser.add_argument(
        "-i", dest="idle_time_limit", type=seconds, metavar="<seconds>", help="The longest pause a player shows."
    )
    parser.add_argument("name", nargs="?", metavar="<name>", help="What the files are called.")
