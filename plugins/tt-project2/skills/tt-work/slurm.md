# Slurm

Others share the cluster's nodes. Hold a node only while work runs on it.

## Rules

- Submit the whole run as one batch job that ends itself. `--time` is the expected run time plus
  a small margin, never the partition maximum. No `salloc`, no `--no-shell` allocation kept for
  later, no job that waits on a review, a tunnel, a laptop or a human.
- The job script starts every process it needs and kills them all before it exits.
- A pending job in a higher-priority partition preempts lower-priority jobs on every node it may
  use: `--exclude` the nodes running other teams' jobs before you submit or widen a node list.
- The charter may narrow this (which nodes, how long idle first): pass `--allow`, `--min-idle`.

## What is free

`box.py slurm survey` shows it (by hand: `sinfo -N`, `scontrol -o show node`,
`scontrol -o show reservation`).

- Free is plain `IDLE` in no reservation. Not free: `MIXED`, `ALLOCATED`, `COMPLETING`,
  `PLANNED`, any `+DRAIN`, `+RESERVED`, `+MAINT` or `+NOT_RESPONDING` flag, any suffix (`IDLE*`
  not responding, `IDLE~` powered down, `IDLE$` maintenance).
- The partition's `DefaultTime` (`scontrol show partition <p>`) may be short, often an hour:
  always pass `--time`.
- With `PreemptMode=CANCEL` a higher-priority job may end yours: resubmit it.
- Many unrelated nodes with one last busy time, to the second, mean a controller restart, not
  jobs: a `--min-idle` check is then conservative, never unsafe. With accounting on,
  `sacct -N <node>` shows when the last real job ended.

## Chips

With GRES for chips (`Gres=` in `scontrol show node`), request them as the cluster documents.
Without (`Gres=(null)`, `OverSubscribe=EXCLUSIVE`), a job gets a whole node and the partition's
board type decides the chips:

