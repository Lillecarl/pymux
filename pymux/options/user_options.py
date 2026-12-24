"""
tmux's user options: any name that starts with `@`.

tmux keeps one, gives it no meaning, and hands it back in `#{@name}`
and `show-options @name`. Plugins and themes are configured this way:
`@plugin`, `@continuum-restore`, `@catppuccin_flavour`.

pymux keeps them where tmux does: a global for the server, one for
every session and one for every window (`set -s`, `set -g`,
`setw -g`), Lillecarl/pyterm#1032, and a value of its own on one
session, window or pane (`set @x`, `setw @x`, `set -p @x`),
Lillecarl/pyterm#1038.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pymux.mirror.program import RemoteProgram
from pymux.options.options import Scope, a_file_speaks

if TYPE_CHECKING:
    from pymux.core.main import Pymux
    from pymux.core.pane import Pane
    from pymux.core.session import Session
    from pymux.core.window_tree import Window

__all__ = ["SCOPES", "Holder", "find", "is_user_option", "mark", "mirrored", "values_of", "visible"]

#: The globals that hold a user option.
SCOPES = (Scope.SERVER, Scope.WINDOW, Scope.SESSION)

#: What a write or a read names: a global, or one session, window or pane.
type Holder = Scope | Session | Window | Pane


def is_user_option(name: str) -> bool:
    return name.startswith("@")


def mirrored(session: Session | None, window: Window | None, pane: Pane | None) -> bool:
    """
    Whether any of these is a mirror of another server's. Its options
    are the owner's, and the tree carries no user option, so a value of
    its own here would be one nobody else sees.
    """
    return (
        (session is not None and session.remote is not None)
        or (window is not None and window.tree is not None)
        or (pane is not None and isinstance(pane.process, RemoteProgram))
    )


def values_of(pymux: Pymux, holder: Holder) -> dict[str, str]:
    "The user options `holder` keeps itself."
    if isinstance(holder, Scope):
        return pymux.user_options[holder]
    return holder.user_options


def _chain(pymux: Pymux, session: Session | None, window: Window | None, pane: Pane | None) -> list[dict[str, str]]:
    """
    Where `#{@name}` looks, first first: `format_find` in tmux's
    format.c takes the server's, the pane's, the window's, the windows'
    global, the session's, then the sessions' global.
    """
    chain = [pymux.user_options[Scope.SERVER]]
    if pane is not None:
        chain.append(pane.user_options)
    if window is not None:
        chain.append(window.user_options)
    chain.append(pymux.user_options[Scope.WINDOW])
    if session is not None:
        chain.append(session.user_options)
    chain.append(pymux.user_options[Scope.SESSION])
    return chain


def find(pymux: Pymux, name: str, session: Session | None, window: Window | None, pane: Pane | None) -> str | None:
    "What `#{@name}` reads where these are."
    for values in _chain(pymux, session, window, pane):
        value = values.get(name)
        if value is not None:
            return value
    return None


def visible(pymux: Pymux, session: Session | None, window: Window | None, pane: Pane | None) -> dict[str, str]:
    "Every user option `#{@name}` reads where these are, by name."
    seen: dict[str, str] = {}
    for values in reversed(_chain(pymux, session, window, pane)):
        seen.update(values)
    return seen


def mark(pymux: Pymux, holder: Holder, name: str) -> None:
    """
    A global a person set survives an upgrade, and the file the new
    server reads says every other. Lillecarl/pyterm#969. A value of
    one's own is always a person's, and the snapshot keeps it.
    """
    if not isinstance(holder, Scope):
        return
    marked = pymux.set_by_hand["user_options"]
    key = "%s %s" % (holder, name)
    if a_file_speaks(pymux):
        marked.discard(key)
    else:
        marked.add(key)
