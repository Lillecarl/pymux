"""
Forwarded ports over the `ssh://` client. Lillecarl/pyterm#438.

The spelling is judged on its own, because it is pure. The table is
judged against a real asyncssh server and a real echo server: a forward
passes when bytes written to the listening port come back changed, so
nothing passes by writing to itself.

**The echo answers in upper case on purpose.** A forward that quietly
loops back to the caller would return the same bytes, and a test that
only checked "something came back" would pass on it.
"""

from __future__ import annotations

import shlex
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import anyio
import pytest
from anyio.abc import SocketAttribute
from fairclock import anyio as fair_anyio
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Size
from session import once, over_connection
from test_ssh_client import create_ssh_server, live_servers

from pymux.answer import Answer
from pymux.client import ssh_requests
from pymux.client.forwards import Forwards, Where
from pymux.client.socks import Reply
from pymux.client.ssh import SshClient
from pymux.client.ssh_requests import forward_asked, forward_url_asked, open_asked, reap_forwards
from pymux.commands import list_forwards as list_forwards_command
from pymux.core.forwarding import (
    ANY_PORT,
    LOOPBACK,
    SOCKS,
    BadForward,
    Direction,
    Forward,
    Loopback,
    loopback_of,
    loopback_port,
    parse_forward,
    parse_listen,
    parse_socks,
    the_far_side_may_narrow,
    with_port,
)

SIZE = Size(rows=24, columns=80)

# ----------------------------------------------------------------------
# The spelling.


def test_three_parts_listen_on_loopback():
    """
    **The default is loopback, never every interface.** openssh
    defaults the same way: a forward reaches a service that chose to
    listen on loopback, and putting it on a laptop's wifi address
    publishes it to whoever else is on that network.
    """
    forward = parse_forward(Direction.LOCAL, "8080:localhost:3000")

    assert forward.listen_host == LOOPBACK
    assert forward.listen_port == 8080
    assert forward.dest_host == "localhost"
    assert forward.dest_port == 3000


def test_four_parts_name_where_to_listen():
    forward = parse_forward(Direction.REMOTE, "0.0.0.0:9222:localhost:9222")

    assert forward.listen_host == "0.0.0.0"
    assert forward.listen_port == 9222


def test_an_empty_listen_host_is_still_loopback():
    "`:8080:localhost:3000` names no address, so it is not every address."
    assert parse_forward(Direction.LOCAL, ":8080:localhost:3000").listen_host == LOOPBACK


def test_zero_asks_for_any_port():
    assert parse_forward(Direction.LOCAL, "0:localhost:3000").listen_port == ANY_PORT


@pytest.mark.parametrize(
    "spec",
    [
        "8080",
        "8080:localhost",
        "a:b:c:d:e",
        "8080:localhost:nonsense",
        "70000:localhost:3000",
        "8080::3000",
    ],
)
def test_a_spelling_that_cannot_be_read_says_so(spec):
    "Every one of these used to be a forward that silently did nothing."
    with pytest.raises(BadForward):
        parse_forward(Direction.LOCAL, spec)


def test_only_a_remote_bind_off_loopback_may_be_narrowed():
    """
    `GatewayPorts` governs the remote listener and nothing else, so a
    `-L` and a loopback `-R` are exactly what they say.
    """
    assert the_far_side_may_narrow(parse_forward(Direction.REMOTE, "0.0.0.0:22:h:22"))
    assert not the_far_side_may_narrow(parse_forward(Direction.REMOTE, "22:h:22"))
    assert not the_far_side_may_narrow(parse_forward(Direction.LOCAL, "0.0.0.0:22:h:22"))


# ----------------------------------------------------------------------
# The URL a pane printed. Lillecarl/pyterm#439.


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:3000/", ("localhost", 3000)),
        ("http://127.0.0.1:8080", ("127.0.0.1", 8080)),
        ("https://localhost:8443/app?x=1#y", ("localhost", 8443)),
        ("http://[::1]:5000/", ("::1", 5000)),
        ("ws://localhost:9222/devtools", ("localhost", 9222)),
        # No port, so the scheme says which one.
        ("http://localhost/", ("localhost", 80)),
        ("https://localhost/", ("localhost", 443)),
        # Not this machine's business.
        ("https://example.com/", None),
        ("https://example.com:8080/", None),
        # Nothing to forward: no scheme that implies a port, and none given.
        ("file:///tmp/page.html", None),
        ("mailto:someone@localhost", None),
        ("localhost:3000", None),
        # A netloc that is not a netloc.
        ("http://localhost:nonsense/", None),
    ],
)
def test_only_a_loopback_url_names_a_port_to_forward(url, expected):
    """
    **The answer is `None` for nearly every URL**, and it has to be: a
    forward binds a port on the machine somebody is sitting at, and an
    ordinary web address needs none.
    """
    assert loopback_port(url) == expected


AWS_LOGIN = (
    "https://eu-north-1.signin.aws.amazon.com/v1/authorize?response_type=code&state=1bd30cea"
    "&redirect_uri=http%3A%2F%2F127.0.0.1%3A46747%2Foauth%2Fcallback&code_challenge=saX3hW4"
)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:3000/", Loopback("localhost", 3000, movable=True)),
        # `aws login`: the page is AWS's, the redirect at its end is the CLI's.
        (AWS_LOGIN, Loopback("127.0.0.1", 46747, movable=False)),
        ("https://accounts.example.com/o?redirect_uri=http://localhost:8085/", Loopback("localhost", 8085, False)),
        # The URL's own loopback address comes first.
        ("http://localhost:3000/?next=http://localhost:4000/", Loopback("localhost", 3000, True)),
        ("https://example.com/?next=https://example.org/", None),
        ("https://example.com/?host=localhost&port=8080", None),
        ("https://example.com/", None),
    ],
)
def test_a_loopback_url_in_the_query_names_a_port_that_stays(url, expected):
    "A sign-in page elsewhere whose redirect comes back to a CLI's listener here."
    assert loopback_of(url) == expected


def test_a_url_moves_to_the_port_that_was_free():
    "The path, the query and the fragment are the person's, so they stay."
    assert with_port("http://localhost:3000/app?x=1#y", 54321) == "http://localhost:54321/app?x=1#y"
    assert with_port("http://[::1]:5000/", 54321) == "http://[::1]:54321/"
    assert with_port("http://carl@localhost/", 8080) == "http://carl@localhost:8080/"


def test_the_listening_end_alone_names_a_forward():
    assert parse_listen("8080") == (LOOPBACK, 8080)
    assert parse_listen("0.0.0.0:8080") == ("0.0.0.0", 8080)


def test_a_forward_spells_itself_back():
    forward = parse_forward(Direction.LOCAL, "8080:localhost:3000")
    assert forward.spell() == "-L localhost:8080:localhost:3000"
    assert parse_forward(Direction.REMOTE, "9222:localhost:9222").spell().startswith("-R")


# ----------------------------------------------------------------------
# The table, against a real connection.


@asynccontextmanager
async def echoing():
    """
    A TCP server on loopback that answers in upper case.

    The change is what proves the bytes went through it: a forward that
    looped back to the caller would return them as they were sent.
    """

    async def handle(stream) -> None:
        async with stream:
            try:
                async for chunk in stream:
                    await stream.send(chunk.upper())
            except anyio.EndOfStream:
                pass

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(SocketAttribute.local_address)[1]

    # **Cancel before closing, never the other way round.** `serve` is
    # parked in `accept`, and closing the listener under it raises
    # `ClosedResourceError` out of the task group -- which fails the
    # test on the way out, after its body passed.
    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(listener.serve, handle)
            try:
                yield port
            finally:
                tasks.cancel_scope.cancel()
    finally:
        await listener.aclose()


@asynccontextmanager
async def pushing():
    """
    A TCP server that sends without being asked, and keeps the
    connection open.

    What a server-sent-event stream or a live-reload channel is: the
    far side talks, the browser only listens. Nothing the caller writes
    is ever read, so a forward that only counted what it was *sent*
    would see this connection as silent.
    """

    async def handle(stream) -> None:
        async with stream:
            try:
                while True:
                    await stream.send(b"PUSHED")
                    await anyio.sleep(0.05)
            except anyio.BrokenResourceError, anyio.ClosedResourceError:
                pass

    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(SocketAttribute.local_address)[1]

    try:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(listener.serve, handle)
            try:
                yield port
            finally:
                tasks.cancel_scope.cancel()
    finally:
        await listener.aclose()


@asynccontextmanager
async def ssh_connection(**server_options):
    "An asyncssh client joined to the fake sshd of the ssh client tests."
    import tempfile

    import asyncssh

    where = Path(tempfile.mkdtemp())
    socket_path = str(where / "pymux.sock")
    server, port, client_key = await create_ssh_server(where, socket_path, allow_exec=False, **server_options)

    try:
        async with asyncssh.connect(
            "127.0.0.1",
            port=port,
            known_hosts=None,
            client_keys=[client_key],
            username="anybody",
        ) as connection:
            yield connection
    finally:
        server.close()


