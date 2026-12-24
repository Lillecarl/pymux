"""
The owner holds a mirrored session's options and its windows'. A
`set-option` aimed at one runs there, and the tree brings the value back,
so `history-limit` set on a peer reaches the program that keeps the
history. `-g` sets this server's defaults, which fill what the owner
left unset. Lillecarl/pyterm#1100.
"""

from __future__ import annotations

from test_a_server_mirrors_a_server import the_probe_does_not_leave_this_machine, two_servers, until
from test_lists_through_a_peer import answered, linked

from pymux.options.options import Scope

__all__ = ["the_probe_does_not_leave_this_machine", "two_servers"]


def mirrored(peer):
    (session,) = [session for session in peer.sessions if session.remote is not None]
    return session


async def test_a_session_option_set_on_the_mirror_is_the_owners(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=True)
    (theirs,) = owner.sessions

    await answered(peer, client, "set-option history-limit 1234")
    assert theirs.options.own() == {"history_limit": 1234}
    await until(lambda: mirrored(peer).options.history_limit == 1234, "the tree brings the value back")
    (own,) = [session for session in peer.sessions if session.remote is None]
    assert not own.options.holds("history_limit")

    await answered(peer, client, "set-option -u history-limit")
    assert theirs.options.own() == {}
    await until(lambda: not mirrored(peer).options.holds("history_limit"), "the unset comes back too")


async def test_a_session_named_on_the_command_goes_to_its_owner(two_servers):
    "The client stays on this server's own session and names the mirrored one."
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=False)
    (theirs,) = owner.sessions

    await answered(peer, client, "set-option -t %s remain-on-exit on" % (mirrored(peer).name,))
    assert theirs.options.own() == {"remain_on_exit": True}


async def test_a_mirror_takes_no_user_option_of_its_own(two_servers):
    "The tree carries no `@name`, so one set on a mirror would be this server's alone. Lillecarl/pyterm#1038."
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=True)
    (theirs,) = owner.sessions

    for line in ("set-option @x here", "set-window-option @x here", "set-option -p @x here"):
        await answered(peer, client, line)
        assert "A mirror's options are its owner's" in peer.message_log[-1]
    assert mirrored(peer).user_options == {}
    assert theirs.user_options == {}

    await answered(peer, client, "set-option -g @x here")
    assert peer.user_options[Scope.SESSION] == {"@x": "here"}


async def test_a_default_set_here_stays_here_and_fills_what_the_owner_left(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=True)
    (theirs,) = owner.sessions

    await answered(peer, client, "set-option -g status-left here")
    assert theirs.options.own() == {}
    assert owner.session_defaults.status_left != "here"
    assert mirrored(peer).options.status_left == "here"


async def test_set_option_names_the_window_its_target_names(two_servers):
    "`set-option -w -t session:window` reads its -t as a window, there as here. Lillecarl/pyterm#1102."
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=True)
    await answered(peer, client, "new-window -d")
    await until(lambda: len(mirrored(peer).arrangement.windows) == 2, "the mirror shows the second window")
    active = owner.arrangement.get_active_window()
    (other,) = [window for window in owner.arrangement.windows if window is not active]

    await answered(peer, client, "set-option -w -t %s:%d synchronize-panes on" % (mirrored(peer).name, other.index))
    assert other.options.synchronize_panes
    assert not active.options.synchronize_panes


async def test_a_window_option_set_on_the_mirror_is_the_owners(two_servers):
    owner, peer, client = two_servers
    await linked(owner, peer, client, on_the_mirror=True)
    window = owner.arrangement.get_active_window()
    assert not window.options.synchronize_panes

    await answered(peer, client, "set-window-option synchronize-panes on")
    assert window.options.synchronize_panes
    here = mirrored(peer).arrangement.get_active_window()
    await until(lambda: here.options.synchronize_panes, "the tree brings the value back")
