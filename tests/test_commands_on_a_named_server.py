"""
`--server` runs a command a server does on the linked server it names:
the job a list shows as `mac: 3` is `show-job --server mac 3`, and
`new-session --server mac` makes a session there and takes the client to
it. Lillecarl/pyterm#1100.
"""

from __future__ import annotations

from test_a_server_mirrors_a_server import the_probe_does_not_leave_this_machine, two_servers, until
from test_lists_through_a_peer import answered, linked

from pymux.commands import SERVER_DEST, parser_tree
from pymux.commands.completer import completes_from_the_server
from pymux.mirror.forward import _without_server
from pymux.query import SEEDS, ask

__all__ = ["the_probe_does_not_leave_this_machine", "two_servers"]

SEED = {name: sql for name, sql, _description in SEEDS}


async def test_a_job_run_there_is_read_there(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    ran = await answered(peer, client, "run-job --server %s -w echo from-the-owner" % (there.address,))
    assert "from-the-owner" in "\n".join(ran), ran
    assert [job.command for job in owner.jobs.listing()] == ["echo from-the-owner"]
    assert peer.jobs.listing() == []

    for name in (there.server, there.address):
        shown = "\n".join(await answered(peer, client, "show-job --server %s 1" % (name,)))
        assert "from-the-owner" in shown, shown


async def test_kill_job_ends_the_job_there(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    await answered(peer, client, "run-job --server %s sleep 60" % (there.address,))
    (job,) = owner.jobs.listing()
    assert await answered(peer, client, "kill-job --server %s 1" % (there.address,)) == ["job 1 stopping"]
    await until(lambda: job.is_done, "the owner's job ends")


async def test_a_server_nothing_links_to_is_refused(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    assert await answered(peer, client, "list-jobs --server nowhere") == []
    assert peer.message_log[-1].endswith("no linked server nowhere; linked: %s" % (there.address,))


def own_session(peer):
    (session,) = [session for session in peer.sessions if session.remote is None]
    return session


async def test_new_session_there_takes_the_client_to_it(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    await answered(peer, client, "new-session --server %s -s made" % (there.server,))
    assert owner.get_session("made") is not None
    assert client.session.remote is not None, client.session.name
    assert client.session.name == "%s/made" % (there.server,)


async def test_new_session_there_with_d_leaves_the_client_here(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    await answered(peer, client, "new-session --server %s -d -s made" % (there.address,))
    assert owner.get_session("made") is not None
    assert client.session is own_session(peer)


async def test_a_command_there_that_moves_nobody_leaves_the_client_here(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    await answered(peer, client, "list-sessions --server %s" % (there.address,))
    assert client.session is own_session(peer)


async def test_tab_offers_each_linked_server(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    answer = await ask(peer, SEED["complete-server"], {}, 0, 10)
    assert answer.rows == [(there.server, "%s, linked" % (there.address,))]
    (option,) = _server_options("new-session")
    assert completes_from_the_server("new-session", option)
    # What one client sees runs where the client is.
    assert _server_options("send-keys") == []


def _server_options(name):
    _parser, subparsers = parser_tree()
    return [action for action in subparsers.choices[name]._actions if action.dest == SERVER_DEST]


def test_only_the_option_goes():
    assert _without_server(["--server", "mac", "echo", "--server"]) == ["echo", "--server"]
    assert _without_server(["--tag", "x", "--server=mac", "1"]) == ["--tag", "x", "1"]
    assert _without_server(["1"]) == ["1"]
