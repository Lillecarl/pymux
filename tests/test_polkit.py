"""
The polkit agent below its D-Bus side: the helper's protocol, a
request's run, who sees it, and the box a client types the answer in.
`test_polkit_bus.py` judges the D-Bus side. Lillecarl/pyterm#1093.
"""

from __future__ import annotations

import contextlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

import anyio
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream
from fairclock import anyio as fair_anyio
from prompt_toolkit.application.current import set_app
from prompt_toolkit.keys import Keys
from session import create_session
from test_choose_window import press, type_bytes

from pymux.enums import PolkitAudience, PolkitUnattended
from pymux.layout import auth_box
from pymux.polkit.conversation import Ask, Conversation, Done, Note, read_line, unescape
from pymux.polkit.policy import audience, may_answer
from pymux.polkit.requests import TRY_AGAIN, Outcome, Requests, first_user

RIGHT = "hunter2"


def test_the_helper_s_escapes_come_undone():
    assert unescape(r"Password for \"carl\":\t\101\\") == 'Password for "carl":\tA\\'


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ("PAM_PROMPT_ECHO_OFF Password: ", Ask("Password: ", echo=False)),
        ("PAM_PROMPT_ECHO_ON Login: ", Ask("Login: ", echo=True)),
        ("PAM_ERROR_MSG Touch your key\\n", Note("Touch your key\n", error=True)),
        ("PAM_TEXT_INFO 2 tries left", Note("2 tries left", error=False)),
        ("SUCCESS", Done(success=True)),
        ("FAILURE", Done(success=False)),
        ("polkit-agent-helper-1: chatter", None),
    ],
)
def test_each_line_of_the_helper_reads(line, said):
    assert read_line(line) == said


async def a_helper(stream, seen):
    """
    polkit's helper over its socket: a user, a cookie, a password, a
    verdict. An agent that hangs up early ends it, as it ends the real one.
    """
    lines = BufferedByteReceiveStream(stream)
    hung_up = (anyio.IncompleteRead, anyio.EndOfStream, anyio.BrokenResourceError, anyio.ClosedResourceError)
    async with stream:
        with contextlib.suppress(*hung_up):
            await _converse(stream, lines, seen)


async def _converse(stream, lines, seen):
    seen.append((await lines.receive_until(b"\n", 1024)).decode())
    seen.append((await lines.receive_until(b"\n", 1024)).decode())
    await stream.send(b"PAM_TEXT_INFO Hello\\tthere\nPAM_PROMPT_ECHO_OFF Password: \n")
    answer = (await lines.receive_until(b"\n", 1024)).decode()
    await stream.send(b"SUCCESS\n" if answer == RIGHT else b"FAILURE\n")


async def test_a_conversation_runs_over_the_socket(tmp_path):
    "The socket route: the user name goes first, then the cookie, and the answer goes back as a line."
    path = str(tmp_path / "helper.sock")
    seen: list[str] = []
    async with await anyio.create_unix_listener(path) as listener, anyio.create_task_group() as tasks:
        tasks.start_soon(listener.serve, lambda stream: a_helper(stream, seen))
        with fair_anyio.fail_after(10):
            conversation = await Conversation.open("carl", "the-cookie", socket_path=path)
            assert await conversation.said() == Note("Hello\tthere", error=False)
            assert await conversation.said() == Ask("Password: ", echo=False)
            await conversation.answer(RIGHT)
            assert await conversation.said() == Done(success=True)
            await conversation.aclose()
        tasks.cancel_scope.cancel()
    assert seen == ["carl", "the-cookie"]


async def test_an_answer_with_a_newline_is_refused(tmp_path):
    "It would end the line early, and the rest would be read as the next answer."
    with pytest.raises(ValueError):
        await Conversation.open("carl", "a\ncookie", socket_path=str(tmp_path / "none"), programs=())


class FakeHelper:
    """
    Stands for polkit's helper: asks one question per try, and says
    `SUCCESS` for `RIGHT`. Records who each try was for.
    """

    def __init__(self, asks=(Ask("Password: ", echo=False),)):
        self.asks = asks
        self.tries: list[str] = []
        self.answers: list[str] = []
        self.closed = 0

    async def __call__(self, user, cookie):
        self.tries.append(user)
        return _FakeConversation(self)


class _FakeConversation:
    def __init__(self, helper):
        self.helper = helper
        self.left = list(helper.asks)
        self.last = None

    async def said(self):
        if self.left:
            return self.left.pop(0)
        return Done(success=self.last == RIGHT)

    async def answer(self, text):
        self.helper.answers.append(text)
        self.last = text

    async def aclose(self):
        self.helper.closed += 1


@asynccontextmanager
async def running(requests, *details):
    "One request, running, with whatever the test adds."
    request = requests.add("cookie-1", "org.example.do", "Do a thing", dict(details), ["root", "carl"])
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(requests.run, request)
        yield request
        with fair_anyio.fail_after(10):
            await request.done.wait()


