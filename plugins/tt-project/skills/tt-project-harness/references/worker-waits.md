# Worker waits

A worker that hands off `waiting` on its own job, a driver, GitHub CI, a known sequence of waits,
another project's reply or across a reboot follows these rules. The daemon's side of each (dry runs,
`probe_match` matching, stage counting) is in [model-free-wait-endings.md](model-free-wait-endings.md).

- GitHub CI: `ttp ci --repo <owner/repo> --branch <branch>` (dispatched runs too; or `--run <id>`)
  exits 0 when a job hangs (not via a gh bridge); rerun it on waking, report any `hung:` line (`--no-hang` keeps waiting).
- A gh call held for the workstation (exit 75) answers a read once: keep its output.
- Several steps (build, then device run): chain them in one detached driver script that writes a
  final marker, and point `retry_when` at it. The driver runs with `set -eo pipefail`, never pipes a
  step into tail/head, logs each step's exit code and writes the first non-zero one to the marker
  from an EXIT trap (`trap 'echo $? > "$marker"' EXIT`); size each step's timeout to its tool.
  Retry transient faults (busy device, recovering broker, ssh stall) inside it with
  bounded backoff; fail only on other faults or spent retries.
- Any detached or looping driver reports each refusal, failure and result:
  `ttp progress report <kind> --key <k> "<why>"`.
- Steps left after the wait (a push, a tag move) go in an `on_pass_cmd`, which
  `on_pass.summary` only describes; one needing a run gets no `on_pass`. Once `retry_when`
  passes the daemon runs it model-free from the project root with your HOME (600 s default;
  prefer absolute paths). Exit 0 with a `done` or `needs_review` hand-off in
  `$TTP_RESULT` (else `on_pass`) ends the task; anything else wakes it with the output tail. It may
  use `ttp note` (also `--to`), nothing else that needs a run, and never acts as the user. Make it safe to run twice. A checks pass alone: `ttp checks --result <run dir> --passed`.
- A known sequence of waits (checks, then `landed:#<id>`): list the later ones in `then` (up to 4,
  each may add `on_pass_cmd`, `retry_after_s`); the daemon moves through them model-free.
- The wake gate skips a not-yet (exit 1) probe whose output is unchanged, masking only clock times and durations: a probe that prints progress ('read 2 of 4') wakes a run each time it changes. Print the same line every time and keep progress in a file, or name that line in `probe_match.wait`.
- An exit-0 probe's `probe_match` (`pass`/`fail`/`wait` substrings) and `on_pass` (`{probe_out}` ok) settle clear hits model-free.
- A host reboot wakes a waiting task only when its `retry_when` checks local state a reboot ends (a
  local `detach --check`, `checks --result`, a pid, /tmp or run-dir files) or its detached job wrote
  no .rc; `"survives_reboot": true` keeps it asleep.
- A wait on another project's reply uses retry_when `ttp ack-wait probe --from <project> --hash <id>`
  and on_pass_cmd `ttp ack-wait settle` with the same flags; any other wait on a reply is refused.
  Add `--terminal` to wait for a result, not an acknowledgement or plan, and `--after <note id>` per reply taken.
- Only a local job safe to rerun from the start may use `ttp detach --resumable`: after a reboot
  the daemon restarts it up to `budget.max_job_relaunches` times (default 3).
- After 3 wakes handing back the same `waiting_for` and `retry_when` with no new commit, the task goes
  to the coordinator. `next_step` is never a plan or an "if ... then"; a wake that needs judgment sets
  `wake_tier` standard and no `next_step`.
