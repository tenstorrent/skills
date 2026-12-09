---
"tt-project": patch
---

Cheaper status and task show on a shared host. The upstream ledger checks index a ledger's records by note once instead of scanning the whole ledger per note, so `ttp status --json` needs about half the CPU; every command's parser imports check-plan code only when `ttp check-plan` runs, so `ttp task show` needs about half the CPU. A new `profile.steps` setting (empty by default) runs the named daemon tick steps under cProfile into `state/profiles/<step>.prof`.