async def until(condition):
    "Let the run move until the condition holds."
    with fair_anyio.fail_after(10):
        while not condition():
            await anyio.lowlevel.checkpoint()


def test_the_server_s_own_user_is_asked_first():
    assert first_user(["root", "carl"], "carl") == 1
    assert first_user(["root", "anna"], "carl") == 0


async def test_a_right_answer_authorizes():
    helper = FakeHelper()
    requests = Requests(lambda: None, helper, me="carl")
    async with running(requests) as request:
        await until(lambda: request.asking is not None)
        assert request.user == "carl"
        assert requests.answer(request, RIGHT)
    assert request.outcome is Outcome.AUTHORIZED
    assert requests.pending == []
    assert helper.closed == 1


async def test_a_wrong_answer_tries_again_with_a_new_helper():
    "A failed helper leaves the cookie usable, so the next try runs a new one."
    helper = FakeHelper()
    requests = Requests(lambda: None, helper, me="carl")
    async with running(requests) as request:
        await until(lambda: request.asking is not None)
        requests.answer(request, "wrong")
        await until(lambda: request.failures == 1 and request.asking is not None)
        assert request.notes[-1] == Note(TRY_AGAIN, error=True)
        requests.answer(request, RIGHT)
    assert request.outcome is Outcome.AUTHORIZED
    assert helper.tries == ["carl", "carl"]


async def test_an_empty_answer_is_never_sent():
    "A stray Enter would send one, and a lockout counts it."
    helper = FakeHelper()
    requests = Requests(lambda: None, helper, me="carl")
    async with running(requests) as request:
        await until(lambda: request.asking is not None)
        assert not requests.answer(request, "")
        assert not requests.answer(request, "two\nlines")
        assert request.asking is not None
        requests.end(request, Outcome.DISMISSED)
    assert helper.answers == []
    assert request.outcome is Outcome.DISMISSED


async def test_tab_moves_to_the_next_user_with_a_new_helper():
    helper = FakeHelper()
    requests = Requests(lambda: None, helper, me="carl")
    async with running(requests) as request:
        await until(lambda: request.asking is not None)
        requests.next_user(request)
        await until(lambda: len(helper.tries) == 2 and request.asking is not None)
        assert request.user == "root"
        requests.answer(request, RIGHT)
    assert helper.tries == ["carl", "root"]
    assert request.outcome is Outcome.AUTHORIZED


async def test_polkitd_s_cancel_ends_a_request_mid_question():
    helper = FakeHelper()
    requests = Requests(lambda: None, helper, me="carl")
    async with running(requests) as request:
        await until(lambda: request.asking is not None)
        requests.end(requests.find("cookie-1"), Outcome.CANCELLED)
    assert request.outcome is Outcome.CANCELLED
    assert helper.closed == 1
    assert requests.pending == []


async def test_a_helper_nobody_can_reach_fails_the_request():
    async def unreachable(user, cookie):
        raise FileNotFoundError("no helper")

    requests = Requests(lambda: None, unreachable, me="carl")
    async with running(requests) as request:
        pass
    assert request.outcome is Outcome.FAILED


def a_client(**fields):
    defaults = {"nobody_there": False, "read_only": False, "client": SimpleNamespace(web_page=False), "session": None}
    return SimpleNamespace(**{**defaults, **fields})


def test_who_may_answer():
    assert may_answer(a_client(), web_answers=False)
    assert not may_answer(a_client(nobody_there=True), web_answers=True)
    assert not may_answer(a_client(read_only=True), web_answers=True)
    web = a_client(client=SimpleNamespace(web_page=True))
    assert not may_answer(web, web_answers=False)
    assert may_answer(web, web_answers=True)


def test_the_audience_narrows_and_falls_back_to_everyone():
    here, there = object(), object()
    window, elsewhere = object(), object()
    near = a_client(session=here)
    far = a_client(session=there)
    shows = {id(near): window, id(far): elsewhere}

    def shown(one):
        return shows[id(one)]

    clients = [near, far]
    assert audience(clients, (here, window), shown, PolkitAudience.PANE) == [near]
    assert audience(clients, (here, window), shown, PolkitAudience.SESSION) == [near]
    assert audience(clients, (here, window), shown, PolkitAudience.ALL) == clients
    assert audience(clients, None, shown, PolkitAudience.PANE) == clients
    # Nobody looks at the window: a narrow choice never hides a request.
    assert audience([far], (here, window), shown, PolkitAudience.PANE) == [far]


@asynccontextmanager
async def a_box(monkeypatch, guard=0.0, **options):
    "A server with one client and one request whose box shows."
    monkeypatch.setattr(auth_box, "GUARD_SECONDS", guard)
    helper = FakeHelper()
    async with create_session() as (pymux, state):
        for name, value in options.items():
            setattr(pymux.options, name, value)
        pymux.polkit.requests.open_conversation = helper
        pymux.polkit.requests.me = "carl"
        pane = pymux.arrangement.get_active_pane()
        request = pymux.polkit.begin(
            "cookie-1",
            "org.example.do",
            "Do a thing",
            {"polkit.subject-pid": str(pane.process.backend.pid)},
            ["carl"],
        )
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(pymux.polkit.requests.run, request)
            await until(lambda: request.asking is not None)
            yield pymux, state, request, helper
            pymux.polkit.requests.end_all(Outcome.STOPPED)


