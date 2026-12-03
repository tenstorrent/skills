---
"tt-project": patch
---

A Codex coordinator session is now compacted after a wake's answer too, not before the next digest. Once the answer is recorded and the session is past its compaction limit, the harness resumes the same session with a one-word turn under a one-token auto-compact limit, reads the rollout's `compacted` record, and retries once on failure; the agent's own switch sits at the ceiling, and the next wake restores from disk. A Cursor coordinator session is compacted after its answer too: with no compaction switch, the harness resumes the chat with a turn that returns its summary as a `session_note`, saves it and records the compaction, and the next wake restores from disk; a session past the window ceiling with no switch still returns the note at its wake. The chat provider keeps no coordinator session, so it has nothing to compact.

The after-answer compaction turn is a paid run, so it is skipped, with a log line, while the budget gate allows no optional work (red, or past a project or account cap); the agent's own ceiling guards the session meanwhile.
