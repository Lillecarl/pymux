"""
Reach another server's socket, here or over SSH, as one byte stream: one
channel of a tether session. Lillecarl/pyterm#1135.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import anyio
import anyio.abc
from libpymux.dialing import ChannelStream, hosted, unix_opener
from libpymux.protocol import LABEL, LOCAL_LINGER
from tether.session import SessionLost, Settings

from ..client.defaults import is_ssh_url
from ..client.ssh import CLOSE_SECONDS, open_socket, ssh_opener, ssh_target

if TYPE_CHECKING:
    from asyncssh import SSHClientConnection

__all__ = ["PeerStream", "abort", "dial", "dial_beside", "ssh_connection_of"]


class PeerStream(anyio.abc.ByteStream):
    "The link to a peer: a connection over a session, and the SSH connection under it, if any."

    def __init__(self, stream: ChannelStream, connection: SSHClientConnection | None) -> None:
        #: The connection now. `next_connection` moves it on.
        self.stream = stream
        #: The first connection, whose close ends the session.
        self._first = stream
        self.connection = connection

    async def next_connection(self, carriers: int, until: float) -> bool:
        """
        Go on beside the connection a restarting server ended, once the
        next server serves the session on: a carrier past `carriers` says
        so. False when the session is lost, or no server serves it by the
        loop's time `until`. Lillecarl/pyterm#1135.
        """
        # This side's end too, for the session to let the connection go.
        await self.stream.send_eof()
        with anyio.move_on_after(until - anyio.current_time()):
            with contextlib.suppress(SessionLost, anyio.BrokenResourceError):
                await self.stream.session.wait_for_carrier(carriers + 1)
                self.stream = await self.stream.beside()
                return True
        return False

    async def receive(self, max_bytes: int = 65536) -> bytes:
        return await self.stream.receive(max_bytes)

    async def send(self, item: bytes) -> None:
        await self.stream.send(item)

    async def send_eof(self) -> None:
        await self.stream.send_eof()

    async def aclose(self) -> None:
        with anyio.move_on_after(CLOSE_SECONDS, shield=True):
            await self.stream.aclose()
            await self._first.aclose()
        if self.connection is None:
            return
        self.connection.close()
        # Bounded as the client bounds its own close: a link that died
        # while this machine slept must not hold the redial.
        with contextlib.suppress(Exception), anyio.move_on_after(CLOSE_SECONDS, shield=True):
            await self.connection.wait_closed()


async def dial(
    address: str,
    connect_timeout: float | None,
    tasks: anyio.abc.TaskGroup,
    replaces: str | None = None,
    **connect_with: Any,
) -> PeerStream:
    """
    A stream to the pymux socket `address` names: a path on this
    machine, or `ssh://[user@]host[:port][/path]`, which reaches the
    socket the way `pymux -S ssh://...` does. Its session runs in
    `tasks` until the stream closes, and ends the session `replaces`
    names on the server. `connect_timeout` bounds an SSH
    connect, as `relink.CONNECT_TIMEOUT` says. `connect_with` goes to
    asyncssh, for a test's key and hosts file.
    """
    if not is_ssh_url(address):
        return PeerStream(await hosted(tasks, unix_opener(address), Settings(linger=LOCAL_LINGER), replaces), None)
    connection, reader, writer, path = await open_socket(ssh_target(address), connect_with, connect_timeout)
    try:
        stream = await hosted(tasks, ssh_opener(connection, path, (reader, writer)), None, replaces)
    except BaseException:
        connection.close()
        raise
    return PeerStream(stream, connection)


async def dial_beside(stream: PeerStream, label: str = LABEL) -> ChannelStream:
    """
    One more stream to the server `stream` reached: another channel of its
    session, so a command a peer forwards costs no new connection.
    """
    return await stream.stream.beside(label)


def ssh_connection_of(stream: PeerStream) -> SSHClientConnection | None:
    "The SSH connection `stream` lives on, for a forward through it; None on a unix socket."
    return stream.connection


def abort(stream: PeerStream) -> None:
    """
    End a link at once, so its reader sees it end: for a link that died
    while this machine slept. Only a link over SSH watches for a sleep.
    """
    if stream.connection is not None:
        stream.connection.abort()
