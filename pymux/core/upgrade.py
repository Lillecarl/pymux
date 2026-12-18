"""
A server that replaces its own build while every pane goes on.

`upgrade-server` execs the new build into this same process. The pane
programs and the jobs are children of this pid and their ptys and pipes
are fds of it, so none of them notices: what they write while no build
reads waits in the kernel. Lillecarl/pyterm#401, Lillecarl/pyterm#738.

The order:

1. Write the snapshot (`pymux/core/snapshot/`) while the server serves.
   This costs the depth of every history.
2. The check: the new build, in a process of its own (`check-snapshot`),
   imports every module of pymux and loads that file into a server that
   starts nothing. A build that fails is refused here, while nothing is
   lost, and the reason goes to the log and to the caller.
3. Tell each client that a server follows on the same socket.
4. The pause: take no client, read no pane, and write again, which
   costs only what the programs wrote since. **No `await` between the
   pause and the write**, so no pane is read after the write that
   describes it.
5. Answer the caller, hand the clients' tether sessions over into a
   file beside the snapshot (`sessions_of`), make every carried fd
   inheritable, and exec. The new build serves the sessions on and ends
   each connection they held, so each client attaches again on the
   session it kept. Lillecarl/pyterm#1135.

Only the fds `carried` names cross the exec: each pane's master, each
running job's master or pipes, and the listening socket. The new image
adopts them, makes them close-on-exec again, and reaps each program
that ended during the exec before it waits for the rest.

**A crash after the exec costs the panes**, and that is accepted. It
must leave what is needed to fix it: the resume writes a crash report
that names the snapshot it was loading, and keeps that file.

The file holds every screen, so it is 0600 in the per-user socket
directory, and it is deleted once the panes run.
"""

from __future__ import annotations

import importlib
import os
import pkgutil
import shlex
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from libpymux.sockets import socket_directory
from ptyhost.backends.posix import PosixBackend
from tether.session import read_handover

from .. import introspect, log
from ..commands import CommandException
from ..commands.kill_server import RESTART_WAIT
from ..enums import Woke
from ..log import logger
from ..pipes.posix import PosixSocketListener
from .snapshot.read import Inherited, load, read_server, source_files_of, start
from .snapshot.schema import SnapshotError, panes_of
from .snapshot.write import Snapshot, fds_of

if TYPE_CHECKING:
    from ..connection.client_state import ClientState
    from .main import Pymux

__all__ = ["CHECK", "CLOSE_WINDOWS", "RESUME", "check", "resume", "upgrade", "welcome_back"]

#: What a client shows while the new build starts.
UPGRADING = "pymux is being upgraded."

#: The mode words of the new build: the check, and the start after the exec.
CHECK = "check-snapshot"
#: What follows the check's path when `upgrade-server -W` lets it close windows.
CLOSE_WINDOWS = "close-windows"
RESUME = "resume-server"

#: How long the check may take, in seconds. It reads every history,
#: which took about 3 seconds for a pane of 50,000 rows.
CHECK_TIMEOUT = 120.0

#: How long a program closed just before the upgrade has to go once
#: killed, in seconds. It is in no snapshot, so the new image would
#: never reap it.
KILL_TIMEOUT = 2.0

#: The packages a check imports must all import, as one build of them.
#: A missing module outside them is an optional dependency this machine
#: lacks, such as pysmithay on macOS: absent, not broken.
OURS = ("pymux", "libpymux", "ptterm", "ptyhost", "pyte", "prompt_toolkit")


