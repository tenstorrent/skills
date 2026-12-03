---
"tt-project": patch
---

Daemon loop: a step that stops at its budget counts the stops per item, so the one long pass fires for each of two slow ends that alternate instead of never. Urgent-start preemption skips a run that already ended (exit.json, unreaped) and counts it as freeing its slot.
