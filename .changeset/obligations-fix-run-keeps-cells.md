---
"tt-project": patch
---

The worker run that fixes a failed inline review's findings keeps the cells the work run reported, and the mark that run earned, instead of being marked "cells unreported" when its hand-off repeats none. `ttp obligation show` prints its head line from the obligation itself when the list has none for it.
