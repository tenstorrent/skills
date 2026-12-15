---
"tt-project": patch
---

`ttp checks` recreates its guarded run scratch before each local staging allocation, and an exception in the spill harness is an environment fault rather than a failed check. The local-environment retry path moves that fault to another spill host or the local fallback without a test-failure or host-failure strike; a remote command's own failure still reruns locally.
