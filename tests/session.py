"""
A server with clients attached to it, the two ways a client arrives.

A measurement that drives pymux needs a server, a client and a way to
type at it. There are two ways a client arrives, and a driver should
not be able to tell them apart:

**in-process**: `Pymux.add_client`, with no socket, no
`ServerConnection` and no tasks. It covers the panes, the screens, the
windows and the layout, which is where the objects and the bytes are.

**connection**: a real `ServerConnection` over the queues of
`pipes.memory`, which is the transport of `pymux integrated`. Its
background tasks, its `ClientInput` and the `ClientState` the server
makes for it are all the real ones, and a detach is what a person
walking away is -- the client end closes and the server tears its side
down. Lillecarl/pyterm#228.

`what_leaks.py` drives both and asks what survived. `count_turns.py`
drives the connection route and counts what the event loop did.

`create_session` is the plain session on top of the in-process route:
one client, one window, the shape most tests want. A coroutine test
runs on anyio's pytest plugin, which `anyio_mode` turns on.
"""

from __future__ import annotations

import contextvars
import io
import sys
import time
import weakref
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

import anyio
from fairclock import Deadline
from libpymux.wire import encode_json
from prompt_toolkit.application.current import create_app_session, set_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output

from pymux.connection.known_terminals import Identity, identify
from pymux.connection.server import ServerConnection
from pymux.connection.terminal_answers import TerminalAnswers
from pymux.core.environment import take_environment_from
from pymux.core.main import Pymux
from pymux.core.meters import Meter
from pymux.graphics.graphics import ClientGraphics
from pymux.keys.keys import KittyVt100Parser
from pymux.pipes.memory import connect_in_memory
from pymux.style.colors import ColorDetection, DefaultColors


class _NoPipe:
    "The transport of a stub: it never falls behind and carries nothing."

    holds_frames_while_behind = False
    outstanding = 0
    bytes_in = 0
    bytes_out = 0


class _NoClipboard:
    "A terminal that never answers a clipboard query."

    async def read(self, selection: str = "c") -> str | None:
        return None


class _NoPacing:
    "A client whose terminal never answers a status report."

    waits_for_terminal = False
    frame_held = False


class _NoReplies:
    "A terminal that answered nothing, by the rules of `TerminalReplies`."

    kitty_source_flags = 0
    extra_cursors = False
    kitty_clipboard = False
    focused = None

    def __init__(self, client: Client) -> None:
        self.client = client
        self.terminal_said = TerminalAnswers()
        self.notification_closes = False
        self.notification_osc = None

    @property
    def identity(self) -> Identity:
        "The same rule as `TerminalReplies.identity`."
        return identify(self.client.graphics.terminal_version, self.client.colors.term)


class _Transport:
    """
    What production reads of the `ServerConnection` under a stub
    client: its name, its size, a pipe that moved no bytes, and a way
    to leave.
    """

    closed = False
    peer = None

    def __init__(self, client: Client, pymux) -> None:
        self.client: Client | None = client
        #: The server to leave, for `detach_and_close`. A stub built
        #: without one cannot be detached, which is every stub that
        #: nothing detaches. Lillecarl/pyterm#337.
        self._pymux = pymux
        self.pipe_connection = _NoPipe()
        self.size = DEFAULT_SIZE
        self.rate_down = Meter(lambda: 0)
        self.rate_up = Meter(lambda: 0)

    @property
    def name(self) -> str:
        "The same rule as `ServerConnection.name`."
        client = self.client
        if client is None or not client.ttyname:
            return ""
        return "%s:%s" % (client.hostname or "?", client.ttyname)

    def detach_and_close(self, hang_up: bool = False) -> None:
        """
        What `ServerConnection.detach_and_close` does that a test can
        see: the client leaves the server.

        The real one also ends the application and closes two pipes,
        and neither exists here. `hang_up` is the `attach -x` packet,
        which needs a transport to arrive over and so is judged in
        `test_the_others_are_hung_up.py`. Lillecarl/pyterm#349.
        """
        if self._pymux is not None:
            self._pymux.remove_client(self)

    def send_packet(self, packet):
        pass


