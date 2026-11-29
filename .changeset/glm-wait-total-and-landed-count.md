---
"tt-project": patch
---

A task's wait for GLM's window is bounded in total (providers.chat.glm_wait_max_min, default 30) across fallbacks, requeues and daemon restarts, and ready_not_started records a wait inside its bound as a hold with its own ready-wait cause (`glm_window`) while one past it still pages. The spawn watch drops a stale not-yet-raised start after a daemon stop. The logged backlog of done code tasks without a landing counts a change landed through a task that carries it as landed.
