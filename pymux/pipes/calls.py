"""
The asks one end of a pymux session makes of the other, as `pywire.rpc`
calls: each call has a channel of its own, so its answer waits behind
no frame, and it needs no id of pymux's to find its asker.
Lillecarl/pyterm#1135.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

import anyio
import msgspec
from pywire.rpc import CallUnanswered
from pywire.session import SessionLost

from .base import BrokenPipeError

if TYPE_CHECKING:
    from pywire.rpc import Calls

__all__ = ["Caller", "Calling", "Method", "decode", "encode"]


class Method(StrEnum):
    "The name of each call, as the far end's `Calls` finds its handler."

    PLUGIN = "pymux.plugin"
    "A plugin's message to the plugin of the same name on a linked server."
    LOG = "pymux.log"
    "The last lines of the far machine's pymux log, for `show-log`."
    CLIPBOARD = "pymux.clipboard"
    "The owner of a pane asks the peer for its person's clipboard."
    LIST_FILES = "pymux.list-files"
    "The names in a directory on the person's machine, for completing `pymux receive`."


encode = msgspec.msgpack.Encoder().encode


def decode[T](payload: bytes, kind: type[T]) -> T:
    "`payload` as `kind`. A payload of another shape raises `msgspec.DecodeError`."
    return msgspec.msgpack.decode(payload, type=kind)


class Calling(Protocol):
    async def call(self, method: Method, payload: bytes) -> bytes:
        """
        The far handler's answer. `BrokenPipeError` when the connection
        went first, `pywire.rpc.CallFailed` when the far end failed it.
        """
        ...


class Caller:
    """
    The calls of one connection, over the `Calls` of its session. A
    session outlives its connection by its linger, so `gone` ends each
    call that still waits, as the connection's end ended an ask.
    """

    def __init__(self, calls: Calls | None) -> None:
        self.calls = calls
        self._waiting: set[anyio.CancelScope] = set()
        self._gone = calls is None

    async def call(self, method: Method, payload: bytes) -> bytes:
        if self._gone or self.calls is None:
            raise BrokenPipeError
        with anyio.CancelScope() as scope:
            self._waiting.add(scope)
            try:
                return await self.calls.call(method, payload)
            except SessionLost, CallUnanswered:
                raise BrokenPipeError from None
            finally:
                self._waiting.discard(scope)
        raise BrokenPipeError

    def gone(self) -> None:
        self._gone = True
        for scope in self._waiting:
            scope.cancel()
