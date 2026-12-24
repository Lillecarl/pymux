"""
What the owner of a mirrored session decides, and the one writer of it here.

A session another server owns is a copy that the owner's trees build
(`mirror.tree`). A change made to the copy alone lasts until the next
tree, which puts the owner's state back, so the person sees it undone.
So the tree is the only writer of what it carries. A change goes to the
owner as a command, which routes there by its scope. A write from
anywhere else is a bug: under `test_mode` it raises, and a server logs
it. Lillecarl/pyterm#1100.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Concatenate, Final, Protocol

__all__ = [
    "SESSION_FROM_THE_TREE",
    "WINDOW_FROM_THE_TREE",
    "Mirrorable",
    "TreeWriter",
    "owner_decides",
    "previewed",
    "the_owners",
]

#: The attributes of a session that a tree writes (`MirrorTree._update_sessions`).
SESSION_FROM_THE_TREE: Final = frozenset({"name", "tags"})

#: The attributes of a window that a tree writes (`MirrorTree._update_windows`).
WINDOW_FROM_THE_TREE: Final = frozenset(
    {
        "index",
        "chosen_name",
        "zoom",
        "bell",
        "activity",
        "silence",
        "notified",
        "manual_size",
        "unwatched_size",
        "previous_selected_layout",
        "tags",
        "root",
        "column_widths",
        "owner_size",
        "_active_pane",
    }
)


class TreeWriter(Protocol):
    "The tree that builds a mirrored session here."

    @property
    def writing(self) -> bool:
        "Whether the tree is applying what the owner sent."
        ...

    def refuse(self, what: str) -> None:
        "Answer a write to the owner's state from anything but the tree."
        ...

    def preview(self) -> AbstractContextManager[None]:
        "Let a change the owner is sent as a command show here until its tree says the same."
        ...


class Mirrorable(Protocol):
    "An object a tree builds when its session is another server's: None when it is this server's."

    tree: TreeWriter | None


def owner_decides(tree: TreeWriter | None, what: str) -> None:
    "Refuse `what` on a mirrored object, unless the tree that builds it writes it."
    if tree is not None and not tree.writing:
        tree.refuse(what)


def previewed(tree: TreeWriter | None) -> AbstractContextManager[None]:
    """
    Writes that show a change before the owner has it: a border drag
    lays the panes out here as it moves, and its release sends the
    resize. Only for a change that does go to the owner.
    """
    return contextlib.nullcontext() if tree is None else tree.preview()


def the_owners[O: Mirrorable, **P, R](method: Callable[Concatenate[O, P], R]) -> Callable[Concatenate[O, P], R]:
    "Mark a method that changes what a tree carries: on a mirror, only the tree calls it."

    @functools.wraps(method)
    def guarded(self: O, *args: P.args, **kwargs: P.kwargs) -> R:
        owner_decides(self.tree, "%s on a mirrored session" % (method.__name__,))
        return method(self, *args, **kwargs)

    return guarded
