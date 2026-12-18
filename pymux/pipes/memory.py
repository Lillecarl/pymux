"""
A pipe connection that carries packets in memory.

The server and a client exchange packets over a unix socket. Nothing in
that exchange needs an operating system: the packets are encoded frames
(`libpymux.wire`), and one end writes what the other end reads. This module gives the same pair of
ends, joined by two queues instead of a socket.

With it, a server and a client run in one process. That is what
`pymux integrated` does. The point is not speed. A client that connects
to a socket reaches whatever server holds that socket, which can be an
older build; a client that reads a queue reaches the server in its own
process, and nothing else.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, override

import anyio
from libpymux.protocol import Message
from libpymux.wire import PacketReader
from tether.rpc import CallFailed, NoSuchMethod

from .base import BrokenPipeError, PipeConnection
from .keyed import MemoryKeyed, keyed_in_memory

if TYPE_CHECKING:
    from tether.rpc import Handler

    from .calls import Method

__all__ = [
    "MemoryConnection",
    "connect_in_memory",
]


class MemoryConnection(PipeConnection):
    """
    One end of an in-memory connection.

    An end reads its own stream and writes the stream of its peer. Both
    streams are unbounded, so a write never waits and the packets arrive
    in the order they were written.

    **A stream closes and a queue does not**, which is the whole reason
    this is a memory object stream: the end that goes away closes the
    stream of its peer, and the peer's next read says so rather than
    waiting for a packet that a sentinel value has to stand in for.
    Lillecarl/pyterm#89.
    """

    def __init__(self) -> None:
        self._send, self._incoming = anyio.create_memory_object_stream(max_buffer_size=float("inf"))
        self._peer: MemoryConnection | None = None
        self._closed = False
        self._reader = PacketReader()
        self._ready: list[Message] = []
        #: The bytes the client on this end holds for its terminal, which
        #: has not taken them yet. `MemoryClient` sets it.
        #: Lillecarl/pyterm#587.
        self.held_for_terminal: Callable[[], int] = lambda: 0
        self.bytes_out = 0
        self.bytes_in = 0
        #: Set, and let go, when the peer's terminal took all it held.
        self._emptied: anyio.Event | None = None
        #: The calls this end answers for its peer (`pipes.calls`).
        self.answers: Mapping[str, Handler] = {}
        #: The calls this end waits on, which a close ends.
        self._calling: set[anyio.CancelScope] = set()
        #: The connections the peer opened beside this one, with their labels.
        self._beside_send, self._beside = anyio.create_memory_object_stream[tuple[str, MemoryConnection | MemoryKeyed]](
            max_buffer_size=float("inf")
        )

    def _join(self, peer: MemoryConnection) -> None:
        self._peer = peer
        peer._peer = self

    @override
    async def read(self) -> Message:
        """
        Take the next packet. Raise `BrokenPipeError` at the end.
        """
        while not self._ready:
            if self._closed:
                raise BrokenPipeError
            try:
                frame = await self._incoming.receive()
            except anyio.EndOfStream, anyio.ClosedResourceError:
                self._closed = True
                raise BrokenPipeError
            self.bytes_in += len(frame)
            self._ready.extend(self._reader.feed(frame))
        return self._ready.pop(0)

    def write_nowait(self, frame: bytes) -> None:
        """
        Give the next encoded packet to the peer, without waiting.

        The queue of the peer has no limit, so a write never waits.
        The client side uses this: it writes from the keyboard reader
        and from the signal handler, which are not coroutines.

        The frame is the one the socket route sends, so that the other
        end reads the same bytes on both routes.
        """
        if self._closed or self._peer is None or self._peer._closed:
            raise BrokenPipeError

        try:
            self._peer._send.send_nowait(frame)
        except anyio.BrokenResourceError, anyio.ClosedResourceError:
            raise BrokenPipeError
        self.bytes_out += len(frame)

    holds_frames_while_behind = True

    @property
    @override
    def outstanding(self) -> int:
        """
        What the peer's terminal has not taken yet. The queue between
        the two ends takes everything at once; the terminal is where
        the bytes wait.
        """
        return self._peer.held_for_terminal() if self._peer is not None else 0

    @override
    async def writable(self) -> None:
        while self.outstanding and not self._closed:
            if self._emptied is None:
                self._emptied = anyio.Event()
            await self._emptied.wait()

    @override
    async def open_beside(self, label: str) -> MemoryConnection:
        "A new pair of ends: the peer takes the far one from `accept_beside`."
        if self._closed or self._peer is None or self._peer._closed:
            raise BrokenPipeError
        near, far = connect_in_memory()
        self._hand_beside(label, far)
        return near

    @override
    async def open_keyed_beside(self, label: str) -> MemoryKeyed:
        "A new keyed pipe: the peer takes the far end from `accept_beside`."
        if self._closed or self._peer is None or self._peer._closed:
            raise BrokenPipeError
        near, far = keyed_in_memory()
        self._hand_beside(label, far)
        return near

    def _hand_beside(self, label: str, far: MemoryConnection | MemoryKeyed) -> None:
        if self._peer is None:
            raise BrokenPipeError
        try:
            self._peer._beside_send.send_nowait((label, far))
        except anyio.BrokenResourceError, anyio.ClosedResourceError:
            raise BrokenPipeError from None

    async def accept_beside(self) -> tuple[str, MemoryConnection | MemoryKeyed]:
        "The next connection the peer opened beside this one, and its label. BrokenPipeError once either end closed."
        try:
            return await self._beside.receive()
        except anyio.EndOfStream, anyio.ClosedResourceError:
            raise BrokenPipeError from None

    @override
    async def call(self, method: Method, payload: bytes) -> bytes:
        """
        The peer's handler, run in this task, as `tether.rpc` runs it
        there: what it raises fails the call with `CallFailed`.
        """
        if self._closed or self._peer is None or self._peer._closed:
            raise BrokenPipeError
        handler = self._peer.answers.get(method)
        if handler is None:
            raise NoSuchMethod(method, "no handler for %r" % (method,))
        with anyio.CancelScope() as calling:
            self._calling.add(calling)
            self._peer._calling.add(calling)
            try:
                return await handler(payload)
            except Exception as error:
                raise CallFailed(method, repr(error)) from error
            finally:
                self._calling.discard(calling)
                self._peer._calling.discard(calling)
        raise BrokenPipeError

    def terminal_took_all(self) -> None:
        "The client on this end has nothing left for its terminal: wake the peer's `writable`."
        if self._peer is not None:
            self._peer._wake_writable()

    def _wake_writable(self) -> None:
        if self._emptied is not None:
            self._emptied.set()
            self._emptied = None

    @override
    async def write(self, frame: bytes, compress_after: bool = False, for_time: bool = False) -> None:
        """
        Give the next encoded packet to the peer. Nothing here crosses a
        network, so nothing is compressed (`can_compress`).
        """
        self.write_nowait(frame)
        if for_time:
            self.bytes_out_for_time += len(frame)

    @override
    def close(self) -> None:
        """
        Close this end. Tell the peer, so that a read of it ends.

        The packets already written stay readable: closing the sending
        end of a stream leaves what is in it, and the reader sees the
        end of the stream after the last one.
        """
        if self._closed:
            return
        self._closed = True
        for calling in list(self._calling):
            calling.cancel()
        self._send.close()
        self._beside_send.close()
        self._wake_writable()
        if self._peer is not None:
            self._peer._send.close()
            self._peer._beside_send.close()
            self._peer._wake_writable()


def connect_in_memory() -> tuple[MemoryConnection, MemoryConnection]:
    """
    Return the two ends of one connection: (server_end, client_end).

    Give the first to a `ServerConnection` and the second to a client.
    """
    server_end = MemoryConnection()
    client_end = MemoryConnection()
    server_end._join(client_end)
    return server_end, client_end
