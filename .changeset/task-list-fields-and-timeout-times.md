---
"tt-project": patch
---

`ttp task <name> list --json --fields id,status,kind,title,spec,depends_on,blocked_reason` returns only the asked columns of each task, and `--full` the whole record, read in one go through a read-only connection, so a script gets many tasks' specs in one call. An unknown field is refused with the valid ones. `--status open` lists every task not done, failed or cancelled, and `--kind` keeps one kind. Output without `--fields` or `--full` is unchanged.

A command schedule's kept runs now record how long each ran. When its fix task is queued after a timeout, the spec says how long the last run ran before the kill and how long the kept runs took, so a grown input shows as the cause at once. It also asks for one timed rerun by hand with a longer limit, reporting its time or that it never ended, since the runner records no rerun of its own.
