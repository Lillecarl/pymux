"""
A keyed pipe carries each key's newest value, on both routes: a pywire
keyed channel, and its twin in memory. Lillecarl/pyterm#1135.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from channel_ends import two_ends
from fairclock import anyio as fair_anyio

from pymux.pipes.base import BrokenPipeError
from pymux.pipes.keyed import ChannelKeyed, KeyedPipe, keyed_in_memory
from pymux.pipes.memory import connect_in_memory


@asynccontextmanager
async def memory_pipe() -> AsyncIterator[tuple[KeyedPipe, KeyedPipe]]:
    server, client = connect_in_memory()
    near = await server.open_keyed_beside("t")
    label, far = await client.accept_beside()
    assert label == "t"
    assert isinstance(far, type(near))
    yield near, far


@asynccontextmanager
async def channel_pipe() -> AsyncIterator[tuple[KeyedPipe, KeyedPipe]]:
    async with two_ends() as ends:
        near = await ends.server.open_keyed_beside("t")
        channel = await ends.client.channel.session.accept()
        assert channel.label == "t"
        yield near, ChannelKeyed(channel)


ROUTES = pytest.mark.parametrize("route", [memory_pipe, channel_pipe], ids=["memory", "channel"])


async def taken_until(far: KeyedPipe, wanted: dict[str, bytes | None]) -> list[tuple[str, bytes | None]]:
    "What `far` receives until it last took each key of `wanted` at that value."
    taken: list[tuple[str, bytes | None]] = []
    newest: dict[str, bytes | None] = {}
    while any(newest.get(key, b"never") != value for key, value in wanted.items()):
        key, value = await far.receive()
        taken.append((key, value))
        newest[key] = value
    return taken


@ROUTES
async def test_each_keys_newest_value_arrives_after_the_older_ones(route) -> None:
    with fair_anyio.fail_after(5):
        async with route() as (near, far):
            near.put("a", b"1")
            near.put("b", b"2")
            near.put("a", b"3")
            taken = await taken_until(far, {"a": b"3", "b": b"2"})
    assert [value for key, value in taken if key == "a"] in ([b"1", b"3"], [b"3"])
    assert [value for key, value in taken if key == "b"] == [b"2"]


async def test_in_memory_a_replaced_value_takes_the_place_of_its_replacement() -> None:
    near, far = keyed_in_memory()
    near.put("a", b"1")
    near.put("b", b"2")
    near.put("a", b"3")
    with fair_anyio.fail_after(5):
        assert [await far.receive(), await far.receive()] == [("b", b"2"), ("a", b"3")]


@ROUTES
async def test_a_removed_key_arrives_with_no_value(route) -> None:
    with fair_anyio.fail_after(5):
        async with route() as (near, far):
            near.put("a", b"1")
            near.remove("a")
            taken = await taken_until(far, {"a": None})
    assert taken[-1] == ("a", None)


@ROUTES
async def test_what_was_put_arrives_after_a_close_and_then_the_end(route) -> None:
    with fair_anyio.fail_after(5):
        async with route() as (near, far):
            near.put("a", b"1")
            near.close()
            assert await far.receive() == ("a", b"1")
            with pytest.raises(BrokenPipeError):
                await far.receive()
