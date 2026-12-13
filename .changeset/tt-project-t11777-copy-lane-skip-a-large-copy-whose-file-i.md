---
"tt-project": patch
---

`tt-project`:

- Copy lane: skip a large copy whose file is already on the target, and copy it box-to-box from a same-site box that has it
- Copy lane: rename the hash-reuse helper so no module repeats its name
- Copy lane: pre-review fixes (one ssh per host, -R, unreadable files, scp skip, cache test)
