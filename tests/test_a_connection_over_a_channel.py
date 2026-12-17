"""
A connection over a pywire channel keeps a socket's promises, and a lost
carrier costs it nothing. Lillecarl/pyterm#1135.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import pytest
from libpymux.protocol import Field, Packet
from libpymux.wire import MSGPACK_ZSTD, encode_json, encode_msgpack
from pywire.carrier import Carrier
from pywire.inproc import Faults, pipe
from pywire.mux import Mux, Side
from pywire.session import Session, SessionServer

from pymux.pipes.base import BrokenPipeError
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


def packet(number: int) -> dict:
    return {Field.CMD: Packet.IN, Field.DATA: "key %d" % (number,)}


async def test_packets_arrive_in_order_across_cuts_and_the_turn_to_zstd() -> None:
    """The zstd stream spans the cuts: each message arrives once and in order, so it decompresses."""
    count = 300
    turn = {Field.CMD: Packet.WIRE, Field.WIRE: MSGPACK_ZSTD}
    with anyio.fail_after(10):
        async with two_ends() as ends:
            async with anyio.create_task_group() as tasks:

                async def send() -> None:
                    await ends.server.write(encode_json(packet(0)))
                    await ends.server.write(encode_json(turn), compress_after=True)
                    for number in range(1, count):
                        await ends.server.write(encode_msgpack(packet(number)))
                        if number % 50 == 0:
                            ends.cut()

                tasks.start_soon(send)
                got = [await ends.client.read() for _ in range(count + 1)]
            assert got == [packet(0), turn] + [packet(number) for number in range(1, count)]
            assert ends.client.bytes_in == ends.server.bytes_out
            assert len(ends.faults) > 1


async def test_a_close_ends_the_peers_reading_after_what_was_sent() -> None:
    with anyio.fail_after(10):
        async with two_ends() as ends:
            await ends.server.write(encode_json({Field.CMD: Packet.EXIT, Field.CODE: 3}))
            ends.server.close()
            assert (await ends.client.read())[Field.CODE] == 3
            with pytest.raises(BrokenPipeError):
                await ends.client.read()
            with pytest.raises(BrokenPipeError):
                await ends.server.write(encode_json(packet(0)))


async def test_a_linger_returns_once_the_peer_closes_too() -> None:
    with anyio.fail_after(10):
        async with two_ends() as ends, anyio.create_task_group() as tasks:
            tasks.start_soon(ends.server.linger)
            with pytest.raises(BrokenPipeError):
                await ends.client.read()
            ends.client.close()


async def test_outstanding_counts_what_the_lane_has_not_taken_and_drained_waits_for_it() -> None:
    frame = encode_json({Field.CMD: Packet.OUT, Field.DATA: "x" * 100_000})
    with anyio.fail_after(10):
        async with two_ends() as ends:
            ends.faults[-1].stall()
            for _ in range(5):
                await ends.client.write(frame)
            assert ends.client.outstanding > 0
            ends.faults[-1].resume()
            for _ in range(5):
                await ends.server.read()
            await ends.client.drained()
            assert ends.client.outstanding == 0
