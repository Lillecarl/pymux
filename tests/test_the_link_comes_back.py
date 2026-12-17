"""
A client over SSH keeps the attachment when the link drops.

The panes run on the other machine and they survive a link that goes,
so the client shows a notice, counts down and opens the link again.
Lillecarl/pyterm#258.

**The round trip runs on a real pty and a real SSH stack.** The client
draws on the slave and the test reads the master, which is how the
notice is judged: the bytes a person would see. `test_ssh_client.py`
says why an asyncssh server stands in for sshd.
"""

from __future__ import annotations

import array
import fcntl
import os
import sys
import termios
import threading
import traceback
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import anyio
import pytest
from fairclock import Deadline
from libpymux.protocol import Field, Packet
from pywire.session import Settings
from test_ssh_client import create_key

from pymux.client import reconnect as reconnect_module
from pymux.client import relink
from pymux.client.reconnect import (
    Backoff,
    Internet,
    internet_reachable,
    link_may_come_back,
    notice,
    peer_link_may_come_back,
    watch_internet,
    why,
)
from pymux.client.relink import Relink, Wait
from pymux.client.ssh import SshClient
from pymux.core.main import Pymux

PANE_COMMAND = "%s -c 'import time; time.sleep(30)'" % (sys.executable,)

#: What the server asks the outer terminal for, and the client never
#: does. A test waits for this to know that a frame arrived.
ALTERNATE_SCREEN = "\x1b[?1049h"


@pytest.fixture(autouse=True)
def the_probe_does_not_leave_this_machine(monkeypatch):
    """
    Keep the round trip off the network. The probe has its own test,
    and a reconnect that reaches for the real 9.9.9.9 would make every
    test here depend on where it runs.
    """

    async def answers(*arguments, **keywords):
        return True

    monkeypatch.setattr(reconnect_module, "internet_reachable", answers)


# ----------------------------------------------------------------------
# How long to wait.


def test_the_first_wait_is_short():
    "A link that blinked is back before a person notices."
    assert Backoff(random=lambda: 0.0).next() == 0.5


def test_the_wait_doubles():
    waits = Backoff(random=lambda: 0.0)
    assert [waits.next() for _ in range(5)] == [0.5, 1.0, 2.0, 4.0, 8.0]


def test_the_wait_stops_growing():
    waits = Backoff(random=lambda: 0.0)
    assert max(waits.next() for _ in range(50)) == 30.0


def test_a_wait_is_never_the_whole_wait_twice():
    """
    A machine that comes back takes every client it lost at once, and
    they all counted from the same moment.
    """
    waits = Backoff(random=lambda: 1.0)
    assert [waits.next() for _ in range(3)] == [0.25, 0.5, 1.0]


def test_jitter_never_takes_more_than_half():
    for turn in range(200):
        waits = Backoff()
        assert 0.25 <= waits.next() <= 0.5, turn


def test_a_link_that_came_back_waits_from_the_start_again():
    waits = Backoff(random=lambda: 0.0)
    for _ in range(5):
        waits.next()
    waits.reset()
    assert waits.next() == 0.5


# ----------------------------------------------------------------------
# Which failures come back.


def test_a_lost_connection_comes_back():
    import asyncssh

    assert link_may_come_back(asyncssh.ConnectionLost("Connection lost"))


def test_a_machine_that_does_not_answer_comes_back():
    assert link_may_come_back(ConnectionRefusedError(111, "Connection refused"))
    assert link_may_come_back(OSError(101, "Network is unreachable"))
    assert link_may_come_back(TimeoutError())


def test_a_name_that_does_not_resolve_comes_back():
    "A machine behind a VPN that is not up yet. The name arrives with it."
    import socket

    assert link_may_come_back(socket.gaierror(-2, "Name or service not known"))


def test_a_refused_key_never_comes_back():
    "A retry loop that re-offers a key is a machine for locking an account out."
    import asyncssh

    assert not link_may_come_back(asyncssh.PermissionDenied("Permission denied"))


def test_a_host_key_that_does_not_match_never_comes_back():
    import asyncssh

    assert not link_may_come_back(asyncssh.HostKeyNotVerifiable("Unknown host key"))


def test_a_socket_that_is_not_there_never_comes_back():
    "The far machine heard the question and said no. It says no again."
    import asyncssh

    assert not link_may_come_back(asyncssh.ChannelOpenError(2, "Connection refused"))


