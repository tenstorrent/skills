---
"tt-project": patch
---

The draft-PR size guard counts a branch's added lines against the repository the PR targets: the remote that
`--repo` names, else the branch's upstream or push remote, else gh's default repo, else origin. A checkout whose
origin is a mirror or holds unrelated history no longer reports the whole history as the change's size.
