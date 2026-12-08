---
"tt-project": patch
---

Daemon: open-task reads use the open-task index instead of scanning every task, the blocked-time share and hold escalation read only the tasks they need, the action precheck reads only the tasks a batch names, and the upstream resolution ledger is parsed again only when its file changed
