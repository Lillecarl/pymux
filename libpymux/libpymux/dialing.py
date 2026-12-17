"""
How a caller reaches a pymux server: a pywire session over its socket.

Each connection is one ordered channel labelled `LABEL`, and its bytes are
what a socket carried: the same packets, framed the same way. The server
reads each channel as one client. Lillecarl/pyterm#1135.
"""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import anyio
import anyio.abc
from pywire.carrier import Carrier
from pywire.mux import Mux, Side
from pywire.session import Channel, Session, SessionLost, Settings

__all__ = [
    "LABEL",
    "LOCAL_LINGER",
    "ChannelStream",
    "OpenLink",
    "ServerNotRunning",
    "dialing",
    "dialing_unix",
    "hosted",
    "unix_opener",
]

#: The label of a channel that carries one connection.
LABEL = "pymux"

#: How long a server waits for a client on this machine that went away.
#:
#: A local client goes away for one reason that comes back: an upgrade,
#: which takes no client for about a second (Lillecarl/pyterm#752). A
#: killed client never comes back, and it holds its seat until this ends.
LOCAL_LINGER = 5.0

#: A new byte stream to the server, once per carrier.
OpenLink = Callable[[], Awaitable[anyio.abc.ByteStream]]


class ServerNotRunning(OSError):
    "No pymux server answers on that socket."


class ChannelStream(anyio.abc.ByteStream):
    """
    One connection, as a byte stream: each `send` is one message.

    The peer's close reads as `EndOfStream`, and the loss of the session
    as `BrokenResourceError`: a client that can dial again tells the two
    apart, as it told a clean end of file from a lost link.
    """

    def __init__(self, channel: Channel, session: Session, *, owns_session: bool) -> None:
        self.channel = channel
        self.session = session
        self._owns_session = owns_session
        #: Set by `aclose` of the stream that owns the session: `hosted` ends it then.
        self.closed = anyio.Event()
        #: Set by `hosted` once the session said its goodbye, for `aclose` to wait on.
        self._hosted_ended: anyio.Event | None = None

    async def receive(self, max_bytes: int = 65536) -> bytes:
        try:
            return await self.channel.receive()
        except SessionLost as lost:
            raise anyio.BrokenResourceError from lost

    async def send(self, item: bytes) -> None:
        try:
            await self.channel.send(item)
        except SessionLost as lost:
            raise anyio.BrokenResourceError from lost

    async def send_eof(self) -> None:
        self.channel.close()

    async def aclose(self) -> None:
        "Close the channel; the stream that owns a hosted session also ends it, and waits for its goodbye."
        self.channel.close()
        if self._owns_session:
            self.closed.set()
            if self._hosted_ended is not None:
                await self._hosted_ended.wait()

    async def beside(self, label: str = LABEL) -> ChannelStream:
        "One more channel labelled `label` on the same session: no new socket, and over SSH no new handshake."
        try:
            channel = await self.session.open(label)
        except SessionLost as lost:
            raise anyio.BrokenResourceError from lost
        return ChannelStream(channel, self.session, owns_session=False)


@asynccontextmanager
async def dialing(
    open_link: OpenLink, settings: Settings | None = None, replaces: str | None = None
) -> AsyncIterator[ChannelStream]:
    """
    A connection over a session that `open_link` carries, for the block.

    **The first link is opened here, before the session starts**, so a
    server that is not there raises at once. A session retries a failed
    dial until its linger ends, which is right for a link that was up
    and wrong for one that never was.

    **A peer that never answered is no pymux server**: something else
    listens on the path, or a server too old to speak a session. The
    first link failing before an answer ends the session at once.
    Lillecarl/pyterm#608.

    `replaces` names the session a caller lost and dials anew for: the
    server lets go of what it held at once (`Session.dialing`).
    """
    first: list[anyio.abc.ByteStream] = [await open_link()]
    dialed: list[Session] = []

    @asynccontextmanager
    async def redial(_session: str) -> AsyncIterator[Carrier]:
        if first:
            link = first.pop()
        elif not dialed[0].carriers:
            raise SessionLost("the peer never answered: %s" % (dialed[0].last_failure,))
        else:
            link = await open_link()
        async with Mux.over(link, Side.DIALER) as carrier:
            yield carrier

    async with Session.dialing(redial, settings, replaces) as session:
        dialed.append(session)
        yield ChannelStream(await session.open(LABEL), session, owns_session=True)


async def hosted(
    tasks: anyio.abc.TaskGroup, open_link: OpenLink, settings: Settings | None = None, replaces: str | None = None
) -> ChannelStream:
    """
    `dialing`, run in `tasks` until the stream it gives is closed: for a
    caller that holds a connection past the block it dialed it in.
    `open_link` raises here, as in `dialing`.
    """
    return await tasks.start(_host, open_link, settings, replaces)


async def _host(
    open_link: OpenLink,
    settings: Settings | None,
    replaces: str | None,
    *,
    task_status: anyio.abc.TaskStatus[ChannelStream] = anyio.TASK_STATUS_IGNORED,
) -> None:
    ended = anyio.Event()
    try:
        async with dialing(open_link, settings, replaces) as stream:
            stream._hosted_ended = ended
            task_status.started(stream)
            await stream.closed.wait()
    finally:
        ended.set()


def unix_opener(path: str, connected: socket.socket | None = None) -> OpenLink:
    """
    Connect to the socket at `path`: `ServerNotRunning` when nothing
    answers. `connected` is the first link, for a caller that connected
    before a loop ran.
    """
    first = [] if connected is None else [connected]
    opened = 0

    async def open_link() -> anyio.abc.ByteStream:
        nonlocal opened
        opened += 1
        if first:
            return await anyio.abc.UNIXSocketStream.from_socket(first.pop())
        try:
            return await anyio.connect_unix(path)
        except (ConnectionRefusedError, FileNotFoundError) as error:
            # **Nobody listens: the server is gone, and no redial brings
            # it back.** An upgrade carries the listening socket across
            # its exec, so a client that comes back meanwhile waits in the
            # backlog and is never refused.
            if opened > 1:
                raise SessionLost("no pymux server on %s any more" % (path,)) from error
            raise ServerNotRunning("no pymux server on %s" % (path,)) from error
        except OSError as error:
            raise ServerNotRunning("no pymux server on %s" % (path,)) from error

    return open_link


def dialing_unix(path: str, connected: socket.socket | None = None) -> AbstractAsyncContextManager[ChannelStream]:
    "`dialing` the socket at `path` on this machine."
    return dialing(unix_opener(path, connected), Settings(linger=LOCAL_LINGER))