def test_a_peer_waits_for_a_server_that_restarts():
    "A refused channel is a server between two processes; a refused key still ends it. Lillecarl/pyterm#1092."
    import asyncssh

    assert peer_link_may_come_back(asyncssh.ChannelOpenError(2, "open failed"))
    assert peer_link_may_come_back(ConnectionRefusedError(111, "Connection refused"))
    assert not peer_link_may_come_back(asyncssh.PermissionDenied("Permission denied"))
    assert not peer_link_may_come_back(asyncssh.HostKeyNotVerifiable("Unknown host key"))


# ----------------------------------------------------------------------
# What the person reads.


def test_the_notice_names_the_machine_and_the_reason():
    lines = notice("dynhetz", "Connection lost", 4.0)

    assert "dynhetz" in lines[0]
    assert "Connection lost" in lines


def test_the_notice_counts_down():
    assert "4 seconds" in "\n".join(notice("dynhetz", "", 3.2))
    assert "1 second." in "\n".join(notice("dynhetz", "", 0.4))


def test_the_notice_says_both_keys():
    said = "\n".join(notice("dynhetz", "", 4.0))

    assert "any key" in said
    assert "q to leave" in said


def test_the_notice_says_what_the_internet_answered():
    "A lost link and a lost server look alike, so the probe is a line."
    assert "9.9.9.9 answers" in "\n".join(notice("dynhetz", "", 4.0, internet=True))
    assert "9.9.9.9 does not answer" in "\n".join(notice("dynhetz", "", 4.0, internet=False))


def test_the_notice_says_nothing_until_the_probe_answers():
    "The first moment has no answer yet, and a guess would be a lie."
    said = "\n".join(notice("dynhetz", "", 4.0))
    assert "9.9.9.9" not in said


def test_the_notice_says_it_is_trying_rather_than_counting():
    "The last second of a countdown must not hold while an attempt runs."
    said = "\n".join(notice("dynhetz", "", 0.0, internet=True, trying=True))

    assert "Trying to reach dynhetz now." in said
    assert "next try" not in said


def test_a_failure_with_nothing_to_say_is_named_by_its_kind():
    assert why(TimeoutError()) == "TimeoutError"
    assert why(OSError("Network is unreachable")) == "Network is unreachable"


async def test_the_probe_answers_whether_the_internet_is_there(monkeypatch):
    "A connection that opens is a network; one that fails is none."

    class Stream:
        async def aclose(self) -> None:
            pass

    async def answers(host, port):
        return Stream()

    monkeypatch.setattr(anyio, "connect_tcp", answers)
    assert await internet_reachable()

    async def refused(host, port):
        raise OSError(101, "Network is unreachable")

    monkeypatch.setattr(anyio, "connect_tcp", refused)
    assert not await internet_reachable()


async def test_the_reconnect_bounds_the_attempt(monkeypatch):
    """
    `asyncssh.connect` is given a bound on a reconnection, so a
    network that drops its packets cannot freeze the notice on the
    countdown's last second. The first attach is left alone.
    """
    import asyncssh

    seen = {}

    async def record(host, **asking):
        seen.update(asking)
        raise OSError("stop here")

    monkeypatch.setattr(asyncssh, "connect", record)
    client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")

    with pytest.raises(OSError):
        await client.connect()
    assert "connect_timeout" not in seen, "a first attach is not cut off"

    with pytest.raises(OSError):
        await client.connect(relink.CONNECT_TIMEOUT)
    assert seen["connect_timeout"] == relink.CONNECT_TIMEOUT


async def test_the_watch_keeps_the_last_answer(monkeypatch):
    "The watch probes again, so a network that comes back shows up."

    class Enough(Exception):
        pass

    answers = []

    async def probe(*arguments, **keywords):
        answers.append(len(answers))
        if len(answers) == 3:
            raise Enough
        return len(answers) == 1  # Up once, then down.

    monkeypatch.setattr(reconnect_module, "internet_reachable", probe)
    state = Internet()

    with pytest.raises(Enough):
        await watch_internet(state, every=0.0)

    assert len(answers) == 3
    assert state.value is False


# ----------------------------------------------------------------------
# A machine that was asleep. Lillecarl/pyterm#447.


class Link:
    "Something with the one method the suspend watch calls."

    def __init__(self) -> None:
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


