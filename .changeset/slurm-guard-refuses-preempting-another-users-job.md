---
"tt-project": patch
---

guards.slurm: a submit that may start on a node running another user's job in a lower-priority partition that Slurm would preempt is refused, naming the nodes to add to `--exclude`. An update of the caller's own PENDING jobs uses the narrow owner/state read and, when it changes placement, the partition/preemption read; an unresolved nonliteral job id fails closed with the literal-id form.
