"""
What `pymux diagnose` reports.

The report is the answer to a support conversation, so the tests read
it back as a person and as a machine: the human lines name the facts,
the JSON parses, and the socket facts say what is really there -- a
server that answers, and a path where none is.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

from test_upgrade import _once_it_answers

from pymux.diagnose import as_json, diagnose, human
from pymux.polkit.agent import AgentState


def test_a_report_without_a_server(tmp_path):
    "The honest answer when nothing is running, in both shapes."
    missing = str(tmp_path / "nothing.sock")

    report = diagnose(socket_name=missing, config_files=[])

    assert report["socket"]["exists"] is False
    assert report["socket"]["connectable"] is False
    assert "no server running" in report["socket"]["error"]
    assert report["configuration"]["files"] == []
    # A run in a test has no terminal of its own to ask.
    assert report["outer_terminal"]["asked"] is False

    json.loads(as_json(report))
    assert "TERM" in human(report)


def test_a_report_of_a_running_server(tmp_path):
    "A server that is there is told apart from one that is not."
    sock = str(tmp_path / "pymux.sock.diagnose-test.0")
    env = dict(os.environ)
    env.pop("PYMUX", None)
    server = subprocess.Popen(
        [sys.executable, "-m", "pymux", "start-server", "-S", sock],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # The first command makes the first window, and under load that
        # took longer than diagnose's 2 s. Lillecarl/pyterm#1002. The wait
        # is fair time, and it covers the socket not being there yet: a
        # wall-clock wait for the file failed at a load average of 100.
        _once_it_answers(Path(sock), "list-sessions")

        report = diagnose(socket_name=sock, config_files=[])

        assert report["socket"]["connectable"] is True
        assert report["socket"]["sessions"], "the server listed no session"
        assert report["pymux"]["version"]
        # Why no box opens when a program asks polkit: in the sandbox, no
        # system bus, or the option is off. Lillecarl/pyterm#1095.
        state = report["socket"]["polkit_agent"].split(":")[0]
        assert state in {str(each) for each in AgentState}, report["socket"]["polkit_agent"]

        # The human shape names the session, since that is what a
        # person pastes it for.
        text = human(report)
        assert "sessions" in text
        assert "polkit_agent: " in text
    finally:
        subprocess.run(
            [sys.executable, "-m", "pymux", "-S", sock, "kill-server"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        server.wait(timeout=30)


def test_a_socket_that_refuses_is_an_error_and_not_a_crash(tmp_path):
    "Something listens and says nothing: the report says so."
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        sock = str(tmp_path / "mute.sock")
        listener.bind(sock)
        listener.listen(1)

        report = diagnose(socket_name=sock, config_files=[])

        assert report["socket"]["connectable"] is True
