---
"tt-project": patch
---

A detached job from a chat-provider run now gets its own loopback model bridge, supervised inside the job's process group and configured from the run's existing model settings. The bridge remains available after the worker exits and closes when the job finishes or is stopped. Non-chat detached jobs, Claude CLI bridge runs and bench harness arms keep their command unchanged.
