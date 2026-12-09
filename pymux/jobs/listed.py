"""
A job as a list shows it, on this server or on a server it links to.

A list on a peer shows the jobs of every server it links to beside its
own, and each row names its server: a job belongs to a server, not to a
session, so nothing else brings it here. The rows come from the query
layer's tables on each side. Lillecarl/pyterm#1099, Lillecarl/pyterm#1100.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..mirror.rows import Unanswered, from_every_linked, rows_there, server_label
from ..query import JobTagView, JobView
from .job import describe

if TYPE_CHECKING:
    from ..core.main import Pymux
    from ..mirror.peer import Peer
    from ..tags import Tags

__all__ = [
    "ListedJob",
    "listed_here",
    "listed_line",
    "listed_there",
    "newest_first",
    "unanswered_line",
]


@dataclass(frozen=True, slots=True)
class ListedJob:
    #: `''` for this server, or the address of a linked one.
    server: str
    #: What a person reads as the name of the server; `''` for this one.
    label: str
    id: int
    command: str
    status: str
    returncode: int | None
    error: str | None
    started: float
    finished: float | None
    pty: bool
    tags: Tags

    @property
    def job_id(self) -> int:
        return self.id

    @property
    def is_done(self) -> bool:
        return self.status == "done"

    def age(self) -> float:
        "How long the job ran, or has run, by the clock of the server that runs it."
        return (self.finished or time.time()) - self.started


def _listed(view: JobView, label: str, tags: Tags) -> ListedJob:
    return ListedJob(
        view.server,
        label,
        view.id,
        view.command,
        view.status,
        view.returncode,
        view.error,
        view.started,
        view.finished,
        bool(view.pty),
        tags,
    )


def listed_here(pymux: Pymux) -> list[ListedJob]:
    "This server's jobs, read as they are now."
    return [
        ListedJob(
            "",
            "",
            job.job_id,
            job.command,
            job.status,
            job.returncode,
            job.error,
            job.started,
            job.finished,
            bool(job.pty),
            dict(job.tags),
        )
        for job in pymux.jobs.listing()
    ]


async def _listed_by(peer: Peer) -> list[ListedJob]:
    views = await rows_there(peer, "jobs", JobView)
    tags: dict[int, Tags] = {}
    for tag in await rows_there(peer, "job_tags", JobTagView):
        tags.setdefault(tag.job_id, {})[tag.key] = tag.value
    label = server_label(peer)
    return [_listed(view, label, tags.get(view.id, {})) for view in views]


async def listed_there(pymux: Pymux) -> tuple[list[ListedJob], list[Unanswered]]:
    "The jobs of every linked server, and the servers that did not answer."
    return await from_every_linked(pymux.peers.by_address.values(), _listed_by)


def newest_first(rows: list[ListedJob]) -> list[ListedJob]:
    return sorted(rows, key=lambda row: (row.started, row.id), reverse=True)


def listed_line(job: ListedJob) -> str:
    "`list-jobs`'s line of a job, after the server's name when it is another's."
    return "%s: %s" % (job.label, describe(job)) if job.server else describe(job)


def unanswered_line(unanswered: Unanswered) -> str:
    return "%s: %s" % unanswered