class Client:
    """
    What `Pymux` asks a client's role for, and nothing else.

    A key press invalidates, and an invalidate tells every client about
    the pointer and the keyboard, so a stub that a test feeds keys
    through needs both methods here; the tests that press no key never
    call them. This is the one such stub, and every in-process session
    in the suite builds one.
    """

    pointer_shape = None
    #: No mouse report ever arrives, and no shape ever goes out.
    pointer_cell = None
    pointer_shape_sent = ""

    #: What a client on a unix socket reports: it holds no SSH
    #: connection, so it can forward nothing and has nothing to list.
    #: A test that wants the other answer sets them.
    #: Lillecarl/pyterm#438.
    can_forward = False
    #: A tuple, because a class attribute every stub shares must not be
    #: something a test can append to.
    forwards: tuple = ()
    #: A terminal, not a `pymux web` page. Lillecarl/pyterm#1093.
    web_page = False

    def __init__(
        self,
        hostname: str = "",
        environment: dict | None = None,
        pymux=None,
        ttyname: str = "",
    ) -> None:
        self.hostname = hostname
        #: What `detach-client -t` selects this client by, built the
        #: way `ServerConnection.name` builds it.
        #: Lillecarl/pyterm#337.
        self.ttyname = ttyname
        self.created = time.time()
        self.activity = self.created
        #: What a client reports of the machine it runs on.
        #: Lillecarl/pyterm#273.
        self.environment = environment or {}
        #: What the terminal at the other end said it draws with. A
        #: stub answers nothing, which is what a terminal that never
        #: replied is. Lillecarl/pyterm#225.
        self.default_colors = DefaultColors()
        #: The graphics of a terminal that answered no query: no
        #: protocol, no cell size. It writes nowhere. Lillecarl/pyterm#728.
        self.graphics = ClientGraphics(lambda data: None, lambda: None)
        # What a `ClientRole` holds that production reads, each as a
        # client that never answered.
        self.colors = ColorDetection()
        self.replies = _NoReplies(self)
        self.recording = None
        self.client_id = ""
        self.pid = 0
        self.starts_browsers = False
        # As every pymux client of this build says it does.
        self.saves_files = True
        self.pacing = _NoPacing()
        self.pointer_fraction = (0.5, 0.5)
        self.clipboard = _NoClipboard()
        self.connection = _Transport(self, pymux)

    def set_pointer_shape(self, shape):
        return False

    def forward_osc(self, sequence):
        pass

    def set_progress(self, progress):
        "What `ClientRole.set_progress` was given last."
        self.progress = progress

    def set_program_status(self, records):
        pass

    def tell_options(self):
        "A stub keeps no options between attaches. Lillecarl/pyterm#959."


#: The size a temporary client reports. Nothing draws in it; a window that
#: sizes itself by the latest client must never read it.
DEFAULT_SIZE = Size(rows=24, columns=80)

#: The machine an attached client says it runs on. **Not the machine
#: the test runs on**, so a server that answered `gethostname()` by
#: itself would fail rather than pass by accident. Lillecarl/pyterm#289.
OTHER_MACHINE = "buildbox-3"

#: A command whose pane ends at once and holds a real screen while it
#: lives. The window the plain sessions make runs it.
NOTHING = "%s -c pass" % (sys.executable,)

#: How many times an attach asks before its five seconds count: a
#: thousand turns is five seconds of a loop that runs freely. Under
#: the gate's load the attach's time ran out before the server had a
#: turn, in pymux-busy, pymux-turns and test_kitty_frames.
#: Lillecarl/pyterm#623.
ATTACH_POLLS = 1000


class _Sink(io.TextIOBase):
    """
    Somewhere for a client's output to go.

    A real client writes to a socket and forgets. An `io.StringIO`
    would keep every byte the renderer ever wrote, and a leak check
    would read it as the largest leak in the run.
    """

    def write(self, data: str) -> int:
        return len(data)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return True


