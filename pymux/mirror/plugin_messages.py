"""
Plugin messages across a peer link: a plugin asks the plugin of the same
name on a linked server, and reads its answer. pymux carries the message
and never reads it. Lillecarl/pyterm#988.

**No command sends one.** Only a plugin inside the server process can,
so no other process on the machine reaches the far plugin through
pymux. A message goes one hop: a server never passes one on.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio
import msgspec
from libpymux.protocol import Capability
from tether.rpc import CallFailed

from ..log import logger
from ..pipes.base import BrokenPipeError
from ..pipes.calls import Method, decode, encode

if TYPE_CHECKING:
    from tether.rpc import Handler

    from ..core.main import Pymux
    from ..pipes.calls import Calling

__all__ = ["PeerMessage", "PeerUnanswered", "ask_plugin", "plugin_answer", "plugin_answerer", "reachable"]


class PeerUnanswered(LookupError):
    "A plugin message got no answer, and this says why."


@dataclass(frozen=True, slots=True)
class PeerMessage:
    "One message from the plugin of the same name on a linked server."

    #: The server that asked, by the name `Host.ask_peer` takes.
    peer: str
    #: Whether this server dialled the asker. Then `peer` is the address
    #: this side chose. Otherwise it is the host the asker names itself.
    dialled: bool
    # JSON as the far plugin sent it: pymux gives it no shape.
    data: object


class PluginAsked(msgspec.Struct, frozen=True):
    plugin: str
    # JSON as the asking plugin sent it: pymux gives it no shape.
    data: Any


class PluginAnswered(msgspec.Struct, frozen=True):
    # JSON as the far plugin answered: pymux gives it no shape.
    data: Any = None
    error: str | None = None


async def ask_plugin(far: Calling, plugin: str, data: object, timeout: float) -> object:
    "What the far plugin `plugin` answers to `data`. Raises `PeerUnanswered` saying why there is no answer."
    with anyio.move_on_after(timeout):
        try:
            answer = decode(await far.call(Method.PLUGIN, encode(PluginAsked(plugin, data))), PluginAnswered)
        except BrokenPipeError:
            raise PeerUnanswered("the link went before it answered") from None
        except CallFailed as failed:
            raise PeerUnanswered(failed.message) from None
        if answer.error is not None:
            raise PeerUnanswered(answer.error)
        return answer.data
    raise PeerUnanswered("no answer in %g seconds" % (timeout,))


def plugin_answerer(pymux: Pymux, peer: Callable[[], str | None], dialled: bool) -> Handler:
    "Answers a far plugin's message. `peer` names the server that asked, or None when no link asks."

    async def answer(payload: bytes) -> bytes:
        asked = decode(payload, PluginAsked)
        name = peer()
        if name is None:
            return encode(PluginAnswered(error="no peer link asks on this session"))
        return encode(await plugin_answer(pymux, asked, name, dialled))

    return answer


async def plugin_answer(pymux: Pymux, asked: PluginAsked, peer: str, dialled: bool) -> PluginAnswered:
    "The answer to a plugin message from `peer`: the plugin's answer, or why there is none."
    try:
        return PluginAnswered(await pymux.plugins.peer_message(asked.plugin, PeerMessage(peer, dialled, asked.data)))
    except PeerUnanswered as why:
        return PluginAnswered(error=str(why))
    except Exception as error:
        # The message may carry a secret, so the log names only the failure.
        logger.warning("pymux: the plugin %s failed a message from %s: %s", asked.plugin, peer, type(error).__name__)
        return PluginAnswered(error="the plugin %s failed: %s: %s" % (asked.plugin, type(error).__name__, error))


def reachable(pymux: Pymux) -> list[tuple[str, Calling]]:
    """
    Each linked server a plugin message reaches, by name: first each
    server that dialled in, by its host, the one a person used last
    first; then each address this server dialled.
    """
    links = sorted(pymux.peer_links(), key=lambda link: link.last_used, reverse=True)
    found: list[tuple[str, Calling]] = [
        (link.host, link.connection.pipe_connection)
        for link in links
        if link.host and link.can(Capability.PLUGIN_MESSAGES)
    ]
    found += [
        (peer.address, peer.caller)
        for peer in pymux.peers.by_address.values()
        if peer.connected and peer.accepted and peer.can(Capability.PLUGIN_MESSAGES)
    ]
    return found
