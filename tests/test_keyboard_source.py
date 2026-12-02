"""
What pymux tells a pane about the keyboards of its clients.

A pane asks the terminal what it does, and the answer has to hold. Two
flags of the kitty keyboard protocol need a terminal that speaks the
protocol: the event type of a key and the other codes of a key. pymux
makes up what a legacy keyboard cannot send, so a pane keeps both. It
still has to know what the terminal of every client can report: a
keyboard that sends its own key release may not get a second one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pyte.keys.events import FormatOtherKeys, KeyboardFlag
from session import Client

from pymux.core.main import Pymux
from pymux.enums import ExtendedKeys
from pymux.options.client_options import ClientOptions
from pymux.options.options import ALL_SERVER_OPTIONS, SetOptionError
from pymux.style.style import DEFAULT_THEME


class FakeClient(Client):
    "A client, with the mask that its detection found."

    def __init__(self, flags=0):
        super().__init__()
        self.replies.kitty_source_flags = flags


class FakeClientState:
    """
    The client of one connection, on the session of the server.

    `app` is what `get_client_state` matches on, and `None` never
    matches a running application: this client answers for the
    connection and never for the one that asks.
    """

    app = None

    #: A real client state says whether the temporary client of a socket
    #: command holds it, and the keyboard mask walks that: a client
    #: that never attached a terminal must not be counted as one that
    #: reports nothing. Lillecarl/pyterm#422.
    temporary = False

    @property
    def nobody_there(self) -> bool:
        return self.temporary

    terminal_focused = True
    chooser = None
    popups: tuple = ()

    #: What `latest_client` and the portal's scheme read of every
    #: client. Lillecarl/pyterm#814.
    last_used = 0
    theme_in_use = DEFAULT_THEME

    #: What the polkit agent reads of every client when one comes or
    #: goes: a person who may answer, at a terminal. Lillecarl/pyterm#1093.
    read_only = False
    client = SimpleNamespace(web_page=False)

    def __init__(self, session):
        self.session = session
        self.options = ClientOptions()


class FakeScreen:
    def __init__(self):
        self.keyboard_source_flags = 0
        self.synthesize_key_events = False
        self.extended_keys_allowed = True

    def set_keyboard_source(self, flags: int, synthesize: bool, extended_allowed: bool, other_keys_form: int) -> None:
        self.other_keys_form = other_keys_form
        self.keyboard_source_flags = flags
        self.synthesize_key_events = synthesize
        self.extended_keys_allowed = extended_allowed


class FakePane:
    def __init__(self, pane_id):
        self.pane_id = pane_id
        self.screen = FakeScreen()
        self.process = None


def make_pymux(*masks):
    "A pymux with one attached client for each mask."
    pymux = Pymux()
    connections = [FakeClient(mask) for mask in masks]
    pymux._client_states = {connection: FakeClientState(pymux.current_session) for connection in connections}
    return pymux, connections


# ----------------------------------------------------------------------
# The mask of the clients.


def test_no_client_reports_nothing():
    assert Pymux().terminals.keyboard_source_flags() == 0


def test_one_client_reports_what_its_terminal_took():
    pymux, _ = make_pymux(0b11111)
    assert pymux.terminals.keyboard_source_flags() == 0b11111


def test_legacy_client_holds_others_back():
    "A key can come from any client, so only what all of them serve counts."
    pymux, _ = make_pymux(0b11111, 0)
    assert pymux.terminals.keyboard_source_flags() == 0


def test_two_clients_report_what_they_share():
    pymux, _ = make_pymux(0b11111, 0b00011)
    assert pymux.terminals.keyboard_source_flags() == 0b00011


def test_connection_that_never_attached_does_not_count():
    "It runs one command and leaves. No terminal of a user is behind it."
    pymux, _ = make_pymux(0b11111)
    pymux.connections = [*(client.connection for client in pymux._client_states), FakeClient(0).connection]
    assert pymux.terminals.keyboard_source_flags() == 0b11111


def test_client_that_leaves_lets_rest_speak():
    pymux, connections = make_pymux(0b11111, 0)
    assert pymux.terminals.keyboard_source_flags() == 0
    pymux.remove_client(connections[1].connection)
    assert pymux.terminals.keyboard_source_flags() == 0b11111


def test_temporary_client_does_not_hold_the_mask_back():
    """
    The temporary client of a socket command never asked a terminal
    anything, so its report of nothing must not drag the mask of every
    real client down while the command runs. Lillecarl/pyterm#422.
    """
    pymux, connections = make_pymux(0b11111)
    temporary = FakeClient(0)
    pymux._client_states[temporary] = FakeClientState(pymux.current_session)
    pymux._client_states[temporary].temporary = True
    assert pymux.terminals.keyboard_source_flags() == 0b11111

    # And when it leaves, the mask is the same: it never counted.
    pymux.remove_client(temporary.connection)
    assert pymux.terminals.keyboard_source_flags() == 0b11111


# ----------------------------------------------------------------------
# Telling the panes.


def test_every_pane_hears_mask():
    pymux, _ = make_pymux(0b11111, 0b00011)
    panes = [FakePane(1), FakePane(2)]
    for pane in panes:
        pymux.panes_by_id[pane.pane_id] = pane

    pymux.terminals.sync_keyboard_source_flags()
    for pane in panes:
        assert pane.screen.keyboard_source_flags == 0b00011


def test_pane_that_starts_later_hears_it_as_well():
    pymux, _ = make_pymux(0b00110)
    pane = FakePane(1)
    pymux.terminals.tell_pane_about_keyboard(pane)
    assert pane.screen.keyboard_source_flags == 0b00110


def test_client_that_leaves_raises_mask_of_pane():
    pymux, connections = make_pymux(0b11111, 0)
    pane = FakePane(1)
    pymux.panes_by_id[pane.pane_id] = pane
    pymux.terminals.sync_keyboard_source_flags()
    assert pane.screen.keyboard_source_flags == 0

    pymux.remove_client(connections[1].connection)
    assert pane.screen.keyboard_source_flags == 0b11111


def test_pane_without_process_is_no_error():
    "A pane can be told before or after its process. Neither may raise."

    class PaneWithoutProcess:
        pane_id = 1

        @property
        def process(self):
            raise AttributeError("no process yet")

    pymux, _ = make_pymux(0b11111)
    pymux.terminals.tell_pane_about_keyboard(PaneWithoutProcess())  # Does not raise.


def test_screen_that_knows_nothing_about_host_is_no_error():
    "An older ptterm has no such attribute. It then claims what a pane asks."

    class OldScreen:
        __slots__ = ()

    class OldPane:
        pane_id = 1

        def __init__(self):
            self.screen = OldScreen()

    pymux, _ = make_pymux(0b11111)
    pymux.terminals.tell_pane_about_keyboard(OldPane())  # Does not raise.


# ----------------------------------------------------------------------
# The option.


def test_making_up_key_events_is_on_by_default():
    assert Pymux().session_defaults.synthesize_key_events is True


def test_every_pane_hears_option():
    pymux, _ = make_pymux(0)
    pane = FakePane(1)
    pymux.panes_by_id[pane.pane_id] = pane

    pymux.terminals.sync_keyboard_source_flags()
    assert pane.screen.synthesize_key_events is True

    pymux.session_defaults.synthesize_key_events = False
    pymux.terminals.sync_keyboard_source_flags()
    assert pane.screen.synthesize_key_events is False


def test_option_alone_reaches_panes():
    "The mask does not change with it, and the panes still hear it."
    pymux, _ = make_pymux(0b11111)
    pane = FakePane(1)
    pymux.panes_by_id[pane.pane_id] = pane
    pymux.terminals.sync_keyboard_source_flags()

    pymux.session_defaults.synthesize_key_events = False
    pymux.terminals.sync_keyboard_source_flags()
    assert pane.screen.synthesize_key_events is False
    assert pane.screen.keyboard_source_flags == 0b11111


# ----------------------------------------------------------------------
# What pymux asks the terminal of a client for.


def test_pymux_asks_terminal_to_disambiguate():
    """
    A bare Escape is also the first byte of every escape sequence. A
    terminal that disambiguates writes the key as "CSI 27 u" instead,
    which can start nothing. pymux asks for that on its own account,
    and not only when a pane wants it. Lillecarl/pyterm#166.
    """
    assert Pymux().terminals.keyboard_flags_for_client() == KeyboardFlag.DISAMBIGUATE


def test_what_pane_asks_for_reaches_terminal_as_well():
    "One terminal sends the keys of both, so it takes one set of flags."

    class PaneThatAsked:
        class screen:
            kitty_keyboard_flags = KeyboardFlag.REPORT_EVENT_TYPES

    pymux = Pymux()
    pymux.focus.focused_pane = lambda: PaneThatAsked()
    assert pymux.terminals.keyboard_flags_for_client() == (KeyboardFlag.DISAMBIGUATE | KeyboardFlag.REPORT_EVENT_TYPES)


# ----------------------------------------------------------------------
# The escape hatch.


def test_extended_keys_is_on_to_begin_with():
    assert Pymux().options.extended_keys is ExtendedKeys.ON


def test_off_asks_terminal_for_nothing():
    """
    A person attaching with a terminal that claims more than it does
    steps the whole session down, and the client writes
    "CSI = 0 ; 1 u" to put it back in the legacy encoding.
    Lillecarl/pyterm#175.
    """
    pymux, _ = make_pymux(0b11111)
    ALL_SERVER_OPTIONS["extended-keys"].set_value(pymux, "off")

    assert pymux.terminals.keyboard_flags_for_client() == 0


def test_off_tells_every_pane_as_well():
    "Asking the terminal for nothing is half of it. A pane hears too."
    pymux, _ = make_pymux(0b11111)
    pane = FakePane(1)
    pymux.panes_by_id[pane.pane_id] = pane

    ALL_SERVER_OPTIONS["extended-keys"].set_value(pymux, "off")

    assert pane.screen.extended_keys_allowed is False


def test_turning_it_back_on_reaches_panes():
    "The session steps back up without restarting anything."
    pymux, _ = make_pymux(0b11111)
    pane = FakePane(1)
    pymux.panes_by_id[pane.pane_id] = pane
    ALL_SERVER_OPTIONS["extended-keys"].set_value(pymux, "off")

    ALL_SERVER_OPTIONS["extended-keys"].set_value(pymux, "on")

    assert pane.screen.extended_keys_allowed is True
    assert pymux.terminals.keyboard_flags_for_client() == KeyboardFlag.DISAMBIGUATE


def test_extended_keys_format_reaches_every_pane():
    "tmux's `extended-keys-format`: the form a program that never said gets."
    pymux, _ = make_pymux(0b11111)
    pane = FakePane(1)
    pymux.panes_by_id[pane.pane_id] = pane

    ALL_SERVER_OPTIONS["extended-keys-format"].set_value(pymux, "csi-u")

    assert pane.screen.other_keys_form == FormatOtherKeys.CSI_U


def test_always_still_asks_terminal():
    "It changes what a client believes about its terminal, not the flags."
    pymux, _ = make_pymux(0b11111)
    ALL_SERVER_OPTIONS["extended-keys"].set_value(pymux, "always")

    assert pymux.terminals.keyboard_flags_for_client() == KeyboardFlag.DISAMBIGUATE


def test_value_nobody_defines_is_error():
    pymux, _ = make_pymux(0)
    with pytest.raises(SetOptionError):
        ALL_SERVER_OPTIONS["extended-keys"].set_value(pymux, "sometimes")
