"""
pymux-mcp without a server: the registry, the schemas, the two tools.

`check_pymux_mcp` in `drive_with_pty.py` runs the operations against a
server that is really there.
"""

from __future__ import annotations

import base64
import importlib.resources
import json
import re
from pathlib import Path

import libpymux
import pydantic
import pymux_mcp.api
import pytest
from libpymux import Server
from libpymux.connection import CommandResult
from libpymux.operations import drive
from mcp import Client
from mcp.types import ImageContent
from pymux_mcp import browser
from pymux_mcp.api import OPERATIONS, Png
from pymux_mcp.openapi import document
from pymux_mcp.registry import UnknownOperation
from pymux_mcp.server import build, installed, render, stale, with_note


def test_the_skill_names_only_operations_that_exist():
    "A skill that names a gone operation sends an agent to an error."
    skill = (importlib.resources.files("pymux_mcp") / "skill" / "SKILL.md").read_text()
    named = set(re.findall(r"`([a-z]+(?:\.[a-z_]+)?)`", skill))
    operations = {name for name in named if name in OPERATIONS or "." in name}
    assert operations, "the skill names no operation"
    assert sorted(operations - set(OPERATIONS)) == []
    assert {"tree", "pane.send", "pane.capture", "browser.open"} <= operations


def test_the_plugin_starts_the_server_by_its_command():
    manifest = json.loads((importlib.resources.files("pymux_mcp") / "skill" / "mcp.json").read_text())
    assert manifest["mcpServers"]["pymux"]["command"] == "pymux-mcp"


async def _nowhere(tmp_path):
    return Server(str(tmp_path / "nothing.sock"))


def test_every_operation_has_a_summary_and_a_schema():
    assert {
        "tree",
        "sql",
        "command",
        "pane.capture",
        "pane.send",
        "pane.wait",
        "pane.wait_until",
        "job.run",
        "job.tail",
        "job.view",
        "client.capture",
        "window.capture",
        "tag.set",
        "tag.unset",
        "tag.find",
    } <= set(OPERATIONS)
    for name, found in OPERATIONS.items():
        assert found.summary, name
        schema = found.schema()
        assert schema["type"] == "object", name
        assert schema["additionalProperties"] is False, name
        # The server is the operation's own first argument, and never the agent's.
        assert "server" not in schema.get("properties", {}), name


def test_a_summary_is_the_whole_first_paragraph():
    summary = OPERATIONS["job.tail"].summary
    assert "\n" not in summary
    assert summary.endswith("passes.")


async def test_an_unknown_operation_says_where_the_list_is(tmp_path):
    with pytest.raises(UnknownOperation, match="pymux_describe"):
        await OPERATIONS.call(await _nowhere(tmp_path), "pane.nothing", {})


async def test_an_argument_nobody_declared_is_refused(tmp_path):
    with pytest.raises(pydantic.ValidationError):
        await OPERATIONS.call(await _nowhere(tmp_path), "pane.capture", {"pane": "%1", "colour": "red"})


async def test_a_wait_of_no_time_is_refused_before_the_server_is_asked(tmp_path):
    "pymux refuses one, so the schema says so and an agent reads it there."
    with pytest.raises(pydantic.ValidationError):
        await OPERATIONS.call(await _nowhere(tmp_path), "pane.wait", {"pane": "%1", "timeout": 0})


async def test_a_missing_argument_is_refused_before_the_server_is_asked(tmp_path):
    with pytest.raises(pydantic.ValidationError):
        await OPERATIONS.call(await _nowhere(tmp_path), "pane.wait", {"pane": "%1"})


async def test_a_wait_until_with_two_conditions_is_refused_before_the_server_is_asked(tmp_path):
    with pytest.raises(ValueError, match="one condition"):
        await OPERATIONS.call(
            await _nowhere(tmp_path), "pane.wait_until", {"pane": "%1", "timeout": 1, "quiet": 1, "exit": True}
        )


class RecordingServer:
    "Runs libpymux's operations against a list, with no socket."

    def __init__(self, events):
        self.events = events

    async def run(self, operation):
        async def ask(asked):
            self.events.append(" ".join(asked.arguments))
            return CommandResult("", "", 0)

        return await drive(operation, ask)


def _pauses_recorded(monkeypatch, events):
    async def sleep(seconds):
        shortest, longest = pymux_mcp.api.NO_PASTE_DELAY
        assert shortest <= seconds <= longest
        events.append("pause")

    monkeypatch.setattr(pymux_mcp.api.anyio, "sleep", sleep)


class CommandRecorder:
    "A server that keeps each command line and the pane it came from."

    socket_path = "/run/pymux/default"
    environment = None
    caller_pane = Server.caller_pane

    def __init__(self):
        self.asked = []

    async def cmd(self, command, pane_id=None, check=True):
        self.asked.append((command, pane_id))
        return CommandResult("", "", 0)


