---
"tt-project": patch
---

`tt-project`: `ttp stats --glm-share` names a reason for every run kept off GLM. A run served by a listed quota alternate or a route fallback (auth, down, model missing, no hand-off) is named by it instead of "unrecorded", and a start no route took that left no reason is named `no route reason` instead of unrecorded. Each capacity-fallback skip records at the start how long until GLM had room (`window_s`; left out when that cannot be told), and the report reads it back, so a skip taken while GLM had room shows up in the text and in the JSON (`room`). Runs a listed quota alternate served now count under the GLM capacity fallback or `quota split` instead of person, bounce, deep or device, so the daily review's hours per rule move.
