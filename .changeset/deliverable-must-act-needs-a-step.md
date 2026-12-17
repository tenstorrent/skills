---
"tt-project": patch
---

A must-act item about a promise or order is cleared only by a step that moves it: an owner attached or woken, a task change (wake, priority, resources, spec, status, depends_on), a receipt, or a drop with why. A reply, notify, noop or new time alone leaves it open for the rewake, and the daemon's no-owner line no longer clears on a reply in the order's chat. A missed due moved twice with no plan change or user message refuses a third move until the batch changes the plan. Other must-act kinds keep their rules.
