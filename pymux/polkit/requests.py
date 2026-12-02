"""
The requests polkitd asks this agent to answer, and the run that holds
each one's conversation with the helper.

A request is the server's, never a client's: every client that shows it
reads the same one, and the first answer from any of them is the one the
helper gets. `policy` says who shows it.

**Oldest first, in a list.** Two programs can ask at once, and one slot
would lose the first question when the second came, the way
`ClientState.confirmations` explains.
"""

from __future__ import annotations

import os
import pwd
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

import anyio

from .conversation import Ask, Conversation, Done, HelperGone, Note

if TYPE_CHECKING:
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream

    from ..ids import PaneId

__all__ = ["Outcome", "Request", "Requests", "first_user"]

#: What a second try says, after the helper said `FAILURE`.
TRY_AGAIN = "That did not work. Try again."


class Outcome(StrEnum):
    "How a request ended. The agent turns each into its answer to polkitd."

    #: The helper said `SUCCESS`, and has told polkitd so.
    AUTHORIZED = "authorized"
    #: A person said no.
    DISMISSED = "dismissed"
    #: polkitd took it back: the program that asked gave up.
    CANCELLED = "cancelled"
    #: Nobody was there to ask, and `polkit-unattended` says not to wait:
    #: the request came as the last client that could answer left.
    UNATTENDED = "unattended"
    #: The agent stopped: the option went off, or the server upgrades.
    STOPPED = "stopped"
    #: The helper could not be reached, or broke off.
    FAILED = "failed"


def first_user(users: list[str], me: str) -> int:
    "Which user a request asks for first: the one this server runs as when polkit offers it, as GNOME does."
    return users.index(me) if me in users else 0


OpenConversation = Callable[[str, str], Awaitable[Conversation]]


@dataclass(eq=False)
class Request:
    "One `BeginAuthentication`, from the moment polkitd asks until it has its answer."

    #: Counts up per server, so a person can tell two requests apart.
    number: int
    cookie: str
    action_id: str
    #: polkit's sentence for the action, in the language the agent registered.
    message: str
    details: dict[str, str]
    #: The users polkit accepts, by name, in its order. A group polkit
    #: names is expanded to its members before it reaches an agent.
    users: list[str]
    #: The process the request is for, and the one that asked polkitd.
    #: Read from polkit's details. **They route a request and decide
    #: nothing**: a pid can be reused, and the helper is what checks.
    subject_pid: int | None
    caller_pid: int | None
    #: The pane the subject runs in, and its command line, as the agent
    #: found them when the request arrived. Shown to the person, so they
    #: can tell what they are answering for.
    pane_id: PaneId | None = None
    program: str = ""
    #: What names the request on a peer link: never the cookie, which
    #: with the password would answer polkitd. Lillecarl/pyterm#1094.
    ident: str = field(default_factory=lambda: secrets.token_hex(8))
    #: The server the request came from, empty for this one's own.
    server: str = ""
    #: Which of `users` the conversation runs for.
    user_index: int = 0
    #: What the helper waits for now, or None between prompts.
    asking: Ask | None = None
    #: What PAM said along the way, oldest first, and how many tries failed.
    notes: list[Note] = field(default_factory=list)
    failures: int = 0
    outcome: Outcome | None = None
    done: anyio.Event = field(default_factory=anyio.Event)
    _answers: tuple[MemoryObjectSendStream[str], MemoryObjectReceiveStream[str]] = field(
        default_factory=lambda: anyio.create_memory_object_stream[str](1)
    )
    _whole: anyio.CancelScope | None = None
    _this_try: anyio.CancelScope | None = None

    @property
    def user(self) -> str:
        return self.users[self.user_index]


