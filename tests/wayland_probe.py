"""
A Wayland window for the window pane suite: it draws one colour, then a
red square once its first frame was shown, and writes every key and
button it receives to the file named on its command line. With
`--animate` it then draws a frame each time the last one was shown, and
writes "frame" for each. With `--idle` it commits nothing but a frame
callback instead, as Firefox does to wait for the next frame, and
writes "idle" each time one is answered. Each time the pointer enters,
it asks for a text pointer, and it writes "leave" each time the pointer
leaves. With `--text` it takes text through text input while it has
the keyboard, and writes "text <string>" for each.

It stays up until it is asked to close, which is what a window pane
does to a window when the pane is killed.
"""

from __future__ import annotations

import faulthandler
import mmap
import os
import sys

from pywayland.client import Display
from pywayland.protocol.cursor_shape_v1 import WpCursorShapeDeviceV1, WpCursorShapeManagerV1
from pywayland.protocol.text_input_unstable_v3 import ZwpTextInputManagerV3
from pywayland.protocol.wayland import WlCompositor, WlSeat, WlShm
from pywayland.protocol.xdg_shell import XdgWmBase
from pywayland.utils import AnonymousFile

#: B, G, R, A, as an ARGB8888 word is in memory.
FILL = bytes([0x99, 0x66, 0x33, 0xFF])
RED = bytes([0x00, 0x00, 0xFF, 0xFF])


def dispatched(call, log) -> None:
    """
    `call` the display, and leave at once if the compositor went away,
    for the reason the end of this file gives.
    """
    try:
        call()
    except RuntimeError:
        log.write("gone\n")
        os._exit(0)


