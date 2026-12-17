"""
A Wayland compositor the server holds, for the panes that have none.

It is optional twice over. `pysmithay` is an extra, Rust and Linux only,
and this module imports it or does nothing; `wayland-server` turns it
off where it loads. Lillecarl/pyterm#385.

What it serves today is the clipboard and the primary selection. A pane
whose session names no `WAYLAND_DISPLAY` is given this one, so wl-copy
and wl-paste work there. A session that has a display of its own -- a
desktop attached, an ssh client forwarding one -- keeps it: a program
started there belongs on that screen, not on one nobody looks at.

`set-clipboard` decides how far a selection reaches, as it does for OSC
52:

- Under "on" the person's terminal holds the truth. A pane's copy is
  written there with OSC 52 and the compositor takes the selection
  back at once; a paste asks the terminal of the client used last,
  and falls back to the paste buffer, or to the last primary a pane
  copied, when the terminal does not answer. Most terminals refuse
  clipboard reads unless told otherwise.
- Otherwise the panes share their selections among themselves and
  nothing more: a copy stays with the pane that made it, and a paste
  never reads what the person copied.

**A compositor runs per build.** Each process (`CompositorChild`) runs
the pysmithay of the image that started it. An upgrade carries every
child that holds a window across the exec, and the new image starts one
of its own for new windows; an older child ends once its last window
and program have. Each listens on a path of its own, and the server's
path is a link to the newest, so a pane's `WAYLAND_DISPLAY` reaches the
newest build. Lillecarl/pyterm#1012.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import errno
import logging
import math
import os
import signal
import socket
import sys
from collections.abc import Awaitable, Callable, Iterable
from subprocess import DEVNULL
from typing import TYPE_CHECKING, Any

import anyio
import anyio.abc
from libpymux.protocol import Capability, Field, Packet
from prompt_toolkit.application.current import get_app
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.keys import Keys
from ptyhost.backends.posix import reaped_now
from ptyhost.spawn import Spawn, fork_on_pipes

from pymux.connection.clipboard_reads import CLIPBOARD_ASK_SECONDS, CLIPBOARD_READ_SECONDS
from pymux.enums import Clipboard, WindowScroll, Woke
from pymux.graphics.window_frames import FrameRects, VideoFrame, WindowView
from pymux.ids import PaneId
from pymux.jobs.pipes import JobPipes, wait_for
from pymux.mirror.clipboard_asks import ask_clipboard
from pymux.mirror.program import RemoteProgram
from pymux.options.tables import CompositorRow, WindowPaneRow, WindowProgramRow
from pymux.wayland.wayland_scale import DEFAULT_WAYLAND_SCALE, resolve_scale
from pymux.wayland.window_pane import WindowWidget, evdev_of, now

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.layout.containers import WritePosition
    from pysmithay import RemoteCompositor, RemoteEncoder

    from pymux.connection.client_state import ClientState
    from pymux.core.main import Pymux
    from pymux.core.pane import Pane

try:
    import pysmithay
    from pysmithay.host import command as host_command
except ImportError:
    pysmithay = None

logger = logging.getLogger(__name__)

#: The mime types that are text, best first. wl-copy offers the first
#: two for text it was given; X11 programs bridged in offer the rest.
TEXT_TYPES = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "STRING", "TEXT")

#: What the compositor offers when it holds a selection itself.
HELD_TYPES = TEXT_TYPES[:3]

#: What it offers besides while it holds an image from the person's
#: machine. Lillecarl/pyterm#958.
IMAGE_TYPE = "image/png"

#: How long a terminal's paste into a window answers the window's reads.
#: Its Ctrl+V reads at once; a later Ctrl+V asks the terminal again, which
#: may hold something newer by then.
PASTE_SECONDS = 2.0
#: OSC 52's letter for each selection.
OSC52_LETTER = {"clipboard": "c", "primary": "p"}

#: How long a client may take to hand its selection over, and how much
#: of it is read. A clipboard is a person's copy, not a file transfer.
READ_SECONDS = 5.0
READ_LIMIT = 16 << 20

#: How long a pasting client may take to read what it asked for.
WRITE_SECONDS = 30.0

#: How long to wait for a socket path another process holds, and how
#: often to try it. Another server started on the same socket holds it
#: until that server stops.
BIND_SECONDS = 120.0

#: How long the compositor's process has to end once told to, before it
#: is killed: it closes every window first.
CHILD_EXIT_SECONDS = 5.0

#: How long after the compositor's process ended on its own a new one
#: starts: a child that dies at once must not spin the server.
RESTART_SECONDS = 1.0


class _Pacer:
    "The frames of one window that clients showed and the window was not yet told of."

    def __init__(self) -> None:
        self.shown = anyio.Event()
        #: Per client that showed one, a wait for its terminal to take it.
        self.drained: list[Callable[[], Awaitable[None]]] = []
        #: Whether pixels went to any client for the frames shown.
        self.sent = False
        #: Set by the window's next commit, and then replaced.
        self.committed = anyio.Event()
        #: How many captures let this window draw now: the unshown frames
        #: wait, so a capture sees each frame it released answered.
        self.capturing = 0
        #: When an unshown frame was let go that the window has not yet
        #: answered with a commit. A window that draws nothing never does,
        #: so a capture waits for it only `1 / UNSHOWN_RATE`.
        self.owed_since = -math.inf

    def commit(self) -> None:
        self.owed_since = -math.inf
        self.committed.set()
        self.committed = anyio.Event()

    def shown_by(self, drained: Callable[[], Awaitable[None]], sent: bool) -> None:
        # Once per client: a client shows a window on every frame of its
        # own, and `_first` starts a task for each wait.
        if drained not in self.drained:
            self.drained.append(drained)
        self.sent = self.sent or sent
        self.shown.set()


#: How much of what a `pymux wl` program writes is kept, from the end.
#: It is shown when the program ends before it opens a window.
LAUNCH_TAIL = 8192

#: The refresh rate pysmithay's output advertises, in frames a second.
OUTPUT_REFRESH = 60

#: How many frames a second a window no client shows may draw, as a
#: browser lets an occluded window draw a few. Chromium paces
#: requestAnimationFrame, input and a DevTools screenshot by its frames,
#: so an agent's browser that nobody watches stalled on each of them.
#: Nothing is sent for these frames. Lillecarl/pyterm#998, Lillecarl/pyterm#999.
UNSHOWN_RATE = 4


def _how_it_ended(code: int | None) -> str:
    "An exit code as `os.waitstatus_to_exitcode` gives one, in words. Lillecarl/pyterm#1014."
    if code is None:
        return "no code, as it was not this process's child"
    if code < 0:
        try:
            return "signal %s" % (signal.Signals(-code).name,)
        except ValueError:
            return "signal %d" % (-code,)
    return "exit code %d" % (code,)


class _Inherited:
    """
    The compositor's process after an upgrade's exec: still this pid's
    child, and no `anyio` process holds it. Lillecarl/pyterm#1004.
    """

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None

    async def wait(self) -> int:
        if self.returncode is None:
            ended, code = reaped_now(self.pid)
            if not ended:
                code = await anyio.to_thread.run_sync(wait_for, self.pid, abandon_on_cancel=True)
            self.returncode = -1 if code is None else code
        return self.returncode

    def kill(self) -> None:
        if self.returncode is None:
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGKILL)


@dataclasses.dataclass
class Inheritance:
    "What a snapshot hands the next image of one compositor child, for it to adopt."

    compositor: CompositorRow
    #: The window panes the snapshot built, by the compositor's id for each window.
    panes: dict[int, Pane] = dataclasses.field(default_factory=dict)
    #: Each `pymux wl` program, and its pipes.
    programs: list[tuple[WindowProgramRow, JobPipes]] = dataclasses.field(default_factory=list)

    def holds_windows(self) -> bool:
        return bool(self.panes or self.programs)


class Launch:
    """
    A program `pymux wl` started, and the pane its first window takes.
    Its pid and pipes cross `upgrade-server`, as a job's do; an adopted
    one has no pane left to take.
    """

    def __init__(self, pane: Pane | None, pipes: JobPipes) -> None:
        self.pane = pane
        self.pipes = pipes
        #: The window pane that took `pane`'s place, once it did.
        self.adopted: Pane | None = None
        self.opened = anyio.Event()
        self.exited = anyio.Event()
        self.returncode: int | None = None
        self.tail = bytearray()

    def heard(self, data: bytes) -> None:
        self.tail += data
        del self.tail[:-LAUNCH_TAIL]


async def _first(waits: list[Callable[[], Awaitable[None]]]) -> None:
    "Wait for the first of these to finish; none waits for nothing."
    if not waits:
        return
    async with anyio.create_task_group() as group:

        async def one(wait: Callable[[], Awaitable[None]]) -> None:
            await wait()
            group.cancel_scope.cancel()

        for wait in list(waits):
            group.start_soon(one, wait)


def speaks(version: int) -> bool:
    "Whether this build can adopt a compositor that speaks protocol `version`."
    return pysmithay is not None and pysmithay.RemoteCompositor.speaks(version)


def available() -> bool:
    "Whether a compositor can run here at all."
    return pysmithay is not None and sys.platform == "linux"


def socket_path_of(server_socket: str | None) -> str | None:
    """
    What `WAYLAND_DISPLAY` names: beside the server's own socket, so the
    path stays the same across `upgrade-server` and a pane keeps a
    working display through one. It is a link to the newest child's
    socket. With no socket, None: the child takes the first free
    `wayland-N` in `$XDG_RUNTIME_DIR`, and nothing links to it.

    The name ends in ".sock" because Wayland's lock file replaces the
    extension, and a dotted server name would otherwise share one.
    """
    if not server_socket:
        return None
    directory, name = os.path.split(server_socket)
    return os.path.join(directory, "wayland-%s.sock" % (name,))


def child_path_of(server_socket: str | None, number: int) -> str | None:
    "Where child `number` listens: beside the link, so its lock file is its own too."
    link = socket_path_of(server_socket)
    if link is None:
        return None
    return "%s.%d.sock" % (os.path.splitext(link)[0], number)


class CompositorChild:
    """
    One compositor's process and the windows it holds. It is the host of
    each of its window panes, so a window is named by its child and the
    child's own id for it. Lillecarl/pyterm#1012.
    """

    def __init__(self, server: WaylandServer, number: int, path: str | None) -> None:
        self.server = server
        self.pymux = server.pymux
        #: Its number among the server's children, which a snapshot keeps.
        self.number = number
        #: Where it listens, or None for the first free `wayland-N`.
        self.path = path
        self.compositor: RemoteCompositor | None = None
        #: The compositor's process, while it runs.
        self._process: anyio.abc.Process | _Inherited | None = None
        #: Paused for an upgrade's exec to carry, until `take_back`.
        self.handed_over = False
        #: What a snapshot loaded, until the child adopts it.
        self.inherited: Inheritance | None = None
        #: Whether it ends once it holds no window: every child but the newest.
        self.draining = False
        #: Whether an inherited child's adoption began.
        self.started = False
        #: The socket it listens on, while it runs.
        self.display: str | None = None
        #: Each open window, by the compositor's id, and the pane showing it.
        self.panes: dict[int, Pane] = {}
        #: The same windows' widgets, which the events update.
        self.widgets: dict[int, WindowWidget] = {}
        self._pacers: dict[int, _Pacer] = {}
        #: What each window was last configured with: width, height, scale.
        self._configured: dict[int, tuple[int, int, float]] = {}
        #: The cell each window was last sized for, which the pointer is read at.
        self._cells: dict[int, tuple[int, int]] = {}
        #: The programs `pymux wl` started, by their connection's tag.
        self._launches: dict[int, Launch] = {}
        self._tasks: anyio.abc.TaskGroup | None = None
        self.scope: anyio.CancelScope | None = None

    def pid(self) -> int | None:
        process = self._process
        return None if process is None or process.returncode is not None else process.pid

    def holds_windows(self) -> bool:
        "Whether a window or a `pymux wl` program would end with it."
        inherited = self.inherited
        return bool(self.panes or self._launches or (inherited is not None and inherited.holds_windows()))

    def stop(self) -> None:
        if self.scope is not None:
            self.scope.cancel()

    def _end_if_empty(self) -> None:
        if self.draining and not self.holds_windows():
            logger.info("The Wayland compositor %d holds no window, and ends.", self.number)
            self.stop()

    def hand_over(self) -> None:
        """
        Stop the compositor's process writing, at a message boundary, for
        an upgrade's exec to carry it with its windows. No await: nothing
        reads it from here to the exec. Raises `OSError` when it does not
        answer.
        """
        if self.compositor is None:
            return
        # First: a pause that times out may still land, and `take_back`
        # then has to resume it.
        self.handed_over = True
        # Nothing read after the snapshot that names these pipes.
        for launch in self._launches.values():
            launch.pipes.pause_reading()
        self.compositor.pause()

    def take_back(self) -> None:
        "An upgrade that failed after `hand_over`: the same process writes again."
        compositor, tasks = self.compositor, self._tasks
        if not self.handed_over or compositor is None or tasks is None:
            return
        self.handed_over = False
        for launch in self._launches.values():
            launch.pipes.resume_reading()
        try:
            windows = compositor.resume()
        except OSError as error:
            # `dispatch` hears that it went.
            logger.warning("The Wayland compositor %d did not resume: %s", self.number, error)
            return
        self._reconcile(compositor, dict(self.panes), windows, tasks)

    def snapshot_rows(self) -> list[CompositorRow | WindowPaneRow | WindowProgramRow]:
        compositor, process = self.compositor, self._process
        if compositor is None or process is None:
            return []
        number = self.number
        rows: list[CompositorRow | WindowPaneRow | WindowProgramRow] = [
            CompositorRow(number, compositor.fileno(), process.pid, compositor.version)
        ]
        rows.extend(WindowPaneRow(pane.pane_id, number, toplevel) for toplevel, pane in self.panes.items())
        for tag, launch in self._launches.items():
            pipes = launch.pipes
            if not pipes.reaped:
                adopted = None if launch.adopted is None else launch.adopted.pane_id
                rows.append(WindowProgramRow(number, tag, pipes.pid, pipes.stdout, pipes.stderr, adopted))
        return rows

    def carried(self) -> list[int]:
        "The fds an upgrade's exec carries for it and its programs, as `snapshot_rows` names them."
        fds: list[int] = []
        for row in self.snapshot_rows():
            if isinstance(row, CompositorRow):
                fds.append(row.fd)
            elif isinstance(row, WindowProgramRow):
                fds += [row.stdout_fd, row.stderr_fd]
        inherited = self.inherited
        if inherited is not None:
            fds.append(inherited.compositor.fd)
            fds += [fd for _row, pipes in inherited.programs for fd in pipes.fds]
        return fds

    async def serve(self) -> bool:
        "Whether the compositor's process ended on its own."
        if pysmithay is None:
            return False
        async with self._child() as compositor:
            if compositor is None:
                return False
            await self._serve_on(compositor)
            return True

    async def serve_inherited(self) -> bool:
        """
        Adopt the compositor an upgrade's exec carried, with its windows.
        One that cannot be adopted is killed, and its windows end.
        """
        assert pysmithay is not None
        inherited = self.inherited
        assert inherited is not None
        row = inherited.compositor
        process = _Inherited(row.pid)
        try:
            if not speaks(row.version):
                # Only `upgrade-server -W` lets a check pass this.
                raise OSError("this build does not speak its protocol, version %d" % (row.version,))
            compositor, windows = await pysmithay.RemoteCompositor.adopt(row.fd, row.version)
        except OSError as error:
            logger.warning("The Wayland compositor %d could not be adopted: %s", self.number, error)
            with contextlib.suppress(OSError):
                os.close(row.fd)
            for _row, pipes in inherited.programs:
                pipes.send_signal(signal.SIGKILL)
            for pane in inherited.panes.values():
                self.pymux.panes.window_pane_ended(pane)
            process.kill()
            with anyio.CancelScope(shield=True):
                await process.wait()
            return True
        async with self._owning(process):
            await self._serve_on(compositor, inherited, windows)
        return True

    @contextlib.asynccontextmanager
    async def _owning(self, process: anyio.abc.Process | _Inherited) -> AsyncIterator[None]:
        "Hold the compositor's process; on the way out, let it end, or kill it."
        self._process = process
        try:
            yield
        finally:
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(CHILD_EXIT_SECONDS):
                    await process.wait()
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            self._process = None

    @contextlib.asynccontextmanager
    async def _child(self) -> AsyncIterator[RemoteCompositor | None]:
        """
        The compositor, in a process of its own (`pysmithay.host`), or None
        when there cannot be one: so that a window can outlive this
        server's image. Lillecarl/pyterm#1004.

        **A path in use is waited for**, by the child: a compositor that
        another process still holds lets go only when that process ends.
        Giving up there would leave this server with no compositor, and
        every pane with a `WAYLAND_DISPLAY` that leads nowhere.
        """
        assert pysmithay is not None
        ours, theirs = socket.socketpair()
        try:
            argv = host_command(theirs.fileno(), self.path, wait=BIND_SECONDS)
            process = await anyio.open_process(
                argv, pass_fds=(theirs.fileno(),), stdin=DEVNULL, stdout=DEVNULL, stderr=None
            )
        except OSError as error:
            ours.close()
            logger.warning("No Wayland compositor: %s", error)
            process = None
        finally:
            theirs.close()
        if process is None:
            yield None
            return
        async with self._owning(process):
            compositor = None
            try:
                try:
                    compositor = await pysmithay.RemoteCompositor.start(
                        ours.detach(), BIND_SECONDS + CHILD_EXIT_SECONDS
                    )
                except OSError as error:
                    # No XDG_RUNTIME_DIR, or a path another server keeps:
                    # the panes get no display, as without pysmithay.
                    logger.warning("No Wayland compositor: %s", error)
                yield compositor
            finally:
                if compositor is not None:
                    compositor.shutdown()

    async def _serve_on(
        self,
        compositor: RemoteCompositor,
        inherited: Inheritance | None = None,
        windows: list[tuple[int, int, str, str]] | None = None,
    ) -> None:
        self.compositor = compositor
        self.display = compositor.socket_name
        if self.path is None and os.path.isabs(self.display):
            self.path = self.display
        logger.info("Wayland compositor %d on %s", self.number, self.display)
        try:
            for target in OSC52_LETTER:
                _hold(compositor, target)
            async with anyio.create_task_group() as tasks:
                self._tasks = tasks
                self.server.serving(self)
                if inherited is not None and windows is not None:
                    self._adopt(compositor, inherited, windows, tasks)
                for fd in compositor.fds():
                    tasks.start_soon(self._dispatch_on, compositor, fd, tasks)
        finally:
            # Before the shutdown, which frees the path for another
            # server's child, whose link would then go too.
            self.server.unlink(self)
            compositor.shutdown()
            self.handed_over = False
            self._tasks = None
            self.compositor = None
            self.display = None
            # A window does not outlive its compositor.
            for toplevel in list(self.panes):
                self._closed(toplevel)
            path = self.path
            # The server's link, where a child of a build before
            # Lillecarl/pyterm#1012 listened: the newest's now.
            if path and not os.path.islink(path):
                for leftover in (path, os.path.splitext(path)[0] + ".lock"):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(leftover)

    async def _dispatch_on(self, compositor: RemoteCompositor, fd: int, tasks: anyio.abc.TaskGroup) -> None:
        while True:
            await anyio.wait_readable(fd)
            try:
                events = compositor.dispatch()
            except OSError as error:
                logger.warning("The Wayland compositor %d's process ended: %s", self.number, error)
                tasks.cancel_scope.cancel()
                return
            for event in events:
                # One event that fails to land must not end the
                # compositor, and every window with it.
                try:
                    self._handle(compositor, event, tasks)
                except Exception:
                    logger.exception("Handling the Wayland event %r failed.", event[:2])

    def _handle(self, compositor: RemoteCompositor, event: tuple[Any, ...], tasks: anyio.abc.TaskGroup) -> None:
        "One event of `dispatch`."
        match event:
            case ("selection", str(target), list(mime_types)) if mime_types:
                tasks.start_soon(self.server.take_selection, self, target, mime_types)
            case ("send", str(target), str(mime_type), int(pipe)):
                tasks.start_soon(self.server.answer_paste, target, mime_type, pipe)
            case ("toplevel", int(toplevel), int(tag), int(pid)):
                self._opened(compositor, toplevel, self._launches.get(tag), pid, tasks)
            case ("title", int(toplevel), str(title)) if toplevel in self.widgets:
                self.widgets[toplevel].screen.titles.window = title
                self.pymux.invalidate(Woke.WINDOW_PANE_CHANGED)
            case ("app_id", int(toplevel), str(app_id)) if toplevel in self.widgets:
                self.widgets[toplevel].app_id = app_id
                self.pymux.invalidate(Woke.WINDOW_PANE_CHANGED)
            case ("pointer", int(toplevel), str(shape)) if toplevel in self.widgets:
                self.widgets[toplevel].screen.pointer_shapes.shape = shape
                self.pymux.terminals.sync_pointer_shape()
                # The shape goes out behind a frame (`forward_osc`).
                self.pymux.invalidate(Woke.WINDOW_PANE_CHANGED)
            case ("commit", int(toplevel), _damage) if toplevel in self.panes:
                if (pacer := self._pacers.get(toplevel)) is not None:
                    pacer.commit()
                # Straight to the clients, with no frame of the cells:
                # a redraw of every client for every window frame is
                # what a window drawing at the link's pace would cost.
                self.pymux.panes.window_pane_drew(self.panes[toplevel])
            case ("closed", int(toplevel)):
                self._closed(toplevel)

    # ------------------------------------------------------------------
    # Windows in panes. Lillecarl/pyterm#622.

    def _opened(
        self, compositor: RemoteCompositor, toplevel: int, launch: Launch | None, pid: int, tasks: anyio.abc.TaskGroup
    ) -> None:
        widget = WindowWidget(self, toplevel, self.pymux)
        pane = None
        if launch is not None and launch.pane is not None and launch.adopted is None:
            pane = launch.adopted = self.pymux.panes.adopt_window_pane(launch.pane, widget)
            launch.opened.set()
        if pane is None:
            # A later window of a `pymux wl` program goes beside its first;
            # one that found the socket itself, beside the pane it runs in.
            beside = launch.adopted if launch is not None else self.pymux.panes.pane_running(pid)
            pane = self.pymux.panes.open_window_pane(widget, beside=beside)
        if pane is None:
            # Nowhere to show it: no session has a window.
            self.close(toplevel)
            return
        self._shown(compositor, toplevel, pane, widget, tasks)

    def _shown(
        self, compositor: RemoteCompositor, toplevel: int, pane: Pane, widget: WindowWidget, tasks: anyio.abc.TaskGroup
    ) -> None:
        self.panes[toplevel] = pane
        self.widgets[toplevel] = widget
        self._pacers[toplevel] = pacer = _Pacer()
        tasks.start_soon(self._pace, compositor, toplevel, pacer)

    def _adopt(
        self,
        compositor: RemoteCompositor,
        inherited: Inheritance,
        windows: list[tuple[int, int, str, str]],
        tasks: anyio.abc.TaskGroup,
    ) -> None:
        "Take over the windows and programs an upgrade's exec carried."
        for row, pipes in inherited.programs:
            launch = Launch(None, pipes)
            launch.adopted = None if row.pane_id is None else self.pymux.panes_by_id.get(PaneId(row.pane_id))
            launch.opened.set()
            self._launches[row.tag] = launch
            tasks.start_soon(self._read_program, launch, row.tag)
        self._reconcile(compositor, inherited.panes, windows, tasks)
        # Until here an upgrade is refused: these panes were in no table.
        self.inherited = None
        logger.info("Adopted the Wayland compositor %d with %d windows.", self.number, len(windows))
        self._end_if_empty()

    def _reconcile(
        self,
        compositor: RemoteCompositor,
        panes: dict[int, Pane],
        windows: list[tuple[int, int, str, str]],
        tasks: anyio.abc.TaskGroup,
    ) -> None:
        """
        Make the window panes match `windows`, what the compositor says is
        open after a pause: `panes` were shown before it. Each window is
        told its frame is done, because the commit it waits on was held.
        """
        open_now = set()
        for toplevel, tag, title, app_id in windows:
            open_now.add(toplevel)
            pane = panes.get(toplevel)
            if pane is None:
                # A window that opened during the pause: the list names no pid.
                self._opened(compositor, toplevel, self._launches.get(tag), 0, tasks)
            elif toplevel not in self.panes:
                assert isinstance(pane.terminal, WindowWidget)
                self._shown(compositor, toplevel, pane, pane.terminal, tasks)
            if (widget := self.widgets.get(toplevel)) is not None:
                widget.screen.titles.window = title
                widget.app_id = app_id
            with contextlib.suppress(KeyError):
                compositor.frame_done(toplevel, now())
        for toplevel, pane in panes.items():
            if toplevel in open_now:
                continue
            if toplevel in self.panes:
                self._closed(toplevel)
            else:
                assert isinstance(pane.terminal, WindowWidget)
                pane.terminal.process.is_terminated = True
                self.pymux.panes.window_pane_ended(pane)
        self.pymux.invalidate(Woke.WINDOW_PANE_CHANGED)

    def _closed(self, toplevel: int) -> None:
        pane = self.panes.pop(toplevel, None)
        widget = self.widgets.pop(toplevel, None)
        pacer = self._pacers.pop(toplevel, None)
        self._configured.pop(toplevel, None)
        self._cells.pop(toplevel, None)
        if pacer is not None:
            pacer.shown.set()
        if pane is not None and widget is not None:
            widget.process.is_terminated = True
            self.pymux.panes.window_pane_ended(pane)
        self._end_if_empty()

    async def _pace(self, compositor: RemoteCompositor, toplevel: int, pacer: _Pacer) -> None:
        """
        Let one window draw its next frame once a client has shown the
        last, no sooner than the frame rate of the pymux window holding
        it, and once that client's terminal has taken the bytes.

        A window no client shows -- in another pymux window, under a
        popup, or on terminals without kitty graphics -- is let go at
        `UNSHOWN_RATE`, as an occluded window is, and none of its frames
        are sent. Lillecarl/pyterm#631, Lillecarl/pyterm#998.
        """
        released = -math.inf
        while True:
            with anyio.move_on_after(1 / UNSHOWN_RATE):
                await pacer.shown.wait()
            if self._pacers.get(toplevel) is not pacer:
                return
            if not pacer.shown.is_set():
                with contextlib.suppress(KeyError):
                    if not pacer.capturing and compositor.wants_frame(toplevel):
                        released = anyio.current_time()
                        pacer.owed_since = released
                        compositor.frame_done(toplevel, now())
                continue
            rate = self._rate_of(toplevel)
            if not pacer.sent:
                # No link paces a frame that sent nothing: the refresh
                # the output says it has does, or a window that commits
                # nothing in a loop spins the server.
                rate = min(rate, OUTPUT_REFRESH) if rate else OUTPUT_REFRESH
            if rate:
                await anyio.sleep_until(released + 1 / rate)
            await _first(pacer.drained)
            pacer.drained.clear()
            pacer.sent = False
            pacer.shown = anyio.Event()
            released = anyio.current_time()
            with contextlib.suppress(KeyError):
                compositor.frame_done(toplevel, now())

    async def launch(self, pane: Pane, argv: list[str], cwd: str | None, env: dict[str, str]) -> Launch:
        """
        Start a program whose first window takes `pane`'s place.

        It runs under the compositor and not under the caller: taking
        the pane kills the shell `pymux wl` ran in, and the command with
        it. Its first connection is handed over as `WAYLAND_SOCKET`, a
        socket pair with no path, so the window says which pane it is
        for and nothing is left behind. `WAYLAND_DISPLAY` names this
        child's own socket for any later connection, whose windows go
        beside, on this child after an upgrade too. `DISPLAY` is
        dropped, so a program that would open on an X server fails here,
        where `pymux wl` shows why. Raises OSError when the program
        cannot start. Lillecarl/pyterm#632.

        `XDG_SESSION_TYPE` says Wayland, which is what Chromium and Qt
        pick their platform by: Chromium went to X11 and found no
        display. The rest is software drawing, unless the caller chose:
        this compositor takes shared memory and offers no GPU buffers,
        and no Wayland message says so. Mesa's EGL then draws with
        llvmpipe into shared memory, measured silent with qutebrowser,
        where it otherwise hunts for a GPU first. Qt Quick draws without
        OpenGL, for a machine with no Mesa at all: there qutebrowser
        found no EGL and drew black.

        Under `wayland-portal private` the session bus is the portal's own,
        where it answers light or dark. Lillecarl/pyterm#814.
        """
        compositor, tasks = self.compositor, self._tasks
        if compositor is None or tasks is None or self.display is None:
            raise OSError("no Wayland compositor runs")
        tag, fd = compositor.connect()
        env = {key: value for key, value in env.items() if key not in ("DISPLAY", "WAYLAND_SOCKET")}
        env.update(WAYLAND_SOCKET=str(fd), WAYLAND_DISPLAY=self.display, XDG_SESSION_TYPE="wayland")
        if self.pymux.portal.private_address is not None:
            env["DBUS_SESSION_BUS_ADDRESS"] = self.pymux.portal.private_address
        env.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
        env.setdefault("QT_QUICK_BACKEND", "software")
        try:
            pid, stdout, stderr = fork_on_pipes(Spawn(list(argv), env, cwd, passed=(fd,)))
        finally:
            os.close(fd)
        launch = Launch(pane, JobPipes(pid, stdout, stderr, parent=True))
        self._launches[tag] = launch
        tasks.start_soon(self._read_program, launch, tag)
        return launch

    async def _read_program(self, launch: Launch, tag: int) -> None:
        pipes = launch.pipes
        try:
            async with anyio.create_task_group() as pumps:
                # Read to the end, or a program that writes a lot blocks.
                pumps.start_soon(pipes.pump, pipes.stdout, launch.heard)
                pumps.start_soon(pipes.pump, pipes.stderr, launch.heard)
                launch.returncode = await pipes.reap()
            logger.info("The Wayland program %d ended: %s.", pipes.pid, _how_it_ended(launch.returncode))
        except anyio.get_cancelled_exc_class():
            # Its compositor ended, and its windows with it.
            pipes.send_signal(signal.SIGKILL)
            raise
        except Exception:
            # Not into the compositor's task group, which would end every window.
            logger.exception("Reading the Wayland program %d failed.", pipes.pid)
        finally:
            self._launches.pop(tag, None)
            launch.exited.set()
            self._end_if_empty()

    def _rate_of(self, toplevel: int) -> int:
        """
        The most frames a second this window may draw; 0 sets no limit.

        A pymux window's `frame-rate` caps it only where a person chose
        one, on that window or with `-g`. Otherwise the window goes at
        the pace its frames are taken, as a Wayland window on a real
        screen goes at the screen's: the default thirty is for the cells.
        Lillecarl/pyterm#638.
        """
        pane = self.panes.get(toplevel)
        found = None if pane is None else self.pymux.place_of_pane_id(pane.pane_id)
        if found is None:
            return 0
        session, window, _pane = found
        if window.frame_rate_set or "frame_rate" in session.arrangement.window_defaults:
            return window.options.frame_rate
        return 0

    def configure(self, toplevel: int, columns: int, rows: int) -> None:
        """
        Ask the window for the pixels of that many cells, at its scale.

        A pane asks on every draw, and only a change reaches the window:
        so a cell size a client answers late, or a new `wayland-scale`,
        resizes it at the next frame.
        """
        if self.compositor is None:
            return
        width, height = self._cell_of(toplevel)
        wanted = (columns * width, rows * height, self._scale_of(toplevel, height))
        self._cells[toplevel] = (width, height)
        if self._configured.get(toplevel) == wanted:
            return
        self._configured[toplevel] = wanted
        with contextlib.suppress(KeyError):
            self.compositor.configure(toplevel, *wanted)

    def rescale(self) -> None:
        "Configure every window again, after a `wayland-scale` changed."
        for toplevel, widget in self.widgets.items():
            if widget.columns and widget.rows:
                self.configure(toplevel, widget.columns, widget.rows)

    def _cell_of(self, toplevel: int) -> tuple[int, int]:
        "The cell of the client a person used last of those watching the session that holds this window."
        pane = self.panes.get(toplevel)
        found = None if pane is None else self.pymux.place_of_pane_id(pane.pane_id)
        return self.pymux.terminals.cell_size(None if found is None else found[0])

    def _scale_of(self, toplevel: int, cell_height: int) -> float:
        "The scale the `wayland-scale` of the window holding this one names."
        pane = self.panes.get(toplevel)
        found = None if pane is None else self.pymux.place_of_pane_id(pane.pane_id)
        value = DEFAULT_WAYLAND_SCALE if found is None else found[1].options.wayland_scale
        return resolve_scale(value, cell_height)

    def close(self, toplevel: int) -> None:
        if self.compositor is not None:
            with contextlib.suppress(KeyError):
                self.compositor.close(toplevel)

    def press(self, toplevel: int, modifiers: tuple[int, ...], code: int, time: int) -> None:
        "One key, pressed and let go, inside its modifiers."
        compositor = self.compositor
        if compositor is None:
            return
        with contextlib.suppress(KeyError):
            compositor.focus(toplevel)
            for modifier in modifiers:
                compositor.key(modifier, True, time)
            compositor.key(code, True, time)
            compositor.key(code, False, time)
            for modifier in reversed(modifiers):
                compositor.key(modifier, False, time)

    def paste(self, toplevel: int, text: str) -> None:
        """
        A terminal's paste into a window: the clipboard offers `text`, and
        the window gets Ctrl+V, the paste key of a GUI program. A terminal
        in the window pastes on Ctrl+Shift+V instead, and gets ^V.
        """
        compositor = self.compositor
        if compositor is None:
            return
        server = self.server
        server.pasted = text
        server.pasted_until = anyio.current_time() + PASTE_SECONDS
        _hold(compositor, "clipboard", server.image is not None)
        found = evdev_of(Keys.ControlV)
        if found is not None:
            self.press(toplevel, *found, now())

    def type_text(self, toplevel: int, text: str) -> bool:
        """
        Text no key of the keymap types, given to the window as text:
        é, å, an emoji. False when the window has no text field enabled
        where its focus is, and then the text goes nowhere, as before.
        Lillecarl/pyterm#626.
        """
        compositor = self.compositor
        if compositor is None:
            return False
        try:
            compositor.focus(toplevel)
        except KeyError:
            return False
        return compositor.commit_text(text)

    def _pixel_of(
        self, toplevel: int, position: Point, fraction: tuple[float, float] | None = None
    ) -> tuple[float, float]:
        """
        Where in the window's pixels the pointer is: the cell, and where in
        it the terminal said, for one that reports pixels; else the middle.
        Lillecarl/pyterm#650. At the cell the window was sized for.
        """
        width, height = self._cells.get(toplevel) or self._cell_of(toplevel)
        across, down = fraction or self._pointer_fraction()
        return (position.x + across) * width, (position.y + down) * height

    def _pointer_fraction(self) -> tuple[float, float]:
        "Where in its cell the mouse report being handled was, from the client it came from."
        client = self.pymux.client_of(get_app())
        if client is None:
            return (0.5, 0.5)
        return client.client.pointer_fraction

    def _scrolls_smooth(self) -> bool:
        "Whether the client the scroll came from says `window-scroll smooth`."
        client = self.pymux.client_of(get_app())
        return client is None or client.options.window_scroll == WindowScroll.SMOOTH

    def pointer(
        self,
        toplevel: int,
        position: Point,
        button: int | None,
        pressed: bool,
        time: int,
        fraction: tuple[float, float] | None = None,
    ) -> None:
        "The pointer at a cell, and where in it: `fraction`, or what the client being handled reported."
        compositor = self.compositor
        if compositor is None:
            return
        x, y = self._pixel_of(toplevel, position, fraction)
        with contextlib.suppress(KeyError):
            compositor.pointer_motion(toplevel, x, y, time)
            if button is not None:
                if pressed:
                    compositor.focus(toplevel)
                compositor.pointer_button(button, pressed, time)

    def pointer_leave(self, toplevel: int, time: int) -> None:
        "The pointer left the pane of this window: its surface gets a leave."
        compositor = self.compositor
        if compositor is None:
            return
        with contextlib.suppress(KeyError):
            compositor.pointer_leave(toplevel, time)

    def scroll(
        self, toplevel: int, position: Point, steps: int, time: int, fraction: tuple[float, float] | None = None
    ) -> None:
        compositor = self.compositor
        if compositor is None:
            return
        x, y = self._pixel_of(toplevel, position, fraction)
        with contextlib.suppress(KeyError):
            compositor.pointer_motion(toplevel, x, y, time)
            if self._scrolls_smooth():
                compositor.pointer_scroll_smooth(toplevel, steps * self._cell_of(toplevel)[1], time)
            else:
                compositor.pointer_scroll(steps, time)

    async def drawn_again(self, toplevels: Iterable[int], timeout: float) -> None:
        """
        Let each window draw what it waits to draw, and wait until none
        wants another frame, or `timeout` passes: what a capture does
        first. A window no client shows is never told it may draw, so its
        last frame can be one the program would long have replaced. A
        window that wants no frame has drawn everything already, and
        costs nothing here.
        """
        compositor = self.compositor
        if compositor is None:
            return

        async def drawn(toplevel: int, pacer: _Pacer) -> None:
            pacer.capturing += 1
            try:
                with contextlib.suppress(KeyError):
                    while True:
                        committed = pacer.committed
                        if compositor.wants_frame(toplevel):
                            compositor.frame_done(toplevel, now())
                            await committed.wait()
                            continue
                        # A frame `_pace` let go just before, not answered yet.
                        left = pacer.owed_since + 1 / UNSHOWN_RATE - anyio.current_time()
                        if left <= 0:
                            return
                        with anyio.move_on_after(left):
                            await committed.wait()
            finally:
                pacer.capturing -= 1

        with anyio.move_on_after(timeout):
            async with anyio.create_task_group() as tasks:
                for toplevel in toplevels:
                    if (pacer := self._pacers.get(toplevel)) is not None:
                        tasks.start_soon(drawn, toplevel, pacer)

    def frame(self, toplevel: int) -> tuple[int, int, bytes] | None:
        "The last frame the window drew, as width, height and RGBA pixels."
        if self.compositor is None:
            return None
        try:
            return self.compositor.frame(toplevel)
        except KeyError:
            return None

    def view_of(
        self, pane_id: int, widget: WindowWidget, write_position: WritePosition, drained: Callable[[], Awaitable[None]]
    ) -> WindowView:
        """
        How one client brings this window pane up to date. `drained`
        waits until that client's terminal has taken what it was sent.
        """
        toplevel = widget.toplevel

        async def update(outer_id: int, since: int | None) -> tuple[int, str | None, bool]:
            if self.compositor is None:
                return 0, None, False
            try:
                encoded = self.compositor.kitty_update(toplevel, outer_id, since)
            except KeyError:
                return 0, None, False
            return await encoded

        async def rects(since: int | None) -> FrameRects | None:
            if self.compositor is None:
                return None
            try:
                read = self.compositor.frame_rects(toplevel, since)
            except KeyError:
                return None
            return await read

        async def video(encoder: RemoteEncoder) -> VideoFrame | None:
            if self.compositor is None:
                return None
            try:
                read = self.compositor.vp9_frame(toplevel, encoder)
            except KeyError:
                return None
            return await read

        def shown(sent: bool) -> None:
            pacer = self._pacers.get(toplevel)
            if pacer is not None:
                pacer.shown_by(drained, sent)

        found = self.pymux.place_of_pane_id(PaneId(pane_id))

        return WindowView(
            pane_id=pane_id,
            x=write_position.xpos,
            y=write_position.ypos,
            width=write_position.width,
            height=write_position.height,
            update=update,
            shown=shown,
            rects=rects,
            codec=str(found[1].options.window_codec) if found is not None else "",
            video=video,
            encoder=self.compositor.vp9_encoder if self.compositor is not None else None,
        )


class WaylandServer:
    "The compositors of one pymux server, while `wayland-server` is on, and the selections they share."

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux
        #: Every child that runs or is adopted, oldest first.
        self.children: list[CompositorChild] = []
        #: The child new windows go to, while it runs.
        self.newest: CompositorChild | None = None
        #: The number the next child takes; a snapshot's children keep theirs.
        self._next_number = 1
        #: Stopped for `upgrade-server`.
        self.paused = False
        #: The text a pane last copied, per selection.
        self.copied: dict[str, str] = {}
        #: The image the person's machine held at their last Ctrl-V, which
        #: the clipboard offers as `IMAGE_TYPE`. Lillecarl/pyterm#958.
        self.image: bytes | None = None
        #: What the person's terminal last pasted into a window, which the
        #: clipboard offers to the reads its Ctrl+V starts.
        self.pasted: str | None = None
        self.pasted_until = 0.0
        self._tasks: anyio.abc.TaskGroup | None = None
        self._changed = anyio.Event()

    @property
    def display(self) -> str | None:
        "What `WAYLAND_DISPLAY` says to reach the newest child, while it runs."
        newest = self.newest
        if newest is None or newest.display is None:
            return None
        return socket_path_of(self.pymux.socket_name) or newest.display

    def window_panes(self) -> list[Pane]:
        "Every pane that shows a window, of every child."
        return [pane for child in self.children for pane in child.panes.values()]

    def option_changed(self) -> None:
        "`wayland-server` moved: start or stop on the next turn."
        self._changed.set()
        if not self.pymux.options.wayland_server:
            for child in self.children:
                child.stop()

    def inherit(self, row: CompositorRow) -> CompositorChild:
        """
        A child an upgrade's exec carried, as a snapshot names it: the
        loader fills in its windows and programs, and `adopt_carried`
        adopts it. It drains, since the newest child is this build's own.
        """
        child = CompositorChild(self, row.id, None)
        child.inherited = Inheritance(row)
        child.draining = True
        self.children.append(child)
        self._next_number = max(self._next_number, row.id + 1)
        return child

    def adopt_carried(self) -> None:
        "Adopt each child the snapshot named, once the load is done and `keep` runs."
        if self._tasks is None:
            return
        for child in self.children:
            if child.inherited is not None and not child.started:
                child.started = True
                self._tasks.start_soon(self._serve, child, child.serve_inherited)

    def adopting(self) -> bool:
        "Whether a child an upgrade carried is not adopted yet: its windows are in no table."
        return any(child.inherited is not None for child in self.children)

    async def keep(self) -> None:
        """
        Adopt each child an upgrade carried, and run the newest whenever
        the option is on, again after its process ends on its own: the
        panes keep a `WAYLAND_DISPLAY` that leads somewhere. Never returns.
        """
        async with anyio.create_task_group() as tasks:
            self._tasks = tasks
            self.adopt_carried()
            while True:
                ended = False
                if self.pymux.options.wayland_server and not self.paused and available():
                    number = self._next_number
                    self._next_number += 1
                    child = self.newest = CompositorChild(self, number, child_path_of(self.pymux.socket_name, number))
                    self.children.append(child)
                    ended = await self._serve(child, child.serve)
                if ended and self.pymux.options.wayland_server and not self.paused:
                    await anyio.sleep(RESTART_SECONDS)
                    continue
                await self._changed.wait()
                self._changed = anyio.Event()

    async def _serve(self, child: CompositorChild, serve: Callable[[], Awaitable[bool]]) -> bool:
        "Whether the child's process ended on its own. Whatever it raises ends it and its windows, never the server."
        ended = False
        with anyio.CancelScope() as child.scope:
            try:
                ended = await serve()
            except Exception:
                logger.exception("The Wayland compositor %d stopped.", child.number)
                ended = True
        child.scope = None
        child.inherited = None
        if child in self.children:
            self.children.remove(child)
        if self.newest is child:
            self.newest = None
        # A child of a build before Lillecarl/pyterm#1012 listened on the
        # link's path, and took it away as it ended.
        self._link()
        return ended

    def serving(self, child: CompositorChild) -> None:
        "A child listens: a pane's display leads there, if it is the newest."
        if child is self.newest:
            self._link()

    def _link(self) -> None:
        "Point the server's display at the newest child's socket."
        link, newest = socket_path_of(self.pymux.socket_name), self.newest
        if link is None or newest is None or newest.display is None or newest.path is None:
            return
        if os.path.islink(link) and os.readlink(link) == newest.path:
            return
        temporary = link + ".new"
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)
            os.symlink(newest.path, temporary)
            os.replace(temporary, link)
        except OSError as error:
            logger.warning("The Wayland display %s does not lead to %s: %s", link, newest.path, error)

    def unlink(self, child: CompositorChild) -> None:
        "The newest child stops: the display leads nowhere, rather than to a socket nobody answers."
        link = socket_path_of(self.pymux.socket_name)
        if link is None or child is not self.newest:
            return
        with contextlib.suppress(OSError):
            if os.readlink(link) == child.path:
                os.unlink(link)

    def pids(self) -> list[int]:
        "The compositors' processes, while they run: pymux's own, for `renice`."
        return [pid for child in self.children if (pid := child.pid()) is not None]

    async def pause(self, keep_windows: bool = False) -> None:
        """
        Stop the compositors' processes for `upgrade-server`, and wait
        until they have gone: the exec keeps this pid, and the new image
        would never reap them. `keep_windows` keeps each that holds a
        window, for the exec to carry.
        """
        self.paused = True
        stopping = [child for child in self.children if not (keep_windows and child.holds_windows())]
        processes = [child._process for child in stopping if child._process is not None]
        for child in stopping:
            child.stop()
        for process in processes:
            with anyio.move_on_after(2 * CHILD_EXIT_SECONDS):
                await process.wait()

    def resume(self) -> None:
        "An upgrade that failed: serve again."
        self.paused = False
        self._changed.set()

    def holds_windows(self) -> bool:
        "Whether a window or a `pymux wl` program would end with a compositor."
        return any(child.holds_windows() for child in self.children)

    def hand_over(self) -> None:
        "Each child stops writing, for an upgrade's exec to carry it. Raises `OSError` when one does not answer."
        for child in self.children:
            child.hand_over()

    def take_back(self) -> None:
        "An upgrade that failed after `hand_over`: the same processes write again."
        for child in self.children:
            child.take_back()

    def snapshot_rows(self) -> list[CompositorRow | WindowPaneRow | WindowProgramRow]:
        "What an upgrade's snapshot holds of the compositors, their windows and their programs."
        return [row for child in self.children for row in child.snapshot_rows()]

    def carried(self) -> list[int]:
        "The fds an upgrade's exec carries for the compositors and their programs."
        return [fd for child in self.children for fd in child.carried()]

    async def launch(self, pane: Pane, argv: list[str], cwd: str | None, env: dict[str, str]) -> Launch:
        "`CompositorChild.launch`, on the newest child."
        newest = self.newest
        if newest is None:
            raise OSError("no Wayland compositor runs")
        return await newest.launch(pane, argv, cwd, env)

    def rescale(self) -> None:
        "Configure every window again, after a `wayland-scale` changed."
        for child in self.children:
            child.rescale()

    async def take_selection(self, child: CompositorChild, target: str, mime_types: list[str]) -> None:
        "A pane copied: read it, and pass it on as `set-clipboard` allows."
        compositor = child.compositor
        mime_type = next((one for one in TEXT_TYPES if one in mime_types), None)
        if compositor is None or mime_type is None:
            return
        try:
            fd = compositor.request_selection(target, mime_type)
        except ValueError:
            return  # Replaced or gone before it was asked for.
        data = await _read_all(fd)
        if data is None:
            return
        text = data.decode("utf-8", "replace")
        self.copied[target] = text
        if target == "clipboard":
            # A copy here is newer than the image a Ctrl-V brought, and than a paste.
            self.image = None
            self.pasted = None
        # A pane of another child pastes what this one copied.
        for other in self.children:
            if other is not child and other.compositor is not None:
                _hold(other.compositor, target)
        if self.pymux.options.set_clipboard is not Clipboard.ON or not text:
            return
        if target == "clipboard":
            self.pymux.clipboard.set_data(ClipboardData(text))
        self.pymux.outward.write_user_clipboard(text, OSC52_LETTER[target])
        # The terminal holds it now, and the next paste asks there.
        _hold(compositor, target)

    def take_client_image(self, client_state: ClientState, data: str) -> None:
        """
        The image a client sent ahead of its Ctrl-V, as base64 PNG, or ""
        for none. It goes to the compositor of the pane the key goes to:
        the owner's, through the peer link, for a mirrored pane, queued
        ahead of the key. Lillecarl/pyterm#958.
        """
        try:
            image = base64.b64decode(data, validate=True) or None
        except ValueError:
            logger.warning("Dropped a clipboard image that is not base64.")
            return
        session = client_state.session
        window = session.arrangement.get_active_window_for(client_state.app) if session is not None else None
        program = window.active_pane.process if window is not None and window.active_pane is not None else None
        if isinstance(program, RemoteProgram):
            if program.peer.can(Capability.IMAGE_PASTE):
                program.peer.send({Field.CMD: Packet.MIRROR_CLIPBOARD_IMAGE, Field.DATA: data})
            return
        self.hold_image(image)

    def hold_image(self, image: bytes | None) -> None:
        """
        Offer `image` on the clipboard as `IMAGE_TYPE`, beside the text,
        or stop offering one. A client sends it ahead of each Ctrl-V, so
        a program that pastes an image on that key -- Claude Code asks
        `wl-paste -l` -- finds the person's. Lillecarl/pyterm#958.
        """
        logger.info("The clipboard offers an image of %d bytes.", len(image) if image is not None else 0)
        # Nothing to withdraw leaves the selection where it is: under
        # `set-clipboard off` a pane holds it, and its text stays.
        had, self.image = self.image is not None, image
        if image is None and not had:
            return
        for child in self.children:
            if child.compositor is not None:
                _hold(child.compositor, "clipboard", image is not None)

    async def answer_paste(self, target: str, mime_type: str, fd: int) -> None:
        "A pane pasted what a compositor holds: find it, and write it."
        if mime_type == IMAGE_TYPE and target == "clipboard" and self.image is not None:
            await _write_all(fd, self.image)
            return
        if target == "clipboard" and self.pasted is not None and anyio.current_time() <= self.pasted_until:
            await _write_all(fd, self.pasted.encode("utf-8"))
            return
        if self.pymux.options.set_clipboard is Clipboard.ON:
            text = await self._read_the_terminal(target)
            if text is None:
                text = self._fallback(target)
        else:
            # Only a held image takes the selection here, from the pane
            # that copied this; the person's paste buffer stays theirs.
            text = self.copied.get(target, "")
        await _write_all(fd, text.encode("utf-8"))

    async def _read_the_terminal(self, target: str) -> str | None:
        """
        The selection of the terminal a person used last, or None: a
        client's here, or the person's at a peer, who is no client here.
        Lillecarl/pyterm#992.
        """
        client = self.pymux.latest_client()
        links = [link for link in self.pymux.peer_links() if link.can(Capability.CLIPBOARD_READS) and link.sources]
        link = max(links, key=lambda link: link.last_used, default=None)
        if link is not None and (client is None or link.last_used > client.last_used):
            # The peer waits on its terminal at most this long; the link adds its own trip.
            return await ask_clipboard(
                link.connection.pipe_connection, OSC52_LETTER[target], CLIPBOARD_ASK_SECONDS + CLIPBOARD_READ_SECONDS
            )
        if client is None:
            return None
        return await client.client.clipboard.read(OSC52_LETTER[target])

    def _fallback(self, target: str) -> str:
        "What pymux itself knows was copied last."
        if target == "clipboard":
            return self.pymux.clipboard.get_data().text
        return self.copied.get(target, "")


def _hold(compositor: RemoteCompositor, target: str, image: bool = False) -> None:
    "Take the selection, answered by `answer_paste` when a pane pastes."
    compositor.set_selection(target, dict.fromkeys((*HELD_TYPES, IMAGE_TYPE) if image else HELD_TYPES))


async def _read_all(fd: int) -> bytes | None:
    "A pipe read to its end, or None when the writer stalls or floods it."
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    size = 0
    try:
        with anyio.move_on_after(READ_SECONDS):
            while True:
                await anyio.wait_readable(fd)
                try:
                    chunk = os.read(fd, 1 << 16)
                except OSError as error:
                    if error.errno == errno.EAGAIN:
                        continue
                    raise
                if not chunk:
                    return b"".join(chunks)
                size += len(chunk)
                if size > READ_LIMIT:
                    return None
                chunks.append(chunk)
        return None
    finally:
        os.close(fd)


async def _write_all(fd: int, data: bytes) -> None:
    "Write to a pasting client's pipe, and close it. A reader that left is fine."
    os.set_blocking(fd, False)
    view = memoryview(data)
    try:
        with anyio.move_on_after(WRITE_SECONDS):
            while view:
                await anyio.wait_writable(fd)
                try:
                    view = view[os.write(fd, view) :]
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    return
    finally:
        os.close(fd)
