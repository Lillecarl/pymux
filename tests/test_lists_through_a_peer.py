"""
A list on a server that links to others lists what each of them holds,
and every row names the server it came from. Jobs belong to a server,
not to a session, so prefix J on a peer listed none of the owner's.
Lillecarl/pyterm#1099, Lillecarl/pyterm#1100.
"""

from __future__ import annotations

import contextlib
import io

import anyio
import pytest
from fairclock import anyio as fair_anyio
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from session import Client
from test_a_server_mirrors_a_server import (
    STAYS,
    run_as,
    shown_here,
    the_probe_does_not_leave_this_machine,
    two_servers,
    until,
)

from pymux.answer import Answer, current_answer
from pymux.chooser import LISTS_LINKED_SERVERS
from pymux.commands import CommandException, handle_command
from pymux.core.main import Pymux
from pymux.enums import Chooser
from pymux.mirror.traffic import Side, Traffic
from pymux.query import SEEDS, ask

__all__ = ["the_probe_does_not_leave_this_machine", "two_servers"]

SEED = {name: sql for name, sql, _description in SEEDS}

#: The kinds of chooser that list this server's rows alone. It only
#: shrinks: a kind leaves it when its rows come from every linked server.
STILL_THIS_SERVERS = {Chooser.BUFFER, Chooser.OPTIONS, Chooser.NOTIFICATIONS}


def test_every_chooser_kind_says_where_its_rows_come_from():
    "A new kind of chooser lists every linked server's rows, or joins the list above on purpose."
    assert set(Chooser) == {Chooser.WINDOW} | LISTS_LINKED_SERVERS | STILL_THIS_SERVERS
    assert not LISTS_LINKED_SERVERS & STILL_THIS_SERVERS


def listed(client) -> list[tuple[str, int, str]]:
    return [(row.server, row.id, row.command) for row in client.layout_manager.chooser.chooser_matches()]


async def linked(owner, peer, client, on_the_mirror: bool):
    "The peer linked to the owner, and the client on the mirrored session or back on its own."
    await shown_here(owner, peer, client)
    if not on_the_mirror:
        (own,) = [session for session in peer.sessions if session.remote is None]
        peer.attach_client_to(client, own)


@pytest.mark.parametrize("on_the_mirror", [True, False], ids=["on-the-mirror", "on-its-own-session"])
async def test_the_job_chooser_here_lists_the_jobs_there(two_servers, on_the_mirror):
    owner, peer, client = two_servers
    owner.jobs.submit("echo there", None)
    peer.jobs.submit("echo here", None)
    await linked(owner, peer, client, on_the_mirror)

    run_as(peer, client, "choose-job")
    assert client.chooser is Chooser.JOB
    # Both servers number their jobs from 1: the server tells the two apart.
    await until(
        lambda: sorted(listed(client)) == [("", 1, "echo here"), (owner.socket_name, 1, "echo there")],
        "the owner's job is listed beside this server's",
        seen=lambda: listed(client),
    )

    drawn = "".join(text for _style, text, *_ in client.layout_manager.chooser._choose_job_tokens())
    (there,) = peer.peers.by_address.values()
    assert "%s: 1 " % (there.server,) in drawn, drawn


async def test_enter_on_a_job_there_says_where_it_runs(two_servers):
    "Opening a job of another server is not built yet: the person is told what reads it, and nothing here opens."
    owner, peer, client = two_servers
    owner.jobs.submit("echo there", None)
    await linked(owner, peer, client, on_the_mirror=False)
    run_as(peer, client, "choose-job")
    await until(lambda: listed(client), "the owner's job is listed")

    with set_app(client.app):
        client.layout_manager.chooser.choose_pointed_job()
    (there,) = peer.peers.by_address.values()
    assert client.chooser is None
    assert client.message == "Job 1 runs on %s: show-job --server %s 1" % (there.server, there.server)


async def test_a_server_that_cannot_answer_says_so_in_the_chooser(two_servers, monkeypatch):
    owner, peer, client = two_servers
    peer.jobs.submit("echo here", None)
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    async def refuses(*_arguments, **_keywords):
        raise CommandException("no such column: server")

    monkeypatch.setattr(there, "run_command", refuses)
    run_as(peer, client, "choose-job")
    chooser = client.layout_manager.chooser

    def drawn() -> str:
        return "".join(text for _style, text, *_ in chooser._choose_job_tokens())

    await until(lambda: "no such column: server" in drawn(), "the chooser says why the owner is missing", seen=drawn)
    assert listed(client) == [("", 1, "echo here")]


async def answered(peer, client, line: str) -> list[str]:
    "What a command run as the client at the peer answers, line by line."
    reply = Answer()
    current_answer.set(reply)
    try:
        with set_app(client.app):
            pending = handle_command(peer, line)
        # A command that waits answers when it ends, into the answer of the caller.
        if pending is not None:
            await pending
    finally:
        current_answer.set(None)
    return "\n".join(reply.output).splitlines()


