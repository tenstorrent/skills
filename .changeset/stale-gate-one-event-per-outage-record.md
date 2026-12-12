---
"tt-project": patch
---

stale-gate: gates held by one machine's recorded outage raise one must-act item per record (`stale_gate-outage-<machine>`, listing every held task and promise) instead of one per task and promise. One answer settles all of them, a renewed expiry reopens nothing and a task gated later joins the item; a changed reason, or a record that ended and returned, raises one new item. Gates not on an outage record keep one item each.
