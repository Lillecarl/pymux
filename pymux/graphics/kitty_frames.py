"""
A window pane's frame as kitty graphics commands, encoded where the
terminal is. Lillecarl/pyterm#636.

The server sends raw RGB rectangles (`pysmithay.Compositor.frame_rects`),
and whoever writes to the terminal turns them into commands: the whole
frame as `a=t`, and the damage after it as edits of the root frame
(`a=f,r=1,X=1`), the keys `pysmithay/src/kitty.rs` writes.

**Two ways to carry the pixels.** A kitty on the same machine reads them
from POSIX shared memory (`t=s`): one `memcpy` here, and none of the
compression and base64 that cost 12 ms a frame at 1600x900. Any other
terminal gets them zlib compressed and base64 encoded in the command
itself (`t=d`, `o=z`). Which one a terminal takes is asked once,
with `SHM_PROBE`.

A window pane in a codec (`window-codec`) comes as encoded frames, which
`decoders` turns back into RGB rectangles here. Lillecarl/pyterm#641.

**The terminal gets RGBA**, though everything before it is RGB. kitty
uploads an RGB image as `GL_RGB`, which Apple's GL converts on the CPU
for every upload: a quarter of kitty's busy time on Carl's Mac. RGBA
rows are also four-byte aligned, which kitty's other path needs.
"""

from __future__ import annotations

import base64
import contextlib
import itertools
import os
import zlib
from collections.abc import Callable, Iterable
from multiprocessing import shared_memory
from typing import Any, NamedTuple

from libpymux.protocol import Codec
from pyte.sequences.kitty_graphics import Action, Compression, GraphicsCommand, GraphicsKey, Medium, Quiet, Value

__all__ = ["SHM_PROBE_ID", "Base64Carrier", "Pictures", "ShmCarrier", "decoders", "frame_commands", "shm_probe"]

#: kitty's key for 8-bit RGBA, and its bytes a pixel.
FORMAT = 32
BYTES_PER_PIXEL = 4

#: kitty takes at most this many bytes of base64 in one command.
CHUNK = 4096

#: The image id of the shm probe: one no pane ever takes.
SHM_PROBE_ID = 0x7FFF_FF31

#: macOS refuses a POSIX shm name longer than this. kitty says so too
#: (`data-types.c`, `SHM_NAME_MAX`).
SHM_NAME_MAX = 30


class Rect(NamedTuple):
    "RGB pixels of a window pane's frame, and where on the frame they go."

    x: int
    y: int
    width: int
    height: int
    pixels: bytes


class _Held(NamedTuple):
    "The copy of a frame a terminal is known to hold, as RGB."

    width: int
    height: int
    picture: bytearray


def rgba(rgb: bytes) -> bytearray:
    "RGB pixels as opaque RGBA."
    count = len(rgb) // 3
    out = bytearray(b"\xff") * (count * BYTES_PER_PIXEL)
    for channel in range(3):
        out[channel::BYTES_PER_PIXEL] = rgb[channel : count * 3 : 3]
    return out


class Base64Carrier:
    "Pixels inside the command: zlib, then base64, in chunks kitty takes."

    def command(self, keys: dict[GraphicsKey, Value], pixels: bytes | bytearray) -> str:
        payload = base64.b64encode(zlib.compress(pixels, 1)).decode("ascii")
        chunks = [payload[start : start + CHUNK] for start in range(0, len(payload), CHUNK)] or [""]
        out = []
        for index, chunk in enumerate(chunks):
            more = int(index + 1 < len(chunks))
            if index == 0:
                first = {**keys, GraphicsKey.FORMAT: FORMAT, GraphicsKey.COMPRESSION: Compression.ZLIB}
                out.append(str(GraphicsCommand({**first, GraphicsKey.MORE: more}, chunk)))
            else:
                out.append(str(GraphicsCommand({GraphicsKey.MORE: more}, chunk)))
        return "".join(out)


class ShmCarrier:
    """
    Pixels in a POSIX shared memory object of their own, which kitty
    maps, reads and unlinks.

    **A new object for every command**: kitty reads it when it gets to
    the command, so one written again before then would show the wrong
    frame. `close` unlinks what kitty never got to, as at exit.
    """

    _carriers = itertools.count()

    def __init__(self) -> None:
        # A carrier of its own in the name: a client makes one each run, and
        # one still open in the same process would hold the next one's names.
        self._prefix = "pmx%x-%x-" % (os.getpid(), next(ShmCarrier._carriers))
        self._counter = itertools.count()
        self._made: list[str] = []

    def _name(self) -> str:
        # The counter wraps well inside the length macOS allows: a name
        # is used once, and read before thousands more are made.
        name = "%s%x" % (self._prefix, next(self._counter) % 0x1000000)
        assert len(name) + 1 <= SHM_NAME_MAX
        return name

    def write(self, pixels: bytes | bytearray) -> str:
        "Put `pixels` in a new object, and answer the name kitty opens."
        name = self._name()
        memory = shared_memory.SharedMemory(name, create=True, size=max(1, len(pixels)), track=False)
        try:
            buffer = memory.buf
            assert buffer is not None, "a SharedMemory that is open has a buffer"
            buffer[: len(pixels)] = pixels
        finally:
            memory.close()
        self._made.append(name)
        # Names kitty unlinked are gone already; keep the list short.
        if len(self._made) > 256:
            del self._made[:128]
        return "/" + name

    def command(self, keys: dict[GraphicsKey, Value], pixels: bytes | bytearray) -> str:
        # `S=` always: kitty maps the size of the object when none is
        # given, and macOS rounds an object up to a page.
        name = base64.b64encode(self.write(pixels).encode()).decode("ascii")
        return str(
            GraphicsCommand(
                {
                    **keys,
                    GraphicsKey.FORMAT: FORMAT,
                    GraphicsKey.MEDIUM: Medium.SHARED_MEMORY,
                    GraphicsKey.SIZE: len(pixels),
                },
                name,
            )
        )

    def close(self) -> None:
        for name in self._made:
            with contextlib.suppress(FileNotFoundError):
                shared_memory.SharedMemory(name, track=False).unlink()
        self._made.clear()


