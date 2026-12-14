---
"tt-project": patch
---

`tt-project`:

- claim check: take the run's start from its recorded start; run.json's mtime is only the fallback
- claim check: a run.json rewritten after the outside write still flags it (through the daemon)