class Session(NamedTuple):
    """
    What a driver drives: a server, a way in, a way out, and what it
    made.

    There are two of these, one per route, and a driver cannot tell
    them apart. Everything a driver does is the same either way, which
    is the point: the difference between the routes is the transport
    and nothing else. A fault that only one route has shows up as the
    same work passing on one and failing on the other.
    """

    #: The server.
    pymux: Any

    #: `await attach(name, size, hostname=..., environment=...)` -> the
    #: client state and its size. The hostname and the environment are
    #: what the client says about the machine it runs on.
    attach: Callable

    #: `await detach(state)`: what a person walking away does.
    detach: Callable

    #: `typed(state, text)`: what a person at that client's keyboard
    #: types. The connection route writes the packet a real client
    #: writes; the in-process route has no packets, so it feeds the
    #: pipe input that the client's application reads.
    typed: Callable

    #: `create_command(text)`: a command over a connection of its own, the
    #: way a pane's CLI sends one. The server runs it under the
    #: temporary client it makes for such a command, and what that connection
    #: received comes back: the packets of the answer, and nothing a
    #: browser was meant to read.
    command: Callable

    #: `watch(name, obj)` -> obj, remembered by a weak reference.
    watch: Callable

    #: Every watched object, by name.
    watched: dict[str, weakref.ref | None]


def _watcher(watched: dict) -> Callable:
    "A `watch` that remembers into this dictionary."

    def watch(name, obj):
        try:
            watched[name] = weakref.ref(obj)
        except TypeError:
            # Not every object takes a weak reference. One that does
            # not cannot be watched, and saying so is better than
            # pretending it passed.
            watched[name] = None
        return obj

    return watch


async def once(question, seconds: float, complaint: str | Callable[[], str], polls: int = 0):
    """
    Wait for something the loop has to do first, or say it never did.

    A callable `complaint` is asked at the deadline, so it can name
    what the state was then.

    `polls` says the wait gives up only after it asked that many times
    as well. A loop starved by a loaded machine asks rarely, and its
    time runs out while the server never had a turn to answer; a loop
    that runs freely asks a thousand times in five seconds, so a real
    "never" still fails in the time. Lillecarl/pyterm#623.

    `seconds` is fair time: what this process waited for a CPU does not
    count. Lillecarl/pyterm#1000.
    """
    deadline = Deadline(seconds)
    asked = 0
    while not deadline.passed() or asked < polls:
        answer = question()
        if answer:
            return answer
        asked += 1
        await anyio.sleep(0.005)
    raise SystemExit(complaint if isinstance(complaint, str) else complaint())


