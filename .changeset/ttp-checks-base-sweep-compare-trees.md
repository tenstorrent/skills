---
"tt-project": patch
---

`ttp checks --base`: a later `--base` run, or `ttp checks --result` on a compared side, removes the base
tree of every compare folder whose sides have all ended (logs and record stay), and a failed base clone no
longer leaves an empty folder. The harness skill documents `runner.model_inputs` and the task-spec line
`needs_input`.
