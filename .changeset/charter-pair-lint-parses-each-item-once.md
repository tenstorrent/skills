---
"tt-project": patch
---

The charter pair lint (`restriction_pairs`, run several times per coordinator pass by the quiet gate, the turn gate, the effort triggers and the digest) parsed each item's words and targets once per pair and ran its permit search inside the pair loop. On a charter with about 1,400 Restrictions items one call took about 92 s, so a routine pass overran its budget and an urgent chat message waited behind it for minutes. Each item is now parsed once (`_target` and `restriction_source.bare` are memoized), the permit list is built once, and the same call takes about 0.07 s with identical pairs. An urgent message now starts its turn within seconds on such a charter.