class _TriesAtOnce:
    "A `relink.Waiting` that tries at once, and keeps the wait each countdown began with."

    def __init__(self) -> None:
        self.waits: list[float] = []
        self._counting = False

    def show(self, said, seconds, internet, trying):
        if not trying and not self._counting:
            self.waits.append(seconds)
        self._counting = not trying

    async def wait(self, seconds):
        await anyio.sleep(0)
        return Wait.NOW

    def done(self):
        pass


def _a_relink(dial) -> tuple[Relink, _TriesAtOnce]:
    waiting = _TriesAtOnce()
    links = Relink(waiting, dial=dial, abort=lambda link: None, watch_sleep=False)
    links.backoff = Backoff(random=lambda: 0.0)
    return links, waiting


async def test_a_link_that_drops_at_once_waits_longer_each_time():
    "A server that accepts and drops is not back: the wait grows. Lillecarl/pyterm#880."
    held: list[int] = []

    async def dial(timeout):
        return len(held)

    async def drops_at_once(link):
        held.append(link)
        return None if len(held) == 5 else ConnectionResetError("dropped")

    links, waiting = _a_relink(dial)
    await links.hold(0, drops_at_once)
    assert waiting.waits == pytest.approx([0.5, 1.0, 2.0, 4.0], abs=0.05)


async def test_a_refused_key_ends_the_retries():
    "A refused key is an answer, and asking again locks the account out. Lillecarl/pyterm#881."
    import asyncssh

    dialled: list[float] = []

    async def refuses(timeout):
        dialled.append(timeout)
        raise asyncssh.PermissionDenied("Permission denied")

    async def drops(link):
        return ConnectionResetError("dropped")

    links, _ = _a_relink(refuses)
    with pytest.raises(asyncssh.PermissionDenied):
        await links.hold(0, drops)
    assert dialled == [relink.CONNECT_TIMEOUT]


def moving_clocks(steps):
    """
    A `Relink.clocks` that walks through these `(wall, loop)` pairs.

    The last pair repeats, so a watch that keeps looking sees a
    machine whose clocks agree again -- which is what a machine that
    woke up looks like.
    """
    walked = list(steps)

    def clocks():
        return walked.pop(0) if len(walked) > 1 else walked[0]

    return clocks


async def _watched(client, link, seconds: float = 2.0) -> None:
    "Run the suspend watch until it ends or the time is up."
    with anyio.move_on_after(seconds):
        await client.relink.watch_for_suspend(link.abort)


def a_client() -> SshClient:
    "A client that never connects. Only its clock watch is under test."
    return SshClient("ssh://127.0.0.1/tmp/nowhere.sock")


async def test_a_clock_that_keeps_up_never_ends_the_link(monkeypatch):
    "The ordinary case: both clocks move together, for ever."
    monkeypatch.setattr(relink, "SUSPEND_POLL", 0.01)

    client = a_client()
    client.relink.clocks = moving_clocks([(100.0, 100.0), (101.0, 101.0), (102.0, 102.0), (103.0, 103.0)])
    link = Link()

    await _watched(client, link, seconds=0.2)

    assert not link.aborted


async def test_a_poll_that_ran_late_is_not_a_sleep(monkeypatch):
    """
    A machine under load runs a poll late, and both clocks show it. A
    gap has to be the difference between them, never the length of one.
    """
    monkeypatch.setattr(relink, "SUSPEND_POLL", 0.01)

    client = a_client()
    # Thirty seconds late, and the loop agrees it was thirty seconds.
    client.relink.clocks = moving_clocks([(100.0, 100.0), (130.0, 130.0)])
    link = Link()

    await _watched(client, link, seconds=0.2)

    assert not link.aborted, "a slow poll is not a suspend"


async def test_the_world_moving_without_the_loop_ends_the_link(monkeypatch):
    """
    What a closed lid looks like from inside the process: the wall
    clock jumped an hour and the loop's clock barely moved.
    """
    monkeypatch.setattr(relink, "SUSPEND_POLL", 0.01)

    client = a_client()
    client.relink.clocks = moving_clocks([(100.0, 100.0), (3700.0, 101.0)])
    link = Link()

    await _watched(client, link, seconds=0.2)

    assert link.aborted, "an hour asleep has to end the link"


