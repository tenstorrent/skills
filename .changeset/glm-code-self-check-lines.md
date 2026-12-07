---
"tt-project": patch
---

GLM arm: a code run is asked in its prompt for three labelled `self_check` lines before it hands off: each "do not" spec line with the diff hunk that shows it holds, the file:line defining every ref, tag, key or symbol it reads or writes, and the whole test file of each touched module with counts. A GLM done hand-off missing them goes back to the same run once and is then accepted; it is not counted as a bounce or a failure.
