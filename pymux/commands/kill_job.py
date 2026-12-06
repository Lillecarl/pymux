from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import answer
from pymux.jobs.table import find_job


def kill_job(pymux: Pymux, args: argparse.Namespace):
    """
    End a running job.

    Sends SIGTERM; a program that ignores it keeps running, and that
    is what `show-job` then says. There is no escalation on purpose:
    ending is one signal, and `wait-job` after it reports the exit
    the program chose. `--tag` names the newest job carrying every
    tag instead of an id. A job that already ended says so instead.
    """
    job = find_job(pymux, args.job, args.tags, args.session)
    if not pymux.jobs.kill(job):
        raise CommandException("job %d already done (exit %s)" % (job.job_id, job.returncode))
    answer(pymux, "job %d stopping" % job.job_id)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, kill_job, scope=CommandScope.SERVER, name="kill-job")
    add_target(parser, "job", kind=Target.JOB, type=int, nargs="?", help="The id `run-job` answered with.")
    parser.add_argument(
        "--tag",
        "-T",
        dest="tags",
        action="append",
        default=[],
        metavar="<key[=value]>",
        help="End the newest job carrying every tag, instead of an id.",
    )
    parser.add_argument(
        "--session",
        metavar="<id>",
        default=None,
        help="Scope to this session only. Without it the caller's session sorts first and the rest is fallback.",
    )
