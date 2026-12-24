"""
`automatic-rename` names a window after the program of its active pane;
off, the window keeps the name it has, and turning it on again takes
the window back from a name a person gave, as in tmux.
Lillecarl/pyterm#1035.

A pane's own `chosen_name` stands in for the program it runs.
"""

from __future__ import annotations

from types import SimpleNamespace

from prompt_toolkit.application.current import set_app
from test_a_session_on_a_pyte_screen import attached, pymux, rows_of, shows  # noqa: F401 -- a fixture

from pymux.core.pane import Pane
from pymux.core.window_tree import Window
from pymux.options.window_options import _name_follows

_PYMUX = SimpleNamespace(invalidate=lambda: None)


def _window_running(program: str) -> tuple[Window, Pane]:
    window = Window()
    pane = Pane(None)  # type: ignore[arg-type]
    pane.chosen_name = program
    window.root.append(pane)
    window.active_pane = pane
    return window, pane


def test_the_name_follows_the_program():
    window, pane = _window_running("fish")
    assert window.name == "fish"
    pane.chosen_name = "vim"
    assert window.name == "vim"


def test_off_the_window_keeps_its_name():
    window, pane = _window_running("fish")
    window.options.automatic_rename = False
    assert window.name == "fish"

    pane.chosen_name = "vim"
    assert window.name == "fish"

    window.options.automatic_rename = True
    _name_follows(_PYMUX, window)  # type: ignore[arg-type]
    assert window.name == "vim"


#: `ESC k build ST`, then "done", written so that neither word is in the
#: command line the shell echoes.
NAME = "\\033k\\142uild\\033\\\\"
#: `ESC k ST`: an empty name.
NO_NAME = "\\033k\\033\\\\"


async def _shell_writes(pymux, allow_rename: str, names: str) -> tuple[Window, list[str]]:
    'The window after its shell printed `names` and then "done", and the rows the client showed.'
    async with pymux.running(), attached(pymux) as session:
        await shows(session, "$")
        client = pymux.connections[-1].client.state
        with set_app(client.app):
            pymux.handle_command("set-window-option allow-rename %s" % allow_rename)
        (window,) = client.session.arrangement.windows
        window.active_pane.process.write_input("printf '%sd%%sne' o\r" % names)
        await shows(session, "done")
        return window, rows_of(session)


async def test_a_program_cannot_name_its_window_while_allow_rename_is_off(pymux):
    window, rows = await _shell_writes(pymux, "off", NAME)
    assert window.name != "build"
    assert window.options.automatic_rename
    assert not any("build" in row for row in rows), "the name drew as text"


async def test_a_program_names_its_window_while_allow_rename_is_on(pymux):
    "As rename-window does, it turns automatic-rename off. Lillecarl/pyterm#1045."
    window, rows = await _shell_writes(pymux, "on", NAME)
    assert window.name == "build"
    assert not window.options.automatic_rename
    # The status line shows the name; the pane does not.
    assert not any("builddone" in row for row in rows), "the name drew as text"


async def test_an_empty_name_gives_the_window_back_to_the_program(pymux):
    window, _rows = await _shell_writes(pymux, "on", NAME + NO_NAME)
    assert window.options.automatic_rename
    assert window.name != "build"


def test_turning_it_on_drops_a_name_a_person_gave():
    window, _pane = _window_running("fish")
    window.chosen_name = "build"
    window.options.automatic_rename = False
    assert window.name == "build"

    window.options.automatic_rename = True
    _name_follows(_PYMUX, window)  # type: ignore[arg-type]
    assert window.name == "fish"
