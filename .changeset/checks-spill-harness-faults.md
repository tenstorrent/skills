---
"tt-project": patch
---

`ttp checks` recreates its guarded run scratch before each local staging allocation, and an exception in the spill harness is an environment fault rather than a failed check. The next spill host or local fallback handles that fault as for other host faults; a remote command's own failure still reruns locally.
