---
"tt-project": patch
---

The GLM code-run correctness review now checks changed interfaces through their real callers and requires test trims to preserve assertions and behavior coverage, not just executed lines.

Quota-alternate runs now count in the TT arm's quality, incidents, code accounting and diagnostics even though they are not labeled as GLM model runs; a capacity fallback to a core model stays out of the TT arm.

An earlier advisor log row no longer hides a later shell-cut advisor call with no row when the bounce judge classifies an infrastructure timeout.
