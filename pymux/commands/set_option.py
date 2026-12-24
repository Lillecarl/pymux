from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, NamedTuple, cast

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from pymux.core.main import Pymux
    from pymux.core.pane import Pane
    from pymux.core.session import OwnOptions, Session
    from pymux.core.window_tree import Window
    from pymux.options.options import Holder


from pymux.commands import CommandException, CommandParser, CommandScope, Target, add_command, add_target
from pymux.commands.common import answer, find_window, option_as_written, session_of_target, the_pane, the_window
from pymux.mirror.forward import to_the_owner
from pymux.options import user_options
from pymux.options.options import FieldOption, Option, Scope, SetOptionError, a_file_speaks

#: Which command sets an option of each scope.
_COMMAND_FOR = {
    Scope.SERVER: "set-option",
    Scope.SESSION: "set-option",
    Scope.WINDOW: "set-window-option",
    Scope.CLIENT: "set-client-option",
}


def _scopes_read_by(scope: Scope) -> tuple[Scope, ...]:
    """
    The tables one command reads a name from.

    `set-option` and `show-options` find a server option by its name,
    with or without `-s`, the way tmux's `options_scope_from_name`
    does, so a tmux configuration's `set -g set-clipboard on` holds.
    """
    if scope is Scope.SESSION:
        return (Scope.SESSION, Scope.SERVER)
    return (scope,)


def find_option(pymux: Pymux, name: str, scope: Scope) -> Option | None:
    "The option `name` of the tables a command of `scope` reads."
    for each in _scopes_read_by(scope):
        option = pymux.option_tables[each].get(name)
        if option is not None:
            return option
    return None


def session_holder(pymux: Pymux, args: argparse.Namespace) -> OwnOptions | Pymux:
    """
    What a session option is written on and read from: the defaults
    on `Pymux` or one session's own values.

    **A configuration file writes the defaults**, `-g` or not. pymux
    makes its first session before the file is read, and a line meant
    for every session must not become that one session's own value.
    Lillecarl/pyterm#758.
    """
    if getattr(args, "g", 0):
        return pymux
    wanted = getattr(args, "target_session", None)
    if wanted is None and a_file_speaks(pymux):
        return pymux
    return session_of_target(pymux, wanted).options


class UserOptionTarget(NamedTuple):
    "What a command names for `@name`: the holder, and the session, window and pane it reads beside."

    holder: user_options.Holder
    session: Session | None = None
    window: Window | None = None
    pane: Pane | None = None


def user_option_target(pymux: Pymux, args: argparse.Namespace, command_scope: Scope, writing: bool) -> UserOptionTarget:
    """
    What `@name` names: tmux's `options_scope_from_flags`.

    `-s` is the server's. `-p` is a pane's own, `-w` or a window command
    a window's, and anything else a session's; `-g` names the windows' or
    the sessions' global instead. `-t` names the pane, the window or the
    session, and without it the caller's.

    A configuration file writes the globals, `-g` or not, as it does for
    every other option, and it has no pane to name. A mirror takes no
    value of its own: `user_options.mirrored` says why.
    """
    if getattr(args, "s", False):
        return UserOptionTarget(Scope.SERVER)
    a_pane = getattr(args, "p", False)
    a_window = command_scope is Scope.WINDOW or getattr(args, "w", False)
    a_file = writing and a_file_speaks(pymux)
    if a_pane and a_file:
        raise CommandException("A configuration file sets the globals, and a pane has none: set -p in a hook")
    if not a_pane and (getattr(args, "g", 0) or a_file):
        return UserOptionTarget(Scope.WINDOW if a_window else Scope.SESSION)
    named = getattr(args, "target_window", None) or getattr(args, "target_session", None)
    if a_pane:
        pane = the_pane(pymux, named)
        place = pymux.place_of_pane_id(pane.pane_id)
        target = UserOptionTarget(pane, place.session if place else None, place.window if place else None, pane)
    elif a_window:
        window = the_window(pymux, named)
        target = UserOptionTarget(window, pymux.session_of_window(window), window)
    else:
        session = session_of_target(pymux, named)
        target = UserOptionTarget(session, session)
    if writing and user_options.mirrored(target.session, target.window, target.pane):
        raise CommandException("A mirror's options are its owner's: set @name there, or the global with -g")
    return target


