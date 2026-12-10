---
"tt-project": patch
---

The duplicate check and the already-tried check no longer treat tasks that name different machines as one task: number-bearing words in a title compare whole (boxa04 is not nodeb04), and two tasks that both carry resources and not the same ones are never duplicates. `ttp task add` takes `--resources`.
