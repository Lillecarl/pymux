"""
A terminal's focus report can reach the server before the attach made the
client's state: the server reads a client's replies as they come, and the
attach builds the state when it gets to it. The state takes the report.
Dropped, the client counted as looking, and a pane's notification was kept
back as seen: the fence the vterm check waits on never came.
"""

from __future__ import annotations

import io

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from session import Client

from pymux.connection.replies import TerminalReplies
from pymux.core.main import Pymux


async def test_a_terminal_that_looked_away_before_the_attach_has_no_focus():
    pymux = Pymux()
    pymux.options.test_mode = True
    async with pymux.running():
        client = Client()
        client.state = None
        client.replies = TerminalReplies(client)
        client.replies._focus_changed(False)

        output = Vt100_Output(stdout=io.StringIO(), get_size=lambda: Size(rows=24, columns=80))
        with create_pipe_input() as pipe:
            state = pymux.add_client(output=output, input=pipe, color_depth=ColorDepth.DEPTH_8_BIT, client=client)

        assert not state.terminal_focused
