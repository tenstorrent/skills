---
"tt-project": patch
---

`tt-project`:

- ttp copy: a bulk upload that held the bridge slot over its slice yields to waiters and resumes in turn
- root watch: a task's branch is never the project root's home; home is root_branch, else the base branch
- ttp copy: only the longest holder yields, a copy that cannot resume is never sliced, the yield has its own return value
- root watch: harness task branches count, the base branch comes before a learned home, a run's move off a task branch is judged against home
- root watch: a run that leaves the root on the task branch it found is not judged against home
- ttp copy: a copy that ended as its slice did keeps its own exit code; root-home docs name the base branch before a learned one
- ttp copy: the lane's status and one-rsync-run helpers get names no other module uses