def _free_port() -> int:
    """
    A port nothing is listening on.

    Bound and released, which is the usual small race: nothing else in
    this check binds loopback ports, and a named port is what the
    replacing test needs to mean anything.
    """
    import socket

    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        return held.getsockname()[1]


#: What a forward with nothing behind it does to a connection. Which
#: of the three depends on how far it got: refused outright when the
#: listener is closed, and accepted-then-dropped when the listener is
#: up but the link under it is not.
_NOTHING_CAME_BACK = (anyio.BrokenResourceError, anyio.EndOfStream, OSError)


async def _spoken_through(port: int, said: bytes = b"hello") -> bytes:
    "Write to a forwarded port, and read what the echo answered."
    async with await anyio.connect_tcp("127.0.0.1", port) as stream:
        await stream.send(said)
        return await stream.receive()


async def test_a_local_forward_carries_bytes():
    """
    `-L`: the client listens here and the far sshd opens the
    destination. The whole path is exercised -- a `direct-tcpip`
    channel, the server's `connection_requested`, and the echo.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        opened = await forwards.add(
            connection,
            Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port),
        )

        assert opened.error == ""
        assert opened.port != ANY_PORT, "A bound listener has to report its port."
        assert await _spoken_through(opened.port) == b"HELLO"

        forwards.close()


async def test_a_remote_forward_carries_bytes():
    """
    `-R`: the far sshd listens and hands each connection back down the
    link, where this side opens the destination. It is what a program
    on the workstation needs to reach Chrome's CDP port on the laptop.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        opened = await forwards.add(
            connection,
            Forward(Direction.REMOTE, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port),
        )

        assert opened.error == ""
        assert opened.port != ANY_PORT
        assert await _spoken_through(opened.port) == b"HELLO"

        forwards.close()


async def test_a_refused_remote_forward_is_a_reason_and_not_a_fault():
    """
    `AllowTcpForwarding no` is what the rig does with
    `allow_forward=False`.

    **It must not raise.** A forward is opened again on every
    reconnect, and one the far side refuses would otherwise take the
    person's panes down with it. The reason lands in the table, where
    `list-forwards` shows it.
    """
    async with echoing() as echo_port, ssh_connection(allow_forward=False) as connection:
        forwards = Forwards()
        opened = await forwards.add(
            connection,
            Forward(Direction.REMOTE, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port),
        )

        assert opened.error, "A refusal has to say why."
        assert forwards.opened()[0].error == opened.error


async def test_a_refused_local_forward_opens_and_fails_per_connection():
    """
    **A `-L` forward cannot know that the far side will refuse it**, and
    this records that rather than wishing otherwise.

    The two directions ask different things. `-R` is a `tcpip-forward`
    global request, which the sshd answers at once, so a refusal is a
    failure to open. `-L` binds a port on this machine and nothing
    crosses the link until somebody connects to it -- the `direct-tcpip`
    channel is opened per connection, and that is the first moment the
    sshd can say no.

    So the listener is open and the table is clean, and every connection
    through it dies. `list-forwards` cannot show a reason here; the
    person finds out by using it. Lillecarl/pyterm#438.
    """
    async with echoing() as echo_port, ssh_connection(allow_forward=False) as connection:
        forwards = Forwards()
        opened = await forwards.add(
            connection,
            Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port),
        )

        assert opened.error == "", "A local bind does not ask the far side."

        # The refusal arrives as a reset: asyncssh accepted the
        # connection here, asked for the channel, was told no, and had
        # nothing left to do but drop what it had accepted.
        with pytest.raises(_NOTHING_CAME_BACK):
            await _spoken_through(opened.port)

        forwards.close()


async def test_the_wanted_set_comes_back_on_a_new_connection():
    """
    **The reason this class exists.** `Relink.again` builds a new
    connection and every listener of the old one dies with it. openssh
    loses its forwards there for good; this opens them again.
    """
    async with echoing() as echo_port:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port)

        async with ssh_connection() as first:
            was = await forwards.add(first, wanted)
            assert was.error == ""

        # The link is gone, so nothing comes back through the forward.
        # `SshClient._attached` closes the listeners as an attachment
        # ends, which refuses a browser outright; this test closes the
        # connection under the table, where the socket is still there
        # and has nowhere to carry to.
        with pytest.raises(_NOTHING_CAME_BACK):
            await _spoken_through(was.port)

        async with ssh_connection() as second:
            await forwards.reopen(second)
            again = forwards.opened()[0]

            assert again.error == "", again.error
            assert await _spoken_through(again.port) == b"HELLO"

            forwards.close()


async def test_a_reconnect_that_changed_nothing_says_nothing():
    "A named port comes back as itself, so there is nothing to tell."
    async with echoing() as echo_port:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port)

        async with ssh_connection() as first:
            assert (await forwards.add(first, wanted)).error == ""

        async with ssh_connection() as second:
            assert await forwards.reopen(second) == ""
            forwards.close()


async def test_a_forward_that_came_back_on_another_port_says_so():
    """
    **The case that costs a person their session otherwise.** A forward
    that asked for any free port rarely gets the same one twice, and
    whatever was pointed at the old number is pointing at nothing.
    Lillecarl/pyterm#444.
    """
    async with echoing() as echo_port:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port)

        async with ssh_connection() as first:
            was = await forwards.add(first, wanted)
            assert was.error == ""

        async with ssh_connection() as second:
            said = await forwards.reopen(second)
            now = forwards.opened()[0].port

            if now == was.port:
                pytest.skip("the operating system handed back the same port")

            assert str(now) in said, said
            assert "moved" in said, said
            forwards.close()


async def test_a_forward_that_could_not_come_back_says_why():
    "A port taken while the link was down is a reason, not a silence."
    async with echoing() as echo_port:
        forwards = Forwards()
        port = _free_port()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", port, "127.0.0.1", echo_port)

        async with ssh_connection() as first:
            assert (await forwards.add(first, wanted)).error == ""

        # What `SshClient._attached` does as the attachment ends. The
        # listeners are this table's own, so the link going does not
        # free the port by itself.
        forwards.close()

        # Somebody else took it while the link was down.
        squatter = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=port)
        try:
            async with ssh_connection() as second:
                said = await forwards.reopen(second)

                assert "Could not forward" in said, said
                assert str(port) in said, said
        finally:
            await squatter.aclose()


async def test_a_forward_that_is_removed_does_not_come_back():
    "Removing stops the wanting, so the next reconnect does not undo it."
    async with echoing() as echo_port:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port)

        async with ssh_connection() as first:
            await forwards.add(first, wanted)
            assert len(forwards) == 1

            gone = forwards.remove(Where(Direction.LOCAL, "127.0.0.1", ANY_PORT))
            assert gone == wanted
            assert len(forwards) == 0

        async with ssh_connection() as second:
            await forwards.reopen(second)
            assert forwards.opened() == []


async def test_a_forward_is_removed_by_the_port_it_was_shown_at():
    """
    A forward that asked for any free port is filed under 0 and shown at
    the number that was free, so the number a person read there has to
    find it. Lillecarl/pyterm#443.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port)
        opened = await forwards.add(connection, wanted)
        assert opened.port != ANY_PORT, "A bound listener reports its port."

        gone = forwards.remove(Where(Direction.LOCAL, "127.0.0.1", opened.port))

        assert gone == wanted
        assert len(forwards) == 0


async def test_a_forward_is_removed_by_any_name_for_loopback():
    """
    `localhost` and `127.0.0.1` are one machine, so a forward asked for
    at one is found by the other -- which is what a person who typed no
    address has in front of them. Lillecarl/pyterm#443.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port)
        await forwards.add(connection, wanted)

        gone = forwards.remove(Where(Direction.LOCAL, "localhost", wanted.listen_port))

        assert gone == wanted
        assert len(forwards) == 0


async def test_removing_a_name_nobody_holds_removes_nothing():
    "A name that reaches no entry answers `None` and leaves the table alone."
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port)
        await forwards.add(connection, wanted)

        gone = forwards.remove(Where(Direction.LOCAL, "127.0.0.1", wanted.listen_port + 1))

        assert gone is None
        assert len(forwards) == 1


