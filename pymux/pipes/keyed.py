"""
A connection that carries the newest value of each key, beside a
`PipeConnection`: a tether keyed channel, or its twin in memory.

A `put` never waits. A value the peer has not taken yet gives way to a
newer one of the same key, and the peer takes values in the order they
were put, a replaced one at the place of its replacement. So the peer
sees each key's newest value, and a slow peer no backlog of old ones.
Lillecarl/pyterm#1135.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, override

import anyio
from tether.session import SessionLost

from .base import BrokenPipeError

if TYPE_CHECKING:
    from tether.session import KeyedChannel

__all__ = ["ChannelKeyed", "KeyedPipe", "MemoryKeyed", "keyed_in_memory"]

#: What ends a channel for good.
_GONE = (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError, SessionLost)


class KeyedPipe(ABC):
    "One end: it puts values, and receives the values the other end put."

    bytes_out = 0
    bytes_in = 0

    @abstractmethod
    def put(self, key: str, value: bytes) -> None:
        "Give `key` the value `value`, without waiting. BrokenPipeError once the pipe is gone."

    @abstractmethod
    def remove(self, key: str) -> None:
        "Say `key` is gone: the peer receives it with the value None."

    @abstractmethod
    async def receive(self) -> tuple[str, bytes | None]:
        "The next key and its value, None for one removed. BrokenPipeError at the end."

    @abstractmethod
    def close(self) -> None:
        "End this side. What was put still arrives."


class ChannelKeyed(KeyedPipe):
    "A tether keyed channel."

    def __init__(self, channel: KeyedChannel) -> None:
        self.channel = channel
        self.bytes_out = 0
        self.bytes_in = 0

    @override
    def put(self, key: str, value: bytes) -> None:
        try:
            self.channel.put_nowait(key, value)
        except _GONE:
            raise BrokenPipeError from None
        self.bytes_out += len(key) + len(value)

    @override
    def remove(self, key: str) -> None:
        try:
            self.channel.remove_nowait(key)
        except _GONE:
            raise BrokenPipeError from None
        self.bytes_out += len(key)

    @override
    async def receive(self) -> tuple[str, bytes | None]:
        try:
            update = await self.channel.receive()
        except _GONE:
            raise BrokenPipeError from None
        self.bytes_in += len(update.key) + len(update.value or b"")
        return update.key, update.value

    @override
    def close(self) -> None:
        self.channel.close()


class MemoryKeyed(KeyedPipe):
    "One end of a keyed pipe in one process: what `MemoryConnection.open_keyed_beside` gives."

    def __init__(self) -> None:
        #: What the peer put that this end has not received, oldest first.
        self._values: dict[str, bytes | None] = {}
        self._changed = anyio.Event()
        self._closed = False
        self._peer: MemoryKeyed | None = None
        self.bytes_out = 0
        self.bytes_in = 0

    def _give(self, key: str, value: bytes | None) -> None:
        peer = self._peer
        if self._closed or peer is None or peer._closed:
            raise BrokenPipeError
        # A replaced value goes to the end, as a keyed channel numbers it anew.
        peer._values.pop(key, None)
        peer._values[key] = value
        peer._changed.set()
        self.bytes_out += len(key) + len(value or b"")

    @override
    def put(self, key: str, value: bytes) -> None:
        self._give(key, value)

    @override
    def remove(self, key: str) -> None:
        self._give(key, None)

    @override
    async def receive(self) -> tuple[str, bytes | None]:
        while not self._values:
            if self._closed or self._peer is None or self._peer._closed:
                raise BrokenPipeError
            await self._changed.wait()
            self._changed = anyio.Event()
        key = next(iter(self._values))
        value = self._values.pop(key)
        self.bytes_in += len(key) + len(value or b"")
        return key, value

    @override
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._changed.set()
        if self._peer is not None:
            self._peer._changed.set()


def keyed_in_memory() -> tuple[MemoryKeyed, MemoryKeyed]:
    "The two ends of one keyed pipe in memory."
    near, far = MemoryKeyed(), MemoryKeyed()
    near._peer, far._peer = far, near
    return near, far
