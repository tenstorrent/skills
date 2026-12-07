---
"tt-project": patch
---

Finishing a run no longer walks every provider session folder inside the daemon loop. Session lookups for Claude Code, Codex and Cursor go to the run's own folder (its working directory's folder, or the session's own days for Codex), including the session's subagent transcripts, so a home with thousands of project folders can no longer stall a tick. A session that is not where its working directory says is searched in the detached scrub job with a time limit, and a durable marker makes a pending scrub resume after a daemon restart, so the secret scrub covers the same files as before. Forking or resuming another run's session now reads it from that run's own folder.
