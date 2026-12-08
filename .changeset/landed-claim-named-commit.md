---
"tt-project": patch
---

The landed-claim check verifies the commit a claim's sentence names (a commit URL or a bare hash of the checked repository) instead of the task head, which now stands in only when the sentence names no commit; a commit URL of another repository is left as written. `ttp note` prints one line naming each claim the check changed and why.
