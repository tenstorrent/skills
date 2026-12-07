---
"tt-project": patch
---

Post-landing reader: a finished pytest run with a final summary line and FAILED entries now gives its failing-test list even when failing tests printed FAILED lines and a summary header of their own into their captured output; only pytest's last summary section counts, so the run is no longer called interrupted. Restriction audit: the tool scan skips `.git`, `__pycache__` and `node_modules` folders inside `bin/` and `hooks/` only, not when the project itself sits under a `.git` temp root, as a spill run does. Tests: the spill-host tests tell a remote run from a local one by the fake remote folder, not by words in the temp root; a stale `_open` stub in the chat-bridge pacing test takes the new `left` argument.
