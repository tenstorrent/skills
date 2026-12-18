# Shared network storage that survives a reboot

A network filesystem mounted by hand is gone after the next reboot, with the caches and backups
on it. Make the mount persistent, verify it now, and again after the next reboot.

## 1. Answers

`box.py setup questions <alias>` asks `storage`: `none`, or the mount point. A mount point brings
follow-ups; no filesystem, server, path or option is built in.

- `storage.source`, `storage.fstype`: `live` (what is mounted there now, by hand) or typed, such
  as `<server>:/<export>`.
- `storage.options`: `defaults` or typed; `_netdev` (and `nofail` in fstab) are always added.
- `storage.method`: `fstab`, or `systemd` for a filesystem whose client agent service must run
  first; `storage.agent` is then that service's unit name, or `none`.

## 2. Persist

`box.py setup mount <alias>` is a dry run: it prints the root script, the undo and the charter
line. `--run` runs the script with `sudo -n`, then the check below.

- `fstab`: one line `<source> <mount point> <type> <options>,_netdev,nofail 0 0`. `_netdev` waits
  for the network; `nofail` lets the box boot without the mount. `/etc/fstab` is backed up first.
- `systemd`: a `.mount` unit (named by `systemd-escape --path`) that wants and follows
  `network-online.target` and the agent service, `WantedBy=remote-fs.target`.
- It never replaces another fstab entry or unit for the mount point: exit 3, saying what is there.
- Without passwordless sudo on the user's own login nothing changes: give the user the printed
  root script as a step for them (`ttp2 ask`).
- Write the printed line under "Machines" in the project's `CHARTER.md`: the change, the check to
  run after the next reboot, and the undo (it removes only what was added). Never run the undo
  for a mount that is still wanted.

## 3. Verify

Never reboot a shared box only for this.

| `box.py setup mountcheck <alias>` | Checks | Exit |
|---|---|---|
| no flag | `mountpoint -q` and a read (20 s timeout each: a hung mount is a problem, not an ssh failure), the mounted source, the fstab entry or enabled unit. A first pass records the boot id as the baseline | 0 ok, 1 a problem, 124 no answer in time, 255 ssh failed |
| `--rebooted` | the boot id only; usable as a `ttp2 wait --cmd` check | 0 rebooted since the baseline, 1 not yet (also no answer within 40 s, as mid-boot), 255 |
| `--after-reboot` | the mount, once the box rebooted | 0 it came back, 1 no reboot yet, 2 failed after a reboot (or no first check), 124, 255 |

After `--after-reboot`:

- 0: keep the mount and drop its line from `CHARTER.md`.
- 1: nothing to do yet; the baseline stays, so the check proves the next reboot whenever it runs.
- 2: that boot becomes the new baseline, so only the next reboot can pass. Fix the cause (network
  order, the agent service, the options), run `mount --run` again, replace the charter line,
  repeat the checks.
