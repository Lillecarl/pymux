"""
An upgraded server keeps its pid, its panes and their programs.

A real daemon on a socket, upgraded by `upgrade-server`: the exec is the
subject, and only a process of its own can exec. A new build that fails
its check is refused with the reason, and one that passes it and then
crashes leaves a report that holds enough to fix it.
Lillecarl/pyterm#410, Lillecarl/pyterm#738.
"""

from __future__ import annotations

import glob
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import time

import anyio
import pytest
from fairclock import Deadline, pids_naming
from fairclock import anyio as fair_anyio
from libpymux.dialing import ChannelStream, dialing_unix
from libpymux.protocol import LOCAL_LINGER, Field, Framer, Packet
from libpymux.sockets import socket_directory
from libpymux.wire import encode_json
from test_jobs_over_the_socket import CLI_TIMEOUT, _wait_for_server, cli
from test_ssh_client import create_ssh_server
from tether.session import Settings

from pymux.mirror.dial import dial, dial_beside

#: What keeps a pane's program running past the test: teardown kills it.
#: `sleep 60` ended inside a test pinned to one loaded CPU, which took 90 s,
#: and its pane closed under the upgrade it was to survive.
OUTLIVES_THE_TEST = "sleep 3600"

#: What the counted pane prints: one numbered line every 20 ms, past the
#: upgrade, then it touches a file and waits.
COUNT = 'i=0; while [ $i -lt %d ]; do i=$((i+1)); echo "line $i"; sleep 0.02; done; touch %s; ' + OUTLIVES_THE_TEST
LINES = 300

#: The file the counted pane touches once it printed every line.
COUNTED = "counted"

#: The server's log, in the test's directory.
LOG = "server.log"

#: A new build that starts, then cannot read the snapshot it was handed:
#: the version it reads is one more than the file's.
CANNOT_RESUME = """#!/bin/sh
exec %(python)s -c '
import sys
from pymux.core.snapshot import read
read.SNAPSHOT_VERSION += 1
from pymux.entry_points.run_pymux import run
run()
' "$@"
"""

#: A new build with a module of pymux that raises when it is imported.
CANNOT_IMPORT = """#!/bin/sh
exec %(python)s -c '
import pymux
pymux.__path__.append("%(extra)s")
from pymux.entry_points.run_pymux import run
run()
' "$@"
"""

#: The module `CANNOT_IMPORT` adds.
BROKEN_MODULE = 'raise RuntimeError("broken on purpose, at import")\n'

#: A new build that passes the check, then crashes as it resumes.
CRASHES_AFTER_THE_EXEC = """#!/bin/sh
exec %(python)s -c '
from pymux.core import upgrade
async def start(pymux):
    raise RuntimeError("broken on purpose, after the exec")
upgrade.start = start
from pymux.entry_points.run_pymux import run
run()
' "$@"
"""


def _new_build(tmp_path, script: str, **values) -> list[str]:
    "A wrapper that starts this build with `script`'s change."
    wrapper = tmp_path / "new-build"
    wrapper.write_text(script % {"python": shlex.quote(sys.executable), **values})
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return [str(wrapper)]


def _deadline(sock) -> Deadline:
    "`CLI_TIMEOUT` of fair time, for this test's server and what it runs."
    return Deadline(CLI_TIMEOUT, pids_naming(str(sock.parent)))


def _server_side(sock) -> str:
    "Whether the server still runs, and its log: a failed command alone cannot say which end went. Lillecarl/pyterm#1002."
    log = sock.parent / LOG
    said = log.read_text() if log.exists() else "(no log)\n"
    running = []
    for pid in pids_naming(str(sock.parent)):
        try:
            argv = open("/proc/%d/cmdline" % pid, "rb").read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        running.append("  %d %s" % (pid, argv))
    # faulthandler writes a fatal signal beside the log, not in it.
    stacks = "".join(
        "%s:\n%s\n" % (path.name, path.read_text(errors="replace")[-4000:])
        for path in sorted(sock.parent.glob("stacks-*.log"))
        if path.stat().st_size
    )
    return "processes of this test:\n%s\nthe server's log:\n%s%s" % ("\n".join(running) or "  none", said, stacks)


