"""
The options of the server process, each declared once: one value for
every session. `pymux/options/option_fields.py` says what the declaration gives.
Lillecarl/pyterm#759.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyte.environment import terminal_name
from pyte.keep import Keep
from pyte.modes import PrivateMode
from pyte.sequences.csi import reset_mode, set_mode

from .. import introspect, log
from ..enums import (
    AudioServerMode,
    Clipboard,
    ExtendedKeys,
    ExtendedKeysFormat,
    ForwardMode,
    PolkitAudience,
    PolkitUnattended,
    RenderMode,
    WaylandPortal,
)
from ..log import logger
from .option_fields import Options, option, options

if TYPE_CHECKING:
    from ..core.main import Pymux

__all__ = ["ServerOptions"]


def _log_level(value: str) -> str:
    if value not in log.LEVELS:
        raise ValueError("Expecting one of: %s." % ", ".join(sorted(log.LEVELS)))
    return value


def _to_the_logger(pymux: Pymux) -> None:
    log.set_level(pymux.options.log_level)


def _say_the_level(pymux: Pymux, owner: object) -> None:
    logger.info("The log level is %s from now on.", pymux.options.log_level)


def _to_the_kernel(pymux: Pymux) -> None:
    # The kernel may refuse; the option then says what it took.
    wanted = pymux.options.allow_remote_debugging
    pymux.options.hold("allow_remote_debugging", introspect.let_debugger_attach(wanted))


def _wayland_changed(pymux: Pymux, owner: object) -> None:
    pymux.wayland.option_changed()


def _portal_changed(pymux: Pymux, owner: object) -> None:
    pymux.portal.option_changed()


def _polkit_changed(pymux: Pymux, owner: object) -> None:
    pymux.polkit.option_changed()


def _audio_changed(pymux: Pymux, owner: object) -> None:
    pymux.audio.option_changed()


def _keyboard_changed(pymux: Pymux, owner: object) -> None:
    # Every client hears what its terminal should send now.
    pymux.terminals.sync_keyboard()


def _escape_time_changed(pymux: Pymux, owner: object) -> None:
    for client_state in pymux.clients:
        client_state.app.ttimeoutlen = pymux.options.escape_time / 1000


def _focus_events_changed(pymux: Pymux, owner: object) -> None:
    # Off, every terminal counts as focused, as it does for a terminal
    # that never reports.
    on = pymux.options.focus_events
    for client_state in pymux.clients:
        output = client_state.app.output
        output.write_raw(set_mode(PrivateMode.FOCUS_EVENTS) if on else reset_mode(PrivateMode.FOCUS_EVENTS))
        output.flush()
        if not on:
            client_state.terminal_focused = True
    pymux.focus.sync_panes()


def _render_mode_changed(pymux: Pymux, owner: object) -> None:
    pymux.waking.apply_render_mode()


@options
class ServerOptions(Options):
    allow_remote_debugging: bool = option(
        False,
        doc=(
            "Whether another process of this user may attach a debugger to this server: "
            "`python -m pdb -p <pid>`, or py-spy. It lets anything they run read every pane's "
            "scrollback, so it stays off until asked. `pymux/introspect.py` answers most questions without it."
        ),
        on_write=_to_the_kernel,
        keep=Keep.REBUILT,
    )
    log_level: str = option(
        log.LogLevel.INFO.value,
        doc="How much this server writes to its log, changed while it runs. `--log-level` says it before it starts.",
        choices=sorted(log.LEVELS),
        parse=_log_level,
        on_set=_say_the_level,
        on_write=_to_the_logger,
        keep=Keep.REBUILT,
    )
    set_clipboard: Clipboard = option(
        Clipboard.EXTERNAL,
        doc=(
            "Who may write the clipboard of the person at the keyboard. "
            '"external" is tmux\'s default: a copy the person makes goes out, and a program in a '
            "pane is refused. Lillecarl/pyterm#380."
        ),
    )
    wayland_server: bool = option(
        True,
        doc=(
            "Hold a Wayland compositor for the panes whose session has no display, so wl-copy and "
            "wl-paste work there. Needs the `wayland` extra; without it this does nothing. A pane "
            "that runs already keeps its environment. Lillecarl/pyterm#385."
        ),
        on_set=_wayland_changed,
    )
    wayland_portal: WaylandPortal = option(
        WaylandPortal.HOST,
        doc=(
            "Where programs in window panes learn whether the theme is light or dark, from a desktop "
            "portal pymux serves. `WaylandPortal` says what each means. Needs the `wayland` extra. "
            "Lillecarl/pyterm#814."
        ),
        on_set=_portal_changed,
    )
    audio_server: AudioServerMode = option(
        AudioServerMode.AUTO,
        doc=(
            "Whose PipeWire holds the speaker and microphone that panes play into and record from. "
            "`AudioServerMode` says what each means. Only new panes see it. Lillecarl/pyterm#659."
        ),
        on_set=_audio_changed,
    )
    forward_mode: ForwardMode = option(
        ForwardMode.ON,
        doc="What happens to a request to forward a port. `ForwardMode` says.",
    )
    forward_offers: bool = option(
        False,
        doc=(
            "Offer to forward a port when a program in a pane starts listening on one, to a client that "
            "reached this server over SSH. Each port is offered once a pane; a yes runs `forward-port`. "
            "It reads every pane's sockets every two seconds while it is on. Lillecarl/pyterm#440."
        ),
    )
    polkit_agent: bool = option(
        True,
        doc=(
            "Be the polkit authentication agent of the logind session polkit puts this server in, so a "
            "program in any pane, job or window pane that needs a password for a privileged action asks "
            "for it in a box. That is the user's display session for a server in no session of its own. "
            "polkitd refuses a session that has an agent already, such as a desktop's. While it serves, it also takes over the prompt "
            "systemctl, run0 and pkexec write into a pane; `polkit-unattended` says when it steps aside. "
            "Linux only, with the `wayland` extra. `pymux/polkit/agent.py` says the rest. Lillecarl/pyterm#1093."
        ),
        on_set=_polkit_changed,
    )
    polkit_audience: PolkitAudience = option(
        PolkitAudience.PANE,
        doc="Which clients show a polkit request. `PolkitAudience` says what each means.",
    )
    polkit_unattended: PolkitUnattended = option(
        PolkitUnattended.STEP_ASIDE,
        doc="What the polkit agent does while no client that may answer is attached. `PolkitUnattended` says.",
        on_set=_polkit_changed,
    )
    polkit_web: bool = option(
        False,
        doc=(
            "Whether a `pymux web` page shows polkit requests and may answer them. Off: a password "
            "typed there crosses a browser and the network to reach this machine."
        ),
    )
    job_ttl: int = option(
        3600,
        doc=(
            "How long a job outlives its last activity, in seconds. Output and completion both count. "
            "A running job is ended first, a finished one forgotten, and a waited one never. Zero keeps "
            "every job until the cap forgets the finished ones."
        ),
        choices=[0, 600, 3600, 86400],
    )
    notification_keep_seen: int = option(
        3600,
        doc=(
            "How long the notification hub keeps a notification after a client saw the window it came "
            "from, in seconds. An unseen one stays. Zero keeps every one until the hub holds 256. "
            "Lillecarl/pyterm#782."
        ),
        choices=[0, 600, 3600, 86400],
    )
    action_log: bool = option(
        False,
        doc=(
            "Write what a person does to `actions.db`: each command, what started it, and the clicks "
            "that run none. Never what a pane shows or what is typed into one. `pymux/keys/actions.py` says the rest."
        ),
    )
    action_log_limit: int = option(
        500_000,
        doc="The most rows `actions.db` keeps; the oldest go first. Zero keeps all.",
        choices=[0, 100_000, 500_000, 1_000_000],
    )
    drop_keep_days: int = option(
        7,
        doc=(
            "How many days pymux keeps its copy of files dropped from another machine, under the "
            "user's cache. Older copies go at the server's start and at each new drop. Zero keeps "
            "every one. Lillecarl/pyterm#906."
        ),
        choices=[0, 1, 7, 30],
    )
    default_terminal: str = option(
        factory=terminal_name,
        doc="The TERM a new pane starts with.",
        choices=["xterm", "xterm-256color", "screen"],
    )
    extended_keys: ExtendedKeys = option(
        ExtendedKeys.ON,
        doc=(
            'How much of the keyboard this server uses. "off" is the way out for a program that '
            "misbehaves under the extended encodings, and for a terminal that claims more than it "
            "does. Lillecarl/pyterm#175."
        ),
        on_set=_keyboard_changed,
    )
    extended_keys_format: ExtendedKeysFormat = option(
        ExtendedKeysFormat.XTERM,
        doc=(
            "How a key with a modifier reaches a program that turned on modifyOtherKeys and did not "
            "say how with XTFMTKEYS: xterm's CSI 27 ; m ; k ~, or CSI k ; m u. tmux's default."
        ),
        on_set=_keyboard_changed,
    )
    escape_time: int = option(
        500,
        doc=(
            "How long a bare Escape from a terminal waits for the rest of a sequence, in milliseconds: "
            "prompt_toolkit's `ttimeoutlen`, and tmux 3.4's default. Lillecarl/pyterm#1035."
        ),
        choices=[0, 10, 50, 500],
        on_set=_escape_time_changed,
    )
    focus_events: bool = option(
        True,
        doc=(
            "Whether pymux asks each terminal to report its focus, and tells a pane that asked "
            "(DEC 1004) when its window gains and loses it. On, unlike tmux: a program in a pane "
            "that asks for the reports means to get them. Lillecarl/pyterm#1035."
        ),
        on_set=_focus_events_changed,
    )
    render_mode: RenderMode = option(
        RenderMode.OPTIMIZED,
        doc='"reference" draws every cell of every frame and keeps nothing: slow, and right. `RenderMode` says why.',
        on_set=_render_mode_changed,
    )
    test_mode: bool = option(
        False,
        doc=(
            "Show 13:37 on the 14th of March of this year wherever pymux shows a clock, so a screen "
            "does not change while nobody types and a picture cannot race the clock. Lillecarl/pyterm#275."
        ),
    )