class Requests:
    "The requests that wait, oldest first, and what may be done to each."

    def __init__(
        self,
        changed: Callable[[], None],
        open_conversation: OpenConversation = Conversation.open,
        me: str | None = None,
    ) -> None:
        #: Called whenever something a box draws changes.
        self.changed = changed
        self.open_conversation = open_conversation
        #: The user this server runs as, read when a request first needs
        #: it: a uid with no passwd entry must not stop a server starting.
        self.me = me
        self.pending: list[Request] = []
        self._count = 0

    def add(
        self,
        cookie: str,
        action_id: str,
        message: str,
        details: dict[str, str],
        users: list[str],
    ) -> Request:
        "A new request, waiting. `run` holds its conversation."
        if not users:
            raise ValueError("polkit named no user to authenticate as.")
        me = self.me = self.me if self.me is not None else _my_name()
        self._count += 1
        request = Request(
            number=self._count,
            cookie=cookie,
            action_id=action_id,
            message=message,
            details=details,
            users=users,
            subject_pid=_pid(details.get("polkit.subject-pid")),
            caller_pid=_pid(details.get("polkit.caller-pid")),
            user_index=first_user(users, me),
        )
        self.pending.append(request)
        self.changed()
        return request

    def find(self, cookie: str) -> Request | None:
        return next((one for one in self.pending if one.cookie == cookie), None)

    async def run(self, request: Request) -> None:
        "Hold the request's conversation until it ends, one helper per try. Sets `outcome`."
        try:
            with anyio.CancelScope() as request._whole:
                while request.outcome is None:
                    with anyio.CancelScope() as request._this_try:
                        request.outcome = await self._one_try(request)
        finally:
            if request.outcome is None:
                request.outcome = Outcome.STOPPED
            request.asking = None
            for stream in request._answers:
                stream.close()
            if request in self.pending:
                self.pending.remove(request)
            request.done.set()
            self.changed()

    async def _one_try(self, request: Request) -> Outcome | None:
        "One helper, start to end. None means try again."
        try:
            conversation = await self.open_conversation(request.user, request.cookie)
        except OSError:
            return Outcome.FAILED
        try:
            while True:
                try:
                    said = await conversation.said()
                except HelperGone:
                    return Outcome.FAILED
                if isinstance(said, Ask):
                    request.asking = said
                    self.changed()
                    text = await request._answers[1].receive()
                    await conversation.answer(text)
                elif isinstance(said, Note):
                    request.notes.append(said)
                    self.changed()
                elif isinstance(said, Done):
                    if said.success:
                        return Outcome.AUTHORIZED
                    request.failures += 1
                    request.notes.append(Note(TRY_AGAIN, error=True))
                    self.changed()
                    return None
        finally:
            request.asking = None
            with anyio.CancelScope(shield=True):
                await conversation.aclose()

    def answer(self, request: Request, text: str) -> bool:
        """
        The answer to what the helper asks now. False when it asks
        nothing, or the answer cannot be sent: an empty one, which a
        stray Enter makes and a lockout counts, or one with a newline.
        """
        if request.asking is None or request.outcome is not None:
            return False
        if not text or "\n" in text:
            return False
        try:
            request._answers[0].send_nowait(text)
        except anyio.WouldBlock:
            return False
        request.asking = None
        self.changed()
        return True

    def next_user(self, request: Request) -> None:
        "Ask as the next user polkit accepts: the try starts over with a new helper."
        if len(request.users) < 2 or request.outcome is not None:
            return
        request.user_index = (request.user_index + 1) % len(request.users)
        request.notes.clear()
        _drain(request)
        if request._this_try is not None:
            request._this_try.cancel()
        self.changed()

    def end(self, request: Request, outcome: Outcome) -> None:
        "End a request, however far it got."
        if request.outcome is not None:
            return
        request.outcome = outcome
        if request._whole is not None:
            request._whole.cancel()
        else:
            # Its run has not started yet, and will see the outcome first.
            if request in self.pending:
                self.pending.remove(request)
            request.done.set()
            self.changed()

    def end_all(self, outcome: Outcome) -> None:
        for request in list(self.pending):
            self.end(request, outcome)


def _drain(request: Request) -> None:
    "Forget an answer the helper of the try that ends never read."
    try:
        while True:
            request._answers[1].receive_nowait()
    except anyio.WouldBlock:
        pass


def _my_name() -> str:
    "The name of the user this server runs as, or empty for a uid with no passwd entry."
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return ""


def _pid(text: str | None) -> int | None:
    try:
        return int(text) if text else None
    except ValueError:
        return None
