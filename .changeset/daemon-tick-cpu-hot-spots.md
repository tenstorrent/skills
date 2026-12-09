---
"tt-project": patch
---

Daemon CPU: runs are indexed by task and role, so a task's latest run of one role no longer scans every run of that role. Settings reads copy project.json for their fallback only when the file changed, and each memory file is parsed once until it changes. A session fork reads the transcript from its end and stops at the last compaction, so earlier lines are never parsed. A slop cache save removes the temporary copies left by writers that died, and its own after a failed write.
