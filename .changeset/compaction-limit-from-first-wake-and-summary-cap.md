---
"tt-project": patch
---

A coordinator session no longer compacts after every answer when its fixed prompt has grown since its first wake. The compaction point is measured from the first model call of the first wake after a compaction, the same way every wake is sized, and not from the history-only size a compaction reports. The harness's compaction turn also asks Claude Code's `/compact` for a short summary (`coordinator.session.compact_summary_tokens`, default 8000; 0 asks for no limit) that does not carry the previous summary forward, so a compaction rewrites a small summary instead of one that grew with every compaction (sessions whose summary stays near 5,000 tokens have compacted in about a minute). Codex compacts with its own prompt and Cursor's summary keeps its own 4,000-token limit.
