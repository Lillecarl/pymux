"""
The files a client sends from the person's machine for `pymux receive`,
the directories it lists for completing one, and where it saved a
pane's download. Only the client can reach that machine, so the server
asks and waits. Lillecarl/pyterm#745, Lillecarl/pyterm#747.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from libpymux.protocol import Field, Message
from pyte.keep import Keep

from ..enums import FileTransfer
from .uploads import LIST_SECONDS, WENT, Upload, ask_names, send_files_packet

if TYPE_CHECKING:
    from .client import ClientRole
    from .client_state import ClientState

__all__ = ["Files", "why_it_sends_no_file"]


def why_it_sends_no_file(client: ClientState | None) -> str | None:
    "Why `client` cannot send a file for `pymux receive`, or None when it can."
    if client is None:
        return "Nobody is attached to the session of this pane, so nobody can send a file."
    if client.options.file_transfer is FileTransfer.PASSTHROUGH:
        return "file-transfer is passthrough, and only the pymux client sends a file."
    if not client.client.sends_files:
        return "This pymux client is too old to send a file; start a new one."
    return None


class Files:
    """
    What one client is asked for of the files on its machine, and what it answers.
    """

    KEEP: ClassVar[dict[str, Keep]] = {
        "client": Keep.REBUILT,
        # A `pymux receive` that waits ends when the client goes.
        "uploads": Keep.DROPPED,
    }

    def __init__(self, client: ClientRole) -> None:
        self.client = client

        #: The requests open on this client: a command here waits on
        #: each, or a peer relays it (`mirror.files.Relays`).
        self.uploads: set[Upload] = set()

    def saved(self, packet: Message) -> None:
        # Where the client saved a pane's download, or why it did not.
        # Only the client knows the path. Lillecarl/pyterm#745.
        if self.client.state is not None:
            self.client.state.message = str(packet.get(Field.MESSAGE) or "")
            self.client.state.app.invalidate()

    async def ask_for(self, paths: list[str], pane: str) -> Upload:
        """
        Ask this client for files on the person's machine, for
        `pymux receive` in `pane`, on a connection of the request's own:
        only this client reads it. The caller ends the request with
        `stop_waiting`. Lillecarl/pyterm#745.
        """
        upload = Upload(paths)
        if self.client.connection.closed:
            upload.end(WENT)
            return upload
        self.uploads.add(upload)
        try:
            await upload.open(self.client.connection.pipe_connection, send_files_packet(paths, pane))
        except BaseException:
            self.stop_waiting(upload)
            raise
        return upload

    def stop_waiting(self, upload: Upload) -> None:
        """
        Forget a request whose `pymux receive` stopped waiting. Its
        connection closes, which withdraws it, or its question stays up
        and a later "y" sends a file nobody takes.
        """
        self.uploads.discard(upload)
        upload.close()

    async def names_in(self, path: str) -> list[str]:
        """
        The names the client lets show in a directory on the person's
        machine, for completing `pymux receive`. Empty when it answers
        nothing within `LIST_SECONDS`, or goes.
        """
        if self.client.connection.closed:
            return []
        return await ask_names(self.client.connection.pipe_connection, path, LIST_SECONDS)

    def client_went(self) -> None:
        "End every request: a `pymux receive` waiting for this client would wait for ever."
        for upload in self.uploads:
            upload.end(WENT)
        self.uploads.clear()
