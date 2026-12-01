---
"tt-project": patch
---

A run that ends in the project root is no longer sent back for files another task's live work wrote there. A newly dirty tracked path under another task's own folder in the tt-project folder (`t<N>/`) is left out of the wake and the alert while that task still has a running run or a live detached job. That task gets one low observation naming the paths instead. Paths under the ended run's own task folder, and paths no task owns, still send the run back as before.
