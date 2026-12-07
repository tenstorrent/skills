---
"tt-project": patch
---

`tt-project`: the stray-worktree sweep no longer removes a worktree that an open task still uses by path. Before
it removes a done or cancelled task's stray worktree, it reads the open tasks' specs and the files in their task
folders (`<project folder>/t<id>/`, where job scripts live). If one names the worktree's path, absolute or
relative to the project folder or root, the worktree is kept and the daemon log says
`kept stray worktree <path>: named by open task #<id> (<file>)`. The sweep checks again each time and
removes it once that task closes. At most 1000 files of up to 1 MB each are read per task, and symlinks are skipped.