async def upgrade(pymux: Pymux, command: list[str], close_windows: bool = False) -> None:
    """
    Replace this server's build with the one `command` starts. Each
    compositor that holds a window goes across with it, and the rest
    stop; the new build starts its own for new windows. The new build
    refuses a compositor it cannot adopt, unless `close_windows`: then
    it closes that compositor's windows. Lillecarl/pyterm#1012.
    """
    executable = shutil.which(command[0])
    if executable is None:
        raise CommandException("%s: not found" % command[0])
    command = [executable, *command[1:]]
    _refuse(pymux)
    # A recording holds Python objects of this build, so it ends here.
    pymux.finish_recordings()
    # And a recorder, which has no terminal to come back to.
    for connection in list(pymux.connections):
        if connection.client is not None and connection.client.state.headless:
            connection.detach_and_close()
    if pymux.wayland.adopting():
        # Its windows are in no pane table yet, and would be lost.
        raise CommandException("the Wayland compositor is still being adopted; try again")

    path = Path(socket_directory()) / ("pymux.core.upgrade.%d.sqlite" % os.getpid())
    written = Snapshot(path)
    paused = False
    handed_over: bytes | None = None
    handed = False
    # Each step's time, logged as it ends: a loaded test's upgrade spent
    # 14 s neither running nor waiting for a CPU. Lillecarl/pyterm#1000.
    step = _Steps()
    try:
        # Sound stops too: the PipeWire is this server's child, and the
        # new image would not know it. Lillecarl/pyterm#659.
        await pymux.audio.pause()
        # And the portal's private bus, for the same reason.
        await pymux.portal.pause()
        # And the polkit agent, whose bus connection the exec closes.
        await pymux.polkit.pause()
        # And each compositor that holds no window, for the same reason.
        # One with windows crosses the exec. Lillecarl/pyterm#1004.
        await pymux.wayland.pause(keep_windows=True)
        step("sound, portal and compositor paused")
        try:
            written.write(pymux)
            step("snapshot written")
            _write_private(sessions_of(written.partial), pymux.serving.freeze())
            try:
                await _check(command, written.partial, close_windows)
            finally:
                sessions_of(written.partial).unlink(missing_ok=True)
            step("new build checked")
            for connection in list(pymux.connections):
                client = connection.client
                # A peer's mirrors say it in each pane, as a client says it on its terminal.
                if connection.peer is not None or (client is not None and not client.state.nobody_there):
                    await connection.say_restarting(RESTART_WAIT, UPGRADING)
            step("clients told")
            # From the sweep on, a command that ends a pane would leave a
            # program neither image ends or reaps. Lillecarl/pyterm#742.
            pymux.refusing_commands = True
            await _end_the_hung_up(pymux)
            step("hung-up programs ended")

            # The pause. Nothing from here to the write awaits.
            _refuse(pymux)
            _pause(pymux)
            paused = True
            try:
                pymux.wayland.hand_over()
            except OSError as error:
                raise CommandException("the Wayland compositor did not pause: %s" % (error,))
            written.write(pymux)
        except SnapshotError as e:
            raise CommandException(str(e))
        written.finish()
        step("snapshot finished")

        logger.info("Upgrading to %s.", shlex.join(command))
        # Before the exec, which closes the connection: a client that
        # reads no answer says so and fails. Lillecarl/pyterm#608.
        await _answer_the_caller(pymux)
        # Shielded: a caller that read its answer leaves, and the command
        # runs in its connection's scope. `deliver` is bounded.
        with anyio.CancelScope(shield=True):
            # The sessions go on in the new build, but what the clients had
            # not read yet would be resent there on connections that end:
            # the notices and the answer.
            await pymux.serving.announce_handover()
            await pymux.serving.deliver()
        step("caller answered")
        # The last thing before the exec, with no `await` between: a
        # message the sessions take after it is lost.
        handed_over, handed = pymux.serving.hand_over(), True
        _write_private(sessions_of(path), handed_over)
        _exec([*command, *log_arguments(), RESUME, str(path)], carried(pymux))
    except BaseException as error:
        # The caller may have been told it worked already: this is where it reads why not.
        logger.warning("The upgrade stopped, and this build serves on: %r", error, exc_info=error)
        written.abandon()
        path.unlink(missing_ok=True)
        sessions_of(path).unlink(missing_ok=True)
        pymux.refusing_commands = False
        if handed:
            pymux.serving.take_back(handed_over)
        if paused:
            _resume(pymux)
        pymux.wayland.take_back()
        pymux.audio.resume()
        pymux.portal.resume()
        pymux.polkit.resume()
        pymux.wayland.resume()
        raise


