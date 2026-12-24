"""
The format variables that a driver reads.

`format_pymux_string` answers an exception with an empty string. So a
variable that raises looks exactly like one that has nothing to say,
and a broken variable can sit there for as long as nobody looks.
`pane_synchronized` did: it took two arguments where every other takes
four.
"""

from __future__ import annotations

import pytest

from pymux import log
from pymux.connection.client_state import ClientState
from pymux.format import (
    FormatContext,
    compact_path,
    format_pymux_string,
    symbol_variables,
    tmux_variables,
)
from pymux.polkit.agent import AgentState


def _context(pymux, client=None) -> FormatContext:
    session = pymux.current_session
    window = session.arrangement.get_active_window()
    return FormatContext(pymux, session, window, window.active_pane, client)


@pytest.mark.parametrize("name", sorted(tmux_variables))
async def test_no_variable_raises(pymux, name):
    "Call the handler itself, not the formatter that swallows for it."
    tmux_variables[name](_context(pymux))


@pytest.mark.parametrize("symbol", sorted(symbol_variables))
async def test_no_symbol_raises(pymux, symbol):
    "The `#X` spellings read the same context, and are asked the same."
    symbol_variables[symbol](_context(pymux))


async def test_variable_that_nobody_knows_is_empty(pymux):
    assert format_pymux_string(pymux, "#{not_a_variable}") == ""


async def test_several_variables_in_one_string(pymux):
    answer = format_pymux_string(pymux, "#{session_name}:#{window_index}")
    assert answer.split(":")[0] == pymux.session_name


async def test_the_server_log_is_the_file_it_logs_to(pymux, monkeypatch, tmp_path):
    "Lillecarl/pyterm#49."
    monkeypatch.setattr(log, "logfile", lambda: tmp_path / "server.log")
    assert format_pymux_string(pymux, "#{server_log}") == str(tmp_path / "server.log")
    monkeypatch.setattr(log, "logfile", lambda: None)
    assert format_pymux_string(pymux, "#{server_log}") == ""


async def test_the_polkit_agent_says_why_it_does_not_serve(pymux):
    "Lillecarl/pyterm#1095."
    agent = pymux.polkit
    agent.state, agent.reason = AgentState.REFUSED, "an agent is already registered"
    assert format_pymux_string(pymux, "#{polkit_agent}") == "refused: an agent is already registered"
    # The reason outlives its no: off says nothing more.
    agent.state = AgentState.OFF
    assert format_pymux_string(pymux, "#{polkit_agent}") == "off"


async def test_the_hostname_is_spelled_the_way_tmux_spells_it(pymux, monkeypatch):
    """
    `#H` is the whole name and `#h` is the name without its domain.
    That is round this way in tmux (`format.c`: "host" is H and
    "host_short" is h), and pymux had `#h` answering the whole name and
    no `#H` at all. Lillecarl/pyterm#333.
    """
    monkeypatch.setattr("socket.gethostname", lambda: "dynhetz.example.net")

    assert format_pymux_string(pymux, "#H") == "dynhetz.example.net"
    assert format_pymux_string(pymux, "#h") == "dynhetz"
    assert format_pymux_string(pymux, "#{host}") == "dynhetz.example.net"
    assert format_pymux_string(pymux, "#{host_short}") == "dynhetz"


async def test_a_hostname_with_no_domain_is_itself(pymux, monkeypatch):
    monkeypatch.setattr("socket.gethostname", lambda: "dynhetz")

    assert format_pymux_string(pymux, "#h") == "dynhetz"
    assert format_pymux_string(pymux, "#H") == "dynhetz"


async def test_the_client_is_what_a_client_variable_reads(pymux):
    """
    `#{client_hostname}` is the machine the client runs on, which only
    a client can say: `#{host}` here is the server's own, and over ssh
    those are two machines. Lillecarl/pyterm#289, Lillecarl/pyterm#332.
    """

    class Role:
        hostname = "buildbox-3"

    class Client:
        client = Role()
        session = pymux.current_session

    assert format_pymux_string(pymux, "#{client_hostname}", client=Client()) == "buildbox-3"


async def test_a_client_variable_with_no_client_is_empty(pymux):
    "A command formats without one, and tmux answers nothing there too."
    assert format_pymux_string(pymux, "#{client_hostname}") == ""


