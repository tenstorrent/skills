---
"tt-project": patch
---

`tt-project`:

- Check spill pool entries take a max_load line: no new check starts on that host while its 1-minute load is above it
- max_load: store the checked number; the ranking applies the host's line too (spill-free agrees with pick)
