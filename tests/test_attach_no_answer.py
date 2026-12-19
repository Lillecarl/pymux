"""
An attach that no server answers says so, and fails.

A socket whose peer speaks no tether -- nothing pymux, or a pymux built
before it -- ends the session before any packet. The client left with
code 0 and no word, as if the person had detached. Lillecarl/pyterm#1135.
"""

from __future__ import annotations

import os
import pty
import socket
import subprocess
import sys
import threading

from pymux.client.command import NO_ANSWER


def _hang_up_on_each(listener: socket.socket) -> None:
    "Accept each connection and close it at once, until the listener closes."
    while True:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        connection.close()


def test_an_attach_nobody_answers_fails_and_says_so(tmp_path):
    path = str(tmp_path / "silent.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen()
    threading.Thread(target=_hang_up_on_each, args=(listener,), daemon=True).start()
    main, terminal = pty.openpty()
    try:
        attached = subprocess.run(
            [sys.executable, "-m", "pymux", "-S", path, "attach"],
            stdin=terminal,
            stdout=terminal,
            stderr=subprocess.PIPE,
            env={key: value for key, value in os.environ.items() if key not in ("PYMUX", "TMUX")},
            timeout=30,
        )
    finally:
        listener.close()
        os.close(terminal)
        os.close(main)
    said = attached.stderr.decode()
    assert attached.returncode == 1, said
    assert NO_ANSWER % (path,) in said
    assert "the session ended: the peer never answered" in said
