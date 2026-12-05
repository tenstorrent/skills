---
tt-project: patch
---

The per-model quality judge counts only outcomes the model is responsible for. A task is judged by its model's own runs: a failed hand-off, failed checks, a failed review, rework or a needs_opus bounce count as bad. A lost bridge, an in-flight refusal, a harness timeout or wall cap, a quota or pace refusal, an advisor that timed out, and a bounce of a task that talks to a person (a chat reply, or a title or spec that posts to someone) count as neither. A task whose last chat run ended outside the model is not counted unless one of its runs, its review or rework shows the model's own fault.
