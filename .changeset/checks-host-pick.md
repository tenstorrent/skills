---
"tt-project": patch
---

`ttp checks --host <alias|local>` runs one run's checks on the host picked, `local` meaning this machine, without changing `delivery.checks_host` or a check's own host. Only `local`, the project's check host, its spill hosts or a check's own host are taken (the account's `checks.no_spill_hosts` and `machines.allowed` still apply); any other is refused in one line and nothing runs. The checks log and checks.json say which host ran and that it came from `--host`.
