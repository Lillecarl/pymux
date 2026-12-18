"""
A loopback URL from a mirrored pane, made true on this machine.

`http://localhost:8000` from a program means the machine the program
runs on, which is the owner's, or its owner's at a greater depth. So
this server listens on the same port here, and each connection to it
goes along the peer links to that machine, on a channel labelled
`TUNNEL_LABEL` that carries the bytes as they are. A server
that only mirrors the pane passes the tunnel one hop on, so any depth
works with no code per hop. The port stays the program's unless it is
taken here, because a redirect URL of a login flow names it. The URL
then opens the way any URL does, so a client attached over SSH forwards
the port once more. Lillecarl/pyterm#855.
"""

from __future__ import annotations

import time
from contextlib import suppress
from typing import TYPE_CHECKING, ClassVar, Final

import anyio
import anyio.abc
import msgspec
from libpymux.dialing import ChannelStream
from pyte.keep import Keep

from ..commands import CommandException
from ..core.forwarding import loopback_of, with_port
from ..ids import PaneId
from ..log import logger
from ..pipes.calls import decode, encode
from .dial import dial_beside
from .program import RemoteProgram

if TYPE_CHECKING:
    from tether.session import Channel

    from ..core.main import Pymux
    from .peer import Peer

__all__ = ["TUNNEL_LABEL", "TunnelTo", "Tunnels", "serve_tunnel"]

#: The label of a channel that carries one tunnel: a `TunnelTo`, then
#: the bytes both ways until either end closes it.
TUNNEL_LABEL: Final = "pymux.tunnel"

#: How long the end that is asked waits for the `TunnelTo`.
ASK_SECONDS = 10.0

#: How much one read takes from a TCP connection.
CHUNK = 65536


#: The bytes a tunnel copies that fail as an ended stream.
_ENDED = (anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError, OSError)


class TunnelTo(msgspec.Struct, frozen=True):
    "Connect to `host:port` on the machine pane `pane_id` runs on."

    pane_id: int
    host: str
    port: int


async def _open_toward(peer: Peer, pane_id: int, host: str, port: int) -> anyio.abc.ByteStream:
    "A tunnel channel to the server `peer` links to."
    if peer.stream is None:
        raise CommandException("the link to %s is down" % (peer.address,))
    stream = await dial_beside(peer.stream, TUNNEL_LABEL)
    await stream.send(encode(TunnelTo(pane_id, host, port)))
    return stream


async def _carry(near: anyio.abc.ByteStream, far: anyio.abc.ByteStream) -> None:
    "Copy both ways until either side ends, then close both."

    async def copy(source: anyio.abc.ByteStream, sink: anyio.abc.ByteStream, tasks: anyio.abc.TaskGroup) -> None:
        with suppress(*_ENDED):
            while True:
                await sink.send(await source.receive(CHUNK))
        tasks.cancel_scope.cancel()

    async with near, far, anyio.create_task_group() as tasks:
        tasks.start_soon(copy, near, far, tasks)
        tasks.start_soon(copy, far, near, tasks)


async def _toward(pymux: Pymux, pane_id: int, host: str, port: int) -> anyio.abc.ByteStream:
    "The machine pane `pane_id` runs on: its port here, or a tunnel to its owner."
    pane = pymux.panes_by_id.get(PaneId(pane_id))
    if pane is None:
        raise CommandException("no pane %%%d" % (pane_id,))
    program = pane.process
    if isinstance(program, RemoteProgram):
        return await _open_toward(program.peer, program.pane_id, host, port)
    return await anyio.connect_tcp(host, port)


async def serve_tunnel(pymux: Pymux, channel: Channel) -> None:
    "Carry a tunnel channel a peer opened to the machine its `TunnelTo` names."
    near = ChannelStream(channel, channel.session, owns_session=False)
    try:
        with anyio.fail_after(ASK_SECONDS):
            asked = decode(await near.receive(), TunnelTo)
    except (TimeoutError, msgspec.DecodeError, *_ENDED) as error:
        logger.info("A tunnel channel said nowhere to go: %r", error)
        await near.aclose()
        return
    try:
        far = await _toward(pymux, asked.pane_id, asked.host, asked.port)
    except (CommandException, *_ENDED) as error:
        logger.info("A tunnel to %s:%d at pane %%%d could not open: %s", asked.host, asked.port, asked.pane_id, error)
        await near.aclose()
        return
    await _carry(near, far)


