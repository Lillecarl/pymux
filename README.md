# pymux

> This repository is a copy. Work on pymux happens in
> [pyterm](https://github.com/Lillecarl/pyterm), which exports its `pymux/`
> directory here on every push. Send changes there, and issues to
> [Lillecarl/pyterm](https://github.com/Lillecarl/pyterm/issues).
> The docs are at <https://lillecarl.github.io/pymux/>.

<!-- The lines above are pyterm's nix/shared/readme-head.md, written by sync-sources. -->

A terminal multiplexer, like tmux, in Python, on top of
[prompt_toolkit].

![pymux](images/pymux.png)

    nix run github:Lillecarl/pymux

Running `pymux` with no arguments attaches to the newest server that is
running, and starts one when none is, as `tmux` does. Any other command, such as `split-window`, goes to the running
server, the way tmux does it. `pymux --help` lists the modes and the
options. pyterm's README shows how to configure it with home-manager.

## Compared to tmux

The default keys, the commands and a simple configuration file are the
ones tmux has, so the hands that know tmux know pymux. It is not meant
to be a clone, and it does more than tmux in several places:

- The command line has a completion menu and
  [fish-style](https://fishshell.com/) suggestions.
- Emacs and Vi keys for the command line and the copy buffer, from
  prompt_toolkit.
- Search in the copy buffer highlights while it searches.
- Every pane has its own title bar.
- Each client of a session can watch a different window, and each one
  then uses its whole terminal.
- Themes (`set-option theme`), true colour, and wide characters, title
  bars included.
- A pane can show a GUI program, through the Wayland compositor of
  `pysmithay`, on Linux.
- A server on another machine: `pymux -S ssh://host/path` runs the
  panes there and draws them here.

`docs/tmux-compat-decisions.md` lists where pymux differs from tmux on
purpose, and `docs/notable-options.md` the options it adds.
`docs/window-pane-support.md` records which terminals show a window
pane, and with which features.

![Multiple clients](images/multiple-clients.png)

## Driving pymux from Python

`libpymux` drives a running server over its socket, with anyio: a
server holds sessions, a session holds windows, a window holds panes.
It is a distribution of its own, in `libpymux/`, and it carries nothing
of the terminal: a program that drives a server installs a socket, a
JSON message and platformdirs.

```python
from libpymux import Server

server = await Server.first()
pane = await (await (await server.session()).active_window()).active_pane()
await pane.send_keys("echo hello")
print(await pane.capture())
```

`libpymux/README.md` says more. pymux also takes the tmux command line,
so libtmux itself drives it with `libtmux.Server(tmux_bin="pymux")`, as
`tests/drive_with_libtmux.py` does. That route has no `await` and
reaches only what tmux has a command for.

## Configuring

pymux reads `$XDG_CONFIG_HOME/pymux/pymux.conf`, or `~/.pymux.conf`,
or the file `-f` names. It holds commands, as typed at the command
line. `examples/example-config.conf` is one.

pymux reads the file with tmux's grammar, `pymux/grammar.py`: a `#`
after a command starts a comment, `\` at the end of a line continues
it, `{ }` holds commands, `%if` picks lines, and `$NAME` and `~`
expand. So a word that starts with `#`, `{`, `~` or `$` needs quotes:
`-F '#{pane_id}'`, `-t '{end}'`, `set -g @colour '#ff0000'`. A key named `;`, `{`
or `}` is written `\;`, `\{`, `\}`.

To try pymux on a tmux configuration, run `pymux --tmux-compat`. It
reads tmux's files instead, every one of them that is there, in tmux's
order: `/etc/tmux.conf`, `~/.tmux.conf`,
`$XDG_CONFIG_HOME/tmux/tmux.conf`, `~/.config/tmux/tmux.conf`. pymux
shows each line it cannot honour once, to the first client that
attaches. `checks.pymux-tmux-corpus` reads 26 well known tmux
configurations, and its log ranks what pymux does not take yet.

A Python file in `$XDG_CONFIG_HOME/pymux/plugins` adds commands. It has
the shape of the example plugin, `pymux/plugins/count_panes.py`: a
function that takes the server and the parsed arguments, and a
`register(subparsers)` that calls `add_command` for it. `scope=` says
where the command runs when a session belongs to a linked server, from
`pymux.commands.CommandScope`; a command that does not say fails to load.
A command of the `PROCESS` or `SERVER` scope takes `--server <name>` with
no more work, and runs on that linked server: `new-session --server mac`
makes a session on `mac` and takes the client to it. Tab offers the
names. A plugin that fails to load is logged and left out.

The same file can hold an event plugin. It sets `plugin` to a subclass
of `pymux.plugin_api.Plugin`, and the server runs one of each in a task
of its own. The plugin overrides the `on_` methods of the events it
wants: a notification, a program's OSC 7501 report, a shell command's
end, a bell, a pane's end, and the activity and silence marks. Its
`host` runs pymux commands and reaches the server. A plugin that raises
stops alone, and `show-plugins` says why.

An event plugin can ask the plugin of the same name on a linked server.
`host.peers()` names the linked servers, and `host.ask_peer(peer, data,
timeout)` sends JSON and waits for the answer. The other plugin answers
in `on_peer_message`, which gets the data and the name of the server
that asked. No command sends such a message, so only plugins can.

A plugin with dependencies of its own ships as a Python distribution
instead. It names its module in the entry-point group `pymux.plugins`,
and the module has the same shape: commands, an event plugin, or both.
With Nix, `pymux.withPlugins (ps: [ ... ])` puts it in pymux's
environment, and so does `programs.pymux.plugins` in the home-manager
module. A file in a plugin directory wins over an entry point of the
same name.

`$XDG_CONFIG_HOME/pymux/terminals.py` tells pymux about a terminal it
does not know: what to send it that no query can find out, such as
kitty's Unicode placeholders, a progress bar or a notification. It
defines `TERMINALS`, a tuple of `KnownTerminal`, the class that
`pymux/connection/known_terminals.py` builds its own table with.
`examples/terminals.py` is one. pymux finds a terminal by the first
word of its XTVERSION answer, or by its TERM when it gives none. An
entry with the name of a built-in one wins over it. The file is read
once, when the server starts. A file that fails to load is logged, and
pymux goes on with its own table.

## When it crashes

pymux writes the stack trace to a file named like `/tmp/pymux.crash-*`.
A server also writes its stacks to `~/.local/state/pymux/` on
`SIGUSR1`, which helps when it hangs. Open an issue with either.

## Thanks

- [Jonathan Slenders](https://github.com/jonathanslenders), who wrote
  prompt_toolkit and the first pymux.
- [pyte](https://github.com/selectel/pyte), for the VT100 parser this
  started from.
- [wcwidth](https://github.com/jquast/wcwidth), for the width of a
  character.
- [tmux](https://github.com/tmux/tmux), for the inspiration.

[prompt_toolkit]: https://github.com/prompt-toolkit/python-prompt-toolkit

<!-- The lines below are pyterm's nix/shared/readme-tail.md, written by sync-sources. -->

## Building

    nix build github:Lillecarl/pymux    # from this repository alone
    nix build --file . pymux            # in a checkout of pyterm

The suites that judge it run in pyterm, as `checks.pymux-*`.

## The collection

pymux is one source of [pyterm](https://github.com/Lillecarl/pyterm), and
each source claims one job:

| source | job |
| --- | --- |
| [pyte](https://lillecarl.github.io/pyte/) | parse, and hold a screen |
| [ptyhost](https://lillecarl.github.io/ptyhost/) | run a program on a pty, and carry its bytes |
| [ptterm](https://lillecarl.github.io/ptterm/) | draw one terminal, with prompt-toolkit |
| [txterm](https://lillecarl.github.io/txterm/) | draw one terminal, with Textual |
| [pymux](https://lillecarl.github.io/pymux/) | arrange several of them |
| [pysmithay](https://lillecarl.github.io/pysmithay/) | a headless Wayland compositor, for a GUI program in a pane |
| [pyterm-pytest](https://lillecarl.github.io/pyterm-pytest/) | the test equipment the suites share |
| [deferimport](https://lillecarl.github.io/deferimport/) | make imports lazy, without a keyword |
| [ptkhx](https://lillecarl.github.io/ptkhx/) | Helix's modal editing, for a prompt_toolkit buffer |
| [fairclock](https://lillecarl.github.io/fairclock/) | deadlines that leave the machine's load out |

[pyterm's site](https://lillecarl.github.io/pyterm/) holds every source's
docs.
