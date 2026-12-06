from __future__ import annotations

import argparse
from collections.abc import Awaitable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from libpymux.protocol import Field, Message, Packet

from pymux.commands import CommandException, CommandParser, CommandScope, add_command
from pymux.commands.forward_port import answered, mirrored_from, peer_named
from pymux.core.forwarding import BadForward, Direction, parse_listen


def unforward_port(pymux: Pymux, args: argparse.Namespace) -> Awaitable[None] | None:
    """
    Stop forwarding a port.

    The listening end names it, because that is what two forwards
    cannot share: `unforward-port -L 8080`. The destination is not part
    of the name.

    The client stops wanting it as well as closing it, so a later
    reconnect does not bring it back. Lillecarl/pyterm#438.
    """
    given = [spec for spec in (args.local, args.remote, args.socks) if spec]
    if len(given) > 1:
        raise CommandException("Give one of -L, -R and -D.")
    if not given:
        raise CommandException("Give a forward to stop: -L, -R or -D [host:]port.")
    (spec,) = given

    # `-D` listens where `-L` does, and the listening end is the name.
    direction = Direction.REMOTE if args.remote else Direction.LOCAL

    try:
        listen_host, listen_port = parse_listen(spec)
    except BadForward as error:
        raise CommandException(str(error)) from None

    packet: Message = {
        Field.CMD: Packet.FORWARD,
        Field.REMOVE: True,
        Field.DIRECTION: str(direction),
        Field.LISTEN_HOST: listen_host,
        Field.LISTEN_PORT: listen_port,
    }
    peer = peer_named(pymux, args.peer) if args.peer is not None else mirrored_from(pymux)
    if peer is not None:
        return answered(pymux, peer.unforward(packet))
    # No question here, whatever `forward-mode` says. Taking a forward
    # away only ever removes something, so the reason to confirm one
    # does not apply. Lillecarl/pyterm#442.
    pymux.forward_requests.send(pymux.forward_requests.client(), packet)
    return None


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, unforward_port, scope=CommandScope.VIEW)
    parser.add_argument(
        "-L",
        dest="local",
        metavar="[host:]port",
        help="A forward that listens on this machine.",
    )
    parser.add_argument(
        "-R",
        dest="remote",
        metavar="[host:]port",
        help="A forward that listens on the server's machine.",
    )
    parser.add_argument(
        "-D",
        dest="socks",
        metavar="[host:]port",
        help="A SOCKS forward that listens on this machine.",
    )
    parser.add_argument(
        "-p",
        dest="peer",
        metavar="address",
        help="A forward this server makes through its link to that server, as `connect` named it.",
    )
