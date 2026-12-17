"""
A client that attaches and takes every byte, as fast as a terminal that
keeps up, in a process of its own: `measure_loop_stalls.py` runs it, so
the reading costs the server's loop nothing.

    python drain_client.py <socket> <packet as JSON>...
"""

from __future__ import annotations

import json
import sys

import anyio
from libpymux.dialing import dialing_unix
from libpymux.wire import encode_json


async def drain(path: str, packets: list[dict]) -> None:
    async with dialing_unix(path) as stream:
        for packet in packets:
            await stream.send(encode_json(packet))
        while True:
            try:
                await stream.receive()
            except anyio.EndOfStream, anyio.BrokenResourceError:
                return


if __name__ == "__main__":
    anyio.run(drain, sys.argv[1], [json.loads(one) for one in sys.argv[2:]])
