"""
The D-Bus side of the polkit agent, and what a client's box asks of it.

**One agent per logind session, and only for the session polkit puts
this server in.** polkitd lets a caller register for that session and
no other. A process in a session is in it; a process in none, as a
server started from a login is (`pymux/options/scope.py`), is in its
user's display session, which logind elects among the user's logins.
Every pane is where the server is, so one registration covers every
program in every pane. A server on a desktop finds the desktop's agent
already there, and is refused; pymux then serves nothing, says why once
in its log, and tries again now and then.

**The handler replies later, from a task of this server's.** dbus-fast
runs a coroutine handler as a bare asyncio task that no cancel scope
here reaches. So the call is taken by a plain message handler, the
request runs in the agent's task group, and the reply goes out when the
request ends, whatever ended it: an answer, a person's no, polkitd's
cancel, the option going off or an upgrade.

**Only polkitd may ask.** A call from any other bus name is refused,
so no program on the machine can put a box of its own words up. The
password never reaches the caller either way: it goes to polkit's
helper, which checks it against PAM.

Linux only, and only with dbus-fast, which the `wayland` extra carries.
Elsewhere `available` is False and the option does nothing.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import shlex
import sys
import weakref
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

import anyio
import psutil
from libpymux.protocol import Capability, Field, Packet, PolkitReply

from ..enums import PolkitAudience, PolkitUnattended, Woke
from .policy import audience, may_answer
from .remote import POLKIT_ANSWERERS_KEY, RemoteRequest, ask_packet, remote_of, update
from .requests import Outcome, Requests

if TYPE_CHECKING:
    import anyio.abc
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
    from dbus_fast import Message as BusMessage
    from dbus_fast.aio import MessageBus
    from libpymux.protocol import Message

    from ..connection.client_state import ClientState
    from ..core.main import Pymux
    from ..mirror.link import PeerLink
    from ..mirror.peer import Peer
    from .requests import Request

__all__ = ["AgentState", "PolkitAgent", "available"]

logger = logging.getLogger(__name__)

POLKIT_NAME: Final = "org.freedesktop.PolicyKit1"
AUTHORITY_PATH: Final = "/org/freedesktop/PolicyKit1/Authority"
AUTHORITY_INTERFACE: Final = "org.freedesktop.PolicyKit1.Authority"
AGENT_INTERFACE: Final = "org.freedesktop.PolicyKit1.AuthenticationAgent"
AGENT_PATH: Final = "/org/pyterm/pymux/PolkitAgent"
#: What every answer but a yes is. polkitd reads any error as "dismissed".
CANCELLED_ERROR: Final = "org.freedesktop.PolicyKit1.Error.Cancelled"

LOGIN_NAME: Final = "org.freedesktop.login1"
LOGIN_PATH: Final = "/org/freedesktop/login1"

#: How soon an agent that stopped tries again: polkitd restarted, or the bus broke.
RETRY_SECONDS: Final = 5.0
#: How soon a refused registration is tried again. The agent of the
#: image before an upgrade holds the session until polkitd sees its bus
#: name go, which can come after the new image asks; and a desktop's
#: agent can leave. A refusal is logged once, not at each try.
REFUSED_RETRY_SECONDS: Final = 10.0
#: How long a goodbye to polkitd may take when the agent stops.
UNREGISTER_SECONDS: Final = 2.0


class AgentState(StrEnum):
    "Where the agent is, for the log, `#{polkit_agent}` and `pymux diagnose`."

    OFF = "off"
    #: No client that may answer is attached, and `polkit-unattended`
    #: says to step aside until one is.
    ASIDE = "aside"
    #: Not Linux, no dbus-fast, or no system bus.
    UNAVAILABLE = "unavailable"
    #: polkitd said no: no session, or another agent holds it.
    REFUSED = "refused"
    SERVING = "serving"
    #: `upgrade-server` stopped it.
    PAUSED = "paused"


def available() -> bool:
    "Whether an agent can be served here at all."
    if sys.platform != "linux":
        return False
    try:
        import dbus_fast  # noqa: F401
    except ImportError:
        return False
    return True


def locale_name() -> str:
    "The language polkitd writes its messages in: the server's own."
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name)
        if value:
            return value
    return "C"


def command_line(pid: int | None) -> str:
    "A process's command line, or empty when it is gone."
    if pid is None:
        return ""
    try:
        return shlex.join(psutil.Process(pid).cmdline())
    except psutil.Error:
        return ""


class PolkitAgent:
    "The agent of one server, while `polkit-agent` is on."

    def __init__(self, pymux: Pymux) -> None:
        self.pymux = pymux
        self.requests = Requests(self._changed)
        self.state = AgentState.OFF
        #: Why polkitd or the bus said no, while `state` says so.
        self.reason = ""
        self.session_id = ""
        self.paused = False
        self._changed_event = anyio.Event()
        self._scope: anyio.CancelScope | None = None
        self._tasks: anyio.abc.TaskGroup | None = None
        #: The unique bus name of polkitd, the only caller answered.
        self._authority = ""
        #: The requests owners showed this server's person, oldest first.
        self.remote: list[RemoteRequest] = []
        #: What each peer link was last sent of each request, by ident:
        #: an unchanged request goes once, and a link answers only what
        #: it was shown. Weak, since a link that goes is never named again.
        self._sent: weakref.WeakKeyDictionary[PeerLink, dict[str, Message]] = weakref.WeakKeyDictionary()

    def _changed(self) -> None:
        self.pymux.invalidate(Woke.POLKIT_CHANGED)
        self._tell_links()

    # What a client's box asks.

    def clients_that_may_answer(self) -> list[ClientState]:
        web = self.pymux.options.polkit_web
        return [one for one in self.pymux.clients if may_answer(one, web)]

    def audience_of(self, request: Request | RemoteRequest) -> list[ClientState]:
        "The clients that show `request` now."
        place = None
        if request.pane_id is not None:
            found = self.pymux.place_of_pane_id(request.pane_id)
            place = None if found is None else (found[0], found[1])
        return audience(
            self.clients_that_may_answer(),
            place,
            lambda client_state: client_state.session.arrangement.get_active_window_for(client_state.app),
            self.pymux.options.polkit_audience,
        )

    def anything_waits(self) -> bool:
        "Whether any request waits, this server's or a peer link's: the cheap question before `shown_to`."
        return bool(self.requests.pending or self.remote)

    def shown_to(self, client_state: ClientState) -> Request | RemoteRequest | None:
        "The request a client shows: the oldest of this server's it is in the audience of, then of a peer link's."
        for request in self.requests.pending:
            if request.outcome is None and client_state in self.audience_of(request):
                return request
        for remote in self.remote:
            if client_state in self.audience_of(remote):
                return remote
        return None

    def answer(self, client_state: ClientState, text: str) -> bool:
        "What a person typed into the box. Only a client the request shows to answers it."
        request = self.shown_to(client_state)
        if isinstance(request, RemoteRequest):
            answered = request.reply(PolkitReply.ANSWER, text)
            self.pymux.invalidate(Woke.POLKIT_CHANGED)
            return answered
        return request is not None and self.requests.answer(request, text)

    def dismiss(self, client_state: ClientState) -> None:
        "A person said no: the request ends for every client."
        request = self.shown_to(client_state)
        if isinstance(request, RemoteRequest):
            request.reply(PolkitReply.REFUSE)
            self._forget(request)
        elif request is not None:
            self.requests.end(request, Outcome.DISMISSED)

    def next_user(self, client_state: ClientState) -> None:
        request = self.shown_to(client_state)
        if isinstance(request, RemoteRequest):
            request.reply(PolkitReply.NEXT_USER)
        elif request is not None:
            self.requests.next_user(request)

    # The owner's end of a peer link: a person reaches this server's
    # panes through a server of their own. Lillecarl/pyterm#1094.

    def links_that_may_answer(self) -> list[PeerLink]:
        "The peer links whose peer said somebody there may answer."
        return [link for link in self.pymux.peer_links() if link.can(Capability.POLKIT) and link.polkit_answerers]

    def links_of(self, request: Request) -> list[PeerLink]:
        "The links that show `request`: those that mirror its pane, else every link that may answer."
        links = self.links_that_may_answer()
        if request.pane_id is None or self.pymux.options.polkit_audience is PolkitAudience.ALL:
            return links
        mirroring = [link for link in links if request.pane_id in link.sources]
        return mirroring or links

    def _tell_links(self) -> None:
        "Give each link what changed of the requests it shows, and end those it no longer does."
        for link in self.pymux.peer_links():
            sent = self._sent.setdefault(link, {})
            shown = {request.ident: request for request in self.requests.pending if link in self.links_of(request)}
            for ident in [ident for ident in sent if ident not in shown]:
                del sent[ident]
                link.polkit_ended(ident)
            for ident, request in shown.items():
                packet = ask_packet(request)
                if sent.get(ident) != packet:
                    sent[ident] = packet
                    link.show_polkit(ident, packet)

    def link_replied(self, link: PeerLink, packet: Message) -> None:
        "What a peer's person did with a request this link was shown. A link not shown it is not heard."
        ident = str(packet.get(Field.REQUEST, ""))
        request = next((one for one in self.requests.pending if one.ident == ident), None)
        if request is None or ident not in self._sent.get(link, {}):
            return
        reply = packet.get(Field.REPLY)
        if reply == PolkitReply.ANSWER:
            self.requests.answer(request, str(packet.get(Field.DATA, "")))
        elif reply == PolkitReply.REFUSE:
            self.requests.end(request, Outcome.DISMISSED)
        elif reply == PolkitReply.NEXT_USER:
            self.requests.next_user(request)

    def link_answerers(self, link: PeerLink, packet: Message) -> None:
        "Whether anybody at a link's peer may answer, as it says."
        answerers = bool(packet.get(Field.DATA))
        # An unchanged value tells nobody anything. Reacting to it anyway
        # echoes between two servers that dial each other, without end.
        if link.polkit_answerers == answerers:
            return
        link.polkit_answerers = answerers
        self.clients_changed()
        self._tell_links()

    def link_gone(self, link: PeerLink) -> None:
        self._sent.pop(link, None)
        self.clients_changed()

    # The peer's end: an owner shows this server's person its requests.

    def remote_asked(self, peer: Peer, packet: Message) -> None:
        ident = str(packet.get(Field.REQUEST, ""))
        remote = next((one for one in self.remote if one.ident == ident and one.send == peer.send), None)
        if remote is None:
            remote = remote_of(packet, peer.server or peer.address, peer.send)
            self.remote.append(remote)
        else:
            update(remote, packet)
        owner_pane = packet.get(Field.PANE_ID)
        mirror = peer.tree.panes.get(owner_pane) if isinstance(owner_pane, int) else None
        remote.pane_id = None if mirror is None else mirror.pane_id
        self.pymux.invalidate(Woke.POLKIT_CHANGED)

    def remote_done(self, peer: Peer, ident: str) -> None:
        for remote in [one for one in self.remote if one.ident == ident and one.send == peer.send]:
            self._forget(remote)

    def owner_gone(self, peer: Peer) -> None:
        "A link to an owner went: what it showed here ends with it."
        for remote in [one for one in self.remote if one.send == peer.send]:
            self._forget(remote)

    def _forget(self, remote: RemoteRequest) -> None:
        if remote in self.remote:
            self.remote.remove(remote)
            self.pymux.invalidate(Woke.POLKIT_CHANGED)

    def tell_owners(self) -> None:
        "Tell each owner this server links to whether anybody here may answer its requests."
        owners = [
            peer
            for peer in self.pymux.peers.by_address.values()
            if peer.connected and peer.accepted and peer.can(Capability.POLKIT)
        ]
        if not owners:
            return
        answerers = bool(self.clients_that_may_answer())
        for peer in owners:
            # Only a change: `clients_changed` runs on every client that comes or goes.
            peer.say_keyed(POLKIT_ANSWERERS_KEY, {Field.CMD: Packet.POLKIT_ANSWERERS, Field.DATA: answerers})

    # Requests from polkitd.

    def begin(
        self,
        cookie: str,
        action_id: str,
        message: str,
        details: dict[str, str],
        users: list[str],
    ) -> Request:
        "A request arrives. It waits for a person, or ends at once when nobody may answer and the agent steps aside."
        request = self.requests.add(cookie, action_id, message, details, users)
        pane = self.pymux.panes.pane_running(request.subject_pid or 0)
        request.pane_id = None if pane is None else pane.pane_id
        request.program = command_line(request.subject_pid)
        if not self.wanted():
            logger.info("A polkit request for %s found nobody attached to answer it.", action_id)
            self.requests.end(request, Outcome.UNATTENDED)
        return request

    # Lifecycle, as `Portal` has it.

    def wanted(self) -> bool:
        """
        Whether to be the agent now, the option aside.

        **Not while nobody may answer**, unless `polkit-unattended` says
        to wait. A session agent outranks the one systemctl, run0 and
        pkexec start in a pane, so an agent with nobody to ask would
        refuse prompts that work without it: a person on `pymux web`
        alone would lose `systemctl` in a pane.
        """
        if self.pymux.options.polkit_unattended is PolkitUnattended.WAIT:
            return True
        return bool(self.clients_that_may_answer()) or bool(self.links_that_may_answer())

    def clients_changed(self) -> None:
        "A client or a peer's person came, went, or became read-only: serve, or step aside; and tell the owners."
        self._changed_event.set()
        if self._scope is not None and not self.wanted():
            self._scope.cancel()
        self.tell_owners()

    def option_changed(self) -> None:
        "`polkit-agent` or `polkit-unattended` moved: stop, and start again as they say."
        self._changed_event.set()
        if self._scope is not None:
            self._scope.cancel()

    async def pause(self) -> None:
        """
        Stop for `upgrade-server`. polkitd forgets an agent whose bus
        name goes, and the exec closes the connection; the new image
        registers again. A request that waited ends as "dismissed".
        """
        self.paused = True
        self.option_changed()

    def resume(self) -> None:
        "An upgrade that failed: serve again."
        self.paused = False
        self._changed_event.set()

    async def keep(self) -> None:
        "Serve whenever the option allows. Never returns."
        while True:
            retry = math.inf
            if self.paused:
                self.state = AgentState.PAUSED
            elif not self.pymux.options.polkit_agent:
                self.state = AgentState.OFF
            elif not available():
                self.state = AgentState.UNAVAILABLE
                self.reason = "needs Linux and dbus-fast"
            elif not self.wanted():
                self.state = AgentState.ASIDE
            else:
                with anyio.CancelScope() as self._scope:
                    try:
                        retry = await self._serve()
                    except Exception:
                        logger.exception("The polkit agent stopped.")
                        retry = RETRY_SECONDS
                self._scope = None
                self.requests.end_all(Outcome.STOPPED)
                if self.state is AgentState.SERVING:
                    self.state = AgentState.OFF
            with anyio.move_on_after(retry):
                await self._changed_event.wait()
            self._changed_event = anyio.Event()

    async def _serve(self) -> float:
        "Hold the registration until it ends. Answers how soon to try again."
        from dbus_fast import BusType
        from dbus_fast.aio import MessageBus

        try:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except (OSError, ValueError) as e:
            self.state, self.reason = AgentState.UNAVAILABLE, "no system bus: %s" % (e,)
            logger.info("No polkit agent: %s.", self.reason)
            return math.inf
        try:
            async with anyio.create_task_group() as tasks:
                self._tasks = tasks
                retry = await self._registered(bus)
                # The restart watch and any reply still waiting end with it.
                tasks.cancel_scope.cancel()
            return retry
        finally:
            self._tasks = None
            bus.disconnect()

    async def _registered(self, bus: MessageBus) -> float:
        from dbus_fast import DBusError, Variant

        try:
            self.session_id, by_display = await _session_of(bus, os.getpid(), os.getuid())
            self._authority = await _owner_of(bus, POLKIT_NAME)
        except DBusError as e:
            # No signal says when a session or polkitd appears, so this
            # tries again on the refusal's clock, and says so once.
            if (self.state, self.reason) != (AgentState.UNAVAILABLE, e.text):
                logger.info("No polkit agent: %s.", e.text)
            self.state, self.reason = AgentState.UNAVAILABLE, e.text
            return REFUSED_RETRY_SECONDS
        restart = anyio.Event()
        sessions_moved, moves = anyio.create_memory_object_stream[None](math.inf)
        bus.add_message_handler(lambda message: self._on_message(bus, message, restart, sessions_moved))
        await _add_match(bus, "sender='org.freedesktop.DBus',member='NameOwnerChanged',arg0='%s'" % (POLKIT_NAME,))
        if by_display:
            for member in ("SessionNew", "SessionRemoved"):
                await _add_match(
                    bus, "sender='%s',interface='%s.Manager',member='%s'" % (LOGIN_NAME, LOGIN_NAME, member)
                )
        subject = ["unix-session", {"session-id": Variant("s", self.session_id)}]
        try:
            await _call(
                bus,
                POLKIT_NAME,
                AUTHORITY_PATH,
                AUTHORITY_INTERFACE,
                "RegisterAuthenticationAgent",
                "(sa{sv})ss",
                [subject, locale_name(), AGENT_PATH],
            )
        except DBusError as e:
            if (self.state, self.reason) != (AgentState.REFUSED, e.text):
                logger.info("polkitd refused the agent for session %s: %s", self.session_id, e.text)
            self.state, self.reason = AgentState.REFUSED, e.text
            return REFUSED_RETRY_SECONDS
        self.state, self.reason = AgentState.SERVING, ""
        logger.info(
            "The polkit agent of session %s%s.",
            self.session_id,
            ", the display session, since this server is in none" if by_display else "",
        )
        try:
            # Closing the sending side ends the display watch's loop quietly.
            with anyio.CancelScope() as watching, sessions_moved:
                assert self._tasks is not None
                self._tasks.start_soon(_polkitd_moved, restart, watching)
                if by_display:
                    self._tasks.start_soon(_display_moved, bus, self.session_id, moves, watching)
                else:
                    moves.close()
                await _disconnected(bus)
        finally:
            self.requests.end_all(Outcome.STOPPED)
            if bus.connected:
                with anyio.move_on_after(UNREGISTER_SECONDS, shield=True):
                    try:
                        await _call(
                            bus,
                            POLKIT_NAME,
                            AUTHORITY_PATH,
                            AUTHORITY_INTERFACE,
                            "UnregisterAuthenticationAgent",
                            "(sa{sv})s",
                            [subject, AGENT_PATH],
                        )
                    except DBusError as e:
                        logger.info("polkitd did not take the agent back: %s", e.text)
        # A watch ended it to register anew, so at once; the bus going waits a little.
        return 0.0 if watching.cancelled_caught else RETRY_SECONDS

    def _on_message(
        self,
        bus: MessageBus,
        message: BusMessage,
        restart: anyio.Event,
        sessions_moved: MemoryObjectSendStream[None],
    ) -> BusMessage | bool | None:
        import dbus_fast

        if message.message_type is dbus_fast.MessageType.SIGNAL:
            if message.member == "NameOwnerChanged" and message.body and message.body[0] == POLKIT_NAME:
                restart.set()
            elif message.member in ("SessionNew", "SessionRemoved"):
                with contextlib.suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
                    sessions_moved.send_nowait(None)
            return None
        if message.message_type is not dbus_fast.MessageType.METHOD_CALL or message.path != AGENT_PATH:
            return None
        if message.sender != self._authority:
            return dbus_fast.Message.new_error(
                message, "org.freedesktop.DBus.Error.AccessDenied", "Only polkitd asks this agent."
            )
        if message.interface != AGENT_INTERFACE:
            return None
        if message.member == "BeginAuthentication":
            return self._begin_authentication(bus, message)
        if message.member == "CancelAuthentication":
            request = self.requests.find(str(message.body[0]))
            if request is not None:
                self.requests.end(request, Outcome.CANCELLED)
            return dbus_fast.Message.new_method_return(message)
        return None

    def _begin_authentication(self, bus: MessageBus, message: BusMessage) -> BusMessage | bool:
        from dbus_fast import Message as BusMessage

        action_id, text, _icon, details, cookie, identities = message.body
        users = _users_of(identities)
        if not users or self._tasks is None:
            return BusMessage.new_error(message, CANCELLED_ERROR, "pymux can ask for no user polkit named.")
        request = self.begin(cookie, action_id, text, dict(details), users)
        self._tasks.start_soon(self.requests.run, request)
        self._tasks.start_soon(_reply_when_done, bus, message, request)
        return True


def _users_of(identities: list[Any]) -> list[str]:
    "The user names among polkit's identities. A group is expanded before it gets here; a uid nobody owns is left out."
    import pwd

    users = []
    for kind, fields in identities:
        if kind != "unix-user" or "uid" not in fields:
            continue
        try:
            users.append(pwd.getpwuid(int(fields["uid"].value)).pw_name)
        except KeyError:
            continue
    return users


async def _reply_when_done(bus: MessageBus, message: BusMessage, request: Request) -> None:
    from dbus_fast import Message as BusMessage

    await request.done.wait()
    if not bus.connected:
        return
    if request.outcome is Outcome.AUTHORIZED:
        bus.send(BusMessage.new_method_return(message))
    else:
        bus.send(BusMessage.new_error(message, CANCELLED_ERROR, "The request ended: %s." % (request.outcome,)))


async def _call(
    bus: MessageBus,
    destination: str,
    path: str,
    interface: str,
    member: str,
    signature: str = "",
    body: list[Any] | None = None,
) -> list[Any]:
    "A method call; raises `DBusError` on an error reply."
    from dbus_fast import DBusError, Message, MessageType

    reply = await bus.call(
        Message(
            destination=destination,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=body or [],
        )
    )
    if reply is None:
        raise DBusError("org.freedesktop.DBus.Error.NoReply", "%s answered nothing." % (destination,))
    if reply.message_type is MessageType.ERROR:
        raise DBusError(
            reply.error_name or "org.freedesktop.DBus.Error.Failed", str(reply.body[0] if reply.body else "")
        )
    return reply.body


async def _session_of(bus: MessageBus, pid: int, uid: int) -> tuple[str, bool]:
    """
    The session polkit puts a process in, and whether it is the user's
    display session.

    **The display session when the process is in none**, as polkit's
    `polkit_backend_session_monitor_get_session_for_subject` does with
    `sd_uid_get_display`. A server started from a login leaves its
    session for a scope of its own (`pymux/options/scope.py`), so it and
    its panes are in no session, and polkit asks the agent of the user's
    display session for them. polkitd checks a registration with the
    same rule, so that is the session this server may register for.
    Measured: a process in a `systemd-run --user` unit registers for the
    display session, and a request from that unit reaches it.
    """
    from dbus_fast import DBusError

    manager = LOGIN_NAME + ".Manager"
    try:
        (path,) = await _call(bus, LOGIN_NAME, LOGIN_PATH, manager, "GetSessionByPID", "u", [pid])
        return await _property(bus, path, LOGIN_NAME + ".Session", "Id"), False
    except DBusError as e:
        if e.type != LOGIN_NAME + ".NoSessionForPID":
            raise
    (user,) = await _call(bus, LOGIN_NAME, LOGIN_PATH, manager, "GetUser", "u", [uid])
    display = await _property(bus, user, LOGIN_NAME + ".User", "Display")
    if not display or not display[0]:
        raise DBusError(
            LOGIN_NAME + ".NoSessionForPID", "this server is in no session, and its user has no display session"
        )
    return str(display[0]), True


async def _property(bus: MessageBus, path: str, interface: str, name: str) -> Any:
    "One property's value. Any, because each property has its own D-Bus type."
    (value,) = await _call(bus, LOGIN_NAME, path, "org.freedesktop.DBus.Properties", "Get", "ss", [interface, name])
    return value.value


async def _polkitd_moved(restart: anyio.Event, scope: anyio.CancelScope) -> None:
    "End the registration when polkitd's name moves: a new polkitd knows no agent."
    await restart.wait()
    logger.info("polkitd restarted; the agent registers again.")
    scope.cancel()


async def _display_moved(
    bus: MessageBus, session_id: str, moves: MemoryObjectReceiveStream[None], scope: anyio.CancelScope
) -> None:
    """
    End the registration when logind elects another display session: polkit
    then asks that session's agent, and this one would wait for nothing.
    """
    from dbus_fast import DBusError

    async with moves:
        async for _ in moves:
            try:
                now, _by_display = await _session_of(bus, os.getpid(), os.getuid())
            except DBusError:
                now = ""  # No display session left: polkit asks nobody here.
            if now != session_id:
                logger.info("The display session is %s now; the agent registers there.", now)
                scope.cancel()
                return


async def _owner_of(bus: MessageBus, name: str) -> str:
    """
    The unique name that holds `name`, started when nobody holds it yet:
    polkitd runs on demand, and a host with no desktop has not asked for
    it. Not started first: a bus with no service file for a name answers
    `ServiceUnknown` even while somebody holds it.
    """
    from dbus_fast import DBusError

    try:
        return await _name_owner(bus, name)
    except DBusError as e:
        if e.type != "org.freedesktop.DBus.Error.NameHasNoOwner":
            raise
    await _call(
        bus,
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "StartServiceByName",
        "su",
        [name, 0],
    )
    return await _name_owner(bus, name)


async def _name_owner(bus: MessageBus, name: str) -> str:
    (owner,) = await _call(
        bus, "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner", "s", [name]
    )
    return str(owner)


async def _add_match(bus: MessageBus, rule: str) -> None:
    "Hear the signals `rule` matches."
    await _call(
        bus,
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "AddMatch",
        "s",
        ["type='signal',%s" % (rule,)],
    )


async def _disconnected(bus: MessageBus) -> None:
    "Until the bus goes. dbus-fast's own wait is an asyncio future, which a cancel scope reaches."
    await bus.wait_for_disconnect()
