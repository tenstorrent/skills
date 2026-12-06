---
"tt-project": patch
---

`tt-project`: the correction detector no longer tags a message as a repeat because it shares a standing closing line with earlier ones. A closing sentence (on its own line, after the body, or above a short trailer) that at least three earlier messages ended with is left out of the repeat comparison; the substantive text is still compared, so an order said again is tagged.