async def test_asking_twice_leaves_one_listener():
    """
    Two listeners on one port is a race nobody wins, so the second ask
    replaces the first rather than joining it.

    **A named port is what proves it.** With `add` not closing the one
    that was there, the second bind is the same address twice and the
    operating system refuses it -- so the empty error is the whole
    assertion.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        wanted = Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port)

        forwards = Forwards()
        first = await forwards.add(connection, wanted)
        assert first.error == "", first.error

        again = await forwards.add(connection, wanted)

        assert again.error == "", again.error
        assert len(forwards) == 1, "The same listening end replaces, never adds."
        assert await _spoken_through(again.port) == b"HELLO"

        forwards.close()


# ----------------------------------------------------------------------
# A forward pymux opened for a URL. Lillecarl/pyterm#439.


def _nothing_connected(forwards: Forwards, port: int):
    """
    True once the forward on this port is carrying nothing.

    The end of a connection reaches the table after the read that
    provoked it, so a test that closes a socket has to wait for the
    handle to leave the set.
    """
    return not forwards._live.get((Direction.LOCAL, "127.0.0.1", port))


@contextmanager
def _clock(forwards: Forwards):
    "Drive the idle time by hand, rather than by waiting for it."
    stands_at = [1000.0]
    forwards._now = lambda: stands_at[0]
    yield stands_at


async def test_a_url_forward_moves_when_its_port_is_taken():
    """
    **The URL's port is a wish and not a promise.** Something on this
    machine already listens on it, and the page still has to open, so
    the forward takes any free port and the URL is rewritten to it.

    A person's forward never does this: they named that number.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        asked = _free_port()
        squatter = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=asked)
        try:
            forwards = Forwards()
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", asked, "127.0.0.1", echo_port),
                idle=60,
            )

            assert opened.error == "", opened.error
            assert opened.port != asked
            assert await _spoken_through(opened.port) == b"HELLO"

            forwards.close()
        finally:
            await squatter.aclose()


async def test_two_url_forwards_that_both_moved_keep_their_own_entries():
    """
    **The bug that a shared name would give.** A forward is known by
    where it listens, so two that both fell back to any free port would
    claim one entry and the second would close the first. The name stays
    the port the URL asked for, which is different for each.
    Lillecarl/pyterm#443.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        first, second = _free_port(), _free_port()
        assert first != second

        squatters = [
            await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=port) for port in (first, second)
        ]
        try:
            forwards = Forwards()
            one = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", first, "127.0.0.1", echo_port),
                idle=60,
            )
            two = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", second, "127.0.0.1", echo_port),
                idle=60,
            )

            assert len(forwards) == 2
            assert one.port != two.port
            assert await _spoken_through(one.port) == b"HELLO"
            assert await _spoken_through(two.port) == b"HELLO"

            forwards.close()
        finally:
            for squatter in squatters:
                await squatter.aclose()


async def test_a_url_forward_leaves_a_typed_one_alone():
    """
    Somebody typed `forward-port -L 8080:...` for a reason. A pane then
    printing `http://localhost:8080` must not silently point that port
    somewhere else.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        port = _free_port()
        typed = Forward(Direction.LOCAL, "127.0.0.1", port, "127.0.0.1", echo_port)
        assert (await forwards.add(connection, typed)).error == ""

        refused = await forwards.add(
            connection,
            Forward(Direction.LOCAL, "127.0.0.1", port, "127.0.0.1", echo_port + 1),
            idle=60,
        )

        assert refused.error, "A URL forward has to say why it did nothing."
        assert len(forwards) == 1
        assert await _spoken_through(port) == b"HELLO", "The typed forward stands."

        forwards.close()


async def test_the_same_url_twice_keeps_the_one_listener():
    "Opening a page again is a use of the forward, not a second one."
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port)

        first = await forwards.add(connection, wanted, idle=60)
        again = await forwards.add(connection, wanted, idle=60)

        assert first.error == "" and again.error == ""
        assert again.port == first.port
        assert len(forwards) == 1
        assert await _spoken_through(first.port) == b"HELLO"

        forwards.close()


async def test_a_url_forward_nobody_used_is_reaped():
    "The port goes back to the machine when the page is done with it."
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
                idle=60,
            )
            assert opened.error == ""

            stands_at[0] += 61
            gone = forwards.reap()

        assert len(gone) == 1
        assert len(forwards) == 0, "A reaped forward is not wanted any more."
        with pytest.raises(OSError):
            await _spoken_through(opened.port)


async def test_using_a_url_forward_puts_off_the_reaping():
    """
    **The accept handler is the whole activity signal.** asyncssh calls
    it per incoming connection, and without it a page that is being used
    would lose its port on the clock.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
                idle=60,
            )

            stands_at[0] += 30
            assert await _spoken_through(opened.port) == b"HELLO"
            # The close arrives after the read, and it is activity too.
            await once(
                lambda: _nothing_connected(forwards, opened.port),
                2.0,
                "The connection was never let go of.",
            )

            stands_at[0] += 40  # 70 since it opened, 40 since it was used.
            assert forwards.reap() == []
            assert len(forwards) == 1

            stands_at[0] += 30
            assert len(forwards.reap()) == 1

        forwards.close()


async def test_a_forward_carrying_a_connection_is_never_idle():
    """
    **The case an accept handler alone cannot see.** A page holding a
    websocket open sends nothing for minutes, and a tab somebody closed
    sends nothing either. The open connection is the whole difference,
    so the clock must not run while one is there.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
                idle=60,
            )
            assert opened.error == ""

            async with await anyio.connect_tcp("127.0.0.1", opened.port) as held:
                await held.send(b"hello")
                assert await held.receive() == b"HELLO"

                stands_at[0] += 60 * 60
                assert forwards.reap() == [], "A forward in use was reaped."
                assert len(forwards) == 1

            # The socket is closed, so the clock may run again.
            await once(
                lambda: _nothing_connected(forwards, opened.port),
                2.0,
                "The end of the connection never reached the table.",
            )
            stands_at[0] += 61
            assert len(forwards.reap()) == 1

        assert len(forwards) == 0


async def test_the_report_says_what_a_url_forward_has_left_or_carries():
    "The clock stops while a connection is open, so the report says which. Lillecarl/pyterm#489."
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
                idle=60,
            )
            stands_at[0] += 15
            ((one,),) = [forwards.report()]
            assert (one["live"], one["left"]) == (0, 45.0)

            async with await anyio.connect_tcp("127.0.0.1", opened.port) as held:
                await held.send(b"hello")
                assert await held.receive() == b"HELLO"
                ((one,),) = [forwards.report()]
                assert (one["live"], one["left"]) == (1, None)

            await once(lambda: _nothing_connected(forwards, opened.port), 2.0, "The connection never ended.")
            ((one,),) = [forwards.report()]
            assert (one["live"], one["left"]) == (0, 60.0)

        forwards.close()


async def test_the_report_gives_a_persons_forward_no_time_left():
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()
        await forwards.add(connection, Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port))
        ((one,),) = [forwards.report()]
        assert (one["live"], one["left"]) == (0, None)
        forwards.close()


async def test_a_forward_that_only_receives_is_not_reaped():
    """
    **The question the counters exist to answer.** A live-reload
    channel and a server-sent-event stream both talk one way: the far
    side sends, the browser listens and writes nothing back.

    `_Counting.data_received` sees only the other direction -- bytes
    from the browser -- because asyncssh builds the peer that handles
    the channel side itself, inside `SSHLocalForwarder._forward`, and
    that one is a plain `SSHForwarder`. So the byte stamp never moves
    here. The open connection is what holds the forward, and it is
    enough on its own.
    """
    async with pushing() as pushed_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", pushed_port),
                idle=60,
            )
            assert opened.error == ""

            async with await anyio.connect_tcp("127.0.0.1", opened.port) as listening:
                # Nothing is ever sent on this socket, so nothing can
                # stamp the clock by being written.
                assert await listening.receive() == b"PUSHED"

                stands_at[0] += 60 * 60
                assert forwards.reap() == [], "A forward that was receiving was reaped as idle."
                assert len(forwards) == 1

                # Still receiving, an hour of idle time later.
                assert await listening.receive() == b"PUSHED"

        forwards.close()


async def test_the_idle_clock_starts_when_the_last_connection_ends():
    "A connection that ends is activity, so what follows it is the idle time."
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
                idle=60,
            )

            stands_at[0] += 600  # Long past the idle time, and unused.

            async with await anyio.connect_tcp("127.0.0.1", opened.port) as held:
                await held.send(b"hello")
                assert await held.receive() == b"HELLO"

            await once(
                lambda: _nothing_connected(forwards, opened.port),
                2.0,
                "The end of a connection never reached the table.",
            )

            # The use just now resets it, although the forward opened
            # ten minutes ago on this clock.
            assert forwards.reap() == []

            stands_at[0] += 61
            assert len(forwards.reap()) == 1