async def test_the_box_shows_and_takes_the_keyboard(monkeypatch):
    async with a_box(monkeypatch) as (pymux, state, request, _helper):
        with set_app(state.app):
            box = state.layout_manager.auth_box
            assert box.shows()
            assert request.pane_id == pymux.arrangement.get_active_pane().pane_id
            state.sync_focus()
            assert state.app.layout.has_focus(box.answer_window())
            text = "".join(fragment[1] for fragment in box._lines())
        assert "org.example.do" in text
        assert "Do a thing" in text


async def test_the_prompt_shows_and_the_answer_is_starred(monkeypatch):
    "The mask covers what is typed, never the prompt in front of it."
    async with a_box(monkeypatch) as (pymux, state, request, _helper):
        with set_app(state.app):
            state.sync_focus()
        type_bytes(state, "abc")
        with set_app(state.app):
            window = state.layout_manager.auth_box.answer_window()
            content = window.content.create_content(width=60, height=1)
            line = "".join(text for _style, text, *_ in content.get_line(0))
        # The cell after the text is the cursor's.
        assert line.rstrip() == "Password: ***"


async def test_typing_answers_and_reaches_nothing_else(monkeypatch):
    "The prefix is a password letter here, and Enter sends the line."
    async with a_box(monkeypatch) as (pymux, state, request, helper):
        with set_app(state.app):
            state.sync_focus()
        press(state, Keys.ControlB)
        assert not state.has_prefix
        type_bytes(state, RIGHT)
        assert state.auth_buffer.text == RIGHT
        press(state, "enter")
        with fair_anyio.fail_after(10):
            await request.done.wait()
        assert request.outcome is Outcome.AUTHORIZED
        assert helper.answers == [RIGHT]
        assert state.auth_buffer.text == ""


async def test_escape_refuses_and_gives_the_keyboard_back(monkeypatch):
    async with a_box(monkeypatch) as (pymux, state, request, _helper):
        with set_app(state.app):
            state.sync_focus()
        type_bytes(state, "half")
        press(state, "escape")
        with fair_anyio.fail_after(10):
            await request.done.wait()
        assert request.outcome is Outcome.DISMISSED
        with set_app(state.app):
            state.sync_focus()
            assert not state.layout_manager.auth_box.shows()
            assert state.auth_buffer.text == ""
            assert state.app.layout.has_focus(pymux.arrangement.get_active_pane().terminal)


async def test_keys_right_after_the_box_appears_are_dropped(monkeypatch):
    "They were typed for the pane; an Enter among them would send a wrong password."
    async with a_box(monkeypatch, guard=60.0) as (pymux, state, request, helper):
        with set_app(state.app):
            state.sync_focus()
        type_bytes(state, "ls")
        press(state, "enter", "escape")
        assert state.auth_buffer.text == ""
        assert helper.answers == []
        assert request.outcome is None


async def test_a_read_only_client_never_shows_the_box(monkeypatch):
    async with a_box(monkeypatch) as (pymux, state, request, _helper):
        state.read_only = True
        with set_app(state.app):
            assert not state.layout_manager.auth_box.shows()


async def test_with_nobody_to_ask_the_agent_steps_aside():
    """
    With `polkit-unattended step-aside`, the default, the agent is not
    wanted while no client may answer, so systemctl in a pane prompts in
    the pane as it does without pymux. A request that slips in as the
    last client leaves is refused.
    """
    async with create_session() as (pymux, state):
        assert pymux.polkit.wanted()
        state.read_only = True
        assert not pymux.polkit.wanted()
        request = pymux.polkit.begin("c", "org.example.do", "Do", {}, ["carl"])
        assert request.outcome is Outcome.UNATTENDED
        assert pymux.polkit.requests.pending == []

        pymux.options.polkit_unattended = PolkitUnattended.WAIT
        assert pymux.polkit.wanted()
        waiting = pymux.polkit.begin("d", "org.example.do", "Do", {}, ["carl"])
        assert waiting.outcome is None
        pymux.polkit.requests.end_all(Outcome.STOPPED)


async def test_a_held_prefix_is_let_go_when_the_box_appears(monkeypatch):
    "Else the first key after the box would run as a prefix key."
    async with create_session() as (pymux, state):
        state.has_prefix = True
        pymux.polkit.begin("c", "org.example.do", "Do", {}, ["carl"])
        with set_app(state.app):
            assert state.layout_manager.auth_box.shows()
        assert not state.has_prefix
        pymux.polkit.requests.end_all(Outcome.STOPPED)
