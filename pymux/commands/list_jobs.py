from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, add_command
from pymux.commands.common import add_tag_filter, answer
from pymux.jobs.job import describe
from pymux.jobs.listed import listed_line, listed_there, unanswered_line
from pymux.tags import carries, parse_tag


def list_jobs(pymux: Pymux, args: argparse.Namespace) -> Awaitable[None] | None:
    """
    List the jobs of this server and of every server it links to.

    One line each: the caller's session first when a packet said who
    called, oldest first within and otherwise. A person watches the
    table fill; an agent polls for the line that says its job ended,
    and its own jobs are the first lines it reads. `--tag` keeps the
    jobs carrying every tag it names. The jobs of a linked server come
    after, each line after the server's name, and a server that does
    not answer says why on a line of its own. Lillecarl/pyterm#1100.
    """
    caller = pymux.caller
    hint = caller.session_id if caller is not None else None
    wanted = [parse_tag(word) for word in args.tags]
    jobs = sorted(
        (job for job in pymux.jobs.listing() if carries(job.tags, wanted)),
        key=lambda job: (hint is not None and job.session != hint, job.job_id),
    )
    lines = [describe(job) for job in jobs]
    if not pymux.peers.by_address:
        answer(pymux, "\n".join(lines) if lines else "(no jobs)")
        return None

    async def with_linked() -> None:
        there, unanswered = await listed_there(pymux)
        rows = sorted((row for row in there if carries(row.tags, wanted)), key=lambda row: (row.label, row.id))
        lines.extend(listed_line(row) for row in rows)
        lines.extend(unanswered_line(server) for server in unanswered)
        answer(pymux, "\n".join(lines) if lines else "(no jobs)")

    return with_linked()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, list_jobs, scope=CommandScope.SERVER, name="list-jobs", read_only=True)
    add_tag_filter(parser, "jobs")
