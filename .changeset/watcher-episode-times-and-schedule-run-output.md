---
"tt-project": patch
---

The noisy command watcher warning (daemon log, coordinator digest, daily review) lists each counted episode's open and close times in the project's home zone, so a blip's length can be read back; a close a later reopen replaced shows as `?`. Each command schedule keeps what its last 20 runs printed (the tail of stdout and stderr, with exit code and time) in `state/schedule-runs/<schedule>.json`, and `ttp schedules <project> show <schedule>` lists them under `recent_runs`. The post-landing run reads `delivery.push_checks_timeout_s` and `delivery.push_pool_wait_s` separately, so a bad value of one keeps only that one's default. The model-free wait endings reference links to the worker waits reference for `ttp ack-wait` instead of repeating it.