async def test_a_gap_under_the_threshold_is_left_alone(monkeypatch):
    "Below the threshold nothing happens, so a stepped clock costs nothing."
    monkeypatch.setattr(relink, "SUSPEND_POLL", 0.01)

    client = a_client()
    gap = relink.SUSPEND_GAP - 1.0
    client.relink.clocks = moving_clocks([(100.0, 100.0), (100.0 + gap + 0.01, 100.01)])
    link = Link()

    await _watched(client, link, seconds=0.2)

    assert not link.aborted


# ----------------------------------------------------------------------
# The round trip.


class Held:
    "The connection the stand-in sshd accepted, so a test can drop it."

    connection = None


async def create_ssh_server(where: Path, socket_path: str):
    import asyncssh

    host_key, _ = create_key(where, "host")
    client_key, client_pub = create_key(where, "client")

    class OneSocket(asyncssh.SSHServer):
        def connection_made(self, conn) -> None:
            Held.connection = conn

        def begin_auth(self, username: str) -> bool:
            return True

        def unix_connection_requested(self, dest_path: str):
            return dest_path == socket_path

    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_factory=OneSocket,
        server_host_keys=[str(host_key)],
        authorized_client_keys=str(client_pub),
    )
    return server, server.get_addresses()[0][1], str(client_key)


class Terminal:
    """
    A pty for the client to draw on, and what it drew.

    The master is read by a thread of its own. Nothing drains it
    otherwise, and a pty holds only a few kilobytes: the client would
    stop in the middle of a frame.
    """

    def __init__(self, rows: int = 24, columns: int = 80) -> None:
        self.master, self.slave = os.openpty()
        fcntl.ioctl(
            self.slave,
            termios.TIOCSWINSZ,
            array.array("h", [rows, columns, 0, 0]),
        )
        self.stdin = open(self.slave, "rb", buffering=0, closefd=False)
        self.stdout = open(self.slave, "w", closefd=False)

        self._said = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self.master, 4096)
            except OSError:
                return
            if not data:
                return
            self._said.append(data)

    @property
    def said(self) -> str:
        return b"".join(self._said).decode("utf-8", "replace")

    def type(self, text: str) -> None:
        os.write(self.master, text.encode("utf-8"))

    def close(self) -> None:
        for one in (self.stdin, self.stdout):
            with suppress(Exception):
                one.close()
        for fd in (self.slave, self.master):
            with suppress(OSError):
                os.close(fd)


class Attached:
    "A server with one window, an SSH client on a pty, and the attach."

    def __init__(self, pymux, terminal, attach_finished, attach_error, client) -> None:
        self.pymux = pymux
        self.terminal = terminal
        self.attach_finished = attach_finished
        self.attach_error = attach_error
        self.client = client

    async def until(self, what, says, seconds: float = 20.0) -> None:
        """
        Wait for this to become true.

        **An attach that ended raises what ended it.** Without that a
        client which cannot even connect shows as twenty seconds of
        waiting for something else, and the reason is nowhere.

        `says` may be a function, read only on a failure, so what it
        reports is the state at the failure and not at the call.
        """

        def described() -> str:
            return says() if callable(says) else says

        # Server, sshd and client are all this process, so it is the
        # one whose time with no CPU a wait forgives.
        deadline = Deadline(seconds)
        while not deadline.passed():
            if what():
                return
            if self.attach_finished.is_set():
                if self.attach_error["error"] is not None:
                    raise self.attach_error["error"]
                raise AssertionError("The attach ended, waiting for %s." % (described(),))
            await anyio.sleep(0.05)
        raise AssertionError("Waited %s for %s." % (deadline, described()))

    async def wait_for_attach(self, seconds: float = 10.0) -> None:
        "Wait for the attach to end, raising what ended it."
        deadline = Deadline(seconds)
        while not self.attach_finished.is_set():
            if deadline.passed():
                raise TimeoutError("The attach did not end in %s." % (deadline,))
            await anyio.sleep(0.05)
        if self.attach_error["error"] is not None:
            raise self.attach_error["error"]

    def drop_the_link(self) -> None:
        "`abort` sends no disconnect message, the way a dead network does not."
        Held.connection.abort()


