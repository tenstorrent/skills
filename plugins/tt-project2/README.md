# tt-project2

Long-running projects run by persistent agent sessions. One coordinator and a few work streams per
project, each a Claude Code or Codex session that keeps its context for the life of the work. A
small daemon without a model in it keeps them going, enforces one daily spend cap per machine, and
wakes an agent only when something needs it. You talk to a project in chat.

Why it exists and how it is built: [DESIGN.md](DESIGN.md).

## Install

    plugins/tt-project2/bin/ttp2 install        # copies itself to ~/.tt-project2, puts ttp2 on PATH
    ttp2 daemon install                         # starts at login, restarts by itself

On an always-on box, from your workstation:

    plugins/tt-project2/bin/ttp2 install --host <ssh-alias>
    ssh <ssh-alias> '~/.tt-project2/bin/ttp2 daemon install'

On Linux, `daemon install` also tries `sudo -n` once to add a root timer, `ttp2-watchdog-<user>.timer`, that restarts the
daemon (or the user's whole service manager) when it has stopped for 10 minutes. Without sudo it says so and skips it.
Remove it: `sudo systemctl disable --now ttp2-watchdog-<user>.timer` and delete its files in /etc/systemd/system.

Needs Python 3.9 or newer and a logged-in `claude` (or `codex`) on the machine that runs the project.

## Use

    ttp2 new docs --root ~/src/docs --goal "Keep the README accurate; open a PR for each fix"
    ttp2 say docs "Also check the install steps on a clean machine"
    ttp2 listen docs --once          # prints what the project says next
    ttp2 status docs                 # streams, open questions, today's spend
    ttp2 report docs --days 7        # spend, deliveries and waste

| Topic | Command |
|---|---|
| Keep every project off a machine (lent out, reserved) | `ttp2 hold add <every name it goes by> --why "<who has it, until when>"`, `ttp2 hold ls`, `ttp2 hold rm <names>` (run them on the machine the projects run on) |
| The daily cap (all projects on every machine; a project's budget is a yardstick, not a stop) | `ttp2 budget`, `ttp2 budget set 1000`, `ttp2 budget raise 1500 --hours 6 --why "big landing"`, `ttp2 budget share <project> 0.3` |
| One project tells another on the same machine something | its agents use `ttp2 note <project> "..."` for its coordinator or `ttp2 note <project>/<stream> "..."` for the stream that asked (each note ends with the command that answers its sender). It wakes the receiver only if a judge finds it must act now or gives what the receiver asked for, else it goes with its next turn; `--wake` forces it; a project on another machine or another harness gets it through the chat as "For <name>: ..." |
| An agent waits for a job without waking to look | `ttp2 wait --cmd "<command that prints the state>" --when "<what its output must show>"`: a cheap judge (Jev, with `ttp2 secret set jev`; else a free hosted model) reads the output each minute and wakes the agent when it has happened or broke |
| Answer a project's question | `ttp2 say docs --ask 3 "use the staging box"`. Whenever an agent speaks of a question again, its full text and how it ended are added to the message |
| See open questions, or close one that is void or was answered elsewhere | `ttp2 asks docs` (`--all`: closed ones too); the agent that asked, or its coordinator: `ttp2 asks --close 3 --why "<reason, with a link>"`, plus `--chat <n>` for the user's message that answers it. Without that message it is no yes |
| Which model does which work | `ttp2 route`; results come from `ttp2 bench record` (see `skills/tt-work/bench.md`) |
| A secret | `ttp2 secret set <name>` (typed, hidden); agents use it with `ttp2 secret run <name>=<ENV_VAR> -- <command>` |
| Tenstorrent-hosted models | `ttp2 secret set tt-cloud`: they take legwork and the first look at a wake, once a benchmark for plain work is on record (`skills/tt-work/bench.md`) |
| Opus streams hand searches, test runs and small edits to a free hosted model | by itself, with the `tt-cloud` secret set: `ttp2 do` in a stream; `ttp2 do --off -p <name>` ends it for a project |
| The end of a stream's wait is read first by a free hosted model, which only looks and waits on, or passes it to the stream's own model with what it found; on half of the wakes by other agents' messages it does the legwork first | by itself; the same switch ends it |

To let the harness improve itself, start one project on a checkout of this repository with
`ttp2 new <name> --root <checkout> --self`: once a day it reviews every project's numbers and fixes
the harness's largest waste with a pull request.

A project's standing rules live in its charter, `~/.tt-project2/projects/<name>/CHARTER.md`, which
the coordinator keeps short.

## Tests

    pytest tests/test_tt_project2.py     # from the repository root; no model is called
