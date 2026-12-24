"""
Pymux string formatting.

A format string names facts: about the server, and about what the
caller is asking about. `FormatContext` is that question -- the server,
the session, the window, the pane, and the client this is drawn for --
and every variable reads one.

**One object, not four arguments.** A variable that reads a context can
read a fact nobody thought of when it was written: the client arrived
that way, and `#{client_hostname}` is the first variable that needed
something no session, window or pane knows. A renderer can take a
context too, which is what Lillecarl/pyterm#335 is for.
Lillecarl/pyterm#332.
"""

from __future__ import annotations

import os
import re
import socket
from collections.abc import Callable, Iterable
from enum import Enum
from typing import TYPE_CHECKING, NamedTuple

from pyte.mouse import reports_mouse
from pyte.program_status import URGENCY
from pyte.screen import Screen

from pymux import log
from pymux.commands import CommandException
from pymux.connection.rate import frames_per_second, per_second
from pymux.keys.mouse_keys import the_mouse
from pymux.options import user_options
from pymux.polkit.agent import AgentState
from pymux.tags import spelled

if TYPE_CHECKING:
    from pyte.program_status import Report

    from pymux.connection.client import ClientRole
    from pymux.connection.client_state import ClientState
    from pymux.connection.server import ServerConnection
    from pymux.core.main import Pymux
    from pymux.core.meters import Meter
    from pymux.core.pane import Pane
    from pymux.core.session import OwnOptions, Session
    from pymux.core.window_tree import Window
    from pymux.graphics.graphics import ClientGraphics
    from pymux.pipes.base import PipeConnection

__all__ = ["FormatContext", "Language", "format_pymux_string"]


class Language(Enum):
    """
    Which language a string is written in.

    **`SNIFF` is for what a person writes** -- the status line, a
    window status format, a pane title, `display-message`. A string
    holding `{{` or `{%` is a template and anything else is a tmux
    format, so a `.tmux.conf` carried over keeps working and a person
    who wants more does not have to find an option first.

    **`TMUX` is for what a machine reads.** `-F` is a protocol: libtmux
    parses what it answers, libpymux builds its templates out of
    `#{...}`, and `pymux -V` says "tmux 3.4". A listing renders a
    template only when it is asked to, which is what `JINJA` is for.
    Lillecarl/pyterm#335.
    """

    SNIFF = "sniff"
    TMUX = "tmux"
    JINJA = "jinja"


#: What tells a template from a tmux format. jinja2 opens an
#: expression with one and a statement with the other, and neither
#: means anything in a tmux format.
TEMPLATE_MARKS = ("{{", "{%")


def holds_a_template(string: str) -> bool:
    "Whether this string is written in the template language."
    return any(mark in string for mark in TEMPLATE_MARKS)


class FormatContext(NamedTuple):
    """
    What a format variable may read.

    `client` can be missing. A command formats without one --
    `display-message` typed in a pane has no terminal of its own -- and
    tmux answers a `client_` variable with nothing in the same case
    (`ft->c == NULL` in its `format.c`).

    `window` and `pane` are missing for a session that holds no window,
    which `list-sessions` still lists. Each of their variables answers
    nothing there, as tmux's do. Lillecarl/pyterm#812.
    """

    pymux: Pymux
    session: Session
    window: Window | None
    pane: Pane | None
    client: ClientState | None = None

    def the_window(self) -> Window:
        if self.window is None:
            raise Missing("no window")
        return self.window

    def the_pane(self) -> Pane:
        if self.pane is None:
            raise Missing("no pane")
        return self.pane


class Missing(LookupError):
    "A variable of a window or a pane, read for a session that has none."


def _hostname() -> str:
    "The machine this server runs on. (`#H`, `#{host}`.)"
    return socket.gethostname()


def _hostname_short() -> str:
    """
    The same name without its domain. (`#h`, `#{host_short}`.)

    tmux cuts at the first dot, and spells it this way round: `#H` is
    the whole name and `#h` is the short one. `format_cb_host_short` in
    tmux's `format.c`. Lillecarl/pyterm#333.
    """
    return _hostname().split(".")[0]


