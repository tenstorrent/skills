---
"tt-project": patch
---

The claim check no longer flags a past-tense line about a finished task's work as a false status claim. When every status verb of a sentence is past perfect ("task #N had also written ...") or past progressive ("was running"), and the done, cancelled or failed task #N has a run, the sentence is history and is not judged (`claimcheck._history`). One present-tense claim beside it ("#N had pushed it, and #N is running") still makes the sentence a status claim, and a task with no run still fails "had written".
