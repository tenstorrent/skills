---
"tt-project": patch
---

model quota: a run cut by GLM's per-minute cap holds that model only until the minute's reset (the hourly bucket is untouched), so a light task's next start takes a Qwen alternate with room at once, and with none waits the minute model-free through the GLM window wait.