def _not_here(pymux: Pymux, name: str, scope: Scope) -> str:
    """
    What to say about a name this command does not hold.

    **A name that lives in another scope names the command that takes
    it.** A bare "invalid option" is what a person sees the first time
    they run a configuration file after an option moves -- `full-screen`
    became one terminal's (Lillecarl/pyterm#473) -- and it reads as a
    typo rather than as a line to change.
    """
    for other, table in pymux.option_tables.items():
        if other not in _scopes_read_by(scope) and name in table:
            return "%s is a %s option: use %s" % (name, other, _COMMAND_FOR[other])

    return "Invalid option: %s" % (name,)


def set_option(
    pymux: Pymux,
    args: argparse.Namespace,
    scope: Scope = Scope.SESSION,
    target: Holder | None = None,
) -> Awaitable[None] | None:
    """
    Set an option of the server, a session, a window or a client.

    A session or a window mirrored from another server has its options
    there: the command runs on the owner, and the tree brings what it
    set back here. `-g` sets this server's defaults, which fill what the
    owner left unset. Lillecarl/pyterm#1100.

    -g: for a session option, the default every session reads unless
        it set its own. For a window option, what every new window
        starts with. `set -g` is the most common line in a tmux
        configuration, and `pymux -V` says pymux speaks tmux 3.4.

    -gg: the default, and every session's own value dropped, so the
        default reaches every session. tmux counts no `-g`, so it reads
        this as `-g` and a tmux configuration keeps working.
        Lillecarl/pyterm#758.

    -t: the session whose own value this is, or for a window option the
        window, as in tmux. Without `-t` or `-g`, the caller's session
        or window.

    -s: the option is the server's. A server option's name finds it
        without the flag too, as in tmux; Tab with it offers only
        those.

    -u: put back what the option reads when nobody set it. A session's
        own value goes, so it reads the default again; a window takes
        what a new window starts with; with -g, or on a server or client
        option, pymux's own default comes back. tmux's `-u`, and the only
        way back to a default that changes between versions.
        Lillecarl/pyterm#964. A server value or a default that a person
        set follows the configuration file again from the next upgrade.
        Lillecarl/pyterm#969.

    -a: put the value after what a string option holds, as tmux does,
        so `set -ag status-right ' #H'` adds to the line. Any other
        option takes the value as it is. Lillecarl/pyterm#1031.

    With no value, tmux prints what the option holds, and pymux does
    the same. Without it the command line was write-only: a person
    could change `mouse` and had no way to see what it was.
    Lillecarl/pyterm#294.
    """
    name = args.option
    value = args.value

    if user_options.is_user_option(name):
        _set_user_option(pymux, args, scope, name, value)
        return None

    option = find_option(pymux, name, scope)

    if option is None:
        # A known option is set in its own scope, whichever command
        # names it: `options_scope_from_name` in tmux's options.c, so
        # `setw -g mode-keys vi` holds. A client option is pymux's
        # alone, and its command is still named. Lillecarl/pyterm#1030.
        home = next((each for each, table in pymux.option_tables.items() if name in table), None)
        if home is None and getattr(args, "q", False):
            return None
        if home is None or home is Scope.CLIENT:
            raise CommandException(_not_here(pymux, name, scope))
        scope = home
        option = pymux.option_tables[scope][name]

    if option.scope is Scope.SESSION:
        target = session_holder(pymux, args)
    elif option.scope is Scope.WINDOW and target is None and not getattr(args, "g", 0):
        # tmux's -t names a pane, a window or a session, by the option's scope.
        named = getattr(args, "target_window", None) or getattr(args, "target_session", None)
        if named is not None:
            target = find_window(pymux, named)
            if target is None:
                raise CommandException("can't find window: %s" % (named,))

    read_as = {"target_session": Target.WINDOW} if option.scope is Scope.WINDOW else None
    if _held_by_an_owner(pymux, option, args, target) and (there := to_the_owner(pymux, args, read_as)) is not None:
        return there

    if args.unset:
        if value is not None:
            raise CommandException("-u takes no value: it puts back the one %s had before it was set" % (name,))
        try:
            option.unset(pymux, target, default=bool(getattr(args, "g", 0)))
        except SetOptionError as e:
            raise CommandException(e.message)
        _drop_every_own_value(pymux, option, args)
        return None

    if value is None:
        answer(pymux, "%s %s" % (name, option_as_written(pymux, option, args, target)))
        return None

    try:
        if getattr(args, "a", False):
            value = _appended(pymux, option, args, target, value)
        # `-g` says what every new window starts with, and changes
        # no window that is open, which is what it means in tmux.
        # It is the only way a configuration file can set a window
        # option, because that file is read before there is a
        # window. Lillecarl/pyterm#201.
        if scope is Scope.WINDOW and args.g:
            option.set_default(pymux, value)
        else:
            option.set_value(pymux, value, target)
            _drop_every_own_value(pymux, option, args)
    except SetOptionError as e:
        raise CommandException(e.message)
    return None


