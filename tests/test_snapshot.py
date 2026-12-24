"""
A snapshot holds every saved field, and loads back to the same tables.

Lillecarl/pyterm#401.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import shutil
import sys
from typing import Any, ClassVar, override

import anyio
import apsw
import ptterm.control
import pytest
from fairclock import anyio as fair_anyio
from prompt_toolkit.application.current import set_app
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.data_structures import Size
from prompt_toolkit.selection import SelectionState, SelectionType
from ptyhost.backends.posix import PosixBackend
from pyte.freeze import freeze
from pyte.keep import Keep
from pyte.page import RowMark
from session import once
from test_a_session_on_a_pyte_screen import attached, settled, shows
from test_every_attribute_has_a_fate import declared, live_objects

from pymux.commands.wait_for import WaitChannel
from pymux.core.main import Pymux
from pymux.core.snapshot.read import Program, Takeover, load, source_files_of, start
from pymux.core.snapshot.schema import SNAPSHOT_VERSION, WRITES, SnapshotError, panes_of
from pymux.core.snapshot.write import Snapshot, fds_of, save, values_of
from pymux.core.upgrade import welcome_back
from pymux.core.window_tree import LayoutTypes
from pymux.enums import (
    AudioFrame,
    Chooser,
    ClientAudio,
    Clipboard,
    FileTransfer,
    ForwardMode,
    MessageRow,
    NotificationPopups,
    WindowCodec,
    WindowScroll,
    WindowSize,
)
from pymux.jobs.feed import JobFeed
from pymux.jobs.pipes import JobPipes
from pymux.keys.actions import Origin, started_by
from pymux.notify.notifications import Urgency
from pymux.options import tables
from pymux.options.client_options import ClientOptions
from pymux.options.options import Scope
from pymux.options.server_options import ServerOptions
from pymux.options.session_options import SessionOptions
from pymux.query import ask


@pytest.fixture
def pymux():
    mux = Pymux()
    mux.options.test_mode = True
    try:
        yield mux
    finally:
        for pane in list(mux.panes_by_id.values()):
            if not pane.process.is_terminated:
                pane.process.kill()


def _class(name: str) -> type:
    module, _, qualname = name.rpartition(".")
    return getattr(importlib.import_module(module), qualname)


@pytest.mark.parametrize("name", sorted(WRITES))
def test_a_snapshot_writes_every_saved_field(name):
    saved = {attribute for attribute, fate in declared(_class(name)).items() if fate == Keep.SAVED}
    writes = WRITES[name]

    assert writes == saved, "saved and not written: %s; written and not saved: %s" % (
        sorted(saved - writes),
        sorted(writes - saved),
    )


@dataclasses.dataclass(frozen=True, slots=True)
class _ExampleRow:
    TABLE: ClassVar[str] = "examples"
    KEY: ClassVar[tuple[str, ...]] = ("owner_id", "name")
    CHECKS: ClassVar[tuple[str, ...]] = ("count >= 0",)
    owner_id: int = dataclasses.field(metadata=tables.column(references="owners(owner_id)"))
    name: str
    note: str | None
    kind: str = dataclasses.field(metadata=tables.column(check="kind IN ('a', 'b')"))
    value: Any
    count: int = 0
    seen: str | None = tables.shown()


def test_a_row_class_declares_its_table():
    "Lillecarl/pyterm#773."
    assert tables.create_table(_ExampleRow) == (
        "CREATE TABLE examples(\n"
        "  owner_id INTEGER NOT NULL REFERENCES owners(owner_id),\n"
        "  name TEXT NOT NULL,\n"
        "  note TEXT,\n"
        "  kind TEXT NOT NULL CHECK (kind IN ('a', 'b')),\n"
        "  value,\n"
        "  count INTEGER NOT NULL DEFAULT 0,\n"
        "  PRIMARY KEY (owner_id, name),\n"
        "  CHECK (count >= 0)\n"
        ");\n"
    )


def test_a_shown_column_comes_after_every_stored_one():
    "The snapshot reads a row back by position, and leaves the shown columns to their defaults."
    for row in tables.ROWS:
        names = [field.name for field in dataclasses.fields(row)]
        stored = [field.name for field in tables.stored_fields(row)]
        assert names[: len(stored)] == stored, row.TABLE


async def test_every_class_with_a_saved_field_is_written(pymux):
    "A class the walk finds and nothing in `WRITES` names would be lost whole."
    async with pymux.running(), attached(pymux) as session:
        await shows(session, "$")
        named = WRITES.keys()
        missing = set()
        for one in live_objects(pymux):
            cls = type(one)
            names = {"%s.%s" % (base.__module__, base.__qualname__) for base in cls.__mro__}
            if Keep.SAVED in declared(cls).values() and not names & named:
                missing.add("%s.%s" % (cls.__module__, cls.__qualname__))
        assert not missing, sorted(missing)


def test_a_path_that_needs_quoting_saves_and_loads(pymux, tmp_path):
    path = tmp_path / "a b?c#d%e.sqlite"
    save(pymux, path)
    load(Pymux(), path)


def test_a_crashed_saves_journal_does_not_reach_the_next_save(pymux, tmp_path):
    path = tmp_path / "snapshot.sqlite"
    stale = tmp_path / "snapshot.sqlite.partial-journal"
    stale.write_bytes(b"not a journal")
    save(pymux, path)
    assert not stale.exists()
    assert _rows(path, "SELECT count(*) FROM sessions") == [(1,)]


def test_a_snapshot_is_private_from_its_first_byte(pymux, tmp_path):
    written = Snapshot(tmp_path / "snapshot.sqlite")
    try:
        assert written.partial.stat().st_mode & 0o777 == 0o600
        written.write(pymux)
        written.finish()
    except BaseException:
        written.abandon()
        raise
    assert (tmp_path / "snapshot.sqlite").stat().st_mode & 0o777 == 0o600


def test_a_loaded_server_adopts_the_listener_it_names(pymux, tmp_path):
    pymux.serving.listen_on_socket(str(tmp_path / "server.sock"))
    path = tmp_path / "snapshot.sqlite"
    save(pymux, path)

    fresh = Pymux()
    fd = load(fresh, path)
    assert fd == pymux.listener.socket.fileno()
    assert fresh.socket_name == pymux.socket_name
    fresh.serving.adopt_listener(fd)
    # One fd, and the old server's object is the one that closes it.
    fresh.listener.socket.detach()

    other = Pymux()
    other.serving.listen_on_socket(str(tmp_path / "other.sock"))
    read, write = os.pipe()
    try:
        for wrong in (other.listener.socket.fileno(), read):
            with pytest.raises(OSError):
                fresh.serving.adopt_listener(wrong)
            os.fstat(wrong)  # a refusal leaves the fd to its owner
    finally:
        other.listener.close()
        os.close(read)
        os.close(write)
    pymux.listener.close()


def _dump(path) -> dict[str, list]:
    "Every table's definition and its rows, in the order the rows sort."
    db = apsw.Connection(str(path))
    try:
        return {
            name: [sql, sorted(db.execute("SELECT * FROM %s" % name).fetchall(), key=repr)]
            for name, sql in db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name")
        }
    finally:
        db.close()


def _rows(path, sql: str) -> list[tuple]:
    db = apsw.Connection(str(path))
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def _vary_what_no_command_reaches(pymux, client_state) -> None:
    """
    Give every field a value a fresh object does not have, so a load
    that forgot one cannot pass by writing the default back.
    """
    first, second = pymux.sessions
    stacked, strip, _viewing = first.arrangement.windows
    pane = stacked.panes[0]
    pane.chosen_name = "named"
    pane.clock_mode = True
    pane.current_directory = "/srv"
    pane.current_host = "far"
    pane.current_user = "deploy"
    pane.shell = "fish"
    pane.shell_integration_version = "14"
    pane.command_zone = "C"
    pane.last_exit_status = 2
    pane.bell = True
    pane.screen.mark_row(RowMark.PROMPT)
    pane.user_vars = {"badge": "on", "role": "build"}
    pane.tags = {"agent": "a1", "bare": None, "empty": ""}
    strip.panes[0].user_vars = {"badge": "off"}
    strip.panes[0].tags = {"agent": "a2"}
    pane.user_options = {"@attn": "1", "@role": "build"}
    strip.panes[0].user_options = {"@attn": "0"}
    strip.panes[0].screen.mark_row(RowMark.PROMPT | RowMark.OUTPUT)

    stacked.zoom = True
    stacked.options.synchronize_panes = True
    stacked.manual_size = Size(rows=30, columns=100)
    stacked.unwatched_size = Size(rows=33, columns=111)
    stacked.options.window_size = WindowSize.LARGEST
    stacked.previous_selected_layout = LayoutTypes.TILED
    stacked.options.frame_rate = 60
    stacked.options.pane_title_format = " #T "
    stacked.options.pane_message_row = MessageRow.COVER
    stacked.options.pane_message_format = " #{pane_program_message} "
    stacked.frame_rate_set = True
    stacked.options.wayland_scale = "auto*1.5"
    stacked.options.window_codec = WindowCodec.VP9
    stacked.options.monitor_bell = False
    stacked.bell = True
    stacked.options.monitor_activity = False
    stacked.options.monitor_silence = 30
    stacked.options.monitor_notification = False
    stacked.options.pane_base_index = 1
    stacked.options.window_status_separator = " | "
    stacked.options.display_panes_time = 250
    stacked.options.allow_rename = True
    stacked.activity = stacked.silence = stacked.notified = True
    stacked.tags = {"role": "logs"}
    strip.tags = {"role": "build", "bare": None}
    stacked.user_options = {"@theme": "dark"}
    strip.user_options = {"@theme": "light", "@pinned": "yes"}
    strip.set_column_width(strip.root[0], 0.75)
    strip.set_column_width(strip.root[1], 0.5)
    strip.root.set_weight(strip.root[1], 2)
    stacked.set_column_width(stacked.root, 0.4)

    first.default_size = Size(rows=40, columns=120)
    first.environment["ALSO"] = "this"
    second.environment["ONLY"] = "there"
    first.tags = {"owner": "person"}
    second.tags = {"owner": "agent", "bare": None}
    first.user_options = {"@flavour": "mocha"}
    second.user_options = {"@flavour": "latte", "@plugin": "tpm"}
    second.arrangement.base_index = 0
    second.arrangement.renumber_windows = True
    first.options.status_right = "first's own"
    # The second holds a value of its own for every option, so each
    # column differs between the two rows.
    for each in SessionOptions.DECLARED.values():
        setattr(second.options, each.attribute, getattr(second.options, each.attribute))
    # The server's, which every session shares; frame-rate and the
    # pane formats come from commands below.
    defaults = {
        "synchronize_panes": True,
        "monitor_bell": False,
        "monitor_activity": False,
        "monitor_silence": 30,
        "monitor_notification": False,
        "strip": True,
        "window_size": WindowSize.LATEST,
        "wayland_scale": "2",
        "window_codec": WindowCodec.VP9,
    }
    pymux.window_defaults.update(defaults)
    pymux.set_by_hand["window_defaults"].update(defaults)
    assert second.arrangement.window_defaults is pymux.window_defaults
    pymux.global_environment["UNSET"] = None
    pymux.hidden_environment.update(SECRET="kept", TOKEN="also")
    pymux.user_options[Scope.SESSION]["@plugin"] = "tmux-plugins/tpm"
    pymux.user_options[Scope.WINDOW]["@theme"] = "dark"
    pymux.set_by_hand["user_options"].update({"session @plugin", "window @theme"})
    pymux.options.set_clipboard = Clipboard.ON
    pymux.options.forward_mode = ForwardMode.ASK
    pymux.options.job_ttl = 60
    pymux.options.action_log_limit = 10
    pymux.options.default_terminal = "screen"
    pymux.set_by_hand["options"].update(
        {"set_clipboard", "forward_mode", "job_ttl", "action_log_limit", "default_terminal"}
    )

    client_state.previous_session = second
    (elsewhere,) = second.arrangement.windows
    second.arrangement._active_window_for_cli[client_state.app] = elsewhere
    first.arrangement._window_history_for_cli[client_state.app] = [strip]
    pymux.named_buffers = {"one": "first text", "two": "second\ntext"}
    pymux.clipboard.set_data(ClipboardData("copied", SelectionType.LINES))
    pymux.prompt_history.append_string("rename-window a")
    pymux.prompt_history.append_string("rename-window b")
    pymux.message_log.extend(["said once", "said twice"])
    pymux.hooks.commands = {"after-new-window": ["display-message new", "display-panes"], "pane-died": ["kill-pane"]}
    pymux.key_bindings_manager.add_custom_binding("F5", "display-message", ["it's F5"], table="root")
    pymux.key_bindings_manager.add_custom_binding("x", "kill-pane", [])
    pymux.key_bindings_manager.add_custom_binding("H", "resize-pane", ["-L", "5"], repeat=True, note="Wider left")
    pymux.key_bindings_manager.note_who_bound("H", "prefix", by_hand=True)
    pymux.set_by_hand["hooks"].update(pymux.hooks.commands)
    pymux.key_bindings_manager.note_who_bound("F5", "root", by_hand=True)
    pymux.key_bindings_manager.note_who_bound("x", "prefix", by_hand=True)
    # The mode a client below sits in.
    pymux.key_bindings_manager.add_custom_binding("Up", "resize-pane", ["-U"], table="resize")
    pymux.key_bindings_manager.note_who_bound("Up", "resize", by_hand=True)

    # Copy mode, for this client. Not the shell, which the round trip
    # types into.
    with set_app(client_state.app):
        for place, copying in enumerate(strip.panes[:2]):
            copying.terminal.enter_copy_mode().buffer.cursor_position = place
        strip.panes[1].terminal.copy_view.buffer.selection_state = SelectionState(0, SelectionType.LINES)

    signalled, held = WaitChannel(), WaitChannel()
    signalled.woken = True
    held.locked = True
    pymux.wait_channels = {"done": signalled, "turn": held}

    center = pymux.notification_center
    center.add("built", "all green", Urgency.LOW, pane.pane_id)
    center.add("deploy", "", Urgency.CRITICAL, None)
    center.add_osc99(strip.panes[0].pane_id, "i=half:d=0:p=body;still coming")
    center._records = [record._replace(at=1000.0 + n) for n, record in enumerate(center._records)]
    center._records[0] = center._records[0]._replace(seen_at=1500.0)
    pymux.notifications.outgoing(pane.pane_id, "i=one;first")
    pymux.notifications.outgoing(strip.panes[0].pane_id, "i=two:a=report,-focus;second")
    # Unfinished, so not on the terminals yet: no look closes it.
    pymux.notifications.outgoing(pane.pane_id, "i=three:d=0;partial")

    client_state.options.name = "desk"
    client_state.options.full_screen = True
    client_state.options.theme = "grey"
    client_state.options.frames_in_flight = 2
    client_state.options.bytes_in_flight = 16384
    client_state.options.notification_popups = NotificationPopups.ON
    client_state.options.notification_popup_seconds = 9.0
    pymux.returning_clients["gone"] = {
        "session_id": second.session_id,
        "previous_session_id": None,
        "windows": {second.session_id: (None, elsewhere.window_id)},
        "connected": 1000.5,
        "settings": {
            "last_used": client_state.last_used + 1,
            "read_only": True,
            "ignore_size": True,
            "message": "job 2 exited 4",
        },
        "options": values_of(
            ClientOptions(
                name="phone",
                swap_light_and_dark_colors=True,
                window_scroll=WindowScroll.NOTCH,
                browser_program="chromium",
                browser_profile="work",
                audio=ClientAudio.PLAYBACK,
                audio_rtt_multiplier=3.0,
                audio_frame=AudioFrame.MS_20,
                audio_speaker_bitrate=256,
                audio_microphone_bitrate=24,
                file_transfer=FileTransfer.PYMUX,
            )
        ),
        "modes": {
            "has_prefix": True,
            "key_tables": ["resize"],
            "confirmations": [["Kill the pane?", "kill-pane"]],
            "prompt": ["(rename)", "rename-window '%%'", "half typ"],
            "command": None,
            "popup": None,
            "menu": None,
            "chooser": "choose_window",
            "choose_window_index": 1,
            "choose_window_command": "select-window -t '%%'",
            "choose_window_filter": "sl",
            "chooser_return_to": [second.session_id, elsewhere.window_id],
        },
    }
    # Opening a chooser closes a menu, so the menu is another client's.
    pymux.returning_clients["away"] = {
        "session_id": first.session_id,
        "previous_session_id": second.session_id,
        "windows": {},
        "connected": None,
        "settings": {},
        "options": values_of(ClientOptions()),
        "modes": {
            "has_prefix": False,
            "key_tables": [],
            "confirmations": [],
            "prompt": None,
            "command": "kill-ses",
            "popup": None,
            "menu": ["Do", [["a", "again", "display-message again"]]],
            "chooser": None,
            "choose_window_index": 0,
            "choose_window_command": "",
            "choose_window_filter": "",
            "chooser_return_to": None,
        },
    }


#: A table that holds one row, so no column of it can vary.
ONE_ROW = {"server_options", "session_defaults", "window_defaults"}

#: Tables only a link to another server fills. The upgrade tests in
#: `test_a_server_mirrors_a_server.py` take them through a snapshot.
LINKED = {"peer_copies", "peer_places"}

#: Tables only a Wayland compositor fills. The upgrade tests in
#: `test_wayland_server.py` take them through a snapshot.
WAYLAND = set(tables.WAYLAND_TABLES)

#: Columns that hold one value in every row however the server is used.
CONSTANT = {
    ("counters", "value"),  # five counters, and two of them may agree
    # This server forks every pane here; `_Copied` writes the other value.
    ("pane_programs", "parent"),
}


async def _run_jobs(pymux) -> None:
    "Jobs that differ in every column a snapshot writes, and one that runs on."
    jobs = pymux.jobs
    for command, directory, tags, pty in (
        ("printf out; printf err >&2", None, [("build", None), ("session", "agent")], False),
        # The environment below is the whole of it, with no PATH.
        (
            '%s -c \'import sys; print("x" * 10**6); print("y" * 10**6, file=sys.stderr); sys.exit(3)\''
            % sys.executable,
            "/",
            [("big", "yes")],
            False,
        ),
        ("true", "/no/such/directory", [], True),
        # Forgotten below: the next id is past it all the same.
        ("true", None, [], False),
    ):
        job = jobs.submit(command, directory, tags, {"WHO": command}, pty)
        await jobs.supervise(job)
    jobs._forget(job)
    # These run past the snapshot: one on a terminal, one on pipes.
    # Lillecarl/pyterm#558.
    for pty in (True, False):
        running = jobs.submit("echo started; exec sleep 60", None, [("long", None)], dict(os.environ), pty)
        pymux.tasks.start_soon(jobs.supervise, running)
        await once(lambda running=running: b"started" in running.kept("stdout"), 10.0, "a running job never printed")
    # Questions kept, and seeds taken away, which must stay away.
    jobs.save_query("mine", "SELECT id FROM jobs WHERE pty = 1", None)
    jobs.save_query("theirs", "SELECT id FROM jobs WHERE pty = 0", "the pipes")
    assert jobs.forget_query("running")
    assert jobs.forget_query("failed")


async def _questions_of(pymux) -> list[tuple]:
    "What a question answers about the kept questions."
    return (await ask(pymux, "SELECT name, sql, description FROM saved_queries ORDER BY name", {}, 0, 0)).rows


def _copy_modes_of(pymux) -> list:
    "What the returning client reads the history of, as its record says."
    for connection in pymux.connections:
        if connection.client.client_id == "returning":
            return connection.client.state.modes()["copying"]
    return pymux.returning_clients["returning"]["modes"]["copying"]


def _bindings_of(pymux) -> dict:
    return {
        key: (binding.written, binding.command, binding.arguments, binding.repeat, binding.note)
        for key, binding in pymux.key_bindings_manager.custom_bindings.items()
    }


def _jobs_of(pymux) -> list[tuple]:
    return [
        (job.job_id, job.command, job.returncode, job.error, job.tags, job.kept("stdout"), job.kept("stderr"))
        for job in pymux.jobs.listing()
    ]


def _constant_columns(path) -> list[tuple[str, str]]:
    "Every column that holds one value across a table of several rows."
    db = apsw.Connection(str(path))
    try:
        found = []
        for table in tables.TABLES:
            if table in ONE_ROW or table in LINKED or table in WAYLAND:
                continue
            if db.execute("SELECT count(*) FROM %s" % table).fetchone()[0] < 2:
                found.append((table, "(fewer than two rows)"))
                continue
            for column in [row[1] for row in db.execute("PRAGMA table_info(%s)" % table)]:
                distinct = db.execute(
                    "SELECT count(DISTINCT coalesce(%s, 'NULL')) FROM %s" % (column, table)
                ).fetchone()[0]
                if distinct < 2 and (table, column) not in CONSTANT:
                    found.append((table, column))
        return found
    finally:
        db.close()


def _text(pane) -> str:
    screen = pane.terminal.terminal_control.screen
    return "\n".join(line.text for line in screen.page.text_lines(0, screen.max_y))


def _streams(pymux) -> dict[int, str]:
    "Each pane's parser state, as the snapshot writes it, by pane id."
    return {
        int(pane.pane_id): json.dumps(freeze(pane.terminal.terminal_control.stream).root)
        for pane in panes_of(pymux)
        if not isinstance(pane.process, JobFeed)
    }


def _viewers_of(pymux) -> dict:
    "Each pane that views a job, by the job's id."
    return {pane.process.job.job_id: pane for pane in pymux.panes_by_id.values() if isinstance(pane.process, JobFeed)}


def _window_count(pymux) -> int:
    return sum(len(session.arrangement.windows) for session in pymux.sessions)


def _pane_count(pymux) -> int:
    return sum(len(window.panes) for session in pymux.sessions for window in session.arrangement.windows)


async def test_a_snapshot_loads_back_to_the_same_tables_and_programs(pymux, tmp_path, monkeypatch):
    # The open sequence the alternate pane ends on has to last until the
    # save. A pane drops one after 5 s, and under six suites at once the
    # save came later than that. Lillecarl/pyterm#1000.
    monkeypatch.setattr(ptterm.control, "_GROUND_TIMEOUT", 3600)
    alternate = tmp_path / "alternate.sh"
    alternate.write_text("printf '%s\\r\\n\\033[?1049h\\033[31mALT\\033[0m\\033[3'\nsleep 60\n" % ("wrapped " * 20))
    pymux.socket_name = str(tmp_path / "server.sock")
    async with pymux.running(), attached(pymux) as session:
        await shows(session, "$")
        await _run_jobs(pymux)
        connection = pymux.connections[-1]
        # The web viewer here sends no id; a terminal client does.
        connection.client.client_id = "returning"
        with set_app(connection.client.state.app):
            for command in (
                "split-window -v",
                "split-window -v",
                "resize-pane -U 3",
                # The resized pane leaves its weight behind: an entry
                # outlives the child it was written for.
                "kill-pane",
                "split-window -h",
                "rename-window built",
                # A program that wraps a row on the first page, then
                # stops on the alternate one, in colour and mid-sequence.
                "split-window -h 'sh %s'" % alternate,
                "set-option -g status-left left",
                "set-environment -g WHERE here",
                "set-environment ONLY session",
                "set-window-option -g frame-rate 10",
                "set-window-option -g pane-title-format ' #T '",
                "set-window-option -g pane-message-row off",
                "set-window-option -g pane-message-format ' #{pane_program_message} '",
                "new-window",
                "set-window-option strip on",
                "split-window -h",
                "select-pane -L",
                "new-window",
                "unlink-window",
                # A pane that views a finished job, and one that views a
                # job running on, of other sizes. Lillecarl/pyterm#717.
                "new-window",
                "view-job -k 2",
                "split-window -v",
                "view-job -k 5",
                "resize-pane -U 2",
                "split-window -h",
                "display-popup -w 40 -h 10 -T pop 'sleep 60'",
                # Every window takes the -g values, the second session's
                # too, so one window holds its own. Lillecarl/pyterm#971.
                "set-window-option pane-title-format ' mine '",
                "set-window-option pane-message-format ' mine '",
                "new-session -d -s second",
            ):
                windows = _window_count(pymux)
                panes = _pane_count(pymux)
                pymux.handle_command(command)
                if command == "new-window":
                    # A window is made on a later turn, and a screen that
                    # sat still for `settled` under load did not wait for
                    # it: `unlink-window` then took the strip instead.
                    # Lillecarl/pyterm#666.
                    await once(lambda: _window_count(pymux) > windows, 10.0, "the new window never came")
                elif command.startswith("split-window"):
                    # So is a pane: the strip had one column when the
                    # test set the width of its second. Lillecarl/pyterm#666.
                    await once(lambda: _pane_count(pymux) > panes, 10.0, "the new pane never came")
                elif command.startswith("view-job"):
                    viewed = int(command.split()[-1])
                    await once(lambda: viewed in _viewers_of(pymux), 10.0, "the viewer never came")
                await settled(session, 0.1)
        # A still screen is not the alternate pane's program writing: under
        # load it had not started, every pane's parser sat at rest, and
        # `pane_programs.stream` held one value. Its one printf leaves it
        # on ALT and mid-sequence together. Lillecarl/pyterm#1000.
        await once(
            lambda: any("ALT" in _text(pane) for pane in panes_of(pymux) if not isinstance(pane.process, JobFeed)),
            10.0,
            "the alternate pane never wrote",
        )
        (alternate_pane,) = [
            pane for pane in panes_of(pymux) if not isinstance(pane.process, JobFeed) and "ALT" in _text(pane)
        ]
        # And its last bytes, which draw nothing, so no still screen waits for them.
        await once(
            lambda: alternate_pane.terminal.terminal_control.stream._pending,
            10.0,
            lambda: "the alternate pane is not mid-sequence: %s" % (_streams(pymux),),
        )
        await settled(session)
        _vary_what_no_command_reaches(pymux, connection.client.state)
        jobs = _jobs_of(pymux)
        questions = await _questions_of(pymux)

        first = tmp_path / "first.sqlite"
        # What each pane's parser held as it was saved, for the failure below.
        streams_at_save = _streams(pymux)
        save(pymux, first)
        shell = pymux.sessions[0].arrangement.windows[0].panes[0]
        before = _text(shell)

        # What an upgrade does to the old server: its programs go on, and
        # it no longer reads them.
        for pane in panes_of(pymux):
            if not isinstance(pane.process, JobFeed):
                pane.process.backend.pause_reading()
        pymux.jobs.pause_reading()

        # The new server takes a copy of every fd the snapshot names. The
        # old one stays each program's parent, so each one's end is seen
        # here and its code is not.
        fresh = Pymux()
        fresh.options.test_mode = True
        fresh.socket_name = pymux.socket_name
        second = tmp_path / "second.sqlite"
        try:
            async with fresh.running():
                # `resume` reads the defaults and the file first.
                fresh.configure()
                load(fresh, first, _Copied())
                save(fresh, second)
                await start(fresh)
                assert _jobs_of(fresh) == jobs
                # The jobs run on under the new server, which can end them.
                adopted = [job for job in fresh.jobs.listing() if not job.is_done]
                assert [job.pty for job in adopted] == [True, False]
                for job in adopted:
                    assert fresh.jobs.kill(job)
                    with fair_anyio.fail_after(10):
                        await fresh.jobs.wait(job)
                    assert (job.returncode, job.kept("stdout")) == (None, b"started\n")
                # Each viewer replays its job, and says once how it ended.
                viewers = _viewers_of(fresh)
                for job_id, ended in ((2, "[job 2 exited 3]"), (5, "[job 5 exited None]")):
                    with fair_anyio.fail_after(10):
                        while ended not in _text(viewers[job_id]):
                            await anyio.sleep(0.05)
                    assert _text(viewers[job_id]).count(ended) == 1
                assert "started" in _text(viewers[5])
                assert await _questions_of(fresh) == questions
                assert "running" not in dict((name, sql) for name, sql, _ in questions)
                assert fresh.named_buffers == pymux.named_buffers
                clipboard = fresh.clipboard.get_data()
                assert (clipboard.text, clipboard.type) == ("copied", SelectionType.LINES)
                assert fresh.prompt_history.get_strings()[-2:] == ["rename-window a", "rename-window b"]
                assert list(fresh.message_log)[-2:] == ["said once", "said twice"]
                assert fresh.hooks.commands == pymux.hooks.commands
                assert fresh.notification_center.notifications() == pymux.notification_center.notifications()
                assert fresh.notification_center._pending == pymux.notification_center._pending
                assert fresh.notification_center._next == pymux.notification_center._next
                assert fresh.notifications._incoming == pymux.notifications._incoming
                assert fresh.notifications._outgoing == pymux.notifications._outgoing
                # A look after the upgrade still closes what is on the
                # terminals. Lillecarl/pyterm#801.
                assert fresh.notifications._shown == pymux.notifications._shown
                # "one" and "two", and the id pymux gave "built" for the
                # web view, whose terminal shows OSC 99. Lillecarl/pyterm#1073.
                assert len(pymux.notifications._shown) == 3
                assert {name: (c.woken, c.locked) for name, c in fresh.wait_channels.items()} == {
                    "done": (True, False),
                    "turn": (False, True),
                }
                assert _copy_modes_of(fresh) == _copy_modes_of(pymux)
                assert len(_copy_modes_of(fresh)) == 2
                assert _bindings_of(fresh) == _bindings_of(pymux)
                assert (fresh.jobs.submit("true")).job_id == pymux.jobs.last_id + 1
                reloaded = fresh.panes_by_id[shell.pane_id]
                assert _text(reloaded) == before
                reloaded.process.write_input("echo mar''ker\r")
                with fair_anyio.fail_after(10):
                    while "marker" not in _text(reloaded):
                        await anyio.sleep(0.05)
                async with attached(fresh):
                    back = fresh.connections[-1].client.state
                    welcome_back(fresh, back, "gone")
                    (elsewhere,) = back.session.arrangement.windows
                    assert back.session.name == "second"
                    assert back.session.arrangement.previous_window_for(back.app) is elsewhere
                    assert (back.options.name, back.read_only, back.message) == ("phone", True, "job 2 exited 4")
                    assert "gone" not in fresh.returning_clients
                    assert back.client.created == 1000.5
                    # What it was in the middle of, and the prompt holds the keyboard.
                    assert (back.has_prefix, back.key_tables, back.confirm_text) == (True, ["resize"], "Kill the pane?")
                    assert back.chooser is Chooser.WINDOW and back.choose_window_filter.text == "sl"
                    assert back.chooser_return_to == (back.session, elsewhere)
                    assert (back.prompt_command, back.prompt_buffer.text) == ("rename-window '%%'", "half typ")
                    assert back.app.layout.has_focus(back.prompt_buffer)
                async with attached(fresh):
                    back = fresh.connections[-1].client.state
                    welcome_back(fresh, back, "away")
                    assert (back.menu_title, back.menu_entries) == ("Do", [("a", "again", "display-message again")])
                    assert back.command_buffer.text == "kill-ses"
                    assert back.app.layout.has_focus(back.command_buffer)
                async with attached(fresh):
                    back = fresh.connections[-1].client.state
                    welcome_back(fresh, back, "returning")
                    copying = [pane for pane in fresh.panes_by_id.values() if pane.is_copying_for(back.app)]
                    assert len(copying) == 2
                    assert not any(pane.process.suspended for pane in fresh.panes_by_id.values())
                fresh.stop()
        finally:
            for pane in list(fresh.panes_by_id.values()):
                pane.process.kill()

    assert _rows(first, "SELECT count(*) FROM panes") == [(12,)]
    assert _rows(first, "SELECT job_id FROM pane_viewers ORDER BY 1") == [(2,), (5,)]
    # One under each root: the stack split beside, and the strip's
    # first column, which turning the strip on wraps the old root in.
    # And the viewers' window: split down, then beside.
    assert _rows(first, "SELECT count(*) FROM splits WHERE parent_split_id IS NOT NULL") == [(3,)]
    assert _rows(first, "SELECT window_name FROM windows WHERE window_name IS NOT NULL") == [("built",)]
    assert _rows(first, "SELECT status_left FROM session_defaults") == [("left",)]
    assert _rows(first, "SELECT frame_rate FROM window_defaults WHERE frame_rate IS NOT NULL") == [(10,)]
    assert _rows(
        first, "SELECT count(*) FROM split_weights WHERE kind = 'pane' AND id NOT IN (SELECT pane_id FROM panes)"
    ) == [(1,)]
    assert _rows(first, "SELECT client_id FROM clients ORDER BY 1") == [("away",), ("gone",), ("returning",)]
    assert _rows(first, "SELECT overlay_title FROM sessions WHERE overlay_pane_id IS NOT NULL") == [("pop",)]
    assert _rows(first, "SELECT count(*) FROM screen_rows WHERE text LIKE '%ALT'") == [(1,)]
    assert _rows(first, "SELECT returncode, stdout_dropped > 0, stderr_dropped > 0 FROM jobs WHERE job_id = 2") == [
        (3, 1, 1)
    ]
    assert _constant_columns(first) == [], "the parser states at the save: %s" % (streams_at_save,)
    assert _dump(_as_the_takeover_leaves_it(second, tmp_path / "second-taken.sqlite")) == _dump(
        _as_the_takeover_leaves_it(first, tmp_path / "first-taken.sqlite")
    )


class _Copied(Takeover):
    """
    A copy of each fd the snapshot names, for a second server in this
    process. The first server stays each program's parent and reaps it,
    so the second waits for it as a stranger.
    """

    @override
    def pane(self, program: Program) -> PosixBackend:
        row = program.row
        assert row.master_fd is not None
        return PosixBackend.adopt(os.dup(row.master_fd), row.pane_pid, parent=False)

    @override
    def job(self, row: tables.JobRow) -> PosixBackend | JobPipes | None:
        assert row.fds is not None and row.pid is not None
        fds = [os.dup(fd) for fd in json.loads(row.fds)]
        if row.pty:
            return PosixBackend.adopt(fds[0], row.pid, parent=False)
        stdout, stderr = fds
        return JobPipes(row.pid, stdout, stderr, parent=False)


def _as_the_takeover_leaves_it(path, copy):
    "A copy of a snapshot with what `_Copied` changes: other fd numbers, and no program the server's child."
    shutil.copy(path, copy)
    db = apsw.Connection(str(copy))
    try:
        db.execute("UPDATE pane_programs SET master_fd = NULL, parent = NULL")
        db.execute("UPDATE jobs SET fds = NULL, parent = NULL")
    finally:
        db.close()
    return copy


@pytest.mark.parametrize("off_by", [1, -2], ids=["newer", "older with no step"])
def test_a_snapshot_of_another_version_is_refused(pymux, tmp_path, off_by):
    path = tmp_path / "old.sqlite"
    save(pymux, path)
    db = apsw.Connection(str(path))
    db.execute("PRAGMA user_version = %d" % (SNAPSHOT_VERSION + off_by))
    db.close()

    with pytest.raises(SnapshotError, match="version"):
        load(Pymux(), path)


def _shape(db: apsw.Connection) -> dict[str, list[tuple]]:
    "Each table's columns, as sqlite reads them: name, type, not null, default, key."
    names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {name: [tuple(column)[1:] for column in db.execute("PRAGMA table_info(%s)" % name)] for name in names}


def _shape_of_a_fresh_snapshot() -> dict[str, list[tuple]]:
    db = apsw.Connection(":memory:")
    db.execute(tables.SCHEMA)
    return _shape(db)


def _as_version_41(path, pane_id: int, pipe: tuple[int, int]) -> None:
    "One compositor with one window pane and its program, in the tables as 41 kept them."
    db = apsw.Connection(str(path))
    db.execute("DROP TABLE window_panes")
    db.execute("DROP TABLE window_programs")
    db.execute(
        "CREATE TABLE window_panes(pane_id INTEGER PRIMARY KEY REFERENCES panes(pane_id), toplevel INTEGER NOT NULL)"
    )
    db.execute(
        "CREATE TABLE window_programs(tag INTEGER PRIMARY KEY, pid INTEGER NOT NULL,"
        " stdout_fd INTEGER NOT NULL, stderr_fd INTEGER NOT NULL, pane_id INTEGER)"
    )
    db.execute("INSERT INTO wayland_compositor VALUES (1, ?, ?, 1)", (pipe[0], os.getpid()))
    db.execute("INSERT INTO window_panes VALUES (?, 7)", (pane_id,))
    db.execute("INSERT INTO window_programs VALUES (3, ?, ?, ?, ?)", (os.getpid(), *pipe, pane_id))
    db.execute("PRAGMA user_version = 41")
    db.close()


async def test_a_version_41_snapshot_names_its_one_compositor_for_each_window(pymux, tmp_path):
    "41 held one compositor; 42 names a window's and a program's. Lillecarl/pyterm#1012."
    path = tmp_path / "v41.sqlite"
    async with pymux.running():
        pane = (await pymux.panes.create_window("true")).panes[0]
        save(pymux, path)
    read, write = os.pipe()
    try:
        _as_version_41(path, pane.pane_id, (read, write))

        loaded = Pymux()
        load(loaded, path)

        (child,) = loaded.wayland.children
        assert child.number == 1
        assert child.inherited is not None
        assert list(child.inherited.panes) == [7]
        assert child.inherited.panes[7].terminal.host is child
        ((program, _pipes),) = child.inherited.programs
        assert (program.compositor, program.tag, program.pane_id) == (1, 3, pane.pane_id)
    finally:
        os.close(read)
        os.close(write)


async def test_a_column_this_build_declares_and_the_file_lacks_takes_its_default(pymux, tmp_path):
    "A new option needs no step: the load adds its column. Lillecarl/pyterm#771."
    path = tmp_path / "older.sqlite"
    async with pymux.running():
        await pymux.panes.create_window("true")
        save(pymux, path)
    db = apsw.Connection(str(path))
    db.execute("ALTER TABLE window_options DROP COLUMN monitor_silence")
    db.execute("ALTER TABLE window_defaults DROP COLUMN monitor_silence")
    db.close()

    loaded = Pymux()
    load(loaded, path)

    assert loaded.arrangement.windows
    assert all(window.options.monitor_silence == 0 for window in loaded.arrangement.windows)


async def test_a_table_or_column_the_file_lacks_needs_no_step(pymux, tmp_path):
    "Lillecarl/pyterm#773."
    path = tmp_path / "older.sqlite"
    async with pymux.running():
        await pymux.panes.create_window("true")
        save(pymux, path)
    db = apsw.Connection(str(path))
    db.execute("ALTER TABLE panes DROP COLUMN bell")
    db.execute("DROP TABLE forgotten_seeds")
    db.close()

    loaded = Pymux()
    load(loaded, path)

    assert loaded.arrangement.windows


def test_a_session_s_own_value_survives_and_the_rest_follow_the_default(pymux, tmp_path):
    pymux.create_session("second")
    pymux.sessions[0].options.status_right = "mine"
    path = tmp_path / "own.sqlite"
    save(pymux, path)

    loaded = Pymux()
    load(loaded, path)

    first, second = loaded.sessions
    assert first.options.own()["status_right"] == "mine"
    assert not second.options.holds("status_right")
    loaded.session_defaults.status_right = "later"
    assert second.options.status_right == "later"
    assert first.options.status_right == "mine"


def _configure(mux: Pymux, *lines: str) -> None:
    with started_by(Origin.CONFIG):
        for line in lines:
            mux.handle_command(line)


def test_an_upgrade_takes_the_new_file_and_keeps_what_a_person_set(pymux, tmp_path):
    "Lillecarl/pyterm#969, and for a user option Lillecarl/pyterm#1032."
    _configure(
        pymux,
        "set-option -g status-right old",
        "set-option -g status-left old",
        "set-option -g default-terminal old",
        "set-option -g job-ttl 10",
        "set-option -g @file old",
        "set-option -g @person old",
    )
    pymux.handle_command("set-option -g status-left mine")
    pymux.handle_command("set-option -g @person mine")
    pymux.handle_command("set-option -g job-ttl 20")
    pymux.handle_command("set-option -u -g job-ttl")
    path = tmp_path / "upgrade.sqlite"
    save(pymux, path)

    loaded = Pymux()
    _configure(
        loaded,
        "set-option -g status-right new",
        "set-option -g status-left new",
        "set-option -g job-ttl 30",
        "set-option -g @file new",
        "set-option -g @person new",
    )
    load(loaded, path)

    assert loaded.user_options[Scope.SESSION] == {"@file": "new", "@person": "mine"}

    assert loaded.session_defaults.status_right == "new"
    assert loaded.session_defaults.status_left == "mine"
    assert loaded.options.default_terminal == ServerOptions().default_terminal
    assert loaded.options.job_ttl == 30
    assert loaded.set_by_hand == {
        "options": set(),
        "session_defaults": {"status_left"},
        "window_defaults": set(),
        "hooks": set(),
        "user_options": {"session @person"},
    }


def test_an_upgrade_takes_the_new_file_and_keeps_the_window_defaults_a_person_set(pymux, tmp_path):
    "One set for the server, as tmux's -g: a session made later starts from it too. Lillecarl/pyterm#971."
    _configure(pymux, "set-window-option -g monitor-silence 10", "set-window-option -g strip on")
    pymux.handle_command("set-window-option -g monitor-bell off")
    later = pymux.create_session("later")
    assert later.arrangement.window_defaults is pymux.window_defaults
    path = tmp_path / "windows.sqlite"
    save(pymux, path)

    loaded = Pymux()
    _configure(loaded, "set-window-option -g monitor-silence 20")
    load(loaded, path)

    assert loaded.window_defaults == {"monitor_silence": 20, "monitor_bell": False}
    assert loaded.set_by_hand["window_defaults"] == {"monitor_bell"}
    assert all(session.arrangement.window_defaults is loaded.window_defaults for session in loaded.sessions)


def test_an_upgrade_takes_the_new_file_and_keeps_what_a_person_bound(pymux, tmp_path):
    "A person's key and hook, a binding or hook a person removed, and the file for the rest. Lillecarl/pyterm#970."
    _configure(
        pymux,
        "bind-key a display-message old-a",
        "bind-key b display-message old-b",
        "bind-key c display-message old-c",
        "set-hook after-new-window 'display-message old-window'",
        "set-hook pane-died 'display-message old-died'",
    )
    pymux.handle_command("bind-key b display-message mine")
    pymux.handle_command("unbind-key c")
    pymux.handle_command("set-hook -u pane-died")
    path = tmp_path / "bound.sqlite"
    save(pymux, path)

    loaded = Pymux()
    _configure(
        loaded,
        "bind-key a display-message new-a",
        "bind-key b display-message new-b",
        "bind-key c display-message new-c",
        "set-hook after-new-window 'display-message new-window'",
        "set-hook pane-died 'display-message new-died'",
    )
    load(loaded, path)

    def runs(key: str) -> list[str] | None:
        binding = loaded.key_bindings_manager.binding_on(key)
        return None if binding is None else binding.arguments

    assert (runs("a"), runs("b"), runs("c")) == (["new-a"], ["mine"], None)
    assert loaded.hooks.commands.get("after-new-window") == ["display-message new-window"]
    assert "pane-died" not in loaded.hooks.commands
    assert loaded.set_by_hand["hooks"] == {"pane-died"}
    assert set(loaded.key_bindings_manager.by_hand.values()) == {"b", "c"}


def test_an_upgrade_keeps_a_mouse_key_a_person_bound(pymux, tmp_path):
    "Lillecarl/pyterm#1034."
    pymux.handle_command("bind-key -n WheelUpPane select-pane -t=")
    path = tmp_path / "mouse.sqlite"
    save(pymux, path)

    loaded = Pymux()
    load(loaded, path)

    binding = loaded.key_bindings_manager.binding_on("WheelUpPane", "root")
    assert binding is not None and binding.arguments == ["-t="]


@pytest.mark.parametrize("pty", [True, False], ids=["on a terminal", "on pipes"])
async def test_a_running_job_this_server_forked_is_carried_by_its_fds(pymux, tmp_path, pty):
    "An exec keeps it a child of the server, on the fds the snapshot names. Lillecarl/pyterm#738."
    async with pymux.running():
        job = pymux.jobs.submit("exec sleep 60", pty=pty)
        pymux.tasks.start_soon(pymux.jobs.supervise, job)
        await once(lambda: job.pid is not None, 10.0, "the job never started")
        try:
            path = tmp_path / "carried.sqlite"
            save(pymux, path)
            assert _rows(path, "SELECT pid, fds, parent FROM jobs") == [(job.pid, json.dumps(fds_of(job)), 1)]
            assert len(fds_of(job)) == (1 if pty else 2)
        finally:
            pymux.jobs.kill(job)


async def test_a_job_that_ends_between_two_writes_is_written_ended(pymux, tmp_path):
    """
    An upgrade writes once, checks the new build, and writes again in
    the pause. A job that ended in between still read as running, and
    the new image adopted fds the exec no longer carried. Lillecarl/pyterm#738.
    """
    async with pymux.running():
        go = tmp_path / "go"
        job = pymux.jobs.submit("while [ ! -e %s ]; do sleep 0.02; done; exit 3" % go)
        pymux.tasks.start_soon(pymux.jobs.supervise, job)
        await once(lambda: job.pid is not None, 10.0, "the job never started")
        written = Snapshot(tmp_path / "twice.sqlite")
        try:
            written.write(pymux)
            go.touch()
            with fair_anyio.fail_after(10):
                await pymux.jobs.wait(job)
            written.write(pymux)
            written.finish()
        except BaseException:
            written.abandon()
            raise
    assert _rows(tmp_path / "twice.sqlite", "SELECT status, returncode, fds FROM jobs") == [("done", 3, None)]


async def test_a_viewer_is_written_again_by_the_second_write(pymux, tmp_path):
    "An upgrade writes twice, and a pane viewing a job failed every upgrade on the second write."
    pymux.socket_name = str(tmp_path / "server.sock")
    async with pymux.running(), attached(pymux) as session:
        await shows(session, "$")
        job = pymux.jobs.submit("echo viewed")
        pymux.tasks.start_soon(pymux.jobs.supervise, job)
        with fair_anyio.fail_after(10):
            await pymux.jobs.wait(job)
        with set_app(pymux.connections[-1].client.state.app):
            pymux.handle_command("view-job -k %d" % job.job_id)
        await once(lambda: job.job_id in _viewers_of(pymux), 10.0, "the viewer never came")
        written = Snapshot(tmp_path / "twice.sqlite")
        try:
            written.write(pymux)
            written.write(pymux)
            written.finish()
        except BaseException:
            written.abandon()
            raise
    assert _rows(tmp_path / "twice.sqlite", "SELECT job_id FROM pane_viewers") == [(job.job_id,)]


async def test_a_snapshot_is_refused_while_a_command_waits(pymux, tmp_path):
    "The exec closes the waiting connection, and the script behind it would fail."
    channel = WaitChannel()
    channel.waiters.append(anyio.Event())
    pymux.wait_channels["done"] = channel
    with pytest.raises(SnapshotError, match="channel done"):
        save(pymux, tmp_path / "waiting.sqlite")


def test_a_snapshot_with_one_configuration_file_still_loads():
    "A server built before Lillecarl/pyterm#1027 wrote one path, or none, as `source_file`."
    assert source_files_of({"source_file": "/home/me/.pymux.conf"}) == ["/home/me/.pymux.conf"]
    assert source_files_of({"source_file": None}) == []
    assert source_files_of({"source_files": '["/a", "/b"]'}) == ["/a", "/b"]
