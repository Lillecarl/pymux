"""
The forwarded ports of one SSH client, and the listeners behind them.

**The client owns this table and the server holds a copy to draw.** A
forward is a call on the `asyncssh` connection that `client/ssh.py`
already has, so only this side can make one, and the far side is a
normal sshd that gains nothing. It is the property the whole `ssh://`
client is built on. Lillecarl/pyterm#438.

**A reconnect is what this class is for.** `Relink.again`
builds a new connection, and every listener of the old one dies with
it. So the table keeps what the person asked for, separately from what
is open, and opens the wanted set again on the new connection. openssh
cannot do this: `~C` and its forwards go with the link.

`pymux/core/forwarding.py` holds what a forward is. This holds the live ones.
"""

from __future__ import annotations

import time
import weakref
from typing import TYPE_CHECKING, Any, NamedTuple, override

from pymux.core.forwarding import ANY_PORT, LOOPBACK_NAMES, Direction, Forward

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable

    from asyncssh import SSHClientConnection, SSHListener
    from asyncssh.forward import SSHForwarderCoro
    from asyncssh.session import SSHTCPSessionFactory

__all__ = [
    "Forwards",
    "Opened",
    "Wanted",
]


class Where(NamedTuple):
    """
    What names a forward for removing it, and what two forwards may not
    share: the machine that listens, and where on it.
    """

    direction: Direction
    host: str
    port: int


class Wanted(NamedTuple):
    """
    One forward as it was asked for.

    **`idle` is what separates the two kinds.** A person's forward has
    none: it listens exactly where they said, and it stays until they
    remove it. A forward pymux opened by itself, for a loopback URL,
    has one -- and with it comes the licence to move, because the URL
    is rewritten to whatever port was really free, so the number was
    never the person's to begin with. Lillecarl/pyterm#439.
    """

    forward: Forward
    idle: float | None = None
    #: A port from a URL's query, which the URL cannot be rewritten to
    #: leave: see `forwarding.Loopback.movable`.
    fixed: bool = False

    @property
    def ours(self) -> bool:
        "Whether pymux opened it for a URL, rather than a person asking."
        return self.idle is not None

    @property
    def may_move(self) -> bool:
        "Whether another port will do when the one asked for is taken."
        return self.ours and not self.fixed


class Opened(NamedTuple):
    """
    One forward as it stands, for the server to draw.

    `port` is the number really bound. It differs from the number
    asked for when the person asked for any, and when a URL's own port
    was taken here. `error` is why it is not open, and is empty while
    it is. `ours` is whether pymux opened it by itself, for a loopback
    URL; one of those is reaped when idle, so the listing says so.
    Lillecarl/pyterm#450.

    `live` is how many connections it carries now, and `left` how many
    seconds one of pymux's has until it is reaped: `None` for a
    person's, and for one in use, whose clock has not started.
    Lillecarl/pyterm#489.
    """

    forward: Forward
    port: int
    error: str
    ours: bool = False
    live: int = 0
    left: float | None = None

    def report(self) -> dict[str, Any]:
        """
        What crosses the wire to the server's copy.

        The port is the one really bound and not the one asked for, so
        that the listing shows a person the number they can connect to.
        """
        return {
            "direction": str(self.forward.direction),
            "listen_host": self.forward.listen_host,
            "port": self.port,
            "dest": self.forward.dest,
            "error": self.error,
            "ours": self.ours,
            "live": self.live,
            "left": self.left,
        }


