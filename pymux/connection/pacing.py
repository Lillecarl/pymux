"""
How fast a client gets frames: a status report behind each frame, whose
answer says the terminal read it (Lillecarl/pyterm#261, #827), the window
pane frames a client has not answered yet (Lillecarl/pyterm#643), and the
counts `#{client_fps}` reads.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import (
    TYPE_CHECKING,
    ClassVar,
)

import anyio
from pyte.keep import Keep
from pyte.sequences.reports import ask_status

from ..log import logger
from ..options.client_options import ClientOptions

if TYPE_CHECKING:
    from .client import ClientRole

__all__ = ["FramePacing"]

#: A status report and its answer: 0 is ready, 3 a malfunction, and
#: either says the terminal read everything sent before the report.
#: Lillecarl/pyterm#261.
STATUS_REPORT = ask_status()

#: How long a window pane's frame may go unanswered before the next one
#: goes all the same. Lillecarl/pyterm#645.
FRAME_ANSWER_SECONDS = 2.0


class FramePacing:
    """
    One connection's frames on their way to its terminal.
    """

    KEEP: ClassVar[dict[str, Keep]] = {
        "client": Keep.REBUILT,
        "paced": Keep.REBUILT,
        # A frame in flight belongs to the connection it went out on.
        "frames_out": Keep.DROPPED,
        # A new server asks its own reports, and learns again whether
        # the terminal answers them.
        "unread": Keep.DROPPED,
        "frame_held": Keep.DROPPED,
        "answers_reports": Keep.DROPPED,
        "frames_shown": Keep.DROPPED,
        "frames_sent": Keep.DROPPED,
        "rate_frames": Keep.DROPPED,
        "window_frames_sent": Keep.DROPPED,
        "rate_window_frames": Keep.DROPPED,
        # The client state that sets it is made again.
        "drawing_for_time": Keep.REBUILT,
    }

    def __init__(self, client: ClientRole) -> None:
        self.client = client

        #: Window frames sent and not yet answered with `frame-shown`,
        #: for a client that answers; set while there are none.
        #: Lillecarl/pyterm#643.
        self.frames_out = 0
        self.frames_shown = anyio.Event()
        self.frames_shown.set()
        #: Whether this client said its terminal answers a status
        #: report, the size of each frame whose report is not answered
        #: yet, oldest first, and whether one ever was. Lillecarl/pyterm#261.
        self.paced = False
        self.unread: deque[int] = deque()
        self.answers_reports = False
        #: A frame was skipped for the terminal, so its answer asks for
        #: the next one. Lillecarl/pyterm#826.
        self.frame_held = False
        #: The frames this client was sent that drew more than the clock
        #: and the meters, and what `#{client_fps}` reads off them.
        #: Lillecarl/pyterm#598, Lillecarl/pyterm#996.
        self.frames_sent = 0
        self.rate_frames = client.pymux.meters.meter(lambda: self.frames_sent)
        #: Whether the frame going out is one only time asked for
        #: (`ClientApplication.drawing_for_time`). The client state sets
        #: it; a command's client draws nothing.
        self.drawing_for_time: Callable[[], bool] = lambda: False
        #: The window panes' frames, which go out apart from the frames
        #: above, and what `#{client_window_fps}` reads off them.
        self.window_frames_sent = 0
        self.rate_window_frames = client.pymux.meters.meter(lambda: self.window_frames_sent)

    def frame_answered(self) -> None:
        self.frames_out = max(0, self.frames_out - 1)
        if not self.frames_out:
            self.frames_shown.set()

    async def frames_all_shown(self) -> None:
        """
        Wait until the client answered every window frame it was sent, or
        went. A terminal that never answers is let go after
        `FRAME_ANSWER_SECONDS`, so it costs frames and never the window.
        """
        with anyio.move_on_after(FRAME_ANSWER_SECONDS) as waited:
            while self.frames_out and not self.client.connection.closed:
                await self.frames_shown.wait()
        if waited.cancelled_caught:
            logger.warning("Client %s did not answer %d window frames.", self.client.client_id or "?", self.frames_out)
            self.frames_out = 0
            self.frames_shown.set()

    async def drained(self) -> None:
        """
        Wait until this client's terminal took what it was sent: every
        window frame answered, for a client that answers, and the
        socket empty. Lillecarl/pyterm#643.
        """
        await self.client.connection.pipe_connection.writable()
        if self.client.graphics.windows.frame_room is not None:
            await self.frames_all_shown()

    def frame_went_out(self) -> None:
        if not self.drawing_for_time():
            self.frames_sent += 1

    def window_frame_went_out(self) -> None:
        self.window_frames_sent += 1
        if self.client.graphics.windows.frame_room is not None:
            self.frames_out += 1
            if self.frames_shown.is_set():
                self.frames_shown = anyio.Event()

    def report_after_frame(self, size: int) -> str:
        """
        What goes behind a frame of `size` bytes: a status report, for a
        client whose terminal answers one. The answer arrives once the
        terminal read everything before it, which over ssh is the only
        thing that says a frame reached the person. Lillecarl/pyterm#261.
        """
        if not self.paced:
            return ""
        self.unread.append(size + len(STATUS_REPORT))
        return STATUS_REPORT

    def status_answered(self) -> None:
        """
        The terminal read a frame. A frame held back for it can draw.
        """
        if self.unread:
            self.unread.popleft()
        self.answers_reports = True
        if self.frame_held and not self.waits_for_terminal and self.client.state is not None:
            self.frame_held = False
            self.client.state.app.invalidate()

    @property
    def waits_for_terminal(self) -> bool:
        """
        Whether the next frame waits: as many frames, or as many bytes,
        are on their way to a terminal that has answered before as this
        client's `frames-in-flight` and `bytes-in-flight` allow. A frame
        goes whenever none is, so a big one on a slow link waits for the
        answer and never builds a backlog. One that never answered is
        never waited for, so a terminal that ignores the report costs
        nothing; one that answered and went quiet holds a few frames and
        no more, which is the dead link of a phone that lost its signal.
        Lillecarl/pyterm#827.
        """
        if not self.answers_reports or not self.unread:
            return False
        options = self.client.state.options if self.client.state is not None else ClientOptions()
        frames, size = options.frames_in_flight, options.bytes_in_flight
        return bool(frames and len(self.unread) >= frames) or bool(size and sum(self.unread) >= size)