async def test_the_mode_over_a_pane_is_named_the_way_tmux_names_it(pymux):
    """
    `#{pane_mode}` is the name of what is drawn over the program, and
    tmux's names are `copy-mode` and `clock-mode`. Lillecarl/pyterm#365.
    """
    pane = _context(pymux).pane

    assert format_pymux_string(pymux, "#{pane_mode}") == ""

    pane.clock_mode = True
    assert format_pymux_string(pymux, "#{pane_mode}") == "clock-mode"


async def test_a_pane_showing_the_clock_is_in_a_mode(pymux):
    """
    `#{pane_in_mode}` read copy mode alone, so a pane drawing the clock
    answered "0" while `#{pane_mode}` named one. tmux counts the whole
    stack of modes (`format_cb_pane_in_mode`). Lillecarl/pyterm#365.
    """
    pane = _context(pymux).pane

    assert format_pymux_string(pymux, "#{pane_in_mode}") == "0"

    pane.clock_mode = True
    assert format_pymux_string(pymux, "#{pane_in_mode}") == "1"


async def test_the_current_path_is_where_the_pane_says_it_is(pymux):
    """
    A shell reports its directory on every prompt, and a new pane starts
    there. `#{pane_current_path}` read the process table alone, so
    `split-window -c "#{pane_current_path}"` started somewhere else.
    Lillecarl/pyterm#500.
    """
    _context(pymux).pane.current_directory = "/reported"

    assert format_pymux_string(pymux, "#{pane_current_path}") == "/reported"


async def test_where_the_shell_runs_is_what_it_said(pymux):
    "OSC 7 and iTerm2's RemoteHost and ShellIntegrationVersion. Lillecarl/pyterm#786."
    assert format_pymux_string(pymux, "#{pane_current_host}|#{pane_current_user}|#{pane_shell}") == "||"
    pane = _context(pymux).pane
    pane.current_host, pane.current_user, pane.shell = "far", "deploy", "fish"
    assert format_pymux_string(pymux, "#{pane_current_host}|#{pane_current_user}|#{pane_shell}") == "far|deploy|fish"


async def test_the_program_state_is_the_most_urgent_record(pymux):
    "OSC 7501: blocked outranks working. Lillecarl/pyterm#929."
    asked = "#{pane_program_state}|#{pane_program_message}"
    assert format_pymux_string(pymux, asked) == "|"
    screen = _context(pymux).pane.screen
    screen.osc("7501", "state=working")
    screen.osc("7501", "state=blocked:id=worker:msg=QXBwcm92ZT8")
    assert format_pymux_string(pymux, asked) == "blocked|Approve?"


async def test_a_window_shows_the_most_urgent_state_of_its_panes(pymux):
    "Two agents in one window: the window list names the one that needs the person. Lillecarl/pyterm#933."
    from run_commands import said

    from pymux.options.session_options import WINDOW_STATUS

    first = _context(pymux).pane.screen
    await said(pymux, "split-window -v")
    second = _context(pymux).pane.screen
    assert second is not first
    plain = format_pymux_string(pymux, "#I:#W#F")
    first.osc("7501", "state=idle")
    assert format_pymux_string(pymux, WINDOW_STATUS) == plain
    second.osc("7501", "state=working")
    assert format_pymux_string(pymux, WINDOW_STATUS) == plain + " working"
    first.osc("7501", "state=blocked")
    assert format_pymux_string(pymux, "#{window_program_state}") == "blocked"
    assert format_pymux_string(pymux, WINDOW_STATUS) == plain + " blocked"


@pytest.mark.parametrize(
    ("path", "compact"),
    [
        ("/home/me/Code/pyterm", "~/C/pyterm"),
        ("/home/me", "~"),
        ("/home/me/.config/fish", "~/.c/fish"),
        ("/home/meme/x", "/h/m/x"),
        ("/nix/store", "/n/store"),
        ("/", "/"),
        ("", ""),
    ],
)
def test_a_compact_path_is_the_one_fish_prompts_with(path, compact):
    assert compact_path(path, "/home/me") == compact


async def test_the_compact_path_reads_the_current_path(pymux, monkeypatch):
    monkeypatch.setenv("HOME", "/home/me")
    _context(pymux).pane.current_directory = "/home/me/Code/pyterm"

    assert format_pymux_string(pymux, "#{pane_current_path_compact}") == "~/C/pyterm"


