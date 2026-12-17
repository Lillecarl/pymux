"""
Files a pane asks for from the person's machine: `pymux receive`.
Lillecarl/pyterm#745, phase 2.

**The pymux client decides, not the server.** The server runs on the far
machine with whatever runs in its panes, so anything it drew or held
could be faked by a program there. The client asks the person on its own
terminal, holds any grant, and reads its allow-list from its own
configuration file: `pymux.client.uploads`. The server only asks, joins
the parts the client sends, and writes each file into the directory the
pane named, never over a file that is there.

**Each request is a connection of its own** (`UPLOAD_LABEL`), beside the
client's: the server's `send-files` first, then the client's `upload`
parts and one `upload-done`. The server closes it to withdraw the
request. A connection that ends with no `upload-done` means the client
went.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import msgspec
from libpymux.protocol import Field, Message, Packet
from libpymux.wire import encode_json
from tether.rpc import CallFailed

from ..files import ArrivingFiles, Whole, save
from ..pipes.base import BrokenPipeError
from ..pipes.calls import Method, decode, encode

if TYPE_CHECKING:
    from ..pipes.base import PipeConnection
    from ..pipes.calls import Calling

__all__ = [
    "LIST_SECONDS",
    "UPLOAD_LABEL",
    "WENT",
    "NamesAsked",
    "NamesListed",
    "Upload",
    "ask_names",
    "done_packet",
    "receive_into",
    "send_files_packet",
]

#: The label of the connection that carries one request.
UPLOAD_LABEL: Final = "pymux.upload"

#: Why nothing more arrives, when the client's connection ended first.
WENT: Final = "the client went before it answered"

#: How long a completion waits for the client's listing. A shell holds
#: the Tab until it ends.
LIST_SECONDS = 2.0

#: What `pymux receive` says for a path the client never answered.
NO_ANSWER = "the client sent nothing for it"


@dataclass(frozen=True, slots=True)
class _Arrived:
    asked: str
    whole: Whole


@dataclass(frozen=True, slots=True)
class _NotSent:
    asked: str
    why: str


@dataclass(frozen=True, slots=True)
class _Ended:
    why: str | None


type _Outcome = _Arrived | _NotSent | _Ended


class Upload:
    """
    One request, on its own connection to the client (`UPLOAD_LABEL`).
    `receive_into` reads it. It has no bound: a file is held whole until
    the command has written it.
    """

    def __init__(self, paths: list[str], pipe: PipeConnection | None = None) -> None:
        self.paths = paths
        #: None when the client could not be asked.
        self.pipe = pipe
        #: Why nothing more arrives, once something here ended it.
        self.gone: str | None = None

    async def open(self, far: PipeConnection, ask: Message) -> None:
        "Open the request's connection beside `far`, and send it `ask`, the `send-files` packet."
        try:
            self.pipe = await far.open_beside(UPLOAD_LABEL)
            await self.pipe.write(encode_json(ask))
        except BrokenPipeError:
            self.end(WENT)

    def end(self, why: str) -> None:
        "Nothing more arrives, for `why`: the client went."
        if self.gone is None:
            self.gone = why
        self.close()

    def close(self) -> None:
        "Withdraw the request: its question comes down, and a later answer sends nothing."
        if self.pipe is not None:
            self.pipe.close()

    async def outcomes(self) -> AsyncIterator[_Outcome]:
        "What arrives: `_Ended` comes last, after the client's `upload-done` or the end of the connection."
        parts = ArrivingFiles()
        while self.pipe is not None and self.gone is None:
            try:
                packet = await self.pipe.read()
            except BrokenPipeError:
                break
            error = packet.get(Field.ERROR)
            if packet.get(Field.CMD) == Packet.UPLOAD_DONE:
                yield _Ended(str(error) if error else None)
                return
            if packet.get(Field.CMD) != Packet.UPLOAD:
                continue
            asked = str(packet.get(Field.PATH) or "")
            if error:
                yield _NotSent(asked, str(error))
                continue
            arrived = parts.receive(packet)
            if isinstance(arrived, Whole):
                yield _Arrived(asked, arrived)
            elif arrived is not None:
                yield _NotSent(asked, arrived)
        yield _Ended(self.gone or WENT)


def send_files_packet(paths: list[str], pane: str | None = None, pane_id: int | None = None) -> Message:
    """
    The `send-files` packet that asks for `paths`, for `pymux receive` in
    `pane`, as the client names it, or in the mirrored pane `pane_id`, as
    an owner asks a peer.
    """
    packet: Message = {Field.CMD: Packet.SEND_FILES, Field.PATHS: paths}
    if pane is not None:
        packet[Field.PANE] = pane
    if pane_id is not None:
        packet[Field.PANE_ID] = pane_id
    return packet


def done_packet(error: str | None = None) -> Message:
    "The end of the answer to a request, with `error` when none of it is sent."
    packet: Message = {Field.CMD: Packet.UPLOAD_DONE}
    if error is not None:
        packet[Field.ERROR] = error
    return packet


class NamesAsked(msgspec.Struct, frozen=True):
    #: The directory on the person's machine, as the person typed it.
    path: str
    #: The mirrored pane that asks, when an owner asks a peer.
    pane_id: int | None = None


class NamesListed(msgspec.Struct, frozen=True):
    names: list[str] = []


async def ask_names(far: Calling, path: str, seconds: float, pane_id: int | None = None) -> list[str]:
    """
    The names the far end lets show in a directory on the person's
    machine, for completing `pymux receive`. Empty when it answers
    nothing within `seconds`, fails the call, or goes.
    """
    with anyio.move_on_after(seconds), suppress(BrokenPipeError, CallFailed):
        return decode(await far.call(Method.LIST_FILES, encode(NamesAsked(path, pane_id))), NamesListed).names
    return []


async def receive_into(upload: Upload, directory: Path, say: Callable[[str], None]) -> list[str]:
    """
    Write each file into `directory` as it arrives, and say where it
    went. Returns why each path that did not arrive did not.

    A path is answered once. A second answer for it, or one for a path
    nobody asked for, is dropped.
    """
    waiting: list[str] = list(upload.paths)
    failed: list[str] = []
    async for outcome in upload.outcomes():
        if isinstance(outcome, _Ended):
            if outcome.why is not None:
                failed.extend("%s: %s" % (asked, outcome.why) for asked in waiting)
                waiting = []
            continue
        if outcome.asked not in waiting:
            continue
        waiting.remove(outcome.asked)
        if isinstance(outcome, _NotSent):
            failed.append("%s: %s" % (outcome.asked, outcome.why))
            continue
        try:
            path = await anyio.to_thread.run_sync(save, directory, outcome.whole.name, outcome.whole.data)
        except OSError as error:
            failed.append("%s: %s" % (outcome.asked, error))
            continue
        say("Saved %s." % (path,))
    failed.extend("%s: %s" % (asked, NO_ANSWER) for asked in waiting)
    return failed
