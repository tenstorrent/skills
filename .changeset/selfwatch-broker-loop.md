---
"tt-project": patch
---

Self-watch catches a task of the project that keeps submitting device-broker jobs that fail within seconds, which the own-process-tree spawn rate never sees because the broker runs the jobs. Each broker job's readable log names its workspace and its status and runtime; a run folder of the project with `selfwatch.broker_fast_n` (default 5) such jobs in the last `selfwatch.broker_window_s` (600) seconds, each failed within `selfwatch.broker_fast_s` (5) seconds, has its task's live detached jobs stopped through the existing stop path and one `selfwatch_brokerloop` event raised naming the task, run and job ids. The work is not restarted, other projects' jobs are never counted or stopped, and 0 turns it off. `selfwatch.broker_logs` names the log folder.