@asynccontextmanager
async def in_this_process(pymux=None):
    """
    A session whose clients are attached with `Pymux.add_client`.

    No socket and no `ServerConnection`: this is the route that a test
    takes and the one the server takes for nobody. It covers the
    panes, the screens, the windows and the layout, which is where the
    objects and the bytes are.

    It still runs in `Pymux.running`, because that is the scope a
    server serves in: the task group and the clock. A route that made
    its own would be a route that is not the server.
    Lillecarl/pyterm#89.
    """
    pymux = pymux if pymux is not None else Pymux()
    # The clock a screen shows is pinned, so no test races the minute
    # it runs in. This is what test-mode is for. A Pymux a caller
    # brought is the caller's to pin.
    pymux.options.test_mode = True
    watched: dict[str, weakref.ref | None] = {}
    watch = _watcher(watched)

    with create_pipe_input() as pipe:
        # The parser the server puts on a client's input. It is the one
        # that reads the key encoding of the kitty keyboard protocol,
        # so a test that feeds bytes has to have it, and a driver
        # cannot tell the routes apart without it. See
        # `pymux.connection.client_io.ClientInput`.
        pipe.vt100_parser = KittyVt100Parser(pipe._buffer.append)

        # A terminal apiece, so two attached clients have two names.
        # A real one never reuses a path a live client holds either.
        ttys = iter("/dev/pts/%d" % number for number in range(1, 1000))

        async def attach(name, size, hostname=OTHER_MACHINE, environment=None, ttyname=None):
            output = Vt100_Output(stdout=_Sink(), get_size=lambda: size)
            state = pymux.add_client(
                output=output,
                input=pipe,
                color_depth=ColorDepth.DEPTH_8_BIT,
                client=Client(
                    hostname,
                    environment,
                    pymux,
                    next(ttys) if ttyname is None else ttyname,
                ),
            )
            # The first window, before the test looks: attaching is what
            # gave a server with no window one, and `add_client` no
            # longer does that by itself. Under this client's
            # application, so the new pane is focused where it looks.
            # In a session of its own, as the server's connections are:
            # two attaches at once would save and restore each other's
            # application. Lillecarl/pyterm#232.
            with create_app_session(), set_app(state.app):
                await pymux.startup()
            # The socket route takes these from the `start-gui` packet.
            # This route has no packet, so the attach is here.
            # Lillecarl/pyterm#273.
            take_environment_from(pymux, state)
            watch("%s client" % name, state)
            watch("%s application" % name, state.app)
            watch("%s layout manager" % name, state.layout_manager)
            return state, size

        async def detach(state):
            pymux.remove_client(state.client.connection)

        def typed(state, text):
            state.app.input.send_text(text)

        def create_command(text):
            """
            A command under the temporary client of a socket, the way the
            server runs one that arrived from a pane. The client state
            it made comes back, so a test can ask what the command did
            to it before it is taken away.
            """
            output = Vt100_Output(stdout=_Sink(), get_size=lambda: DEFAULT_SIZE)
            state = pymux.add_client(
                output=output,
                input=pipe,
                color_depth=ColorDepth.DEPTH_8_BIT,
                client=Client(),
                temporary=True,
            )
            watch("command client", state)
            try:
                with set_app(state.app):
                    pymux.handle_command(text)
            finally:
                pymux.remove_client(state.client.connection)
            return state

        async with pymux.running():
            try:
                yield Session(pymux, attach, detach, typed, create_command, watch, watched)
            finally:
                pymux.stop()


def _window_count(pymux) -> int:
    return sum(len(session.arrangement.windows) for session in pymux.sessions)


@asynccontextmanager
async def create_session(pymux=None, window=NOTHING):
    """
    A server with one client and one window, the plain session.

    The window runs `NOTHING` before the client arrives, so the client
    attaches to it the way a person's terminal attaches to a running
    one. `window=None` skips it, for a test that counts windows
    itself. It yields the server and the client state; a driver that
    wants to type, run a command or hold two clients uses
    `in_this_process` instead.
    """
    async with in_this_process(pymux) as session:
        if window is not None:
            await session.pymux.panes.create_window(window)
        state, _size = await session.attach("the client", DEFAULT_SIZE)
        yield session.pymux, state


