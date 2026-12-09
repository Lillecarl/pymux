"""
`swap-window`: the active window and the window a target names trade
indexes, and the window swapped into the active place takes the focus
unless `-d` keeps it. tmux's move-window refuses an occupied index,
which is every index a chooser can name; the swap is what its tree
template does. Lillecarl/pyterm#298.
"""

from __future__ import annotations

from prompt_toolkit.application.current import set_app
from run_commands import run_as
from session import create_session


async def test_windows_trade_indexes_and_destination_takes_focus():
    async with create_session() as (pymux, state):
        with set_app(state.app):
            await run_as(pymux, state, "new-window")  # index 3, and it is active

            first, second, third = pymux.arrangement.windows

            await run_as(pymux, state, "swap-window -t :1")

            assert third.index == 1
            assert first.index == 3
            # The window swapped into the active one's place takes
            # the focus.
            assert pymux.arrangement.get_active_window() is first


async def test_d_keeps_active_window_active():
    async with create_session() as (pymux, state):
        with set_app(state.app):
            await run_as(pymux, state, "new-window")

            third = pymux.arrangement.windows[2]

            await run_as(pymux, state, "swap-window -t :1 -d")

            assert third.index == 1
            assert pymux.arrangement.get_active_window() is third


async def test_relative_target_counts_from_active_window():
    async with create_session() as (pymux, state):
        with set_app(state.app):
            await run_as(pymux, state, "new-window")  # index 3, and it is active

            second = pymux.arrangement.windows[1]
            third = pymux.arrangement.windows[2]

            # The spell of the M-J and M-K of a tmux config.
            await run_as(pymux, state, "swap-window -t -1")

            assert third.index == 2
            assert second.index == 3
            assert pymux.arrangement.get_active_window() is second


async def test_a_relative_target_steps_over_a_gap_in_the_indexes():
    "tmux's `+1` is the next window, not the next index."
    async with create_session() as (pymux, state):
        with set_app(state.app):
            await run_as(pymux, state, "new-window")
            first, second, third = pymux.arrangement.windows
            await run_as(pymux, state, "kill-window -t @%d" % (second.window_id,))

            await run_as(pymux, state, "swap-window -d -s @%d -t +1" % (first.window_id,))

            assert pymux.arrangement.windows == [third, first]


async def test_s_names_the_window_to_swap():
    async with create_session() as (pymux, state):
        with set_app(state.app):
            await run_as(pymux, state, "new-window")  # index 3, and it is active
            first, second, third = pymux.arrangement.windows

            await run_as(pymux, state, "swap-window -d -s @%d -t @%d" % (first.window_id, second.window_id))

            assert pymux.arrangement.windows == [second, first, third]
            assert pymux.arrangement.get_active_window() is third


async def test_swap_with_itself_does_nothing():
    async with create_session() as (pymux, state):
        with set_app(state.app):
            await run_as(pymux, state, "new-window")

            windows = list(pymux.arrangement.windows)

            await run_as(pymux, state, "swap-window -t :3")

            assert pymux.arrangement.windows == windows
