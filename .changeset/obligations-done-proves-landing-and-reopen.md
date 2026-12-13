---
"tt-project": patch
---

Obligations: an owner task ending done no longer closes a claim or order whose text names a landing or a branch ('landed', 'pushed', 'is on', 'live', 'on <ref>/<branch>') unless a landed commit is recorded for that owner or an owner filed its own receipt. Until then it stays owed, marked as waiting for the owner's receipt or evidence, and a claim past its due time fails once. A plain deliverable still closes on its owner's done. The coordinator's `obligation` action can now undo a receipt filed by mistake: `key` with `why: "reopen: <why>"`, kept under the obligation's `reopened` log.
