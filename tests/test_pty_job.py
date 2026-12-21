"""
`run-job --pty`: a job on a terminal instead of pipes.

The rules this judges: `--pty` runs the command with a terminal on
every stream, so `test -t` passes where a piped job fails; the
waiting and the reading stay the same -- `run-job -w` answers with the
output, `wait-job` holds and reports, `show-job` reads it -- with
the whole terminal output in the stdout tail and nothing in stderr;
and `list-jobs` names which jobs hold a terminal. Lillecarl/pyterm#558.
"""

from __future__ import annotations

import argparse
import os
import threading

import anyio
import pytest
from fairclock import anyio as fair_anyio
from prompt_toolkit.application.current import set_app
from session import create_session

from pymux.answer import Answer
from pymux.commands import CommandException, handle_command
from pymux.commands.run_job import run_job
from pymux.query import ask


@pytest.fixture
async def session():
    "A server and its client."
    async with create_session() as (pymux, state):
        yield pymux, state


async def _run_answering(pymux, state, command) -> list:
    "Run a command a client waits for, and read what it answered."
    pymux.answer = Answer()
    try:
        with set_app(state.app):
            answer = handle_command(pymux, command)
            if answer is not None:
                await answer
            return list(pymux.answer.output)
    finally:
        pymux.answer = None


async def test_a_pty_job_holds_a_terminal_on_every_stream(session):
    pymux, state = session
    # `-w` refuses without a waiter, so this answers.
    await _run_answering(pymux, state, "run-job --pty -w 'test -t 0 && test -t 1 && test -t 2'")
    job = pymux.jobs.get(1)
    assert job is not None and job.pty and job.is_done and job.returncode == 0


async def test_a_piped_job_holds_no_terminal(session):
    pymux, state = session
    pymux.answer = Answer()
    try:
        with set_app(state.app):
            args = argparse.Namespace(
                w=True,
                directory=None,
                env=[],
                tags=[],
                session=None,
                pty=False,
                timeout=None,
                tail=10,
                shell_command=["test -t 1"],
            )
            with pytest.raises(CommandException, match="exited 1"):
                await run_job(pymux, args)
    finally:
        pymux.answer = None
    job = pymux.jobs.get(1)
    assert job is not None and not job.pty and job.is_done and job.returncode == 1


async def test_a_pty_job_collects_into_stdout_with_stderr_empty(session):
    pymux, state = session
    said = await _run_answering(pymux, state, "run-job --pty -w 'echo out; echo err >&2'")
    assert any("out" in line for line in said)
    assert any("err" in line for line in said)

    job = pymux.jobs.get(1)
    assert job is not None and job.is_done and job.returncode == 0
    assert b"err" in job.kept("stdout")
    assert job.kept("stderr") == b""
    assert b"\r" not in job.kept("stdout")


async def test_a_pty_job_in_a_directory_that_is_gone_never_starts(session):
    "The child would start where the server is, so it is refused first."
    pymux, state = session
    pymux.answer = Answer()
    try:
        with set_app(state.app):
            args = argparse.Namespace(
                w=True,
                directory="/no-such-directory",
                env=[],
                tags=[],
                session=None,
                pty=True,
                timeout=None,
                tail=10,
                shell_command=["true"],
            )
            with pytest.raises(CommandException, match="job 1 never started"):
                await run_job(pymux, args)
    finally:
        pymux.answer = None
    job = pymux.jobs.get(1)
    assert job is not None and job.is_done and "No such file" in (job.error or "")


async def test_wait_and_show_read_a_pty_job_the_same_way(session):
    pymux, state = session
    said = await _run_answering(pymux, state, "run-job --pty --tag term 'echo waited-for'")
    assert said and said[0].strip() == "1"

    said = await _run_answering(pymux, state, "wait-job --tag term")
    assert any("waited-for" in line for line in said)

    said = await _run_answering(pymux, state, "show-job --tag term")
    assert any("waited-for" in line for line in said)


async def test_list_jobs_names_the_terminal(session):
    pymux, state = session
    await _run_answering(pymux, state, "run-job --pty -w true")
    await _run_answering(pymux, state, "run-job -w true")
    said = await _run_answering(pymux, state, "list-jobs")
    assert len([line for line in said if " pty " in line]) == 1


async def test_kill_ends_a_pty_job(session):
    pymux, state = session
    said = await _run_answering(pymux, state, "run-job --pty sleep 30")
    assert said and said[0].strip() == "1"

    job = pymux.jobs.get(1)
    assert job is not None and job.pty and not job.is_done
    pymux.jobs.kill(job)
    with fair_anyio.fail_after(5):
        await pymux.jobs.wait(job)
    assert job.is_done


@pytest.mark.parametrize("pty", [True, False], ids=["on a terminal", "on pipes"])
async def test_a_running_job_ends_with_its_server(pty):
    "The scope's end kills it, and does not wait for it to end on its own. Lillecarl/pyterm#738."
    with fair_anyio.fail_after(10):
        async with create_session() as (pymux, _state):
            job = pymux.jobs.submit("exec sleep 60", None, [], None, pty)
            pymux.tasks.start_soon(pymux.jobs.supervise, job)
            while job.pid is None:
                await anyio.sleep(0.01)
    assert job.is_done and job.error == "stopped with the server"

    # Reaped, not a zombie of the server: `kill` finds a zombie too.
    # Lillecarl/pyterm#1091.
    for reaper in threading.enumerate():
        if reaper.name == "reap %d" % job.pid:
            reaper.join(10)
    with pytest.raises(ProcessLookupError):
        os.kill(job.pid, 0)


async def test_a_question_reads_a_job_on_a_terminal():
    async with create_session() as (pymux, _state):
        job = pymux.jobs.submit("true", None, [], None, True)
        assert job.pty
        answer = await ask(pymux, "SELECT pty FROM jobs WHERE id = :id", {"id": job.job_id}, 0, 0)
        assert answer.rows == [(1,)]
