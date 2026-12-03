---
"tt-project": patch
---

The wake gate keeps a wait on a still-running detached job without a model turn in three more cases. A watcher or Jev that times out or gives no answer while the probe still says "not yet" keeps the wait (the skip cap still ends it) instead of waking the model. A probe that composes `ttp detach --check <rc>` with model-free shell tests, or the form the daemon rewrites it to, is recognised as a detached-job wait. A job whose log is quiet is held while its processes' CPU time grows (read from /proc/<pid>/stat only); a job whose process is gone, or whose exit code exists, still wakes or passes at once.
