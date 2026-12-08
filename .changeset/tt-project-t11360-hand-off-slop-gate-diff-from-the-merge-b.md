---
"tt-project": patch
---

`tt-project`:

- Own base: a head already on a base is measured from that base's tip before it landed (its reflog), not the old fork point, so a landed hand-off's slop and size count only the commits that landed with it
- Changeset: a landed head is measured from the base tip it landed on
