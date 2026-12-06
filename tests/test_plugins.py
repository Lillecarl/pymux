"""
A module in `pymux/plugins/` is a command like any other.
Lillecarl/pyterm#531.
"""

from __future__ import annotations

from importlib import import_module

import anyio
import pytest
from prompt_toolkit.application.current import set_app
from pyte.program_status import parse_report
from session import create_session
from test_a_session_on_a_pyte_screen import attached, pymux, shows  # noqa: F401 -- a fixture

from pymux import commands, plugins
from pymux.answer import Answer
from pymux.commands import CommandParser, CommandScope, add_command, add_commands_to, handle_command
from pymux.plugin_api import Host
from pymux.plugins.count_panes import count_panes


async def test_the_example_plugin_runs_as_a_command(pymux):
    async with pymux.running(), attached(pymux) as session:
        await shows(session, "$")

        with set_app(pymux.connections[-1].client.state.app):
            for command in ("split-window", "new-window"):
                if (rest := handle_command(pymux, command)) is not None:
                    await rest
            pymux.answer = Answer()
            pymux.handle_command("count-panes")

        counts = [line.rpartition(" ")[2] for line in "\n".join(pymux.answer.output).splitlines()]
        assert counts == ["2", "1"], pymux.answer.output


async def test_the_host_says_which_pane_a_person_has_in_front(pymux):
    "Only the active pane of the window a client looks at is in front, and not the pane the split left."
    async with pymux.running(), attached(pymux) as session, anyio.create_task_group() as tasks:
        await shows(session, "$")
        with set_app(pymux.connections[-1].client.state.app):
            (first,) = pymux.panes_by_id
            if (rest := handle_command(pymux, "split-window")) is not None:
                await rest
        host = Host(pymux, "test", tasks)
        (second,) = set(pymux.panes_by_id) - {first}
        assert (host.in_front(first), host.in_front(second)) == (False, True)
        tasks.cancel_scope.cancel()


async def test_the_host_lists_what_each_program_last_reported(pymux):
    "Its own record, with no id, and none of the records it keeps under ids."
    async with pymux.running(), attached(pymux) as session, anyio.create_task_group() as tasks:
        await shows(session, "$")
        ((pane_id, pane),) = pymux.panes_by_id.items()
        question = parse_report("state=blocked:kind=question:app=claude-code")
        pane.screen.program_status.take(question)
        pane.screen.program_status.take(parse_report("state=working:id=job:app=claude-code"))
        assert Host(pymux, "test", tasks).program_reports() == {pane_id: question}
        tasks.cancel_scope.cancel()


async def test_list_commands_names_the_plugin():
    async with create_session() as (pymux, state):
        pymux.answer = Answer()

        pymux.handle_command("list-commands")

        assert any(line.startswith("count-panes ") for line in "\n".join(pymux.answer.output).splitlines())


#: A plugin as a person writes one, in their own configuration.
GREET = '''
from pymux.commands import CommandScope, add_command
from pymux.commands.common import answer


def greet_from_home(pymux, args):
    """Say where this command came from."""
    answer(pymux, "hello from home")


def register(subparsers):
    add_command(subparsers, greet_from_home, scope=CommandScope.PROCESS)
'''

#: Two plugins that must not take the others down with them.
BROKEN = "raise RuntimeError('this plugin is broken')\n"
CLASHING = GREET.replace("scope=CommandScope.PROCESS)", 'scope=CommandScope.PROCESS, name="kill-server")')
#: A plugin whose command does not say where it runs.
UNSCOPED = GREET.replace(", scope=CommandScope.PROCESS", "")


#: A target spelled the tmux way with a plain argument, and a command
#: mounted before it: both go.
UNDECLARED = '''
from pymux.commands import CommandScope, add_command


def mounted_first(pymux, args):
    """Mounted before the plugin fails."""


def untargeted(pymux, args):
    """Names a pane without add_target."""


def register(subparsers):
    add_command(subparsers, mounted_first, scope=CommandScope.TARGET)
    add_command(subparsers, untargeted, scope=CommandScope.TARGET).add_argument("-t", metavar="<target-pane>")
'''


def _home(tmp_path, **plugins):
    plugins_dir = tmp_path / "pymux" / "plugins"
    plugins_dir.mkdir(parents=True)
    for name, text in plugins.items():
        (plugins_dir / ("%s.py" % name)).write_text(text)
    return {"XDG_CONFIG_HOME": str(tmp_path)}


async def test_a_plugin_in_the_configuration_directory_runs(tmp_path, monkeypatch):
    environ = _home(tmp_path, greet_runs=GREET)
    monkeypatch.setenv("XDG_CONFIG_HOME", environ["XDG_CONFIG_HOME"])
    monkeypatch.setattr(commands, "_parser_tree", None)

    async with create_session() as (pymux, state):
        pymux.answer = Answer()

        pymux.handle_command("greet-from-home")

        assert pymux.answer.output == ["hello from home"]


def test_a_broken_plugin_is_left_out_and_the_rest_load(tmp_path, caplog):
    environ = _home(
        tmp_path, a_broken=BROKEN, b_clashing=CLASHING, c_greet=GREET, d_undeclared=UNDECLARED, e_unscoped=UNSCOPED
    )
    subparsers = CommandParser(add_help=False).add_subparsers(parser_class=CommandParser)
    for name in commands.MODULES:
        import_module("pymux.commands." + name).register(subparsers)

    plugins.register(subparsers, environ)

    refused = {record.args[0] for record in caplog.records if "failed to load" in record.msg}
    assert refused == {"a_broken", "b_clashing", "d_undeclared", "e_unscoped"}
    assert not {"mounted-first", "untargeted"} & set(subparsers.choices)
    assert not {"mounted-first", "untargeted"} & {action.dest for action in subparsers._choices_actions}
    assert subparsers.choices["kill-server"].get_default("_handler").__module__ == "pymux.commands.kill_server"
    assert "count-panes" in subparsers.choices
    assert "greet-from-home" in subparsers.choices


def test_a_plugin_cannot_take_the_name_of_a_command():
    subparsers = CommandParser(add_help=False).add_subparsers(parser_class=CommandParser)
    add_commands_to(subparsers)

    with pytest.raises(ValueError, match="kill-server"):
        add_command(subparsers, count_panes, scope=CommandScope.SERVER, name="kill-server")
