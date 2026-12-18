# Device runs

## Before the job

- Build on the box, in your own worktree, before the job claims the device. Fetch weights,
  pre-build kernels and test binaries and warm caches the same way. Use the compiler cache.
- Commit first when the result should be reproducible.
- On a Blackhole Galaxy, reset before and after every device run: `galaxy.md`.
- Queue jobs as soon as their inputs exist and do other work while they wait.

## The path to the device

- A device broker (tt-device-mcp): its job CLI or MCP tools (below; the `tt-buddy:run` skill's
  `skills/run/mcp.md`).
- Slurm: a batch job on a node you were allocated (`slurm.md`).
- Neither: `ttp2 lock` around each device command (`bare-metal.md`).

Start the job detached and wait with `ttp2 wait` (`ssh-workflow.md`).

## Broker jobs are preemptable

Queue every job on a broker box as preemptable, so it and a serving workload or another user's
job step aside for each other:

```
tt-device-mcp run-bg --preemptable -t <limit-s> -w <checkout on the box> -- <command>   # prints the job id
tt-device-mcp wait <job-id>        # blocks; exit 0 only when the job completed
tt-device-mcp status [-j <job-id>]
```

- `-t` is at most 1500 s (the broker's hard ceiling). While nobody waits, a job is never stopped
  for time. Past `-t` with a job waiting, it has 60 s to end itself, then its process tree gets
  SIGTERM and 10 s later SIGKILL.
- On SIGTERM close the device and exit 0: the broker then skips its device check and reset. A
  SIGKILL means a device reset and the full check.
- The command reaches the program by `exec` or an `&&` chain, never `...; prog`: a shell left in
  between dies by the signal and the program never sees it.
- Behind another's job (`[PREEMPTABLE <x>min]` in `status`), queue and wait. Never route around
  it or cancel it.
- Never hold the device idle; never `tt-device-mcp lock` it for a session.
- A job that ended `preempted` (`wait` prints `!! PREEMPTED`) or that yielded is resubmitted from
  its checkpoint, never rerun from the start.

## Work longer than the limit

Split it into chunks that each fit the limit, write a checkpoint after each, and submit the next
chunk as its own job once the previous one is done. Better, stop at a step boundary once past
the limit with someone waiting. `scripts/preempt.py` does this (Python 3.8+; put it on the box
with `box.py copy`):

| Use | How |
|---|---|
| In a Python job | `preempt.exit_on_sigterm(cleanup)`; at a step boundary `if preempt.should_yield(started, limit_s):` save the checkpoint, `preempt.mark_yielded()`, exit 0 |
| Around a child | `python3 preempt.py run -- <program> [args]` (forwards SIGTERM; never `subprocess.run` with a timeout) |
| pytest | `PYTHONPATH=<scripts dir> python3 -m pytest -p preempt ...` (SIGTERM ends the session, exit 0) |
| From a shell | `python3 preempt.py waiting [--job <id>]` exits 0 while another job is queued |

`mark_yielded()` writes `.preempt-yielded` in the job's folder (or `$PREEMPT_YIELD_FILE`): when
you find it, resubmit.

## The build stamp

Every reported number carries its stamp. Take it on the box when you queue the job and again
when it ends; say so if it changed.

| Field | Command |
|---|---|
| repo | `git -C <checkout> remote get-url origin` (no credentials) |
| branch, commit | `git -C <checkout> rev-parse --abbrev-ref HEAD`, then `rev-parse HEAD` |
| dirty | `git -C <checkout> diff HEAD \| sha256sum`: a dirty tree is identified by this hash only |
| artifact | `sha256sum <built library or binary>` and its modification time |

Changed C/C++ sources newer than the artifact mean it is stale: rebuild before queueing.

## Results

- Read the exit code and `tail -n 50 <log>` on the box; do not copy whole folders.
- `box.py copy <alias>:<path on the box> <local folder>` and
  `box.py copy <local file or folder> <alias>:<folder on the box>` move job inputs, logs and
  results only; never a checkout or a source tree. rsync when both ends have rsync 3 or later,
  else tar over ssh. The source lands in the destination folder under its own name; `~/` on the
  box is its home. Exit 124 is a timeout (`--timeout`, default 1800 s).
- A wedged device needs recovery before the next job: tt-buddy's `skills/run/recovery.md`; on a
  Blackhole Galaxy, `galaxy.md`.
- A chip drop: an empty holder list at the time of the loss does not prove nothing drove the chip
  (short jobs exit between health probes). Judge it from the system journal and the run output.
- After the last job: leave nothing on the device and release the allocation or reservation at
  once.
