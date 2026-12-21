from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from libpymux.protocol import Message

if TYPE_CHECKING:
    from tether.session import Session

    from .calls import Method
    from .keyed import KeyedPipe
    from .lossy import LossyPipe

__all__ = [
    "BrokenPipeError",
    "PipeConnection",
]


class PipeConnection(ABC):
    "One connection between a server and a client: a unix socket, or queues in one process."

    #: The bytes this end sent and the bytes it took in, as the wire
    #: carried them: after zstd, so a client over ssh counts what the
    #: network moved. Lillecarl/pyterm#679.
    bytes_out: int
    bytes_in: int
    #: The part of `bytes_out` that frames only time asked for carried:
    #: the clock and the meters. A meter of the client's rate leaves it
    #: out, or it counts its own redraw. Lillecarl/pyterm#996.
    bytes_out_for_time = 0

    @abstractmethod
    async def read(self) -> Message:
        """
        Read the next packet, decoded: JSON or msgpack, as the peer turned
        to (`libpymux.wire`).

        This can raise BrokenPipeError.
        """

    #: Whether `write` can turn its stream to zstd (`compress_after`).
    can_compress = False

    @property
    def session(self) -> Session | None:
        "The tether session this connection is a channel of; None for one that is not."
        return None

    @abstractmethod
    async def write(self, frame: bytes, compress_after: bool = False, for_time: bool = False) -> None:
        """
        Write one encoded packet, its framing included
        (`libpymux.wire.encode_json` or `encode_msgpack`). With
        `compress_after`, every write after this one goes into one zstd
        stream, in the order the writes go out. A `for_time` write
        counts in `bytes_out_for_time` too.

        This can raise BrokenPipeError.
        """

    @abstractmethod
    def close(self):
        """
        Close connection.
        """

    async def linger(self) -> None:
        "Close, and let the far end read what it was sent before it goes: the last thing a connection does."
        self.close()

    @property
    def outstanding(self) -> int:
        "Bytes given to `write` that the other end has not taken yet."
        return 0

    #: Whether `outstanding` is the client's terminal falling behind,
    #: so frames wait for it rather than pile up. A socket bounds its
    #: own instead, and leaves a client behind past `TOO_SLOW_BYTES`.
    #: Lillecarl/pyterm#587.
    holds_frames_while_behind = False

    async def writable(self) -> None:
        "Wait until `outstanding` is zero."

    async def open_beside(self, label: str) -> PipeConnection:
        """
        Another connection to the same peer, ordered on its own, so what
        it carries waits for nothing on this one. BrokenPipeError when
        this route has none, or the connection is gone.
        """
        raise BrokenPipeError

    async def open_keyed_beside(self, label: str) -> KeyedPipe:
        "A keyed pipe to the same peer (`pipes.keyed`). BrokenPipeError as `open_beside`."
        raise BrokenPipeError

    async def open_lossy_beside(self, label: str, outbox: int) -> LossyPipe:
        "A lossy pipe to the same peer that holds `outbox` bytes (`pipes.lossy`). BrokenPipeError as `open_beside`."
        raise BrokenPipeError

    async def call(self, method: Method, payload: bytes) -> bytes:
        "The peer's answer to a call (`pipes.calls`). BrokenPipeError as `open_beside`."
        raise BrokenPipeError


class BrokenPipeError(Exception):
    "Raised when trying to write to or read from a broken pipe."