async def test_the_prefix_a_client_holds_is_a_format(pymux):
    """
    `#{client_prefix}` says the client waits for the key after the
    prefix, and `#{client_key_table}` names the table that key is read
    from. tmux spells the two tables `root` and `prefix`, and a mode
    puts its own name there for as long as it lasts.
    Lillecarl/pyterm#365. Lillecarl/pyterm#396.
    """

    class Client:
        session = pymux.current_session
        has_prefix = False
        key_tables = []
        active_key_table = ClientState.active_key_table

    client = Client()

    assert format_pymux_string(pymux, "#{client_prefix}", client=client) == "0"
    assert format_pymux_string(pymux, "#{client_key_table}", client=client) == "root"

    client.has_prefix = True

    assert format_pymux_string(pymux, "#{client_prefix}", client=client) == "1"
    assert format_pymux_string(pymux, "#{client_key_table}", client=client) == "prefix"

    client.has_prefix = False
    client.key_tables = ["pane-management"]

    assert format_pymux_string(pymux, "#{client_key_table}", client=client) == ("pane-management")


async def test_a_prefix_with_no_client_is_empty(pymux):
    "Not '0'. tmux answers nothing when it has no client to read."
    assert format_pymux_string(pymux, "#{client_prefix}") == ""
    assert format_pymux_string(pymux, "#{client_key_table}") == ""


async def test_id_reads_as_target(pymux):
    "A caller passes these straight back as `-t`."
    assert format_pymux_string(pymux, "#{pane_id}").startswith("%")
    assert format_pymux_string(pymux, "#{window_id}").startswith("@")
    assert format_pymux_string(pymux, "#{session_id}") == "$0"


async def test_a_conditional_reads_a_value_the_way_tmux_reads_it(pymux):
    """
    `#{?cond,then,else}` takes the then for a value that is neither
    empty nor "0", and the else otherwise. Lillecarl/pyterm#471.
    """
    assert format_pymux_string(pymux, "#{?pane_active,yes,no}") == "yes"
    assert format_pymux_string(pymux, "#{?pane_in_mode,yes,no}") == "no"
    assert format_pymux_string(pymux, "#{?not_a_variable,yes,no}") == "no"


async def test_a_conditional_with_no_else_answers_nothing(pymux):
    """
    tmux's `list-clients` wraps the flags only when a client has some,
    and the else is what leaves a plain client's line alone.
    Lillecarl/pyterm#471.
    """
    assert format_pymux_string(pymux, "#{?not_a_variable,(}") == ""
    assert format_pymux_string(pymux, "#{?pane_active,(}") == "("


async def test_a_comparison_is_a_condition(pymux):
    "`#{==:a,b}` and `#{!=:a,b}` answer 1 or 0. Lillecarl/pyterm#471."
    assert format_pymux_string(pymux, "#{==:a,a}") == "1"
    assert format_pymux_string(pymux, "#{==:a,b}") == "0"
    assert format_pymux_string(pymux, "#{!=:a,b}") == "1"


async def test_a_branch_may_hold_a_comma_and_another_variable(pymux):
    """
    The comma inside a comparison belongs to it and not to the
    conditional around it, and a branch formats a variable of its own.
    Lillecarl/pyterm#471.
    """
    template = "#{?#{==:#{pane_active},1},it is #{pane_index},no}"

    assert format_pymux_string(pymux, template) == "it is 0"


async def test_a_bare_condition_is_a_variable_name_and_not_a_literal(pymux):
    """
    tmux looks the condition up as a name, so `#{?1,...}` names a
    variable called "1" and is false, while `#{?#{==:1,1},...}` is the
    comparison that is true. Lillecarl/pyterm#471.
    """
    assert format_pymux_string(pymux, "#{?1,yes,no}") == "no"
    assert format_pymux_string(pymux, "#{?#{==:1,1},yes,no}") == "yes"


async def test_a_comparison_reads_literals_and_needs_a_hash_for_a_variable(pymux):
    """
    A comparison operand is text unless it is written `#{...}`, so a
    bare name compares as itself. Lillecarl/pyterm#471.
    """
    assert format_pymux_string(pymux, "#{==:session_name,#{session_name}}") == "0"
    assert format_pymux_string(pymux, "#{==:#{session_name},#{session_name}}") == "1"


async def test_the_flags_of_a_client_are_bracketed_only_when_it_has_some(pymux):
    """
    tmux's `LIST_CLIENTS_TEMPLATE` ends with this shape, so a client
    with flags reads the flags and a plain one reads nothing.
    Lillecarl/pyterm#471.
    """
    template = "#{?client_flags,(,}#{client_flags}#{?client_flags,),}"

    assert format_pymux_string(pymux, template) == ""

    class Client:
        session = pymux.current_session
        read_only = True
        ignore_size = False

    assert format_pymux_string(pymux, template, client=Client()) == "(read-only)"
