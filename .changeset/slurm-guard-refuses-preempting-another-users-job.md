---
"tt-project": patch
---

guards.slurm: a submit, or an `scontrol update` of a job's ExcNodeList, NodeList, ReqNodeList or Partition, that may start on a node running another user's job in a lower-priority partition that Slurm would preempt is refused, naming the nodes to add to `--exclude`; setup-box's Slurm rules say so.
