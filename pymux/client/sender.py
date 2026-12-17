"""
A client's sends, made from sync code onto the channel of its connection.
Lillecarl/pyterm#1135.
"""

from __future__ import annotations

import contextlib
from collections import deque
from typing import TYPE_CHECKING

import anyio
from pywire.session import SessionLost

if TYPE_CHECKING:
    from libpymux.dialing import ChannelStream

__all__ = ["Sender"]


class Sender:
    """
    Sends at once while the outbox has room. A send that finds it full
    waits in order for `run`, and every send after it waits behind it, so
    the packets arrive in the order they were made.
    """

    def __init__(self) -> None:
        self.stream: ChannelStream | None = None
        self._pending: deque[bytes] = deque()
        self._added = anyio.Event()

    def send(self, frame: bytes) -> bool:
        "Send `frame`. False when no connection takes it: none is up, or it ended."
        stream = self.stream
        if stream is None:
            return False
        try:
            if not self._pending and stream.channel.send_nowait(frame):
                return True
        except SessionLost, anyio.ClosedResourceError:
            return False
        self._pending.append(frame)
        self._added.set()
        return True

    def open(self, stream: ChannelStream) -> None:
        "Send on `stream` from now on. `run` sends what finds its outbox full."
        self.stream = stream
        self._pending.clear()

    async def run(self) -> None:
        "Send what waits, as room comes, until this task ends or the stream does."
        stream = self.stream
        if stream is None:
            return
        try:
            with contextlib.suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
                while True:
                    while self._pending:
                        await stream.send(self._pending[0])
                        self._pending.popleft()
                    await self._added.wait()
                    self._added = anyio.Event()
        finally:
            self.stream = None
            self._pending.clear()
