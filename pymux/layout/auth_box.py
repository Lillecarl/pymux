"""
The box that asks a person to answer a polkit request: what asks, for
what, as which user, and a line to type the answer in.
Lillecarl/pyterm#1093.

The request is the server's (`pymux/polkit/requests.py`); this draws the
one `PolkitAgent.shown_to` names for this client, asked again each
frame. The line it types into is `ClientState.auth_buffer`, which keeps
no history and goes to no snapshot.

**It is modal.** While it shows, it holds the keyboard and the other
key bindings are off (`PymuxKeyBindings`), so no key typed for the
password reaches a pane, the prefix or a binding of the person's.

**Keys right after it appears are dropped.** It takes the focus
whenever a request arrives, often while the person types into a pane,
and a stray Enter would send a wrong password that a lockout counts.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Final

from prompt_toolkit.filters import Condition
from prompt_toolkit.layout.containers import Container, HSplit, Window, WindowAlign
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import BeforeInput, ConditionalProcessor, PasswordProcessor

if TYPE_CHECKING:
    from prompt_toolkit.formatted_text import StyleAndTextTuples

    from ..polkit.remote import Shown
    from .layout import LayoutManager

__all__ = ["GUARD_SECONDS", "AuthBox"]

#: How long a box drops keys after it first shows to a client.
GUARD_SECONDS: Final = 0.5

#: What the box says before the helper has asked anything.
WAITING: Final = "Waiting for PAM..."


class AuthBox:
    "The polkit box of one client, and the window its answer is typed in."

    def __init__(self, layout: LayoutManager) -> None:
        self.layout = layout
        self.pymux = layout.pymux
        self.client_state = layout.client_state
        self._box: Container | None = None
        self._answer: Window | None = None
        #: The request this client saw last, and when it first saw it.
        self._seen: Shown | None = None
        self._seen_at = 0.0

    def request(self) -> Shown | None:
        "What this client shows, or None. Notes when a request first shows, for the guard."
        request = self.pymux.polkit.shown_to(self.client_state)
        if request is not self._seen:
            self._seen = request
            self._seen_at = time.monotonic()
            if request is not None:
                # A prefix held when the box came would make the first key after it a prefix key.
                self.client_state.has_prefix = False
        return request

    def shows(self) -> bool:
        return self.request() is not None

    def guarding(self) -> bool:
        "Whether keys are still dropped: the box showed too recently for a key to be meant for it."
        return self.request() is not None and time.monotonic() - self._seen_at < GUARD_SECONDS

    def _echoes(self) -> bool:
        request = self.request()
        return request is not None and request.asking is not None and request.asking.echo

    def _prompt(self) -> StyleAndTextTuples:
        request = self.request()
        if request is None or request.asking is None:
            return [("class:polkit.label", WAITING)]
        return [("class:polkit.strong", "%s " % (request.asking.text.strip() or "Answer:",))]

    def answer_window(self) -> Window:
        "The line the answer is typed in. The focus goes here while the box shows."
        if self._answer is None:
            self._answer = Window(
                height=1,
                style="class:polkit.answer",
                content=BufferControl(
                    buffer=self.client_state.auth_buffer,
                    # The mask first: it stars every fragment it is given, so
                    # after `BeforeInput` it would star "Password:" too.
                    input_processors=[
                        ConditionalProcessor(PasswordProcessor(), filter=~Condition(self._echoes)),
                        BeforeInput(self._prompt),
                    ],
                ),
            )
        return self._answer

    def _title(self) -> StyleAndTextTuples:
        polkit = self.pymux.polkit
        pending = len([one for one in polkit.requests.pending if one.outcome is None]) + len(polkit.remote)
        more = "" if pending < 2 else " (1 of %d)" % (pending,)
        return [("class:polkit.title", " Authentication required%s " % (more,))]

    def _lines(self) -> StyleAndTextTuples:
        "Everything above the answer: what asks, for what, as whom, and what PAM said."
        request = self.request()
        if request is None:
            return []
        lines: StyleAndTextTuples = [("class:polkit.strong", request.message), ("", "\n\n")]

        def row(label: str, value: str) -> None:
            lines.extend([("class:polkit.label", "%-8s" % (label,)), ("", "%s\n" % (value,))])

        if request.server:
            # It came over a peer link: the password goes to that server.
            row("server", request.server)
        row("action", request.action_id)
        row("program", request.program or "pid %s" % (request.subject_pid,))
        row("pane", self._where(request))
        others = len(request.users) - 1
        row("as", request.user + ("" if not others else "   (Tab: %d other%s)" % (others, "s" * (others > 1))))
        for note in request.notes[-3:]:
            lines.append(("class:polkit.error" if note.error else "class:polkit.label", "%s\n" % (note.text,)))
        lines.append(("class:polkit.label", "Enter answers, Escape refuses.\n"))
        return lines

    def _where(self, request: Shown) -> str:
        found = self.pymux.place_of_pane_id(request.pane_id)
        if found is None:
            return "none: it runs outside pymux's panes"
        session, window, pane = found
        return "%%%d in %s:%s" % (pane.pane_id, session.name, window.name)

    def box(self) -> Container:
        "Built once, for the reason `CommandLine.window` gives; each part asks the request each frame."
        if self._box is None:
            self._box = HSplit(
                [
                    Window(
                        height=1,
                        align=WindowAlign.CENTER,
                        content=FormattedTextControl(self._title),
                        style="class:polkit.titlebar",
                    ),
                    Window(FormattedTextControl(self._lines), dont_extend_height=True, wrap_lines=True),
                    self.answer_window(),
                ],
                style="class:polkit",
            )
        return self._box
