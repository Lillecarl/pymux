"""
A client as prefix D lists it, on this server or on a server it links to.

A person attached to the owner of a mirrored session is that server's
client, so a list on a peer shows the clients of every linked server
beside its own, each row naming its server, and a detach runs there.
Lillecarl/pyterm#1100.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..commands.list_clients import attached, client_line, client_name
from ..mirror.rows import Unanswered, from_every_linked, rows_there, server_label
from ..query import AttachedClientView

if TYPE_CHECKING:
    from ..core.main import Pymux
    from ..mirror.peer import Peer
    from .client_state import ClientState

__all__ = ["ListedClient", "clients_here", "clients_there"]


@dataclass(frozen=True, slots=True)
class ListedClient:
    #: `''` for this server, or the address of a linked one.
    server: str
    #: What a person reads as the name of the server; `''` for this one.
    label: str
    #: What `detach-client -t` takes on its server.
    name: str
    #: `list-clients`'s line of it, on its server.
    line: str
    #: The client, when it is this server's.
    state: ClientState | None

    def shown(self) -> str:
        "Its line, after the server's name when it is another's."
        return "%s: %s" % (self.label, self.line) if self.server else self.line


def clients_here(pymux: Pymux) -> list[ListedClient]:
    return [
        ListedClient("", "", client_name(pymux, client), client_line(pymux, client), client)
        for client in attached(pymux)
    ]


async def _clients_by(peer: Peer) -> list[ListedClient]:
    label = server_label(peer)
    return [
        ListedClient(view.server, label, view.name, view.line, None)
        for view in await rows_there(peer, "attached_clients", AttachedClientView)
    ]


async def clients_there(pymux: Pymux) -> tuple[list[ListedClient], list[Unanswered]]:
    "The clients of every linked server, and the servers that did not answer."
    return await from_every_linked(pymux.peers.by_address.values(), _clients_by)
