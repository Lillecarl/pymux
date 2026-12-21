"""
What a connection over the socket asks of the server when it does not
attach: a command to run and answer, or a pane to stream as frames.
"""

from __future__ import annotations

import json
from contextlib import suppress
from typing import TYPE_CHECKING, Any, ClassVar

from libpymux.agentic import caller_context
from libpymux.protocol import Field, Packet
from prompt_toolkit.application.current import set_app
from pyte.keep import Keep

from pymux.commands import CommandException
from pymux.commands.common import find_pane, terminal_of

from ..answer import Answer
from ..commands import handle_command
from ..ids import PaneId
from ..keys.actions import Origin, started_by
from ..log import logger
from ..pipes.base import BrokenPipeError
from .attach import create_app
from .client import ClientRole

if TYPE_CHECKING:
    from pymux.connection.client_state import ClientState
    from pymux.mirror.link import PeerLink
    from pymux.web.stream import PaneStream

    from .server import ServerConnection

__all__ = ["Requests"]


class Requests:
    """
    The command or the stream one connection asked for, and its answer.
    """

    KEEP: ClassVar[dict[str, Keep]] = {
        "connection": Keep.REBUILT,
        "stream": Keep.DROPPED,
    }

    def __init__(self, connection: ServerConnection) -> None:
        self.connection = connection

        #: The pane this connection is streaming, when it asked for one.
        #: A connection streams at most one pane: a caller that watches
        #: two opens two, so one slow viewer never holds up another.
        #: Lillecarl/pyterm#463.
        self.stream: PaneStream | None = None

    async def stream_pane(self, packet: dict[str, Any]) -> None:
        """
        Send a pane to this client as frames, until it goes away.

        **The frames are the protocol and this envelope is not.** A relay
        passes `data` on without reading it, so the packet names here stay
        ours to change. Lillecarl/pyterm#463.
        """
        from pymux.web.stream import PaneStream

        target = packet.get(Field.PANE)
        pane = find_pane(self.connection.pymux, target) if target else None
        try:
            if pane is None:
                raise CommandException("can't find pane: %s" % (target,))
            terminal = terminal_of(pane)
        except CommandException as refused:
            await self._refuse("%s\n" % (refused.message,))
            return

        async def send(frame: dict[str, Any]) -> None:
            await self.connection.write_packet({Field.CMD: Packet.STREAM_OUT, Field.DATA: json.dumps(frame)})

        self.stream = PaneStream(self.connection.pymux, pane, terminal, send, writable=bool(packet.get(Field.WRITABLE)))
        try:
            await self.stream.run()
        except BrokenPipeError:
            pass  # The viewer went away, which is how a stream usually ends.
        finally:
            self.stream = None
            self.connection.close_connection()

    async def _refuse(self, message: str) -> None:
        await self.connection.write_packet({Field.CMD: Packet.ERR, Field.DATA: message})
        await self.connection.write_packet({Field.CMD: Packet.EXIT, Field.CODE: 1})
        self.connection.close_connection()

    async def run(self, packet: dict[str, Any]) -> None:
        """
        Execute a run command from the client.
        """
        temporary = self.connection.client is None

        if temporary:
            # A command over the socket has no client of its own: it runs
            # under a temporary client, on the window that holds the pane it
            # was typed in, which goes again once the command answered.
            pane_id = packet.get(Field.PANE_ID)
            try:
                pane = self.connection.pymux.panes_by_id.get(PaneId(int(pane_id))) if pane_id is not None else None
            except ValueError:
                # An exception here ends the connection's task with no answer, and the client waits forever.
                await self._refuse("pymux: not a pane number: %r\n" % (pane_id,))
                return

            # The session of the pane the command was typed in. Without
            # it the fake client lands on the session a person looked at
            # last, so `pymux new-window` typed in a pane of one session
            # would open the window in another. Lillecarl/pyterm#325.
            session = self.connection.pymux.session_holding(pane) if pane is not None else None

            client_state = create_app(ClientRole(self.connection), start=False, session=session)
            client_state.stands_in = bool(packet.get(Field.FORWARDED))
            if pane is not None and session is not None:
                client_state.caller_pane_id = pane.pane_id
                with set_app(client_state.app):
                    session.arrangement.set_active_window_from_pane_id(pane.pane_id)

            # A command can be the first touch of a server nobody
            # attached to yet: the bindings and the first window it
            # would have gotten then arrive now. Later ones noop.
            # Under the temporary application, so the new pane focuses.
            with set_app(client_state.app):
                await self.connection.pymux.startup()

        pymux = self.connection.pymux
        # Who sent this, and from where: the client resolves both fresh
        # on every invocation and says them in the packet, because the
        # server's own environment names nothing about the caller.
        # `libpymux/agentic.py` holds the names.
        pymux.answer = reply = Answer(
            caller=caller_context(packet.get(Field.ENVIRONMENT), packet.get(Field.CWD)),
            forwarded=bool(packet.get(Field.FORWARDED)),
        )

        client = self.connection.client
        if client is None:
            # The caller hears NO_ANSWER, so the log says which command. Lillecarl/pyterm#1002.
            logger.warning("A connection closed before its command ran: %r.", packet.get(Field.DATA))
            self.connection.close_connection()
            return
        client_state = client.state
        started_on = _left_on(client_state)

        with set_app(client_state.app):
            try:
                # **The client waits and the server does not.** A
                # command that has to wait answers with a coroutine,
                # and this route is the one that awaits it: the person
                # who typed `pymux wait-for done` waits for it, while
                # every other client of this server keeps running.
                # Lillecarl/pyterm#89.
                with started_by(Origin.SOCKET):
                    answer = handle_command(pymux, packet[Field.DATA], packet.get(Field.TARGETS))
                    if answer is not None:
                        await answer
            finally:
                if reply.forwarded:
                    # A peer ran this and previews what it did: the tree
                    # it gets next says what came of it, changed or not.
                    # Lillecarl/pyterm#875. Only that peer previews, and
                    # it sent the command beside its link, on the same
                    # tether session. Lillecarl/pyterm#1104.
                    for link in _askers(pymux.peer_links(), self.connection):
                        link.answer()
                # The command ran under a client of its own, and a client
                # that watches syncs its focus only after its own keys:
                # a wheel over the pane a split just made would be over
                # an unfocused pane. Before the exit, so a script that
                # scrolls next finds it synced. Lillecarl/pyterm#509.
                pymux.focus.sync_clients()
                # Send the output of the command back to the client, and
                # close the connection.
                pymux.answer = None

                try:
                    if reply.output:
                        await self.connection.write_packet(
                            {Field.CMD: Packet.OUT, Field.DATA: "\n".join(reply.output) + "\n"}
                        )
                    if reply.errors or reply.warnings:
                        said = [*reply.warnings, *reply.errors]
                        await self.connection.write_packet({Field.CMD: Packet.ERR, Field.DATA: "\n".join(said) + "\n"})
                    exit_code = reply.exit_code
                    if exit_code is None:
                        exit_code = 1 if reply.errors else 0
                    await self.connection.write_packet(
                        {
                            Field.CMD: Packet.EXIT,
                            Field.CODE: exit_code,
                            Field.PANE_ID: (left_on := _left_on(client_state)),
                            Field.MOVED: left_on != started_on,
                            Field.MESSAGE: reply.messages,
                        }
                    )
                except BrokenPipeError:
                    pass
                self.connection.close_connection()

    async def answer(self, exit_code: int) -> None:
        "Send the exit code of a command, for one that ends the server before it returns."
        with suppress(BrokenPipeError):
            await self.connection.write_packet({Field.CMD: Packet.EXIT, Field.CODE: exit_code})


def _left_on(client_state: ClientState) -> int | None:
    """
    The pane a command left its caller on: a peer that forwarded
    `new-window` moves its own client there.
    """
    window = client_state.session.arrangement.get_active_window_for(client_state.app)
    pane = window.active_pane if window is not None else None
    return None if pane is None else int(pane.pane_id)


def _askers(links: list[PeerLink], command: ServerConnection) -> list[PeerLink]:
    """
    The watching links that came over the session `command` came on. A
    command on no session, or one beside no link, answers every watching
    link, as before a peer sent its commands beside its link.
    """
    watching = [link for link in links if link.watching]
    session = command.pipe_connection.session
    beside = [link for link in watching if session is not None and link.connection.pipe_connection.session is session]
    return beside or watching
