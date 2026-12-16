"""
`disconnect` ends a link `connect` made and takes its sessions away.
Without it a dead address dialled forever, an upgrade included.
"""

from __future__ import annotations

import pytest
from test_a_server_mirrors_a_server import (  # noqa: F401 - fixtures, found by name
    shown_here,
    the_probe_does_not_leave_this_machine,
    two_servers,
    until,
)

from pymux.commands import CommandException


async def test_disconnect_ends_the_link_and_its_sessions(two_servers):
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    (link,) = peer.peers.by_address.values()

    peer.handle_command("disconnect %s" % (owner.socket_name,))

    assert not peer.peers.by_address
    assert not [session for session in peer.sessions if session.remote is not None]
    await until(lambda: not link.running, "the link stops")
    assert owner.sessions, "the programs there keep running"


async def test_disconnect_names_what_is_linked(two_servers):
    _owner, peer, _client = two_servers
    with pytest.raises(CommandException, match="no linked server"):
        peer.peers.drop("ssh://nowhere")