#: An upgrade slower than this leaves the server's side in the run's
#: output. Loaded passes took 54 s and left nothing to read, while a
#: failure took 46 s and printed the log. Lillecarl/pyterm#1000.
SLOW_UPGRADE = 20.0


def _keep_if_slow(sock, case: str, took: float) -> None:
    "Copy the server's side into `$out` of the check's run, which keeps it."
    kept = os.environ.get("out")
    if took < SLOW_UPGRADE or kept is None or not os.path.isdir(kept):
        return
    path = os.path.join(kept, "slow-upgrade-%s-%d.log" % (case, os.getpid()))
    with open(path, "w") as f:
        f.write("upgrade-server took %.1f s\n%s" % (took, _server_side(sock)))


def _answer(sock, *args) -> str:
    done = cli(sock, *args)
    assert done.returncode == 0, "%s\n%s" % (done.stderr.decode(), _server_side(sock))
    return done.stdout.decode()


def _once_it_answers(sock, *args) -> str:
    "The answer of a server that may be between two builds."
    deadline = _deadline(sock)
    while True:
        done = cli(sock, *args)
        if done.returncode == 0:
            return done.stdout.decode()
        if deadline.passed():
            pytest.fail("no answer to %s in %s: %s\n%s" % (args, deadline, done.stderr.decode(), _server_side(sock)))
        time.sleep(0.1)


def _counted(sock) -> list[int]:
    """
    The numbers the counting pane printed, once it printed them all.

    The file comes first: each capture is a CLI process, 0.17 CPU
    seconds measured, and the count takes six seconds.
    """
    deadline = _deadline(sock)
    while not (sock.parent / COUNTED).exists() and not deadline.passed():
        time.sleep(0.05)
    counting = _pane(sock, 0)
    while True:
        text = _answer(sock, "capture-pane", "-p", "-S", "-", "-t", counting)
        numbers = [int(line.split()[1]) for line in text.splitlines() if line.startswith("line ")]
        if LINES in numbers or deadline.passed():
            return numbers
        time.sleep(0.1)


def _log_of(sock) -> str:
    "What the server logged, for a failure to show."
    path = sock.parent / LOG
    return path.read_text() if path.exists() else "(no log)"


def _stacks_of(sock) -> str:
    "The stacks of a server that hangs: SIGUSR1 has it write them beside its log."
    pid = _server_pid(sock)
    stacks = sock.parent / ("stacks-%d.log" % pid)
    os.kill(pid, signal.SIGUSR1)
    deadline = _deadline(sock)
    while not (stacks.exists() and stacks.stat().st_size) and not deadline.passed():
        time.sleep(0.1)
    return stacks.read_text() if stacks.exists() else "(no stacks)"


def _server_pid(sock) -> int:
    return int(_once_it_answers(sock, "display-message", "-p", "#{pid}"))