@pytest.mark.parametrize(
    ("enclosing", "pane"),
    [
        ("/run/pymux/default,7", "%7"),
        # The agent's pane is on another server, so it is nobody's here.
        ("/run/pymux/other,7", None),
        ("", None),
    ],
)
async def test_command_runs_from_the_agents_own_pane(monkeypatch, enclosing, pane):
    """
    As `pymux <command>` typed in that pane: `open-url` from an agent whose
    person sees the server only through a peer opens at that peer, and not
    "Nobody is attached".
    """
    monkeypatch.setenv("PYMUX", enclosing)
    server = CommandRecorder()
    await OPERATIONS.call(server, "command", {"command": "open-url https://example.com/"})
    assert server.asked == [("open-url https://example.com/", pane)]


@pytest.mark.parametrize("no_paste", [False, True])
async def test_no_paste_sends_return_apart_from_the_text(monkeypatch, no_paste):
    events = []
    _pauses_recorded(monkeypatch, events)
    await OPERATIONS.call(
        RecordingServer(events), "pane.send", {"pane": "%5", "text": "hi", "enter": True, "no_paste": no_paste}
    )
    pause = ["pause"] if no_paste else []
    assert events == ["send-keys -t %5 -l hi", *pause, "send-keys -t %5 Enter"]


async def test_sendline_pauses_before_the_return(monkeypatch):
    "An AI agent's prompt reads a Return in the paste burst as a newline, so the line goes unsent."
    events = []
    _pauses_recorded(monkeypatch, events)
    await OPERATIONS.call(RecordingServer(events), "pane.sendline", {"pane": "%5", "text": "hi"})
    assert events == ["send-keys -t %5 -l hi", "pause", "send-keys -t %5 Enter"]


async def test_type_sends_the_text_as_one_argument_after_a_dash_dash():
    "So a text that starts with a dash is text, and a newline stays in it."
    server = CommandRecorder()
    await OPERATIONS.call(server, "pane.type", {"pane": "%5", "text": "-la\n", "seed": 3})
    assert server.asked == [(["type-text", "-t", "%5", "-w", "70", "-S", "3", "--", "-la\n"], None)]


async def test_a_send_with_a_wait_arms_it_on_the_last_key():
    "Earlier words go out plainly; the last carries the wait, so its output is not lost."
    events = []
    answer = await OPERATIONS.call(
        RecordingServer(events),
        "pane.send",
        {"pane": "%5", "text": "make", "enter": True, "wait": {"quiet": 1, "timeout": 30}},
    )
    assert events == ["send-keys -t %5 -l make", "send-keys -t %5 --wait-quiet 1.0 --wait-timeout 30.0 Enter"]
    assert answer == {"met": True, "text": ""}


async def test_a_send_with_a_wait_and_nothing_to_send_is_refused():
    with pytest.raises(ValueError, match="needs something to send"):
        await OPERATIONS.call(RecordingServer([]), "pane.send", {"pane": "%5", "wait": {"exit": True, "timeout": 5}})


class CmdRecorder(Server):
    "A real libpymux server whose commands are kept, with no socket."

    def __init__(self):
        super().__init__("/run/pymux/default")
        self.asked = []

    async def cmd(self, command, pane_id=None, check=True):
        self.asked.append((list(command), pane_id))
        return CommandResult("", "", 0)


@pytest.mark.parametrize(("enclosing", "pane"), [("/run/pymux/default,7", "%7"), ("", None)])
async def test_a_window_with_no_session_named_goes_where_the_server_puts_it(monkeypatch, enclosing, pane):
    """
    No `-t`: the server picks the session of the agent's pane, or the one
    a person looked at last, so a pymux-mcp that runs for weeks follows
    the server it talks to now. Lillecarl/pyterm#1061.
    """
    monkeypatch.setenv("PYMUX", enclosing)
    server = CmdRecorder()
    with pytest.raises(LookupError, match="new-window answered nothing"):
        await OPERATIONS.call(server, "window.new", {"name": "x"})
    ((command, sent),) = server.asked
    assert (command[0], "-t" in command, sent) == ("new-window", False, pane)


async def test_a_window_in_a_session_named_goes_there(monkeypatch):
    monkeypatch.setenv("PYMUX", "")
    server = CmdRecorder()

    async def named(name):
        return libpymux.Session(server, {"session_id": "$1", "session_name": name})

    monkeypatch.setattr(server, "session_named", named)
    with pytest.raises(LookupError):
        await OPERATIONS.call(server, "window.new", {"session": "work"})
    ((command, _sent),) = server.asked
    assert command[:3] == ["new-window", "-t", "work:"]


