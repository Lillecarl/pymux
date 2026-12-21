"""
What a server does on a slow clock while it serves: it raises the
activity and silence marks of the windows, and it forgets the jobs and
the notifications nobody needs any more. `Pymux.running` starts each
one, and none of them may take the server with it.
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from functools import partial
from typing import TYPE_CHECKING, TextIO

import anyio
import anyio.abc

from ..enums import Alert, WindowMark, Woke
from ..jobs.table import JOB_SWEEP_EVERY
from ..log import logger
from ..plugin_api.events import WindowActive, WindowSilent
from .alerts import alert

if TYPE_CHECKING:
    from ..notify.notifications import Notification
    from .main import Pymux

__all__ = ["seen_of", "sweep", "watch_the_loop", "watch_window_output"]


#: How often the loop watch wakes, and how late a wake may be before it
#: is logged, in seconds. A live pane's reads once stood still 3.85s
#: with nothing in the log to say whether the server was the one held.
#: Lillecarl/pyterm#938.
LOOP_TICK = 0.25
LOOP_STALL = 1.0


class _StallDump:
    """
    A thread that writes every stack to `stacks` once the loop has not
    turned for `after` seconds, and once for each stall.

    **A Python thread, not faulthandler's timer.** The timer's C thread
    walks the frames of a main thread that keeps running, and on Python
    3.14 that walk read a frame as it was freed: a server died of the
    watch that was there to explain it. This thread reads the frames
    under the GIL, so they hold still. The price: a stall inside one C
    call that keeps the GIL is written once that call returns.
    Lillecarl/pyterm#1150.
    """

    def __init__(self, stacks: TextIO, after: float) -> None:
        self._stacks = stacks
        self._after = after
        self._turned = threading.Event()
        self._stopped = False
        self._thread = threading.Thread(target=self._watch, name="loop watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def turned(self) -> None:
        "The loop turned."
        self._turned.set()

    def stop(self) -> None:
        self._stopped = True
        self._turned.set()
        self._thread.join()

    def _watch(self) -> None:
        while not self._stopped:
            if not self._turned.wait(self._after):
                self._write()
                # One dump for each stall: the next waits for a turn.
                self._turned.wait()
            self._turned.clear()

    def _write(self) -> None:
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        parts = ["Stall (%gs)!\n" % (self._after,)]
        for ident, frame in sys._current_frames().items():
            if ident == threading.get_ident():
                continue
            parts.append("Thread 0x%x [%s] (most recent call last):\n" % (ident, names.get(ident, "?")))
            parts.extend(traceback.format_stack(frame))
            parts.append("\n")
        try:
            self._stacks.write("".join(parts))
            self._stacks.flush()
        except OSError, ValueError:
            logger.exception("Writing the stacks of a stall failed.")


async def watch_the_loop(tick: float = LOOP_TICK, stall: float = LOOP_STALL, stacks: TextIO | None = None) -> None:
    """
    Log each turn of the loop that held it for `stall` seconds or more.

    With `stacks`, a thread writes every stack there while the loop is
    still held: a log line after the stall cannot say what held it.
    `_StallDump` says how. Lillecarl/pyterm#938.
    """
    dump = None if stacks is None else _StallDump(stacks, tick + stall)
    if dump is not None:
        dump.start()
    try:
        while True:
            if dump is not None:
                dump.turned()
            before = time.monotonic()
            await anyio.sleep(tick)
            late = time.monotonic() - before - tick
            if late >= stall:
                if stacks is not None:
                    logger.warning("The loop stood still %.2fs; its stacks are in %s.", late, stacks.name)
                else:
                    logger.warning("The loop stood still %.2fs.", late)
    finally:
        if dump is not None:
            dump.stop()


#: How often the windows are checked for output and for quiet, in
#: seconds: a mark goes up within this of what raised it.
WINDOW_OUTPUT_INTERVAL = 1.0


async def watch_window_output(pymux: Pymux) -> None:
    "Raise the activity and silence marks, once a second. Lillecarl/pyterm#769."
    while True:
        await anyio.sleep(WINDOW_OUTPUT_INTERVAL)
        now = anyio.current_time()
        try:
            raised = False
            for session in pymux.sessions:
                for window, mark in session.arrangement.check_output(pymux.apps, now):
                    raised = True
                    kind = Alert.ACTIVITY if mark is WindowMark.ACTIVITY else Alert.SILENCE
                    alert(pymux.clients, session, window, kind)
                    # A mirrored window's plugins are its owner's, as `Plugins.emit` says.
                    if session.remote is None:
                        event = WindowActive if mark is WindowMark.ACTIVITY else WindowSilent
                        pymux.plugins.emit(event(window.window_id))
            if raised:
                pymux.invalidate(Woke.WINDOW_MARKED)
        except Exception:
            # Like the clock: this must not take the server with it.
            logger.exception("Checking the windows for output failed.")


async def sweep(pymux: Pymux) -> None:
    """
    Forget the jobs idle past `job_ttl`, and the notifications seen
    longer ago than `notification-keep-seen`, on a slow clock.

    The time to live is read each turn, so a `set-option job-ttl`
    reaches the sweep after this one.
    """
    while True:
        await anyio.sleep(JOB_SWEEP_EVERY)
        try:
            if pymux.options.job_ttl:
                pymux.jobs.sweep(pymux.options.job_ttl)
        except Exception:
            logger.exception("The sweep of idle jobs failed.")
        try:
            pymux.notification_center.sweep(partial(seen_of, pymux), pymux.options.notification_keep_seen, time.time())
        except Exception:
            logger.exception("The sweep of seen notifications failed.")


def seen_of(pymux: Pymux, record: Notification) -> float | None:
    """
    When a client saw the window a notification came from, or None.
    One with no window to look at is seen now, so it goes in time.
    """
    found = pymux.place_of_pane_id(record.pane_id)
    if found is None:
        return time.time()
    session, window, _pane = found
    if window.seen_at >= record.at:
        return window.seen_at
    return time.time() if session.arrangement.watched(window, pymux.apps) else None
