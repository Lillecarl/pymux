"""
What one link between two servers carried, by packet kind, and how
long its queue made a packet wait: what `link_traffic` and `link_queues`
read, and what the log says when a queue holds a packet too long.

Each side counts what it sends, encoded and before zstd, and what it
receives by packet only: a read holds several packets or part of one.
The other side's `sent` rows have the bytes of what this side received,
and a question on either server reads both (`query._linked`).
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from ..log import logger

__all__ = ["SLOW_QUEUE", "Direction", "Side", "Traffic"]

#: Seconds a packet may wait in a link's queue before the log says
#: what filled it. A key waits this long behind what is ahead of it.
SLOW_QUEUE: Final = 1.0

#: Seconds between two of those log lines for one link.
SAID_EVERY: Final = 30.0


class Side(StrEnum):
    "Which end of the link this server is."

    #: This server dialled it (`connect`) and mirrors the other's sessions.
    DIALLED = "dialled"
    #: The other server dialled this one, which owns what it mirrors.
    SERVED = "served"


class Direction(StrEnum):
    SENT = "sent"
    RECEIVED = "received"


@dataclass
class Traffic:
    "The counts of one link, from when it started."

    #: The other server, as this one names it.
    link: str
    side: Side
    packets: Counter[tuple[Direction, str]] = field(default_factory=Counter)
    sizes: Counter[tuple[Direction, str]] = field(default_factory=Counter)
    #: What went into the queue since the log last spoke, by kind, in bytes.
    queued_since: Counter[str] = field(default_factory=Counter)
    #: The longest wait in the queue, in seconds, since the link started.
    longest_wait: float = 0.0
    #: How many packets wait now, and since when the oldest waits.
    waiting: int = 0
    oldest: float | None = None
    _said: float = 0.0

    def sent(self, kind: object, size: int) -> None:
        self.packets[Direction.SENT, str(kind)] += 1
        self.sizes[Direction.SENT, str(kind)] += size

    def received(self, kind: object) -> None:
        self.packets[Direction.RECEIVED, str(kind)] += 1

    def queued(self, kind: object, size: int) -> None:
        "A packet went into the queue."
        self.queued_since[str(kind)] += size

    def written(self, waited: float, waiting: int, oldest: float | None) -> None:
        """
        A packet left the queue after `waited` seconds, and `waiting`
        are behind it, the first of them queued at `oldest`. A wait past
        `SLOW_QUEUE` is logged, with what was queued since the last line.
        """
        self.longest_wait = max(self.longest_wait, waited)
        self.waiting = waiting
        self.oldest = oldest
        now = time.monotonic()
        if waited < SLOW_QUEUE or now - self._said < SAID_EVERY:
            return
        self._said = now
        most = ", ".join("%s %d bytes" % pair for pair in self.queued_since.most_common(5))
        logger.warning(
            "The link %s %s holds packets: one waited %.1f s, %d wait behind it; queued since the last word: %s.",
            self.side.value,
            self.link,
            waited,
            waiting,
            most or "nothing",
        )
        self.queued_since.clear()
