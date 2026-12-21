---
"tt-metal-qb2-model-bringup": patch
---

The setup and the in-session run no longer depend on Claude Code. The brief and skills name their files by path
instead of `${CLAUDE_SKILL_DIR}`; the budget is checked against `started_at` at each item, with an hourly check only
where the agent can schedule one; a run resumes from its files (spec, status line, commits) in a new session. New
`hosts.md` lists what differs by agent (loading the kit, working without asking, resume, cost) and `AGENTS.md` points
any agent to the setup skill. The detached launcher stays Claude Code only.
