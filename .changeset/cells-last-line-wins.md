---
"tt-project": patch
---

When a task spec and its later updates hold several `cells:` lists, only the last list counts as the requested
cells. Before, the lists were added together, so a finished task was marked partial and got follow-up runs
for cells that had been replaced. A cell the hand-off marks unrunnable is now listed as unrunnable in the
partial mark, not as missing.
