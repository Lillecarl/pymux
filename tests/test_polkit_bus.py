"""
The polkit agent's D-Bus side, on a real dbus-daemon that stands for the
system bus, with a logind and a polkitd of the test's own on it and
polkit's helper on a socket. `checks.pymux-wayland` runs this, because
dbus-fast comes with that extra; `checks.pymux-unit` skips it.

**It judges pymux's reading of polkit, not polkit.** The fake polkitd
does what `polkitbackendinteractiveauthority.c` does at the edges this
agent touches: it takes a registration, calls `BeginAuthentication` from
its own bus name, and reads the reply. Lillecarl/pyterm#1093.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from subprocess import DEVNULL, PIPE

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from fairclock import anyio as fair_anyio
from prompt_toolkit.application.current import set_app
from run_commands import run_as
from session import create_session
from test_choose_window import press, type_bytes
from test_polkit import RIGHT, a_helper, until

pytest.importorskip("dbus_fast")

from dbus_fast import Message, MessageType, Variant
from dbus_fast.aio import MessageBus

from pymux.layout import auth_box
from pymux.polkit.agent import AGENT_INTERFACE, AGENT_PATH, AUTHORITY_PATH, POLKIT_NAME, AgentState
from pymux.polkit.conversation import Conversation

CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>system</type>
  <listen>unix:path={socket}</listen>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""

SESSION_PATH = "/org/freedesktop/login1/session/_37"
SESSION_ID = "7"
USER_PATH = "/org/freedesktop/login1/user/_1000"


@asynccontextmanager
async def a_system_bus(tmp_path, monkeypatch):
    "A dbus-daemon that stands for the system bus."
    config = tmp_path / "bus.conf"
    config.write_text(CONFIG.format(socket=tmp_path / "system-bus"))
    argv = ["dbus-daemon", "--config-file=%s" % config, "--nofork", "--nopidfile", "--print-address=1"]
    async with await anyio.open_process(argv, stdin=DEVNULL, stdout=PIPE, stderr=None) as daemon:
        try:
            assert daemon.stdout is not None
            with fair_anyio.fail_after(10):
                address = (await BufferedByteReceiveStream(daemon.stdout).receive_until(b"\n", 4096)).decode()
            monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", address)
            yield address
        finally:
            daemon.terminate()


class FakeSystem:
    """
    logind and polkitd, as far as the agent reaches them. With
    `in_session` false, the server is in no session, as one started from
    a login is (`pymux/options/scope.py`), and logind has a display
    session for its user instead.
    """

    def __init__(self, bus: MessageBus, in_session: bool = True) -> None:
        self.bus = bus
        self.in_session = in_session
        self.display = "9"
        #: (sender, member, body) of each call to the authority.
        self.registrations: list[tuple[str, str, list]] = []
        self.registered = anyio.Event()
        self.unregistered = anyio.Event()
        bus.add_message_handler(self.handle)

    def handle(self, message: Message):
        if message.message_type is not MessageType.METHOD_CALL:
            return None
        if message.member == "GetSessionByPID":
            if not self.in_session:
                return Message.new_error(message, "org.freedesktop.login1.NoSessionForPID", "in no session")
            return Message.new_method_return(message, "o", [SESSION_PATH])
        if message.member == "GetUser":
            return Message.new_method_return(message, "o", [USER_PATH])
        if message.path == SESSION_PATH and message.member == "Get":
            return Message.new_method_return(message, "v", [Variant("s", SESSION_ID)])
        if message.path == USER_PATH and message.member == "Get":
            display = Variant("(so)", [self.display, "/org/freedesktop/login1/session/_3%s" % (self.display,)])
            return Message.new_method_return(message, "v", [display])
        if message.path == AUTHORITY_PATH and message.member.endswith("AuthenticationAgent"):
            self.registrations.append((message.sender, message.member, message.body))
            (self.registered if message.member.startswith("Register") else self.unregistered).set()
            return Message.new_method_return(message)
        return None

    def sessions(self) -> list[str]:
        "The session of each registration, in order."
        return [
            body[0][1]["session-id"].value
            for _sender, member, body in self.registrations
            if member.startswith("Register")
        ]

    def elect(self, display: str) -> None:
        "logind elects another display session, as when the one before logs out."
        self.display = display
        self.bus.send(
            Message.new_signal(
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "SessionRemoved",
                "so",
                ["9", "/org/freedesktop/login1/session/_39"],
            )
        )

    @property
    def agent(self) -> str:
        return self.registrations[0][0]

    async def begin(self, bus: MessageBus | None = None, cookie: str = "cookie-1") -> Message:
        "Ask the agent, as polkitd does: BeginAuthentication returns when the request ends."
        return await (bus or self.bus).call(
            Message(
                destination=self.agent,
                path=AGENT_PATH,
                interface=AGENT_INTERFACE,
                member="BeginAuthentication",
                signature="sssa{ss}sa(sa{sv})",
                body=[
                    "org.example.do",
                    "Do a thing",
                    "",
                    {"polkit.subject-pid": "1"},
                    cookie,
                    [["unix-user", {"uid": Variant("u", 0)}]],
                ],
            )
        )


@asynccontextmanager
async def an_agent(tmp_path, monkeypatch, in_session=True):
    "A server whose agent registered with the fake polkitd, and a helper on a socket."
    monkeypatch.setattr(auth_box, "GUARD_SECONDS", 0.0)
    async with a_system_bus(tmp_path, monkeypatch):
        polkitd = await MessageBus(bus_address=_address()).connect()
        await polkitd.request_name(POLKIT_NAME)
        await polkitd.request_name("org.freedesktop.login1")
        fake = FakeSystem(polkitd, in_session)
        helper_path = str(tmp_path / "helper.sock")
        seen: list[str] = []
        async with (
            await anyio.create_unix_listener(helper_path) as listener,
            anyio.create_task_group() as helpers,
        ):
            helpers.start_soon(listener.serve, lambda stream: a_helper(stream, seen))
            async with create_session() as (pymux, state):
                pymux.polkit.requests.open_conversation = lambda user, cookie: Conversation.open(
                    user, cookie, socket_path=helper_path
                )
                with fair_anyio.fail_after(10):
                    await fake.registered.wait()
                # The fake answers the registration before the agent reads the answer.
                await until(lambda: pymux.polkit.state is AgentState.SERVING)
                yield pymux, state, fake, seen
            helpers.cancel_scope.cancel()
        polkitd.disconnect()


def _address() -> str:
    return os.environ["DBUS_SYSTEM_BUS_ADDRESS"]


async def test_the_agent_registers_for_its_session(tmp_path, monkeypatch):
    async with an_agent(tmp_path, monkeypatch) as (pymux, _state, fake, _seen):
        (_sender, member, (subject, _locale, path)) = fake.registrations[0]
        assert member == "RegisterAuthenticationAgent"
        assert subject[0] == "unix-session"
        assert subject[1]["session-id"].value == SESSION_ID
        assert path == AGENT_PATH
        assert pymux.polkit.state is AgentState.SERVING


async def test_a_server_in_no_session_registers_for_the_display_session(tmp_path, monkeypatch):
    """
    A server started from a login runs in a scope of its own, in no
    session. polkit puts it and its panes in the user's display session,
    so the agent registers there, and again where logind elects the next.
    """
    async with an_agent(tmp_path, monkeypatch, in_session=False) as (pymux, _state, fake, _seen):
        assert fake.sessions() == ["9"]
        fake.registered = anyio.Event()
        fake.elect("12")
        with fair_anyio.fail_after(10):
            await fake.unregistered.wait()
            await fake.registered.wait()
        assert fake.sessions() == ["9", "12"]
        await until(lambda: pymux.polkit.state is AgentState.SERVING)


async def test_a_typed_password_authorizes(tmp_path, monkeypatch):
    "The whole road: polkitd asks, the box shows, the helper hears the answer, polkitd hears yes."
    async with an_agent(tmp_path, monkeypatch) as (pymux, state, fake, seen):
        async with anyio.create_task_group() as tasks:
            replies: list[Message] = []

            async def ask() -> None:
                replies.append(await fake.begin())

            tasks.start_soon(ask)
            await until(lambda: state.layout_manager.auth_box.request() is not None)
            request = state.layout_manager.auth_box.request()
            await until(lambda: request.asking is not None)
            with set_app(state.app):
                state.sync_focus()
            type_bytes(state, RIGHT)
            press(state, "enter")
        (reply,) = replies
        assert reply.message_type is MessageType.METHOD_RETURN
        assert seen == ["root", "cookie-1"]


async def test_escape_answers_polkitd_with_an_error(tmp_path, monkeypatch):
    async with an_agent(tmp_path, monkeypatch) as (pymux, state, fake, _seen):
        async with anyio.create_task_group() as tasks:
            replies: list[Message] = []

            async def ask() -> None:
                replies.append(await fake.begin())

            tasks.start_soon(ask)
            await until(lambda: state.layout_manager.auth_box.request() is not None)
            with set_app(state.app):
                state.sync_focus()
            press(state, "escape")
        (reply,) = replies
        assert reply.message_type is MessageType.ERROR
        assert reply.error_name == "org.freedesktop.PolicyKit1.Error.Cancelled"


async def test_polkitd_s_cancel_takes_the_box_down(tmp_path, monkeypatch):
    async with an_agent(tmp_path, monkeypatch) as (pymux, state, fake, _seen):
        async with anyio.create_task_group() as tasks:
            replies: list[Message] = []

            async def ask() -> None:
                replies.append(await fake.begin())

            tasks.start_soon(ask)
            await until(lambda: state.layout_manager.auth_box.request() is not None)
            cancel = await fake.bus.call(
                Message(
                    destination=fake.agent,
                    path=AGENT_PATH,
                    interface=AGENT_INTERFACE,
                    member="CancelAuthentication",
                    signature="s",
                    body=["cookie-1"],
                )
            )
            assert cancel.message_type is MessageType.METHOD_RETURN
        assert replies[0].message_type is MessageType.ERROR
        assert state.layout_manager.auth_box.request() is None


async def test_only_polkitd_may_ask(tmp_path, monkeypatch):
    "Any other program on the bus would put a box of its own words up, asking for a password."
    async with an_agent(tmp_path, monkeypatch) as (pymux, state, fake, _seen):
        stranger = await MessageBus(bus_address=_address()).connect()
        try:
            with fair_anyio.fail_after(10):
                reply = await fake.begin(stranger)
        finally:
            stranger.disconnect()
        assert reply.message_type is MessageType.ERROR
        assert reply.error_name == "org.freedesktop.DBus.Error.AccessDenied"
        assert pymux.polkit.requests.pending == []


async def test_the_agent_steps_aside_when_nobody_may_answer(tmp_path, monkeypatch):
    "The last client that could answer turns read-only: polkitd forgets the agent, and the pane's own prompt works."
    async with an_agent(tmp_path, monkeypatch) as (pymux, state, fake, _seen):
        await run_as(pymux, state, "attach-session -r")
        with fair_anyio.fail_after(10):
            await fake.unregistered.wait()
        await until(lambda: pymux.polkit.state is AgentState.ASIDE)


async def test_the_option_off_unregisters(tmp_path, monkeypatch):
    async with an_agent(tmp_path, monkeypatch) as (pymux, state, fake, _seen):
        await run_as(pymux, state, "set-option -s polkit-agent off")
        assert pymux.options.polkit_agent is False
        with fair_anyio.fail_after(10):
            await fake.unregistered.wait()
        await until(lambda: pymux.polkit.state is AgentState.OFF)
