---
"tt-project": patch
---

A post-landing check that fell back to a local checks slot, with spill hosts configured, now gives the slot up as soon as a landing check waits in the host-wide checks queue while the host is loaded, and is re-queued to spill. It used to keep the slot for twice its median run time first, so landing checks waited behind it.
