---
"tt-project": patch
---

`tt-project`:

- coordinator cold resumes: compaction under the cold cap, time-weighted cold rate, fixed compact_tokens warning, idle-gap cache refresh
- cache refresh: the idle-gap count in cache_wake_at; named warning interval
- cold cap: a day too quiet to judge falls back to the last five wakes; the compaction target follows the after-answer limit
- cold cap: fall back to the last five wakes whenever the day cannot judge; the restore room reads the wake's own provider
