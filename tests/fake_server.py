"""
A pymux server that says what a test tells it to say, and keeps what it
was asked.
"""

from __future__ import annotations

import contextlib
import json
import threading

import anyio
import anyio.from_thread
import anyio.lowlevel
from tether.mux import MuxArrivals
from tether.session import SessionLost, SessionServer


class FakeServer:
    """
    A unix socket that answers one command on each channel and closes it,
    the way the real server does: over a tether session, on a loop of its
    own in a thread. Lillecarl/pyterm#1135.
    """

    def __init__(self, path, answers):
        self.path = str(path)
        self.answers = list(answers)
        self.asked = []
        self.packets = []
        self._listening = threading.Event()
        self._stop: anyio.Event | None = None
        self._token = None
        self.thread = threading.Thread(target=anyio.run, args=(self._run,), daemon=True)
        self.thread.start()
        if not self._listening.wait(10):
            raise RuntimeError("the fake server did not start")

    async def _run(self):
        self._stop = anyio.Event()
        self._token = anyio.lowlevel.current_token()
        listener = await anyio.create_unix_listener(self.path)
        async with SessionServer.running() as server, anyio.create_task_group() as tasks:
            tasks.start_soon(server.serve_all, MuxArrivals(listener))
            tasks.start_soon(self._sessions, server, tasks)
            self._listening.set()
            await self._stop.wait()
            await listener.aclose()
            tasks.cancel_scope.cancel()

    async def _sessions(self, server, tasks):
        while True:
            tasks.start_soon(self._channels, await server.accept(), tasks)

    async def _channels(self, session, tasks):
        with contextlib.suppress(SessionLost, anyio.EndOfStream):
            while True:
                tasks.start_soon(self._answer, await session.accept())

    async def _answer(self, channel):
        data = b""
        with contextlib.suppress(SessionLost, anyio.EndOfStream):
            while b"\0" not in data:
                data += await channel.receive()
        packet = json.loads(data.split(b"\0", 1)[0].decode("utf-8"))
        self.asked.append(packet["data"])
        self.packets.append(packet)

        answer = self.answers.pop(0) if self.answers else ("", "", 0)
        out, err, code = answer
        for kind, text in (("out", out), ("err", err)):
            if text:
                await channel.send(json.dumps({"cmd": kind, "data": text}).encode() + b"\0")
        await channel.send(json.dumps({"cmd": "exit", "code": code}).encode() + b"\0")
        channel.close()

    def close(self):
        if self._stop is not None and self._token is not None:
            anyio.from_thread.run_sync(self._stop.set, token=self._token)
        self.thread.join(10)
