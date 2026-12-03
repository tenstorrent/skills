---
"tt-project": patch
---

`tt-project`: a worker's compact window now estimates its fixed prompt at about 2.7 characters per token (measured on worker prompts), not 4, and uses the task's last run's measured first model call when that is larger (less any coordinator session the run started from), so a large prompt gets a window wide enough not to compact on every tool result.