@asynccontextmanager
async def over_connection(pymux=None, read_packet=None):
    """
    A session whose clients attach the way a real one does.

    The transport is `pipes.memory`, which is what `pymux integrated`
    uses: two queues rather than a unix socket. Everything else of the
    socket route is the real thing -- the `ServerConnection`, its
    background tasks, its `ClientInput` and the `ClientState` the
    server makes for it -- and none of an operating system's is, so
    this runs in a build sandbox. Lillecarl/pyterm#228.

    Three things live here that the other route never makes, and each
    one could keep a client alive after it detached:

    - `ServerConnection._tasks`, the background coroutines. A task that
      never finishes keeps its connection.
    - `Pymux._client_states`, keyed by the client's role, and
      `Pymux.connections`, holding the connection.
    - The `ClientInput` pipe input, whose parser holds callbacks back
      into the connection.

    A detach here is what a person walking away is: the client end
    closes, the server's read of it ends, and the server tears its side
    down. Nothing calls `remove_client` by hand.

    **Somebody has to take the packets off the queue.** The queue of a
    memory connection has no limit, so a client that never reads is a
    growing list of every frame the server ever drew. `read_packet`
    is called with each one, from the task that takes it; nobody has to
    draw them, and a caller that wants to know when a frame arrived
    reads the moment there. It defaults to dropping them.
    """
    pymux = pymux if pymux is not None else Pymux()
    # The clock a screen shows is pinned, so no test races the minute
    # it runs in. This is what test-mode is for. A Pymux a caller
    # brought is the caller's to pin.
    pymux.options.test_mode = True
    watched: dict[str, weakref.ref | None] = {}
    watch = _watcher(watched)

    #: The client half of each attached client, by the id of its state:
    #: the end of the connection it reads, and the task that drains it.
    ends: dict = {}

    #: The same, for the connections of commands: each one closes
    #: itself when its command answers, and its drain waits on a queue
    #: that will never fill again.
    command_ends: list = []

    # A terminal apiece, so two attached clients have two names.
    ttys = iter("/dev/pts/%d" % number for number in range(1, 1000))

    async def drain(end, scope) -> None:
        # The scope dies with the drain, and the drain with the
        # scope: detaching cancels it, and a cancelled scope ends the
        # read it waits in. `CancelScope.cancel` is the sync call
        # `Task.cancel` was.
        with scope:
            while True:
                try:
                    packet = await end.read()
                except Exception:
                    return
                if read_packet is not None:
                    read_packet(packet)

    async def attach(
        name,
        size,
        hostname=OTHER_MACHINE,
        environment=None,
        ttyname=None,
        client_options=None,
        pings=False,
        read_only=False,
        frames=False,
        codecs=(),
        shows=False,
        paced=False,
        forwards=False,
    ):
        """
        `forwards` is what `SshClient` says and no other client does:
        it came over SSH, so it can forward a port and is on another
        machine. Lillecarl/pyterm#438, Lillecarl/pyterm#745.

        `paced` says its terminal answers a status report, which the
        test answers itself with `typed`. Lillecarl/pyterm#261.

        `read_only` is `pymux attach -r`: the flag rides on the
        `start-gui` packet, so this is the only route that can ask for
        it the way a person does. Lillecarl/pyterm#469.

        `frames` offers msgpack and window frames as raw pixels, as a
        real client does; the packets this client reads stay dicts.
        Lillecarl/pyterm#636. `codecs` are the ones it says it decodes.
        Lillecarl/pyterm#641. `shows` says it answers each frame with
        `frame-shown`, which the test sends itself. Lillecarl/pyterm#643.

        `pings` says this client answers the server's ping, which is
        what lets the server drop it for not answering
        (Lillecarl/pyterm#448). It is off by default because nothing
        here answers one: a test that turns it on is a test about
        being dropped.
        """
        server_end, client_end = connect_in_memory()
        # The first client's `startup` makes a window even when there is
        # one, so an attach that runs it waits for that window too.
        starts = not pymux._startup_done
        windows_before = _window_count(pymux)

        # A context of its own, which is what both real routes do:
        # `connection_cb` for the socket and `run_integrated` for the
        # queues. A `prompt_toolkit.Application` becomes active in it.
        context = contextvars.copy_context()
        connection = context.run(lambda: ServerConnection(pymux, server_end))

        # The transport holds the connection, and the transport is
        # this function. Both real routes do this line.
        pymux.connections.append(connection)

        watch("%s connection" % name, connection)

        draining = anyio.CancelScope()
        pymux.tasks.start_soon(drain, client_end, draining)

        # What `client/terminal.py` sends when it attaches, in the
        # order it sends it.
        client_end.write_nowait(encode_json({"cmd": "size", "data": [size.rows, size.columns]}))
        client_end.write_nowait(
            encode_json(
                {
                    "cmd": "start-gui",
                    "detach-others": False,
                    "read-only": read_only,
                    "color-depth": ColorDepth.DEPTH_8_BIT,
                    "term": "xterm-256color",
                    "colorterm": "",
                    "hostname": hostname,
                    "environment": environment or {},
                    "ttyname": next(ttys) if ttyname is None else ttyname,
                    "pid": 4242,
                    # What a client's own configuration file and its
                    # command line said about it. Lillecarl/pyterm#225,
                    # Lillecarl/pyterm#342.
                    "client-options": client_options or [],
                    "pings": pings,
                    "paced": paced,
                    "forwards": forwards,
                    # Every pymux client of this build says it.
                    "saves-files": True,
                    "data": "",
                    **({"wire": ["msgpack"], "frames": True, "codecs": list(codecs), "shows": shows} if frames else {}),
                }
            )
        )

        state = await once(
            lambda: connection.client.state if connection.client is not None else None,
            5.0,
            "the server never made a client for this connection",
            polls=ATTACH_POLLS,
        )
        # The first window is made by the client's `startup`, on a later
        # turn. Under load a command sent at once found no window and
        # its format raised, or renamed a window the test made before
        # the attach instead of the startup's.
        await once(
            lambda: (
                state.session.arrangement.get_active_window() is not None
                and (not starts or _window_count(pymux) > windows_before)
            ),
            5.0,
            "the server never made its first window",
            polls=ATTACH_POLLS,
        )
        ends[id(state)] = (client_end, draining)

        watch("%s client" % name, state)
        watch("%s client role" % name, state.client)
        watch("%s connection input" % name, state.client.pipeinput)
        watch("%s application" % name, state.app)
        watch("%s layout manager" % name, state.layout_manager)
        return state, size

    async def detach(state):
        """
        Close the client end, and wait for the server to finish.

        The read loop of the connection wakes with a broken pipe, which
        is what `detach_and_close` is for. Waiting for it is the same
        rule a pane's teardown holds: the freeing happens on the loop,
        and a check that looked before it finished would call every
        connection a leak.
        """
        connection = state.client.connection
        client_end, draining = ends.pop(id(state))

        client_end.close()
        await once(
            lambda: connection.closed,
            5.0,
            "the connection never closed after its client went",
        )

        # **And then wait for the work it started.** `close_connection`
        # asks the application to exit and cancels the tasks of the
        # connection, and both of those are requests: the application
        # stops on a later turn of the loop, not on this one. Until it
        # has, it is still the current application of its context, and
        # it holds the layout, which holds every pane's widget. A check
        # that looked here would report the whole session as a leak.
        await once(
            lambda: not connection._tasks,
            5.0,
            "the connection still had background work after it closed",
        )

        # Nothing puts an end marker on the queue this reads, so the
        # drain is waiting on a queue that will never fill again.
        draining.cancel()

    def typed(state, text):
        client_end, _draining = ends[id(state)]
        client_end.write_nowait(encode_json({"cmd": "in", "data": text}))

    async def create_command(text, pane_id=None, environment=None):
        """
        A command over a connection of its own, the way a pane's CLI
        sends one. The packets that connection's client end received
        come back, so a test can say that nothing meant for a browser
        went there. `environment` is what the CLI says it runs with.
        """
        server_end, client_end = connect_in_memory()

        # A context of its own, for the reason `attach` gives.
        context = contextvars.copy_context()
        connection = context.run(lambda: ServerConnection(pymux, server_end))
        pymux.connections.append(connection)
        watch("command connection", connection)

        got: list = []

        async def drain_command(scope) -> None:
            with scope:
                while True:
                    try:
                        packet = await client_end.read()
                    except Exception:
                        return
                    got.append(packet)

        draining = anyio.CancelScope()
        pymux.tasks.start_soon(drain_command, draining)
        command_ends.append((client_end, draining))

        packet = {"cmd": "run-command", "data": text, "pane_id": pane_id}
        if environment is not None:
            packet["environment"] = environment
        client_end.write_nowait(encode_json(packet))
        return got

    async with pymux.running():
        try:
            yield Session(pymux, attach, detach, typed, create_command, watch, watched)
        finally:
            for client_end, draining in ends.values():
                client_end.close()
                draining.cancel()
            for client_end, draining in command_ends:
                client_end.close()
                draining.cancel()
            ends.clear()
            command_ends.clear()
            pymux.stop()


#: The routes a client can arrive over, by the name a knob takes.
ROUTES = {
    "in-process": in_this_process,
    "connection": over_connection,
}


def routes(chosen: str, knob: str) -> list:
    "The routes a run covers, by name. Empty means all of them."
    if not chosen:
        return list(ROUTES.items())
    if chosen not in ROUTES:
        raise SystemExit("%s is one of %s, not %r" % (knob, ", ".join(sorted(ROUTES)), chosen))
    return [(chosen, ROUTES[chosen])]