class _Steps:
    "Logs how long each step of an upgrade took, wall and CPU of this process."

    def __init__(self) -> None:
        self._wall = time.monotonic()
        self._cpu = time.process_time()

    def __call__(self, done: str) -> None:
        wall, cpu = time.monotonic(), time.process_time()
        logger.info("Upgrade: %s in %.2f s, %.2f s of it on a CPU.", done, wall - self._wall, cpu - self._cpu)
        self._wall, self._cpu = wall, cpu


async def _check(command: list[str], path: Path, close_windows: bool) -> None:
    "Run the new build's check on `path`, and refuse the upgrade with its reason when it fails."
    words = [CHECK, str(path), *([CLOSE_WINDOWS] if close_windows else [])]
    try:
        with anyio.fail_after(CHECK_TIMEOUT):
            result = await anyio.run_process([*command, *words], check=False)
    except TimeoutError:
        logger.warning("The new build %s took longer than %ds to check.", command[0], CHECK_TIMEOUT)
        raise CommandException("the new build took longer than %ds to check this server" % CHECK_TIMEOUT)
    if result.returncode == 0:
        return
    said = result.stderr.decode(errors="replace").strip()
    logger.warning("The new build %s failed its check, so the upgrade is refused:\n%s", command[0], said)
    lines = said.splitlines()
    raise CommandException(
        "the new build failed its check: %s" % (lines[-1] if lines else "it ended with %d" % result.returncode)
    )


async def _end_the_hung_up(pymux: Pymux) -> None:
    """
    Kill a program still in its grace after a SIGHUP, and let it be
    reaped here. Its pane is in no snapshot, so the new image would
    neither send its SIGKILL nor reap it. Lillecarl/pyterm#1.
    """
    backends = list(pymux.panes.hanging_up)
    for backend in backends:
        backend.kill()
    with anyio.move_on_after(KILL_TIMEOUT):
        for backend in backends:
            await backend.ready_f.wait()


async def _answer_the_caller(pymux: Pymux) -> None:
    """
    Tell the client that ran `upgrade-server` that it worked. The exec
    closes its connection before the command returns, so the answer that
    every command sends at its end never goes. Lillecarl/pyterm#608.
    """
    try:
        client = pymux.get_client_state().client
    except ValueError:
        return
    await client.connection.requests.answer(0)


def _refuse(pymux: Pymux) -> None:
    "What only an upgrade needs. The snapshot refuses the rest as it writes."
    if not isinstance(pymux.listener, PosixSocketListener) or pymux._serves_one_terminal:
        raise CommandException("this server has no socket for its clients to come back to")


def _pause(pymux: Pymux) -> None:
    "Take no client and read no pane: what arrives now is the new image's."
    assert isinstance(pymux.listener, PosixSocketListener)
    pymux.listener.pause()
    for pane in panes_of(pymux):
        if isinstance(backend := pane.process.backend, PosixBackend):
            backend.pause_reading()
    pymux.jobs.pause_reading()


def _resume(pymux: Pymux) -> None:
    "Serve again, as before the pause. Copy mode keeps the panes it stopped."
    if isinstance(pymux.listener, PosixSocketListener):
        pymux.listener.resume()
    for pane in panes_of(pymux):
        if isinstance(backend := pane.process.backend, PosixBackend) and not pane.process.suspended:
            backend.resume_reading()
    pymux.jobs.resume_reading()


def carried(pymux: Pymux) -> list[int]:
    "Every fd that crosses the exec. Nothing else may be inheritable."
    fds = []
    for pane in panes_of(pymux):
        backend = getattr(pane.process, "backend", None)
        if isinstance(backend, PosixBackend) and backend.master is not None:
            fds.append(backend.master)
    for job in pymux.jobs.listing():
        if not job.is_done and job.backend is not None:
            fds.extend(fds_of(job))
    listener = pymux.listener
    if isinstance(listener, PosixSocketListener):
        fds.append(listener.socket.fileno())
    fds += pymux.wayland.carried()
    return fds