async def test_bytes_through_a_forward_are_use_of_it():
    """
    The second signal, and the one that matters for a connection that
    stays open: traffic on it is use, so the idle clock reads from the
    last byte and not from when the connection began.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
                idle=60,
            )
            where = (Direction.LOCAL, "127.0.0.1", opened.port)

            async with await anyio.connect_tcp("127.0.0.1", opened.port) as held:
                # Long after the connection began, so a stamp at this
                # time can only have come from the bytes.
                stands_at[0] += 5000
                await held.send(b"hello")
                assert await held.receive() == b"HELLO"

                await once(
                    lambda: forwards._used.get(where) == stands_at[0] or None,
                    2.0,
                    "Bytes through the forward were not counted as use.",
                )

        forwards.close()


async def test_a_refused_channel_reports_its_end_twice_and_is_counted_once():
    """
    **asyncssh calls `connection_lost` by hand when the far side
    refuses, and asyncio calls it again.** The table holds the
    connections rather than a number of them, so the second report
    discards a handle that has already gone and says the same thing.

    A counter would have gone below zero here, and a forward that reads
    as carrying -1 connections is never reaped again.
    """
    async with echoing() as echo_port, ssh_connection(allow_forward=False) as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            opened = await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
                idle=60,
            )
            where = (Direction.LOCAL, "127.0.0.1", opened.port)

            with pytest.raises(_NOTHING_CAME_BACK):
                await _spoken_through(opened.port)

            await once(
                lambda: _nothing_connected(forwards, opened.port),
                2.0,
                "The refused connection was never let go of: %r" % (forwards._live,),
            )

            # And the forward is still reapable, which is exactly what a
            # count gone negative would have cost.
            stands_at[0] += 60 * 60
            assert len(forwards.reap()) == 1

        assert where not in forwards._live


async def test_a_forward_somebody_typed_is_never_reaped():
    "They asked for it, so nothing but them takes it away."
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        with _clock(forwards) as stands_at:
            await forwards.add(
                connection,
                Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port),
            )

            stands_at[0] += 60 * 60 * 24
            assert forwards.reap() == []
            assert len(forwards) == 1

        forwards.close()


async def test_a_url_forward_that_went_idle_while_the_link_was_down_stays_gone():
    "There is nothing to come back for, so the reconnect does not bring it."
    async with echoing() as echo_port:
        forwards = Forwards()
        wanted = Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port)

        with _clock(forwards) as stands_at:
            async with ssh_connection() as first:
                assert (await forwards.add(first, wanted, idle=60)).error == ""

            stands_at[0] += 61

            async with ssh_connection() as second:
                assert await forwards.reopen(second) == ""
                assert forwards.opened() == []


# ----------------------------------------------------------------------
# The client's own glue: the packet it is asked with, and the reconnect.


async def test_the_client_opens_what_the_server_asked_for():
    """
    `forward_asked` end to end: the packet the server sends, the
    listener it produces, and the answer that goes back.

    **The answer is the whole table**, so the server's copy is right
    after a reconnect as well as after a change, and the bound port
    reaches the person who asked for any free one.
    """
    import tempfile

    sent = []
    where = Path(tempfile.mkdtemp())
    socket_path = str(where / "pymux.sock")

    async with echoing() as echo_port, ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1:1%s" % (socket_path,))
        client.send_packet = sent.append

        await forward_asked(
            client,
            connection,
            {
                "cmd": "forward",
                "direction": "local",
                "listen_host": "127.0.0.1",
                "listen_port": ANY_PORT,
                "dest_host": "127.0.0.1",
                "dest_port": echo_port,
            },
        )

        assert len(sent) == 1
        assert sent[0]["cmd"] == "forwards"
        listed = sent[0]["data"]
        assert len(listed) == 1
        assert listed[0]["error"] == ""

        port = listed[0]["port"]
        assert port != ANY_PORT
        # The person asked for any port, so the message names the one
        # they got. Without this they have nothing to connect to.
        assert str(port) in sent[0]["message"], sent[0]["message"]
        assert await _spoken_through(port) == b"HELLO"

        await forward_asked(
            client,
            connection,
            {
                "cmd": "forward",
                "remove": True,
                "direction": "local",
                "listen_host": "127.0.0.1",
                "listen_port": ANY_PORT,
            },
        )

        assert sent[1]["data"] == []
        assert "Stopped forwarding" in sent[1]["message"]


async def test_the_client_removes_by_the_number_it_reported():
    """
    The whole round trip of Lillecarl/pyterm#443: ask for any free port,
    read the number the client reported, and ask to stop by that number
    and a loopback name the person did not type.
    """
    import tempfile

    sent = []
    where = Path(tempfile.mkdtemp())
    socket_path = str(where / "pymux.sock")

    async with echoing() as echo_port, ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1:1%s" % (socket_path,))
        client.send_packet = sent.append

        await forward_asked(
            client,
            connection,
            {
                "cmd": "forward",
                "direction": "local",
                "listen_host": "127.0.0.1",
                "listen_port": ANY_PORT,
                "dest_host": "127.0.0.1",
                "dest_port": echo_port,
            },
        )

        port = sent[0]["data"][0]["port"]
        assert port != ANY_PORT

        await forward_asked(
            client,
            connection,
            {
                "cmd": "forward",
                "remove": True,
                "direction": "local",
                "listen_host": "localhost",
                "listen_port": port,
            },
        )

        assert sent[1]["data"] == []
        assert "Stopped forwarding" in sent[1]["message"], sent[1]["message"]
        assert "Nothing" not in sent[1]["message"]


async def test_the_message_does_not_claim_an_address_it_cannot_know():
    """
    A remote bind off loopback opens, and what the client says about it
    has to stop short of the address.

    **The reply carries a port and no address**, so "Forwarding
    -R 0.0.0.0:2222" would be an assertion the client cannot support.
    `checks.pymux-openssh` shows the other half: a real openssh under
    its default binds loopback here and reports success.
    Lillecarl/pyterm#446.
    """
    sent = []

    async with echoing() as echo_port, ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        await forward_asked(
            client,
            connection,
            {
                "cmd": "forward",
                "direction": "remote",
                "listen_host": "0.0.0.0",
                "listen_port": ANY_PORT,
                "dest_host": "127.0.0.1",
                "dest_port": echo_port,
            },
        )

        said = sent[0]["message"]
        assert sent[0]["data"][0]["error"] == "", said
        assert "loopback only" in said, said
        assert "0.0.0.0" in said, said


async def test_a_loopback_forward_is_reported_without_a_caveat():
    "The common case says what happened, with nothing hedged onto it."
    sent = []

    async with echoing() as echo_port, ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        await forward_asked(
            client,
            connection,
            {
                "cmd": "forward",
                "direction": "local",
                "listen_host": "127.0.0.1",
                "listen_port": ANY_PORT,
                "dest_host": "127.0.0.1",
                "dest_port": echo_port,
            },
        )

        assert "loopback only" not in sent[0]["message"], sent[0]["message"]


@contextmanager
def _browser(client) -> list:
    "What this client's machine was asked to open."
    opened = []
    client.browsers.open_url = lambda url: (opened.append(url), True)[1]
    yield opened


async def test_the_client_keeps_the_url_when_its_port_was_free():
    """
    **The number in the URL is the whole point of trying it first.**
    A bookmark, a link in a chat, a second tab -- all of them name the
    port the pane printed, and they keep working only while pymux binds
    that one. Lillecarl/pyterm#439.
    """
    sent = []
    port = _free_port()
    url = "http://127.0.0.1:%d/app" % (port,)

    async with ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        with _browser(client) as opened:
            await open_asked(
                client,
                connection,
                {
                    "cmd": "open",
                    "data": url,
                    "forward": {"host": "127.0.0.1", "port": port, "idle": 600},
                },
            )

        assert opened == [url]
        assert sent[0]["cmd"] == "forwards"
        assert sent[0]["data"][0]["port"] == port
        assert sent[0]["data"][0]["error"] == ""

        client.forwards.close()


async def test_the_client_never_moves_a_port_from_the_query():
    """
    The CLI checks that the redirect names its own port, and the port
    sits in a URL the client cannot rewrite. A taken port is an error,
    not another port, and the page opens unchanged.
    """
    sent = []

    async with echoing() as echo_port, ssh_connection() as connection:
        url = "https://signin.example.com/?redirect_uri=http%%3A%%2F%%2F127.0.0.1%%3A%d%%2Fcb" % (echo_port,)
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        with _browser(client) as opened:
            await open_asked(
                client,
                connection,
                {
                    "cmd": "open",
                    "data": url,
                    "forward": {"host": "127.0.0.1", "port": echo_port, "idle": 600, "fixed": True},
                },
            )

        assert opened == [url]
        (row,) = sent[0]["data"]
        assert row["port"] == echo_port and row["error"], row
        assert "but not 127.0.0.1:%d" % (echo_port,) in sent[0]["message"], sent[0]["message"]

        client.forwards.close()


async def test_the_client_moves_the_url_when_its_port_was_taken():
    """
    The echo here is both the service on the far side and the thing
    holding the port on this one, which is the real shape of the
    collision: one machine, one number, two meanings.

    The browser is sent to the port that was free, and the bytes still
    reach the service the URL meant.
    """
    sent = []

    async with echoing() as echo_port, ssh_connection() as connection:
        url = "http://127.0.0.1:%d/app?x=1" % (echo_port,)
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        with _browser(client) as opened:
            await open_asked(
                client,
                connection,
                {
                    "cmd": "open",
                    "data": url,
                    "forward": {"host": "127.0.0.1", "port": echo_port, "idle": 600},
                },
            )

        assert len(opened) == 1
        moved = opened[0]
        assert moved != url, "The port was taken, so the URL had to move."
        assert moved.endswith("/app?x=1"), moved

        port = sent[0]["data"][0]["port"]
        assert port != echo_port
        assert str(port) in moved, moved
        # And the person's message names the URL that works, not the
        # one the server sent.
        assert moved in sent[0]["message"], sent[0]["message"]
        assert await _spoken_through(port) == b"HELLO"

        client.forwards.close()


async def test_the_client_opens_the_page_even_when_it_cannot_forward():
    """
    A page that cannot reach its service is still better than no page:
    the person sees the address, and the reason is in the message.
    """
    sent = []
    # An address this machine does not have, so neither the port asked
    # for nor any other one can be bound on it. TEST-NET-1 exists for
    # exactly this: RFC 5737 keeps it off the internet.
    url = "http://192.0.2.1:3000/"

    async with ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        with _browser(client) as opened:
            await open_asked(
                client,
                connection,
                {
                    "cmd": "open",
                    "data": url,
                    "forward": {"host": "192.0.2.1", "port": 3000, "idle": 600},
                },
            )

        assert opened == [url], "The page opens whatever the forward did."
        assert sent[0]["data"][0]["error"], "A forward that failed has to say why."
        assert "192.0.2.1:3000" in sent[0]["message"], sent[0]["message"]


async def test_the_client_gives_an_idle_port_back_and_says_so(monkeypatch):
    "The reaper is a task of the attachment, and it reports like the rest."
    monkeypatch.setattr(ssh_requests, "REAP_POLL", 0.01)
    sent = []

    async with echoing() as echo_port, ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        opened = await client.forwards.add(
            connection,
            Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
            idle=0,
        )
        assert opened.error == ""

        with anyio.move_on_after(2.0):
            await reap_forwards(client)

        assert sent, "The reaper never reported anything."
        assert "Stopped forwarding" in sent[0]["message"], sent[0]["message"]
        assert sent[0]["data"] == []
        with pytest.raises(OSError):
            await _spoken_through(opened.port)


async def test_a_forward_pymux_made_is_marked_in_its_report():
    """
    The report carries which forwards are pymux's own, so the server's
    listing can mark the line a person did not make.
    Lillecarl/pyterm#450.
    """
    async with echoing() as echo_port, ssh_connection() as connection:
        forwards = Forwards()

        person = await forwards.add(
            connection,
            Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
        )
        ours = await forwards.add(
            connection,
            Forward(Direction.LOCAL, "127.0.0.1", _free_port(), "127.0.0.1", echo_port),
            idle=600,
        )
        try:
            assert person.ours is False
            assert ours.ours is True

            by_port = {one["port"]: one for one in forwards.report()}
            assert by_port[person.port]["ours"] is False
            assert by_port[ours.port]["ours"] is True
        finally:
            forwards.close()


async def test_connecting_again_brings_the_forwards_back():
    """
    **The promise this feature makes**, through the client's own
    `connect` and not through `Forwards.reopen` alone: a link that
    dropped gives the tunnels back with the panes.

    `Relink.again` calls the same `connect`, so what passes here is
    what a person gets after their laptop wakes up.
    """
    import tempfile

    where = Path(tempfile.mkdtemp())
    socket_path = str(where / "pymux.sock")

    async with echoing() as echo_port:
        async with live_servers(socket_path) as (_pymux, port, client_key):
            client = SshClient(
                "ssh://127.0.0.1:%d%s" % (port, socket_path),
                known_hosts=None,
                client_keys=[client_key],
                username="anybody",
            )

            async with client.hosting():
                connection, _reader = await client.connect()
                was = await client.forwards.add(
                    connection,
                    Forward(Direction.LOCAL, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port),
                )
                assert was.error == ""

                connection.close()
                with pytest.raises(_NOTHING_CAME_BACK):
                    await _spoken_through(was.port)

                # What `Relink.again` does, and the only line under test.
                again, _reader = await client.connect()
                try:
                    back = client.forwards.opened()[0]
                    assert back.error == "", back.error
                    assert await _spoken_through(back.port) == b"HELLO"
                finally:
                    again.close()


def _socks_or(direction: Direction, echo_port: int) -> Forward:
    return Forward(direction, "127.0.0.1", ANY_PORT, "127.0.0.1", echo_port)


@pytest.mark.parametrize(
    "make",
    [
        lambda echo: _socks_or(Direction.LOCAL, echo),
        lambda echo: _socks_or(Direction.REMOTE, echo),
        lambda echo: parse_socks(Direction.REMOTE, "127.0.0.1:0"),
    ],
    ids=["-L", "-R", "-R socks"],
)
async def test_a_forward_on_any_port_keeps_its_number_across_a_reconnect(make):
    """
    A server upgrade is a new SSH connection. A browser started with the
    proxy's port, or a CDP client, still points at the number it was
    given, so the forward asks for that one again. Lillecarl/pyterm#978.
    """
    import tempfile

    where = Path(tempfile.mkdtemp())
    socket_path = str(where / "pymux.sock")

    with fair_anyio.fail_after(10):
        async with echoing() as echo_port, live_servers(socket_path) as (_pymux, port, client_key):
            client = SshClient(
                "ssh://127.0.0.1:%d%s" % (port, socket_path),
                known_hosts=None,
                client_keys=[client_key],
                username="anybody",
            )
            async with client.hosting():
                connection, _reader = await client.connect()
                was = await client.forwards.add(connection, make(echo_port))
                assert was.error == "" and was.port != ANY_PORT, was
                connection.close()
                await connection.wait_closed()

                again, _reader = await client.connect()
                try:
                    back = client.forwards.opened()[0]
                    assert back.error == "", back.error
                    assert back.port == was.port
                    assert client._forwards_moved == ""
                finally:
                    again.close()


async def test_a_forward_whose_number_was_taken_meanwhile_takes_another():
    "Somebody bound the port while the link was down: any free port does, and the person is told it moved."
    import tempfile

    where = Path(tempfile.mkdtemp())
    socket_path = str(where / "pymux.sock")

    with fair_anyio.fail_after(10):
        async with echoing() as echo_port, live_servers(socket_path) as (_pymux, port, client_key):
            client = SshClient(
                "ssh://127.0.0.1:%d%s" % (port, socket_path),
                known_hosts=None,
                client_keys=[client_key],
                username="anybody",
            )
            async with client.hosting():
                connection, _reader = await client.connect()
                was = await client.forwards.add(connection, _socks_or(Direction.LOCAL, echo_port))
                connection.close()
                await connection.wait_closed()
                client.forwards.close()

                async with await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=was.port):
                    again, _reader = await client.connect()
                    try:
                        back = client.forwards.opened()[0]
                        assert back.error == "", back.error
                        assert back.port not in (ANY_PORT, was.port)
                        assert "is now on %d" % (back.port,) in client._forwards_moved
                        assert await _spoken_through(back.port) == b"HELLO"
                    finally:
                        again.close()


# ----------------------------------------------------------------------
# The commands, and what they ask of a client.


async def _errors_of(session, command) -> list:
    "What a command complained about, as a person would read it."
    session.pymux.answer = Answer()
    try:
        session.pymux.handle_command(command)
        return list(session.pymux.answer.errors)
    finally:
        session.pymux.answer = None


def _forward_requests(seen: list) -> list:
    """
    The forward requests among the packets a client received, which
    the pipe decoded the way it does for a real client.
    """
    return [packet for packet in seen if packet.get("cmd") == "forward"]


async def _listed(session, command) -> list:
    session.pymux.answer = Answer()
    try:
        session.pymux.handle_command(command)
        return list(session.pymux.answer.output)
    finally:
        session.pymux.answer = None


async def test_a_client_on_a_socket_cannot_forward():
    """
    **The error a person meets first**, because most clients are local.
    A unix socket is already on the machine the server runs on, so
    there is nothing to tunnel and no connection to tunnel through.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)

        said = await _errors_of(session, "forward-port -L 8080:localhost:3000")

        assert any("SSH" in line for line in said), said


