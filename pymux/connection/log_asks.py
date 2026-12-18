"""
`show-log` on another machine: the call one end makes over a client's
session or a peer link's, and the answer the other end reads off its own
disk. Lillecarl/pyterm#936.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import msgspec
from tether.rpc import CallFailed

from .. import log
from ..pipes.base import BrokenPipeError
from ..pipes.calls import Method, decode, encode

if TYPE_CHECKING:
    from ..pipes.calls import Calling

__all__ = ["LOG_SECONDS", "answer_log", "ask_log"]

#: How long `show-log` waits for the far end.
LOG_SECONDS = 5.0


class LogAsked(msgspec.Struct, frozen=True):
    lines: int


class LogReported(msgspec.Struct, frozen=True):
    text: str = ""
    error: str | None = None


async def ask_log(far: Calling, lines: int) -> str:
    "The far end's last `lines` lines of log. Raises `LookupError` saying why there are none."
    with anyio.move_on_after(LOG_SECONDS):
        try:
            answer = decode(await far.call(Method.LOG, encode(LogAsked(lines))), LogReported)
        except BrokenPipeError:
            raise LookupError("it went before it answered") from None
        except CallFailed as failed:
            raise LookupError(failed.message) from None
        if answer.error is not None:
            raise LookupError(answer.error)
        return answer.text
    raise LookupError("no answer in %g seconds" % (LOG_SECONDS,))


async def answer_log(payload: bytes) -> bytes:
    "Answers `ask_log` with this machine's log, read in a worker thread."
    asked = decode(payload, LogAsked)
    try:
        return encode(LogReported(await anyio.to_thread.run_sync(log.tail, asked.lines)))
    except (OSError, ValueError) as error:
        return encode(LogReported(error="cannot read the log: %s" % (error,)))
