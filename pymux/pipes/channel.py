"""
A connection over one ordered tether channel. Lillecarl/pyterm#1135.

Each `write` is one message, and its bytes are what a socket would carry:
the packet's own framing, and the zstd stream once one turned it. So the
packets are unchanged, and a session under them outlives the carrier.
"""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING, override

import anyio
from libpymux.protocol import LABEL, Message
from libpymux.wire import Compressor, PacketReader
from tether.session import SessionLost

from .base import BrokenPipeError, PipeConnection
from .calls import Caller
from .keyed import ChannelKeyed
from .lossy import LossyPipe

if TYPE_CHECKING:
    from tether.session import Channel, Session

    from .calls import Method

__all__ = ["COMPRESS_IN_A_THREAD", "LABEL", "LINGER_SECONDS", "TOO_SLOW_BYTES", "ChannelConnection"]

#: What may wait to be sent to one client before it is left behind.
#:
#: Past a megabyte the client is not reading slowly, it is not reading at
#: all -- suspended with ctrl+z, a laptop asleep -- and an animating pane
#: would pile up one parked write after another for as long as the
#: server runs. tmux leaves such a client behind too ("client is too
#: slow"): the person who comes back reads an ended attachment, and the
#: server goes on. Lillecarl/pyterm#420.
TOO_SLOW_BYTES = 1024 * 1024

#: A packet this big or bigger is compressed in a worker thread. zstd
#: lets go of the GIL while it works, and a window pane's raw frame of
#: 5.6 MB takes 5 to 9 ms at level 1. A smaller packet costs less on the
#: loop than the trip to a thread. Lillecarl/pyterm#634.
COMPRESS_IN_A_THREAD = 64 * 1024

#: How long a closed connection reads on, for the far end to read what
#: it was sent and close its side too.
LINGER_SECONDS = 2.0

#: What ends a channel for good, as a socket's errors do.
_GONE = (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError, SessionLost)


class ChannelConnection(PipeConnection):
    "One connection: a client, a link, or one command, on a channel of its own."

    can_compress = True

    def __init__(self, channel: Channel, caller: Caller | None = None) -> None:
        self.channel = channel
        #: The calls this connection makes over its session; none for a
        #: channel whose session answers no calls here.
        self.caller = caller if caller is not None else Caller(None)
        self._reader = PacketReader()
        self._ready: deque[Message] = deque()
        self._closed = False
        #: Bytes given to `write` that the channel's outbox has not taken yet,
        #: and set while there are none.
        self._waiting = 0
        self._nothing_waits = anyio.Event()
        self._nothing_waits.set()
        #: One write at a time, so the zstd stream holds the packets in
        #: the order they go out.
        self._turn = anyio.Lock()
        self._compressor: Compressor | None = None
        self.bytes_out = 0
        self.bytes_in = 0

    @property
    @override
    def session(self) -> Session:
        return self.channel.session

    @property
    @override
    def outstanding(self) -> int:
        return self._waiting + self.channel.unwritten

    @override
    async def writable(self) -> None:
        """
        Until every write so far is on a carrier, or the channel ended. A
        write still on its way (a thread compresses it, or it waits its
        turn) is waited for here: the channel alone reads written out then.
        """
        while not self._closed:
            if self._waiting:
                await self._nothing_waits.wait()
                continue
            try:
                await self.channel.writable()
            except _GONE:
                return
            if not self._waiting:
                return

    @override
    async def open_beside(self, label: str) -> ChannelConnection:
        "A channel of the same session: the peer takes it from the session's `accept`."
        if self._closed:
            raise BrokenPipeError
        try:
            return ChannelConnection(await self.channel.session.open(label))
        except _GONE:
            raise BrokenPipeError from None

    @override
    async def open_keyed_beside(self, label: str) -> ChannelKeyed:
        "A keyed channel of the same session: the peer takes it from the session's `accept`."
        if self._closed:
            raise BrokenPipeError
        try:
            return ChannelKeyed(await self.channel.session.open_keyed(label))
        except _GONE:
            raise BrokenPipeError from None

    @override
    async def open_lossy_beside(self, label: str, outbox: int) -> LossyPipe:
        "A lossy channel of the same session: the peer takes it from the session's `accept`."
        if self._closed:
            raise BrokenPipeError
        try:
            return LossyPipe(await self.channel.session.open_lossy(label, outbox))
        except _GONE:
            raise BrokenPipeError from None

    @override
    async def call(self, method: Method, payload: bytes) -> bytes:
        return await self.caller.call(method, payload)

    @override
    async def read(self) -> Message:
        while not self._ready:
            if self._closed:
                raise BrokenPipeError
            try:
                data = await self.channel.receive()
            except _GONE:
                raise BrokenPipeError from None
            self.bytes_in += len(data)
            self._ready.extend(self._reader.feed(data))
        return self._ready.popleft()

    @override
    async def write(self, frame: bytes, compress_after: bool = False, for_time: bool = False) -> None:
        """
        Send the next encoded packet. A send waits for room in the
        outbox, and past `TOO_SLOW_BYTES` the client is left behind, as
        on a socket. Lillecarl/pyterm#420.
        """
        if self._closed or self.outstanding > TOO_SLOW_BYTES:
            raise BrokenPipeError
        self._waiting += len(frame)
        if self._nothing_waits.is_set():
            self._nothing_waits = anyio.Event()
        try:
            async with self._turn:
                wire = await self._compressed(frame) if self._compressor is not None else frame
                try:
                    await self.channel.send(wire)
                except _GONE:
                    raise BrokenPipeError from None
                self.bytes_out += len(wire)
                if for_time:
                    self.bytes_out_for_time += len(wire)
                if compress_after:
                    self._compressor = Compressor()
        finally:
            self._waiting -= len(frame)
            if not self._waiting:
                self._nothing_waits.set()

    async def _compressed(self, data: bytes) -> bytes:
        assert self._compressor is not None
        if len(data) < COMPRESS_IN_A_THREAD:
            return self._compressor.compress(data)
        return await anyio.to_thread.run_sync(self._compressor.compress, data)

    @override
    def close(self) -> None:
        "End this side. What was sent still arrives, and the peer reads the end after it."
        if self._closed:
            return
        self._closed = True
        self._nothing_waits.set()
        self.caller.gone()
        self.channel.close()

    @override
    async def linger(self) -> None:
        "Close, and wait for the peer to end its side too, for at most `LINGER_SECONDS`."
        self.close()
        with anyio.move_on_after(LINGER_SECONDS):
            while True:
                try:
                    await self.channel.receive()
                except _GONE:
                    return