- One chip: a node of the smallest board type with `TT_VISIBLE_DEVICES=0` (or the test's mesh setting).
- Four chips: a 4-chip board, or 4 chips of a larger one (`TT_VISIBLE_DEVICES=0,1,2,3`).
- A whole board: a node of that board type, no device limit.

The site file maps each partition to chips and board. Until measured, leave `chips` out or
`"unknown"`: a job there writes the `/dev/tenstorrent` device count to `job.chips` and logs
`tt-smi -ls`; `status` prints it. Before recording it, count the rows of the "All available
boards" table in `job.log`, not the device entries: a two-chip card (n300) is one device, and a
32-chip node may show 33 entries. Verify a recorded mapping in the first job on each partition.

## box.py slurm

Every command runs on the login node (`slurm.login`) over ssh. `<box>` is the site-file alias.

| Command | What |
|---|---|
| `survey <box> [--partition P] [--min-idle MIN]` | node counts by state, each `IDLE` node with its last busy time and why it is not takeable, reservations |
| `check <box> <node> [--partition P] [--allow A,B] [--min-idle MIN]` | exit 0 only when the node is plain `IDLE`, in no reservation, not a demo or excluded node, and in P |
| `submit <box> --partition P --time T --name NAME --checkout PATH --purpose TEXT --command CMD [--node N] [--devices 0]` | writes `job.sbatch` under `<workdir_root>/runs/<NAME>` (or `--rundir`) and submits it |
| `status <box> <job> [--name NAME]` | the state while the job lives; then `job.rc`, measured chips, the last 20 log lines, the verdict. Exit 2: `squeue` failed, state unknown |
| `verdict <box> <job> --name NAME` | the verdict (below) without reading the log |
| `verify-clean <box> <node> [--ssh]` | exit 0 when no job of yours is on the node; `--ssh` also lists your processes |

- Default: Slurm places the job (`--nodes=1`, without demo and excluded nodes; `--exclusive`
  where the site file marks the partition `exclusive`).
- Where the charter names nodes or an idle minimum: `survey`, then `submit --node N --allow ...
  --min-idle ...`, which checks the node again right before `sbatch --exclusive -w N`.
- The job runs in the checkout in its own process group (`--devices` sets
  `TT_VISIBLE_DEVICES`). On `EXIT`, `TERM`, `INT` or `HUP` it kills the group and writes the exit
  code to `job.rc`. Output goes to `job.log`.

After `submit`:

1. Keep the printed `note:` line (cluster, job, node, start, limit, purpose) for your report.
2. Run the printed `wait:` line (`ttp2 wait --cmd ...`). Its check exits 0 once `squeue` no
   longer lists the job, 1 while it does or `squeue` fails, 255 while ssh fails.
3. `box.py slurm status <box> <job> --name NAME`. `rc 143`: a time limit or preemption sent TERM.
   `rc missing`: SIGKILL before the trap, a node failure, or a job that never started; quote the
   log tail, then resubmit or report. Exit 2: the job may still run; wait again, never resubmit.
4. `box.py slurm verify-clean <box> <node>`.

## Build once, test in parallel

Batch jobs under the same rules, with `--partition --time --name --checkout --purpose` and
optional `--allow` (other nodes are excluded), `--bad-days N`, `--no-container`:

| Command | What |
|---|---|
| `build <box> ... --command CMD` | builds under a lock in the checkout's git dir, records the tree built (`HEAD` plus a checksum of `git diff HEAD`) and skips a tree already built (`build: reused`) |
| `test <box> ... --after JOB --command CMD [--command CMD ...] [--devices D]` | one job per command (`NAME-1`, `NAME-2`, ...), side by side, started once build job JOB succeeded. Exit 96: not the tree built; rebuild |
| `cases <box> ... --cases FILE [--chips N] [--devices D] [--fresh]` | one resumable job over a list of cases |

With `slurm.container_run` in the site file the three run their commands through it, unless
`--no-container`.

`FILE` has one case per line, `<id><TAB><command>`; `#` starts a comment; ids are unique plain
names. The job:

1. checks the node: fewer `/dev/tenstorrent` devices than the partition's chips (or `--chips`), or
   a failing `tt-smi -ls`, marks it bad;
2. runs each case, logs to `<rundir>/cases/<id>.log` and appends
   `PASS|FAIL rc=N <seconds>s <node> <job> | <id>` to `<rundir>/results.tsv`;
3. skips cases already in `results.tsv`: the same `--name` again carries on after a preemption,
   `--fresh` starts over.

On a bad node it appends `<node> <date> <why>` to `<slurm.state_dir>/bad_nodes.txt` and resubmits
itself without it: at most 3 attempts (exit 98 after a resubmit, 95 when out of attempts).
`verdict` then prints `verdict: resubmitted; ...; resubmitted as job N` and exits 2: follow that
job. New jobs exclude nodes marked bad within `--bad-days` (default 7). By hand, `--exclude` only
nodes `sinfo -p <partition>` lists: sbatch refuses a job that excludes an unknown node.

## Verdict

From the job's state (`sacct`, else `scontrol`), `job.rc` and the end of `job.log`: a first line
like `verdict: failed at step test; rc 1; FAILED`, then the pytest summary, the failed test ids
and at most 5 distinct error lines.

- `passed`, `failed`, `timeout`, `cancelled` or `unknown`. The step comes from the job scripts'
  `==> <step> start` and `==> <step> done rc=N` lines.
- Exit 0 passed, 1 otherwise, 2 while the job runs or nothing is known.
- Read the verdict first; open `job.log` or a case's log only for what it does not answer.

## Cluster facts

- Accounting may be off (`AccountingStorageType=accounting_storage/none` in `scontrol show
  config`): `sacct` fails, `scontrol show job` works only until shortly after the job ends, and
  `job.rc` and `job.log` are then the only record.
- A node's local disk, `/tmp` and `/dev/shm` may be wiped when a job starts or ends, and the
  login node's home may be a local disk the nodes do not see: keep checkout, build tree and
  logs under `workdir_root`.
- ssh to a compute node is often allowed only during your own allocation; `verify-clean` then
  says it cannot check processes: say so in your report. Use `--ssh` only where the site allows
  ssh to nodes at any time.
- A submitted job keeps running while the login route is down (`ssh-workflow.md`).
