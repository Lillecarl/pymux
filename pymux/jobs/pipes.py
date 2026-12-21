"""
The two pipes of a program that runs without a terminal: pumped while
it runs, and reaped when it ends. A job's, and a Wayland program's.
"""

from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable
from contextlib import suppress

import anyio
import anyio.abc
from ptyhost.backends.posix import reaped_now, stranger_ended

from pymux.log import logger

__all__ = ["JobPipes", "wait_for"]


class JobPipes:
    """
    The pipes of a job on pipes: the read ends of its stdout and stderr,
    and its pid. `parent` says whether this process forked it, and so
    can wait for it: an upgrade's exec keeps the pid, and a job another
    process forked never is its child. Lillecarl/pyterm#738.

    A read parks while paused, as `PosixBackend._pump` does, so that an
    upgrade reads nothing after the snapshot that describes the job.
    """

    def __init__(self, pid: int, stdout: int, stderr: int, parent: bool) -> None:
        self.pid = pid
        self.stdout = stdout
        self.stderr = stderr
        self.parent = parent
        self.returncode: int | None = None
        self._ended = False
        self._reading = anyio.Event()
        self._reading.set()
        self._open = 2
        #: Both pipes read their end.
        self._drained = anyio.Event()

    @property
    def fds(self) -> list[int]:
        "What crosses an exec."
        return [self.stdout, self.stderr]

    def pause_reading(self) -> None:
        self._reading = anyio.Event()

    def resume_reading(self) -> None:
        self._reading.set()

    @property
    def reaped(self) -> bool:
        "It was waited for, so its pid may be another program's now."
        return self._ended

    def send_signal(self, number: int) -> None:
        if not self.reaped:
            with suppress(OSError):
                os.kill(self.pid, number)

    async def pump(self, fd: int, heard: Callable[[bytes], None]) -> None:
        "Drain one pipe into `heard`, until the end."
        os.set_blocking(fd, False)
        try:
            while True:
                await self._reading.wait()
                try:
                    await anyio.wait_readable(fd)
                except anyio.ClosedResourceError, OSError, ValueError:
                    break
                # A pause that came while it waited holds too.
                if not self._reading.is_set():
                    continue
                try:
                    data = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                except OSError:
                    break
                if not data:
                    break
                heard(data)
        finally:
            with suppress(OSError):
                os.close(fd)
            self._open -= 1
            if not self._open:
                self._drained.set()

    async def reap(self) -> int | None:
        """
        Wait for the program to end, and say how. A child that ended
        already -- during an exec -- is reaped at once; a program this
        process did not fork ends with no code.

        A cancel kills the child, and a thread of its own reaps it: the
        abandoned worker may never run its wait, because anyio's worker
        skips a job whose waiter was cancelled before it took the job.
        Every job stopped with its server was a zombie of the server
        before. Lillecarl/pyterm#1091, as `PosixBackend._reap` does.
        """
        if not self.parent:
            await stranger_ended(self.pid, self._drained)
        else:
            ended, self.returncode = reaped_now(self.pid)
            if ended:
                logger.info("Job program %d ended before it was watched, with %s.", self.pid, self.returncode)
            else:
                try:
                    self.returncode = await anyio.to_thread.run_sync(wait_for, self.pid, abandon_on_cancel=True)
                except anyio.get_cancelled_exc_class():
                    self.send_signal(signal.SIGKILL)
                    threading.Thread(target=wait_for, args=(self.pid,), name="reap %d" % self.pid, daemon=True).start()
                    self._ended = True
                    raise
        self._ended = True
        return self.returncode


def wait_for(pid: int) -> int | None:
    "Block until the child `pid` ends: its exit code, or None when it is no child of this process."
    try:
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    except ChildProcessError:
        return None
