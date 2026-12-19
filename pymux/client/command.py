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
import time
from typing import override

from libpymux.agentic import caller_fields
from libpymux.protocol import LABEL, LOCAL_LINGER, Field, Framer, Packet
from libpymux.wire import encode_json
from tether.blocking import BlockingChannel, Lost, Settings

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
    "One command to the server on a unix socket, over a blocking tether channel, and its answer."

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
        exit_code = None
        timed_out = False
        lost: Lost | None = None
        framer = Framer()
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            # Blocking, with no event loop: one command pays no anyio and no
            # asyncio to start. Lillecarl/pyterm#1146.
            with BlockingChannel.dialing(self.socket, LABEL, Settings(linger=LOCAL_LINGER)) as channel:
                channel.send(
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
                # The exit code is the last word, so the read ends with it. An
                # `upgrade-server` waits for the ack of it before the exec, so it
                # arrives on the one carrier. Lillecarl/pyterm#1135.
                while exit_code is None:
                    try:
                        data = channel.receive(deadline)
                    except EOFError:
                        break
                    except TimeoutError:
                        timed_out = True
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
        except Lost as error:
            lost = error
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