def format_pymux_string(
    pymux: Pymux,
    string: str,
    window: Window | None = None,
    pane: Pane | None = None,
    session: Session | None = None,
    client: ClientState | None = None,
    language: Language = Language.SNIFF,
    windowless: bool = False,
) -> str:
    """
    Apply pymux string formatting. (Similar to tmux.)
    E.g.  #P is replaced by the index of the active pane.

    We try to stay compatible with tmux, if possible. Both the classic
    `#S`-style symbols and the tmux `#{variable}` syntax are supported.

    What is left out of the caller is read from the server: the session
    of whoever asks, its active window, that window's active pane.

    **A caller that draws for one client passes that client.** Its
    session is what the frame shows, which is right for a status line
    and wrong for a command; and a `client_` variable has nothing else
    to read. Lillecarl/pyterm#325, Lillecarl/pyterm#332.

    `windowless` formats a session that holds no window, with every
    window and pane variable empty, where a command would refuse.
    """
    if session is None:
        session = client.session if client is not None else pymux.current_session

    arrangement = session.arrangement

    if window is None:
        window = arrangement.get_active_window()
    if pane is None and window is not None:
        pane = window.active_pane
    # A command error, so a command that formats on a session with no
    # window yet answers with a message. Lillecarl/pyterm#554.
    if window is None and not windowless:
        raise CommandException("No active window to format for.")
    if pane is None and not windowless:
        raise CommandException("No active pane to format for.")

    return format_in_context(FormatContext(pymux, session, window, pane, client), string, language)


