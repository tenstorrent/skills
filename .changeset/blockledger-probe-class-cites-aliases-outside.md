---
"tt-project": patch
---

Scheduler log: a held start_when or retry_when wait is classed `safety` when its why cites a safety rule (`safety: <kind>` or plain words like "holds the device lock", as the rule-cite check reads them), and `user_hold` when it cites a user message. A probe script's plain argument (e.g. `broker_ready.sh <box>`) that names a machine with a known outage, under any of its aliases or its host name, classes as `outage`. A wait on an outside fact (unstarted.OUTSIDE, as the blocked-time ledger reads it) classes as `outside_fact`. Other probes stay `other`.
