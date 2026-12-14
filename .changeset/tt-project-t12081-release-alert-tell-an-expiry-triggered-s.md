---
"tt-project": patch
---

`tt-project`:

- Release alert: a selector moved after its stage hold expired reads as an automatic repair, not a replacement
- Release alert: the expiry repair uses up the stage record, so a later older lib/current reads as a replacement again
- Release alert: any expired stage record is used up by the repair; one alert call for both notices
- Release alert: test an expired stage below the harness; one release.unstage for the three record deletes