class _Listening:
    "One port here, and the pane whose machine its connections reach."

    def __init__(self, peer: Peer, pane_id: int, host: str, port: int) -> None:
        self.peer = peer
        self.pane_id = pane_id
        self.host = host
        self.port = port
        self.open = 0
        self.last = time.monotonic()
        #: Set when a connection closes, while `serve` waits on it.
        self._one_closed: anyio.Event | None = None

    def goes_to(self, peer: Peer, pane_id: int, port: int) -> bool:
        return (self.peer, self.pane_id, self.port) == (peer, pane_id, port)

    async def serve(self, listener: anyio.abc.Listener[anyio.abc.SocketStream], idle: float) -> None:
        "Carry each connection, until the port sat unused for `idle` seconds."
        async with listener, anyio.create_task_group() as tasks:
            tasks.start_soon(listener.serve, self._carry, tasks)
            while True:
                self._one_closed = anyio.Event()
                if self.open:
                    await self._one_closed.wait()
                    continue
                left = idle - (time.monotonic() - self.last)
                if left <= 0:
                    break
                # A connection that opens in this wait is seen at its end.
                with anyio.move_on_after(left):
                    await self._one_closed.wait()
            tasks.cancel_scope.cancel()

    async def _carry(self, near: anyio.abc.ByteStream) -> None:
        self.open += 1
        try:
            try:
                far = await _open_toward(self.peer, self.pane_id, self.host, self.port)
            except (CommandException, *_ENDED) as error:
                logger.info("Could not reach %s:%d at %s: %s", self.host, self.port, self.peer.address, error)
                await near.aclose()
                return
            await _carry(near, far)
        finally:
            self.open -= 1
            self.last = time.monotonic()
            if self._one_closed is not None:
                self._one_closed.set()


class Tunnels:
    "The ports this server listens on for loopback URLs of mirrored panes, by the port here."

    KEEP: ClassVar[dict[str, Keep]] = {
        # A listener ends with the server; a later open listens again.
        "pymux": Keep.REBUILT,
        "listening": Keep.DROPPED,
    }

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux
        self.listening: dict[int, _Listening] = {}

    async def opened(self, program: RemoteProgram, url: str, idle: float) -> str:
        """
        `url` as this machine reaches it: on a port here that leads to
        the machine `program` runs on. The program's own port when it is
        free here, or one that already leads there.
        """
        found = loopback_of(url)
        assert found is not None
        host, port = found.host, found.port
        peer, pane_id = program.peer, program.pane_id
        for here, listening in self.listening.items():
            if listening.goes_to(peer, pane_id, port) and (found.movable or here == port):
                return url if here == port else with_port(url, here)
        try:
            listener = await anyio.create_tcp_listener(local_host=host, local_port=port)
        except OSError:
            if not found.movable:
                raise
            # Any free port, on one address: "localhost" names two, and
            # each would get a port of its own.
            listener = await anyio.create_tcp_listener(
                local_host="127.0.0.1" if host == "localhost" else host, local_port=0
            )
        here = listener.extra(anyio.abc.SocketAttribute.local_port)
        listening = self.listening[here] = _Listening(peer, pane_id, host, port)
        assert self.pymux.tasks is not None
        self.pymux.tasks.start_soon(self._serve, here, listening, listener, idle)
        return url if here == port else with_port(url, here)

    async def _serve(
        self, here: int, listening: _Listening, listener: anyio.abc.Listener[anyio.abc.SocketStream], idle: float
    ) -> None:
        try:
            await listening.serve(listener, idle)
        finally:
            del self.listening[here]
