---
"tt-project": patch
---

ttp bridge: a forwarded ssh agent that stops answering no longer ends the session and drops its reverse forwards. The box-side loop and the relay log the failed `ssh-add -l` exit code once (no keys or paths) and again when the agent answers; `ttp bridge status` shows the agent down meanwhile. The session still ends and redials when ssh or a forward fails.
