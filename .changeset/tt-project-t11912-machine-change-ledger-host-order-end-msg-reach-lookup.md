---
"tt-project": patch
---

`tt-project`: user_undo: a machine-change entry guards the machines its undo runs on: the entry's machine and this host, unless its undo is `ssh <alias> ...` or `ttp machines change add|edit --undo-on <alias>` names it (the coordinator or user only, recorded with who set it); a command run elsewhere in the machines list passes, an unknown target is still refused. `ttp machines change add|edit --order-end-msg <id>` cites a later user or owner message that ended the order, checked against its words and newer than the change's start (`since` when backdated), and records it. The machine reach digest says "not tested by ssh name (name lookup failed)" for a probe that failed only on name lookup, and a claim resting on one stays unverified. The daemon's own check of a waiting task's host also uses `ssh.reach_cmd`. Removing a schedule also drops its pending heal try.
