---
"tt-project": patch
---

Draft guard: a PATH change in a script counts only where it can reach a gh call. A plain command that changes PATH for itself and names no gh (`env -i PATH=... make test`) no longer makes the rest of the script's gh calls, or calls through `ttp gh-queue run --`, refused. A PATH change on the gh command, one that outlives its command, one fed by a pipe, redirect or expansion, a heredoc body, and any script that defines a function or alias or runs eval or a sourced file still count. Comments no longer count.
