---
"tt-project": patch
---

The hand-off covering-tests gate now runs the tests under the project's own Python (`worker.handoff_python`
when set, else the repository's venv python, else the daemon's), so a project whose tests need packages only
its venv has no longer sends back correct hand-offs. A collection or setup error is a broken check, noted and
never counted as a failed test. `worker.handoff_covering_cap_s` and `worker.handoff_python` are now accepted
by `ttp config`.
