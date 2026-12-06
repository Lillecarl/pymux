from __future__ import annotations

import argparse
import os
import socket
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command


def list_processes(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Name the processes that are pymux's own on this machine.

    One to a line: a role, then a pid. `server` is this process, `sound` each program sound runs,
    `wayland` the compositor's process, and `client` each client on this machine. A program a pane, a job or
    `run-shell` runs is a person's and is never listed. `pymux renice`
    reads this. Lillecarl/pyterm#675.
    """
    here = socket.gethostname()
    lines = ["server %d" % os.getpid()]
    lines.extend("sound %d" % pid for pid in pymux.audio.pids())
    lines.extend("portal %d" % pid for pid in pymux.portal.pids())
    lines.extend("wayland %d" % pid for pid in pymux.wayland.pids())
    for client in pymux._client_states:
        # A client of another machine says a pid of that machine.
        if client.pid and client.hostname == here:
            lines.append("client %d" % client.pid)
    for line in lines:
        pymux.print_command_line(line)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    add_command(subparsers, list_processes, scope=CommandScope.PROCESS, read_only=True)