async def test_list_jobs_here_lists_the_jobs_there(two_servers):
    owner, peer, client = two_servers
    owner.jobs.submit("echo there", None, [("deploy", None)])
    owner.jobs.submit("echo elsewhere", None)
    peer.jobs.submit("echo here", None, [("deploy", None)])
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    lines = await answered(peer, client, "list-jobs --tag deploy")
    assert len(lines) == 2, lines
    assert lines[0].startswith("1 ") and lines[1].startswith("%s: 1 " % (there.server,)), lines
    assert lines[0].endswith("echo here [deploy]") and lines[1].endswith("echo there [deploy]"), lines


async def test_list_jobs_says_which_server_did_not_answer(two_servers, monkeypatch):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (there,) = peer.peers.by_address.values()

    async def refuses(*_arguments, **_keywords):
        raise CommandException("no such column: server")

    monkeypatch.setattr(there, "run_command", refuses)
    assert await answered(peer, client, "list-jobs") == ["%s: no such column: server" % (there.server,)]


async def test_sql_here_reads_the_jobs_there(two_servers):
    owner, peer, client = two_servers
    owner.jobs.submit("echo there", None)
    peer.jobs.submit("echo here", None)
    await linked(owner, peer, client, on_the_mirror=False)

    answer = await ask(peer, "SELECT server, id, command FROM jobs ORDER BY server", {}, 0, 10)
    assert answer.rows == [("", 1, "echo here"), (owner.socket_name, 1, "echo there")]

    mine = await ask(peer, "SELECT server, id FROM jobs WHERE server = ''", {}, 0, 10)
    assert mine.rows == [("", 1)]


async def test_link_traffic_reads_both_ends_of_the_link(two_servers):
    "Each end counts what it sent by kind, and a question here reads the other end's counts too."
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=True)

    async def counts() -> dict:
        answer = await ask(peer, "SELECT server, side, direction, kind, packets, bytes FROM link_traffic", {}, 0, 100)
        return {
            (server, side, direction, kind): (packets, size)
            for server, side, direction, kind, packets, size in answer.rows
        }

    # A send counts when the session takes it, before the other end read
    # it: a tree can be on its way. Lillecarl/pyterm#1135.
    with fair_anyio.fail_after(5):
        while True:
            rows = await counts()
            packets, size = rows[(owner.socket_name, "served", "sent", "tree")]
            if rows.get(("", "dialled", "received", "tree"), (0, None))[0] >= packets:
                break
            await anyio.sleep(0.01)
    assert packets >= 1 and size > 0, rows
    assert rows[("", "dialled", "sent", "watch")][1] > 0, rows

    queues = await ask(peer, "SELECT server, side, waiting, longest_wait FROM link_queues ORDER BY server", {}, 0, 10)
    assert [(server, side) for server, side, *_ in queues.rows] == [("", "dialled"), (owner.socket_name, "served")]


def test_a_queue_that_holds_a_packet_too_long_says_what_filled_it(caplog):
    traffic = Traffic("shitbox", Side.SERVED)
    traffic.queued("tree", 90_000)
    traffic.queued("mirror_key", 40)
    traffic.written(0.2, 0, None)
    assert "holds packets" not in caplog.text
    traffic.written(3.0, 7, None)
    assert "one waited 3.0 s, 7 wait behind it" in caplog.text
    assert "tree 90000 bytes" in caplog.text
    caplog.clear()
    traffic.written(3.0, 7, None)
    assert caplog.text == "", "said once per SAID_EVERY"


async def test_reading_the_jobs_there_owes_no_tree(two_servers):
    """
    A list read here is this server's question, not a person's: the
    owner sends no tree for it. Twenty-seven MCP servers reading jobs
    every thirty seconds made an owner send its whole tree to each of
    its peers about once a second, and a key waited behind them.
    """
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (link,) = owner.peer_links()
    owed: list[None] = []
    real = link.answer

    def answer() -> None:
        owed.append(None)
        real()

    link.answer = answer
    # The sizes the attach sent are answered first. Lillecarl/pyterm#875.
    await anyio.sleep(0.5)
    owed.clear()

    await ask(peer, "SELECT server, id FROM jobs", {}, 0, 10)
    assert owed == []

    await answered(peer, client, "list-jobs")
    assert owed == []


async def test_a_command_a_peer_forwards_owes_a_tree_to_that_peer_alone(two_servers, tmp_path):
    """
    Only the peer that ran a command holds a preview of it. A tree to
    every other link costs each of them a whole tree per keystroke of
    one person elsewhere. Lillecarl/pyterm#1104.
    """
    owner, peer, client = two_servers
    other = Pymux()
    other.options.test_mode = True
    async with other.running():
        await other.panes.create_window(STAYS)
        other.handle_command("connect %s" % (owner.socket_name,))
        (theirs,) = other.peers.by_address.values()
        await shown_here(owner, peer, client)
        there = owner.arrangement.get_active_window().active_pane
        await until(lambda: there.pane_id in theirs.tree.panes, "the other peer watches too")
        await until(lambda: len(owner.peer_links()) == 2, "the owner holds both links")

        owed: dict[int, int] = {}
        for link in owner.peer_links():
            owed[id(link)] = 0

            def answer(link=link, real=link.answer) -> None:
                owed[id(link)] += 1
                real()

            link.answer = answer
        # The sizes the attach sent are answered first. Lillecarl/pyterm#875.
        await anyio.sleep(0.5)
        owed = dict.fromkeys(owed, 0)

        forwarded = run_as(peer, client, "split-window -d")
        assert forwarded is not None, "the command goes to the owner"
        await forwarded
        assert sorted(owed.values()) == [0, 1], owed
        other.stop()