def _find_closing(string: str, start: int) -> int:
    """
    The `}` that closes the `#{` before `start`, or -1 when none does.

    A nested `#{` opens one that must close first, so the depth counts
    both. The index a caller passes is the character just past the
    opening `#{`.
    """
    depth = 1
    i = start
    n = len(string)
    while i < n:
        if string[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        elif string[i] == "#" and i + 1 < n and string[i + 1] == "{":
            depth += 1
            i += 1
        i += 1
    return -1


def _split_arguments(string: str) -> list[str]:
    "Every argument, split on the commas that are not inside a `#{...}`."
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    n = len(string)
    while i < n:
        char = string[i]
        if char == "#" and i + 1 < n and string[i + 1] == "{":
            depth += 1
            i += 1
        elif char == "}" and depth:
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(string[start:i])
            start = i + 1
        i += 1
    parts.append(string[start:])
    return parts


def _is_true(value: str) -> bool:
    """
    Whether a conditional reads a value as true.

    tmux answers the else for an empty value and for the string "0", and
    the then for everything else (`format_is_true` in its `format.c`). So
    a variable that reads "0" takes the else and one that reads anything
    else takes the then.
    """
    return value != "" and value != "0"


def _evaluate_condition(context: FormatContext, condition: str) -> str:
    """
    What a conditional reads as its condition.

    **A bare name is a variable and anything else is a format.** tmux
    looks the condition up as a name first (`format_find`), and expands
    it only when that fails; an expansion that changes nothing means the
    condition resolved to nothing, which is false (`format.c`). So
    `#{?client_flags,...}` reads the variable of that name and
    `#{?#{==:a,b},...}` reads the comparison.
    """
    handler = tmux_variables.get(condition)
    if handler is not None:
        try:
            return str(handler(context))
        except Exception:
            return ""
    expanded = _format_variables(context, condition)
    if expanded == condition:
        return ""
    return expanded


def _expand_variable(context: FormatContext, content: str) -> str:
    "One `#{...}`, with the braces already taken off."
    if content.startswith("?"):
        args = _split_arguments(content[1:])
        i = 0
        while i < len(args):
            if i + 1 == len(args):
                # A last argument with no condition after it pairs the
                # one before, so it is the else.
                return _format_variables(context, args[i])
            if _is_true(_evaluate_condition(context, args[i])):
                return _format_variables(context, args[i + 1])
            i += 2
        return ""

    if content.startswith("==:") or content.startswith("!=:"):
        equal = content.startswith("==:")
        left, right = ([*_split_arguments(content[3:]), "", ""])[:2]
        same = _format_variables(context, left) == _format_variables(context, right)
        return "1" if same == equal else "0"

    if user_options.is_user_option(content):
        return user_options.find(context.pymux, content, context.session, context.window, context.pane) or ""

    handler = tmux_variables.get(content)
    if handler is None:
        return ""
    try:
        return str(handler(context))
    except Exception:
        return ""


def _format_variables(context: FormatContext, string: str) -> str:
    """
    Expand every `#{...}`, the conditional and the comparisons included.

    **The whole language, and not a name at a time.** `#{?cond,then,else}`
    holds commas and further `#{...}` in its branches, and `#{==:a,b}`
    holds a comma between its two sides, so a regular expression that
    reads one name cannot parse either. This walks the string and takes a
    branch as far as its own braces reach. Lillecarl/pyterm#471.
    """
    if "#{" not in string:
        return string

    out: list[str] = []
    i = 0
    n = len(string)
    while i < n:
        start = string.find("#{", i)
        if start == -1:
            out.append(string[i:])
            break
        out.append(string[i:start])
        end = _find_closing(string, start + 2)
        if end == -1:
            # Nothing closes it. tmux prints the rest as it stands.
            out.append(string[start:])
            break
        out.append(_expand_variable(context, string[start + 2 : end]))
        i = end + 1
    return "".join(out)


def format_in_context(
    context: FormatContext,
    string: str,
    language: Language = Language.SNIFF,
) -> str:
    "Apply the formatting to a question that is already complete."
    if language is Language.JINJA or (language is Language.SNIFF and holds_a_template(string)):
        # Here, and not at the top of the file: a `pymux list-sessions`
        # that formats no template must not pay for importing jinja2.
        from . import jinja

        return jinja.render(context, string)

    # Date/time formatting. The clock that test-mode pins runs here
    # as well, so a formatted status line holds still too.
    if "%" in string:
        try:
            string = context.pymux.displayed_now().strftime(string)
        except ValueError:  # strftime format ends with raw %
            string = "<ValueError>"

    # Apply '#' formatting.
    for symbol, handler in symbol_variables.items():
        if symbol in string:
            try:
                answer = handler(context)
            except Missing:
                answer = ""
            string = string.replace(symbol, answer)

    # Apply `#{...}` formatting. (tmux syntax.)
    return _format_variables(context, string)


# ---------------------------------------------------------------------
# The `#X` symbols.
#
# Three of them do not answer what the `#{name}` of the same fact
# answers, and the difference is on purpose. Each one is a status line
# that must not jump or go blank, and each is noted where it is.
# ---------------------------------------------------------------------


def _symbol_pane_index(context: FormatContext) -> str:
    try:
        return "%s" % (context.the_window().get_pane_index(context.the_pane()),)
    except ValueError:
        # A pane that is not in this window. "/" holds the column that
        # a number held; `#{pane_index}` answers nothing instead.
        return "/"


def _symbol_window_name(context: FormatContext) -> str:
    # A window with no name keeps its place in the status line.
    return context.the_window().name or "(noname)"


def marks_of(options: OwnOptions, windows: Iterable[Window]) -> str:
    """
    The symbols of the marks any of `windows` carries, in tmux's order:
    activity, bell, silence, then pymux's notification.
    Lillecarl/pyterm#769.
    """
    return "".join(
        symbol
        for mark, symbol in (
            ("activity", options.activity_symbol),
            ("bell", options.bell_symbol),
            ("silence", options.silence_symbol),
            ("notified", options.notification_symbol),
        )
        if any(getattr(window, mark) for window in windows)
    )


def window_marks(options: OwnOptions, window: Window) -> str:
    "The symbols of one window's marks."
    # Every window of every status line asks, every frame, and almost
    # none carry a mark: the keystroke budget sees the generator.
    if not (window.activity or window.bell or window.silence or window.notified):
        return ""
    return marks_of(options, (window,))


def _symbol_window_flags(context: FormatContext) -> str:
    arrangement = context.session.arrangement
    window = context.the_window()
    # tmux's order: the marks before the current mark, the zoom after.
    marks = window_marks(context.session.options, window)
    # The progress follows the flags, so tmux's `#I:#W#F` shows it: a
    # conditional in the default format cost every frame 6% more parsing.
    # Lillecarl/pyterm#790.
    progress = _window_progress(context)
    z = ("Z" if window.zoom else "") + (" " + progress if progress else "")

    if window == arrangement.get_active_window():
        return marks + "*" + z
    if window == arrangement.get_previous_active_window():
        return marks + "-" + z
    # One column wide either way, so the windows beside this one do
    # not move when it becomes the current one. `#{window_flags}`
    # answers the flags alone.
    return marks + z + ("" if progress else " ")


def _symbol_pane_id(context: FormatContext) -> str:
    return "%s" % (context.the_pane().pane_id,)


def _symbol_window_index(context: FormatContext) -> str:
    return "%s" % (context.the_window().index,)


def _symbol_session_name(context: FormatContext) -> str:
    return context.session.name


def _symbol_pane_title(context: FormatContext) -> str:
    return context.the_pane().screen.titles.window


#: The `#X` symbols, in the order they are applied. `##` is last, so
#: that the symbols above it are read first.
symbol_variables: dict[str, Callable[[FormatContext], str]] = {
    "#D": _symbol_pane_id,
    "#F": _symbol_window_flags,
    "#H": lambda context: _hostname(),
    "#I": _symbol_window_index,
    "#P": _symbol_pane_index,
    "#S": _symbol_session_name,
    "#T": _symbol_pane_title,
    "#W": _symbol_window_name,
    "#h": lambda context: _hostname_short(),
    "##": lambda context: "#",
}


# ---------------------------------------------------------------------
# The `#{name}` variables.
# ---------------------------------------------------------------------


def _pane_pid(context: FormatContext) -> str:
    "PID of the process running in the pane."
    # A backend that has no number to give says so with `None`: a
    # program at the other end of an ssh connection runs somewhere
    # else, and one that has not started has no id yet.
    pid = context.the_pane().process.backend.pid
    return str(pid) if pid else ""


def _program_status(context: FormatContext) -> Report | None:
    "The most urgent OSC 7501 record of the pane. A window pane holds none."
    statuses = getattr(context.the_pane().screen, "program_status", None)
    return statuses.most_urgent() if statuses is not None else None


def _pane_current_command(context: FormatContext) -> str:
    "Name of the command running in the pane."
    name = context.the_pane().process.get_name()
    if name:
        return os.path.basename(name)
    return ""


def _pane_current_path(context: FormatContext) -> str:
    return context.the_pane().current_path()


def compact_path(path: str, home: str) -> str:
    """
    A path the way fish's `prompt_pwd` writes it at its defaults: the
    home as `~`, each directory but the last cut to one character, a
    dot kept with it. `/home/me/.config/fish` is `~/.c/fish`.
    """
    if home and home != "/" and (path == home or path.startswith(home.rstrip("/") + "/")):
        path = "~" + path[len(home.rstrip("/")) :]
    return re.sub(r"(\.?[^/])[^/]*/", r"\1/", path)


def _pane_current_path_compact(context: FormatContext) -> str:
    return compact_path(_pane_current_path(context), os.path.expanduser("~"))


def _history_size(context: FormatContext) -> str:
    "Number of lines in the history."
    pane = context.the_pane()
    return str(min(context.session.options.history_limit, pane.screen.line_offset + pane.process.sy))


def _pane_active(context: FormatContext) -> str:
    return "1" if context.the_window().active_pane == context.the_pane() else "0"


def _pane_index(context: FormatContext) -> str:
    try:
        return str(context.the_window().get_pane_index(context.the_pane()))
    except ValueError:
        return ""


def _window_active(context: FormatContext) -> str:
    return "1" if context.the_window() == context.session.arrangement.get_active_window() else "0"


def _window_flags(context: FormatContext) -> str:
    arrangement = context.session.arrangement
    window = context.the_window()
    marks = window_marks(context.session.options, window)
    z = "Z" if window.zoom else ""

    if window == arrangement.get_active_window():
        return marks + "*" + z
    if window == arrangement.get_previous_active_window():
        return marks + "-" + z
    return marks + z


def _window_progress(context: FormatContext) -> str:
    "The progress of the active pane, or else of the first pane that says one. Lillecarl/pyterm#790."
    # Every window of every frame asks; the walk waits for a pane to say one.
    if not context.pymux.progressing:
        return ""
    window = context.the_window()
    for pane in [window.active_pane, *window.panes]:
        if pane is not None and pane.progress.state:
            return pane.progress.shown()
    return ""


def _window_program_state(context: FormatContext) -> str:
    """
    The most urgent OSC 7501 state of the window's panes, so two agents in
    one window show the one that needs the person. Lillecarl/pyterm#933.
    """
    most: Report | None = None
    for pane in context.the_window().panes:
        statuses = getattr(pane.screen, "program_status", None)
        record = statuses.most_urgent() if statuses is not None else None
        if record is not None and (most is None or URGENCY.index(record.state) < URGENCY.index(most.state)):
            most = record
    return most.state if most is not None else ""


def _window_bell_flag(context: FormatContext) -> str:
    return "1" if context.the_window().bell else "0"


def _window_activity_flag(context: FormatContext) -> str:
    return "1" if context.the_window().activity else "0"


def _window_silence_flag(context: FormatContext) -> str:
    return "1" if context.the_window().silence else "0"


def _window_notification_flag(context: FormatContext) -> str:
    return "1" if context.the_window().notified else "0"


def _session_alerts(context: FormatContext) -> str:
    "tmux's list of the marked windows: index and marks, by commas."
    options = context.session.options
    return ",".join(
        "%s%s" % (window.index, marks)
        for window in context.session.arrangement.windows
        if (marks := window_marks(options, window))
    )


def _pane_bell_flag(context: FormatContext) -> str:
    return "1" if context.the_pane().bell else "0"


def _window_panes(context: FormatContext) -> str:
    return str(len(context.the_window().panes))


def _window_name(context: FormatContext) -> str:
    return context.the_window().name or ""


def _window_index(context: FormatContext) -> str:
    return str(context.the_window().index)


def _window_id(context: FormatContext) -> str:
    return "@%s" % (context.the_window().window_id,)


def _pane_id(context: FormatContext) -> str:
    return "%s%s" % (tmux_pane_id_prefix(), context.the_pane().pane_id)


def tmux_pane_id_prefix() -> str:
    "Paned IDs are formatted like tmux: `%<id>`."
    return "%"


def _session_id(context: FormatContext) -> str:
    "Session ID, the way tmux spells one: `$<number>`."
    return "$%s" % (context.session.session_id,)


def _session_attached(context: FormatContext) -> str:
    "Number of clients attached to this session."
    return str(len([client for client in context.pymux.clients if client.session is context.session]))


def _session_windows(context: FormatContext) -> str:
    return str(len(context.session.arrangement.windows))


def _socket_path(context: FormatContext) -> str:
    return context.pymux.socket_name or ""


def _pid(context: FormatContext) -> str:
    return str(os.getpid())


def _server_log(context: FormatContext) -> str:
    "The file this server logs to; empty when it logs to none. Lillecarl/pyterm#49."
    return str(log.logfile() or "")


def _polkit_agent(context: FormatContext) -> str:
    "Whether the polkit agent serves, and why not when it does not: `refused: <polkitd's words>`. Lillecarl/pyterm#1095."
    agent = context.pymux.polkit
    # `reason` outlives the no it explains, so only a no shows it.
    if agent.reason and agent.state in (AgentState.UNAVAILABLE, AgentState.REFUSED):
        return "%s: %s" % (agent.state, agent.reason)
    return str(agent.state)


def _version(context: FormatContext) -> str:
    from pymux import __version__

    return __version__


def _created(context: FormatContext) -> str:
    return str(int(context.pymux.created))


def _client_of(context: FormatContext) -> ClientRole | None:
    """
    The client this is drawn for, when there is one.

    A command formats without a client and answers nothing, which is
    what tmux does when its own client is NULL.
    """
    client = context.client
    return client.client if client is not None else None


def _mouse_any_flag(context: FormatContext) -> str:
    "Whether the pane's program asked for mouse reports, of any kind."
    screen = context.the_pane().screen
    return "1" if isinstance(screen, Screen) and reports_mouse(screen) else "0"


def _pane_mode(context: FormatContext) -> str:
    """
    The name of what is drawn over this pane's program, or nothing.

    tmux keeps a stack of modes and answers the topmost one
    (`format_cb_pane_mode` in its `format.c`), and names them
    `copy-mode` and `clock-mode` (`window-copy.c`, `window-clock.c`).
    pymux has those two. **Clock mode is the topmost of the pair**: the
    clock draws in place of the pane whether or not copy mode is open,
    which `layout.py` decides.

    **Copy mode is the client's**, where tmux's is the pane's, so the
    answer is for the client the string is formatted for. A command over
    the socket has none a person sits at, and the answer is for the
    client `copy-mode` opens for then. Lillecarl/pyterm#472.
    """
    pane = context.the_pane()
    if pane.clock_mode:
        return "clock-mode"
    client = context.client
    if client is None or client.temporary:
        client = context.pymux.the_client_to_tell()
    if client is not None and pane.is_copying_for(client.app):
        return "copy-mode"
    return ""


def _client_prefix(context: FormatContext) -> str:
    """
    Whether this client waits for the key after the prefix.

    tmux reads it off the client's key table: "1" when the table is not
    the client's default one (`format_cb_client_prefix`). pymux holds
    the same fact in one flag on the client.
    """
    client = context.client
    if client is None:
        return ""
    return "1" if client.has_prefix else "0"


def _client_key_table(context: FormatContext) -> str:
    """
    Which table the client's next key is read from.

    tmux names the default `root` and moves the client to `prefix`
    until it reads one key (`server_client_get_key_table` and
    `server-client.c`). A mode puts its own named table there for as
    long as it lasts, and a prefix pressed inside a mode sits on top
    of it for one key. Lillecarl/pyterm#396.
    """
    client = context.client
    if client is None:
        return ""
    return client.active_key_table


def _client_hostname(context: FormatContext) -> str:
    """
    The machine the client this is drawn for runs on.

    **tmux has no such variable**, because every tmux client is on the
    server's machine. pymux reaches a server over ssh, so `#{host}` is
    the server's answer and this is the other one. The client reports
    it when it attaches. Lillecarl/pyterm#289, Lillecarl/pyterm#332.
    """
    client = _client_of(context)
    return client.hostname if client is not None else ""


def _client_name(context: FormatContext) -> str:
    """
    What a person calls this client, and what `-t` selects it by.

    The chosen name when somebody set one, and the derived one
    otherwise. **This variable keeps its meaning either way**: it is
    what `list-clients` prints first on a line and what `-t` takes, so
    a format string written before names were choosable still says the
    thing a person can paste into a command. Lillecarl/pyterm#342.
    """
    client = context.client
    chosen = client.options.name if client is not None else ""
    return chosen or _client_tty(context)


def _client_tty(context: FormatContext) -> str:
    """
    The machine and the terminal this client draws on, which pymux
    derives and nobody can change.

    **Not tmux's `#{client_tty}`, which is a bare `/dev/pts/7`.** A
    path alone names a terminal that two machines both have, and a
    pymux client can be on another machine: `ServerConnection.name`
    says why the machine is always in front of it.
    Lillecarl/pyterm#337, Lillecarl/pyterm#342.
    """
    client = _client_of(context)
    return client.connection.name if client is not None else ""


def _client_created(context: FormatContext) -> str:
    """
    When this client attached, as a whole number of seconds.

    tmux's own `#{client_created}`, and the thing that tells two runs
    of one terminal apart: a reattach from the same window takes the
    same name and a later time.
    """
    client = _client_of(context)
    return str(int(client.created)) if client is not None else ""


def _client_activity(context: FormatContext) -> str:
    "When a person last pressed a key or used the mouse at this client, in seconds. tmux's own."
    client = _client_of(context)
    return str(int(client.activity)) if client is not None else ""


def _client_id(context: FormatContext) -> str:
    client = _client_of(context)
    return client.client_id if client is not None else ""


def _client_termname(context: FormatContext) -> str:
    "What the client says its terminal is. (`TERM`, as it reported it.)"
    client = _client_of(context)
    return client.colors.term if client is not None else ""


def _client_width(context: FormatContext) -> str:
    client = _client_of(context)
    return str(client.connection.size.columns) if client is not None else ""


def _client_height(context: FormatContext) -> str:
    client = _client_of(context)
    return str(client.connection.size.rows) if client is not None else ""


def _client_cell(side: Callable[[ClientGraphics], int]) -> Callable[[FormatContext], str]:
    "One side of the client's cell in pixels, as tmux 3.4 names it; nothing until the terminal answered."

    def answer(context: FormatContext) -> str:
        client = _client_of(context)
        if client is None or not client.graphics.cell_size_known:
            return ""
        return str(side(client.graphics))

    return answer


def _client_bytes(count: Callable[[PipeConnection], int]) -> Callable[[FormatContext], str]:
    """
    What the wire carried to this client or from it, after zstd: the
    bytes a metered link pays for. Not tmux's. Lillecarl/pyterm#679.
    """

    def bytes_of(context: FormatContext) -> str:
        client = _client_of(context)
        return str(count(client.connection.pipe_connection)) if client is not None else ""

    return bytes_of


def _shown(context: FormatContext, name: str, read: Callable[[], str]) -> str:
    """
    A meter's reading, noted on the frame that draws it, so the next
    sample that would read differently redraws it (`Meters.sample`).
    Lillecarl/pyterm#996.
    """
    if context.client is None:
        return read()
    return context.client.app.shows_meter(name, read)


def _client_rate(rate: Callable[[ServerConnection], Meter], name: str) -> Callable[[FormatContext], str]:
    """
    The same bytes per second over the last few seconds, in a unit
    that fits (`pymux.connection.rate`). For a person; a script reads the counts.
    Lillecarl/pyterm#680.
    """

    def rate_of(context: FormatContext) -> str:
        client = _client_of(context)
        if client is None:
            return ""
        meter = rate(client.connection)
        return _shown(context, name, lambda: per_second(meter.rate))

    return rate_of


def _link_rate(down: bool) -> Callable[[FormatContext], str]:
    """
    Bytes a second over the links this server dialled to mirror other
    servers, after zstd: what crosses the network to show a mirrored
    pane. `client_rate_down` counts this server's feed to its own client
    instead, which redraws a pane uncompressed.
    """

    def rate_of(context: FormatContext) -> str:
        peers = context.pymux.peers
        meter = peers.rate_down if down else peers.rate_up
        return _shown(context, "link_rate_down" if down else "link_rate_up", lambda: per_second(meter.rate))

    return rate_of


def _client_fps(context: FormatContext) -> str:
    """
    The frames a second this client gets that draw more than the clock
    and the meters, over the last few seconds. A status line shows it
    where a template puts it. Lillecarl/pyterm#598.
    """
    client = _client_of(context)
    if client is None:
        return ""
    meter = client.pacing.rate_frames
    return _shown(context, "client_fps", lambda: frames_per_second(meter.rate))


def _client_window_fps(context: FormatContext) -> str:
    """
    The window panes' frames a second this client gets, the same way;
    empty while none draws. They go out apart from the frames
    `#{client_fps}` counts, which a video in a Wayland pane does not
    move.
    """
    client = _client_of(context)
    if client is None:
        return ""
    meter = client.pacing.rate_window_frames
    return _shown(context, "client_window_fps", lambda: frames_per_second(meter.rate) if meter.rate else "")


def _client_readonly(context: FormatContext) -> str:
    "Whether this client only watches. tmux spells it the same way."
    client = context.client
    return "1" if client is not None and client.read_only else "0"


def _client_flags(context: FormatContext) -> str:
    """
    What is true of this client, comma separated.

    The shape of tmux's `server_client_get_flags`
    (`server-client.c:3131`), with the two flags pymux has. It is the
    only way to read either one back, because `list-clients` has no
    line of its own for them. The default format wraps it in brackets
    with `#{?client_flags,...}`, so a plain client reads none.
    Lillecarl/pyterm#469, Lillecarl/pyterm#471.
    """
    client = context.client
    if client is None:
        return ""

    flags = []
    if client.read_only:
        flags.append("read-only")
    if client.ignore_size:
        flags.append("ignore-size")
    return ",".join(flags)


#: Mapping of tmux `#{variable}` names. Variables that pymux doesn't know
#: resolve to an empty string. (libtmux requires all fields of its format
#: template to be present, but it ignores the empty ones.)
tmux_variables: dict[str, Callable[[FormatContext], str]] = {
    # Pane.
    "pane_id": _pane_id,
    "pane_index": _pane_index,
    "pane_active": _pane_active,
    "pane_width": lambda c: str(c.the_pane().process.sx),
    "pane_height": lambda c: str(c.the_pane().process.sy),
    "pane_title": lambda c: c.the_pane().screen.titles.window,
    "pane_pid": _pane_pid,
    "pane_current_command": _pane_current_command,
    "pane_current_path": _pane_current_path,
    "pane_current_path_compact": _pane_current_path_compact,
    "pane_start_path": _pane_current_path,
    # What the shell says of where it runs: OSC 7 and iTerm2's RemoteHost
    # and ShellIntegrationVersion. Lillecarl/pyterm#786.
    "pane_current_host": lambda c: c.the_pane().current_host or "",
    "pane_current_user": lambda c: c.the_pane().current_user or "",
    "pane_shell": lambda c: c.the_pane().shell or "",
    "pane_progress": lambda c: c.the_pane().progress.shown(),
    # OSC 7501: the most urgent of what the pane's program says it is
    # doing, and the line it said with it. Lillecarl/pyterm#929.
    "pane_program_state": lambda c: r.state if (r := _program_status(c)) is not None else "",
    "pane_program_message": lambda c: (r.msg_text or "") if (r := _program_status(c)) is not None else "",
    "pane_dead": lambda c: "1" if c.the_pane().process.is_terminated else "0",
    # Read off the mode, and not off copy mode alone: tmux counts the
    # whole stack (`format_cb_pane_in_mode`), so a pane showing the
    # clock is in a mode too.
    "pane_in_mode": lambda c: "1" if _pane_mode(c) else "0",
    "pane_mode": _pane_mode,
    "alternate_on": lambda c: "1" if getattr(c.the_pane().screen, "in_alternate_screen", False) else "0",
    # The mouse event a binding on a mouse key runs for. Lillecarl/pyterm#1034.
    "mouse_any_flag": _mouse_any_flag,
    "mouse_pane": lambda c: "%%%d" % m.pane.pane_id if (m := the_mouse()) is not None and m.pane is not None else "",
    "mouse_status_range": lambda c: m.status_range if (m := the_mouse()) is not None else "",
    "pane_synchronized": lambda c: "1" if c.the_window().options.synchronize_panes else "0",
    # "Has anything happened in this pane?", as one number to compare.
    # It only goes up, and a difference says something may have changed
    # rather than how much. `Pane.revision` says what moves it.
    # Lillecarl/pyterm#389.
    "pane_revision": lambda c: str(c.the_pane().revision),
    # Not tmux's: which pane of the window rang. Lillecarl/pyterm#503.
    "pane_bell_flag": _pane_bell_flag,
    "session_alerts": _session_alerts,
    # Not tmux's: the tags of `set-tag`, as `--tag` takes them, and a
    # dictionary in a template. Lillecarl/pyterm#764.
    "pane_tags": lambda c: spelled(c.the_pane().tags),
    "history_size": _history_size,
    "history_limit": lambda c: str(c.session.options.history_limit),
    # Window.
    "window_id": _window_id,
    "window_index": _window_index,
    "window_name": _window_name,
    "window_active": _window_active,
    "window_flags": _window_flags,
    # `#F`: the flags with the progress after them, padded so the window
    # list does not move. Lillecarl/pyterm#962.
    "window_status_flags": _symbol_window_flags,
    "window_progress": _window_progress,
    "window_program_state": _window_program_state,
    "window_bell_flag": _window_bell_flag,
    "window_activity_flag": _window_activity_flag,
    "window_silence_flag": _window_silence_flag,
    "window_notification_flag": _window_notification_flag,
    "window_panes": _window_panes,
    "window_width": lambda c: str(c.the_pane().process.sx),
    "window_height": lambda c: str(c.the_pane().process.sy),
    "window_tags": lambda c: spelled(c.the_window().tags),
    # Session.
    "session_id": _session_id,
    "session_name": lambda c: c.session.name,
    "session_attached": _session_attached,
    "session_windows": _session_windows,
    "session_path": lambda c: c.pymux.original_cwd,
    "session_created": lambda c: str(int(c.session.created)),
    "session_tags": lambda c: spelled(c.session.tags),
    # Client.
    "client_name": _client_name,
    "client_tty": _client_tty,
    "client_created": _client_created,
    "client_activity": _client_activity,
    # Not tmux's: the token a client keeps across reattaches to a
    # restarted server. Lillecarl/pyterm#401.
    "client_id": _client_id,
    "client_hostname": _client_hostname,
    "client_prefix": _client_prefix,
    "client_key_table": _client_key_table,
    "client_termname": _client_termname,
    "client_width": _client_width,
    "client_height": _client_height,
    "client_cell_width": _client_cell(lambda graphics: graphics.cell_width),
    "client_cell_height": _client_cell(lambda graphics: graphics.cell_height),
    "client_readonly": _client_readonly,
    "client_flags": _client_flags,
    "client_bytes_down": _client_bytes(lambda pipe: pipe.bytes_out),
    "client_bytes_up": _client_bytes(lambda pipe: pipe.bytes_in),
    "client_rate_down": _client_rate(lambda connection: connection.rate_down, "client_rate_down"),
    "client_rate_up": _client_rate(lambda connection: connection.rate_up, "client_rate_up"),
    "link_bytes_down": lambda c: str(c.pymux.peers.bytes_down),
    "link_bytes_up": lambda c: str(c.pymux.peers.bytes_up),
    "link_rate_down": _link_rate(down=True),
    "link_rate_up": _link_rate(down=False),
    "client_fps": _client_fps,
    "client_window_fps": _client_window_fps,
    "client_session": lambda c: c.client.session.name if c.client else "",
    # Server.
    "socket_path": _socket_path,
    "pid": _pid,
    "server_log": _server_log,
    "polkit_agent": _polkit_agent,
    "version": _version,
    "start_time": _created,
    "host": lambda c: _hostname(),
    "hostname": lambda c: _hostname(),
    "host_short": lambda c: _hostname_short(),
    "history_bytes": lambda c: "0",
}