def test_an_answer_says_when_a_newer_build_is_installed(monkeypatch, tmp_path):
    "Lillecarl/pyterm#1061: a harness keeps this server for weeks."
    for build_name in ("old", "new"):
        (tmp_path / build_name).mkdir()
        (tmp_path / build_name / "pymux-mcp").write_text("")
        (tmp_path / build_name / "pymux-mcp").chmod(0o755)
    on_path = tmp_path / "bin"
    on_path.mkdir()
    (on_path / "pymux-mcp").symlink_to(tmp_path / "old" / "pymux-mcp")
    monkeypatch.setenv("PATH", str(on_path))
    started = installed()
    assert stale(started) is None
    assert with_note("answer", stale(started)) == "answer"

    (on_path / "pymux-mcp").unlink()
    (on_path / "pymux-mcp").symlink_to(tmp_path / "new" / "pymux-mcp")
    note = stale(started)
    assert note is not None and "/mcp reconnect pymux" in note
    assert [one.text for one in with_note("answer", note)] == ["answer", note]


def test_the_openapi_document_has_one_path_per_operation():
    found = document("0.1")
    assert found["openapi"] == "3.1.0"
    assert set(found["paths"]) == {"/" + name for name in OPERATIONS}
    schemas = found["components"]["schemas"]
    # Every reference resolves inside the document.
    text = json.dumps(found)
    for name in {part.split('"')[0] for part in text.split("#/components/schemas/")[1:]}:
        assert name in schemas, name


def test_text_is_answered_as_it_is_and_the_rest_as_json():
    assert render("two\nlines\n") == "two\nlines\n"
    assert render(None) == "ok"
    assert json.loads(render({"a": [1, None]})) == {"a": [1, None]}


def test_a_picture_is_answered_as_an_image():
    image = render(Png(b"\x89PNG"))
    assert isinstance(image, ImageContent)
    assert (image.mime_type, base64.b64decode(image.data)) == ("image/png", b"\x89PNG")


async def test_a_picture_takes_the_cell_every_model_reads_plain_text_at():
    "Lillecarl/pyterm#1005: 7x14, unless the caller names one or null."
    events = []
    for cell in ((), ((10, 20),), (None,)):
        arguments = {"pane": "%5", "format": "png"} | ({"cell": cell[0]} if cell else {})
        await OPERATIONS.call(RecordingServer(events), "pane.capture", arguments)
    assert ["--cell 7x14" in events[0], "--cell 10x20" in events[1], "--cell" in events[2]] == [True, True, False]


async def test_two_tools_over_mcp(tmp_path):
    async def server_for():
        return await _nowhere(tmp_path)

    async with Client(build(server_for)) as client:
        tools = await client.list_tools()
        assert sorted(tool.name for tool in tools.tools) == ["pymux", "pymux_describe"]

        listing = await client.call_tool("pymux_describe", {})
        assert not listing.is_error
        assert "pane.capture: " in listing.content[0].text

        one = await client.call_tool("pymux_describe", {"op": "pane.wait"})
        assert json.loads(one.content[0].text)["arguments"]["required"] == ["pane", "timeout"]

        refused = await client.call_tool("pymux", {"op": "pane.wait", "args": {"pane": "%1"}})
        assert refused.is_error
        assert "timeout" in refused.content[0].text

        gone = await client.call_tool("pymux", {"op": "tree"})
        assert gone.is_error
        assert "no pymux server" in gone.content[0].text


def _a_browser(name: str) -> browser.Browser:
    return browser.Browser(name, browser.Kind.CHROMIUM, browser.Seat.HEADLESS, Path("/nowhere"), None, 0.0, 0.0)


def test_a_browser_pymux_mcp_closed_is_gone_with_its_reason(tmp_path, monkeypatch):
    "Lillecarl/pyterm#1014."
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert browser.went("torg") is None
    browser.note_went(_a_browser("torg"), None)
    assert browser.went("torg") is None, "an open browser has no reason to be gone"
    browser.note_went(_a_browser("torg"), "unused for 1900s")
    browser.note_went(_a_browser("other"), "browser.close")
    assert browser.went("torg")["reason"] == "unused for 1900s"
    browser.note_went(_a_browser("torg"), None)
    assert browser.went("torg") is None, "a newer browser of the name is not the one that was closed"


def test_the_reasons_kept_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    for number in range(browser.WENT_KEPT + 5):
        browser.note_went(_a_browser("b%d" % (number,)), "browser.close")
    lines = (tmp_path / "pymux" / browser.WENT_FILE).read_text().splitlines()
    assert len(lines) == browser.WENT_KEPT
    assert browser.went("b0") is None and browser.went("b%d" % (browser.WENT_KEPT + 4,)) is not None