@asynccontextmanager
async def attached(monkeypatch, pymux=None, client_setup=None, **how):
    """
    Everything the round trip needs, torn down afterwards. `pymux` is a
    server to use instead of a plain one, and `client_setup` sees the
    client before it attaches.
    """
    import tempfile

    where = Path(tempfile.mkdtemp())
    socket_path = str(where / "pymux.sock")

    terminal = Terminal()
    monkeypatch.setattr(sys, "stdin", terminal.stdin)
    monkeypatch.setattr(sys, "stdout", terminal.stdout)

    pymux = pymux if pymux is not None else Pymux()
    pymux.serving.listen_on_socket(socket_path)

    async with pymux.running():
        await pymux.panes.create_window(PANE_COMMAND)
        await anyio.sleep(0.3)

        server, port, client_key = await create_ssh_server(where, socket_path)

        client = SshClient(
            "ssh://127.0.0.1:%d%s" % (port, socket_path),
            known_hosts=None,
            client_keys=[client_key],
            username="anybody",
        )
        if client_setup is not None:
            client_setup(client)

        scope = anyio.CancelScope()
        attach_finished = anyio.Event()
        attach_error: dict = {"error": None}

        async def _attach() -> None:
            with scope:
                try:
                    await client._attach(**how)
                except Exception as failed:
                    attach_error["error"] = failed
                finally:
                    attach_finished.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(_attach)
            try:
                yield Attached(pymux, terminal, attach_finished, attach_error, client)
            finally:
                scope.cancel()
                server.close()
                terminal.close()
                pymux.stop()
                for window in list(pymux.arrangement.windows):
                    for pane in list(window.panes):
                        if not pane.process.is_terminated:
                            pane.process.kill()


async def test_a_dropped_link_shows_a_notice_and_comes_back(monkeypatch):
    """
    The whole of Lillecarl/pyterm#258: attach, lose the link, read the
    notice, and be attached again afterwards.
    """
    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the first attach")
        # The alternate screen, which only the server asks for. The
        # client writes its own detection queries before that, so
        # "anything at all" would not say a frame arrived.
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        (old,) = it.pymux.connections
        it.drop_the_link()

        await it.until(lambda: "lost the server" in it.terminal.said, "the disconnected screen")
        assert "any key to try now" in it.terminal.said

        # A person who knows the link is back does not wait for the
        # countdown.
        it.terminal.type("\r")

        # The new link replaces the old session, so the server lets the
        # old client go then, not after its linger. Lillecarl/pyterm#1135.
        await it.until(lambda: len(it.pymux.connections) == 1 and old not in it.pymux.connections, "the second attach")

        # And the server lets it go, the way a detach does.
        for connection in list(it.pymux.connections):
            connection.detach_and_close()
        await it.wait_for_attach(10)


async def test_a_detach_over_ssh_unlinks_the_shared_memory_the_terminal_never_read(monkeypatch):
    "The probe of each connection is an object in /dev/shm, which outlives the client unless it unlinks it."
    async with attached(monkeypatch) as it:
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")
        carrier = it.client._shm
        assert carrier is not None and carrier._made, "the client made its probe"
        made = list(carrier._made)
        for connection in list(it.pymux.connections):
            connection.detach_and_close()
        await it.wait_for_attach(10)
    assert not [name for name in made if Path("/dev/shm", name).exists()]


async def test_a_machine_that_slept_comes_back_without_waiting(monkeypatch):
    """
    The whole of Lillecarl/pyterm#447, on the real stack.

    **Nothing drops the link here.** The stand-in sshd is untouched and
    the server is still serving; the only thing that changes is that
    this client's wall clock jumped an hour while its loop clock did
    not, which is what a closed lid leaves behind. So the notice and
    the reattach can only have come from the suspend watch.

    Without it the same moment costs four keepalive intervals of a
    frozen screen, because the timers that would notice were asleep
    too.
    """
    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the first attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        # An hour of sleep, from inside the process. Every later read
        # keeps the same offset, which is a machine that woke up and
        # whose clocks agree again.
        (old,) = it.pymux.connections
        real = it.client.relink.clocks
        it.client.relink.clocks = lambda: (real()[0] + 3600.0, real()[1])

        await it.until(lambda: "lost the server" in it.terminal.said, "the disconnected screen")

        it.terminal.type("\r")
        # The new link replaces the old session. Lillecarl/pyterm#1135.
        await it.until(lambda: len(it.pymux.connections) == 1 and old not in it.pymux.connections, "the second attach")

        for connection in list(it.pymux.connections):
            connection.detach_and_close()
        await it.wait_for_attach(10)


