# Agent CLIs, logins and connectors on a box

You run every step yourself, in the user's own account, never as root. The user only signs in:
a code or a link in their browser.

```
box.py agents check <alias> [--cli claude,codex] [--search] [--no-connectors]
box.py agents install <alias> [--cli claude,codex|none] [--extensions] [--run]
box.py agents login <alias> claude|codex [--mcp glean] [--status | --code-stdin]
box.py agents editor-defaults [--run]
box.py connectors check [<alias> ...] [--verify] [--family <Name>=<A>,<B>]
```

- `check` is read-only: each missing CLI, PATH gap, login, extension and connector comes with the
  command that fixes it; run that. Exit 0 ready, 1 a gap, 255 ssh failed.
- `install` is idempotent; without `--run` it only prints. It runs each CLI's official installer
  (Cursor agent: per its own instructions) and puts `~/.local/bin` on PATH for a plain
  `ssh <alias> <command>` and for login shells, each file backed up once to `<file>.ttp-bak`.
- Editors over Remote-SSH (Cursor, VS Code): the Claude Code (`anthropic.claude-code`) and Codex
  (`openai.chatgpt`) extensions run on the box and use the box's CLI logins, not the editor's.
  `install --extensions` puts both on every server build (`~/.cursor-server`,
  `~/.vscode-server`). A build appears on the editor's first connect; an editor update brings a
  new one without them, unless `editor-defaults` added both to `remote.SSH.defaultExtensions` in
  the user's editor settings. That edits the user's own machine: only on their yes.

## Logins and links

- `login` starts the CLI's headless login on the box and prints a link and a code: give the user
  both word for word. If the page shows a code to paste back, pass it with `--code-stdin` (stdin
  only, never a command line). Then `--status` (exit 0 logged in).
- A link lapses (`--wait`): 15 min for a CLI login, 60 min for an MCP sign-in, 5 min at most for
  Claude Code's. Send it with `ttp2 ask` and go on with other work. For a link that lapses within
  minutes, first ask whether the user is there and start the login on their answer. One message
  per link; never re-issue an expired link on a timer.
- Tokens stay where the CLI wrote them: never copy `~/.claude` or `~/.codex`, never print or log
  a token, never put an API key in a prompt or file.
- Sessions read MCP servers at start: restart `claude` or `codex` (or `Developer: Reload Window`)
  to see a new one.

## Glean and other MCP servers

- Endpoints come from the site file (`mcp`), never from a repo or this skill.
- `install` adds an HTTP server `glean` to each CLI and each editor server's MCP config. Its URL:
  `--glean-url`, else `mcp.glean`, else a `glean` server in this machine's own agent config; with
  none it skips and says so. An existing `glean` entry is kept, even on another URL.
- `login --mcp glean` runs the sign-in on the box (in `tmux -L ttp-login`) and hands out the link
  only once its callback port listens there: localhost port 28461 for every sign-in
  (`--callback-port` overrides). When something holds the port, it starts nothing and says what.
- The user completes it one of two ways:
  - a standing forward from the machine their browser runs on,
    `ssh -N -L 28461:127.0.0.1:28461 <their alias for the box>`: the page then completes by
    itself, now and later. A second box needs its own `--callback-port` and forward. Start it
    yourself when you run on that machine; else tell the user once.
  - or they copy the `localhost` address the browser ends on and you pass it with `--code-stdin`.
- A Claude Code too old for `mcp login`: update it, or the user runs `claude`, `/mcp`, `glean`,
  Authenticate.
- `check --search` proves Glean works: one real search per signed-in CLI.
- `claude.ai Glean` in Claude Code's list is the account connector, not this `glean` server; its
  `Needs authentication` says nothing about `glean`.

## claude.ai connectors

Connectors (Atlassian, Gmail, Google Calendar, Drive, ...) belong to the claude.ai account:
authorized once in Settings > Connectors, then shown by every Claude Code signed into that
account (`claude mcp list`).

- `connectors check` probes this machine, then each box, read-only. It compares accounts as
  hashes and prints `same` or `different`, never a name. Exit 0 all set, 1 a finding, 255 ssh failed.
- A different account: name the fixing step (log out there, log in with this machine's account)
  and do it only on the user's yes. Never log in, out or switch accounts by yourself.
- Signed in with an API key or a cloud provider: no claude.ai connectors there.
- A connector that needs authentication, failed to connect or is missing is fixed once for the
  whole account: Settings > Connectors > Connect `<name>` (an organization admin may have to
  allow it). `ENABLE_CLAUDEAI_MCP_SERVERS=false` on a machine is a finding.
- Default families: Atlassian and Google; add or extend with `--family` or the site file.
- `--verify` makes one real read-only call per connected family (`claude -p`, a small model, at
  most $0.25 a call, 2 min for all calls on a machine). Only pass or fail, the tool's name and an
  item count leave the machine. Never copy what a connector returns into notes, logs or reports.
- Headless runs (`claude -p`) load connectors late: `Connected` in `claude mcp list` proves
  nothing. Check that a connector's tools are listed before relying on it; else use other MCP
  tools. "connected, not loaded in headless runs" needs no Settings step.
- Codex has no claude.ai connectors. Atlassian: take the Rovo MCP URL from Atlassian's own page;
  on the user's yes `codex mcp add atlassian --url <url>` and `codex mcp login atlassian` (on a
  box with `-c mcp_oauth_callback_port=28461`). Google: none unless Google documents one.
