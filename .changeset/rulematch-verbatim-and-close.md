---
"tt-project": patch
---

Rule matching now reads only the user's verbatim words, requires change evidence for generic and config/code matches, and no longer treats a duration beside a host or model alias as changing its rule. `ttp rule-gone --msg N --keep WHY` closes a false match with a persistent reason, without counting it as a retired rule.