async def test_q_leaves_the_disconnected_screen(monkeypatch):
    """
    A person who is done with it does not wait for the countdown either.
    The server keeps the seat for the session's linger, which a client
    names, in case the link comes back. Lillecarl/pyterm#1135.
    """

    def linger_briefly(client: SshClient) -> None:
        client.settings = Settings(linger=0.5)

    async with attached(monkeypatch, client_setup=linger_briefly) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the attach")
        it.drop_the_link()
        await it.until(lambda: "lost the server" in it.terminal.said, "the disconnected screen")

        it.terminal.type("q")
        await it.wait_for_attach(10)

        deadline = Deadline(10.0)
        while it.pymux.connections and not deadline.passed():
            await anyio.sleep(0.05)
        assert not it.pymux.connections, "the server kept the client past its linger"


async def test_the_screen_says_it_is_trying_while_the_attempt_runs(monkeypatch):
    """
    An attempt can outlast its wait by far, and the screen has to say
    so instead of holding the last second of the countdown.
    """
    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        async def hangs(*_arguments):
            await anyio.sleep(30)

        it.client.connect = hangs
        it.drop_the_link()

        await it.until(lambda: "Trying to reach" in it.terminal.said, "the trying screen")

        it.terminal.type("q")
        await it.wait_for_attach(10)


async def test_a_failure_that_does_not_come_back_is_told_as_itself(monkeypatch, capsys):
    "Not as the task group it ended. Lillecarl/pyterm#648."
    import asyncssh

    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        async def refused(*_arguments):
            raise asyncssh.PermissionDenied("Permission denied")

        it.client.connect = refused
        it.drop_the_link()
        it.terminal.type("\r")
        await it.wait_for_attach(10)
    assert "cannot reach the server on 127.0.0.1: Permission denied" in capsys.readouterr().err


async def restart_as_an_exec(pymux: Pymux, keeping_sessions: bool) -> None:
    """
    What the exec of a restart does to the sessions here, once the
    clients read what they were told: the sessions end, and the next
    server serves on what an upgrade handed over, or nothing.
    """
    await pymux.serving.deliver()
    handed_over = pymux.serving.hand_over()
    pymux.serving.take_back(handed_over if keeping_sessions else None)


async def test_a_server_that_upgrades_is_reached_again_on_the_same_session(monkeypatch):
    """
    The next server serves the session on and ends the connection: the
    client attaches again beside it, over the same SSH connection.
    Lillecarl/pyterm#1135.
    """
    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the first attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")
        (old,) = it.pymux.connections
        session = it.client._last_session

        await old.say_restarting(5.0, "pymux is being upgraded.")
        await restart_as_an_exec(it.pymux, keeping_sessions=True)

        await it.until(lambda: len(it.pymux.connections) == 1 and old not in it.pymux.connections, "the attach again")
        assert it.client._last_session == session, "the client dialed a new session"

        for connection in list(it.pymux.connections):
            connection.detach_and_close()
        await it.wait_for_attach(10)


async def test_a_server_that_restarts_is_reached_again(monkeypatch):
    """
    A restart says `restarting` and then the old server's channel ends
    cleanly. That is not a detach: the next server takes the socket
    over, and the client goes back to it. Lillecarl/pyterm#411.
    """
    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the first attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        for connection in list(it.pymux.connections):
            await connection.say_restarting(5.0, "pymux is being upgraded.")
            connection.close_connection()
        await restart_as_an_exec(it.pymux, keeping_sessions=False)

        await it.until(lambda: "pymux is being upgraded." in it.terminal.said, "the restarting screen")
        it.terminal.type("\r")
        await it.until(lambda: len(it.pymux.connections) == 1, "the attach after the restart")

        for connection in list(it.pymux.connections):
            connection.detach_and_close()
        await it.wait_for_attach(10)


