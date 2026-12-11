---
"tt-project": patch
---

`tt-project`: checkreap logs every signal with the rule that took the process (and a check's own timeout end), and its scratch rule never takes a running check's child of another run.
- checkreap walks a pid's ancestors with lockcycle.ancestors and names its rule map _member_rules; detach signal tests skip the checks' own reap rows