async def test_a_spelling_that_cannot_be_read_says_so():
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        said = await _errors_of(session, "forward-port -L nonsense")

        assert any("nonsense" in line for line in said), said


async def test_giving_neither_direction_says_so():
    async with over_connection() as session:
        await session.attach("the client", SIZE)

        said = await _errors_of(session, "forward-port")

        assert any("-L" in line for line in said), said


async def test_the_request_reaches_the_client_that_asked():
    """
    The packet a forward really is: the server asks, and the machine
    the person sits at acts. It carries both ends resolved, so the
    client parses no spelling of its own.
    """
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        with as_the_person(session):
            session.pymux.handle_command("forward-port -L 8080:localhost:3000")

        asked = await once(
            lambda: _forward_requests(seen),
            2.0,
            "The client was never asked to forward anything.",
        )

    assert asked[0] == {
        "cmd": "forward",
        "direction": "local",
        "listen_host": "localhost",
        "listen_port": 8080,
        "dest_host": "localhost",
        "dest_port": 3000,
    }


async def test_the_listing_asks_for_a_fresh_table_and_shows_the_time_left():
    "What a forward pymux made has left moves between reports, so the listing asks. Lillecarl/pyterm#489."
    answering = []

    def answer(packet: dict) -> None:
        if packet.get("cmd") == "report-forwards":
            answering[0]._process(
                {
                    "cmd": "forwards",
                    "data": [
                        {**_URL_FORWARD, "port": 8080, "left": 245.6},
                        {**_URL_FORWARD, "port": 8081, "live": 2},
                    ],
                }
            )

    async with over_connection(read_packet=answer) as session:
        await session.attach("the client", SIZE)
        connection = session.pymux.clients[0].client.connection
        connection.client.can_forward = connection.client.answers_forwards = True
        connection.client.forwards = [{**_URL_FORWARD, "port": 8080, "left": 900.0}]
        answering.append(connection)

        session.pymux.answer = Answer()
        session.pymux.handle_command("list-forwards")
        said = "\n".join(await once(lambda: session.pymux.answer.output, 5.0, "Nothing was listed."))

    assert "-L localhost:8080 -> localhost:3000 (pymux, closes in 4m05s)" in said, said
    assert "-L localhost:8081 -> localhost:3000 (pymux, in use by 2)" in said, said


