"""
`pymux receive` for a person who attaches through a peer.

The owner runs the command and writes each file, as it does for a client
of its own. Only the peer reaches the person's client, so the owner opens
the request's connection to the peer (`UPLOAD_LABEL`), the peer opens one
to its client, and each packet travels back whole. The client decides
what it sends, as it always does: the peer only passes packets on, and a
close on either side passes through. Lillecarl/pyterm#949.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING

import anyio
from libpymux.protocol import Field, Packet
from libpymux.wire import encode_json

from ..connection.files import why_it_sends_no_file
from ..connection.uploads import LIST_SECONDS, Upload, ask_names, done_packet, send_files_packet
from ..pipes.base import BrokenPipeError

if TYPE_CHECKING:
    from ..core.main import Pymux
    from ..core.pane import Pane
    from ..pipes.base import PipeConnection

__all__ = ["LinkFiles", "PeerSender", "Relays"]

#: Why a request the owner asked through a peer ends early.
PEER_WENT = "the peer went before its client answered"


class LinkFiles:
    "The owner's side: what `pymux receive` waits on from one peer."

    def __init__(self, far: PipeConnection) -> None:
        #: The link's connection to the peer, beside which each request opens.
        self.far = far
        self.uploads: set[Upload] = set()

    def sender(self, pane: Pane) -> PeerSender:
        return PeerSender(self, pane)

    def gone(self) -> None:
        "The link ended: a `pymux receive` waiting on it would wait for ever."
        for upload in self.uploads:
            upload.end(PEER_WENT)
        self.uploads.clear()


class PeerSender:
    "What `pymux receive` in `pane` asks, when the person sits at a peer: `Files`, over the link."

    def __init__(self, files: LinkFiles, pane: Pane) -> None:
        self.files = files
        self.pane = pane

    async def ask_for(self, paths: list[str], pane: str) -> Upload:
        upload = Upload(paths)
        self.files.uploads.add(upload)
        try:
            await upload.open(self.files.far, send_files_packet(paths, pane_id=int(self.pane.pane_id)))
        except BaseException:
            self.stop_waiting(upload)
            raise
        return upload

    def stop_waiting(self, upload: Upload) -> None:
        self.files.uploads.discard(upload)
        upload.close()

    async def names_in(self, path: str) -> list[str]:
        # The peer waits `LIST_SECONDS` on its client, and the link adds a round trip.
        return await ask_names(self.files.far, path, 2 * LIST_SECONDS, int(self.pane.pane_id))


class Relays:
    "The peer's side: the requests its clients answer for the owner."

    def __init__(self, pymux: Pymux, pane_of: Callable[[int], Pane | None]) -> None:
        self.pymux = pymux
        #: The mirrored pane the owner names by its id.
        self.pane_of = pane_of
        #: The owner's connection of each request relayed now.
        self.held: set[PipeConnection] = set()

    async def relay(self, owner: PipeConnection) -> None:
        "One request of the owner's: ask the client of its pane, and pass each packet back until either side ends."
        self.held.add(owner)
        try:
            try:
                asked = await owner.read()
            except BrokenPipeError:
                return
            pane_id = asked.get(Field.PANE_ID)
            pane = self.pane_of(pane_id) if isinstance(pane_id, int) else None
            client = self.pymux.outward.download_client(pane) if pane is not None else None
            refused = "the pane is not mirrored here" if pane is None else why_it_sends_no_file(client)
            if refused is not None or pane is None or client is None:
                with suppress(BrokenPipeError):
                    await owner.write(encode_json(done_packet(refused)))
                return
            paths = asked.get(Field.PATHS)
            files = client.client.files
            upload = await files.ask_for(
                [str(path) for path in paths] if isinstance(paths, list) else [], "%%%d" % (pane.pane_id,)
            )
            try:
                await _pass_back(owner, upload)
            finally:
                files.stop_waiting(upload)
        finally:
            self.held.discard(owner)
            owner.close()

    async def names_in(self, pane: Pane | None, path: str) -> list[str]:
        "What the client of `pane` lists of `path`, for the owner's completion."
        client = self.pymux.outward.download_client(pane) if pane is not None else None
        if why_it_sends_no_file(client) is not None or client is None:
            return []
        return await client.client.files.names_in(path or "~")

    def gone(self) -> None:
        "The link to the owner ended: withdraw what the clients here were asked."
        for owner in list(self.held):
            owner.close()
        self.held.clear()


async def _pass_back(owner: PipeConnection, upload: Upload) -> None:
    "Each packet the client answers, to the owner, until its `upload-done`, or until either end closes."
    async with anyio.create_task_group() as tasks:

        async def until_withdrawn() -> None:
            # The owner sends nothing more: its close is the withdrawal.
            with suppress(BrokenPipeError):
                while True:
                    await owner.read()
            tasks.cancel_scope.cancel()

        tasks.start_soon(until_withdrawn)
        with suppress(BrokenPipeError):
            while upload.pipe is not None:
                packet = await upload.pipe.read()
                await owner.write(encode_json(packet))
                if packet.get(Field.CMD) == Packet.UPLOAD_DONE:
                    break
        tasks.cancel_scope.cancel()