async def test_a_restarting_server_s_refusals_are_waited_out(monkeypatch):
    """
    sshd connects to the socket without blocking, so a server whose
    queue is full while it restarts refuses the channel: asyncssh says
    "open failed". Anywhere else that is an answer, and the client
    leaves. Inside the window the server named, the client tries again,
    by itself. Lillecarl/pyterm#752.
    """
    import asyncssh

    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the first attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        real = it.client.connect
        refusals = []

        async def refused_twice(*arguments):
            if len(refusals) < 2:
                refusals.append(True)
                raise asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "open failed")
            return await real(*arguments)

        it.client.connect = refused_twice
        # Whether the server's own write let the client go while it sent
        # the notice: the warning `say_restarting` logs for that does not
        # reach this log once a test on the same worker stopped the
        # loggers propagating. Lillecarl/pyterm#768.
        dropped = []
        for connection in list(it.pymux.connections):
            await connection.say_restarting(5.0, "pymux is being upgraded.")
            dropped.append(connection.closed)
            connection.close_connection()
        await restart_as_an_exec(it.pymux, keeping_sessions=False)

        # What the client left with says which way the notice was lost:
        # an EXIT from the server, or nothing. Lillecarl/pyterm#768.
        await it.until(
            lambda: len(it.pymux.connections) == 1,
            lambda: (
                "the attach after the refusals (exit code %s, restart wait %s, %d refused, dropped while told %s)"
                % (it.client.exit_code, it.client.restart_wait, len(refusals), dropped)
            ),
        )
        assert len(refusals) == 2

        for connection in list(it.pymux.connections):
            connection.detach_and_close()
        await it.wait_for_attach(10)


async def test_a_server_that_closes_the_connection_is_not_retried(monkeypatch):
    """
    A detach is the server closing the connection, and it means the
    person is done. Retrying it would make a detach impossible.
    """
    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        for connection in list(it.pymux.connections):
            connection.detach_and_close()

        await it.wait_for_attach(10)
        assert "lost the server" not in it.terminal.said


async def test_a_client_told_to_hang_up_does_not_come_back(monkeypatch):
    """
    `attach -x` on another terminal tells this one to leave. A client
    that can wait for a link to come back must read that as an ending
    and not as a link that went. Lillecarl/pyterm#349.
    """
    async with attached(monkeypatch) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the attach")
        await it.until(lambda: ALTERNATE_SCREEN in it.terminal.said, "the first frame")

        # It failed once under the full gate, and the assertion could not
        # say why. What the client read last, and the loss it would have
        # retried (none is the server closing), tell the cases apart.
        # Lillecarl/pyterm#712.
        read: list[str] = []
        retried: list[object] = []
        process, link_again = it.client._process, it.client.relink.again

        def recording_process(packet):
            read.append(packet.get(Field.CMD))
            return process(packet)

        async def recording_link_again(lost):
            retried.append(lost)
            return await link_again(lost)

        it.client._process = recording_process
        it.client.relink.again = recording_link_again

        # The client once read nothing at all and saw a clean close, so
        # the server's side is recorded too: whether the exit packet's
        # write began on a connection still open, and who closed it first.
        written: list[tuple[object, bool]] = []
        closed_by: list[str] = []
        for connection in list(it.pymux.connections):
            write_packet, close = connection.write_packet, connection.close_connection

            async def recording_write_packet(data_obj, connection=connection, write_packet=write_packet):
                written.append((data_obj.get(Field.CMD), connection.closed))
                await write_packet(data_obj)

            def recording_close(connection=connection, close=close):
                if not connection.closed and not closed_by:
                    closed_by.append("".join(traceback.format_stack(limit=12)))
                close()

            connection.write_packet = recording_write_packet
            connection.close_connection = recording_close
            connection.detach_and_close(hang_up=True)

        await it.wait_for_attach(10)

        assert it.client.hang_up_asked, (
            "the client never heard the hangup: read %r, then retried %r; the server wrote %r and was closed by\n%s"
            % (read[-5:], retried, written, closed_by[0] if closed_by else "nobody")
        )
        assert "lost the server" not in it.terminal.said


async def test_only_the_first_attach_detaches_the_other_clients(monkeypatch):
    """
    `attach -d` names the clients that were there when the person typed
    it. Somebody who attached while this link was down did not, and a
    reconnect that repeated the flag would throw them off.
    """
    asked = []
    original = SshClient.send_packet

    def send_packet(self, data) -> None:
        if data.get(Field.CMD) == Packet.START_GUI:
            asked.append(data[Field.DETACH_OTHERS])
        original(self, data)

    monkeypatch.setattr(SshClient, "send_packet", send_packet)

    async with attached(monkeypatch, detach_other_clients=True) as it:
        await it.until(lambda: len(it.pymux.connections) == 1, "the first attach")
        it.drop_the_link()
        await it.until(lambda: "lost the server" in it.terminal.said, "the disconnected screen")

        it.terminal.type("\r")
        await it.until(lambda: len(asked) == 2, "the second attach")

    assert asked == [True, False]
