"""
Packets on a pywire lossy channel, beside a `ChannelConnection`: the
newest arrive in order, and a send never waits. A full outbox lets its
oldest packet go, and a lost carrier takes what it held.

Each packet is one message on its own (`libpymux.wire.encode_value`),
because a zstd stream across messages breaks on the first one lost.
Lillecarl/pyterm#1135.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
from libpymux.protocol import Message
from libpymux.wire import decode_value, encode_value
from pywire.session import SessionLost

from .base import BrokenPipeError

if TYPE_CHECKING:
    from pywire.session import LossyChannel

__all__ = ["LossyPipe"]

#: What ends a channel for good.
_GONE = (anyio.EndOfStream, anyio.ClosedResourceError, anyio.BrokenResourceError, SessionLost)


class LossyPipe:
    "One end: it sends packets, and receives the packets the other end sent."

    def __init__(self, channel: LossyChannel) -> None:
        self.channel = channel
        self.bytes_out = 0
        self.bytes_in = 0

    @property
    def dropped(self) -> int:
        "Packets this end let go for want of room."
        return self.channel.dropped

    def send(self, packet: Message) -> None:
        "Send `packet`, without waiting. BrokenPipeError once the pipe is gone."
        value = encode_value(packet, compress=False)
        try:
            self.channel.send_nowait(value)
        except _GONE:
            raise BrokenPipeError from None
        self.bytes_out += len(value)

    async def receive(self) -> Message:
        "The next packet. BrokenPipeError at the end."
        try:
            value = await self.channel.receive()
        except _GONE:
            raise BrokenPipeError from None
        self.bytes_in += len(value)
        return decode_value(value)

    def close(self) -> None:
        "End this side."
        self.channel.close()