class Forwards:
    """
    What this client was asked to forward, and what is open of it.

    **Wanting and having are kept apart on purpose.** A forward that
    the far sshd refuses, or whose port is busy here, stays in the
    table with the reason beside it: the person sees why, and the next
    reconnect tries it again rather than forgetting it.
    """

    def __init__(self) -> None:
        self._wanted: dict[Where, Wanted] = {}
        self._open: dict[Where, SSHListener] = {}
        self._ports: dict[Where, int] = {}
        self._errors: dict[Where, str] = {}
        #: When each forward last did anything: a connection arrived,
        #: one ended, or bytes went through it.
        self._used: dict[Where, float] = {}
        #: The connections each forward is carrying right now, held as
        #: the forwarder object asyncssh made for each one. A forward
        #: carrying any is busy however quiet it is, which is what a
        #: held-open websocket looks like.
        #:
        #: **A set of handles rather than a count**, because asyncssh
        #: can report the same connection's end twice and `discard` does
        #: not care, where a counter has to be told not to. Weak, so
        #: that a forwarder nothing else holds cannot keep a forward
        #: looking busy for ever: if it has been collected, its
        #: connection is gone.
        self._live: dict[Where, weakref.WeakSet[object]] = {}

    def __len__(self) -> int:
        return len(self._wanted)

    def _now(self) -> float:
        """
        The clock the idle time is measured on.

        **The world's clock and not the loop's.** A laptop that slept
        for eight hours really has left a forward unused for eight
        hours, and `time.monotonic` does not run while it sleeps. A
        method so that a test can move it without waiting.
        """
        return time.time()

    # ------------------------------------------------------------------
    # What the person asked for.

    async def add(
        self,
        connection: SSHClientConnection,
        forward: Forward,
        idle: float | None = None,
        fixed: bool = False,
    ) -> Opened:
        """
        Want this forward, and open it now.

        A forward that listens where one already does replaces it, so
        that asking twice is not two listeners racing for one port.

        **A forward pymux made for itself never replaces one.** `idle`
        is what says it is one: pymux chose the port from a URL, and a
        person who typed `forward-port` for that same port chose it on
        purpose. Taking theirs away would be pymux answering a question
        nobody asked it. Lillecarl/pyterm#439.
        """
        where = _where(forward)
        wanted = Wanted(forward, idle, fixed)
        standing = self._wanted.get(where)

        if wanted.ours and standing is not None:
            if standing.forward != forward:
                return Opened(
                    forward,
                    forward.listen_port,
                    "%s already goes to %s" % (forward.listen, standing.forward.dest),
                    ours=True,
                )
            if where in self._open:
                # The same URL again. The listener is up, so this is a
                # use of it and not a new one.
                self._wanted[where] = wanted
                self._used[where] = self._now()
                return self._one(where)

        self._discard(where)
        self._wanted[where] = wanted
        return await self._open_one(connection, wanted)

    def remove(self, where: Where) -> Forward | None:
        """
        Stop wanting the forward a person named, and close it.

        **The name is the one the person was shown.** The table is keyed
        by what was asked for, and `list-forwards` draws what was bound:
        `forward-port -L 0:...` is filed under port 0 and shown at the
        number that was free, so the number on screen is the only one a
        person can type back. An exact key still wins, so a spelling
        that names the entry itself is never read as a neighbour's.
        Lillecarl/pyterm#443.
        """
        key = self._named(where)
        return None if key is None else self._discard(key)

    def _named(self, where: Where) -> Where | None:
        """
        The key a person's name reaches, or `None`.

        The direction and the host have to agree, and the port counts as
        either the one asked for or the one bound, so both spellings a
        person has seen find the same entry.
        """
        if where in self._wanted:
            return where

        for key in self._wanted:
            if key.direction is not where.direction:
                continue
            if not _same_host(key.host, where.host):
                continue
            if where.port == key.port or where.port == self._ports.get(key):
                return key
        return None

    def _discard(self, key: Where) -> Forward | None:
        "Take one entry out by its own key, without reading the name."
        self._close_one(key)
        self._ports.pop(key, None)
        self._errors.pop(key, None)
        self._used.pop(key, None)
        self._live.pop(key, None)
        wanted = self._wanted.pop(key, None)
        return None if wanted is None else wanted.forward

    # ------------------------------------------------------------------
    # What the listeners report back, from asyncssh's own callbacks.

    def _began(self, where: Where, carrier: object) -> None:
        self._live.setdefault(where, weakref.WeakSet()).add(carrier)
        self._used[where] = self._now()

    def _ended(self, where: Where, carrier: object) -> None:
        # `discard`, so that the same connection ending twice is the
        # same answer, and so that a listener already replaced can
        # still report one of its own without raising.
        carrying = self._live.get(where)
        if carrying is not None:
            carrying.discard(carrier)
        self._used[where] = self._now()

    def _carried(self, where: Where) -> None:
        "Bytes went through it, which is use even with nothing opening."
        self._used[where] = self._now()

    def reap(self, now: float | None = None) -> list[Forward]:
        """
        Close and forget every forward nothing has used lately.

        Only a forward with an idle time, which is one pymux opened for
        a URL. A person's forward is never reaped: they asked for it.

        **A forward carrying a connection is never idle, whatever the
        clock says.** That is the case the count is for: a page holding
        a websocket open sends nothing for minutes at a time, and the
        number of open connections is the only thing that separates it
        from a tab somebody closed. `_Counting` keeps the number, out of
        asyncssh's own callbacks.

        So the clock starts when the last connection ends, and measures
        a forward that nothing is using rather than one that is quiet.
        Lillecarl/pyterm#439.
        """
        if now is None:
            now = self._now()

        gone = []
        for where, wanted in list(self._wanted.items()):
            if wanted.idle is None:
                continue
            if self._live.get(where):
                continue
            if now - self._used.get(where, now) < wanted.idle:
                continue
            gone.append(wanted.forward)
            self._discard(where)

        return gone

    def close(self) -> None:
        "Close every listener, and keep wanting them."
        for where in list(self._open):
            self._close_one(where)

    # ------------------------------------------------------------------
    # The connection under them.

    async def reopen(self, connection: SSHClientConnection) -> str:
        """
        Open the wanted set on a new connection.

        **Nothing here raises.** This runs on the way back from a link
        that dropped, and a port that has since been taken must not
        stop the person's panes coming back. The reason lands beside
        the forward instead, where `list-forwards` shows it.

        Answers what to tell the person, or "" when every forward came
        back exactly as it was. **A forward that came back on another
        port is the case worth a sentence.** One that asked for any
        free port rarely gets the same one twice, and whatever was
        pointed at the old number -- a browser tab, a CDP client, a
        script -- is pointing at nothing. Saying the new number is the
        only way to find out short of `list-forwards`.
        Lillecarl/pyterm#444.
        """
        # A forward whose idle time ran out while the link was down has
        # nothing to come back for.
        self.reap()

        was = dict(self._ports)
        # **Close them, never just forget them.** The listeners belong
        # to this table: `_listen` supplies its own protocol factory,
        # so asyncssh does not register them against the connection and
        # does not close them when it goes. A forgotten listener still
        # holds its port, and the rebind below would fail on the very
        # port it is trying to restore.
        self.close()

        moved = []
        lost = []

        for wanted in list(self._wanted.values()):
            forward = wanted.forward
            where = _where(forward)
            opened = await self._open_one(connection, wanted, was.get(where))

            if opened.error:
                lost.append("%s (%s)" % (forward.spell(), opened.error))
            elif where in was and was[where] != opened.port:
                moved.append("%s is now on %d" % (forward.spell(), opened.port))

        return " ".join(
            part
            for part in (
                "Forwarding moved: %s." % ("; ".join(moved),) if moved else "",
                "Could not forward %s." % ("; ".join(lost),) if lost else "",
            )
            if part
        )

    async def _open_one(self, connection: SSHClientConnection, wanted: Wanted, had: int | None = None) -> Opened:
        """
        Open one wanted forward. `had` is the port it was bound to before
        the link went.

        **A forward on any free port asks for the one it had first.** A
        reconnect is a new SSH connection, and any free port is a new
        number each time, so whatever was pointed at the old one -- a
        browser's proxy, a CDP client -- would point at nothing after
        every server upgrade. The old connection closed before this one
        dialled, so its port is free unless somebody took it meanwhile,
        and then any free port does again. Lillecarl/pyterm#978.
        """
        forward = wanted.forward
        where = _where(forward)

        #: **The name of a forward stays the port it was asked for.**
        #: A second try on any free port is a different bind and the
        #: same forward: `Where` holds the URL's number, `_ports` holds
        #: the one really bound, and the URL is rewritten to that. Two
        #: URL forwards that both fall back therefore keep their own
        #: entries -- with `ANY_PORT` in the name they would share one
        #: and the second would close the first. Lillecarl/pyterm#443.
        tries = [forward]
        if wanted.may_move and forward.listen_port != ANY_PORT:
            tries.append(forward._replace(listen_port=ANY_PORT))
        if forward.listen_port == ANY_PORT and had:
            tries.insert(0, forward._replace(listen_port=had))

        error = ""

        for attempt in tries:
            try:
                listener = await self._listen(connection, attempt, where)
            except Exception as raised:
                error = _why(raised)
                continue

            self._open[where] = listener
            self._errors.pop(where, None)
            # The number really bound, which is news when the person
            # asked for any free port. Both directions answer it: a
            # local listener reports what the operating system gave,
            # and a remote one reports what the far sshd put in its
            # `tcpip-forward` reply. The fallback is for a listener
            # that reports nothing.
            self._ports[where] = listener.get_port() or attempt.listen_port
            self._used[where] = self._now()
            # A new listener carries nothing yet. The old one's
            # connections went with it, and a late end from one of them
            # discards a handle this set never held.
            self._live[where] = weakref.WeakSet()
            return self._one(where)

        self._errors[where] = error
        self._ports[where] = forward.listen_port
        return Opened(forward, forward.listen_port, error, ours=wanted.idle is not None)

    async def _listen(self, connection: SSHClientConnection, forward: Forward, where: Where) -> SSHListener:
        """
        Ask asyncssh for the listener of this forward.

        The two arms sit where openssh's two flags sit: a local forward
        listens on this machine and the far sshd opens the destination,
        a remote one asks the far sshd to listen and opens the
        destination from here.

        **The local arm is `forward_local_port` taken apart.** That
        method offers one hook, `accept_handler`, which fires when a
        connection arrives and never when one ends -- so a table built
        on it can only measure silence, not use. Everything below is
        what `forward_local_port` does, with the protocol factory
        supplied rather than hardcoded, so that `_Counting` sees all
        three callbacks. asyncssh still carries every byte, and its
        flow control and half-close handling are untouched.

        A remote forward gets none of this: `forward_remote_port` takes
        no factory, the far sshd owns the listener, and a remote
        forward is never one pymux opened for itself.

        A SOCKS forward is counted by neither arm: a person makes one,
        and a person's forward is never reaped. Lillecarl/pyterm#974.
        """
        if forward.socks:
            if forward.direction is Direction.REMOTE:
                from .socks import answer

                def socks_for(_orig_host: str, _orig_port: int) -> Callable[..., Awaitable[None]]:
                    return answer

                return await connection.start_server(socks_for, forward.listen_host, forward.listen_port)
            return await connection.forward_socks(forward.listen_host, forward.listen_port)

        if forward.direction is Direction.REMOTE:
            return await connection.forward_remote_port(
                forward.listen_host,
                forward.listen_port,
                forward.dest_host,
                forward.dest_port,
            )

        # asyncio, deliberately: asyncssh is an asyncio library and
        # this is the loop it is already running on.
        import asyncio

        from asyncssh.listener import create_tcp_local_listener

        async def tunnel(session_factory: SSHTCPSessionFactory[bytes], orig_host: str, orig_port: int):
            return await connection.create_connection(
                session_factory,
                forward.dest_host,
                forward.dest_port,
                orig_host,
                orig_port,
            )

        counting = _counting_forwarder()

        return await create_tcp_local_listener(
            connection,
            asyncio.get_running_loop(),
            lambda: counting(connection, tunnel, self, where),
            forward.listen_host,
            forward.listen_port,
        )

    def _close_one(self, where: Where) -> None:
        listener = self._open.pop(where, None)
        if listener is not None:
            listener.close()

    # ------------------------------------------------------------------

    def _one(self, where: Where) -> Opened:
        wanted = self._wanted[where]
        live = len(self._live.get(where, ()))
        left = None
        if wanted.idle is not None and not live:
            now = self._now()
            left = max(0.0, self._used.get(where, now) + wanted.idle - now)
        return Opened(
            wanted.forward,
            self._ports.get(where, wanted.forward.listen_port),
            self._errors.get(where, ""),
            ours=wanted.idle is not None,
            live=live,
            left=left,
        )

    def opened(self) -> list[Opened]:
        "Every wanted forward, with the port it got or the reason it has none."
        return [self._one(where) for where in self._wanted]

    def report(self) -> list[dict[str, Any]]:
        "The whole table, for the copy the server draws."
        return [one.report() for one in self.opened()]