async def test_the_listing_draws_the_last_copy_when_nobody_answers(monkeypatch):
    monkeypatch.setattr(list_forwards_command, "FRESH_SECONDS", 0.1)
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        connection = session.pymux.clients[0].client.connection
        connection.client.can_forward = connection.client.answers_forwards = True
        connection.client.forwards = [{**_URL_FORWARD, "port": 8080, "left": 12.0}]

        session.pymux.answer = Answer()
        session.pymux.handle_command("list-forwards")
        said = "\n".join(await once(lambda: session.pymux.answer.output, 5.0, "Nothing was listed."))

    assert "-L localhost:8080 -> localhost:3000 (pymux, closes in 12s)" in said, said


async def test_a_listing_after_an_unanswered_one_asks_again(monkeypatch):
    monkeypatch.setattr(list_forwards_command, "FRESH_SECONDS", 0.1)
    seen = []
    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        connection = session.pymux.clients[0].client.connection
        connection.client.can_forward = connection.client.answers_forwards = True

        for _ in range(2):
            session.pymux.answer = Answer()
            session.pymux.handle_command("list-forwards")
            await once(lambda: session.pymux.answer.output, 5.0, "Nothing was listed.")

        asks = [packet for packet in seen if packet.get("cmd") == "report-forwards"]

    assert len(asks) == 2, asks


#: One forward pymux made for a URL, as a client reports it.
_URL_FORWARD = {
    "direction": "local",
    "listen_host": "localhost",
    "dest": "localhost:3000",
    "error": "",
    "ours": True,
    "live": 0,
    "left": None,
}


async def test_removing_asks_by_the_listening_end_alone():
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        session.pymux.handle_command("unforward-port -R 9222")

        asked = await once(
            lambda: _forward_requests(seen),
            2.0,
            "The client was never asked to stop forwarding.",
        )

    assert asked[0] == {
        "cmd": "forward",
        "remove": True,
        "direction": "remote",
        "listen_host": "localhost",
        "listen_port": 9222,
    }


async def test_the_listing_reads_what_the_client_reported():
    """
    `list-forwards` draws the server's copy, which a client fills in
    when it reports. A forward that could not open is listed with the
    reason, because that is what a person asks when the port is dead.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        connection = session.pymux.clients[0].client.connection
        connection.client.can_forward = True
        connection.client.forwards = [
            {
                "direction": "local",
                "listen_host": "localhost",
                "port": 8080,
                "dest": "localhost:3000",
                "error": "",
            },
            {
                "direction": "remote",
                "listen_host": "localhost",
                "port": 9222,
                "dest": "localhost:9222",
                "error": "Address already in use",
            },
        ]

        said = "\n".join(await _listed(session, "list-forwards"))

    assert "-L localhost:8080 -> localhost:3000" in said, said
    assert "-R localhost:9222 -> localhost:9222 (Address already in use)" in said, said


async def test_the_listing_marks_a_forward_pymux_made():
    """
    A line pymux opened for a URL is marked, so a person reading the
    listing knows which one will go away by itself. A mark and a reason
    share the parentheses when both are there.
    Lillecarl/pyterm#450.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        connection = session.pymux.clients[0].client.connection
        connection.client.can_forward = True
        connection.client.forwards = [
            {
                "direction": "local",
                "listen_host": "localhost",
                "port": 8080,
                "dest": "localhost:3000",
                "error": "",
                "ours": True,
            },
            {
                "direction": "local",
                "listen_host": "localhost",
                "port": 8081,
                "dest": "localhost:3001",
                "error": "",
            },
            {
                "direction": "local",
                "listen_host": "localhost",
                "port": 8082,
                "dest": "localhost:3002",
                "error": "Address already in use",
                "ours": True,
            },
        ]

        said = "\n".join(await _listed(session, "list-forwards"))

    assert "-L localhost:8080 -> localhost:3000 (pymux)" in said, said
    assert "-L localhost:8081 -> localhost:3001" in said, said
    assert "8081 -> localhost:3001 (" not in said, said
    assert "8082 -> localhost:3002 (pymux, Address already in use)" in said, said


# ----------------------------------------------------------------------
# The URL that brings its port with it. Lillecarl/pyterm#439.

LOOPBACK_URL = "http://localhost:3000/"


def _open_requests(seen: list) -> list:
    "The open requests among the packets a client received."
    return [packet for packet in seen if packet.get("cmd") == "open"]


async def _opened(session, seen, url=LOOPBACK_URL, can_forward=True) -> dict:
    "Ask the session to open a URL, and read the packet the client got."
    await session.attach("the client", SIZE)
    session.pymux.clients[0].client.can_forward = can_forward

    session.pymux.handle_command("open-url %s" % (url,))

    asked = await once(
        lambda: _open_requests(seen),
        2.0,
        "The client was never asked to open anything.",
    )
    return asked[0]


async def test_a_loopback_url_carries_its_port():
    """
    **The whole feature in one packet.** `http://localhost:3000` on the
    browser of the machine at the keyboard means a service on that
    machine. The one the pane meant is on the other, so the port comes
    with the URL.
    """
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        packet = await _opened(session, seen)

    assert packet["data"] == LOOPBACK_URL
    assert packet["forward"] == {"host": "localhost", "port": 3000, "idle": 600, "fixed": False}


async def test_a_sign_in_url_carries_the_port_of_its_redirect():
    "`aws login` prints a page of AWS's, and the port is the CLI's, in `redirect_uri`."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        packet = await _opened(session, seen, url=shlex.quote(AWS_LOGIN))

    assert packet["data"] == AWS_LOGIN
    assert packet["forward"] == {"host": "127.0.0.1", "port": 46747, "idle": 600, "fixed": True}


async def test_an_ordinary_url_carries_nothing():
    "The machine at the keyboard reaches example.com by itself."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        packet = await _opened(session, seen, url="https://example.com/")

    assert packet == {"cmd": "open", "data": "https://example.com/"}


async def test_a_client_that_cannot_forward_is_asked_for_nothing_extra():
    """
    A client on a unix socket is already on the machine the server runs
    on, so `localhost` means the same machine and there is nothing to
    tunnel.
    """
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        packet = await _opened(session, seen, can_forward=False)

    assert packet == {"cmd": "open", "data": LOOPBACK_URL}


async def test_the_option_can_turn_the_forwarding_off():
    "The URL still opens. It just will not work, which is what was asked for."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        session.pymux.handle_command("set-option -g open-url-forward off")
        packet = await _opened(session, seen)

    assert "forward" not in packet


async def test_forwarding_turned_off_is_not_worked_around():
    "`forward-mode off` means no port is bound here. A URL is not a way past it."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        session.pymux.handle_command("set-option -g forward-mode off")
        packet = await _opened(session, seen)

    assert packet == {"cmd": "open", "data": LOOPBACK_URL}


async def test_the_idle_time_is_the_option():
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        session.pymux.handle_command("set-option -g open-url-forward-idle 60")
        packet = await _opened(session, seen)

    assert packet["forward"]["idle"] == 60


