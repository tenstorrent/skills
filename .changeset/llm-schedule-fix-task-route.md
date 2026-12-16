---
"tt-project": patch
---

An llm schedule's repair task no longer asks for a hand run of a command it does not have (`ttp schedules run` refuses an llm schedule): its spec names the prompt it runs and the same verification route as a built-in watcher's, waiting for the schedule's next automatic run and reading the receipt with `ttp schedules show`. Command schedules keep their run-by-hand step.
