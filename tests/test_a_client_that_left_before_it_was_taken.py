"""
A client that hung up before the server took it is let go, and the
server goes on. On macOS its `getpeername` fails with ENOTCONN, which
anyio raises as ValueError, and that ended the server at the first
probe that connected and closed. Lillecarl/pyterm#1125.
"""

from __future__ import annotations

import socket

import anyio.abc
from fairclock import anyio as fair_anyio

from pymux.pipes.posix import bind_and_listen_on_posix_socket


async def test_a_listener_takes_the_client_after_one_that_left(tmp_path, monkeypatch):
    from_socket = anyio.abc.UNIXSocketStream.from_socket.__func__
    refused = []

    async def gone_once(cls, sock):
        if not refused:
            refused.append(True)
            raise ValueError("the socket must be connected")
        return await from_socket(cls, sock)

    monkeypatch.setattr(anyio.abc.UNIXSocketStream, "from_socket", classmethod(gone_once))
    listener = bind_and_listen_on_posix_socket(str(tmp_path / "s"))
    try:
        with (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as first,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as second,
        ):
            first.connect(listener.socket_name)
            second.connect(listener.socket_name)
            with fair_anyio.fail_after(10):
                carrier = await listener.accept()
            async with carrier:
                pass
    finally:
        listener.close()
    assert refused
