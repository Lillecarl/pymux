"""
The way out of the client's read loop owns the teardown, once.

A crash out of the loop used to restore raw mode and the kitty push
and nothing else: the alternate screen, the mouse reporting and a
hidden cursor stayed as the server's last bytes had set them. The
`finally` resets now, on every exit -- EOF, detach, exception -- and a
reset that cannot write (stdout is the thing that failed) must not
replace the error that ended the loop. Lillecarl/pyterm#406.

The mode stack is part of the same way out. The server can push cooked
mode over the client while a pane reads a password; a client that ends
in between puts it back, or every key the person types next echoes.
Lillecarl/pyterm#413.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import sys

import pytest

from pymux.client.memory import MemoryClient
from pymux.client.posix import PosixClient
from pymux.client.terminal import TerminalClient
from pymux.pipes.base import BrokenPipeError as ServerHungUp


def ended_socket() -> socket.socket:
    "A socket the loop reaches EOF on: its far end is closed."
    here, there = socket.socketpair()
    there.close()
    return here


class CrashingSocket:
    "A socket whose read raises what no connection raises."

    def __init__(self) -> None:
        self._socket = ended_socket()

    def fileno(self) -> int:
        return self._socket.fileno()

    def recv(self, amount: int) -> bytes:
        raise RuntimeError("the loop's own way out")

    def setblocking(self, on: bool) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        pass


class Recording(PosixClient):
    "The client, with the terminal reset made countable."

    def __init__(self):
        TerminalClient.__init__(self)
        self.socket = ended_socket()
        self.resets = 0
        self.broken_reset = False

    def _reset_terminal(self):
        self.resets += 1
        if self.broken_reset:
            raise OSError("the terminal is the thing that failed")

    def _send_size(self):
        pass  # A size asks the real terminal; there is none here.


class RecordingModes(PosixClient):
    "The client, with a server-pushed mode parked on the stack."

    def __init__(self):
        TerminalClient.__init__(self)
        self.socket = ended_socket()
        self.exited = []

    def _send_size(self):
        pass


@pytest.fixture
def client(monkeypatch, quiet_keyboard):
    "A client whose loop runs without a terminal, stdout swallowed."
    monkeypatch.setattr("pymux.client.posix.raw_mode", lambda fd: contextlib.nullcontext())
    # Every byte taken, as `os.write` answers: a writer loops until then.
    monkeypatch.setattr(os, "write", lambda fd, data: len(data))

    yield Recording()


@pytest.fixture
def quiet_keyboard(monkeypatch):
    "A keyboard nobody types on. Not /dev/null: epoll refuses it."
    read_end, write_end = os.pipe()
    with open(read_end, "rb") as keyboard:
        monkeypatch.setattr(sys, "stdin", keyboard)
        yield
    os.close(write_end)


@pytest.fixture
def modes_client(client):
    "The same client, with a cooked mode the server pushed still on."
    pushed = []

    class Pushed:
        def __exit__(self):
            pushed.append(True)

    client._mode_context_managers.append(Pushed())
    client.pushed = pushed
    return client


def test_eof_resets_once(client):
    client.attach()

    assert client.resets == 1


def test_a_crash_resets_too(client):
    client.socket = CrashingSocket()

    with pytest.raises(ExceptionGroup) as raised:
        client.attach()

    assert raised.group_contains(RuntimeError, match="own way out")
    assert client.resets == 1


def test_a_reset_that_cannot_write_loses_to_the_real_error(client):
    client.broken_reset = True
    client.socket = CrashingSocket()

    with pytest.raises(ExceptionGroup) as raised:
        client.attach()

    assert raised.group_contains(RuntimeError, match="own way out")
    assert client.resets == 1


def test_a_pushed_mode_comes_back_on_the_way_out(modes_client):
    "Cooked mode the server pushed must not outlive the attachment."
    modes_client.attach()

    assert modes_client.pushed == [True]
    assert modes_client._mode_context_managers == []


# ----------------------------------------------------------------------
# The integrated client, whose loop reads a queue and not a socket.


class FakeConnection:
    "A connection whose next packet is the error it was given."

    def __init__(self, error):
        self.error = error

    async def read(self):
        raise self.error

    def write_nowait(self, data):
        pass

    def terminal_took_all(self):
        pass

    def close(self):
        pass


class RecordingMemory(MemoryClient):
    def __init__(self, error):
        super().__init__(FakeConnection(error))
        self.resets = 0

    def _reset_terminal(self):
        self.resets += 1

    def size(self):
        return 24, 80


@pytest.fixture
def memory_client(monkeypatch):
    import contextlib

    monkeypatch.setattr("pymux.client.memory.raw_mode", lambda fd: contextlib.nullcontext())
    # A keyboard nobody types on. Not /dev/null: epoll refuses it.
    read_end, write_end = os.pipe()
    keyboard = open(read_end, "rb")
    monkeypatch.setattr(sys, "stdin", keyboard)
    # A terminal with room: the client's writer waits for stdout to
    # take bytes, so it needs a real one.
    screen_read, screen_write = os.pipe()
    screen = open(screen_write, "wb")
    monkeypatch.setattr(sys, "stdout", screen)
    monkeypatch.setattr(os, "write", lambda fd, data: len(data))
    yield RecordingMemory
    keyboard.close()
    os.close(write_end)
    screen.close()
    os.close(screen_read)


@pytest.mark.parametrize("error", [ServerHungUp(), RuntimeError("the loop's own way out")])
async def test_integrated_client_resets_on_every_way_out(memory_client, error):
    client = memory_client(error)
    pushed = []

    class Pushed:
        def __exit__(self):
            pushed.append(True)

    client._mode_context_managers.append(Pushed())

    raised = []
    try:
        await client.attach()
    except* RuntimeError:
        raised.append(True)

    assert raised == ([] if isinstance(error, ServerHungUp) else [True])
    assert client.resets == 1
    assert pushed == [True]


@pytest.fixture
def keyboard(monkeypatch):
    "A stdin with a file number, in the raw mode nothing checks."
    monkeypatch.setattr("pymux.client.posix.raw_mode", lambda fd: contextlib.nullcontext())
    with open(os.devnull, "rb") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        yield


@pytest.mark.usefixtures("keyboard")
def test_a_resize_is_heard_from_before_start_gui_reports_the_size():
    """
    `start-gui` carries the size, and SIGWINCH is ignored until a handler
    takes it. A resize between the two was lost, and the pane kept the
    old size under load. Lillecarl/pyterm#613.
    """
    held = []

    class Starting(PosixClient):
        def __init__(self):
            TerminalClient.__init__(self)
            self.socket = ended_socket()

        def _start_gui(self, *_arguments):
            held.append(signal.getsignal(signal.SIGWINCH))
            raise RuntimeError("enough")

    before = signal.getsignal(signal.SIGWINCH)
    try:
        with pytest.raises(ExceptionGroup) as raised:
            Starting().attach()
    finally:
        signal.signal(signal.SIGWINCH, before)
    assert raised.group_contains(RuntimeError, match="enough")
    assert callable(held[0]), held


@pytest.mark.usefixtures("keyboard")
def test_the_terminal_is_asked_in_raw_mode(monkeypatch):
    """
    `start-gui` asks the terminal what it does. In cooked mode the
    driver echoes the answers, and the person finds them in the shell
    after a detach. Lillecarl/pyterm#1098.
    """
    raw = []
    asked_in_raw = []

    @contextlib.contextmanager
    def raw_mode(fd):
        raw.append(True)
        try:
            yield
        finally:
            raw.pop()

    class Starting(PosixClient):
        def __init__(self):
            TerminalClient.__init__(self)
            self.socket = ended_socket()

        def _start_gui(self, *_arguments):
            asked_in_raw.append(bool(raw))
            raise RuntimeError("enough")

    monkeypatch.setattr("pymux.client.posix.raw_mode", raw_mode)
    before = signal.getsignal(signal.SIGWINCH)
    try:
        with pytest.raises(ExceptionGroup) as raised:
            Starting().attach()
    finally:
        signal.signal(signal.SIGWINCH, before)
    assert raised.group_contains(RuntimeError, match="enough")
    assert asked_in_raw == [True]
