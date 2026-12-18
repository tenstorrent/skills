# Bare metal

A bare-metal box is a machine you ssh to and use directly: no scheduler hands it out. Work in
your own worktree there (`ssh-workflow.md`).

## Pick and check a box

Candidates are boxes the site file routes as `bare` that the charter's "Machines" lets you use.
A held box is off limits until its date; past the date, check the box instead of trusting the
line. Prefer a box not known as unstable.

```
box.py bare check <alias> [--min-free-gb <N>] [--resource <lock>] [--service <unit>] [--json]
```

Read-only. It prints `ssh`, `disk` (free GB under `workdir_root` against the guard), `broker`
(`tt-device-mcp` installed, its service `tt-device-broker` active), `broker queue` (what runs and
queues now: `tt-device-mcp status 0`) and `lock` (`ttp2 lock --probe <alias>-device`).

- Exit 0 ready; 1 a problem (disk, a broker installed but not active, lock not probed); 75 the
  device lock is held: wait, never override; 255 ssh failed. It works as a `ttp2 wait --cmd` check.
- Disk guard: `--min-free-gb`, else the saved `disk_guard` answer (`new-box.md`), else 150 GB;
  0 is off. Work that builds nothing may pass a lower value; a build keeps the guard. Below it,
  do not build there: free your own old worktrees and build trees, or pick another box.

## The device

| Box has | Do |
|---|---|
| An active broker | every device run goes through it: `device-runs.md` |
| A broker installed but not active | report it; do not work around it |
| No broker | `ttp2 lock <alias>-device -- ssh <alias> '<command>'` around each command that touches the device |

- `ttp2 lock --probe <resource>` exits 0 when free, 75 when held. `--wait <seconds>` (default
  3600) is how long to wait for a held lock.
- Never open `/dev/tenstorrent` directly where `TT_VISIBLE_DEVICES` masks it; never unset or
  override the masking.
- A broker job needs a Python env even for a workspace that is not tt-metal: without an env file
  `run-bg` refuses with `Python env not found at <workspace>/tt-metal/python_env`. Set one up per
  the `tt-buddy:run` skill's `skills/run/mcp.md` § Env file (`TT_METAL_HOME`, `PYTHONPATH`,
  `PYTHON_ENV_DIR`).

## Build notes

Building tt-metal is tt-buddy's (`recipes/workspace.md`, `recipes/tt-metal/build.md`, `env.md`,
`test.md`; toolchain, drivers, firmware: `recipes/developer-setup.md`). Also:

- Use ccache: pass `build_metal.sh`'s ccache flag (`build_metal.sh --help`).
- A build tree or `python_env` copied or moved from elsewhere embeds absolute paths: build in
  place, never patch paths.
