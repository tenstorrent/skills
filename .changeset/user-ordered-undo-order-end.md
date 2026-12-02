---
"tt-project": patch
---

A machine change recorded with `--user-msg` can now carry the end its user's order named: `ttp machines change
add` and `edit` take `--order-ends "<the user's words>"` with `--order-end-at <time>` or `--order-end-probe
"<read-only cmd>"`. The words must appear in that user message, or the command is refused. The daemon records
the end once its time passes or its probe exits 0, and only then does the guard let a run replay the undo.
Before, the undo of a user-ordered change was refused forever. An `--expires` passing still never lifts it, and
changes not ordered by the user are unchanged.
