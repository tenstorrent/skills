---
"tt-project": patch
---

The pre-review hand-off check asks once, for TT-arm code runs (`worker.handoff_prereview` forces it on or off),
for the callers of each existing function whose signature or body the diff changes, an added test through such a
caller and the files the spec never names; it scans module-level functions and class methods only, reads each file
once, and a git failure or timeout skips it with a note.