def _exec(argv: list[str], fds: list[int]) -> None:
    "Become `argv`, with `fds` open in it. Returns only by raising."
    logger.info("The exec carries fds %s.", " ".join(map(str, sorted(fds))))
    _flush_logs()
    for fd in fds:
        os.set_inheritable(fd, True)
    try:
        os.execv(argv[0], argv)
    except OSError as error:
        for fd in fds:
            os.set_inheritable(fd, False)
        logger.exception("The exec of %s failed after the caller was told it worked.", argv[0])
        raise CommandException("%s: %s" % (argv[0], error.strerror))


def sessions_of(snapshot: Path) -> Path:
    """
    Where the clients' sessions go beside a snapshot. A file of their
    own, because they are taken last, after the snapshot is whole.
    """
    return snapshot.with_name(snapshot.name + ".sessions")


def _write_private(path: Path, data: bytes | None) -> None:
    "Write `data` to `path`, 0600: unread messages hold screens. None writes nothing."
    if data is None:
        return
    with open(path, "wb", opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
        out.write(data)


def _read_sessions(snapshot: Path) -> bytes | None:
    "The sessions written beside `snapshot`, checked: none when an older build wrote it."
    path = sessions_of(snapshot)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        read_handover(data)
    except ValueError as error:
        raise SnapshotError("the clients' sessions in %s: %s" % (path, error)) from error
    return data


def _flush_logs() -> None:
    for one in log.LOGGERS:
        for handler in one.handlers:
            handler.flush()


def log_arguments() -> list[str]:
    "The log file this process writes, for the next image to write too."
    logfile = log._logfile
    return ["--log", str(logfile)] if logfile is not None else []


def check(path: str, close_windows: bool = False) -> None:
    """
    The check, in the new build: raise when it cannot run the server
    `path` describes. Every module of pymux imports, and the snapshot
    loads into a server that adopts nothing and starts nothing.
    """
    _import_everything()
    from .main import Pymux

    async def load_it() -> None:
        # In a loop, because a job's `done` is an event.
        pymux = Pymux()
        load(pymux, path)
        _read_sessions(Path(path))
        if not close_windows:
            _refuse_the_compositors(pymux)

    try:
        anyio.run(load_it)
    except Exception:
        # The reason is the last line the caller shows. A finalizer at
        # shutdown printed after it otherwise.
        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)


def _refuse_the_compositors(pymux: Pymux) -> None:
    "A compositor this build cannot adopt: its windows would end. `-W` closes them on purpose."
    from ..wayland import wayland

    for child in pymux.wayland.children:
        inherited = child.inherited
        if inherited is None or not inherited.holds_windows():
            continue
        version = inherited.compositor.version
        if not wayland.speaks(version):
            raise SnapshotError(
                "this build cannot adopt the Wayland compositor %d, which speaks version %d, so %d windows would"
                " close; upgrade-server -W closes them" % (child.number, version, len(inherited.panes))
            )


def _import_everything() -> None:
    "Import every module of pymux, so a build that cannot is refused before the exec."
    import pymux

    def failed(name: str) -> None:
        error = sys.exc_info()[1]
        if not _optional(error):
            raise RuntimeError("%s does not import" % (name,)) from error

    for module in pkgutil.walk_packages(pymux.__path__, "pymux.", onerror=failed):
        if module.name.rsplit(".", 1)[-1] == "__main__":
            continue
        try:
            importlib.import_module(module.name)
        except Exception as error:
            if not _optional(error):
                raise RuntimeError("%s does not import" % (module.name,)) from error


def _optional(error: BaseException | None) -> bool:
    "A module missing that is no part of this build."
    return isinstance(error, ModuleNotFoundError) and error.name is not None and error.name.split(".")[0] not in OURS


