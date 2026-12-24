# agentdeck

**A local dashboard for [Claude Code](https://docs.claude.com/en/docs/claude-code) sessions and agents.**
It reads the files Claude Code already writes on your machine and shows what your agents are doing:
who is running, who is stuck or waiting for you, what each run cost (as an estimate), how agents hand
work to each other, and whether your routing tables match reality. Optionally it also lets you edit
your agent files, routing tables and graph layout, with a diff review and a backup before every save.

![agentdeck overview (demo data)](docs/img/overview.png)

*Every screenshot here is `--demo` data: invented names, paths and numbers.*

Python 3.8+ standard library only. No dependencies, no build step, no CDN, no telemetry.
It listens on `127.0.0.1` only.

Not affiliated with, endorsed by or sponsored by Anthropic. "Claude" and "Claude Code" are
trademarks of their owner and are used here only to say what the tool reads. Licensed under the
Apache License 2.0 (see [Licence](#licence)).

## Quick start

```sh
git clone https://github.com/Dhruvanta-Systems/agentdeck.git
cd agentdeck
python3 -m agentdeck            # then open http://127.0.0.1:8765
```

Want a look first, without touching your own data? `python3 -m agentdeck --demo` serves fully
synthetic sessions. Other ways to run it: `--port 9000`, `--config FILE`, `--socket PATH`,
`--read-only`; or `pip install .` and run `agentdeck`. To keep it running, see
[Run it always](#run-it-always-systemd-user-service).

## What you get

- **Overview**: running now, active sessions, runs and error rate in a time window (with trend),
  a "needs attention" list (also a bell in the top bar), agents active now, recent runs.
- **Tokens and cost**: tokens per session, run, agent, model and project, cache hit rate, burn
  rate, context fill of active sessions, an optional budget gauge, and cost *estimates*.
- **Agent graph**: agents as boxes in layers by group, edges for observed spawns and declared
  links (routing tables, agent descriptions naming another agent); pan, zoom, fit, focus.
- **Messages**: dispatch prompts, agent results and agent-to-agent messages in time order.
- **Insights**: per-agent runs, median and longest duration, tool calls, error rate, top tools,
  agents unused in the window, and checks that tie routing tables, your agent files and what ran.
- **Routing**: routing tables in the CLAUDE.md files you list, with a check beside each row.
- **Sessions and agent tree**: live or idle sessions, every subagent run with status, last action and errors.
- **Agent catalogue**, **boards** (markdown files you list), **search**, and a **command palette**
  (Ctrl/Cmd-K or `/`) to jump to anything.
- **Editing** (opt-in, see [Editing](#editing)): agent files, routing rows, graph layout.

| | |
|---|---|
| ![Overview](docs/img/overview.png) | ![Agent graph](docs/img/graph-selected.png) |
| ![Messages](docs/img/messages.png) | ![Insights](docs/img/insights.png) |
| ![Routing](docs/img/routing.png) | ![Tokens and cost](docs/img/usage.png) |

The top bar holds the time window (1h/6h/24h/7d, remembered), a session filter that applies to
every view, Live/Paused with a "data N s old" indicator (3 s refresh), a Headless toggle, the
attention bell and a button to hide the side panel; the theme switch is in the footer. The side
panel shows what you selected plus a live feed with one line per tool call. A static page with
more pictures is in [`docs/index.html`](docs/index.html).

## Privacy and security


- Nothing leaves your machine. The page makes requests only to the server it came from; there
  is no CDN, font or script from elsewhere, and no analytics or update check.
- There is no login for the read-only views. Anyone who can open a connection to 127.0.0.1 on your
  machine can read the dashboard and so your transcripts. On Linux a connection from another OS
  user is refused (see "Other users on the same machine"); on WSL, Windows clients are allowed by
  default (see "WSL"). Do not run it on a machine you share with people you do not trust.
- Transcripts can contain secrets. They are only served to the local browser tab, and shown as
  plain text (no HTML is ever built from transcript data).
- Writes exist only under `/api/edit/` and need the per-launch token, a same-origin request and a
  JSON body (see [Editing](#editing)); every other path and method is GET/HEAD only, anything else gets 405.
- The `Host` header must be a loopback name on the listening port (DNS-rebinding defence).
- The browser only ever names a session id, a board index or a search string, never a path.
  Ids must be plain file-name characters and are matched against the directory listing.
- A strict Content-Security-Policy is sent on every response.
- Text taken from transcripts (summaries, errors, the live feed, search snippets) is passed
  through a secret filter (common token shapes, `key=value` secrets, bearer headers, private
  keys, passwords in URLs) before it is cached or served. It is best effort, not a guarantee.
  Apart from what you save through editing (backups and trash under `data_dir`), agentdeck writes
  nothing to disk and logs no requests.

## Editing


Editing is **on by default and can be switched off**: `--read-only` (or `"read_only": true`) refuses
every write. Because this server writes the files that steer your agents, every write is treated
as hostile input.

**Getting the one-time code.** At start-up agentdeck prints `http://127.0.0.1:PORT/#code=...`.
The code is random per launch, lives in the URL *fragment* (browsers never send it to the server,
so it is not in logs or query strings), and works **once**: the page removes it from the address bar
at once and trades it for a session token that is kept only in that tab's memory. After that the
address in your history or terminal is useless, and reloading the tab gives a read-only page again
(restart agentdeck, or use the newest address, to edit again). Ten wrong codes lock the code for
good. The address is printed only to a terminal; if stdout is a pipe or a log file it is written to
`<data_dir>/edit-address.txt` (mode 0600) and only that path is printed. Open the plain address and
you get a read-only page.

**What can be written** (a closed list; nothing else, ever):

| target | what you can do |
|---|---|
| your user agents (`~/.claude/agents/*.md`) | edit description, tools, model, body; create from a template; duplicate; delete to trash; restore |
| project agents of projects with recent sessions | the same |
| the routing files you list under `routing_files` | add a row, remove a row |
| the agentdeck config | save graph pins, hidden agents and groups (`graph_layout`, `agent_groups`) |

Plugin agents, extra agent folders, `settings.json`, hooks and everything else are never written.
To change a plugin agent, **duplicate** it: the copy becomes a user agent of yours.

**How a change happens.** You make a change; the server shows it as a **diff**; "Save exactly this"
applies exactly the bytes you reviewed. Each review is single-use and expires after ten minutes.
The page sends a hash of the file it loaded; if the file changed on disk meanwhile you get a
conflict (reload or compare) and nothing is written.

**Protection on every write:**
- the file is copied to a **backup** first (`~/.agentdeck/backups/<UTC time>/`, folders 0700, files
  0600; if the backup cannot be made, nothing is changed); change it with `data_dir`;
- a delete moves the file to `~/.agentdeck/trash/` (restore is refused if the path is taken);
- writes are **atomic** (temp file in the same folder, fsync, rename), keep the file's mode, and only
  the frontmatter keys you changed are rewritten;
- names are validated and no path from the browser is ever used; symlinks are refused, and so is a
  folder that is not yours or is writable by others; the folder is opened component by component
  with `O_NOFOLLOW` and every read, write, rename and delete is relative to that one open folder, so
  swapping a parent folder for a link mid-way cannot redirect a write;
- a routing file must be a plain `.md` file, never `settings.json`, hooks, or anything under a
  plugins or hooks folder (or an installed plugin); route text may not contain `|`, backticks or
  backslashes;
- frontmatter ends only at `---` at the very start of a line, and files with duplicate keys are
  refused for editing;
- the request must carry the session token, a same-origin `Origin`, `Content-Type: application/json`, and
  at most 300 KB.

The editor shows the **raw** file (you are editing it), unlike the read-only views which hide
secrets taken from transcripts, so keep the one-time edit address to yourself. When a file is inside a git
repository you get a notice; agentdeck never runs git.

## WSL: opening the dashboard from a Windows browser


On WSL2 a Windows browser reaches `127.0.0.1:8765` through the WSL localhost relay. That connection
is a **root-owned socket with no owning process** (or is missing from this Linux's socket table), so
the same-user check (below) cannot match it to you. When agentdeck detects WSL (kernel release says
"microsoft", or the `WSLInterop` entry exists) it therefore **accepts a peer owned by uid 0 and a peer
that cannot be found**, and prints one line at start-up saying so.

**This is a real widening.** On WSL, **any Windows process (any Windows user) and any root-owned
forwarder on this Linux (for example `tailscale serve`, `cloudflared`, socket proxies, host-network
containers) can reach the dashboard**, because to agentdeck they all look like the relay. Off WSL
uid 0 stays refused, because a root proxy there could be forwarding for other users. A connection
that belongs to any *other* Linux user is refused everywhere. It
is controlled by `allow_wsl_windows_clients`: unset or `true` allows such clients on WSL only (the key
cannot switch anything on outside WSL); `false` refuses them, which locks Windows browsers out. Do not
use WSL this way on a Windows machine you share, or with a forwarder you do not want to expose it.

This is allowed **by default** so that a Windows browser works out of the box. If you would rather not
accept the relay, set `allow_wsl_windows_clients` to `false` (and use a Linux browser or the socket mode below).

## Configuration


Optional. Default location `~/.config/agentdeck/config.json`, or `--config`, or the
`AGENTDECK_CONFIG` environment variable. See `examples/config.example.json`.

| key | default | meaning |
|---|---|---|
| `claude_home` | `~/.claude` | where transcripts and agents live |
| `port` | `8765` | listen port (host is always 127.0.0.1) |
| `live_seconds` | `120` | a run counts as live if its file changed this recently |
| `max_sessions` | `200` | newest sessions listed and searched |
| `concurrency_cap` | `null` | set a number to show the gauge |
| `boards` | `[]` | `[{"title", "path"}]`; `path` may be a glob; `.md`, `.markdown`, `.txt` only |
| `allowed_hosts` | `[]` | extra `Host` header values accepted (tunnels on odd ports) |
| `stale_minutes` | `10` | a run not finished and quiet this long is "stale" |
| `session_active_minutes` | `30` | a session written this recently is "active" |
| `long_run_minutes` | `30` | a running run older than this is flagged |
| `tool_open_minutes` | `5` | a tool call open this long is flagged |
| `permission_seconds` | `30` | an open tool quiet this long may be waiting on a permission prompt |
| `many_errors` | `5` | failed tool calls in one run before it is flagged |
| `agent_groups` | `{}` | graph group per agent name: `main`, `sub-orchestrator`, `review`, `specialist`, `bridge`, `plugin`, `builtin` |
| `agent_group_patterns` | `[]` | `[{"pattern": "(?i)review", "group": "review"}]`, first match wins, after `agent_groups` |
| `routing_files` | `[]` | CLAUDE.md-style files whose routing tables are shown (read-only) |
| `extra_agent_dirs` | `[]` | more directories of agent `.md` files (for example another plugin's `agents/`) |
| `read_only` | `false` | `true` refuses every edit (same as `--read-only`) |
| `data_dir` | `~/.agentdeck` | where `backups/` and `trash/` go |
| `graph_layout` | `{"pins": {}, "hidden": []}` | saved by the graph view: pinned positions, hidden agents |
| `allow_wsl_windows_clients` | `null` | WSL only: accept the WSL localhost relay, so any Windows process (any Windows user) and any root-owned forwarder on this Linux can reach the dashboard (`null`/`true` = allow, `false` = refuse; see the WSL section) |
| `socket` | `null` | path of a Unix socket to listen on instead of TCP (same as `--socket`) |
| `prices` | `{}` | per-model price overrides/additions (USD per million tokens), see below |
| `context_windows` | `{}` | model id to context window in tokens |
| `budget` | `null` | `{"period": "day"\|"week", "tokens": N, "usd": X}` (rolling 24 h or 7 d) |

`~` and `$VARS` are expanded in `claude_home`, board paths, `routing_files`, `extra_agent_dirs` and
`socket` (an unset variable is left as written). Unknown keys are an error. Command-line flags
(`--port`, `--socket`) override the file and are never written back; agentdeck never writes
your config.

Anything specific to your own setup belongs in this file, never in the code.

### Agent graph groups

An agent's group comes from `agent_groups` (exact name), then the first matching
`agent_group_patterns` entry, then structure: `session` is `main`; built-in agents are `builtin`;
plugin agents (shown as `plugin:agent`) are `plugin`; an agent whose tools include `Agent` or
`Task` is a `sub-orchestrator`; everything else is a `specialist`.

### Where agents come from

Your `~/.claude/agents`, `extra_agent_dirs`, plugin agents from `plugins/installed_plugins.json`
(shown as `plugin:agent`; without that index the plugin directories are globbed), project agents
(`<cwd>/.claude/agents` for projects with recent sessions), and the built-in agents, which have
no file and appear in the graph and the insights only.

## Run it always (systemd, user service)


`examples/systemd/agentdeck.service` is a user unit that starts agentdeck at login and restarts it if
it stops (with modest memory and CPU limits). Edit `WorkingDirectory` and `ExecStart` to where you
cloned it, then:

```sh
mkdir -p ~/.config/systemd/user
cp examples/systemd/agentdeck.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentdeck
systemctl --user status agentdeck          # journalctl --user -u agentdeck for output
```

To keep it running when you are not logged in: `loginctl enable-linger $USER`. On WSL, systemd must
be on (`[boot] systemd=true` in `/etc/wsl.conf`, then `wsl --shutdown`). A restart can rebind the
port at once: on Linux and macOS the listener uses `SO_REUSEADDR`, so connections left in
`TIME_WAIT` do not block it (two processes still cannot listen on the same port); on Windows it uses
`SO_EXCLUSIVEADDRUSE` instead.

## Remote hosts (ssh tunnel)


The server only ever binds `127.0.0.1`. To watch a remote machine, tunnel to it:

```sh
ssh -L 8765:127.0.0.1:8765 user@remote-host     # then run agentdeck on the remote host
# browse http://localhost:8765 on your own machine
```

If you map a different local port, the browser's `Host` header will not match; add it to
`allowed_hosts` in the config (for example `["localhost:9000"]`).

### Unix socket mode

`--socket PATH` (or `"socket"` in the config) listens on a Unix socket created with mode 0600 and
no TCP port at all. A browser cannot open a socket itself, so reach it through ssh, which can
forward a local port to a remote socket:

```sh
# on the remote host
python3 -m agentdeck --socket ~/.agentdeck.sock
# on your machine
ssh -L 8765:/home/you/.agentdeck.sock you@remote-host      # then browse http://localhost:8765
```

Note that `ssh -L` opens a TCP port on the machine where you run it, and any local user on
that machine can reach that port (and so your dashboard). On a shared client, bind the forward to
loopback and treat it as open to everyone there, or use a client you do not share.

agentdeck never replaces a file that is not a socket, nor a socket another process is using. It also refuses a socket path whose directory is not yours or is writable by other users.
In this mode the `Host` check still requires a loopback name, with any port (the tunnel's port).

### Other users on the same machine (TCP)

On Linux, a TCP connection whose client end belongs to a different OS user is dropped before any
request is read (the client's owner is looked up in `/proc/net/tcp`; if it cannot be found the
connection is refused; on Linux a missing `/proc/net/tcp` also refuses rather than skipping). On WSL, a connection whose owner cannot be found is allowed (see "WSL" above). Elsewhere (macOS, Windows) there is no such check: use socket mode, or do
not run agentdeck on a machine shared with people you do not trust.

## Status rules


A run is one main session or one subagent transcript.

- **done**: its last turn ended, or its meta file says it finished.
- **idle**: a main session whose last turn ended but which was written within `stale_minutes` (hook
  summaries, queued prompts and `/loop` timers keep writing after a turn ends, so it is between turns,
  not finished). It turns **done** once quiet that long. Subagents are done as soon as their turn ends.
- **running**: not done and written within `stale_minutes` (a main session whose child is running counts as running).
- **stale**: not done and quiet for `stale_minutes` or longer.

Attention items: a question waiting for you (`AskUserQuestion`/plan approval left unanswered), an
open tool call that may be a permission prompt, a tool open too long, a stale run, a run with
many failed tool calls, an unusually long run, a crossed budget. Spawning a subagent keeps its
tool call open for the whole child run, so spawn tools are never treated as a stuck tool.
Dismissals are remembered in your browser only. Headless sessions (`claude -p` / SDK, recognised
by their `entrypoint`) are hidden unless you tick "Headless".

## Tokens and cost


Each distinct message id is counted once (streamed copies of a message are not added again).
Cost is **an estimate**: tokens times a per-model price. Built-in prices are the public list
prices read from the vendor's pricing page on 2026-12-06 and cover only the model ids named in
`agentdeck/pricing.py`; matching is by exact id. A model with no price shows "price unknown" and
its tokens are still counted, never guessed. Add or override prices in the config:

```json
{"prices": {"my-model-id": {"input": 3, "output": 15, "cache_read": 0.3,
                            "cache_write_5m": 3.75, "cache_write_1h": 6}}}
```

Plans, discounts, batch, fast mode and regional pricing are not modelled. Counts come from the
transcript files, so a transcript copied into two places is counted twice.

## Checks in Insights


- an agent ran but no routing table names it;
- a route names an agent you do not have;
- two agents have very similar descriptions (60% or more shared words);
- a routed agent did not run (only for the 24h and 7d windows, where silence means something).

Route checks need `routing_files`; the overlap check does not.

## What it reads


Read-only, from your Claude home: `projects/*/*.jsonl` (sessions),
`projects/*/<session>/subagents/agent-*.jsonl` and `.meta.json` (subagent runs and who spawned
them), `agents/*.md`, `plugins/installed_plugins.json` and plugin `agents/*.md` (frontmatter: name,
description, model, tools), the files named in `routing_files` and `extra_agent_dirs`,
`<project>/.claude/agents/*.md`, your listed boards, and `/proc` for CPU and RSS of `claude`
processes (Linux). The transcript format is Claude Code's own and may change; unknown records
are skipped, not fatal.

## Demo mode


`--demo` builds a complete synthetic Claude home in a fresh temporary directory (invented agents,
sessions, prompts, token counts and prices, with file times relative to now so every status is on
screen), serves it, and deletes it on exit. It never reads your Claude home or your config.
All screenshots and `docs/index.html` come from it.

## Troubleshooting


- **"Indexing your sessions… n of m files"**: on start agentdeck reads your transcripts once, in the
  background (one pass, one core). On a very large history (thousands of files, gigabytes) that takes
  tens of seconds; the page shows its progress and fills in when it ends. After that only files that
  changed are read, and only the bytes added since. A service CPU cap of 25% makes it crawl: see
  `examples/systemd/agentdeck.service`.
- **Blank page or "Could not load"**: the server prints its address when it starts; the `Host`
  header must be `127.0.0.1`, `localhost` or `[::1]` with that port. Behind a tunnel on another
  port, add it to `allowed_hosts`.
- **"price unknown"**: the model id is not in the built-in table. Add it under `prices`.
- **Nothing under Messages**: only dispatch prompts, `SendMessage` calls and agent result notices
  in your transcripts appear; the window may be too short.
- **Sessions missing**: headless (`claude -p` / SDK) sessions are hidden unless you tick Headless;
  `max_sessions` caps how many are read.
- **The connection is closed with no answer (Linux, TCP)**: the request came from another OS user
  (or its owner could not be determined). Use the same user, or socket mode.
- **Port already in use**: pick another with `--port`; agentdeck never shares a port.
- **No CPU/RAM figures**: they come from `/proc`, so Linux only.

## Uninstall


agentdeck keeps no state outside your browser (theme, window, dismissed items are in the page's
local storage) and writes nothing to disk. Delete the checkout or `pip uninstall agentdeck`, and
remove the optional config file (`~/.config/agentdeck/config.json`), any socket file you chose, and, if
you used editing, `~/.agentdeck` (your backups and trash; keep it until you are sure you do not need them).
A demo run creates a temporary directory and removes it when it stops.

## Contributing and security reports

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability use a private GitHub security
advisory, as described in [SECURITY.md](SECURITY.md).

## Development


```sh
PYTHONPATH=. python3 -m unittest discover -s tests -t .
python3 scripts/plant_defects.py     # plants known defects and requires tests to go red
```

CI runs both. To refresh the screenshots, start `--demo` on a spare port and run
`scripts/shoot_demo.js` against it (it needs Playwright and a Chrome; it refuses anything but
`http://127.0.0.1:PORT`). Test fixtures are synthetic, written by hand; no real transcript content is in
this repository.

## Made by Dhruvanta Systems

<a href="https://www.dhruvantasystems.com/?utm_source=agentdeck&utm_medium=readme&utm_campaign=made-by" target="_blank" rel="noopener noreferrer"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/img/dhruvanta-symbol-reverse.svg"><img src="docs/img/dhruvanta-symbol.svg" alt="Dhruvanta Systems" height="48"></picture></a>

agentdeck is built and maintained by [Dhruvanta Systems](https://www.dhruvantasystems.com/?utm_source=agentdeck&utm_medium=readme&utm_campaign=made-by),
a company that builds practical software for the people big platforms overlook.

- [Parcho](https://parcho.dhruvantasystems.com/?utm_source=agentdeck&utm_medium=readme&utm_campaign=made-by): print from your phone, collect at the counter.
- [Dhruvanta Retail](https://retail.dhruvantasystems.com/?utm_source=agentdeck&utm_medium=readme&utm_campaign=made-by): our shop platform. Open your shop in one click from a Parcho login, add products with pictures, count stock offline.

agentdeck itself is Apache-2.0-licensed and stays local: no accounts, no telemetry. The dashboard shows
these links (top bar, footer, an About panel) as plain links that you click yourself; it never opens
one, and loads nothing from outside your machine. The Dhruvanta Systems name and logos are trademarks of
Dhruvanta Systems and are not licensed under the Apache License (see [NOTICE](NOTICE)).

## Licence

Apache License 2.0. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). If you redistribute agentdeck
or a modified version, keep the NOTICE file (it credits Dhruvanta Systems). Releases before this
change remain under the MIT licence they were published with.
