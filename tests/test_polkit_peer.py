"""
A polkit request across a peer link: the person reaches the owner's
panes through a server of their own, and answers in its box.
Lillecarl/pyterm#1094.
"""

from __future__ import annotations

import anyio
from fairclock import anyio as fair_anyio
from libpymux.protocol import Packet
from prompt_toolkit.application.current import set_app
from test_a_server_mirrors_a_server import (  # noqa: F401 - fixtures, found by name
    shown_here,
    the_probe_does_not_leave_this_machine,
    two_servers,
)
from test_choose_window import press, type_bytes
from test_polkit import RIGHT, FakeHelper, until

from pymux.layout import auth_box
from pymux.mirror.traffic import Direction
from pymux.polkit.requests import Outcome


def a_request(owner, pane):
    "A request for the program in `pane`, held by a helper that wants `RIGHT`."
    helper = FakeHelper()
    owner.polkit.requests.open_conversation = helper
    owner.polkit.requests.me = "carl"
    details = {"polkit.subject-pid": str(pane.process.backend.pid)}
    return owner.polkit.begin("cookie-1", "org.example.do", "Do a thing", details, ["carl"]), helper


async def test_a_person_at_a_peer_answers_the_owners_request(two_servers, monkeypatch):
    "The box shows at the peer, on the mirror of the pane that asked, and the answer reaches the owner's helper."
    monkeypatch.setattr(auth_box, "GUARD_SECONDS", 0.0)
    owner, peer, client = two_servers
    there, here = await shown_here(owner, peer, client)
    # Nobody is attached to the owner: the peer's person is who answers.
    await until(lambda: bool(owner.polkit.links_that_may_answer()))
    assert owner.polkit.wanted()

    request, helper = a_request(owner, there)
    assert request.outcome is None
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(owner.polkit.requests.run, request)
        await until(lambda: (shown := peer.polkit.shown_to(client)) is not None and shown.asking is not None)
        shown = peer.polkit.shown_to(client)
        assert shown.pane_id == here.pane_id
        assert shown.action_id == "org.example.do"
        assert shown.server
        with set_app(client.app):
            client.sync_focus()
        type_bytes(client, RIGHT)
        press(client, "enter")
        with fair_anyio.fail_after(10):
            await request.done.wait()

    assert request.outcome is Outcome.AUTHORIZED
    assert helper.answers == [RIGHT]
    # The owner removes the request's key, and the box comes down at the peer.
    await until(lambda: not peer.polkit.remote)


async def test_escape_at_a_peer_refuses_the_owners_request(two_servers, monkeypatch):
    monkeypatch.setattr(auth_box, "GUARD_SECONDS", 0.0)
    owner, peer, client = two_servers
    there, _here = await shown_here(owner, peer, client)
    await until(lambda: bool(owner.polkit.links_that_may_answer()))

    request, helper = a_request(owner, there)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(owner.polkit.requests.run, request)
        await until(lambda: peer.polkit.shown_to(client) is not None)
        with set_app(client.app):
            client.sync_focus()
        press(client, "escape")
        with fair_anyio.fail_after(10):
            await request.done.wait()

    assert request.outcome is Outcome.DISMISSED
    assert helper.answers == []


async def test_two_servers_that_dial_each_other_settle_who_may_answer(two_servers):
    """
    Each side tells the other once, and the telling stops: an echo of
    `polkit-answerers` between two servers that dial each other ran at
    thousands of packets a second for as long as both links were up.
    """
    owner, peer, client = two_servers
    await shown_here(owner, peer, client)
    owner.handle_command("connect %s" % (peer.socket_name,))
    (back,) = owner.peers.by_address.values()
    await until(lambda: back.accepted)
    (there,) = peer.peers.by_address.values()

    def told() -> int:
        return sum(link.traffic.packets[Direction.SENT, Packet.POLKIT_ANSWERERS] for link in (back, there))

    with fair_anyio.move_on_after(0.5):
        await until(lambda: told() > 50)
    settled = told()
    await anyio.sleep(0.2)
    assert told() == settled
    assert settled <= 4


async def test_a_peer_with_nobody_to_answer_lets_the_owner_step_aside(two_servers):
    "A watcher at the peer answers nothing, so the owner is not the agent, and a request is refused at once."
    owner, peer, client = two_servers
    there, _here = await shown_here(owner, peer, client)
    await until(lambda: bool(owner.polkit.links_that_may_answer()))

    client.read_only = True
    peer.polkit.clients_changed()
    await until(lambda: not owner.polkit.links_that_may_answer())
    assert not owner.polkit.wanted()
    request, _helper = a_request(owner, there)
    assert request.outcome is Outcome.UNATTENDED