async def test_a_tag_there_joins_only_the_job_it_was_put_on(two_servers):
    "Both servers have a job 1; the tag of the owner's must not join this server's."
    owner, peer, client = two_servers
    owner.jobs.submit("echo there", None, [("deploy", None)])
    peer.jobs.submit("echo here", None)
    await linked(owner, peer, client, on_the_mirror=False)

    answer = await ask(peer, SEED["by_tag"], {"tag": "deploy"}, 0, 10)
    assert answer.rows == [(owner.socket_name, 1, "echo there")]


async def test_recent_caps_every_server_together(two_servers):
    owner, peer, client = two_servers
    owner.jobs.submit("echo there", None)
    peer.jobs.submit("echo here", None)
    await linked(owner, peer, client, on_the_mirror=False)

    answer = await ask(peer, SEED["recent"], {"n": "1"}, 0, 10)
    assert len(answer.rows) == 1


async def test_two_servers_linked_both_ways_list_each_job_once(two_servers):
    "The owner answers with its own rows only, or a link back would ask in a circle."
    owner, peer, client = two_servers
    owner.jobs.submit("echo there", None)
    peer.jobs.submit("echo here", None)
    await linked(owner, peer, client, on_the_mirror=False)
    owner.handle_command("connect %s" % (peer.socket_name,))
    (back,) = owner.peers.by_address.values()
    await until(lambda: back.accepted, "the owner links back")

    answer = await ask(peer, "SELECT server, command FROM jobs ORDER BY server", {}, 0, 10)
    assert answer.rows == [("", "echo here"), (owner.socket_name, "echo there")]
    answer = await ask(owner, "SELECT server, command FROM jobs ORDER BY server", {}, 0, 10)
    assert answer.rows == [("", "echo there"), (peer.socket_name, "echo here")]


@contextlib.contextmanager
def a_desk_at(owner):
    "A person's client attached to the owner itself, as a terminal ssh'd into it is."
    output = Vt100_Output(stdout=io.StringIO(), get_size=lambda: Size(rows=24, columns=80))
    with create_pipe_input() as pipe:
        yield owner.add_client(
            output=output,
            input=pipe,
            color_depth=ColorDepth.DEPTH_8_BIT,
            client=Client("desk", None, owner, "/dev/pts/9"),
        )


def clients_listed(client) -> list[tuple[str, str]]:
    return [(row.server, row.name) for row in client.layout_manager.chooser.chooser_matches()]


async def test_the_client_chooser_here_lists_the_clients_there(two_servers):
    "Prefix D on a peer lists who sits at the owner too, so a person can detach them from here."
    owner, peer, client = two_servers
    with a_desk_at(owner):
        await linked(owner, peer, client, on_the_mirror=True)
        run_as(peer, client, "choose-client")
        await until(
            lambda: (owner.socket_name, "desk:/dev/pts/9") in clients_listed(client),
            "the owner's client is listed beside this server's",
            seen=lambda: clients_listed(client),
        )
        assert ("", "here:/dev/pts/8") in clients_listed(client)

        drawn = "".join(text for _style, text, *_ in client.layout_manager.chooser._choose_client_tokens())
        (there,) = peer.peers.by_address.values()
        assert "%s: desk:/dev/pts/9: " % (there.server,) in drawn, drawn


async def test_choosing_a_client_there_detaches_it_there(two_servers):
    owner, peer, client = two_servers
    with a_desk_at(owner) as desk:
        await linked(owner, peer, client, on_the_mirror=True)
        run_as(peer, client, "choose-client")
        await until(lambda: len(clients_listed(client)) == 2, "the owner's client is listed")
        client.choose_window_index = [row.server for row in client.layout_manager.chooser.chooser_matches()].index(
            owner.socket_name
        )
        with set_app(client.app):
            client.layout_manager.chooser.choose_pointed()

        await until(lambda: desk not in owner.clients, "the owner's client is detached", seen=lambda: owner.clients)
        assert client in peer.clients


async def test_a_watcher_here_detaches_nobody_there(two_servers):
    owner, peer, client = two_servers
    with a_desk_at(owner) as desk:
        await linked(owner, peer, client, on_the_mirror=True)
        run_as(peer, client, "choose-client")
        await until(lambda: len(clients_listed(client)) == 2, "the owner's client is listed")
        client.read_only = True
        client.choose_window_index = [row.server for row in client.layout_manager.chooser.chooser_matches()].index(
            owner.socket_name
        )
        with set_app(client.app):
            client.layout_manager.chooser.choose_pointed()

        assert client.message
        await anyio.sleep(0.2)
        assert desk in owner.clients
