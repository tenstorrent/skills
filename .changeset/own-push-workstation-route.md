---
"tt-project": patch
---

push --own: on a workstation gh route, an own-branch push to a GitHub origin publishes through the workstation bridge instead of a host credential, skips the remote reads the host cannot make, and names the route when it cannot serve the push; the gh wrapper still refuses `gh auth git-credential`.
