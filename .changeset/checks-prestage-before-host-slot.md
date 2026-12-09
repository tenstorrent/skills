---
"tt-project": patch
---

Foreground `ttp checks` runs the project's pre-stage (`delivery.check_prestage`, or the one derived from frequent failures) before it waits for a host slot, so a quick failure such as a formatter costs no load wait. Before, only `ttp checks --detach` ran it. Detached checks do not run it a second time, and `--no-prestage` skips it on both paths.
