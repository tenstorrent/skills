---
"tt-project": patch
---

Access bridge: every line in a bridge service log starts with the local time and its UTC offset (e.g. `2001-02-03T04:05:06-0800`), including the relay's own lines, ssh's messages and the remote command's echoes, so an outage can be dated from the log alone.
