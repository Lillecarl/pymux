"""
Space in the window chooser picks a window up, and the arrows carry it
along the bar. Each move is a command, so on a mirrored session the
owner makes it, and the owner's tree does not put the old order back.
Lillecarl/pyterm#1100.
"""

from __future__ import annotations

from prompt_toolkit.application.current import set_app
from session import create_session
from test_a_server_mirrors_a_server import (
    STAYS,
    run_as,
    shown_here,
    the_probe_does_not_leave_this_machine,
    two_servers,
    until,
)

__all__ = ["the_probe_does_not_leave_this_machine", "two_servers"]


def names(session) -> list[str]:
    return [window.name for window in session.arrangement.windows]


async def three_windows_there(owner, peer, client):
    "The owner with windows a, b and c, their mirror here, and this server's own session."
    await owner.panes.create_window(STAYS)
    await owner.panes.create_window(STAYS)
    for window, name in zip(owner.arrangement.windows, "abc", strict=True):
        window.chosen_name = name
    await shown_here(owner, peer, client)
    (mirror,) = [session for session in peer.sessions if session.remote is not None]
    (own,) = [session for session in peer.sessions if session.remote is None]
    await until(lambda: names(mirror) == ["a", "b", "c"], "the owner's names arrive", seen=lambda: names(mirror))
    return mirror, own


def carry(client, window, *steps: int) -> None:
    "Pick `window` up in the chooser and carry it one step at a time."
    chooser = client.layout_manager.chooser
    with set_app(client.app):
        chooser.display_chooser()
        chooser.point_at(chooser.chooser_matches().index(window))
        chooser.toggle_carry()
        for step in steps:
            chooser.carry_along(step)


async def test_a_window_carried_on_a_mirror_moves_on_the_owner_and_stays(two_servers):
    owner, peer, client = two_servers
    mirror, own = await three_windows_there(owner, peer, client)
    (owners,) = owner.sessions

    carry(client, mirror.arrangement.windows[0], 1)
    await until(lambda: names(owners) == ["b", "a", "c"], "the owner moves it", seen=lambda: names(owners))
    await until(lambda: names(mirror) == ["b", "a", "c"], "the tree brings the move", seen=lambda: names(mirror))

    chooser = client.layout_manager.chooser
    with set_app(client.app):
        chooser.toggle_carry()
        chooser.point_at(chooser.chooser_matches().index(own.arrangement.windows[0]))
        chooser.leave_chooser(restore=False)
    assert client.session is own
    run_as(peer, client, "refresh-client")
    assert names(mirror) == ["b", "a", "c"]


async def test_two_quick_steps_move_two_places(two_servers):
    "The second step leaves before the tree of the first arrives, and still counts from where the first put it."
    owner, peer, client = two_servers
    mirror, _own = await three_windows_there(owner, peer, client)
    (owners,) = owner.sessions

    carry(client, mirror.arrangement.windows[0], 1, 1)
    await until(lambda: names(owners) == ["b", "c", "a"], "the owner moves it twice", seen=lambda: names(owners))
    await until(lambda: names(mirror) == ["b", "c", "a"], "the tree brings both", seen=lambda: names(mirror))
    assert client.layout_manager.chooser.pointed().name == "a", "the point stays on the carried window"


async def test_swap_window_typed_on_a_mirror_counts_the_owners_order(two_servers):
    owner, peer, client = two_servers
    mirror, _own = await three_windows_there(owner, peer, client)
    (owners,) = owner.sessions
    a = mirror.arrangement.windows[0]

    await run_as(peer, client, "swap-window -d -s @%d -t +1" % (a.window_id,))
    await until(lambda: names(owners) == ["b", "a", "c"], "the owner swaps", seen=lambda: names(owners))


async def test_a_window_carried_here_moves_here():
    async with create_session() as (pymux, state):
        first, second, *_ = pymux.arrangement.windows
        first.chosen_name, second.chosen_name = "a", "b"
        carry(state, first, 1)
        assert names(pymux.current_session)[:2] == ["b", "a"]
        assert state.layout_manager.chooser.pointed() is first
