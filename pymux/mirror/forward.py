"""
A command on a session another server owns runs on that server.

**The owner runs it as a command typed in its pane.** The peer resolves
the targets the command names, finds the session they are in, and sends
the words to the owner over a stream of its own: the targets in the
owner's ids, and the pane the person here is in, which the owner reads
as the caller's pane, with a target named or not. So a command with no
target acts where the person is, the same as it does on the owner. A
`CommandScope.TARGET` command comes here, and so does a command whose
handler finds that what it changes is the owner's (`to_the_owner`); a
command about what one client looks at stays here. Lillecarl/pyterm#761.

The person's client follows a command that moves the owner's caller to
another window, the way `new-window` moves the client that runs it. The
owner says where it left its caller, and the client moves there once a
tree brought that pane here.
"""

from __future__ import annotations

import argparse
import shlex
from collections.abc import Coroutine, Mapping
from typing import TYPE_CHECKING, Any, cast

from prompt_toolkit.application.current import set_app

from ..answer import Answer
from ..commands import CommandException, Target, parser_tree, targets_of, this_client
from ..commands.common import find_pane, find_window, session_of_target, session_part
from ..enums import Woke
from .program import owner_pane_id

if TYPE_CHECKING:
    from ..connection.client_state import ClientState
    from ..core.main import Pymux
    from ..core.pane import Pane
    from ..core.session import Session
    from ..core.window_tree import Window
    from .peer import Peer

__all__ = ["forwarded", "run_there", "to_the_owner"]

#: How long the client waits for the tree to bring the pane a forwarded
#: command left the owner's caller on. A tree follows a change within a
#: fraction of a second; one that does not come leaves the client where it is.
FOLLOW_WITHIN = 2.0


def forwarded(
    pymux: Pymux, command: str, arguments: list[str], namespace: argparse.Namespace, declared: Mapping[str, Target]
) -> Coroutine[Any, Any, None] | None:
    """
    The run of a command on the server that owns the session it acts
    on, or None when that is this server. A target nothing here holds
    is None too, so the command says it cannot find it.

    `declared` is every target the command takes (`commands.add_target`),
    so each one goes to the owner in the owner's ids. What is not a
    target goes as typed.

    Refused when the command's targets are on two servers: a pane
    cannot move from one server to another. Refused as well when it
    names a client or a job: those are this server's, and the owner has
    no name for them.
    """
    # A relative window, `+1`, counts from another target, which says
    # where: it goes to the owner as typed.
    crossing = {
        dest: kind
        for dest, kind in declared.items()
        if kind.crosses and not (kind is Target.WINDOW and _relative(getattr(namespace, dest, None)))
    }
    named: list[tuple[str, Target, object, Session]] = []
    for dest, kind in crossing.items():
        value = getattr(namespace, dest, None)
        if not value:
            continue
        found = _resolve(pymux, kind, value)
        if found is None:
            return None
        named.append((dest, kind, *found))

    sessions = [session for *_, session in named]
    caller = find_pane(pymux, None)
    caller_session = pymux.session_holding(caller) if caller is not None else None
    if len(named) < len(crossing) or not crossing:
        # A target left out means the caller's: its pane, or the window
        # or session that holds the pane.
        sessions.append(caller_session or pymux.current_session)

    owners = {None if session.remote is None else session.remote.peer for session in sessions}
    if owners == {None}:
        return None
    if len(owners) > 1:
        raise CommandException("%s: its targets are on different servers" % (command,))
    (peer,) = owners
    assert peer is not None
    for dest, kind in declared.items():
        if not kind.crosses and getattr(namespace, dest, None) is not None:
            raise CommandException("%s: a %s of this server means nothing to %s" % (command, kind, peer.address))
    if caller_session is None or caller_session.remote is None or caller_session.remote.peer is not peer:
        # The person is on another server: the owner has no pane of theirs.
        caller = None

    targets = {dest: _there(peer, kind, found, session) for dest, kind, found, session in named}
    caller_id = owner_pane_id(caller) if caller is not None else None
    text = shlex.join([command, *arguments])
    # What the command answers to and who ran it, now: the coroutine
    # runs later, when another command may be current.
    return _run(pymux, peer, text, targets, caller, caller_id, pymux.answer, this_client(pymux))


def run_there(pymux: Pymux, command: str, arguments: list[str], name: str) -> Coroutine[Any, Any, None]:
    """
    The run of a command on the linked server `--server` names
    (`CommandScope.takes_a_server`). That server runs it as its own,
    with no caller pane: what it holds for every session is the same
    from any of them. A command that moves its caller there, as
    `new-session` does, moves the client here to the mirror of where it
    went. Lillecarl/pyterm#1100.
    """
    peer = pymux.peers.named(name)
    text = shlex.join([command, *_without_server(arguments)])
    return _run(pymux, peer, text, {}, None, None, pymux.answer, this_client(pymux))


