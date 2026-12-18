# IRD reservations

IRD reserves a Tenstorrent machine for a set time and gives you ssh into a container on it.
IRD may be deprecated: prefer Slurm where your site has it (`slurm.md`).

- IRD answers only on networks that reach the IRD service (for example the corporate VPN).
- `ird` runs only on the management host; inside a reservation container it allows only
  `list-machines`, `run` and `sync`. So `box.py ird` calls it from this machine
  (`ssh -n -o BatchMode=yes <ird-mgmt-alias> ird ...`).
- Site entry: route `ird` with `ird.mgmt` and `ird.pools` (`site.md`).

## Commands

```
box.py ird list <alias> [--all]          # machines free now (--all: skipped ones and why)
box.py ird reserve <alias> --arch <arch> --timeout <hh:mm:ss> [--pool <pool>] [--machine <m>] [--ssh-port <p>] [--wait <s>]
box.py ird status <alias>                # your reservations, their claims and expiry
box.py ird extend <alias> <id> <minutes>
box.py ird release <alias> <id>          # right after the run
box.py ird release <alias> --stale [--dry-run]
box.py ird reboot <alias> <id>
```

Exit 0 done; 1 refused or failed (the line says why); 130 interrupted; 255 the management host is
unreachable.

## Reserve

- `list` skips machines that are draining, down, failed, in maintenance, pending a reboot
  (`Reboot ASAP`) or busy, and the site file's `excluded_nodes` and `demo_nodes`.
- `--timeout` is the run's expected length plus a small margin.
- By hand, every `ird reserve` flag goes before the arch (`ird reserve --cluster <pool>
  --timeout <t> --no-shell <arch>`): some builds reject a flag after it and silently never reserve.
- The outcome comes from `ird list`, never from `ird reserve`'s exit code (`ird` can exit non-zero
  after the reservation completed, or be cut off): `reserve` diffs your reservations before and
  after and claims the one new reservation before it reports.
  - Non-zero exit with a new reservation: success with a warning. None: failure.
  - ssh dropped (255) and `ird list` stays unreachable: one may have landed; check `status`.
  - Several new ones it cannot tell apart by `--ssh-port` and machine: it claims and releases
    none. Check `status`, retry with `--machine`, release by hand what is yours and unused.
- It prints `reserved <id> machine=<m> port=<p> expires=<time>`: report id and expiry. Use that
  machine: `ird` may place the reservation elsewhere than asked
  (`warning: asked for <A>, ird reserved <B>`). A `--machine` that cannot be mapped to its
  `ird list` name is dropped with a warning.
- `warning: ird: ...` lines (ownership of your home, a skipped CA bundle) are noise.
- `--wait` (default 270 s) caps `ird reserve`. On a timeout, Ctrl-C, SIGTERM or SIGHUP, `reserve`
  claims and releases what landed, then exits 1 (timeout) or 130 (signal). One can still land
  later: check `status` before reserving again.

## Extend

- Only on demand, when a run turns out longer; never from a daemon, hook or timer.
- `extend` adds `<minutes>` and reads the new expiry back from `ird list`; exit 1 when it did not
  move by the minutes asked or cannot be read. (By hand, `ird change-timeout` sets the time
  left; it does not add.)

## ssh to the reservation

`reserve` writes a `Host <machine>` block (`Port`, `ProxyJump <ird-mgmt-alias>`, its own
`UserKnownHostsFile`, `StrictHostKeyChecking accept-new`) to `~/.tt-project2/ird/ssh-hosts`;
`release` removes it. State folder: `$TTP2_IRD_DIR`, else `$TTP2_HOME/ird`, else `~/.tt-project2/ird`.

- `~/.ssh/config` needs `Include ~/.tt-project2/ird/ssh-hosts` at its top. `reserve` says when it
  is missing: ask the user to add it.
- Each reservation is a fresh container with a new host key, even on the same machine and port.
  So each gets its own empty known-hosts file and trusts the first key seen, through the
  authenticated jump host only; a key that changes within the reservation is still refused.
  Never write `~/.ssh/known_hosts`.
- Then work as on any box: `ssh <machine>`, a worktree under `workdir_root` (`ssh-workflow.md`).

## Claims

- `box.py ird` acts only on reservations whose user in `ird list` is you.
- `reserve` writes a claim: project `$TTP2_PROJECT`, stream `$TTP2_WHO`, owner pid, heartbeat. It
  is live while the heartbeat is newer than `--ttl` (default 3600 s) or the owner pid runs.
- `release <id>`, `extend` and `reboot` refuse a reservation with no claim, one claimed by another
  project, and one with a live claim of another stream.
- `release --stale` releases only your reservations with a stale claim of this project; it says
  why it skips the rest.
- A reservation made by hand shows as `no claim` in `status`; nothing here touches it. Release
  it by hand if it is yours.

## Unwedge a machine

First recover the device with tt-buddy's `skills/run/recovery.md`. When that calls for a host reboot:

1. `box.py ird reboot <alias> <id>` schedules a drain-gated reboot that fires once the
   reservation ends, then releases it. Never `ird reboot --force`: it does nothing in a container.
2. Wait a few minutes until the machine is free:
   `ttp2 wait --cmd "box.py ird list <alias> | grep -q '^free <machine> '" --note "<machine> rebooted"`.
3. Re-reserve the same machine and port with the command `reboot` printed.

If it does not come back, or the device still fails, release and reserve another machine.

## End-to-end test

`bash scripts/ird_e2e.sh --dry-run`, then without `--dry-run`: the user runs it where IRD is
reachable. It exercises the whole route once and releases what it claimed; its header lists flags
and steps. Its report goes into the project's chat, not a public place: it names machines.
Exit 0 pass, 1 a step failed, 2 bad usage, 130 interrupted.
