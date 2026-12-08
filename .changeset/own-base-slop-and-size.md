---
"tt-project": patch
---

The hand-off de-slop scan, the policy-file diff and the review size gate now share one notion of a task's own base: a branch rebased onto a newer base is measured by its commits past that base, and a task continuing a code task on that task's unlanded head by its commits past that head, and a head that already landed by the commits past the base's tip before it landed. Other tasks' commits no longer send clean work back or count toward its size.
