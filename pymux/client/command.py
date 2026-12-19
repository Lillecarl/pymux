"""
A client that runs one command over a unix socket and prints the answer.

`send-keys` from a script, a completion on Tab, a pane's browser shim:
none of them draws, so none of them imports what draws.
`tests/test_entry_imports.py` holds that. Lillecarl/pyterm#591.
"""

from __future__ import annotations

import json
import socket
import sys
from typing import override

import anyio
from libpymux.agentic import caller_fields
from libpymux.dialing import dialing_unix
from libpymux.protocol import Field, Framer, Packet
from libpymux.wire import encode_json

from .base import Client

__all__ = ["NO_ANSWER", "NO_ANSWER_IN", "CommandClient"]

#: A server ends every command with its exit code. A peer that closes
#: without one ran no command, or is not a pymux server. Lillecarl/pyterm#608.
NO_ANSWER = "pymux: %s closed the connection with no answer. Is a pymux server listening there?\n"
#: Why the session under the connection ended, after `NO_ANSWER`.
LOST = "pymux: the session ended: %s\n"
#: A server that has not answered when the caller's patience ends.
NO_ANSWER_IN = "pymux: %s gave no answer in %g seconds.\n"


class CommandClient(Client):
    "One command to the server on a unix socket, over a tether session, and its answer."

    def __init__(self, socket_name: str) -> None:
        self.socket_name = socket_name
        # Here, before any loop: a caller reads the `OSError` of a socket
        # nobody listens on as "no server".
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.connect(socket_name)

    @override
    def run_command(self, command: str, pane_id: str | None = None, timeout: float | None = None) -> int:
        """
        Ask the server to run this command. Print the output that the server
        sends back, and return the exit code of the command.

        :param pane_id: Optional identifier of the current pane.
        :param timeout: How long the answer may take, in seconds, when a
            number is given. A server always closes the connection after
            the answer, so the read ends with it; the number is for a
            peer that never answers at all -- something else listens on
            the path. `None`, the default, waits the way the attach
            always has.
        """
        return anyio.run(self._run_command, command, pane_id, timeout)

    async def _run_command(self, command: str, pane_id: str | None, timeout: float | None) -> int:
        exit_code = None
        timed_out = False
        lost: BaseException | None = None
        framer = Framer()
        try:
            async with dialing_unix(self.socket_name, self.socket) as stream:
                await stream.send(
                    encode_json(
                        {
                            Field.CMD: Packet.RUN_COMMAND,
                            Field.DATA: command,
                            Field.PANE_ID: pane_id,
                            # Who and from where. The server cannot read the
                            # caller's context itself, so the client sends the
                            # whole environment -- resolved to one id under
                            # `PYMUX_AGENTIC_ID` beside it -- and the directory it
                            # stands in. `libpymux/agentic.py` holds the names.
                            **caller_fields(),
                        }
                    )
                )
                with anyio.move_on_after(timeout) as waited:
                    # The exit code is the last word, so the read ends with it:
                    # after `upgrade-server` the old server execs before it
                    # closes, and the next build ends the connection only once
                    # it serves. Lillecarl/pyterm#1135.
                    while exit_code is None:
                        try:
                            data = await stream.receive()
                        except anyio.EndOfStream:
                            break
                        for packet_data in framer.feed(data):
                            packet = json.loads(packet_data.decode("utf-8"))
                            if packet[Field.CMD] == Packet.OUT:
                                sys.stdout.write(packet[Field.DATA])
                                sys.stdout.flush()
                            elif packet[Field.CMD] == Packet.ERR:
                                sys.stderr.write(packet[Field.DATA])
                                sys.stderr.flush()
                            elif packet[Field.CMD] == Packet.EXIT:
                                exit_code = packet[Field.CODE]
                timed_out = waited.cancelled_caught
        except anyio.BrokenResourceError as broken:
            lost = broken.__cause__ or broken
        if timed_out:
            # Not NO_ANSWER: the server may be alive and slow, and a
            # close is a different fault. Lillecarl/pyterm#1002.
            sys.stderr.write(NO_ANSWER_IN % (self.socket_name, timeout))
            return 1
        if exit_code is None:
            sys.stderr.write(NO_ANSWER % (self.socket_name,))
            if lost is not None:
                sys.stderr.write(LOST % (lost,))
            return 1
        return exit_code
