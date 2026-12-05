---
tt-project: patch
---

The coordinator's digest shows a finished reply-chat task's hand-off whole, up to the hand-off cap (it was cut at the default event cap, mid-sentence). A hand-off longer than that cap ends at a line or sentence end and names `ttp task <project> show <id>` for the rest, which now also prints the hand-off's message. A waiting task's row starts with what it waits for and has more room, cut at a word end. The continue-hop notice puts the daemon's line naming the new hop before the summary, so a long summary no longer cuts off the new task's id.
