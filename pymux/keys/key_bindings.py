"""
Key bindings.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, override

import anyio
from prompt_toolkit.application.current import get_app, set_app
from prompt_toolkit.filters import (
    Condition,
    Filter,
    emacs_mode,
    has_focus,
    vi_navigation_mode,
)
from prompt_toolkit.key_binding import DynamicKeyBindings, KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.bindings.auto_suggest import (
    load_auto_suggest_bindings,
)
from prompt_toolkit.key_binding.key_processor import KeyPressEvent as E
from prompt_toolkit.keys import Keys
from prompt_toolkit.mouse_events import MouseEvent
from ptkhx import Mode
from ptkhx.bindings import HelixBindings
from ptterm import Terminal
from ptterm.copy_mode import copy_mode_key_bindings

from ..commands import run_arguments
from ..enums import COMMAND, PROMPT, Chooser, EditingKeys
from ..filters import HasPrefix, KeyTableIs, ModeActive, ModeTakesPrefix, Repeating, WaitsForConfirmation
from ..grammar import print_arguments
from ..notify.osc import PASSTHROUGH_VARIABLE, set_user_var
from ..wayland.window_pane import WindowWidget
from .actions import Kind, Origin, note, note_keys, started_by
from .key_spelling import DEFAULT_PREFIX, NO_PREFIX
from .mouse_keys import CLICK_TIMEOUT, MouseAt, MouseKey, MouseKind, MouseLocation, bound_key, key_of, mouse_at

if TYPE_CHECKING:
    from pymux.connection.client_state import ClientState
    from pymux.core.main import Pymux
    from pymux.core.pane import Pane
    from pymux.core.window_tree import Window

logger = logging.getLogger(__name__)

__all__ = ["PymuxKeyBindings"]

#: The two tables a client is always between: the one its keys are
#: read from while the prefix is up, and the one for the rest of the
#: time. A mode adds its own named table on top.
ROOT_TABLE = "root"
PREFIX_TABLE = "prefix"

#: One binding: the table its key is read from, and the keys
#: themselves. The keys are prompt_toolkit's, so every spelling of one
#: key gives the same one; a mouse key is pymux's own.
_ABinding = tuple[str, tuple[str, ...] | MouseKey]


def _noted(pymux: Pymux, name: str, *, keyed: bool = True) -> Callable[[Callable[[E], object]], Callable[[E], object]]:
    """
    Log a built-in key that runs no command as `name`. `keyed=False`
    leaves the key out, for a binding that takes any key: that key may
    be the first of what a person meant to type.
    """

    def wrap(handler: Callable[[E], object]) -> Callable[[E], object]:
        @functools.wraps(handler)
        def noted(event: E) -> object:
            pressed = event.key_sequence[-1].key
            key = (pressed.value if isinstance(pressed, Keys) else pressed) if keyed else None
            with started_by(Origin.KEY, key=key):
                note(pymux, Kind.KEY, name)
            return handler(event)

        return noted

    return wrap


class PromptHelix(HelixBindings):
    """
    Helix keys on the ":" line and on a `command-prompt`, with
    `status-keys helix`. One for the server: each client's buffers hold
    an editor of their own. Lillecarl/pyterm#751.

    **Escape closes the line from normal mode**, as the second Escape
    does with vi status keys: the first leaves insert mode, and a
    person in normal mode who presses Escape is asking to leave.
    Lillecarl/pyterm#257.
    """

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux
        super().__init__(
            filter=Condition(lambda: pymux.current_session.options.status_keys is EditingKeys.HELIX)
            & (has_focus(COMMAND) | has_focus(PROMPT))
        )
        self.on_command = lambda _buffer, keys: note_keys(pymux, "prompt", keys)

    @override
    def before_escape(self, event: E) -> bool:
        if super().before_escape(event):
            return True
        editor = self.editor_for(event.current_buffer)
        if editor.mode is Mode.NORMAL and not editor.pending:
            self.pymux.leave_command_mode(append_to_history=False)
            return True
        return False


def _auth_box_bindings(pymux: Pymux) -> KeyBindings:
    """
    The keys of the polkit box, the only bindings on while it shows.
    Typing, editing and Enter are prompt_toolkit's own, on the line the
    box focuses. Lillecarl/pyterm#1093.
    """
    kb = KeyBindings()

    def guarding() -> bool:
        return pymux.get_client_state().layout_manager.auth_box.guarding()

    # **The guard is asked in each handler**, not by one binding for
    # any key: prompt_toolkit ranks a binding of the exact key above
    # one for `Keys.Any`, so Escape and Enter would pass it.

    @kb.add("enter", eager=True)
    def _answer(event: E) -> None:
        "Send the line, unless it came too soon to be meant for the box."
        if not guarding():
            event.current_buffer.validate_and_handle()

    @kb.add("escape", eager=True)
    @kb.add("c-c", eager=True)
    @_noted(pymux, "refuse-polkit")
    def _refuse(event: E) -> None:
        "No: the request ends, for every client that shows it. An Escape meant for the pane refuses nothing."
        if not guarding():
            pymux.polkit.dismiss(pymux.get_client_state())

    @kb.add("tab")
    @_noted(pymux, "polkit-next-user")
    def _next_user(event: E) -> None:
        "Ask as the next user polkit accepts."
        if not guarding():
            pymux.polkit.next_user(pymux.get_client_state())

    @kb.add(Keys.KeyRelease, eager=True)
    @kb.add(Keys.UnnamedKey, eager=True)
    def _released(event: E) -> None:
        "A release or an unnamed key reaches no pane while the box holds the keyboard."

    @kb.add(Keys.Any, filter=Condition(guarding), eager=True)
    def _too_soon(event: E) -> None:
        "A letter right after the box appeared was meant for what had the keyboard. It is dropped."

    return kb


class KeyTable:
    """
    A named table of keys, and what entering it does.

    **A table is a mode when a person can be in it.** The name is what
    `enter-mode` takes, what `bind-key -T` binds into, and what
    `#{client_key_table}` reports while it is on top. `on_enter` and
    `on_leave` are the mode's own side effects, and nothing more: the
    keys themselves are the bindings the table holds.

    A key the table holds no binding for falls through to the pane.
    That is what makes a mode transparent, and strictness is a
    binding of its own: `bind-key -T <table> Any noop` swallows
    everything the table does not name. Lillecarl/pyterm#396.

    `keeps_prefix` is whether the prefix still answers in the mode. It
    does in every mode but passthrough, whose point is that the pane
    gets the prefix too. Lillecarl/pyterm#532.
    """

    def __init__(
        self,
        name: str,
        on_enter: Callable[[Pymux], None] | None = None,
        on_leave: Callable[[Pymux], None] | None = None,
        keeps_prefix: bool = True,
    ) -> None:
        self.name = name
        #: The mode's own side effects. Each takes the pymux.
        self.on_enter = on_enter
        self.on_leave = on_leave
        self.keeps_prefix = keeps_prefix


def _hold_pane_numbers_up(pymux: Pymux) -> None:
    "The numbers are how a person reads a mode that moves the focus."
    pymux.display_pane_numbers = True
    pymux.display_pane_numbers_by = None


def _put_pane_numbers_back(pymux: Pymux) -> None:
    pymux.display_pane_numbers = False


def _tell_the_terminal(pymux: Pymux, value: str | None) -> None:
    """
    Set or clear `PASSTHROUGH_VARIABLE` on this client's terminal. The
    client clears it again when it leaves the terminal, whatever mode
    it was in.
    """
    pymux.get_client_state().client.forward_osc(set_user_var(PASSTHROUGH_VARIABLE, value))


def _register_builtin_mode_tables(manager: PymuxKeyBindings) -> None:
    """
    The modes pymux ships with, with the side effects their keys
    cannot say.

    The keys themselves are the `bind-key -T` lines of the initial
    configuration, so a person who rebinds one rebinds it; the table
    is here so that entering it means something even then.
    Lillecarl/pyterm#397.
    """
    manager.mode_tables["pane-management"] = KeyTable(
        "pane-management",
        on_enter=_hold_pane_numbers_up,
        on_leave=_put_pane_numbers_back,
    )
    # Every key goes to the pane, the prefix too, but the one that
    # leaves. For a tmux or a pymux inside a pane. Lillecarl/pyterm#532.
    manager.mode_tables["passthrough"] = KeyTable(
        "passthrough",
        on_enter=lambda pymux: _tell_the_terminal(pymux, "1"),
        on_leave=lambda pymux: _tell_the_terminal(pymux, None),
        keeps_prefix=False,
    )


class PymuxKeyBindings:
    """
    Pymux key binding manager.
    """

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux

        self.custom_key_bindings = KeyBindings()

        #: The modes a person can be in, by the name `enter-mode`
        #: takes. `bind-key -T` creates a table without hooks here
        #: when it meets a name this does not hold. Lillecarl/pyterm#396.
        self.mode_tables: dict[str, KeyTable] = {}
        _register_builtin_mode_tables(self)

        self.helix = PromptHelix(pymux)

        # **While a polkit box shows, every binding here is off but the
        # box's own.** The box holds a password, and a key that reached
        # a confirmation, a menu, the prefix or a binding of the
        # person's would be a password key typed somewhere else. One
        # switch over all of them, rather than one more term in each
        # filter, so a binding added later is off too.
        #
        # Not `ConditionalKeyBindings`: that adds the condition to the
        # filter of every binding, which runs once per binding a key
        # could match. It cost 11% more instructions a key in
        # `checks.pymux-keystroke`. The switch runs once per lookup,
        # and nothing when no request waits. Lillecarl/pyterm#1093.
        def auth_shows() -> bool:
            return pymux.polkit.anything_waits() and pymux.get_client_state().layout_manager.auth_box.shows()

        auth_box_bindings = _auth_box_bindings(pymux)

        everything_else = merge_key_bindings(
            [
                # First, where prompt_toolkit's own copies of them rank.
                # Lillecarl/pyterm#775.
                copy_mode_key_bindings(),
                self._load_builtins(),
                # The right arrow accepts what the command line is
                # suggesting. prompt_toolkit writes the binding and
                # loads it from `PromptSession` alone, so an
                # application that builds its own bindings draws the
                # grey text and gives a person no way to take it.
                #
                # **It comes after the rest**, which upstream asks for
                # in the docstring of that function: the vi bindings
                # have a right arrow of their own, and the suggestion
                # has to win while there is one. Lillecarl/pyterm#165.
                load_auto_suggest_bindings(),
                # After the builtins and the suggestion, so Helix wins a
                # tie on the line; before the person's own `bind-key`.
                self.helix.key_bindings,
                self.custom_key_bindings,
            ]
        )
        self.key_bindings = DynamicKeyBindings(lambda: auth_box_bindings if auth_shows() else everything_else)

        self._prefix: tuple[str, ...] = ("c-b",)
        #: The prefix as the person wrote it, for the listings.
        self.prefix_written = DEFAULT_PREFIX
        #: tmux's `prefix2`: a second key that enters the prefix table, or None.
        self._prefix2: tuple[str, ...] | None = None
        self.prefix2_written = NO_PREFIX
        self._prefix_bindings: list[Callable[[E], None]] = []
        self._prefix_again_binding: Callable[[E], None] | None = None

        # Load initial bindings.
        self._load_prefix_binding()

        #: The bindings a person made, by the key each one reaches.
        #:
        #: **Not by the name they wrote.** One key has many names:
        #: "ctrl+a", "C-a" and "c-a" all reach `Keys.ControlA`, so a
        #: dictionary keyed by the text held one key three times, and
        #: `unbind-key` under a second spelling removed nothing while
        #: `bind-key` under it left two handlers on one key.
        #: Lillecarl/pyterm#237.
        self.custom_bindings: dict[_ABinding, CustomBinding] = {}
        #: The keys a person bound or unbound and no configuration file
        #: did, each with the name it was written as. An upgrade takes
        #: these from the snapshot, and the file says the rest.
        #: Lillecarl/pyterm#970.
        self.by_hand: dict[_ABinding, str] = {}

    def note_who_bound(self, key_name: str, table: str, *, by_hand: bool) -> None:
        "Raises `ValueError` when the name reads as no key at all."
        key = (table, bound_key(key_name))
        if by_hand:
            self.by_hand[key] = key_name
        else:
            self.by_hand.pop(key, None)

    def _load_prefix_binding(self) -> None:
        """
        Load the prefix key binding.
        """
        pymux = self.pymux

        # Remove previous binding.
        for binding in self._prefix_bindings:
            self.custom_key_bindings.remove_binding(binding)
        if self._prefix_again_binding:
            self.custom_key_bindings.remove_binding(self._prefix_again_binding)

        # **The prefix pressed twice sends it to the pane, whatever the
        # prefix is.** tmux binds `C-b send-prefix` in its table, so a
        # person who moves the prefix to C-a loses it until they bind
        # C-a too. A `bind-key` of their own on that key wins over this.
        prefix = self._prefix

        @self.custom_key_bindings.add(
            *prefix,
            filter=HasPrefix(pymux)
            & ~(has_focus(COMMAND) | has_focus(PROMPT) | WaitsForConfirmation(pymux))
            & Condition(self.prefix_sends_itself),
        )
        def send_prefix_handler(event: E) -> None:
            "Send the prefix on to the pane."
            pymux.get_client_state().has_prefix = False
            with started_by(Origin.KEY, PREFIX_TABLE, "prefix"):
                pymux.handle_command("send-prefix")

        self._prefix_again_binding = send_prefix_handler

        enters = ~(
            HasPrefix(pymux)
            | has_focus(COMMAND)
            | has_focus(PROMPT)
            | WaitsForConfirmation(pymux)
            | ModeTakesPrefix(pymux)
        )

        # A handler of its own for each key: prompt_toolkit's
        # `KeyBindings.remove` skips the second of two neighbouring
        # bindings that share one.
        self._prefix_bindings = []
        for keys in (self._prefix, self._prefix2):
            if keys is None:
                continue

            @self.custom_key_bindings.add(*keys, filter=enters)
            def enter_prefix_handler(event: E) -> None:
                "Enter prefix mode."
                client_state = pymux.get_client_state()
                client_state.has_prefix = True
                # The popup that lists what the prefix leads to draws only
                # when something asks for a frame, and the prefix alone
                # changes nothing else. `which-key` is the one thing that
                # wants one here. Lillecarl/pyterm#31.
                if client_state.session.options.which_key:
                    client_state.app.invalidate()

            self._prefix_bindings.append(enter_prefix_handler)

    @property
    def prefix(self) -> tuple[str, ...]:
        "Get the prefix key."
        return self._prefix

    @prefix.setter
    def prefix(self, keys: tuple[str, ...]) -> None:
        """
        Set a new prefix key.
        """
        self._prefix = keys
        self._load_prefix_binding()

    @property
    def prefix2(self) -> tuple[str, ...] | None:
        return self._prefix2

    @prefix2.setter
    def prefix2(self, keys: tuple[str, ...] | None) -> None:
        self._prefix2 = keys
        self._load_prefix_binding()

    def _load_builtins(self) -> KeyBindings:
        """
        Fill the Registry with the hard coded key bindings.
        """
        pymux = self.pymux
        kb = KeyBindings()

        # Create filters.
        has_prefix = HasPrefix(pymux)
        waits_for_confirmation = WaitsForConfirmation(pymux)
        prompt_or_command_focus = has_focus(COMMAND) | has_focus(PROMPT)
        display_pane_numbers = Condition(lambda: pymux.display_pane_numbers)
        mode_active = ModeActive(pymux)

        @kb.add(Keys.Any, filter=has_prefix)
        def _(event: E) -> None:
            "Ignore unknown Ctrl-B prefixed key sequences."
            pymux.get_client_state().has_prefix = False

        # Helix's own Escape decides, with `PromptHelix.before_escape`.
        helix = Condition(lambda: pymux.current_session.options.status_keys is EditingKeys.HELIX)

        @kb.add("escape", filter=prompt_or_command_focus & ~has_prefix & emacs_mode & ~helix)
        @kb.add(
            "escape",
            filter=prompt_or_command_focus & ~has_prefix & vi_navigation_mode,
        )
        @kb.add("c-c", filter=prompt_or_command_focus & ~has_prefix)
        @kb.add("c-g", filter=prompt_or_command_focus & ~has_prefix)
        #        @kb.add('backspace', filter=has_focus(COMMAND) & ~has_prefix &
        #                              Condition(lambda: cli.buffers[COMMAND].text == ''))
        def _leave_command_mode(event: E) -> None:
            """
            Leave command mode.

            **With vi status keys it takes two Escapes.** The first one
            is vi's: it leaves insert mode and the line stays open,
            which is what tmux does and what Lillecarl/pyterm#159
            decided. The second one closes, because a person in normal
            mode who presses Escape is asking to leave.

            That hole is what Lillecarl/pyterm#257 was: Escape belonged
            to vi and nothing took the second press, so with vi status
            keys no number of Escapes closed the box at all. The mode
            the line is in is drawn on it, so a person can see which
            press they are about to make.

            A bare Escape is safe to bind. prompt_toolkit reports one
            only after its own timeout has ruled out a longer escape
            sequence.
            """
            pymux.leave_command_mode(append_to_history=False)

        @kb.add("y", filter=waits_for_confirmation)
        @kb.add("Y", filter=waits_for_confirmation)
        def _confirm(event: E) -> None:
            """
            Confirm command.
            """
            client_state = pymux.get_client_state()

            command = client_state.answer()
            if command:
                with started_by(Origin.CONFIRM):
                    pymux.handle_command(command)

        @kb.add("n", filter=waits_for_confirmation)
        @kb.add("N", filter=waits_for_confirmation)
        @kb.add("c-c", filter=waits_for_confirmation)
        def _cancel(event: E) -> None:
            """
            Cancel command.
            """
            # `n` answers the question on screen and leaves the rest
            # waiting, the way `y` does. Lillecarl/pyterm#268.
            client_state = pymux.get_client_state()
            client_state.answer()

        # Five bindings for copy mode stood here: leaving it, starting
        # a selection, copying one and swapping its type. Every one of
        # them was guarded by a filter that read a flag nothing had set
        # since copy mode moved into `ptterm`, so none of them ever
        # fired, and `pane.exit_scroll_buffer` does not exist.
        #
        # The keys of copy mode live with the copy buffer now, in
        # `ptterm.terminal.Terminal`. Lillecarl/pyterm#135.

        @Condition
        def popup_displayed() -> bool:
            return self.pymux.get_client_state().display_popup

        @kb.add("q", filter=popup_displayed, eager=True)
        def _quit_popup(event: E) -> None:
            "Quit pop-up dialog."
            self.pymux.get_client_state().display_popup = False

        # The choosers. One has the focus while it shows, which is
        # what keeps the pane from taking these keys; the same reason
        # the pop-up's `q` above answers.
        #
        # h and l walk the entries, j and k the lines the bar wraps
        # them onto, and the arrows go with them. Enter takes the one
        # the point is on and Escape goes back. The search of `/`
        # takes the focus; while it has it, everything types into it,
        # the list narrows as it does, and Escape brings the keys
        # back. Lillecarl/pyterm#297. Lillecarl/pyterm#329.
        @Condition
        def chooser_displayed() -> bool:
            return self.pymux.get_client_state().chooser is not None

        @Condition
        def chooser_search_focused() -> bool:
            state = self.pymux.get_client_state()
            return state.chooser is not None and has_focus(state.choose_window_filter)()

        @Condition
        def window_bar() -> bool:
            "The chooser that flows across a bar, and not the box."
            return self.pymux.get_client_state().chooser is Chooser.WINDOW

        @kb.add("/", filter=chooser_displayed & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-search")
        def _chooser_search(event: E) -> None:
            "Search the names; what is typed narrows the list."
            get_app().layout.focus(self.pymux.get_client_state().layout_manager.chooser.chooser_search_control())

        @kb.add("left", filter=chooser_displayed & ~chooser_search_focused)
        @kb.add("h", filter=chooser_displayed & ~chooser_search_focused)
        @kb.add("up", filter=chooser_displayed & ~window_bar)
        @kb.add("k", filter=chooser_displayed & ~window_bar)
        @kb.add("c-p", filter=chooser_displayed)
        @_noted(self.pymux, "chooser-back")
        def _chooser_back(event: E) -> None:
            "The entry before this one, rolling round to the last."
            state = self.pymux.get_client_state()
            state.layout_manager.chooser.point_at(state.choose_window_index - 1)

        @kb.add("right", filter=chooser_displayed & ~chooser_search_focused)
        @kb.add("l", filter=chooser_displayed & ~chooser_search_focused)
        @kb.add("down", filter=chooser_displayed & ~window_bar)
        @kb.add("j", filter=chooser_displayed & ~window_bar)
        @kb.add("c-n", filter=chooser_displayed)
        @_noted(self.pymux, "chooser-next")
        def _chooser_on(event: E) -> None:
            "The entry after this one, rolling round to the first."
            state = self.pymux.get_client_state()
            state.layout_manager.chooser.point_at(state.choose_window_index + 1)

        # The bar wraps, so up and down are a line and not an entry.
        # In the box a line holds one entry and the two agree, which
        # is why only the bar binds these. Lillecarl/pyterm#329.
        @kb.add("up", filter=window_bar & ~chooser_search_focused)
        @kb.add("k", filter=window_bar & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-line-up")
        def _bar_up(event: E) -> None:
            "The line above, keeping the place along it."
            self.pymux.get_client_state().layout_manager.chooser.step_line(-1)

        @kb.add("down", filter=window_bar & ~chooser_search_focused)
        @kb.add("j", filter=window_bar & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-line-down")
        def _bar_down(event: E) -> None:
            "The line below, keeping the place along it."
            self.pymux.get_client_state().layout_manager.chooser.step_line(1)

        # Space picks up the window the point is on. While it is held,
        # h and l move it along the bar and j and k to the session
        # before or after; Space or Enter puts it down. Added after the
        # walking keys, so these win while a window is carried.
        @Condition
        def carrying() -> bool:
            state = self.pymux.get_client_state()
            return state.chooser is Chooser.WINDOW and state.chooser_carried is not None

        @kb.add("space", filter=window_bar & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-carry")
        def _chooser_carry(event: E) -> None:
            "Pick up the pointed window, or put it down."
            self.pymux.get_client_state().layout_manager.chooser.toggle_carry()

        @kb.add("left", filter=carrying & ~chooser_search_focused)
        @kb.add("h", filter=carrying & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-carry-back")
        def _carry_back(event: E) -> None:
            "Move the carried window one entry back."
            self.pymux.get_client_state().layout_manager.chooser.carry_along(-1)

        @kb.add("right", filter=carrying & ~chooser_search_focused)
        @kb.add("l", filter=carrying & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-carry-on")
        def _carry_on(event: E) -> None:
            "Move the carried window one entry on."
            self.pymux.get_client_state().layout_manager.chooser.carry_along(1)

        @kb.add("up", filter=carrying & ~chooser_search_focused)
        @kb.add("k", filter=carrying & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-carry-up")
        def _carry_up(event: E) -> None:
            "Move the carried window to the session before."
            self.pymux.get_client_state().layout_manager.chooser.carry_to_session(-1)

        @kb.add("down", filter=carrying & ~chooser_search_focused)
        @kb.add("j", filter=carrying & ~chooser_search_focused)
        @_noted(self.pymux, "chooser-carry-down")
        def _carry_down(event: E) -> None:
            "Move the carried window to the session after."
            self.pymux.get_client_state().layout_manager.chooser.carry_to_session(1)

        @kb.add("enter", filter=chooser_displayed & ~chooser_search_focused)
        def _chooser_choose(event: E) -> None:
            "Take the row the chooser points at."
            self.pymux.get_client_state().layout_manager.chooser.choose_pointed()

        @Condition
        def job_chooser_displayed() -> bool:
            "The job picker, with its rows under the keys."
            return self.pymux.get_client_state().chooser is Chooser.JOB

        @kb.add("o", filter=job_chooser_displayed & ~chooser_search_focused)
        @_noted(self.pymux, "open-job-in-pane")
        def _chooser_open_job_in_pane(event: E) -> None:
            "Open the pointed job as a pane in a new window."
            self.pymux.get_client_state().layout_manager.chooser.open_pointed_job_in_pane()

        @kb.add("t", filter=job_chooser_displayed & ~chooser_search_focused)
        @_noted(self.pymux, "take-over-job")
        def _chooser_take_over_job(event: E) -> None:
            "Run the pointed job's command again, interactively."
            self.pymux.get_client_state().layout_manager.chooser.take_over_pointed_job()

        @Condition
        def client_chooser_displayed() -> bool:
            "The client picker, with its rows under the keys."
            return self.pymux.get_client_state().chooser is Chooser.CLIENT

        @kb.add("d", filter=client_chooser_displayed & ~chooser_search_focused)
        @_noted(self.pymux, "detach-chosen-client")
        def _chooser_detach_client(event: E) -> None:
            "Detach the pointed client, as tmux's choose-client does on d."
            self.pymux.get_client_state().layout_manager.chooser.choose_pointed_client()

        @kb.add("q", filter=chooser_displayed & ~chooser_search_focused, eager=True)
        @kb.add("escape", filter=chooser_displayed & ~chooser_search_focused, eager=True)
        @kb.add("c-c", filter=chooser_displayed & ~chooser_search_focused, eager=True)
        @_noted(self.pymux, "leave-chooser")
        def _quit_chooser(event: E) -> None:
            """
            Leave the chooser without taking anything.

            The window chooser switched this client while a person
            moved through it, so leaving puts the client back on the
            window it started from. Lillecarl/pyterm#329.
            """
            state = self.pymux.get_client_state()
            state.layout_manager.chooser.leave_chooser(restore=True)

        @kb.add("escape", filter=chooser_search_focused, eager=True)
        @_noted(self.pymux, "leave-chooser-search")
        def _quit_chooser_search(event: E) -> None:
            "Leave the search, keeping the chooser."
            state = self.pymux.get_client_state()
            state.choose_window_filter.reset()
            get_app().layout.focus(state.layout_manager.chooser.chooser_rows_control())

        # The menu that `display-menu` opened. It is modal: the keys
        # of its entries are the keys it takes, Escape and ctrl+c
        # leave it, and everything else stays in it. The named keys of
        # an entry -- Enter, Space, Tab -- come in as their own keys,
        # and a letter or a digit comes in as the character it is.
        # Lillecarl/pyterm#299.
        @Condition
        def menu_displayed() -> bool:
            return bool(self.pymux.get_client_state().menu_entries)

        @kb.add("enter", filter=menu_displayed, eager=True)
        def _menu_enter(event: E) -> None:
            "The entry whose key is Enter, when there is one."
            self.pymux.get_client_state().layout_manager.menu.key_pressed(event.key_sequence[-1].key)

        @kb.add("escape", filter=menu_displayed, eager=True)
        @kb.add("c-c", filter=menu_displayed, eager=True)
        @_noted(self.pymux, "leave-menu")
        def _quit_menu(event: E) -> None:
            "Leave the menu without taking anything."
            self.pymux.get_client_state().layout_manager.menu.close()

        @kb.add(Keys.Any, filter=menu_displayed, eager=True)
        def _menu_key(event: E) -> None:
            "The entry whose key this is, or nothing: the menu stays."
            self.pymux.get_client_state().layout_manager.menu.key_pressed(event.key_sequence[-1].key, event.data)

        @kb.add(Keys.KeyRelease, eager=True)
        @kb.add(Keys.UnnamedKey, eager=True)
        def _forward_key_release(event: E) -> object:
            """
            A key came back up, or one with no name here went down. Give
            the sequence to the pane that the keyboard of this client
            reaches, which encodes it for its own mode: F13 reaches a pane
            that asked for every key. Lillecarl/pyterm#709.

            A release is not a key press, so it drives nothing here: it
            does not leave the prefix, hide the pane numbers or stop
            the clock. The binding is eager for that reason, because an
            eager binding for any key would take it otherwise.

            The pane drops the release when it did not ask for the
            event types of a key. A press that this client kept, like
            the prefix key, still sends its release on, so a pane can
            see a release with no press. Holding the pressed keys of
            every pane to stop that costs more than it is worth.

            **`NotImplemented` on every way out.** A release changes
            nothing of pymux's, so prompt_toolkit has no frame to draw
            from it; the frame that shows its effect comes when the
            pane answers. Returning anything else asks for a redraw
            that has nothing in it. Lillecarl/pyterm#248.
            """
            with contextlib.suppress(ValueError):
                pymux.get_client_state().key_keeps_repeat = True
            pane = pymux.focus.focused_pane()
            if pane is None or not event.data:
                return NotImplemented
            terminal = pane.terminal
            if isinstance(terminal, WindowWidget):
                # A window presses and lets go of each key at once, so
                # it takes only the presses. Lillecarl/pyterm#629.
                if terminal.takes_keys() and get_app().layout.has_focus(terminal):
                    terminal.press_data(event.data)
                return NotImplemented
            if not isinstance(terminal, Terminal):
                return NotImplemented
            try:
                if not get_app().layout.has_focus(terminal):
                    # The keyboard is on the command line or a prompt.
                    return NotImplemented
                control = terminal.terminal_control
                control.type_key(event.data, control.key_profile(), quiet=True)
            except Exception:
                logger.exception("Forwarding a key release failed.")
            return NotImplemented

        @kb.add(Keys.Any, eager=True, filter=display_pane_numbers & ~mode_active)
        def _hide_numbers(event: E) -> None:
            """
            When the pane numbers are shown. Any key press should hide
            them.

            **Not the keys of a mode.** Pane-management holds the
            numbers up for its whole stay: its keys move the focus and
            resize, and the numbers are how a person reads what they
            did. Lillecarl/pyterm#397.
            """
            pymux.display_pane_numbers = False

        @Condition
        def url_mode_shown() -> bool:
            try:
                return pymux.get_client_state().url_mode is not None
            except ValueError:
                return False

        @kb.add(Keys.Any, eager=True, filter=url_mode_shown)
        def _url_mode_key(event: E) -> None:
            """
            A key while URL labels are up. Every key stops here, so a
            letter that no label goes on with reaches neither the pane
            nor copy mode. Lillecarl/pyterm#610.
            """
            client_state = pymux.get_client_state()
            mode = client_state.url_mode
            assert mode is not None
            key = event.key_sequence[0].key
            letter = event.data
            if key in (Keys.Escape, Keys.ControlC, Keys.ControlG, Keys.ControlD):
                client_state.url_mode = None
            elif key in (Keys.Backspace, Keys.ControlH):
                mode.back()
            elif len(letter) == 1 and letter.isalpha():
                target = mode.press(letter)
                if target is not None:
                    client_state.url_mode = None
                    url = target.link.url
                    if letter.isupper():
                        event.app.clipboard.set_text(url)
                        pymux.outward.write_user_clipboard(url)
                        pymux.show_message("Copied %s" % url)
                        pymux.outward.forward_copied(url, client_state)
                    else:
                        # The person picked it, which is the question
                        # `open-url-mode ask` would put.
                        pymux.outward.open_url(url, confirmed=True, pane=pymux.arrangement.get_active_pane())
            pymux.invalidate()

        @Condition
        def clock_displayed() -> bool:
            " "
            pane = pymux.arrangement.get_active_pane()
            return pane is not None and pane.clock_mode

        @kb.add(Keys.Any, eager=True, filter=clock_displayed)
        @_noted(self.pymux, "leave-clock", keyed=False)
        def _hide_clock(event: E) -> None:
            "When the clock is displayed. Any key press should hide it."
            pane = pymux.arrangement.get_active_pane()
            if pane is None:
                return
            pane.clock_mode = False

        return kb

    def add_custom_binding(
        self,
        key_name: str,
        command: str,
        arguments: list[str],
        table: str = PREFIX_TABLE,
        *,
        repeat: bool = False,
        note: str | None = None,
    ) -> None:
        """
        Add custom binding (for the "bind-key" command.)
        Raises ValueError if the give `key_name` is an invalid name.

        :param key_name: Pymux key name, for instance "C-a", "M-x" or
            "ctrl+home".
        :param table: The table the key is read from: `root` for a
            binding that answers without the prefix (`-n`), the name
            of a mode for `bind-key -T`. The default is the prefix
            table, what a bare `bind-key` has always meant.
        :param repeat: `bind-key -r`: for `repeat-time` after this key
            runs, the next key bound with `-r` in the prefix table
            works without the prefix.
        :param note: `bind-key -N`, which `list-keys -N` shows.
        """
        # Translate the name into a prompt_toolkit key sequence, in
        # either spelling, or a mouse key. (Can raise ValueError.)
        keys_sequence = bound_key(key_name)

        # Unbind the key, under whichever name it was bound.
        self.remove_custom_binding(key_name, table=table)

        # A mode a person binds into exists from then on, the way it
        # does in tmux: the first `bind-key -T` is what names it.
        if table not in (ROOT_TABLE, PREFIX_TABLE) and table not in self.mode_tables:
            self.mode_tables[table] = KeyTable(table)

        # The binding answers only when this table is the one the
        # client's next key is read from. That is the whole of the
        # masking: while a mode is on top, the root table and the
        # prefix table hold nothing the mode does not.
        filter: Filter = KeyTableIs(self.pymux, table)
        repeats = repeat and table == PREFIX_TABLE
        if repeats:
            filter = filter | (Repeating(self.pymux) & KeyTableIs(self.pymux, ROOT_TABLE))
        filter = filter & ~(WaitsForConfirmation(self.pymux) | has_focus(COMMAND) | has_focus(PROMPT))

        def run() -> None:
            """
            Run the command, and take the prefix off this client.

            **The client is read before the command runs.** A command
            can take this client away, and `detach-client` does. Asking
            for it afterwards raised `ValueError` out of the key
            handler, on a terminal that the client had already put
            back. Lillecarl/pyterm#111.

            The object outlives the client, so writing to it after the
            client has gone changes nothing that anybody reads.
            """
            client_state = self.pymux.get_client_state()
            with started_by(Origin.KEY, table, key_name):
                self.pymux.spawn_command(run_arguments(self.pymux, [command, *arguments]))
            client_state.has_prefix = False
            repeat_time = client_state.session.options.repeat_time
            if repeats and repeat_time > 0:
                client_state.repeat_until = time.monotonic() + repeat_time / 1000

        def key_handler(event: E) -> None:
            run()

        if isinstance(keys_sequence, MouseKey):
            # No keyboard sends it: `mouse` below runs it, from the place the event happened.
            handler = None
        else:
            # An `Any` binding is eager, or it loses to an eager one below
            # it: the pane's own keys and `_hide_numbers` are any-key
            # bindings too, and waiting for a longer sequence that cannot
            # come hands the key to them. The same lesson
            # `_load_builtins` records on `_hide_numbers`.
            self.custom_key_bindings.add(*keys_sequence, filter=filter, eager=(keys_sequence == (Keys.Any,)))(
                key_handler
            )
            handler = key_handler

        self.custom_bindings[table, keys_sequence] = CustomBinding(
            handler, run, command, arguments, key_name, repeat=repeat, note=note
        )

    def enter_mode(self, name: str) -> None:
        """
        Put a mode's table on top of this client's stack of them.

        Raises `KeyError` for a name no table holds, and `ValueError`
        when no client is here to enter it.
        """
        table = self.mode_tables[name]  # KeyError for a name nobody bound.
        client_state = self.pymux.get_client_state()
        client_state.key_tables.append(name)
        if table.on_enter:
            table.on_enter(self.pymux)
        client_state.app.invalidate()

    def leave_mode(self) -> None:
        """
        Take the top mode off this client's stack, and put back what
        its entering changed.

        Raises `ValueError` when no client is here, and
        `IndexError` when no mode is on the stack: `leave-mode` typed
        at the command line with nothing to leave is a mistake worth
        saying so, and not a silence.
        """
        client_state = self.pymux.get_client_state()
        name = client_state.key_tables.pop()
        table = self.mode_tables[name]
        if table.on_leave:
            table.on_leave(self.pymux)
        client_state.app.invalidate()

    def leave_all_modes(self) -> None:
        """
        Every mode this client sits in, innermost first.

        Copy mode reads the keys its pane widget binds, and those are
        under every table this client holds: a mode left on the stack
        eats them. So copy mode's entry ends the modes first, which is
        tmux's one-mode-at-a-time. #398 gives copy mode a table of its
        own, and this moves under it.
        """
        client_state = self.pymux.get_client_state()
        while client_state.key_tables:
            self.leave_mode()

    def prefix_keys(self) -> list[tuple[str, str]]:
        """
        The keys that follow the prefix, each with what it does.

        One row per binding the prefix reaches: the key as the person
        wrote it, and the command it runs with its arguments, spelled
        the way `list-keys` spells a binding. `which-key` reads this
        to draw its popup, and the view of the bindings that
        Lillecarl/pyterm#32 asks for reads the same. Sorted by key, so
        the same table draws twice the same.
        """
        rows = []
        for (table, _keys), binding in self.custom_bindings.items():
            if table != PREFIX_TABLE:
                continue
            rows.append((binding.written, print_arguments([binding.command, *binding.arguments])))
        if self.prefix_sends_itself():
            rows.append((self.prefix_written, "send-prefix"))
        return sorted(rows)

    def prefix_sends_itself(self) -> bool:
        "Whether the prefix pressed twice sends it: no binding of a person's own is on that key."
        return (PREFIX_TABLE, self._prefix) not in self.custom_bindings

    def binding_on(self, key_name: str, table: str = PREFIX_TABLE) -> CustomBinding | None:
        """
        What a key runs, under any name for that key, or None.

        Raises `ValueError` when the name reads as no key at all.
        """
        return self.custom_bindings.get((table, bound_key(key_name)))

    def remove_custom_binding(self, key_name: str, table: str = PREFIX_TABLE) -> None:
        """
        Remove the binding on a key, under any name for that key.

        Raises `ValueError` when the name reads as no key at all.

        :param key_name: Pymux key name, for instance "C-A".
        """
        k = (table, bound_key(key_name))

        if k in self.custom_bindings:
            handler = self.custom_bindings[k].handler
            if handler is not None:
                self.custom_key_bindings.remove(handler)
            del self.custom_bindings[k]

    def mouse(
        self,
        event: MouseEvent,
        location: MouseLocation,
        *,
        pane: Pane | None = None,
        window: Window | None = None,
        status_range: str = "",
        replay: Callable[[], object] | None = None,
    ) -> bool:
        """
        Run the binding on the mouse key this event makes, in place of
        what pymux does with it: True when one ran, and the caller then
        does nothing more.

        Every mouse event over a pane or the status line comes here
        first, bound or not: drags and clicks are counted across
        events. `replay` is what the caller does otherwise, which
        `send-keys -M` runs. Lillecarl/pyterm#1034.
        """
        try:
            client_state = self.pymux.get_client_state()
        except ValueError:
            return False
        clicks = client_state.mouse_clicks
        found = clicks.kind_of(event, location, pane if pane is not None else (window, status_range))
        if found is None:
            return False
        kind, button = found
        replay_here: Callable[[], object] | None = None
        if replay is not None:
            done = replay

            def under_this_client() -> object:
                # `send-keys -M` runs later, in a task of its own.
                with set_app(client_state.app):
                    return done()

            replay_here = under_this_client

        at = MouseAt(key_of(event, kind, button, location), pane, window, status_range, replay_here)
        if kind is MouseKind.SECOND_CLICK:
            self._double_click_later(client_state, at, clicks.second_presses)
        return self._run_mouse(client_state, at)

    def _run_mouse(self, client_state: ClientState, at: MouseAt) -> bool:
        binding = self.custom_bindings.get((client_state.active_key_table, at.key))
        if binding is None:
            return False
        with mouse_at(at):
            binding.run()
        return True

    def _double_click_later(self, client_state: ClientState, at: MouseAt, second_press: int) -> None:
        "tmux's click timer: `DoubleClick` once `CLICK_TIMEOUT` passes with no third press."
        tasks = self.pymux.tasks
        if tasks is None or not any(
            isinstance(key, MouseKey) and key.kind is MouseKind.DOUBLE_CLICK for _table, key in self.custom_bindings
        ):
            return

        async def later() -> None:
            await anyio.sleep(CLICK_TIMEOUT)
            if client_state.mouse_clicks.double_click_due(second_press):
                with set_app(client_state.app):
                    self._run_mouse(client_state, replace(at, key=replace(at.key, kind=MouseKind.DOUBLE_CLICK)))

        tasks.start_soon(later)


class CustomBinding:
    """
    Record for storing a single custom key binding.
    """

    def __init__(
        self,
        handler: Callable[[E], None] | None,
        run: Callable[[], None],
        command: str,
        arguments: list[str],
        written: str,
        *,
        repeat: bool = False,
        note: str | None = None,
    ) -> None:
        #: The prompt_toolkit handler, or None for a mouse key, which `PymuxKeyBindings.mouse` runs.
        self.handler = handler
        self.run = run
        self.command = command
        self.arguments = arguments
        #: The name the person wrote. The binding is not held under it,
        #: so this is what `list-keys` shows and nothing more.
        self.written = written
        self.repeat = repeat
        self.note = note
