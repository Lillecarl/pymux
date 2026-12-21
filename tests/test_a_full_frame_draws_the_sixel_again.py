"""
A full frame paints every cell, and a sixel's pixels are cells. So the
frame after it has to put the image back, whoever asked for the frame.

foot drew nothing of a sixel fixture through pymux in six runs of eight
under load: the terminal's late answers (the focus, the emoji width,
OSC 66) each asked for a full frame after the image's own, and that
frame wiped it. Lillecarl/pyterm#1021.
"""

from __future__ import annotations

from libpymux.protocol import Field, Packet
from prompt_toolkit.data_structures import Size
from session import once, over_connection

from pymux.core.main import Pymux

SIZE = Size(rows=10, columns=40)

#: The primary device attributes of a terminal that draws sixel.
SIXEL_TERMINAL = "\x1b[?62;4c"

SIXEL = "\x1bP"


class Recorder:
    def __init__(self) -> None:
        self.out = ""

    def __call__(self, packet) -> None:
        if packet.get("cmd") == "out":
            self.out += packet.get("data", "")


async def test_a_full_frame_nobody_asked_the_images_for_draws_the_sixel_again():
    recorder = Recorder()
    command = "sh -c 'printf \"\\033Pq#1;2;100;0;0#1~~~~~~\\033\\\\X\\n\"; sleep 30'"
    async with over_connection(pymux=Pymux(startup_command=command), read_packet=recorder) as session:
        state, _ = await session.attach("one", SIZE)
        await once(lambda: "X" in recorder.out, 10.0, "the pane never drew")
        state.client.connection._process({Field.CMD: Packet.DETECT})
        state.client.connection._process({"cmd": "in", "data": SIXEL_TERMINAL})
        await once(lambda: SIXEL in recorder.out, 10.0, lambda: "no sixel: %r" % recorder.out)
        # The image's own full frame, which draws it a second time.
        await once(lambda: recorder.out.count(SIXEL) >= 2, 10.0, lambda: "drawn once: %r" % recorder.out)

        before = len(recorder.out)
        # What a late answer of the terminal does.
        state.client.request_repaint()
        await once(lambda: "X" in recorder.out[before:], 10.0, lambda: "no full frame: %r" % recorder.out[before:])
        await once(lambda: SIXEL in recorder.out[before:], 10.0, lambda: "wiped: %r" % recorder.out[before:])
