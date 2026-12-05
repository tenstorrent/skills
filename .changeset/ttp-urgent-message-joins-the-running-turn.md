---
"tt-project": patch
---

An urgent chat message never cuts a coordinator turn that is working. It is steered into the running turn, and the turn, or the next one started the moment it ends, answers every open message, so a burst of urgent messages cannot livelock the coordinator. A turn is cut only when it has not read the update within `urgent_msg.read_s` (now 5 min) and holds no urgent message, is not compacting in place and made no tool call since the steer, and at most once per `urgent_msg.cut_window_s` (30 min). The escalated alert says what happened to the turn instead of saying it was woken. `urgent_msg.cut_after_s` and `urgent_msg.answer_s` are removed.
