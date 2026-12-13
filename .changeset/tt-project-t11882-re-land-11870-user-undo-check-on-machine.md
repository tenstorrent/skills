---
"tt-project": patch
---

`tt-project`:

- Auto-undo checks the user_undo guard: add and edit refuse an --auto-undo undo that runs a user-ordered change's undo, and the daemon holds a due one, never runs it
- user_undo: scan a literal backslash-n as an escaped n too; refuse --auto-undo on a not-yet-recorded guarded entry; _undo is undo_refusal
- Document the --auto-undo user_undo refusals and the held due undo; say undo_refusal ignores the rule's on/off setting
- Auto-undo checks call one undo_refusal that follows PAUSED; a literal backslash-n is scanned as an escaped n; add/edit/expiry and common-form auto-undo tests
- Auto-undo checks decide a shipped-off rule through ruleguard.enforced
