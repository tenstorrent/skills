---
"tt-project": patch
---

A spill host entry `{"host": "<alias>", "ssh_config": "<path>"}` (in `delivery.checks_spill_hosts` or the account's `checks.spill_hosts`) makes every ssh to that host, including its route read, run with `-F <path>` (still `ForwardAgent=no`, never accepting a new host key), so a host reachable only through its own ssh config can take CPU checks without editing the account's ssh config. A path that is not an existing absolute file is refused and nothing changes; plain aliases and the exclude and ban lists work as before.
