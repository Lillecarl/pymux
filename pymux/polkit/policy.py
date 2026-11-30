"""
Who sees a polkit request, and who may answer it.

Every decision the options make is a function here, so changing one is
one edit and a test. Nothing here stores an answer: a frame asks again,
so a client that attaches, switches window or detaches is in or out on
its next frame.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ..enums import PolkitAudience

if TYPE_CHECKING:
    from ..connection.client_state import ClientState
    from ..core.session import Session
    from ..core.window_tree import Window

__all__ = ["audience", "may_answer"]


def may_answer(client_state: ClientState, web_answers: bool) -> bool:
    """
    Whether a client may show a request and type its answer.

    - Nobody sits at a socket command's client or a recorder.
    - A read-only client watches, and types nothing anywhere.
    - A `pymux web` page is a browser, possibly on another machine, and
      answers only when `polkit-web` says so.

    pymux-mcp drives panes through commands, under a socket command's
    client, and no command answers a request: only keys typed into the
    box do. So an agent never answers one.
    """
    if client_state.nobody_there or client_state.read_only:
        return False
    return web_answers or not client_state.client.web_page


def audience(
    clients: list[ClientState],
    place: tuple[Session, Window] | None,
    shown_window: Callable[[ClientState], Window | None],
    scope: PolkitAudience,
) -> list[ClientState]:
    """
    The clients that show a request whose pane sits at `place`, from
    those that may answer. A request from no pane, or a narrow scope
    that finds nobody, goes to them all.
    """
    if place is None or scope is PolkitAudience.ALL:
        return clients
    session, window = place
    if scope is PolkitAudience.SESSION:
        narrow = [one for one in clients if one.session is session]
    else:
        narrow = [one for one in clients if shown_window(one) is window]
    return narrow or clients
