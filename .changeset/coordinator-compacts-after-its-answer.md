---
"tt-project": patch
---

The persistent coordinator session is no longer compacted at the start of a wake that carries a new digest. For a provider whose CLI runs a compaction prompt on a resumed session (Claude Code), the harness compacts the same session after the answer is recorded, once its context passes the session's compaction limit, before the next wake; the agent's own auto-compaction moves up to a safety ceiling near the window. A failed compaction is retried once and leaves the session as it was. The next wake still leads with the restore from disk. A provider with no compaction prompt keeps the compaction before the answer.
