---
"tt-project": patch
---

A Codex coordinator session is now compacted after a wake's answer too, not before the next digest. Once the answer is recorded and the session is past its compaction limit, the harness resumes the same session with a one-word turn under a one-token auto-compact limit, reads the rollout's `compacted` record, and retries once on failure; the agent's own switch sits at the ceiling, and the next wake restores from disk. Cursor keeps its harness-requested summary at the wake (it has no compaction switch), and the chat provider keeps no coordinator session, so it has nothing to compact.
