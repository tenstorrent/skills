---
"tt-project": patch
---

An urgent chat message no longer waits for the daemon tick to reach its urgent step. The tick runs its steps one after another, so an urgent message used to wait behind whatever step was running (up to a 300 s long pass, plus the rest of the tick): about 5 minutes in the case reported. A small `urgent-watch` thread now reads new inbound messages every 2 s on its own read-only connection; when one is urgent it cuts the running step (a polite stop for looping steps, a hard stop within 3 s otherwise, without counting it as stuck), and the urgent step runs right after. The turn now starts within about 5 s. A step inside a critical section (a coordinator digest build, whose state writes must finish together) still ends that section first; the digest's main cost, the charter pair lint, is now well under a second.
