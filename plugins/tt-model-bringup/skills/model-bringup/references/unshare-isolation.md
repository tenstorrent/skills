# Linux namespace fallback for restricted bring-up

Use this fallback only when a restricted bring-up requires automated Codex multigoal execution,
Docker or Podman is unavailable, the built-in Codex filesystem sandbox cannot start, and the
operator explicitly approves this mode. It is not the ordinary setup for unrestricted work.

The outer isolation must be effective before an inner Codex process uses
`danger-full-access`. That setting then means unrestricted only inside the prepared namespace; it
must never expose the host filesystem directly. Keep the telemetry launcher, prompts, checks and
resume arguments unchanged inside the namespace.

## Required boundaries

- Require Linux user, mount and PID namespaces, Landlock ABI 3 or newer, `setpriv`, and a Codex
  binary whose app-server supports the requested goals. Stop when any requirement is unavailable.
- Use a fresh user, mount and PID namespace with a private procfs. Make mount propagation private.
- Stage only approved inputs, then hide the broad project and home mounts. Expose the curated Git
  checkout read-write; expose the pinned upstream checkout, weights, model-bringup package and
  Codex executable read-only. The original checkout, host home, other workspaces and container
  engine socket must not be visible.
- Give the run a dedicated persistent `CODEX_HOME` inside its ignored artifact directory. Seed only
  the authentication, configuration, enabled-plugin inventory and caches needed for the worker.
  Keep that copy writable because app-server performs state migrations and locking. Never mount the
  host Codex home as the worker's writable state.
- Replace `/tmp`, `/run`, `/dev/shm` and `/var/tmp` with private ephemeral mounts. Redirect model,
  compiler, framework and TT caches into the curated checkout.
- Mask `/dev/tenstorrent` and bind only the operator-assigned device. Permit the required hugepage
  mounts and standard character devices, but do not expose another TT device.
- Before allowing Landlock writes to the private procfs for bubblewrap's dynamic child
  `uid_map`/`gid_map`, bind-remount `/proc/bus`, `/proc/fs`, `/proc/irq`, `/proc/scsi`, `/proc/sys`
  and `/proc/sysrq-trigger` read-only when present. This procfs exception requires explicit operator
  approval; never allow writes to the host procfs.
- Drop the complete capability bounding, inheritable and ambient sets, set `no_new_privs`, then
  apply a Landlock ruleset that handles write, create, remove, rename and truncate operations.
  Allow persistent writes only beneath the curated checkout. Allow private runtime mounts, the
  assigned TT device, required hugepage mounts and standard character devices only as needed.
  Landlock restrictions must be inherited by app-server and every child.

The packaged `scripts/landlock_write_restrict.c` is the write-policy helper. Compile it into the
ignored run directory with warnings treated as errors; do not run a prebuilt binary from an
untrusted location. Pass the child executable as an absolute path. The helper rejects PATH lookup,
canonicalizes the executable path and launches it without a shell; keep that executable on one of
the namespace's approved read-only mounts.

## Gates before live execution

Run the telemetry dry run through the same namespace wrapper, then verify all of the following:

- effective capabilities are zero after the final privilege transition;
- opening a known user-owned file outside the allowlist with `O_WRONLY` is denied, while a probe in
  the curated checkout succeeds;
- the original checkout and host Codex home do not exist in the worker's filesystem view;
- the forbidden parent exposes only the current output tree;
- pinned upstream, weights and packages are read-only;
- exactly one assigned TT device is visible and no unrelated process owns it;
- the dedicated `CODEX_HOME`, multigoal logs and telemetry report are persistent and Git-ignored;
- the live app-server creates a Stage 01 thread and `telemetry/progress.html` continues updating.

Stop instead of widening device or filesystem access when a gate fails. Preserve failed run
directories as infrastructure evidence. Resume with the same namespace policy, dedicated
`CODEX_HOME`, telemetry selection and log directory.
