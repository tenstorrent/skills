---
"tt-project": patch
---

`tt-project`: the Slurm guard now checks ownership and state for every listed job before `scontrol` holds, releases, requeues, suspends, resumes or prioritizes it, and fails closed when the queue cannot be read. Placement updates with multiple job ids check each job's current placement for preemption, including repeated `JobId` fields and comma-separated lists.