async def test_the_question_names_the_port_it_would_bind():
    """
    **A yes allows two things**, and a question that named only the
    page would be collecting an answer to the smaller one.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g open-url-mode ask")

        session.pymux.handle_command("open-url %s" % (LOOPBACK_URL,))

        asked = _questions(session)
        assert len(asked) == 1, asked
        assert LOOPBACK_URL in asked[0] and "localhost:3000" in asked[0], asked


async def test_asking_about_forwards_asks_about_a_url_that_brings_one():
    """
    `forward-mode ask` is about binding a port here, and this binds one.
    So the question is asked although `open-url-mode` would not ask.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g forward-mode ask")

        session.pymux.handle_command("open-url %s" % (LOOPBACK_URL,))

        assert len(_questions(session)) == 1


async def test_asking_about_forwards_leaves_an_ordinary_url_alone():
    "Nothing is bound for it, so the forwarding mode has no say."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        session.pymux.handle_command("set-option -g forward-mode ask")
        packet = await _opened(session, seen, url="https://example.com/")

        assert packet["data"] == "https://example.com/"
        assert _questions(session) == []


async def test_answering_yes_opens_it_with_the_forward():
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g forward-mode ask")

        session.pymux.handle_command("open-url %s" % (LOOPBACK_URL,))
        await once(lambda: _questions(session), 2.0, "Nobody was asked.")

        answer = session.pymux.clients[0].answer()
        assert answer is not None

        with as_the_person(session):
            session.pymux.handle_command(answer)

        asked = await once(
            lambda: _open_requests(seen),
            2.0,
            "A confirmed open never reached the client.",
        )

    assert asked[0]["forward"]["port"] == 3000


# ----------------------------------------------------------------------
# A copied URL brings its port too. Lillecarl/pyterm#1010.


def _url_forwards(seen: list) -> list:
    return [packet for packet in seen if packet.get("cmd") == "forward-url"]


async def _copied(session, seen, text, can_forward=True, url_mode=False) -> list:
    """
    Copy `text` as a person does, then open an ordinary URL: the forward
    a copy sends, if any, reaches the client before that open does.
    """
    await session.attach("the client", SIZE)
    client_state = session.pymux.clients[0]
    client_state.client.can_forward = can_forward
    with as_the_person(session):
        if url_mode:
            session.pymux.outward.forward_copied(text, client_state, None)
        else:
            session.pymux.outward.copied_in_copy_mode(text)
    session.pymux.handle_command("open-url https://example.com/")
    await once(lambda: _open_requests(seen), 2.0, "The open after the copy never arrived.")
    return _url_forwards(seen)


@pytest.mark.parametrize("url_mode", [False, True])
async def test_a_copied_sign_in_url_forwards_its_redirect_and_opens_nothing(url_mode):
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        (packet,) = await _copied(session, seen, AWS_LOGIN, url_mode=url_mode)

    assert packet["data"] == AWS_LOGIN
    assert packet["forward"] == {"host": "127.0.0.1", "port": 46747, "idle": 600, "fixed": True}
    assert [one["data"] for one in _open_requests(seen)] == ["https://example.com/"]


@pytest.mark.parametrize("text", ["https://example.com/", "just some words", "see %s" % (LOOPBACK_URL,)])
async def test_a_copy_that_is_not_one_loopback_url_forwards_nothing(text):
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        assert await _copied(session, seen, text) == []


@pytest.mark.parametrize("setting", [None, "open-url-forward off", "forward-mode off"])
async def test_a_copy_forwards_nothing_where_an_open_would_forward_nothing(setting):
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        if setting is not None:
            session.pymux.handle_command("set-option -g %s" % (setting,))
        assert await _copied(session, seen, AWS_LOGIN, can_forward=setting is not None) == []


async def test_a_pane_writing_the_clipboard_forwards_nothing():
    "A program must not bind ports through the clipboard. Lillecarl/pyterm#442."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g set-clipboard on")
        session.pymux.outward.write_user_clipboard(AWS_LOGIN)
        session.pymux.handle_command("open-url https://example.com/")
        await once(lambda: _open_requests(seen), 2.0, "The open never arrived.")

    assert _url_forwards(seen) == []


async def test_asking_about_forwards_asks_before_a_copy_forwards():
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        session.pymux.handle_command("set-option -g forward-mode ask")
        assert await _copied(session, seen, AWS_LOGIN) == []
        (question,) = _questions(session)
        assert "127.0.0.1:46747" in question, question

        answer = session.pymux.clients[0].answer()
        assert answer is not None
        with as_the_person(session):
            session.pymux.handle_command(answer)
        (packet,) = await once(lambda: _url_forwards(seen), 2.0, "A yes forwarded nothing.")

    assert packet["forward"]["port"] == 46747


async def test_a_program_cannot_answer_the_copy_question_itself():
    "`-c` counts only from a person, as it does for `open-url`."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g forward-mode ask")
        session.pymux.handle_command("open-url -n -c %s" % (shlex.quote(AWS_LOGIN),))
        session.pymux.handle_command("open-url https://example.com/")
        await once(lambda: _open_requests(seen), 2.0, "The open never arrived.")

    assert _url_forwards(seen) == []


async def test_the_client_forwards_a_copied_url_and_opens_no_browser():
    sent = []
    port = _free_port()
    url = "https://signin.example/authorize?redirect_uri=http%%3A%%2F%%2F127.0.0.1%%3A%d%%2Fcallback" % (port,)

    async with ssh_connection() as connection:
        client = SshClient("ssh://127.0.0.1/tmp/nowhere.sock")
        client.send_packet = sent.append

        with _browser(client) as opened:
            await forward_url_asked(
                client,
                connection,
                {
                    "cmd": "forward-url",
                    "data": url,
                    "forward": {"host": "127.0.0.1", "port": port, "idle": 600, "fixed": True},
                },
            )

        assert opened == []
        assert sent[0]["cmd"] == "forwards"
        assert sent[0]["data"][0]["port"] == port
        assert sent[0]["data"][0]["error"] == ""
        assert "127.0.0.1:%d" % (port,) in sent[0]["message"], sent[0]

        client.forwards.close()


# ----------------------------------------------------------------------
# The trust gate. Lillecarl/pyterm#442.


def _questions(session) -> list:
    return [text for text, _command in session.pymux.clients[0].confirmations]


@contextmanager
def as_the_person(session):
    """
    Run a command the way the command bar does: inside the application
    of the client that is typing.

    **This is what makes the request in person.** `ClientState._handle_command`
    runs with that client's application current, so `get_client_state`
    finds it and `ForwardRequests.client` says a person asked. A test that
    calls `handle_command` bare looks like a program in a pane instead,
    which is a different answer from the gate. Lillecarl/pyterm#442.
    """
    with set_app(session.pymux.clients[0].app):
        yield


async def test_a_person_forwarding_loopback_is_not_asked():
    """
    The common case, and the reason the default is `on`: somebody types
    `forward-port -L` at their own keyboard, for a port on their own
    machine. A question there is a nuisance and no safer.
    """
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        with as_the_person(session):
            session.pymux.handle_command("forward-port -L 8080:localhost:3000")

        await once(
            lambda: _forward_requests(seen),
            2.0,
            "A person asking for a loopback forward was not obeyed.",
        )
        assert _questions(session) == []


async def test_binding_off_loopback_is_asked_even_when_the_mode_is_on():
    """
    `-R 0.0.0.0:2222:localhost:22` publishes the far machine's ssh to
    whatever network this one is on. openssh makes the same split, and
    calls it `GatewayPorts`.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        with as_the_person(session):
            session.pymux.handle_command("forward-port -R 0.0.0.0:2222:localhost:22")

        asked = _questions(session)
        assert len(asked) == 1, asked
        # Both ends, because where it listens is the whole question.
        assert "0.0.0.0:2222" in asked[0] and "localhost:22" in asked[0], asked
        # And that the answer is not pymux's to give. Asking somebody to
        # confirm the dangerous bind without saying openssh may quietly
        # make it a safe one asks about something that may not happen.
        # Lillecarl/pyterm#446.
        assert "loopback only" in asked[0], asked


async def test_a_pane_is_asked_although_a_person_would_not_be():
    """
    **The hole this closes.** Any command a pane runs reaches the
    server, so without this any program on the far machine could bind
    a port on the machine somebody is sitting at.

    A command over a connection of its own is what a pane's CLI sends.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        await session.command("forward-port -L 8080:localhost:3000")

        asked = await once(
            lambda: _questions(session),
            2.0,
            "A pane's forward was made without anybody being asked.",
        )
        assert len(asked) == 1, asked
        assert "8080" in asked[0]


async def test_answering_yes_forwards_it():
    "The question carries the command that a yes runs, and -c stops it asking again."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        await session.command("forward-port -L 8080:localhost:3000")
        await once(
            lambda: _questions(session),
            2.0,
            "A pane's forward was never put as a question.",
        )

        answer = session.pymux.clients[0].answer()
        assert answer is not None

        # What a yes does: the same command again, with -c, from the
        # client that answered.
        with as_the_person(session):
            session.pymux.handle_command(answer)

        asked = await once(
            lambda: _forward_requests(seen),
            2.0,
            "A confirmed forward never reached the client.",
        )

    assert asked[0]["listen_port"] == 8080
    assert asked[0]["dest_port"] == 3000


