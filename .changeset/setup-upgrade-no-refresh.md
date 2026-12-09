---
"tt-project": patch
---

`tt-project`: `ttp setup --no-refresh` and `ttp upgrade <name> --no-refresh` install and activate the new release without restarting this machine's bridge sessions or kept tunnels, so no connection drops and no other host is reached. Each prints one line saying they were not restarted; they run the new release from their next restart. An upgrade that first refreshes the stable copy passes the flag on to that `ttp setup`. Without the flag nothing changes.
