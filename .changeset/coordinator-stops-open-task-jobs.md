---
"tt-project": patch
---

A live, audited coordinator run can stop a detached job of any open task in its own project when it gives `--why`. The stop records both runs and the reason in the event, the job's lost marker and the task's latest run's progress; workers and other projects remain refused. The hand-off check for a base-failing test now matches within each whole line, so a long command is accepted while markers split across lines or hand-off items do not pass.
