---
"tt-project": patch
---

`tt-project`: a GLM run that hits the endpoint's per-minute request cap (a quota_exceeded 429 with a minute window, or one resetting within 90 s) now waits for the reset and resends the same call inside the run, up to 300 s of such waits per run, instead of stopping. Hourly or far resets still stop the run. Once a model was refused for its minute cap, the chat bridge paces its calls host-wide under that limit less 2 (shared per-minute counts under a file lock; any counting error lets the call through).