def frame_commands(
    image_id: int,
    whole: bool,
    width: int,
    height: int,
    # A decoder's own rectangles too, which come out of Rust as plain tuples.
    rects: Iterable[tuple[int, int, int, int, bytes]],
    carrier: Base64Carrier | ShmCarrier,
    answer: bool = False,
) -> str:
    """
    The commands that bring image `image_id` up to date with these RGB
    rectangles. With `answer`, the terminal answers the last one once it
    processed it; every other command is quiet.

    An edit says `C=1`: without it kitty blends every RGBA pixel over
    the old one on the CPU, where it copies RGB rows.
    """
    rects = list(rects)
    out = []
    for index, (x, y, w, h, pixels) in enumerate(rects):
        keys: dict[GraphicsKey, Value]
        if whole:
            keys = {
                GraphicsKey.ACTION: Action.TRANSMIT,
                GraphicsKey.IMAGE_ID: image_id,
                GraphicsKey.WIDTH: width,
                GraphicsKey.HEIGHT: height,
            }
        else:
            keys = {
                GraphicsKey.ACTION: Action.FRAME,
                GraphicsKey.IMAGE_ID: image_id,
                GraphicsKey.EDIT_FRAME: 1,
                GraphicsKey.SOURCE_X: x,
                GraphicsKey.SOURCE_Y: y,
                GraphicsKey.WIDTH: w,
                GraphicsKey.HEIGHT: h,
                GraphicsKey.COMPOSITION: 1,
                GraphicsKey.CURSOR: 1,
            }
        if not (answer and index == len(rects) - 1):
            keys[GraphicsKey.QUIET] = Quiet.NOTHING
        out.append(carrier.command(keys, rgba(pixels)))
    return "".join(out)


class Pictures:
    """
    The client's copy of each window pane's picture, so a frame of many
    rectangles goes to the terminal as one edit: their bounding box.

    kitty uploads the whole image to the GPU again for every edit
    command (`graphics.c`, `update_current_frame`). A Firefox frame is a
    strip per line of text, and on Carl's Mac about 250 strips a second
    were 250 uploads of a Retina-sized image: macOS converts each on the
    CPU, and the GPU starved the whole desktop. Lillecarl/pyterm#646.
    """

    def __init__(self) -> None:
        self._held: dict[int, _Held] = {}

    def clear(self) -> None:
        self._held.clear()

    def merged(self, image: int, whole: bool, width: int, height: int, rects: list[Rect]) -> list[Rect]:
        "Take the frame into the copy, and answer the rectangles to send: one, when the copy allows."
        if whole:
            if len(rects) == 1 and len(rects[0].pixels) == width * height * 3:
                self._held[image] = _Held(width, height, bytearray(rects[0].pixels))
            else:
                self._held.pop(image, None)
            return rects
        held = self._held.get(image)
        if held is None or (held.width, held.height) != (width, height):
            return rects
        picture = held.picture
        row = width * 3
        for x, y, w, h, pixels in rects:
            for line in range(h):
                at = (y + line) * row + x * 3
                picture[at : at + w * 3] = pixels[line * w * 3 : (line + 1) * w * 3]
        if len(rects) <= 1:
            return rects
        left = min(rect.x for rect in rects)
        top = min(rect.y for rect in rects)
        right = max(rect.x + rect.width for rect in rects)
        bottom = max(rect.y + rect.height for rect in rects)
        box = b"".join(picture[line * row + left * 3 : line * row + right * 3] for line in range(top, bottom))
        return [Rect(left, top, right - left, bottom - top, box)]


def decoders() -> dict[str, Callable[[], Any]]:
    """
    The codecs this machine decodes, and what makes a decoder of each:
    `decoder.decode(data, rects)` answers `(width, height, [(x, y, w, h,
    rgb)])`. None without pymux_rs, which builds them.
    """
    try:
        from pymux_rs import Vp9Decoder
    except ImportError:
        return {}
    return {Codec.VP9: Vp9Decoder}


def shm_probe(carrier: ShmCarrier) -> str:
    """
    The query that asks a terminal whether it reads shared memory: one
    clear pixel under `SHM_PROBE_ID`. kitty answers `OK`, or an error
    when it cannot open the object; a terminal without the protocol says
    nothing.
    """
    return carrier.command(
        {
            GraphicsKey.ACTION: Action.QUERY,
            GraphicsKey.IMAGE_ID: SHM_PROBE_ID,
            GraphicsKey.WIDTH: 1,
            GraphicsKey.HEIGHT: 1,
        },
        bytes(BYTES_PER_PIXEL),
    )
