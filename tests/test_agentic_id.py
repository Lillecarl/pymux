"""
What a detached command says about who sent it.

The client sends its whole environment -- resolved to one id under
`PYMUX_AGENTIC_ID` beside it -- and the directory it stands in, on
every `run-command` packet (`libpymux/agentic.py`). The server end
reads the caller out of that, because its own environment names
nothing about who called. These tests read what such a packet
carries, without a server: a fake one answers, and keeps what it was
sent.
"""

from __future__ import annotations

import os

from fake_server import FakeServer
from libpymux.agentic import AGENT_SESSION_VARS, PYMUX_AGENTIC_ID, caller_cwd, caller_environment
from libpymux.protocol import Field, Packet

from pymux.client.command import CommandClient

# ----------------------------------------------------------------------
# The resolution.


def test_first_set_variable_wins():
    env = {"OC_SESSION": "oc-1", "CODEX_THREAD_ID": "codex-1"}
    assert caller_environment(env) == {PYMUX_AGENTIC_ID: "oc-1"}


def test_first_party_variables_come_before_third_party_ones():
    env = {"CURSOR_TRACE_ID": "cursor-1", "OPENCODE_SESSION_ID": "opencode-1"}
    assert caller_environment(env) == {PYMUX_AGENTIC_ID: "opencode-1"}


def test_empty_values_do_not_count():
    env = {"OPENCODE_SESSION_ID": "", "OCAHUB_SESSION": "ocahub-1"}
    assert caller_environment(env) == {PYMUX_AGENTIC_ID: "ocahub-1"}


def test_an_explicit_value_passes_straight_through():
    env = {PYMUX_AGENTIC_ID: "pinned-1", "OPENCODE_SESSION_ID": "opencode-1"}
    assert caller_environment(env) == {PYMUX_AGENTIC_ID: "pinned-1"}


def test_no_variables_means_anonymous():
    assert caller_environment({}) == {}


def test_every_known_variable_resolves():
    for var in AGENT_SESSION_VARS:
        assert caller_environment({var: "s"}) == {PYMUX_AGENTIC_ID: "s"}


# ----------------------------------------------------------------------
# What crosses the wire.


def run_command_packet(monkeypatch, tmp_path, command="show-job", **env):
    """
    The `run-command` packet a detached command sends, with `env` as
    the whole client environment.
    """
    for var in AGENT_SESSION_VARS:
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)

    server = FakeServer(tmp_path / "fake.sock", [])
    try:
        assert CommandClient(server.path).run_command(command) == 0
    finally:
        server.close()
    return server.packets[0]


def test_packet_carries_the_resolved_id(monkeypatch, tmp_path):
    packet = run_command_packet(monkeypatch, tmp_path, OPENCODE_SESSION_ID="opencode-1")
    assert packet[Field.CMD] == Packet.RUN_COMMAND
    assert packet[Field.DATA] == "show-job"
    # The whole environment, with the resolution asserted under its
    # canonical name beside the harness variable it came from.
    assert packet[Field.ENVIRONMENT]["OPENCODE_SESSION_ID"] == "opencode-1"
    assert packet[Field.ENVIRONMENT][PYMUX_AGENTIC_ID] == "opencode-1"
    assert packet[Field.CWD] == os.getcwd()


def test_packet_carries_nothing_resolved_when_anonymous(monkeypatch, tmp_path):
    packet = run_command_packet(monkeypatch, tmp_path)
    assert PYMUX_AGENTIC_ID not in packet[Field.ENVIRONMENT]
    assert packet[Field.CWD] == os.getcwd()


def test_caller_cwd_is_the_directory_sent_from():
    assert caller_cwd() == os.getcwd()
