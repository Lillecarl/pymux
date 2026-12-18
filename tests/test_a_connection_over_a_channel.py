"""
A connection over a tether channel keeps a socket's promises, and a lost
carrier costs it nothing. Lillecarl/pyterm#1135.
"""

from __future__ import annotations

import anyio
import anyio.lowlevel
import pytest
from channel_ends import two_ends
from libpymux.protocol import Field, Packet
from libpymux.wire import MSGPACK_ZSTD, encode_json, encode_msgpack

from pymux.pipes.base import BrokenPipeError
from pymux.pipes.channel import COMPRESS_IN_A_THREAD, TOO_SLOW_BYTES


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


async def test_outstanding_counts_what_the_lane_has_not_taken_and_writable_waits_for_it() -> None:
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
            await ends.client.writable()
            assert ends.client.outstanding == 0


async def test_writable_waits_out_a_frame_compressed_in_a_thread() -> None:
    """
    The frame is not on the channel yet while a thread compresses it, and
    the channel is written out. `writable` waits on the write, and never
    spins the loop the thread needs to hand its result back.
    """
    turn = {Field.CMD: Packet.WIRE, Field.WIRE: MSGPACK_ZSTD}
    big = {Field.CMD: Packet.OUT, Field.DATA: "".join("%08d" % n for n in range(COMPRESS_IN_A_THREAD))}
    with anyio.fail_after(10):
        async with two_ends() as ends, anyio.create_task_group() as tasks:
            await ends.server.write(encode_json(turn), compress_after=True)
            await ends.server.writable()
            tasks.start_soon(ends.server.write, encode_msgpack(big))
            await anyio.lowlevel.checkpoint()
            assert ends.server.outstanding > 0
            await ends.server.writable()
            assert ends.server.outstanding == 0
            assert [await ends.client.read() for _ in range(2)] == [turn, big]


async def test_one_packet_larger_than_the_bound_goes_through() -> None:
    "A window frame is megabytes. Lillecarl/pyterm#631."
    frame = encode_json({Field.CMD: Packet.OUT, Field.DATA: "x" * (TOO_SLOW_BYTES * 3)})
    with anyio.fail_after(10):
        async with two_ends() as ends, anyio.create_task_group() as tasks:
            tasks.start_soon(ends.server.write, frame)
            assert len((await ends.client.read())[Field.DATA]) == TOO_SLOW_BYTES * 3


async def test_a_client_that_stops_reading_is_let_go() -> None:
    "Lillecarl/pyterm#420."
    frame = encode_json({Field.CMD: Packet.OUT, Field.DATA: "x" * (TOO_SLOW_BYTES * 2)})
    with anyio.fail_after(10):
        async with two_ends() as ends, anyio.create_task_group() as tasks:
            ends.faults[-1].stall()
            tasks.start_soon(ends.server.write, frame)
            await anyio.wait_all_tasks_blocked()
            with pytest.raises(BrokenPipeError):
                await ends.server.write(encode_json(packet(0)))
            tasks.cancel_scope.cancel()


async def test_a_connection_counts_what_the_wire_carried() -> None:
    "After zstd: what a metered link pays for, not the frame. Lillecarl/pyterm#679."
    frame = encode_msgpack({Field.CMD: Packet.OUT, Field.DATA: "x" * 100_000})
    with anyio.fail_after(10):
        async with two_ends() as ends:
            await ends.server.write(
                encode_json({Field.CMD: Packet.WIRE, Field.WIRE: MSGPACK_ZSTD}), compress_after=True
            )
            await ends.server.write(frame)
            await ends.client.read()
            await ends.client.read()
            typed = encode_json(packet(1))
            await ends.client.write(typed)
            await ends.server.read()
    assert ends.client.bytes_in == ends.server.bytes_out < len(frame)
    assert ends.server.bytes_in == len(typed)


async def test_a_frame_compressed_in_a_thread_keeps_its_place_in_the_stream() -> None:
    """
    A packet past `COMPRESS_IN_A_THREAD` is compressed off the loop, and
    a small one written while it is goes into the zstd stream after it.
    Lillecarl/pyterm#634.
    """
    turn = {Field.CMD: Packet.WIRE, Field.WIRE: MSGPACK_ZSTD}
    big = {Field.CMD: Packet.OUT, Field.DATA: "".join("%08d" % n for n in range(COMPRESS_IN_A_THREAD))}
    small = {Field.CMD: Packet.OUT, Field.DATA: "after"}
    with anyio.fail_after(10):
        async with two_ends() as ends:
            async with anyio.create_task_group() as tasks:
                await ends.server.write(encode_json(turn), compress_after=True)
                tasks.start_soon(ends.server.write, encode_msgpack(big))
                await anyio.lowlevel.checkpoint()
                await ends.server.write(encode_msgpack(small))
            assert [await ends.client.read() for _ in range(3)] == [turn, big, small]
