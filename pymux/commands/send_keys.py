from __future__ import annotations

import argparse
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pymux.core.main import Pymux
    from pymux.core.pane import Pane


from prompt_toolkit.application.current import set_app
from pyte.page import RowMark

from pymux.answer import current_answer
from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import refuse_without_a_waiter, send_key, terminal_of, the_pane
from pymux.commands.wait_pane import add_condition_arguments, armed, asks_for_a_wait
from pymux.keys.key_spelling import event_however_it_is_written
from pymux.keys.mouse_keys import the_mouse

#: The copy mode commands `send-keys -X` runs, by tmux's names, and
#: whether each goes down. `-o` after one jumps to where a command's
#: output starts instead of to a prompt. Lillecarl/pyterm#502.
PROMPT_JUMPS = {"previous-prompt": False, "next-prompt": True}


def _copy_mode_command(pymux: Pymux, args: argparse.Namespace) -> None:
    """
    Run a copy mode command, in the copy mode of the client that asked.

    **Over the socket that is the client a person used last**, which is
    `copy-mode`'s answer too: copy mode is a client's own.
    """
    if not args.keys:
        raise CommandException("send-keys -X needs a command")
    name, *flags = args.keys
    down = PROMPT_JUMPS.get(name)
    if down is None:
        raise CommandException("unknown command: %s" % name)
    if flags not in ([], ["-o"]):
        raise CommandException("%s takes -o and nothing else" % name)

    pane = the_pane(pymux, args.target_pane)
    answer = current_answer.get()
    if answer is not None and answer.forwarded:
        # The person sits at a peer, whose copy mode runs here.
        copy = pymux.peer_copy_of(pane)
        if copy is None:
            raise CommandException("not in a mode")
        app = copy.app
    else:
        client = pymux.the_client_to_tell()
        if client is None:
            raise CommandException("no client in copy mode")
        app = client.app
    with set_app(app):
        view = terminal_of(pane).copy_view
        if view is None:
            raise CommandException("not in a mode")
        view.jump_to_mark(RowMark.OUTPUT if flags else RowMark.PROMPT, down)
    app.invalidate()


def send_keys(pymux: Pymux, args: argparse.Namespace) -> Coroutine[Any, Any, None] | None:
    """
    Send keys to a pane, as key names or as text.

    **The keys are optional, because `-R` needs none.** `send-keys -R`
    puts a pane back when a program has left it in a state a person
    cannot type out of, and asking for a key as well means sending one
    to a terminal that is being reset. tmux takes it on its own.
    Lillecarl/pyterm#120.

    **`--wait-*` arms a `wait-pane` before the keys go out**, and the
    command answers when it holds. One round trip, and output that comes
    back faster than a second one could ask is not lost.
    Lillecarl/pyterm#390.
    """
    if args.X:
        _copy_mode_command(pymux, args)
        return None

    if args.M:
        # The mouse event a binding runs for goes where it would have
        # gone with no binding on its key. Lillecarl/pyterm#1034.
        at = the_mouse()
        if at is None or at.replay is None:
            raise CommandException("no mouse target")
        at.replay()
        return None

    pane = the_pane(pymux, args.target_pane)
    if not asks_for_a_wait(args):
        _send(pane, args)
        return None
    waiting = armed(pymux, refuse_without_a_waiter(pymux, "wait"), pane, args)
    try:
        _send(pane, args)
    except BaseException:
        waiting.close()
        raise
    return waiting


def _send(pane: Pane, args: argparse.Namespace) -> None:
    terminal = terminal_of(pane)

    if args.R:
        # Reset the terminal of this pane. (Like `reset`.)
        #
        # `screen.reset()` makes a new page, so the cells go with it.
        # There was a call to `pt_screen.reset()` before this one, and
        # prompt_toolkit's `Screen` has no such method, so `send-keys
        # -R` raised `AttributeError` and reset nothing.
        # Lillecarl/pyterm#120.
        terminal.screen.reset()

    keys = args.keys

    if args.l:
        # Send keys literally. (Don't interpret key names like 'Enter'.)
        terminal.process.write_input(" ".join(keys))
        return

    for key in keys:
        # Read the name into a key, in either spelling.
        try:
            event = event_however_it_is_written(key)
        except ValueError:
            # Not a known key name. Like tmux, send this argument as
            # literal text.
            terminal.process.write_input(key)
            continue

        send_key(pane, event, key)


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, send_keys, scope=CommandScope.VIEW)
    add_target(parser, "-t", kind=Target.PANE, dest="target_pane", help="The pane to send to.")
    parser.add_argument("-l", dest="l", action="store_true", help="Send the keys as text, not key names.")
    parser.add_argument("-R", dest="R", action="store_true", help="Reset the terminal of the pane first.")
    parser.add_argument(
        "-M", dest="M", action="store_true", help="In a mouse key's binding: hand the event on, as with no binding."
    )
    parser.add_argument(
        "-X",
        dest="X",
        action="store_true",
        help="Run a copy mode command: %s, each with -o for output." % ", ".join(PROMPT_JUMPS),
    )
    add_condition_arguments(parser, "wait-", required=False)
    parser.add_argument("keys", nargs=argparse.REMAINDER, metavar="<keys>")
