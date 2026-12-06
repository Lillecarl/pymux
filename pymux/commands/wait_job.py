from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import is_agent, refuse_without_a_waiter
from pymux.commands.run_job import report_outcome
from pymux.jobs.table import find_job


def wait_job(pymux: Pymux, args: argparse.Namespace):
    """
    Wait for a job to end, and answer with what it said.

    `run-job 'sleep 30'` says `1` and goes on; `wait-job 1` holds until
    the sleep ends and answers with the output, then fails when the
    exit is nonzero, the way `run-job -w` does. `--tag` names the newest
    job carrying every tag instead of an id. A job the table forgot
    says so instead of waiting forever.
    """
    refuse_without_a_waiter(pymux, "wait")
    if is_agent(pymux):
        raise CommandException("wait-job waits without bound, which an agent refuses: tail --timeout 90 instead.")
    job = find_job(pymux, args.job, args.tags, args.session)

    async def until_it_ends() -> None:
        await pymux.jobs.wait(job)
        report_outcome(pymux, job)

    return until_it_ends()


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, wait_job, scope=CommandScope.SERVER, name="wait-job")
    add_target(parser, "job", kind=Target.JOB, type=int, nargs="?", help="The id `run-job` answered with.")
    parser.add_argument(
        "--tag",
        "-T",
        dest="tags",
        action="append",
        default=[],
        metavar="<key[=value]>",
        help="Wait for the newest job carrying every tag, instead of an id.",
    )
    parser.add_argument(
        "--session",
        metavar="<id>",
        default=None,
        help="Scope to this session only. Without it the caller's session sorts first and the rest is fallback.",
    )
