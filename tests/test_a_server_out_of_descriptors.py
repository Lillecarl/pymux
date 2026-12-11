"""
A server with no descriptor left refuses the one client, and goes on.
An accept that raised EMFILE ended the whole server, every pane with it.
"""

from __future__ import annotations

import errno
import socket

import anyio
from fairclock import anyio as fair_anyio

from pymux.introspect import descriptor_kinds
from pymux.pipes import posix
from pymux.pipes.posix import bind_and_listen_on_posix_socket


async def test_a_listener_out_of_descriptors_takes_the_next_client(tmp_path, monkeypatch):
    monkeypatch.setattr(posix, "ACCEPT_RETRY_SECONDS", 0.0)
    accept = socket.socket.accept
    refused = []

    def out_of_descriptors_once(self):
        if not refused:
            refused.append(True)
            raise OSError(errno.EMFILE, "Too many open files")
        return accept(self)

    monkeypatch.setattr(socket.socket, "accept", out_of_descriptors_once)
    taken = []
    listener = bind_and_listen_on_posix_socket(str(tmp_path / "s"), taken.append)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(listener.serve)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(listener.socket_name)
            with fair_anyio.fail_after(10):
                while not taken:
                    await anyio.lowlevel.checkpoint()
        tasks.cancel_scope.cancel()
    listener.close()
    for connection in taken:
        connection.close()
    assert refused
    assert len(taken) == 1


def test_a_crash_report_counts_descriptors_by_what_they_are(tmp_path):
    fd_dir = tmp_path / "fd"
    fd_dir.mkdir()
    targets = ["socket:[11]", "socket:[11]", "socket:[12]", "socket:[99]", "pipe:[5]", "/dev/pts/3", "/var/log/x"]
    for number, target in enumerate(targets):
        (fd_dir / str(number)).symlink_to(target)
    net = tmp_path / "net"
    net.mkdir()
    (net / "unix").write_text(
        "Num       RefCount Protocol Flags    Type St Inode Path\n"
        "0000000000000000: 00000003 00000000 00000000 0001 03    11 /run/pymux.sock\n"
        "0000000000000000: 00000003 00000000 00000000 0001 03    12\n"
    )
    assert descriptor_kinds(fd_dir, net) == [
        (2, "unix socket /run/pymux.sock"),
        (1, "/dev/pts"),
        (1, "/var/log/x"),
        (1, "pipe"),
        (1, "socket"),
        (1, "unix socket (unnamed)"),
    ]


def test_descriptors_where_there_is_no_proc(tmp_path):
    assert descriptor_kinds(tmp_path / "absent", tmp_path / "absent") == []
