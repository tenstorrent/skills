---
"tt-project": patch
---

A code task's done hand-off now runs the tests that cover the modules its diff touches, beyond the
smoke set, before it is accepted: first the tests naming a function the diff removed or renamed, then
those naming a function it changed, then the rest of the tests naming a touched module (in each group the
module's own tests first). The best-ranked tests run on their own first, with plain asserts so collecting a
large test module fits the cap. A test that fails at the head (and again on a rerun where the time allows) goes back to the worker in
the same run through the hand-off refusal, never to review. The run is capped by
`worker.handoff_covering_cap_s` (45 s; 0 turns the gate off), says what the cap skipped and which failures the hand-off named, treats a test
the hand-off names as answered, and never holds a hand-off it cannot run. The code worker prompt also
asks for a look for an existing helper before a new decision function.
