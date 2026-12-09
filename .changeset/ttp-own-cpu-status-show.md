---
"tt-project": patch
---

Cheaper status, task show and daemon ticks on a shared host. The upstream ledger checks index a ledger's records by note once instead of scanning the whole ledger per note, and every command's parser imports check-plan code only when `ttp check-plan` runs. Every project database connection now reads pages through a memory map instead of one read call per 4 KB page, which cut a table-scan workload's CPU about 4.7x in a measurement on a copy of a large project database. Measured on one loaded host: `ttp status --json` went from about 4.6 s to about 2.4 s of CPU, and `ttp task show` from about 0.6 s to about 0.23 s. A new `profile.steps` setting (a list of tick step names, empty by default) runs those daemon tick steps under cProfile into `state/profiles/<step>.prof`.
