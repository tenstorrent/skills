---
"tt-project": patch
---

Post-landing checks: each spill attempt now has its own wall cap, 3x the longest recent passing run on that host (at least 10 min, never over the project's checks wall cap), so a hung suite no longer holds the host's slot and machine lock for hours. A spill host's timeout (exit 124) is no longer repeated on another spill host: the claim closes first and the rerun runs here. The push-check test that waited on the host's default check cap now pins it.
