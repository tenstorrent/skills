---
"tt-project": patch
---

Worker hook: a Bash `timeout` under 1000 is refused with the value meant. The tool reads it in milliseconds, so a timeout given in seconds ended every command at once (exit 143, "timed out after 0s").