def _what_survives(sock) -> tuple[str, ...]:
    """
    Every pane with the pid of its program, a paste buffer, and the key
    bindings with one bound since the start.
    """
    return (
        _once_it_answers(sock, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"),
        _once_it_answers(sock, "show-buffer", "-b", "kept"),
        _once_it_answers(sock, "list-keys"),
        _once_it_answers(sock, "sql", "--list"),
    )


#: Whether a process's parent, environment, fds and state can be read
#: from /proc. Linux keeps them there; macOS keeps them behind libproc,
#: and its run holds what the panes and their programs do instead.
READS_PROC = sys.platform.startswith("linux")


def _inheritable(pid: int) -> list[str]:
    """
    Every fd above 2 of `pid` that an exec would carry. The resumed
    server forks panes for weeks, and none of them may get a pty.
    """
    found = []
    for fd in os.listdir("/proc/%d/fd" % pid):
        if int(fd) <= 2:
            continue
        # The server runs while this reads: an fd it closed after the
        # listing is not one an exec would carry.
        try:
            with open("/proc/%d/fdinfo/%s" % (pid, fd)) as info:
                flags = next(int(line.split()[1], 8) for line in info if line.startswith("flags:"))
            if not flags & os.O_CLOEXEC:
                found.append("%s -> %s" % (fd, os.readlink("/proc/%d/fd/%s" % (pid, fd))))
        except FileNotFoundError:
            continue
    return found


def _parent_of(pid: int) -> int:
    with open("/proc/%d/stat" % pid) as f:
        return int(f.read().rsplit(")", 1)[1].split()[1])


def _gone(pid: int) -> bool:
    "Whether `pid` has ended. A zombie its new parent has yet to reap has."
    if not READS_PROC:
        # No /proc to say "zombie"; launchd reaps an orphan at once.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"
    # ESRCH: it was reaped between the open and the read. Lillecarl/pyterm#1000.
    except FileNotFoundError, ProcessLookupError:
        return True


def test_kill_server_ends_its_programs(server):
    "A server that ends on purpose takes its programs along. Lillecarl/pyterm#738."
    pids = [int(one) for one in _answer(server, "list-panes", "-F", "#{pane_pid}").split()]

    cli(server, "kill-server")

    deadline = _deadline(server)
    while not all(_gone(pid) for pid in pids):
        assert not deadline.passed(), "a program outlived kill-server by %s" % deadline
        time.sleep(0.05)


def _leftovers(*pids: int) -> list[str]:
    """
    What these servers' upgrades left. Only theirs: the directory is
    shared, and a test on another worker can be mid-upgrade beside this one.
    """
    return [
        path for pid in pids for path in glob.glob(os.path.join(socket_directory(), "pymux.core.upgrade.%d.*" % pid))
    ]


@pytest.fixture
def server(tmp_path):
    "A daemon with a pane that counts, and a shell beside it."
    sock = tmp_path / "upgrade.sock"
    count = tmp_path / "count.sh"
    count.write_text(COUNT % (LINES, shlex.quote(str(tmp_path / COUNTED))))
    # The log names the directory a crash report goes to, and every
    # image of the server writes it.
    started = cli(sock, "--log", tmp_path / LOG, "new-session", "-d", "-x", "80", "-y", "24", "sh %s" % count)
    assert started.returncode == 0, started.stderr.decode()
    _wait_for_server(sock)
    try:
        _answer(sock, "split-window", "-d", "--tag", "shell", "sh")
        _answer(sock, "set-buffer", "-b", "kept", "pasted after the upgrade")
        _answer(sock, "bind-key", "-n", "F5", "display-message", "bound at run time")
        _answer(sock, "sql", "--save", "kept", "SELECT id FROM jobs")
        yield sock
    finally:
        cli(sock, "kill-server")


def _pane(sock, which: int) -> str:
    "The id of the counting pane (0) or the shell (1)."
    if which == 1:
        # By its tag: a later `split-window -d` goes beside the counting
        # pane, which stays active, and so before the shell.
        return _answer(sock, "list-panes", "--tag", "shell", "-F", "#{pane_id}").split()[0]
    return _answer(sock, "list-panes", "-F", "#{pane_id}").split()[which]


def _shell_answers(sock) -> None:
    "Type into the shell pane, and read what it printed back."
    shell = _pane(sock, 1)
    _answer(sock, "send-keys", "-t", shell, "echo mar''ker", "Enter")
    deadline = _deadline(sock)
    while "marker" not in _answer(sock, "capture-pane", "-p", "-t", shell):
        assert not deadline.passed(), "the shell did not answer in %s" % deadline
        time.sleep(0.1)


def _cmdline(pid: int) -> list[bytes]:
    with open("/proc/%d/cmdline" % pid, "rb") as f:
        return f.read().split(b"\0")


@pytest.mark.parametrize("new_build", ["same", "cannot-resume", "cannot-import"])
def test_an_upgrade_keeps_every_pane_and_its_program(server, tmp_path, new_build):
    before = _what_survives(server)
    old = _server_pid(server)
    command = [sys.executable, "-m", "pymux"]
    if new_build == "cannot-resume":
        command = _new_build(tmp_path, CANNOT_RESUME)
        reason = "snapshot version"
    elif new_build == "cannot-import":
        extra = tmp_path / "extra"
        extra.mkdir()
        (extra / "broken_on_purpose.py").write_text(BROKEN_MODULE)
        command = _new_build(tmp_path, CANNOT_IMPORT, extra=extra)
        reason = "pymux.broken_on_purpose does not import"

    began = time.monotonic()
    try:
        said = cli(server, "upgrade-server", shlex.join(command))
    except subprocess.TimeoutExpired as timed_out:
        # The server logs each step's time. Lillecarl/pyterm#1000.
        raise AssertionError("%s\n%s" % (timed_out, _server_side(server))) from timed_out
    _keep_if_slow(server, new_build, time.monotonic() - began)
    if new_build == "same":
        # The server answers before the exec. A client that reads no
        # answer says so and fails. Lillecarl/pyterm#608.
        assert said.returncode == 0, said.stderr.decode()
    else:
        # Refused, with the reason, and the log holds the whole of it.
        assert said.returncode != 0
        assert reason in said.stderr.decode() + said.stdout.decode()
        logged = (tmp_path / LOG).read_text()
        assert "failed its check, so the upgrade is refused" in logged
        assert reason in logged
        if new_build == "cannot-import":
            assert "broken on purpose, at import" in logged

    assert _what_survives(server) == before
    # The same process serves either way: an exec keeps the pid.
    pid = _server_pid(server)
    assert pid == old
    if READS_PROC:
        assert (b"resume-server" in _cmdline(pid)) == (new_build == "same")
    _answer(server, "split-window", "-d", OUTLIVES_THE_TEST)
    newest = max(int(one) for one in _answer(server, "list-panes", "-F", "#{pane_pid}").split())
    if READS_PROC:
        # The server forks its programs itself.
        assert _parent_of(newest) == pid
        assert _inheritable(pid) == []
    numbers = _counted(server)
    assert numbers == list(range(1, LINES + 1))
    _shell_answers(server)
    assert _leftovers(old) == []


def test_an_upgrade_reads_the_changed_file_and_keeps_what_a_person_set(tmp_path):
    "Lillecarl/pyterm#969, Lillecarl/pyterm#970."
    sock = tmp_path / "configured.sock"
    conf = tmp_path / "pymux.conf"
    conf.write_text(
        "bind-key a display-message old-a\n"
        "bind-key b display-message old-b\n"
        "set-hook pane-died 'display-message old-died'\n"
        "set-option -g status-left old\n"
        "set-option -g status-right old\n"
    )
    started = cli(sock, "-f", conf, "--log", tmp_path / LOG, "new-session", "-d", "-x", "80", "-y", "24", "sh")
    assert started.returncode == 0, started.stderr.decode()
    _wait_for_server(sock)
    try:
        _answer(sock, "bind-key", "b", "display-message", "mine")
        _answer(sock, "set-option", "-g", "status-right", "mine")
        conf.write_text(
            "bind-key a display-message new-a\n"
            "bind-key b display-message new-b\n"
            "set-hook pane-died 'display-message new-died'\n"
            "set-option -g status-left new\n"
            "set-option -g status-right new\n"
        )
        said = cli(sock, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"]))
        assert said.returncode == 0, said.stderr.decode()

        keys = _once_it_answers(sock, "list-keys")
        assert "display-message new-a" in keys and "display-message mine" in keys, keys
        assert "old-a" not in keys and "new-b" not in keys, keys
        assert "new-died" in _once_it_answers(sock, "show-hooks")
        assert _once_it_answers(sock, "show-options", "-g", "status-left").split() == ["new"]
        assert _once_it_answers(sock, "show-options", "-g", "status-right").split() == ["mine"]
    finally:
        cli(sock, "kill-server")


def test_a_build_that_crashes_after_the_exec_leaves_a_report(server, tmp_path):
    """
    It passed the check, so the server exec'd it, and it crashed loading
    the snapshot. The panes go with it; what is needed to fix it stays.
    """
    old = _server_pid(server)
    said = cli(server, "upgrade-server", shlex.join(_new_build(tmp_path, CRASHES_AFTER_THE_EXEC)))
    assert said.returncode == 0, said.stderr.decode()

    deadline = _deadline(server)
    while not (reports := list(tmp_path.glob("crash-%d-*.log" % old))):
        assert not deadline.passed(), "no crash report in %s: %s" % (deadline, (tmp_path / LOG).read_text())
        time.sleep(0.1)
    while not _gone(old):
        assert not deadline.passed(), "the crashed server still runs after %s" % deadline
        time.sleep(0.1)
    # The clients' sessions stay beside it: what the crash cost them.
    kept, sessions = sorted(_leftovers(old))
    assert sessions == kept + ".sessions"
    try:
        (report,) = reports
        text = report.read_text()
        assert "while resuming from the snapshot %s, which is kept" % (kept,) in text
        assert "RuntimeError: broken on purpose, after the exec" in text
        # The chain: the error, and every frame down to the one that raised.
        assert "Traceback (most recent call last)" in text
        assert "in resumed" in text
        assert "Every thread:" in text
        assert "Current thread" in text or "Thread 0x" in text
        assert "argv" in text and "resume-server" in text
        # The log's last line names the report.
        assert str(report) in (tmp_path / LOG).read_text()
    finally:
        os.unlink(kept)
        os.unlink(sessions)


#: A job that counts, then waits for the file `GO` past the upgrade: the
#: check alone can take longer than the count.
JOB_COUNT = (
    'i=0; while [ $i -lt %d ]; do i=$((i+1)); echo "job $i"; sleep 0.02; done; '
    "while [ ! -e %s ]; do sleep 0.05; done; exit 3"
)
GO = "go"


def _job_count(sock) -> str:
    return JOB_COUNT % (LINES, shlex.quote(str(sock.parent / GO)))


@pytest.mark.parametrize("streams", [["--pty"], []], ids=["on a terminal", "on pipes"])
def test_an_upgrade_keeps_a_running_job(server, streams):
    "The exec keeps it a child, so the new image reads it on and hears its end. Lillecarl/pyterm#738."
    job = _answer(server, "run-job", *streams, _job_count(server)).strip()
    said = cli(server, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"]))
    assert said.returncode == 0, said.stderr.decode()
    (server.parent / GO).touch()

    waited = cli(server, "wait-job", job)
    assert "job %s exited 3" % job in waited.stderr.decode(), _log_of(server)
    numbers = [int(line.split()[1]) for line in waited.stdout.decode().splitlines() if line.startswith("job ")]
    assert numbers == list(range(1, LINES + 1))


def _pane_ids(sock) -> set[str]:
    return set(_answer(sock, "list-panes", "-F", "#{pane_id}").split())


def test_an_upgrade_keeps_a_pane_that_views_a_job(server):
    "The new server views the job again, and says once how it ended. Lillecarl/pyterm#717."
    job = _answer(server, "run-job", _job_count(server)).strip()
    split = _answer(server, "split-window", "-d", "-P", "-F", "#{pane_id}").strip()
    before = _pane_ids(server)
    # The viewer takes the place of the split, under an id of its own.
    _answer(server, "view-job", "-k", "-t", split, job)
    (viewer,) = _pane_ids(server) - before
    said = cli(server, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"]))
    assert said.returncode == 0, said.stderr.decode()
    (server.parent / GO).touch()

    ended = "[job %s exited 3]" % job
    deadline = _deadline(server)
    while ended not in (text := _answer(server, "capture-pane", "-p", "-S", "-", "-t", viewer)):
        assert not deadline.passed(), "the viewer did not say how the job ended in %s" % deadline
        time.sleep(0.1)
    assert text.count(ended) == 1
    numbers = [int(line.split()[1]) for line in text.splitlines() if line.startswith("job ")]
    assert numbers == list(range(1, LINES + 1))


#: Ignores SIGHUP and writes its pid. `exec` keeps the pid, and an
#: ignored signal stays ignored across it.
IGNORES_HUP = "trap '' HUP; echo $$ > %s; exec sleep 600"


def test_an_upgrade_kills_a_program_still_in_its_grace(server, tmp_path):
    "A pane closed just before an upgrade is in no snapshot, so the old server ends its program. Lillecarl/pyterm#1."
    written = tmp_path / "ignores.pid"
    command = "sh -c %s" % shlex.quote(IGNORES_HUP % shlex.quote(str(written)))
    pane = _answer(server, "split-window", "-d", "-P", "-F", "#{pane_id}", command).strip()
    deadline = _deadline(server)
    while not (text := written.read_text().strip() if written.exists() else ""):
        assert not deadline.passed(), "the program did not write its pid in %s" % deadline
        time.sleep(0.05)
    pid = int(text)

    _answer(server, "kill-pane", "-t", pane)
    said = cli(server, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"]))
    assert said.returncode == 0, said.stderr.decode()

    deadline = _deadline(server)
    while not _gone(pid):
        assert not deadline.passed(), "a program that ignores SIGHUP outlived the upgrade by %s" % deadline
        time.sleep(0.05)


def _dead(sock, pane: str) -> str:
    listed = _once_it_answers(sock, "list-panes", "-a", "-F", "#{pane_id} #{pane_dead}")
    return dict(line.split() for line in listed.splitlines()).get(pane, "gone")


def test_an_upgrade_keeps_a_pane_whose_program_ended(server):
    "remain-on-exit keeps it, with its screen and no program to carry. Lillecarl/pyterm#740."
    _answer(server, "set-option", "-g", "remain-on-exit", "on")
    pane = _answer(server, "split-window", "-d", "-P", "-F", "#{pane_id}", "sh -c 'echo last words; exit 3'").strip()
    deadline = _deadline(server)
    while _dead(server, pane) != "1":
        assert not deadline.passed(), "the program did not end in %s" % deadline
        time.sleep(0.05)

    said = cli(server, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"]))
    assert said.returncode == 0, said.stderr.decode()

    assert _dead(server, pane) == "1", _log_of(server)
    assert "last words" in _once_it_answers(server, "capture-pane", "-p", "-t", pane)
    _answer(server, "respawn-pane", "-t", pane, OUTLIVES_THE_TEST)
    _shell_answers(server)


def test_a_build_that_ends_without_a_word_is_refused(server):
    before = _what_survives(server)
    refused = cli(server, "upgrade-server", shlex.join(["sh", "-c", "exit 3"]))
    assert refused.returncode != 0
    assert "ended with 3" in refused.stderr.decode() + refused.stdout.decode()
    assert _what_survives(server) == before
    _shell_answers(server)
    assert _leftovers(_server_pid(server)) == []


async def _run_on(stream: ChannelStream, command: str) -> str:
    "Run `command` on a connection, and say what it printed."
    await stream.send(encode_json({Field.CMD: Packet.RUN_COMMAND, Field.DATA: command, Field.PANE_ID: None}))
    framer, printed = Framer(), []
    while True:
        try:
            data = await stream.receive()
        except anyio.EndOfStream:
            return "".join(printed)
        for packet in map(json.loads, framer.feed(data)):
            if packet[Field.CMD] == Packet.OUT:
                printed.append(packet[Field.DATA])


async def test_an_upgrade_keeps_the_session_a_client_holds(server):
    """
    The new build serves the session on, and ends the connection the old
    one held: the client opens the next on the same session, with no new
    socket. Lillecarl/pyterm#1135.
    """
    with fair_anyio.fail_after(CLI_TIMEOUT, pids_naming(str(server.parent))):
        async with dialing_unix(str(server)) as held:
            said = await anyio.to_thread.run_sync(
                cli, server, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"])
            )
            assert said.returncode == 0, said.stderr.decode()
            with pytest.raises(anyio.EndOfStream):
                await held.receive()
            assert held.session.failure is None
            carriers = held.session.carriers
            assert carriers > 1, "the session never reached the new build"
            assert "kept" in await _run_on(await held.beside(), "display-message -p kept")
            assert held.session.carriers == carriers
    assert "Serving " in _log_of(server)
    assert _leftovers(_server_pid(server)) == []


#: A new build that takes `%(seconds)s` seconds to start serving after the exec.
SLOW_TO_RESUME = """#!/bin/sh
case " $* " in *" resume-server "*) sleep %(seconds)s ;; esac
exec %(python)s -m pymux "$@"
"""


@pytest.mark.parametrize("seconds", [2.0, LOCAL_LINGER + 3.0, Settings().hello_timeout + 3.0])
async def test_a_held_session_outlasts_a_slow_new_build(server, tmp_path, seconds):
    """
    The old carrier ends at the exec, which a client reads as the time to
    draw its notice. The session waits out a new build slower than the
    dialer's linger, and slower than a redial's wait for the Hello: the
    server announced the handover. Lillecarl/pyterm#1135, Lillecarl/pyterm#1140.
    """
    command = _new_build(tmp_path, SLOW_TO_RESUME, seconds=seconds)
    with fair_anyio.fail_after(CLI_TIMEOUT + seconds, pids_naming(str(server.parent))):
        async with dialing_unix(str(server)) as held:
            session = held.session
            await session.wait_for_carrier()
            first = session.carriers
            said = await anyio.to_thread.run_sync(cli, server, "upgrade-server", shlex.join(command))
            assert said.returncode == 0, said.stderr.decode()
            await session.wait_for_carrier_end(first)
            ended = anyio.current_time()
            await session.wait_for_carrier(first + 1)
            # Load only stretches the gap: the old carrier ended while the new build slept.
            assert anyio.current_time() - ended >= seconds - 0.5, "the old carrier outlived the exec"
            with pytest.raises(anyio.EndOfStream):
                await held.receive()
            assert "kept" in await _run_on(await held.beside(), "display-message -p kept")


def test_a_link_goes_on_on_the_session_across_a_real_upgrade(server, tmp_path):
    "A peer daemon linked to the server goes on on its session after the exec. Lillecarl/pyterm#1135."
    peer = tmp_path / "peer.sock"
    peer_log = tmp_path / "peer.log"
    started = cli(peer, "--log", peer_log, "new-session", "-d", "-x", "80", "-y", "24", OUTLIVES_THE_TEST)
    assert started.returncode == 0, started.stderr.decode()
    _wait_for_server(peer)
    try:
        _answer(peer, "connect", str(server))
        deadline = _deadline(server)
        while _answer(peer, "display-message", "-p", "#{link_bytes_down}").strip() in ("", "0"):
            assert not deadline.passed(), "the peer never linked in %s" % deadline
            time.sleep(0.1)

        said = cli(server, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"]))
        assert said.returncode == 0, said.stderr.decode()
        while "goes on, on the session the server kept" not in peer_log.read_text():
            if deadline.passed():
                pytest.fail(
                    "the link did not go on in %s:\n%s\n%s\n%s"
                    % (deadline, peer_log.read_text(), _server_side(server), _stacks_of(server))
                )
            time.sleep(0.1)
        # The peer says so at its next carrier, before it opens the channel the server logs.
        while "A client connects again on its session" not in _log_of(server):
            assert not deadline.passed(), "the server never served the link again in %s:\n%s" % (
                deadline,
                _log_of(server),
            )
            time.sleep(0.1)
    finally:
        cli(peer, "kill-server")


async def test_a_session_over_ssh_outlasts_a_real_upgrade(server, tmp_path):
    "Each carrier is a channel of one SSH connection; the next one reaches the new build. Lillecarl/pyterm#1135."
    ssh_server, port, key = await create_ssh_server(tmp_path, str(server))
    try:
        with fair_anyio.fail_after(CLI_TIMEOUT, pids_naming(str(server.parent))):
            async with anyio.create_task_group() as tasks:
                address = "ssh://127.0.0.1:%d%s" % (port, server)
                link = await dial(address, None, tasks, known_hosts=None, client_keys=[key], username="anybody")
                session = link.stream.session
                await session.wait_for_carrier()
                first = session.carriers
                said = await anyio.to_thread.run_sync(
                    cli, server, "upgrade-server", shlex.join([sys.executable, "-m", "pymux"])
                )
                assert said.returncode == 0, said.stderr.decode()
                await session.wait_for_carrier_end(first)
                assert await link.next_connection(first, anyio.current_time() + CLI_TIMEOUT)
                assert "kept" in await _run_on(await dial_beside(link), "display-message -p kept")
                await link.aclose()
    finally:
        ssh_server.close()


#: A new build that passes its check, then is gone when the server execs it.
GONE_AFTER_THE_CHECK = """#!/bin/sh
%(python)s -m pymux "$@"
said=$?
rm -f "$0"
exit $said
"""


async def test_an_exec_that_fails_serves_the_sessions_again(server, tmp_path):
    "The sessions were handed over for the exec: the old build takes them back. Lillecarl/pyterm#1135."
    old = _server_pid(server)
    with fair_anyio.fail_after(CLI_TIMEOUT, pids_naming(str(server.parent))):
        async with dialing_unix(str(server)) as held:
            said = await anyio.to_thread.run_sync(
                cli, server, "upgrade-server", shlex.join(_new_build(tmp_path, GONE_AFTER_THE_CHECK))
            )
            assert said.returncode == 0, said.stderr.decode()
            with pytest.raises(anyio.EndOfStream):
                await held.receive()
            assert held.session.failure is None
            assert "kept" in await _run_on(await held.beside(), "display-message -p kept")
    assert "failed after the caller was told it worked" in _log_of(server)
    assert _server_pid(server) == old
    assert _leftovers(old) == []
    _shell_answers(server)
