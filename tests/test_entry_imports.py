"""
What importing the entry point costs.

A detached command -- `send-keys`, `set-option`, `new-window` from a
script or an agent -- pays the imports of `pymux.entry_points.run_pymux`
before it reaches the socket. The toolkit and the ssh machinery are
the attach path's to carry: they arrive when a mode draws or when an
address names a machine, and never before. Lillecarl/pyterm#394.

The assertions read the modules of a fresh interpreter, because this
one has already imported whatever the rest of the suite pulled in.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

from fake_server import FakeServer

#: What the detached path must never carry in.
FOREIGN = ("prompt_toolkit", "asyncssh", "anyio")


def modules_after_import(imports: str) -> list[str]:
    "The modules a fresh interpreter holds after `imports`."
    statement = "import json, sys; %s print(json.dumps(sorted(sys.modules)))" % imports
    out = subprocess.run(
        [sys.executable, "-c", statement],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)


def test_the_entry_imports_no_toolkit():
    "The entry comes in without the stack that draws."
    assert not [m for m in modules_after_import("import pymux.entry_points.run_pymux;") if m.startswith(FOREIGN)], (
        "the entry imported the TUI stack: a detached command pays it"
    )


def test_diagnose_imports_no_toolkit():
    "`diagnose` rides the entry's mode word, and reports stdlib-only."
    assert not [m for m in modules_after_import("import pymux.diagnose;") if m.startswith(FOREIGN)], (
        "diagnose imported the TUI stack: a report pays it"
    )


def test_a_command_client_imports_no_toolkit():
    """
    A command over the socket, a completion on Tab among them, draws
    nothing. Without deferimport, as the toolkit would load: anyio comes
    with `libpymux`'s package and is lazy in the program. Lillecarl/pyterm#591.
    """
    assert not [m for m in modules_after_import("import pymux.client.command;") if m.startswith("prompt_toolkit")], (
        "the command client imported the TUI stack: every detached command pays it"
    )


#: A fresh interpreter runs one command through the entry, then prints its modules.
RUN_A_COMMAND = """
import atexit, json, sys
atexit.register(lambda: sys.stderr.write("MODULES " + json.dumps(sorted(sys.modules)) + "\\n"))
sys.argv = ["pymux", "-S", %r, "display-message", "hello"]
from pymux.entry_points.run_pymux import run
run()
"""


def test_a_command_loads_no_event_loop(tmp_path):
    """
    A command dials, asks and reads the answer on a blocking channel: it
    starts no event loop, so it pays neither anyio nor asyncio.
    Lillecarl/pyterm#1146.
    """
    server = FakeServer(tmp_path / "fake.sock", [("hello\n", "", 0)])
    try:
        ran = subprocess.run(
            [sys.executable, "-c", RUN_A_COMMAND % (server.path,)],
            capture_output=True,
            text=True,
            env={key: value for key, value in os.environ.items() if key not in ("PYMUX", "TMUX")},
        )
    finally:
        server.close()
    assert (ran.returncode, ran.stdout, server.asked) == (0, "hello\n", ["display-message hello"]), ran.stderr
    modules = json.loads(ran.stderr.rpartition("MODULES ")[2])
    assert not [m for m in modules if m.startswith(("anyio", "asyncio", "trio"))], (
        "a command started an event loop: every detached command pays it"
    )


def test_the_entry_still_imports():
    "The entry is importable at all, so the tests above can lie."
    assert "pymux.entry_points.run_pymux" in modules_after_import("import pymux.entry_points.run_pymux;")
