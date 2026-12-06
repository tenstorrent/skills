---
"tt-project": patch
---

`ttp status <name> --json --fields tasks,runs,health,gates` builds only the top-level keys asked for, so a script on a loaded host skips the slow parts (budget history, the unacked upstream fixes scan). Health then leaves out the unacked upstream fixes, as plain `ttp status` does without `--verbose`. An unknown or empty field list fails and names the known keys. Plain `--json` output is unchanged.
