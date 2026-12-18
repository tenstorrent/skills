---
"tt-project": patch
---

Each open order (once started) and promise now has its own evidence clock (`coordinator.deliverable_clock_h`, default 2 h). Its owner's other work no longer hides a stalled deliverable: past the clock with no evidence for that key and no owner on an open ask, outage or model-free wait, one high must-act `deliverable_stalled` event per episode names the key, its owners and their status, the last evidence and its age. New evidence ends the episode. An order's tasks become its owners and get the owner note, and the digest shows each promise's last evidence.