async def test_a_pane_cannot_confirm_its_own_request():
    """
    **The gate would be one word wide without this.** `-c` is the
    answer to a question, and a question is answered at a keyboard. A
    pane that sends the flag itself answered nothing.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        await session.command("forward-port -c -L 8080:localhost:3000")

        asked = await once(
            lambda: _questions(session),
            2.0,
            "A pane confirmed its own forward.",
        )
        assert len(asked) == 1, asked


async def test_the_mode_can_ask_for_everything():
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g forward-mode ask")

        with as_the_person(session):
            session.pymux.handle_command("forward-port -L 8080:localhost:3000")

        assert len(_questions(session)) == 1


async def test_the_mode_can_refuse_everything():
    """
    `off` refuses before it asks anybody. A person who turned
    forwarding off does not want a question about it either.
    """
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g forward-mode off")

        said = await _errors_of(session, "forward-port -L 8080:localhost:3000")

        assert any("off" in line for line in said), said
        assert _questions(session) == []


async def test_removing_a_forward_is_never_asked():
    "Taking one away only removes something, so the reason to confirm does not apply."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True
        session.pymux.handle_command("set-option -g forward-mode ask")

        session.pymux.handle_command("unforward-port -L 8080")

        await once(
            lambda: _forward_requests(seen),
            2.0,
            "Removing a forward was not obeyed.",
        )
        assert _questions(session) == []


async def test_the_listing_says_so_when_there_is_nothing():
    async with over_connection() as session:
        await session.attach("the client", SIZE)

        said = "\n".join(await _listed(session, "list-forwards"))

    assert "No client is forwarding" in said, said


# ----------------------------------------------------------------------
# SOCKS: a forward with no destination. Lillecarl/pyterm#974.


def test_a_remote_forward_with_no_destination_is_socks():
    "`-R 1080` is openssh's reverse SOCKS proxy, and spells itself back that way."
    forward = parse_forward(Direction.REMOTE, "1080")

    assert forward.socks
    assert (forward.listen_host, forward.listen_port) == (LOOPBACK, 1080)
    assert forward.spell() == "-R localhost:1080"
    assert parse_forward(Direction.REMOTE, "0.0.0.0:1080").listen_host == "0.0.0.0"


def test_a_local_socks_forward_is_dash_d():
    forward = parse_socks(Direction.LOCAL, "1080")

    assert forward.socks
    assert forward.flag == "-D"
    assert forward.spell() == "-D localhost:1080"
    assert forward.dest == SOCKS
    assert not parse_forward(Direction.LOCAL, "1080:localhost:3000").socks


async def _socks5_to(port: int, host: str, dest_port: int) -> tuple[anyio.abc.SocketStream, int]:
    """
    A SOCKS5 client: connect to the proxy on `port`, ask for `host` and
    `dest_port` by name, and answer the stream and the reply code.
    """
    stream = await anyio.connect_tcp("127.0.0.1", port)
    await stream.send(b"\x05\x01\x00")
    assert await _exactly(stream, 2) == b"\x05\x00", "The proxy took no authentication."
    name = host.encode()
    await stream.send(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + dest_port.to_bytes(2, "big"))
    reply = await _exactly(stream, 10)
    assert reply[0] == 5
    return stream, reply[1]


async def _exactly(stream: anyio.abc.SocketStream, count: int) -> bytes:
    got = b""
    while len(got) < count:
        got += await stream.receive(count - len(got))
    return got


@pytest.mark.parametrize("direction", [Direction.REMOTE, Direction.LOCAL], ids=["-R", "-D"])
async def test_a_socks_forward_carries_bytes_to_where_each_connection_asks(direction):
    """
    The client asks for the echo by name, through the proxy. The upper
    case answer says the bytes went to the echo and back: `-R` reaches
    it from this side of the link, `-D` from the sshd's.
    """
    with fair_anyio.fail_after(10):
        async with echoing() as echo_port, ssh_connection() as connection:
            forwards = Forwards()
            opened = await forwards.add(connection, parse_socks(direction, "127.0.0.1:0"))

            assert opened.error == ""
            assert opened.port != ANY_PORT

            stream, reply = await _socks5_to(opened.port, "localhost", echo_port)
            async with stream:
                assert reply == 0
                await stream.send(b"hello")
                assert await _exactly(stream, 5) == b"HELLO"

            forwards.close()


async def test_a_remote_socks_forward_says_when_the_destination_refuses():
    "A port nothing listens on is a SOCKS refusal, and the link carries on."
    with fair_anyio.fail_after(10):
        async with ssh_connection() as connection:
            forwards = Forwards()
            opened = await forwards.add(connection, parse_socks(Direction.REMOTE, "127.0.0.1:0"))

            stream, reply = await _socks5_to(opened.port, "127.0.0.1", _free_port())
            await stream.aclose()

            assert reply == Reply.CONNECTION_REFUSED
            forwards.close()


async def test_a_remote_socks_forward_refuses_a_command_it_does_not_carry():
    "BIND (2) is not CONNECT, and the answer says so rather than hanging."
    with fair_anyio.fail_after(10):
        async with ssh_connection() as connection:
            forwards = Forwards()
            opened = await forwards.add(connection, parse_socks(Direction.REMOTE, "127.0.0.1:0"))

            async with await anyio.connect_tcp("127.0.0.1", opened.port) as stream:
                await stream.send(b"\x05\x01\x00")
                await _exactly(stream, 2)
                await stream.send(b"\x05\x02\x00\x01\x7f\x00\x00\x01\x00\x50")
                reply = await _exactly(stream, 10)

            assert reply[1] == Reply.COMMAND_NOT_SUPPORTED
            forwards.close()


async def test_the_client_says_socks_when_asked_for_a_forward_with_no_destination():
    "`forward-port -R 1080` crosses with an empty destination to a client that said it reads one."
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        client = session.pymux.clients[0].client
        client.can_forward = client.answers_socks = True

        with as_the_person(session):
            session.pymux.handle_command("forward-port -R 1080")

        asked = await once(lambda: _forward_requests(seen), 2.0, "The client was never asked to forward.")

    assert asked[0]["direction"] == "remote"
    assert (asked[0]["listen_port"], asked[0]["dest_host"]) == (1080, "")


async def test_a_client_older_than_socks_is_never_asked_for_it():
    """
    An older client opens a forward to an empty host and reports that
    it worked. So the server refuses before asking, and says what to
    upgrade.
    """
    seen = []

    async with over_connection(read_packet=seen.append) as session:
        await session.attach("the client", SIZE)
        session.pymux.clients[0].client.can_forward = True

        with as_the_person(session):
            said = await _errors_of(session, "forward-port -D 1080")

    assert any("older than SOCKS" in line for line in said), said
    assert _forward_requests(seen) == []


async def test_the_question_says_where_a_socks_proxy_connects_from():
    "A pane's request is confirmed, and a SOCKS exit reaches all this machine reaches."
    async with over_connection() as session:
        await session.attach("the client", SIZE)
        client = session.pymux.clients[0].client
        client.can_forward = client.answers_socks = True

        session.pymux.handle_command("forward-port -R 1080")

        assert _questions(session) == ["Forward -R localhost:1080 as SOCKS, connecting from this machine? (y/n)"]


async def test_a_program_asks_the_one_client_that_can_forward_among_several():
    """
    A phone running `pymux attach` on the server's machine forwards
    nothing, so beside one SSH client it leaves nothing to choose.
    Lillecarl/pyterm#975.
    """
    with fair_anyio.fail_after(10):
        async with over_connection() as session:
            await session.attach("on the server", SIZE)
            await session.attach("over ssh", SIZE)
            over_ssh = session.pymux.clients[1]
            over_ssh.client.can_forward = over_ssh.client.answers_socks = True

            session.pymux.handle_command("forward-port -R 1080")

            assert session.pymux.clients[0].confirmations == []
            assert [text for text, _ in over_ssh.confirmations] == [
                "Forward -R localhost:1080 as SOCKS, connecting from this machine? (y/n)"
            ]


async def test_the_forwards_table_says_why_one_is_not_open():
    "pymux-mcp reads a failed SOCKS forward's reason there, rather than waiting it out."
    from pymux.query import ask

    with fair_anyio.fail_after(10):
        async with over_connection() as session:
            await session.attach("the client", SIZE)
            session.pymux.clients[0].client.forwards = [
                {"direction": "remote", "listen_host": "127.0.0.1", "port": 0, "dest": SOCKS, "error": "in use"}
            ]

            answer = await ask(session.pymux, "SELECT listening, error FROM forwards WHERE dest = 'socks'", {}, 10, 5.0)

    assert answer.rows == [("127.0.0.1:0", "in use")]