def main(log_path: str, animate: bool, idle: bool, text: bool) -> None:
    log = open(log_path, "a", buffering=1)
    faulthandler.enable(file=log)
    display = Display()
    display.connect()

    def waiting_for_events() -> None:
        display.dispatch(block=True)

    registry = display.get_registry()
    offered = {}
    registry.dispatcher["global"] = lambda _r, name, interface, version: offered.update({interface: (name, version)})
    display.roundtrip()

    def bind(interface):
        name, version = offered[interface.name]
        return registry.bind(name, interface, min(version, interface.version))

    compositor = bind(WlCompositor)
    shm = bind(WlShm)
    wm_base = bind(XdgWmBase)
    wm_base.dispatcher["ping"] = lambda wm, serial: wm.pong(serial)
    seat = bind(WlSeat)
    keyboard = seat.get_keyboard()
    keyboard.dispatcher["key"] = lambda _k, _serial, _time, key, state: log.write("key %d %d\n" % (key, state))
    pointer = seat.get_pointer()
    pointer.dispatcher["motion"] = lambda _p, _time, x, y: log.write("motion %d %d\n" % (x, y))
    pointer.dispatcher["leave"] = lambda _p, _serial, _surface: log.write("leave\n")
    pointer.dispatcher["button"] = lambda _p, _serial, _time, button, state: log.write(
        "button %d %d\n" % (button, state)
    )
    pointer.dispatcher["axis"] = lambda _p, _time, axis, value: log.write("axis %d %d\n" % (axis, int(value)))
    shapes = bind(WpCursorShapeManagerV1).get_pointer(pointer)
    pointer.dispatcher["enter"] = lambda _p, serial, *_rest: shapes.set_shape(
        serial, WpCursorShapeDeviceV1.shape.text.value
    )

    surface = compositor.create_surface()
    xdg_surface = wm_base.get_xdg_surface(surface)
    toplevel = xdg_surface.get_toplevel()
    toplevel.set_title("probe")
    toplevel.set_app_id("pymux.probe")

    size = [64, 32]
    configured = []
    closing = []
    #: The pane's size arrived, which resizes the canvas pymux draws on.
    sized = []

    def on_toplevel_configure(_toplevel, width, height, _states):
        if width and height:
            sized.append((width, height))
            log.write("size %d %d\n" % (width, height))

    def on_configure(xdg, serial):
        xdg.ack_configure(serial)
        configured.append(serial)

    toplevel.dispatcher["configure"] = on_toplevel_configure

    def on_close(_toplevel) -> None:
        closing.append(True)
        if not drew:
            # Asked before it drew everything: a pane no client sizes
            # never gets that far. A callback's raise goes nowhere.
            log.write("closed\n")
            os._exit(0)

    drew = []
    toplevel.dispatcher["close"] = on_close
    xdg_surface.dispatcher["configure"] = on_configure
    surface.commit()
    while not configured:
        dispatched(waiting_for_events, log)

    width, height = size
    stride = width * 4
    length = stride * height
    with AnonymousFile(length) as fd:
        pool = shm.create_pool(fd, length)
        pixels = mmap.mmap(fd, length)
    buffer = pool.create_buffer(0, width, height, stride, WlShm.format.argb8888.value)

    pixels[:] = FILL * (width * height)
    surface.attach(buffer, 0, 0)
    surface.damage_buffer(0, 0, width, height)
    shown = []
    #: The frame callback not yet answered. pywayland holds a proxy only
    #: weakly, in a cycle, so one nobody holds dies at the next garbage
    #: collection and is never answered. Lillecarl/pyterm#713.
    waiting = []

    def ask_for_frame() -> None:
        callback = surface.frame()
        callback.dispatcher["done"] = lambda _callback, _time: shown.append(True)
        waiting[:] = [callback]

    ask_for_frame()
    surface.commit()
    # The buffer keeps its first size, and the square comes after the
    # pane's size did: a canvas that changes size is sent whole, so an
    # edit before it would never be one.
    while not (shown and sized):
        dispatched(waiting_for_events, log)
    # One frame at the new size, taken by the client, before the square:
    # the resize and the square in one frame would go whole.
    shown.clear()
    surface.attach(buffer, 0, 0)
    surface.damage_buffer(0, 0, 1, 1)
    ask_for_frame()
    surface.commit()
    while not shown:
        dispatched(waiting_for_events, log)

    for row in range(5, 9):
        start = row * stride + 10 * 4
        pixels[start : start + 16] = RED * 4
    surface.attach(buffer, 0, 0)
    surface.damage_buffer(10, 5, 4, 4)
    shown.clear()
    ask_for_frame()
    surface.commit()

    # With --text, a text field, as a toolkit has one: text input enabled
    # whenever the window has the keyboard, and each committed string
    # written. Lillecarl/pyterm#626.
    if text:
        text_inputs = bind(ZwpTextInputManagerV3)
        text_input = text_inputs.get_text_input(seat)

        def take_text(text_input, _surface) -> None:
            text_input.enable()
            text_input.commit()

        text_input.dispatcher["enter"] = take_text
        text_input.dispatcher["commit_string"] = lambda _ti, text: log.write("text %s\n" % (text,))
    log.write("drew\n")
    drew.append(True)

    # With --animate, a new frame each time the last was shown.
    flip = 0
    while not closing:
        dispatched(waiting_for_events, log)
        if animate and shown:
            shown.clear()
            log.write("frame\n")
            flip ^= 1
            pixels[0:4] = RED if flip else FILL
            surface.attach(buffer, 0, 0)
            surface.damage_buffer(0, 0, 1, 1)
            ask_for_frame()
            surface.commit()
        elif idle and shown:
            shown.clear()
            log.write("idle\n")
            ask_for_frame()
            surface.commit()
    log.write("closed\n")
    toplevel.destroy()
    xdg_surface.destroy()
    surface.destroy()
    dispatched(display.roundtrip, log)


if __name__ == "__main__":
    main(sys.argv[1], "--animate" in sys.argv[2:], "--idle" in sys.argv[2:], "--text" in sys.argv[2:])
    # Not through the interpreter's own exit, whose last collection
    # frees pywayland's proxies after their display: wl_proxy_destroy
    # crashed there in every run. Lillecarl/pyterm#1151.
    os._exit(0)
