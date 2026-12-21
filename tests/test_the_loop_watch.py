"""
A turn of the loop that holds it is logged, so a pane that stood still
says whether the server was the one held. Lillecarl/pyterm#938.
"""

from __future__ import annotations

import logging
import time
from functools import partial

import anyio

from pymux.core.chores import watch_the_loop


async def test_a_held_loop_is_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="pymux"):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(watch_the_loop, 0.01, 0.2)
            await anyio.sleep(0.05)
            time.sleep(0.3)  # The stall: nothing else runs.
            await anyio.sleep(0.05)
            tasks.cancel_scope.cancel()
    (record,) = [r for r in caplog.records if "stood still" in r.getMessage()]
    assert record.levelno == logging.WARNING


def _hold_the_loop(seconds):
    time.sleep(seconds)


async def test_a_held_loop_writes_the_stack_that_holds_it(caplog, tmp_path):
    path = tmp_path / "stacks.log"
    with open(path, "w", buffering=1) as stacks, caplog.at_level(logging.WARNING, logger="pymux"):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(partial(watch_the_loop, 0.01, 0.2, stacks=stacks))
            await anyio.sleep(0.05)
            _hold_the_loop(0.6)
            await anyio.sleep(0.05)
            tasks.cancel_scope.cancel()
    assert "_hold_the_loop" in path.read_text()
    (record,) = [r for r in caplog.records if "stood still" in r.getMessage()]
    assert str(path) in record.getMessage()


def _spin_in_python(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        pass


async def test_a_loop_held_in_python_is_written_while_it_is_held(tmp_path):
    """
    The dump comes during the stall, not after it: a stall that never
    ends would otherwise say nothing. The spin keeps the GIL but for the
    interpreter's switches, which is when the watch thread reads.
    """
    path = tmp_path / "stacks.log"
    with open(path, "w", buffering=1) as stacks:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(partial(watch_the_loop, 0.01, 0.2, stacks=stacks))
            await anyio.sleep(0.05)
            end = time.monotonic() + 5
            while "_spin_in_python" not in path.read_text():
                assert time.monotonic() < end, "nothing was written during the stall"
                _spin_in_python(0.1)
            await anyio.sleep(0.05)
            tasks.cancel_scope.cancel()


async def test_one_stall_is_written_once(tmp_path):
    path = tmp_path / "stacks.log"
    with open(path, "w", buffering=1) as stacks:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(partial(watch_the_loop, 0.01, 0.2, stacks=stacks))
            await anyio.sleep(0.05)
            _hold_the_loop(1.0)
            await anyio.sleep(0.05)
            tasks.cancel_scope.cancel()
    assert path.read_text().count("Stall (") == 1


async def test_a_loop_that_turns_logs_nothing(caplog):
    with caplog.at_level(logging.WARNING, logger="pymux"):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(watch_the_loop, 0.01, 0.2)
            await anyio.sleep(0.1)
            tasks.cancel_scope.cancel()
    assert not [r for r in caplog.records if "stood still" in r.getMessage()]
