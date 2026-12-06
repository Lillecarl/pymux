"""
`--server` runs a command about what a server holds on the linked server
it names: the job a list shows as `mac: 3` is `show-job --server mac 3`.
Lillecarl/pyterm#1100.
"""

from __future__ import annotations

from test_a_server_mirrors_a_server import the_probe_does_not_leave_this_machine, two_servers, until
from test_lists_through_a_peer import answered, linked

from pymux.mirror.forward import _without_server

__all__ = ["the_probe_does_not_leave_this_machine", "two_servers"]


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


def test_only_the_option_goes():
    assert _without_server(["--server", "mac", "echo", "--server"]) == ["echo", "--server"]
    assert _without_server(["--tag", "x", "--server=mac", "1"]) == ["--tag", "x", "1"]
    assert _without_server(["1"]) == ["1"]
