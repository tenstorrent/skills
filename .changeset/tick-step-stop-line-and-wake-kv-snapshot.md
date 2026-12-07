---
"tt-project": patch
---

Tick steps: a step stopped at its budget that names no item now reports the code line its stop landed on without charging it the whole step's time, so a loaded host no longer shows one kv read as a multi-minute "slowest call". The coordinator digest build, which holds off a stop until it ends, is named, so the overrun charges it instead of the kv read the stop lands on next. A coordinator wake reads the kv keys it checks (lane state, coordinator session, settled looks, last turn) in one query and passes that snapshot to the routine-lane classifier and the looks digest.
