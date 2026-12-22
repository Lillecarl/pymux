"""
Jobs through a real client and a real server.

The suites beside this judge each half with the other half faked:
the packet tests read what a stub socket was sent, and the job tests
set the caller context by hand. This judges the seam they meet at: a
real `pymux` CLI process with an agent session in its environment, a
real server daemon on a socket, and the stamp, lookup, directory and
variables that come out.

No pty and no attach: detached commands are the whole subject, so a
daemon and `run_cli` are the whole fixture. `drive_with_pty.py` owns
the shape; this borrows nothing but the idea.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fairclock import Deadline, pids_naming
from fairclock import subprocess as fair_subprocess
from libpymux.agentic import AGENT_SESSION_VARS

#: How long one CLI call may take. A detached command answers at
#: once; anything slower is the server not answering at all.
CLI_TIMEOUT = 20


def _wait_for_server(sock_path, timeout: float = 10.0) -> None:
    "Hold until the daemon answers on its socket, or fail the test."
    deadline = Deadline(timeout, pids_naming(str(Path(sock_path).parent)))
    while not deadline.passed():
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(str(sock_path))
                return
            finally:
                sock.close()
        except OSError:
            time.sleep(0.05)
    pytest.fail("no server answered on %s in %s" % (sock_path, deadline))


@pytest.fixture
def server(tmp_path):
    """
    A server daemon with nothing in it, and its socket.

    `new-session -d` starts the daemon without attaching, the way a
    person starts one, and `kill-server` ends it. The pane sleeps so
    the server outlives every command of the test.
    """
    sock_path = tmp_path / "jobs.sock"
    started = subprocess.run(
        [sys.executable, "-m", "pymux", "-S", str(sock_path), "new-session", "-d", "-s", "test", "sleep 60"],
        capture_output=True,
        timeout=CLI_TIMEOUT,
        check=False,
    )
    assert started.returncode == 0, started.stderr.decode()
    _wait_for_server(sock_path)
    try:
        yield sock_path
    finally:
        subprocess.run(
            [sys.executable, "-m", "pymux", "-S", str(sock_path), "kill-server"],
            capture_output=True,
            timeout=CLI_TIMEOUT,
            check=False,
        )


def test_a_detached_session_runs_its_program_with_nobody_connected(tmp_path):
    """
    `new-session -d` runs its program at once, as tmux does. The first
    window opens when something first connects, and the detached start
    sent nothing: the program waited for a client that may never come.
    """
    sock_path = tmp_path / "alone.sock"
    ran = tmp_path / "ran"
    started = subprocess.run(
        [sys.executable, "-m", "pymux", "-S", str(sock_path), "new-session", "-d", "touch %s && sleep 60" % ran],
        capture_output=True,
        timeout=CLI_TIMEOUT,
        check=False,
    )
    assert started.returncode == 0, started.stderr.decode()
    try:
        # Nothing touches the socket here: a command would open the window.
        deadline = Deadline(10, pids_naming(str(tmp_path)))
        while not ran.exists() and not deadline.passed():
            time.sleep(0.05)
        assert ran.exists(), "the program had not run in %s" % (deadline,)
    finally:
        subprocess.run(
            [sys.executable, "-m", "pymux", "-S", str(sock_path), "kill-server"],
            capture_output=True,
            timeout=CLI_TIMEOUT,
            check=False,
        )


def cli(sock_path, *args, env=None, cwd=None):
    """
    One detached command, as a real CLI process.

    The environment is the test process's own with every agent
    variable scrubbed first, so a session id the developer happens to
    carry never leaks into an "anonymous" call; what `env` names is
    then the whole agent environment of the call. The directory
    defaults to the test process's own.
    """
    full_env = {key: value for key, value in os.environ.items() if key not in AGENT_SESSION_VARS}
    full_env.update(env or {})
    # In fair time, and the server's with it: `upgrade-server` waits for a
    # check that imports all of pymux, which under a loaded gate took
    # more than 20 s of wall time. The server is found by the test's
    # directory, not by its socket: an upgraded one has no -S in its argv,
    # only the --log there. Lillecarl/pyterm#1000.
    return fair_subprocess.run(
        [sys.executable, "-m", "pymux", "-S", str(sock_path), *[str(a) for a in args]],
        CLI_TIMEOUT,
        pids_naming(str(Path(sock_path).parent)),
        capture_output=True,
        env=full_env,
        cwd=str(cwd) if cwd is not None else None,
    )


def test_a_cli_session_stamps_and_finds_its_job(server):
    first = cli(server, "run-job", "--tag", "e2e", "--timeout", "20", "echo one", env={"OPENCODE_SESSION_ID": "e2e-1"})
    assert first.returncode == 0, first.stderr
    second = cli(server, "run-job", "--tag", "e2e", "--timeout", "20", "echo two", env={"OPENCODE_SESSION_ID": "e2e-2"})
    assert second.returncode == 0, second.stderr

    # The caller's own job answers, though another session's job is
    # newer-or-older beside it; naming that session scopes to it; and
    # with no caller at all the lookup still reaches a job rather than
    # nothing.
    shown = cli(server, "show-job", "--tag", "e2e", env={"OPENCODE_SESSION_ID": "e2e-1"})
    assert shown.returncode == 0, shown.stderr
    assert "one" in shown.stdout.decode() and "two" not in shown.stdout.decode()

    scoped = cli(server, "show-job", "--tag", "e2e", "--session", "e2e-2")
    assert scoped.returncode == 0, scoped.stderr
    assert "two" in scoped.stdout.decode() and "one" not in scoped.stdout.decode()

    listed = cli(server, "list-jobs", env={"OPENCODE_SESSION_ID": "e2e-1"})
    assert listed.returncode == 0, listed.stderr
    lines = listed.stdout.decode().splitlines()
    assert lines[0].startswith("1 ") and "[e2e,session=e2e-1]" in lines[0]
    assert lines[1].startswith("2 ") and "[e2e,session=e2e-2]" in lines[1]


def test_a_job_inherits_the_callers_directory_and_environment(server, tmp_path):
    run = cli(
        server,
        "run-job",
        "--tag",
        "e2e-env",
        "-w",
        "sh",
        "-c",
        "echo $E2E_MARKER; pwd",
        env={"E2E_MARKER": "from-the-caller"},
        cwd=tmp_path,
    )
    assert run.returncode == 0, run.stderr
    # `-w` answers with the output: the marker proves the variables,
    # and the directory proves the working directory.
    assert "from-the-caller" in run.stdout.decode()
    assert str(tmp_path) in run.stdout.decode()

    shown = cli(server, "show-job", "--tag", "e2e-env")
    assert shown.returncode == 0, shown.stderr
    assert "from-the-caller" in shown.stdout.decode()


def test_a_server_freezes_what_it_started_with(server):
    "The start heap stays out of every later scan, and the collector is timed. Lillecarl/pyterm#1016."
    answered = cli(server, "sql", "--json", "SELECT generation, frozen FROM collector ORDER BY generation")
    assert answered.returncode == 0, answered.stderr
    rows = json.loads(answered.stdout.decode())["rows"]
    assert rows and all(row["frozen"] > 10_000 for row in rows), rows


def test_saved_queries_answer_over_the_wire(server):
    cli(server, "run-job", "--tag", "e2e", "--timeout", "20", "echo one", env={"OPENCODE_SESSION_ID": "e2e-1"})
    answered = cli(server, "sql", "--json", "--run", "by_tag", "--param", "tag=session")
    assert answered.returncode == 0, answered.stderr
    rows = json.loads(answered.stdout.decode())["rows"]
    assert rows == [{"server": "", "id": 1, "command": "echo one"}]
