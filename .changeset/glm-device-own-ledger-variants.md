---
"tt-project": patch
---

`tt-project`: a GLM device run under Opus's plan now adds and closes its own machine-ledger rows (`ttp machines change add` with `--undo`, `--expires`, `--expect`, `--test` or `--since`; `close` of a row its own task added that no user ordered) and writes its own task notes. Auto-undo, end probes, power cycles, another owner and `--user-msg` stay refused. A plan step that runs a listed command spelled another way (the script through its interpreter, `--opt=value`, a leading `./`) matches it, word for word. A plan step any plan check refuses goes back to the Opus planner once, with why; the plan's JSON fix-up always runs, even with no plan minutes left. A push, land or tag move in a device run is redirected to `ttp push` instead of handing the run back.
