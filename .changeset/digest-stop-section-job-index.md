---
"tt-project": patch
---

The coordinator digest's stop section reads job records only for tasks whose detach writer recorded a local or remote job. It no longer lists the run folders of stopped tasks that cannot hold one; the digest's existing outer read limit still bounds the remaining reads.
Tasks created before the activity log's oldest kept entry are still read, since their job entries may have rotated out.
Daemon-routed secret-env jobs record their starts in the same index, so a cancelled task with one still running remains listed.
