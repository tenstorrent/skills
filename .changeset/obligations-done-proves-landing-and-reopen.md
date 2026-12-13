---
"tt-project": patch
---

Obligations: an owner task ending done no longer closes a claim or order it does not prove. One whose text names a landing or a branch ('landed', 'land', 'pushed', 'is live', 'on <ref>/<branch>') needs a landed commit recorded for that owner; one naming a time it is due by ('by 02:00') needs the owner to have ended by its due; one reopened after its owner ended needs new evidence. An owner's own receipt always proves it. Until then it stays owed, marked as waiting for the owner's receipt or evidence, and a claim past its due time fails once. A plain deliverable still closes on its owner's done. The coordinator's `obligation` action can now undo a receipt filed by mistake: `key` with `why: "reopen: <why>"`, kept under the obligation's `reopened` log.
