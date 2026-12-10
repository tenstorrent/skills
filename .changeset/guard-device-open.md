---
"tt-project": patch
---

A run on a broker host (a machine tagged `device`) cannot open a `/dev/tenstorrent` node itself: the Python audit hook refuses the open unless the run is in its own Slurm allocation, the command runs under `ttp lock <device resource>` or `ttp devq` (they strip the device mask record), or an open machine change there has `--allows device`. The refusal names the broker route and the allow command. `ttp guards --selftest device` covers the refusal and the allowed cases, and the worker prompt says to reach chips only through the broker or a Slurm allocation. A symlink to a node, native code that opens it and a scrubbed environment are not covered.
