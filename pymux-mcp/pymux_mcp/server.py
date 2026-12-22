"""
The MCP server: two tools, however many operations there are.

A harness carries every tool's definition on every turn, so thirty
tools would cost thirty definitions each time. Here there are two:
`pymux` runs one operation by name, and `pymux_describe` lists the
operations or answers one's JSON Schema, which an agent asks for only
when it needs it.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
from libpymux import CommandError, Server, ServerNotRunning
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from . import browser
from .api import OPERATIONS, Png
from .cdp import CDPError

__all__ = ["build", "describe", "installed", "render", "stale", "with_note"]

INSTRUCTIONS = """\
Drive the pymux terminal multiplexer: sessions, windows, panes, jobs
that run without a pane, and Chromium, qutebrowser, Firefox or Glide
browsers a person can watch (`browser.open`). Call `pymux` with an operation and its
arguments; `pymux_describe` lists the operations, and with one name
answers its arguments as JSON Schema. Start with the operation `tree`.
"""

#: The errors an agent can act on. Anything else is a bug in this server
#: and stays a traceback. pydantic's `ValidationError` is a `ValueError`.
_ANSWERABLE = (LookupError, ValueError, CommandError, ServerNotRunning, CDPError)


def render(result: Any) -> str | ImageContent | list[ImageContent | TextContent]:
    "An operation's answer as the agent reads it: text as it is, a picture as an image, anything else as JSON."
    if isinstance(result, str):
        return result
    if isinstance(result, Png):
        image = ImageContent(type="image", data=base64.b64encode(result.data).decode("ascii"), mime_type="image/png")
        return [image, TextContent(type="text", text=result.caption)] if result.caption else image
    if result is None:
        return "ok"
    return json.dumps(result, ensure_ascii=False)


def installed() -> str | None:
    "Where `pymux-mcp` on the PATH leads now, or None when it is not on it."
    found = shutil.which("pymux-mcp")
    return None if found is None else os.path.realpath(found)


def stale(started: str | None) -> str | None:
    """
    What to tell the agent when the build on the PATH moved on since this
    one started, or None.

    A harness starts this once and keeps it for as long as its session
    lives, which is weeks: a fix to this server reached no agent that
    was already running, and nothing said so. Lillecarl/pyterm#1061.
    """
    now = installed()
    if started is None or now is None or now == started:
        return None
    return (
        "This pymux-mcp is an older build than the one installed now (%s). "
        "Run `/mcp reconnect pymux` to use the new one." % (now,)
    )


def with_note(
    answer: str | ImageContent | list[ImageContent | TextContent], note: str | None
) -> str | ImageContent | list[ImageContent | TextContent]:
    "The answer, with `note` after it as text of its own."
    if note is None:
        return answer
    if isinstance(answer, list):
        return [*answer, TextContent(type="text", text=note)]
    first = TextContent(type="text", text=answer) if isinstance(answer, str) else answer
    return [first, TextContent(type="text", text=note)]


def describe(op: str | None = None) -> str:
    "Every operation with its summary, or one operation in full."
    if op is None:
        return "\n".join("%s: %s" % (name, found.summary) for name, found in sorted(OPERATIONS.items()))
    found = OPERATIONS.get(op)
    if found is None:
        raise ToolError("no operation %r; pymux_describe with no op lists them" % (op,))
    return json.dumps({"op": op, "description": found.description, "arguments": found.schema()})


def build(server_for: Callable[[], Awaitable[Server]]) -> MCPServer:
    """
    The MCP server, asking `server_for` which pymux server each call
    acts on. It asks every call, so a pymux server that restarted is
    found again.
    """

    @asynccontextmanager
    async def collecting(_app: MCPServer) -> AsyncIterator[None]:
        "The collector of idle browsers, for as long as this serves."
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(browser.collect, server_for)
            try:
                yield None
            finally:
                tasks.cancel_scope.cancel()

    # At INFO the SDK writes a line to stderr for every request.
    mcp = MCPServer("pymux", instructions=INSTRUCTIONS, log_level="WARNING", lifespan=collecting)
    started = installed()

    async def pymux(
        op: str, args: dict[str, Any] | None = None
    ) -> str | ImageContent | list[ImageContent | TextContent]:
        "Run one pymux operation. `pymux_describe` lists them; start with `tree`."
        try:
            answer = render(await OPERATIONS.call(await server_for(), op, args or {}))
        except _ANSWERABLE as error:
            note = stale(started)
            raise ToolError(str(error) if note is None else "%s\n%s" % (error, note)) from error
        return with_note(answer, stale(started))

    async def pymux_describe(op: str | None = None) -> str:
        "List pymux's operations, or answer one operation's arguments as JSON Schema."
        return describe(op)

    mcp.add_tool(pymux, structured_output=False)
    mcp.add_tool(pymux_describe, structured_output=False)
    return mcp
