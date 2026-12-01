---
"tt-project": patch
---

The GLM guard no longer refuses read-only commands that only name an identity or guard file: a loop that pipes through `tr` or `read`, and a Python dict with a quoted `'TTP_RUN_DIR':` or `'TMPDIR':` key. Writes to those files and every edit of an identity stay refused. The GLM worker prompt now lists the allowed ways to write and when to hand back to Opus, in under 1 KB.