def _where(forward: Forward) -> Where:
    return Where(forward.direction, forward.listen_host, forward.listen_port)


def _same_host(one: str, other: str) -> bool:
    """
    Whether two listening addresses name the same machine.

    **Every loopback name does.** `localhost`, `127.0.0.1` and `::1`
    are the machine itself, and neither which one a person wrote nor
    which one a default supplied may decide whether a forward is found.
    Lillecarl/pyterm#443.
    """
    return one == other or (one in LOOPBACK_NAMES and other in LOOPBACK_NAMES)


#: Built once, on the first local forward. See `_counting_forwarder`.
_counting: type | None = None


def _counting_forwarder() -> type:
    """
    asyncssh's own local forwarder, with its three callbacks counted.

    **This reaches one name asyncssh does not export**, and the reason
    is worth the line. Read in asyncssh 2.24.0: `forward_local_port`
    builds its protocol factory inside `create_tcp_forward_listener`
    and offers no way to replace it, so the only public signal a
    forward gives is `accept_handler` -- a connection arrived. Nothing
    says one ended. The alternative to subclassing is to carry the
    bytes ourselves, which means reimplementing asyncssh's flow control
    and its half-close handling; this keeps both and adds three
    counters. A version that moves the name breaks here at import,
    loudly, which is the failure worth having.

    Built on first use, so that importing this module still costs no
    asyncssh. Lillecarl/pyterm#439.
    """
    global _counting

    if _counting is not None:
        return _counting

    from asyncssh.forward import SSHLocalPortForwarder

    class _Counting(SSHLocalPortForwarder):
        "One forwarded connection, telling the table what it does."

        def __init__(
            self, connection: SSHClientConnection, coro: SSHForwarderCoro, table: Forwards, where: Where
        ) -> None:
            super().__init__(connection, coro)
            self._table = table
            self._where = where

        @override
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self._table._began(self._where, self)
            super().connection_made(transport)

        @override
        def connection_lost(self, exc: Exception | None) -> None:
            # **asyncssh reports this twice when the far side refuses
            # the channel**: `SSHLocalForwarder._forward` calls it by
            # hand on `ChannelOpenError`, and asyncio calls it again
            # when the transport really closes. Saying which connection
            # ended rather than that one did makes the second report
            # the same answer as the first.
            self._table._ended(self._where, self)
            super().connection_lost(exc)

        @override
        def data_received(self, data: bytes, datatype: int | None = None) -> None:
            # **One direction only: bytes from the browser.** The peer
            # that carries the other way is built by asyncssh inside
            # `SSHLocalForwarder._forward` and is a plain
            # `SSHForwarder`, so a download stamps nothing. It does not
            # matter, and must not be made to: a connection that is
            # receiving is a connection that is open, and `_live` holds
            # the forward on its own. This stamp is what keeps the
            # clock honest once the last connection has gone.
            self._table._carried(self._where)
            super().data_received(data, datatype)

    _counting = _Counting
    return _Counting


def _why(error: Exception) -> str:
    """
    What to show a person about a forward that did not open.

    asyncssh raises `ChannelListenError` when the far sshd refuses,
    which is nearly always `AllowTcpForwarding no` or a port already
    taken there, and `OSError` when a local bind fails. Neither spells
    itself usefully with the class name in front, so this takes the
    message and falls back to the class only when there is none.
    """
    message = str(error).strip()
    return message or type(error).__name__