def _held_by_an_owner(pymux: Pymux, option: Option, args: argparse.Namespace, target: Holder | None) -> bool:
    "Whether the value this sets is a mirrored session's or window's own, which its owner holds."
    if option.scope is Scope.SESSION:
        session = next((each for each in pymux.sessions if each.options is target), None)
    elif option.scope is Scope.WINDOW and not getattr(args, "g", 0):
        try:
            window = option.held_by(pymux, target)
        except SetOptionError:
            # No window yet: the set below says so.
            return False
        session = pymux.session_of_window(cast("Window", window))
    else:
        return False
    return session is not None and session.remote is not None


def _set_user_option(
    pymux: Pymux, args: argparse.Namespace, command_scope: Scope, name: str, value: str | None
) -> None:
    """
    `@name`: a string pymux keeps and gives no meaning, as tmux does.
    `-a` on one that is not set sets it. Lillecarl/pyterm#1032,
    Lillecarl/pyterm#1038.
    """
    if command_scope is Scope.CLIENT:
        raise CommandException("A user option belongs to the server, a session, a window or a pane: use set-option")
    holder = user_option_target(pymux, args, command_scope, writing=value is not None or args.unset).holder
    values = user_options.values_of(pymux, holder)
    if args.unset:
        values.pop(name, None)
    elif value is None:
        if name not in values:
            raise CommandException("Invalid option: %s" % (name,))
        answer(pymux, "%s %s" % (name, values[name]))
        return
    else:
        values[name] = values.get(name, "") + value if getattr(args, "a", False) else value
    user_options.mark(pymux, holder, name)
    pymux.invalidate()


def _appended(pymux: Pymux, option: Option, args: argparse.Namespace, target: Holder | None, value: str) -> str:
    """
    `-a`: what a string option holds, with `value` after it.

    tmux's `options_set_string`: an option that is not a string takes
    `value` as it is. tmux puts a separator between the two only for an
    option whose `options-table.c` entry names one, and pymux has none
    of those.
    Lillecarl/pyterm#1031.
    """
    if not isinstance(option, FieldOption) or type(option.declared.default) is not str:
        return value
    if option.scope is Scope.WINDOW and args.g:
        old = pymux.window_defaults.get(option.declared.attribute, option.declared.default)
    else:
        old = option.read(option.held_by(pymux, target))
    return "%s%s" % (old or "", value)


def _drop_every_own_value(pymux: Pymux, option: Option, args: argparse.Namespace) -> None:
    "`-gg`: the default reaches every session, so none keeps its own."
    if option.scope is Scope.SESSION and getattr(args, "g", 0) > 1 and option.attribute_name is not None:
        for session in pymux.sessions:
            session.options.forget(option.attribute_name)


def add_unset_argument(parser: argparse.ArgumentParser) -> None:
    "The `-u` every command that sets an option takes."
    parser.add_argument(
        "-u",
        dest="unset",
        action="store_true",
        help="Put back what it reads when nobody set it; with -g, pymux's own default.",
    )


def add_append_argument(parser: argparse.ArgumentParser) -> None:
    "The `-a` every command that sets an option takes."
    parser.add_argument(
        "-a",
        dest="a",
        action="store_true",
        help="Append to what a string option holds; any other option takes the value as it is.",
    )


def register(subparsers: argparse._SubParsersAction[CommandParser]):
    parser = add_command(subparsers, set_option, scope=CommandScope.SERVER)
    parser.add_argument(
        "-g",
        dest="g",
        action="count",
        default=0,
        help="The default every session reads; -gg also drops each session's own value.",
    )
    add_unset_argument(parser)
    add_append_argument(parser)
    parser.add_argument("-s", dest="s", action="store_true", help="A server option.")
    parser.add_argument(
        "-w", dest="w", action="store_true", help="A window option, as in tmux; the option's name says that too."
    )
    parser.add_argument("-p", dest="p", action="store_true", help="A pane's own value of a user option, @name.")
    parser.add_argument("-q", dest="q", action="store_true", help="No error for an option pymux does not have.")
    add_target(parser, "-t", kind=Target.SESSION, dest="target_session", help="The session whose own value this is.")
    parser.add_argument("option", metavar="<option>")
    parser.add_argument("value", metavar="<value>", nargs="?")