def resume(path: str) -> None:
    """
    Serve again, in the new build, from the snapshot the old one wrote.

    The configuration file is read first, and it says the server's
    options, the session defaults, the key bindings and the hooks, but
    for those a person set while the old server ran: the snapshot holds
    those, and they win. Lillecarl/pyterm#969, Lillecarl/pyterm#970.
    """
    from .main import Pymux

    introspect.note_for_a_crash("resuming from the snapshot %s, which is kept" % (path,))
    started = time.monotonic()
    try:
        pymux = Pymux()
        # Until `start`: a compositor started before the load would wait
        # for the path the carried one holds.
        pymux.wayland.paused = True
        server = read_server(path)
        pymux.source_files = source_files_of(server)
        pymux.socket_name = server["socket_name"]
    except Exception as error:
        _crashed(error, started)
        raise SystemExit(1)

    async def resumed() -> None:
        answer = pymux.configure()
        if answer is not None:
            await answer
        # A configuration file may make a window, and the snapshot's
        # sessions replace whatever it made.
        strays = list(pymux.panes_by_id.values())
        listener = load(pymux, path, Inherited())
        if listener is None:
            raise SnapshotError("the snapshot names no listening socket")
        pymux.serving.adopt_listener(listener)
        # Nothing this server forks from here on may get one.
        for fd in carried(pymux):
            os.set_inheritable(fd, False)
        pymux.serving.serve_listener(_read_sessions(Path(path)))
        for pane in strays:
            pane.process.kill()
        await start(pymux)
        Path(path).unlink(missing_ok=True)
        sessions_of(Path(path)).unlink(missing_ok=True)
        introspect.note_for_a_crash(None)
        logger.info("Resumed %d panes from %s.", len(pymux.panes_by_id), path)

    # A failure in `resumed` ends the server, and `run_server` writes
    # the crash report, which names the snapshot.
    pymux.serving.run_server(resumed)


def _crashed(error: BaseException, started: float) -> None:
    "A crash before `run_server` could write its own report."
    report = introspect.write_crash_report(error, started)
    logger.critical("Resuming failed: %r. The report is %s.", error, report, exc_info=error)
    _flush_logs()


def welcome_back(pymux: Pymux, client_state: ClientState, client_id: str) -> None:
    """
    Give a client that attaches again after `upgrade-server` the
    view and the settings it left with. A record names ids, and one
    whose session or window has gone since is skipped.
    Lillecarl/pyterm#411.
    """
    record = pymux.returning_clients.pop(client_id, None) if client_id else None
    if record is None:
        return
    sessions = {session.session_id: session for session in pymux.sessions}

    app = client_state.app
    for session_id, (active_id, previous_id) in record["windows"].items():
        session = sessions.get(session_id)
        if session is None:
            continue
        arrangement = session.arrangement
        windows = {window.window_id: window for window in arrangement.windows}
        if active_id in windows:
            arrangement._active_window_for_cli[app] = windows[active_id]
        if previous_id in windows:
            arrangement._window_history_for_cli[app] = [windows[previous_id]]

    for name, value in record["settings"].items():
        setattr(client_state, name, value)
    for name, value in record["options"].items():
        setattr(client_state.options, name, value)
    pymux.terminals.sync_color_bases()
    if record.get("connected") is not None:
        client_state.client.created = record["connected"]

    session = sessions.get(record["session_id"])
    if session is not None:
        client_state.session = session
    client_state.previous_session = sessions.get(record["previous_session_id"])
    client_state.sync_focus()
    if record.get("modes"):
        # The view is back already; a mode that cannot open again
        # must not cost the person the attach.
        try:
            client_state.take_modes(record["modes"])
        except Exception:
            logger.exception("Could not open again what a returning client was in the middle of.")
    # A client that was on a mirrored session goes back once its link's tree brings it.
    pymux.peers.return_clients()
    pymux.invalidate(Woke.SESSION_CHANGED)
