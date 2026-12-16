---
"tt-project": patch
---

A built-in watcher schedule's repair task no longer asks for a hand run of a command it does not have (`ttp schedules run` refuses a watcher schedule): its spec names the builtin it runs and the verification route that exists, waiting a bounded time for the schedule's next automatic run and reading the receipt the daemon records (`ttp schedules show`: state.last_run/last_status). Command schedules' repair tasks keep their run-by-hand step.
