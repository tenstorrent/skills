---
"tt-project": patch
---

`tt-project`: `ttp stats --glm-share` names a reason for every run kept off GLM. A run served by a listed quota alternate or a route fallback (auth, down, model missing, no hand-off) is named by it instead of "unrecorded", and a start no route took always records a reason. Each capacity-fallback skip records at the start how long until GLM's window opened (`window_s`), and the report reads it back, so a skip taken while GLM had room shows up in the text and in the JSON (`room`).
