"""
The keys the prefix leads to, in a box, while `which-key` is on and the
prefix waits for its second key. Lillecarl/pyterm#31.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout.containers import (
    Container,
    HSplit,
    VSplit,
    Window,
    WindowAlign,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension as D

if TYPE_CHECKING:
    from .layout import LayoutManager

__all__ = ["WhichKey"]


def bordered(body: Container) -> Container:
    """
    `body` inside the rounded edge the notification boxes draw.

    Windows, not text as in `popups.py`: the list is cut at the
    client's height, and a cut would take a drawn bottom edge with it.
    Lillecarl/pyterm#1089.
    """
    edge = functools.partial(Window, style="class:which-key.border")

    def row(left: str, right: str) -> VSplit:
        return VSplit([edge(width=1, char=left), edge(char="─"), edge(width=1, char=right)], height=1)

    return HSplit(
        [
            row("╭", "╮"),
            VSplit([edge(width=1, char="│"), body, edge(width=1, char="│")]),
            row("╰", "╯"),
        ],
        style="class:commandpalette",
    )


class WhichKey:
    """
    The which-key box of one client's layout.
    """

    def __init__(self, manager: LayoutManager) -> None:
        self.manager = manager

        # Built once, like the command line: a window built fresh each
        # frame is one the layout never focused. Nothing here takes
        # focus, but the same rule keeps the box one object.
        self._box: Container | None = None
        # What the layout holds while the box is hidden. Every key
        # walks the whole layout (`Layout.find_all_controls`), hidden
        # floats too, and the edge's eight windows cost 816
        # instructions a key in `checks.pymux-keystroke`.
        self._hidden = Window(height=0)

    def shows(self) -> bool:
        "Whether the box draws: `which-key` is on and the prefix waits."
        return self.manager.client_state.session.options.which_key and self.manager.client_state.has_prefix

    def box(self) -> Container:
        """
        The keys the prefix leads to, in a box, or an empty window while
        the box does not show.

        Built once, for the reason `CommandLine.window` gives.
        Lillecarl/pyterm#31.
        """
        if not self.shows():
            return self._hidden
        if self._box is not None:
            return self._box

        inside = HSplit(
            [
                Window(
                    height=1,
                    align=WindowAlign.CENTER,
                    content=FormattedTextControl([("class:commandpalette.title", " Prefix ")]),
                    style="class:commandpalette.titlebar",
                ),
                Window(
                    content=FormattedTextControl(self.tokens),
                    # The title and the border's two rows take the rest.
                    height=lambda: D(min=1, max=max(1, self.manager.palette_rows() - 3)),
                    style="class:commandpalette",
                ),
            ],
        )
        self._box = bordered(inside)
        return self._box

    def tokens(self) -> StyleAndTextTuples:
        """
        The keys the prefix leads to, one row each.

        Two columns, the key and the command it runs, the key column
        one width for the whole list so the meanings line up under
        each other. A prefix that leads nowhere says so rather than
        drawing an empty box. Lillecarl/pyterm#31.
        """
        rows = self.manager.pymux.key_bindings_manager.prefix_keys()
        if not rows:
            return [("class:commandpalette", " No keys follow the prefix. ")]

        width = max(len(key) for key, _meaning in rows) + 2
        tokens: StyleAndTextTuples = []
        for key, meaning in rows:
            tokens.append(("class:which-key.key", key.ljust(width)))
            tokens.append(("class:commandpalette", meaning + "\n"))
        return tokens
