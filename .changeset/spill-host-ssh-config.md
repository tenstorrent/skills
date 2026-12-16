---
"tt-project": patch
---

A spill host entry `{"host": "<alias>", "ssh_config": "<path>"}` (in `delivery.checks_spill_hosts` or the account's `checks.spill_hosts`) makes every ssh to that host, including its route read, run with `-F <path>` (still `ForwardAgent=no`, never accepting a new host key), so a host reachable only through its own ssh config can take CPU checks without editing the account's ssh config. Only the user adds or changes an entry's file (an automated or coordinator write is refused unless it cites their message), and a path that is not an absolute regular file this user owns and only they may write is refused and nothing changes; plain aliases and the exclude and ban lists work as before.
