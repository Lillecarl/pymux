"""
A client's connection and the server's, over a tether session whose
carrier a test can stall, resume and cut. Lillecarl/pyterm#1135.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
from tether.carrier import Carrier
from tether.inproc import Faults, pipe
from tether.mux import Mux, Side
from tether.session import Session, SessionServer

from pymux.pipes.channel import LABEL, ChannelConnection


@dataclass
class Ends:
    client: ChannelConnection
    server: ChannelConnection
    faults: list[Faults]

    def cut(self) -> None:
        self.faults[-1].cut()


@asynccontextmanager
async def two_ends() -> AsyncIterator[Ends]:
    "A client's connection and the server's, over a carrier the dialer dials again after each cut."
    faults: list[Faults] = []
    async with SessionServer.running() as server, anyio.create_task_group() as tasks:

        @asynccontextmanager
        async def redial(_session: str) -> AsyncIterator[Carrier]:
            near, far, fault = pipe()
            faults.append(fault)

            async def serve() -> None:
                async with Mux.over(far, Side.LISTENER) as listener:
                    await server.serve(listener)

            tasks.start_soon(serve)
            async with Mux.over(near, Side.DIALER) as carrier:
                yield carrier

        async with Session.dialing(redial) as session:
            client = ChannelConnection(await session.open(LABEL))
            served = await server.accept()
            yield Ends(client, ChannelConnection(await served.accept()), faults)
        tasks.cancel_scope.cancel()
