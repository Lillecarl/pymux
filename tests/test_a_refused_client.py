"""
What a client reads when the server will not have it.

`pymux integrated` holds the server and its one terminal in one
process, so a second terminal cannot attach over the socket and the
server says so: "This pymux runs in one terminal, and that terminal is
taken." Lillecarl/pyterm#161.

**The sentence has to reach the person.**
`pymux.connection.attach.refuse_the_attach` awaits both writes before it
closes, so the reason is on its way. The client is still in its
handshake at that moment, and its next packet meets a socket with no
reader. That raised, so the person read "BrokenPipeError: [Errno 32]
Broken pipe" instead -- on a loaded machine, where the close wins the
race. It also took `check_second_terminal` down with it, and a red run
of a check stays in the store until somebody deletes it by hand.
Lillecarl/pyterm#481.
"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass

import anyio
import pytest
from channel_ends import two_ends
from libpymux.dialing import ChannelStream
from libpymux.protocol import Packet
from libpymux.wire import PacketReader, encode_json

from pymux.client.posix import PosixClient
from pymux.client.sender import Sender
from pymux.connection.attach import CANNOT_ATTACH


@dataclass
class Refused:
    client: PosixClient
    stream: ChannelStream

    async def said(self) -> list[dict]:
        "Everything the server wrote before it closed, read in order."
        reader = PacketReader()
        packets: list[dict] = []
        with anyio.fail_after(5):
            while True:
                try:
                    packets += reader.feed(await self.stream.receive())
                except anyio.EndOfStream:
                    return packets


@pytest.fixture
async def refused() -> AsyncIterator[Refused]:
    """
    A client whose server wrote the refusal and closed, as the server
    really does it: the reason, the code to leave with, then the close.
    """
    async with two_ends() as ends:
        for packet in (
            {"cmd": Packet.OUT, "data": CANNOT_ATTACH},
            {"cmd": Packet.EXIT, "code": 1},
        ):
            await ends.server.write(encode_json(packet))
        ends.server.close()

        channel = ends.client.channel
        stream = ChannelStream(channel, channel.session, owns_session=False)
        client = PosixClient.__new__(PosixClient)
        client.exit_code = 0
        client._loop_thread = threading.get_ident()
        client._sender = Sender()
        client._sender.open(stream)
        yield Refused(client, stream)


async def test_the_next_packet_of_the_handshake_does_not_raise(refused):
    "`_start_gui` sends one more after the server has already gone."
    await refused.said()
    refused.client.send_packet({"cmd": Packet.DETECT})


async def test_the_reason_is_still_there_to_read(refused):
    """
    The whole point. What the server wrote before it closed waits on this
    side, and a client that died sending never read it.
    """
    refused.client.send_packet({"cmd": Packet.DETECT})
    assert {"cmd": Packet.OUT, "data": CANNOT_ATTACH} in await refused.said()


async def test_the_code_to_leave_with_is_there_too(refused):
    "A script has only the code to tell a refusal from a detach. #334."
    refused.client.send_packet({"cmd": Packet.DETECT})
    assert [one["code"] for one in await refused.said() if one["cmd"] == Packet.EXIT] == [1]
