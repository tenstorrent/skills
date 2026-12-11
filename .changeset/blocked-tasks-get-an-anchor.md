---
"tt-project": patch
---

A blocked task with no recorded end is anchored by the sweep when its reason or resources name a busy or paused resource (`resource:<name>`) or a machine with a known outage (`until:<its end>`); one with nothing derivable raises a single `unanchored_block` event after 30 minutes, and the blocker sweep and daily review list such blocks by id and age. Follow-up folding no longer counts the shared test aggregator files (`tests/test_<area>.py` over `tests/<area>/*_cases.py`) as a shared file.