def to_the_owner(
    pymux: Pymux, namespace: argparse.Namespace, read_as: Mapping[str, Target] | None = None
) -> Coroutine[Any, Any, None] | None:
    """
    The run on the owner of a command whose handler found that what it
    changes is a mirrored session's: `set-option` on a session option of
    one, which the owner holds and the tree brings back. None when the
    targets are this server's after all.

    `read_as` says what a target names this time, over what the command
    declares: `set-option`'s `-t` names a window when the option is a
    window's, as tmux reads it. Lillecarl/pyterm#1102.
    """
    _parser, subparsers = parser_tree()
    declared = {**targets_of(subparsers.choices[namespace._command]), **(read_as or {})}
    return forwarded(pymux, namespace._command, namespace._arguments, namespace, declared)


def _relative(value: object) -> bool:
    "Whether a window target counts from another window, as `+1` and `-1` do."
    return isinstance(value, str) and value.startswith(("+", "-"))


def _without_server(arguments: list[str]) -> list[str]:
    """
    The words of a command, less the `--server` that sent it to another
    server. Options come before the first operand, so the first such word
    is the option and a later one an operand: `run-job --server mac echo
    --server` keeps its last word.
    """
    for index, word in enumerate(arguments):
        if word == "--server":
            return arguments[:index] + arguments[index + 2 :]
        if word.startswith("--server="):
            return arguments[:index] + arguments[index + 1 :]
    return arguments


def _resolve(pymux: Pymux, kind: Target, value: str) -> tuple[object, Session] | None:
    "What a target names here, and the session that holds it."
    if kind is Target.PANE:
        pane = find_pane(pymux, value)
        session = pymux.session_holding(pane) if pane is not None else None
        return None if session is None else (pane, session)
    if kind is Target.WINDOW:
        window = find_window(pymux, value)
        session = pymux.session_of_window(window) if window is not None else None
        return None if session is None else (window, session)
    if kind is Target.SLOT:
        session, rest = session_part(pymux, value)
        return None if session is None else (rest, session)
    try:
        session = session_of_target(pymux, value)
    except CommandException:
        return None
    return session, session


def _there(peer: Peer, kind: Target, found: object, session: Session) -> str:
    "A target resolved here, as the owner's ids spell it."
    if kind is Target.PANE:
        return "%%%s" % (owner_pane_id(cast("Pane", found)),)
    if kind is Target.WINDOW:
        window_id = peer.tree.id_of_window(cast("Window", found))
        if window_id is None:
            raise CommandException("the window is gone from %s" % (peer.address,))
        return "@%d" % (window_id,)
    assert session.remote is not None
    if kind is Target.SLOT:
        return "$%d:%s" % (session.remote.session_id, found)
    return "$%d" % (session.remote.session_id,)


async def _run(
    pymux: Pymux,
    peer: Peer,
    text: str,
    targets: dict[str, str],
    caller: Pane | None,
    caller_id: int | None,
    asker: Answer | None,
    client: ClientState | None,
) -> None:
    result = await peer.run_command(text, caller_id, targets)
    # What the owner would have shown its own client, shown here. An
    # error is a message there too, and the refusal below shows it.
    errors = set(result.stderr.splitlines())
    for message in result.messages:
        if "pymux: %s" % (message,) not in errors:
            pymux.show_message(message)
    if result.exit_code != 0:
        raise CommandException(result.stderr.strip() or "%s failed on %s" % (text, peer.address))
    if result.stdout:
        if asker is not None:
            asker.output.extend(result.stdout.splitlines())
        elif client is not None:
            client.message = result.stdout.strip()
    if asker is not None:
        for line in result.stderr.splitlines():
            asker.warn(line)
    if client is not None and result.pane_id is not None and (caller is not None or result.moved):
        await _follow(pymux, client, peer, caller, result.pane_id, result.moved)


async def _follow(
    pymux: Pymux, client: ClientState, peer: Peer, caller: Pane | None, pane_id: int, moved: bool
) -> None:
    """
    Move the client to the window the owner left its caller in, when
    that is another one. Into another session only when the owner says
    the command moved its caller (`Field.MOVED`): its caller with no
    pane of its own starts on any session there.
    """
    pane = await peer.tree.pane_once_here(pane_id, FOLLOW_WITHIN)
    if pane is None or pane is caller:
        return
    window = pymux._window_holding(pane)
    if window is None or (caller is not None and window is pymux._window_holding(caller)):
        return
    session = pymux.session_of_window(window)
    if session is None:
        return
    if session is not client.session:
        if not moved:
            return
        pymux.attach_client_to(client, session)
    with set_app(client.app):
        session.arrangement.set_active_window(window)
    pymux.invalidate(Woke.TREE_MIRRORED)
