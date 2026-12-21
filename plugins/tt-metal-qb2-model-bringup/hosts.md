# Agents

The kit is plain files: `prompt.md` (the run's brief), `run_spec.json` and `skills/*/SKILL.md`. A run keeps its
state in files too: `bringup/run_spec.json` with `started_at`, the status line at the top of `REPORT.md`, and the
branch's commits. Any coding agent that can read files, run commands and work for hours without asking can do the
setup and the in-session run. What differs by agent:

| | Claude Code | Codex | Other agents |
|---|---|---|---|
| Load the kit | `/plugin install` or `--plugin-dir`; skills load by their descriptions | `codex plugin marketplace add https://github.com/tenstorrent/skills.git`, then `codex plugin add tt-metal-qb2-model-bringup@tenstorrent-skills` | open the agent in the plugin folder and point it at `AGENTS.md`; it names each skill by path |
| Work without asking | auto mode | not yet tried | not yet tried |
| Hourly update to the user | a recurring check scheduled in the session | not yet tried | none needed: the budget is checked at each item |
| Resume after the session ends | `claude --continue`, or a new session told to resume | a new session told to resume | a new session told to resume |
| Cost (`COST.md`) | `bringup/run_cost.py` reads its transcripts | the token counts the agent reports | the token counts the agent reports |
| Detached launch (`launcher/`) | yes | no | no |

"Not yet tried": fill it in from the first run on that agent.
