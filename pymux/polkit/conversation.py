"""
The PAM conversation with `polkit-agent-helper-1`.

The helper authenticates one user against PAM and, when that works,
tells polkitd the cookie is answered. pymux never sees whether the
password was right: it relays prompts and answers, and reads `SUCCESS`
or `FAILURE` at the end.

The protocol is lines, `src/polkitagent/polkitagentsession.c` in polkit:

- The agent writes the cookie, then a newline. Over the socket it writes
  the user name first; the setuid helper takes it as its argument.
- The helper writes `PAM_PROMPT_ECHO_OFF <text>`, `PAM_PROMPT_ECHO_ON
  <text>`, `PAM_ERROR_MSG <text>` or `PAM_TEXT_INFO <text>`, each
  escaped with `g_strescape`, and finally `SUCCESS` or `FAILURE`.
- A prompt waits for one line of answer.

A failed run leaves the cookie usable: the helper exits without telling
polkitd anything, and the request stays open until the agent answers
`BeginAuthentication`. So a second try runs a new helper on the same
cookie, as GNOME Shell does.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from subprocess import DEVNULL, PIPE
from typing import TYPE_CHECKING, Final

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream
from anyio.streams.stapled import StapledByteStream

if TYPE_CHECKING:
    import anyio.abc

__all__ = [
    "HELPER_PROGRAMS",
    "HELPER_SOCKET",
    "Ask",
    "Conversation",
    "Done",
    "HelperGone",
    "Note",
    "read_line",
    "unescape",
]

#: polkit 126 and later serve the helper on a socket, so it needs no setuid.
HELPER_SOCKET: Final = "/run/polkit/agent-helper.socket"

#: Where an older polkit puts its setuid helper: NixOS's wrapper first.
HELPER_PROGRAMS: Final = (
    "/run/wrappers/bin/polkit-agent-helper-1",
    "/usr/lib/polkit-1/polkit-agent-helper-1",
    "/usr/libexec/polkit-agent-helper-1",
)

#: A line longer than this is no line of the helper's.
LINE_LIMIT: Final = 64 * 1024


@dataclass(frozen=True, slots=True)
class Ask:
    "The helper waits for an answer. `echo` says whether the answer may show."

    text: str
    echo: bool


@dataclass(frozen=True, slots=True)
class Note:
    "Something PAM says and waits for nothing on: a hint, or why it refused."

    text: str
    error: bool


@dataclass(frozen=True, slots=True)
class Done:
    "The helper's last word."

    success: bool


Said = Ask | Note | Done


class HelperGone(Exception):
    "The helper closed before it said `SUCCESS` or `FAILURE`."


_ESCAPES: Final = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", '"': '"'}
_ESCAPE: Final = re.compile(r"\\([0-7]{1,3}|.)", re.DOTALL)


def unescape(text: str) -> str:
    "Undo `g_strescape`, as `g_strcompress` does: the named escapes, and octal for the rest."

    def one(match: re.Match[str]) -> str:
        code = match.group(1)
        if code[0] in "01234567":
            return chr(int(code, 8))
        return _ESCAPES.get(code, code)

    return _ESCAPE.sub(one, text)


#: Each prefix, what it makes, and its flag: `echo` for a prompt, `error` for a note.
_PREFIXES: Final[tuple[tuple[str, type[Ask] | type[Note], bool], ...]] = (
    ("PAM_PROMPT_ECHO_OFF ", Ask, False),
    ("PAM_PROMPT_ECHO_ON ", Ask, True),
    ("PAM_ERROR_MSG ", Note, True),
    ("PAM_TEXT_INFO ", Note, False),
)


def read_line(line: str) -> Said | None:
    "What one line of the helper says, or None for a line that says nothing known."
    line = unescape(line)
    for prefix, kind, flag in _PREFIXES:
        if line.startswith(prefix):
            return kind(line[len(prefix) :], flag)
    if line.startswith("SUCCESS"):
        return Done(success=True)
    if line.startswith("FAILURE"):
        return Done(success=False)
    return None


class Conversation:
    """
    One run of the helper, for one user and one cookie.

    `open` reaches the helper; `said` reads what it says next, and
    `answer` writes the line a prompt waits for.
    """

    def __init__(self, stream: anyio.abc.ByteStream, process: anyio.abc.Process | None = None) -> None:
        self._stream = stream
        self._lines = BufferedByteReceiveStream(stream)
        self._process = process

    @classmethod
    async def open(
        cls,
        user: str,
        cookie: str,
        socket_path: str = HELPER_SOCKET,
        programs: tuple[str, ...] = HELPER_PROGRAMS,
    ) -> Conversation:
        "Reach the helper on its socket, else start a setuid one, and hand it the cookie."
        if "\n" in user or "\n" in cookie:
            raise ValueError("A user name or a cookie holds a newline.")
        if os.path.exists(socket_path):
            stream: anyio.abc.ByteStream = await anyio.connect_unix(socket_path)
            conversation = cls(stream)
            await stream.send(("%s\n" % (user,)).encode())
        else:
            program = next((one for one in programs if os.access(one, os.X_OK)), None)
            if program is None:
                raise FileNotFoundError("No polkit agent helper: no %s and none of %s." % (socket_path, programs))
            process = await anyio.open_process([program, user], stdin=PIPE, stdout=PIPE, stderr=DEVNULL)
            assert process.stdin is not None and process.stdout is not None
            conversation = cls(StapledByteStream(process.stdin, process.stdout), process)
        await conversation._stream.send(("%s\n" % (cookie,)).encode())
        return conversation

    async def said(self) -> Said:
        "The next thing the helper says that means something. Raises `HelperGone` at its end."
        while True:
            try:
                raw = await self._lines.receive_until(b"\n", LINE_LIMIT)
            except (anyio.EndOfStream, anyio.IncompleteRead, anyio.BrokenResourceError) as e:
                raise HelperGone from e
            said = read_line(raw.decode(errors="replace"))
            if said is not None:
                return said

    async def answer(self, text: str) -> None:
        "The line a prompt waits for. A newline would end it early, so it is refused."
        if "\n" in text:
            raise ValueError("An answer holds a newline.")
        await self._stream.send(("%s\n" % (text,)).encode())

    async def aclose(self) -> None:
        await self._stream.aclose()
        if self._process is not None:
            if self._process.returncode is None:
                self._process.kill()
            with anyio.CancelScope(shield=True):
                await self._process.wait()
