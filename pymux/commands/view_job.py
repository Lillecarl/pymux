from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pymux.core.main import Pymux
    from pymux.core.pane import Pane
    from pymux.jobs.job import Job


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import the_pane
from pymux.enums import Woke
from pymux.jobs.feed import JobFeed
from pymux.jobs.table import find_job


def view_job(pymux: Pymux, args: argparse.Namespace):
    """
    Replace a pane with a viewer for a job.

    The pane keeps its place and its size; its screen shows the tail
    of the job and follows the rest as it arrives, read-only, until
    the job ends and the pane says how. Closing the pane never touches
    the job, which runs on until it ends on its own. -t targets;
    without it the active pane. -k kills a program that still runs;
    without it a pane whose program is alive refuses, the same rule
    `respawn-pane` holds. `--tag` names the newest job carrying
    every tag instead of an id.
    """
    job = find_job(pymux, args.job, args.tags, args.session)

    pane = the_pane(pymux, args.target_pane)

    return _replace(pymux, pane, job, args)


async def _replace(pymux: Pymux, pane: Pane, job: Job, args: argparse.Namespace) -> None:

    if pymux._window_holding(pane) is None:
        raise CommandException(
            "Can't view in a pane whose window is gone: a pane that ends leaves the tree, unless remain-on-exit holds it."
        )

    if not pane.process.is_terminated and not args.k:
        raise CommandException("Pane is busy: -k kills a program that runs.")

    pymux.panes.hang_up(pane)
    new_pane = await pymux.panes.create_pane(program=JobFeed.viewing(job))
    pymux.arrangement.replace_pane(pane, new_pane)
    pymux.invalidate(Woke.PANE_WAS_RESPAWNED)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, view_job, scope=CommandScope.VIEW, name="view-job")
    parser.add_argument("-k", dest="k", action="store_true", help="Kill a program that still runs.")
    add_target(parser, "-t", kind=Target.PANE, dest="target_pane", help="The pane to replace.")
    add_target(parser, "job", kind=Target.JOB, type=int, nargs="?", help="The id `run-job` answered with.")
    parser.add_argument(
        "--tag",
        "-T",
        dest="tags",
        action="append",
        default=[],
        metavar="<key[=value]>",
        help="View the newest job carrying every tag, instead of an id.",
    )
    parser.add_argument(
        "--session",
        metavar="<id>",
        default=None,
        help="Scope to this session only. Without it the caller's session sorts first and the rest is fallback.",
    )
