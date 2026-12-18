"""
A polkit request across a peer link, for a person who reaches the
owner's panes through a server of their own. Lillecarl/pyterm#1094.

The owner holds the request and its conversation. It puts the whole
request on the tree's keyed pipe each time it changes (`ask_packet`,
under `polkit_key`), and removes the key when the request ends, so the
peer sees only the newest state of each. The peer keeps a
`RemoteRequest` that its clients' boxes draw as they draw one of its
own. What the person does goes back as a `PolkitReply`, the answer with
it. So the password crosses the link once, inside its SSH, and goes on
to the owner's polkit helper; the peer keeps no copy.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from libpymux.protocol import Field, Message, Packet, PolkitReply

from .conversation import Ask, Note

if TYPE_CHECKING:
    from ..ids import PaneId
    from .requests import Request

__all__ = [
    "POLKIT_ANSWERERS_KEY",
    "RemoteRequest",
    "Shown",
    "ask_packet",
    "polkit_ident",
    "polkit_key",
    "remote_of",
    "reply_packet",
    "update",
]

#: The key on the tree's pipe (`mirror.tree.TREE_LABEL`) under which the
#: peer says whether anybody there may answer.
POLKIT_ANSWERERS_KEY: Final = "polkit-answerers"
#: What starts the key of each request the owner shows the peer.
_KEY_PREFIX: Final = "polkit/"

#: What a box draws: one of this server's requests, or one a peer link carried.
type Shown = Request | RemoteRequest


def polkit_key(ident: str) -> str:
    "The key of one request on the tree's pipe: its whole state, and a remove when it ends."
    return _KEY_PREFIX + ident


def polkit_ident(key: str) -> str | None:
    "The request `key` names, or None for a key of something else."
    return key.removeprefix(_KEY_PREFIX) if key.startswith(_KEY_PREFIX) else None


def ask_packet(request: Request) -> Message:
    "The owner's `polkit-ask`: the whole of `request`, as a peer draws it. Its pane is the owner's id."
    packet: Message = {
        Field.CMD: Packet.POLKIT_ASK,
        Field.REQUEST: request.ident,
        Field.ACTION_ID: request.action_id,
        Field.MESSAGE: request.message,
        Field.PROGRAM: request.program,
        Field.USERS: list(request.users),
        Field.USER: request.user_index,
        Field.NOTES: [[note.text, note.error] for note in request.notes],
    }
    if request.pane_id is not None:
        packet[Field.PANE_ID] = int(request.pane_id)
    if request.asking is not None:
        packet[Field.PROMPT] = request.asking.text
        packet[Field.ECHO] = request.asking.echo
    return packet


def reply_packet(ident: str, reply: PolkitReply, answer: str = "") -> Message:
    "The peer's `polkit-answer`. Only `ANSWER` carries text."
    packet: Message = {Field.CMD: Packet.POLKIT_ANSWER, Field.REQUEST: ident, Field.REPLY: reply.value}
    if reply is PolkitReply.ANSWER:
        packet[Field.DATA] = answer
    return packet


@dataclass(eq=False)
class RemoteRequest:
    """
    An owner's request, as a peer holds it. It reads like a `Request`
    to the box, and what is done to it goes back over the link.
    """

    ident: str
    #: The owner, as its trees name it.
    server: str
    send: Callable[[Message], None]
    action_id: str = ""
    message: str = ""
    program: str = ""
    users: list[str] = field(default_factory=list)
    user_index: int = 0
    asking: Ask | None = None
    notes: list[Note] = field(default_factory=list)
    #: The mirror of the owner's pane here, so `polkit-audience` reads it
    #: as it reads one of this server's panes.
    pane_id: PaneId | None = None
    #: A remote request has no process here to name.
    subject_pid: int | None = None
    #: A request a peer holds is open: it ends when the owner removes its key.
    outcome: None = None

    @property
    def user(self) -> str:
        return self.users[self.user_index] if self.users else ""

    def reply(self, reply: PolkitReply, answer: str = "") -> bool:
        """
        Send what the person did. An answer clears the prompt here until
        the owner says what PAM asks next. False when nothing may be sent:
        nothing is asked, or the answer is empty or holds a newline.
        """
        if reply is PolkitReply.ANSWER:
            if self.asking is None or not answer or "\n" in answer:
                return False
            self.asking = None
        self.send(reply_packet(self.ident, reply, answer))
        return True


def remote_of(packet: Message, server: str, send: Callable[[Message], None]) -> RemoteRequest:
    "A new `RemoteRequest` from an owner's first `polkit-ask`."
    request = RemoteRequest(ident=str(packet.get(Field.REQUEST, "")), server=server, send=send)
    update(request, packet)
    return request


def update(request: RemoteRequest, packet: Message) -> None:
    """
    Take a later `polkit-ask` into the request in place. **The same
    object**, because a box notes the request it saw first by identity,
    and a new one would hold its keys back again.
    """
    users = packet.get(Field.USERS)
    request.users = [str(user) for user in users] if isinstance(users, list) else []
    index = packet.get(Field.USER)
    request.user_index = index if isinstance(index, int) and 0 <= index < len(request.users) else 0
    request.action_id = str(packet.get(Field.ACTION_ID, ""))
    request.message = str(packet.get(Field.MESSAGE, ""))
    request.program = str(packet.get(Field.PROGRAM, ""))
    prompt = packet.get(Field.PROMPT)
    request.asking = Ask(str(prompt), echo=bool(packet.get(Field.ECHO))) if isinstance(prompt, str) else None
    notes = packet.get(Field.NOTES)
    request.notes = [
        Note(str(note[0]), error=bool(note[1])) for note in (notes if isinstance(notes, list) else []) if len(note) == 2
    ]
