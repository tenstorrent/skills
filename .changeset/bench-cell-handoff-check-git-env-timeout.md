---
"tt-project": patch
---

Bench cells match the live path more closely. A GLM arm's hand-off gets the live GLM hand-off check (test hygiene, the numbered steps, the self_check lines, the covering tests); a gap is sent back once in the live path's words, and the cell records `send_backs` in results.jsonl with both runs' spend. Cells no longer inherit a `GIT_CONFIG_COUNT` set, which broke every git call once the cell unset a value naming a host path. mini-swe-agent's per-command timeout follows the run's own limit instead of its 30 s default.
