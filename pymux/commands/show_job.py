from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import answer
from pymux.jobs.job import Job, decode
from pymux.jobs.table import find_job


def show_job(pymux: Pymux, args: argparse.Namespace):
    """
    Show what a job said.

    The tail of one stream, decoded, with a note saying how much fell
    off past the cap. It reads a job that still runs as well as one
    that ended: the pumps fill the tail from the start, so this is
    how an agent tails a long job between polls of `list-jobs`.
    `--tag` names the newest job carrying every tag instead of an id.
    """
    job = find_job(pymux, args.job, args.tags, args.session)
    answer(pymux, _stream(job, "stderr" if args.e else "stdout"))


def _stream(job: Job, stream: str) -> str:
    text = decode(job.kept(stream))
    if job.dropped(stream):
        text += "%s(%s dropped %d bytes past the cap)" % (
            "\n" if text else "",
            stream,
            job.dropped(stream),
        )
    return text or "(no output)"


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, show_job, scope=CommandScope.SERVER, name="show-job", read_only=True)
    parser.add_argument(
        "-e",
        dest="e",
        action="store_true",
        help="Show stderr. Stdout otherwise.",
    )
    add_target(parser, "job", kind=Target.JOB, type=int, nargs="?", help="The id `run-job` answered with.")
    parser.add_argument(
        "--tag",
        "-T",
        dest="tags",
        action="append",
        default=[],
        metavar="<key[=value]>",
        help="Show the newest job carrying every tag, instead of an id.",
    )
    parser.add_argument(
        "--session",
        metavar="<id>",
        default=None,
        help="Scope to this session only. Without it the caller's session sorts first and the rest is fallback.",
    )
