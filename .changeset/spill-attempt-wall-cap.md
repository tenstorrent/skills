---
"tt-project": patch
---

Post-landing checks no longer hold a spill host's slot and machine lock for hours, nor starve pre-landing smoke runs. Each spill attempt has its own wall cap: 3x the longest recent passing run of that same command on that host (at least 10 min, never over the project's checks wall cap), so a hung suite ends instead of holding the host. A spill host's timeout (exit 124) is no longer repeated on another spill host: the claim closes first and the rerun runs here. A post-landing run that runs here takes at most the project's test-worker budget less one full run's fewest slots, so a smoke run starts beside it. A project budget wait now names the setting that binds it (the per-project worker ceiling or the pool, not always checks.test_project_slots). The push-check test that waited on the host's default check cap now pins it.
