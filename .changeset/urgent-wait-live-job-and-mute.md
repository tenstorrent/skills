---
"tt-project": patch
---

Urgent wait: a ready task with a live detached job of its own is at work, not held, whatever form its start gate takes, so it raises no urgent-wait observation. The urgent-wait, slot-wait and cap-wait observations now go through the observation_mute check (source `daemon`): a matching mute counts them and they no longer wake the coordinator.
