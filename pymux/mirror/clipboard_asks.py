"""
A clipboard read across a peer link: the owner of a pane asks the peer
whose person used it last for that person's clipboard, when a program
here pastes through the compositor (Chromium's Ctrl+V, wl-paste). The
person is no client here, so without this the read never reaches them.
Lillecarl/pyterm#992.

Each side gates it with its own `set-clipboard`: the owner asks only
under "on", and the peer answers only under "on".
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING

import anyio
import msgspec
from tether.rpc import CallFailed

from ..enums import Clipboard
from ..pipes.base import BrokenPipeError
from ..pipes.calls import Method, decode, encode

if TYPE_CHECKING:
    from tether.rpc import Handler

    from ..core.main import Pymux
    from ..pipes.calls import Calling

__all__ = ["ask_clipboard", "clipboard_answerer"]


class ClipboardAsked(msgspec.Struct, frozen=True):
    #: OSC 52's letter of the selection.
    selection: str


class ClipboardAnswered(msgspec.Struct, frozen=True):
    text: str | None = None


async def ask_clipboard(far: Calling, selection: str, timeout: float) -> str | None:
    "The text of the peer person's selection, OSC 52's letter `selection`, or None for no answer."
    with anyio.move_on_after(timeout), suppress(BrokenPipeError, CallFailed):
        return decode(await far.call(Method.CLIPBOARD, encode(ClipboardAsked(selection))), ClipboardAnswered).text
    return None


def clipboard_answerer(pymux: Pymux) -> Handler:
    "Answers an owner's `ask_clipboard`: the text of the selection, or none."

    async def answer(payload: bytes) -> bytes:
        asked = decode(payload, ClipboardAsked)
        client = pymux.latest_client()
        if pymux.options.set_clipboard is not Clipboard.ON or client is None:
            return encode(ClipboardAnswered())
        return encode(ClipboardAnswered(await client.client.clipboard.read(asked.selection[:1] or "c")))

    return answer
