"""
The rows of a table another server holds, asked for over the link to it.

**A linked server answers with its own rows only**, `WHERE server = ''`.
Its table holds the rows of the servers it links to as well, and a
server that links back would otherwise ask in a circle. Lillecarl/pyterm#1100.

The question is the `sql` command a client asks with, on a stream beside
the link (`Peer.run_command`), so an owner answers it with no packet of
its own. It goes as this server's question, not a person's: an owner
answers a person's command with a whole tree on every link, and a list
read once a second made an owner send its tree to every peer as often.
An owner too old to have a `server` column refuses it, and the refusal
is what the caller shows.
"""

from __future__ import annotations

import json
import shlex
from dataclasses import fields
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast

import anyio

from ..commands import CommandException

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from _typeshed import DataclassInstance

    from .peer import Peer

__all__ = ["LINKED_WITHIN", "Unanswered", "from_every_linked", "rows_there", "server_label"]

#: Seconds a linked server has to answer one question. A list shows
#: without the server that did not, and says so.
LINKED_WITHIN: Final = 5.0


class Unanswered(NamedTuple):
    "A linked server that left a list, and why."

    label: str
    why: str


def server_label(peer: Peer) -> str:
    "What a person reads as the name of a linked server."
    return peer.server or peer.address


async def from_every_linked[T](
    peers: Iterable[Peer], ask: Callable[[Peer], Awaitable[list[T]]]
) -> tuple[list[T], list[Unanswered]]:
    "What `ask` gives of every linked server at once, and the servers that did not answer."
    found: list[T] = []
    unanswered: list[Unanswered] = []

    async def one(peer: Peer) -> None:
        try:
            found.extend(await ask(peer))
        except CommandException as error:
            unanswered.append(Unanswered(server_label(peer), error.message))

    async with anyio.create_task_group() as tasks:
        for peer in peers:
            tasks.start_soon(one, peer)
    return found, sorted(unanswered)


async def rows_there[T: DataclassInstance](peer: Peer, table: str, kind: type[T]) -> list[T]:
    """
    Every row of `table` on the server at the other end of `peer`, as
    `kind`, with `server` set to its address. Raises `CommandException`
    with the reason when the server does not answer.
    """
    if not (peer.connected and peer.accepted):
        raise CommandException("the link is down")
    words = ["sql", "--json", "-n", "0", "SELECT * FROM %s WHERE server = ''" % (table,)]
    try:
        with anyio.fail_after(LINKED_WITHIN):
            result = await peer.run_command(shlex.join(words), None, {}, for_a_person=False)
    except TimeoutError:
        raise CommandException("no answer within %g seconds" % (LINKED_WITHIN,)) from None
    except (OSError, anyio.BrokenResourceError) as error:
        raise CommandException(str(error) or type(error).__name__) from None
    if result.exit_code != 0:
        raise CommandException(result.stderr.strip() or "sql failed with %d" % (result.exit_code,))
    names = [field.name for field in fields(kind) if field.name != "server"]
    rows: list[dict[str, Any]] = json.loads(result.stdout)["rows"]  # JSON objects, one per row
    # A dataclass whose fields are the table's columns, `server` among them.
    make = cast("Callable[..., T]", kind)
    return [make(server=peer.address, **{name: row[name] for name in names}) for row in rows]
