# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A CPU ceiling and a low CPU weight for the commands a worker run starts, so one run cannot starve the
daemons and coordinators of the projects on a shared host (nice does not help across cgroups).

Every worker or reviewer run (runner.supervise) and every job `ttp detach` starts for the daemon runs in a
transient `systemd-run --user --scope` of its own with
CPUQuota (runner.cpu_ceiling_pct of the CPUs the daemon may use, its affinity, per run) and CPUWeight
WEIGHT. The scope sits in SLICE (below) or else app.slice, a sibling of the daemon's service group, and
SLICE too has CPUWeight WEIGHT against the default 100: under contention the daemons and coordinators
(never wrapped) get five times the workers' share. A small shell (SCOPE_SH) starts the scope and stays its
parent, in the run's process group; the scope execs the command in place. The commands a run starts stay in
its scope, detached jobs included. Where systemd-run fails at run time (the scope never starts), that shell
runs the command with no scope at LOW_NICE instead, says why once on
stderr (cpuquota's once-per-reason mark) and never fails the run for it.

All the scopes of all projects on the host sit in one parent slice, SLICE, whose CPUQuota is the account
setting runner.host_cpu_pct (default HOST_PCT, 0 = no shared slice) of the host's cores, so their total
load cannot pass the core count. Check commands the daemon starts stay outside it, at checks.nice under
the checks' own load guard (testslots), so a ceiling never slows the checks that land the workers' work;
those a run or job starts stay in its scope, under its quota, at checks.nice. Device job
scopes, daemons and coordinators are outside it.

Setting: runner.cpu_ceiling_pct, a whole number 1-100 (a share of the host's cores); 0 or false turns it
off. A project that does not set it gets DEFAULT_PCT while the `worker_cpu_ceiling` rollout flag is on for
it (off until a ring arms it), else no ceiling.

Where no scope can limit CPU (no systemd --user manager, the cpu controller not delegated to it, macOS)
the command runs as it was and `label` says "no CPU ceiling" and why; a run never fails for it. Its
processes go to LOW_NICE instead (a run's agent and so all it starts, a detached job; checks keep
checks.nice): where user tasks share one cgroup, per-process nice is what lets the daemons run first. Where
they sit in the root group with scheduler autogroups on, nice works only inside a session, and agents start
every shell command in a session of its own, so each session a run or job starts also goes to LOW_NICE
(keep_low, after_spawn). Neither is a quota: a burst still adds to the load.
Same on every provider: the ceiling sits in the runner, not in a provider's code.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from . import cpuquota

FLAG = "worker_cpu_ceiling"
ENV = "TTP_WORKER_CPU"   # set in a ceilinged run's environment: a job it starts adds no second scope
DEFAULT_PCT = 50
WEIGHT = 20              # CPUWeight of a scope; the daemon's group keeps systemd's default 100
SLICE = "ttpworkers.slice"   # parent of every scope: the host-wide quota (no dash: a dash nests a slice)
HOST_PCT = 85            # default share of the host's cores for all scopes together
LABEL_FILE = "cpu-ceiling.txt"   # in a run's folder: what status shows
LOW_NICE = 19            # nice of a run or job (and its sessions) where no scope holds it
SWEEP_S = 5              # how often keep_low looks for new sessions of a run
PROBE_CACHE_S = 60       # how long _why_not's answer holds
END_ROUNDS, END_GAP_S = 5, 0.05   # end_scope: reads of a scope's processes, and the wait between them
NAME = "ttp-cpu-ceiling"   # SCOPE_SH's $0
LABEL_ENV = "TTP_CPU_LABEL"   # a run's label file, for SCOPE_SH to rewrite should its scope not start
CAP_ENV = "TTP_TASKS_CAP"   # a cap_tasks run's RLIMIT_NPROC value, for SCOPE_SH's fallback (never passed on)
# `sh -c SCOPE_SH NAME <mark> <once file> <fallback nice> <systemd-run options> <command...>`: the scope's
# command first removes the mark, so a mark still there once systemd-run failed means the scope never
# started; the command then runs with no scope, at the fallback nice (0: as it is), the reason said once,
# no longer marked as ceilinged, and a run's label (LABEL_ENV, never passed on) says so. A systemd-run a
# signal ended (the run stopped) runs nothing. With CAP_ENV set, that unscoped command still gets a rough
# task cap (prlimit --nproc, soft and hard, so the command cannot lift it), or says it runs without one.
SCOPE_SH = (f'm=$1 f=$2 n=$3 o=$4 l=${{{LABEL_ENV}-}} p=${{{CAP_ENV}-}}; shift 4; unset {LABEL_ENV} {CAP_ENV}; '
            ': >"$m" 2>/dev/null || exec systemd-run $o -- "$@"; '
            f'systemd-run $o -- sh -c \'{cpuquota.STARTED_SH}\' "$m" "$@"; c=$?; [ -e "$m" ] || exit $c; rm -f "$m"; '
            '[ $c -gt 0 ] && [ $c -lt 128 ] || exit $c; '
            f'w="{cpuquota.NOT_STARTED} (systemd-run exited $c)"; '
            '[ "$(cat "$f" 2>/dev/null)" = "$w" ] || { echo "ttp: $w: the command runs without one" >&2; '
            '{ mkdir -p "${f%/*}"; printf %s "$w" >"$f"; } 2>/dev/null; }; '
            '[ -z "$p" ] || prlimit --nproc="$p" --pid $$ 2>/dev/null || '
            'echo "ttp: the command runs without a task cap (prlimit failed)" >&2; '
            f'unset {ENV}; [ -z "${{TTP_CGROUP+x}}" ] || TTP_CGROUP=$(cat /proc/self/cgroup 2>/dev/null); '
            '[ -z "$l" ] || { echo "no CPU ceiling ($w); lowest CPU priority (nice $n)" >"$l"; } 2>/dev/null; '
            '[ "$n" = 0 ] || { echo "$n" >"/proc/$$/autogroup"; } 2>/dev/null; '
            '[ "$n" = 0 ] || ! command -v nice >/dev/null || exec nice -n "$n" "$@"; exec "$@"')

_probe: tuple[float, str | None] = (0.0, None)


def pct_of(v) -> int | None:
    """A runner.cpu_ceiling_pct value as 0 (off) to 100, or None when it is no number in that range."""
    if v is False:
        return 0
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100:
        return None
    return max(1, int(v)) if v else 0


def setting(raw: dict | None, project: str) -> int:
    """The ceiling in percent of the host's cores for project `project` whose own project.json is `raw`:
    its own runner.cpu_ceiling_pct (0 = off), else DEFAULT_PCT while the rollout flag is on, else 0."""
    runner = (raw or {}).get("runner")
    own = runner.get("cpu_ceiling_pct") if isinstance(runner, dict) else None
    if own is not None:
        return pct_of(own) or 0
    from . import rollout
    try:
        return DEFAULT_PCT if rollout.on(FLAG, project, raw) else 0
    except Exception:   # an unreadable rollout state leaves the ceiling off
        return 0


def problem(v) -> str | None:
    """A config line when runner.cpu_ceiling_pct `v` is no number 0-100."""
    return None if pct_of(v) is not None else (f"runner.cpu_ceiling_pct: {v!r} is not a number 0-100 "
                                               "(a share of the host's cores, 0 off); no ceiling is used")


def host_pct() -> int:
    """Percent of the host's cores all workers' scopes may use together: account runner.host_cpu_pct, 0 = none."""
    from .project import account_value
    v = account_value("runner.host_cpu_pct")
    return HOST_PCT if v is None else (pct_of(v) or 0)


_slice_set: tuple | None = None


def _slice_quota(cores: int, pct: int) -> None:
    """Set the parent slice's CPUQuota (below all the cores) and weight for this boot, once per process and
    value; a failure leaves the old one."""
    global _slice_set
    if _slice_set == (cores, pct):
        return
    try:
        if not subprocess.run(["systemctl", "--user", "set-property", "--runtime", SLICE, f"CPUQuota={max(100, cores * pct)}%",
                               f"CPUWeight={WEIGHT}"], stdin=subprocess.DEVNULL, capture_output=True, timeout=10).returncode:
            _slice_set = (cores, pct)
    except (OSError, subprocess.TimeoutExpired):
        pass


def scope_cgroup(cg: str | None, name: str, sliced: bool) -> str | None:
    """The /proc/self/cgroup line of scope `name` (wrap) started by a process whose line is `cg`, under the
    same systemd --user manager; None where `cg` is no cgroup v2 line under one."""
    parts = cg[3:].split("/") if cg and cg.startswith("0::") and "\n" not in cg else []
    at = next((i for i, x in enumerate(parts) if x.startswith("user@") and x.endswith(".service")), None)
    if at is None:
        return None
    return "0::" + "/".join(parts[:at + 1] + [SLICE if sliced else "app.slice", name + ".scope"])


def _why_not() -> str | None:
    """Why no scope can limit CPU here (cpuquota._systemd), asked at most once a minute."""
    global _probe
    now = time.monotonic()
    if now - _probe[0] > PROBE_CACHE_S or not _probe[0]:
        _probe = (now, cpuquota._systemd())
    return _probe[1]


def _cpus() -> int:
    """The CPUs this process may run on (its affinity: a service pinned to part of the host gets its share
    of those), else the host's count."""
    try:
        return len(os.sched_getaffinity(0)) or 1
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def wrap(argv: list, pct: int, name: str) -> tuple[list, str]:
    """`argv` inside a ceiling scope named `name` at `pct` percent of the host's cores (and the label for
    status), or as it is with a label saying why there is no ceiling. Should the scope not start at run
    time, the command runs without one at LOW_NICE (SCOPE_SH)."""
    if not pct:
        return list(argv), "no CPU ceiling (runner.cpu_ceiling_pct is off)"
    if os.environ.get(cpuquota.GROUP_ENV):
        return list(argv), "no extra CPU ceiling (the command already runs in a CPU-quota group)"
    if why := _why_not():
        return list(argv), f"no CPU ceiling ({why}); lowest CPU priority (nice {LOW_NICE})"
    ceiling, cores, quota, host = _ceiling(pct)
    opts = ["--user", "--scope", "--quiet", "--collect", f"--unit={name}.scope", *ceiling]
    return _in_scope(argv, name, opts, LOW_NICE), (f"{pct}% of {cores} cores (CPUQuota={quota}%, CPUWeight={WEIGHT}"
                                                    + (f"; all workers {host}% of the cores)" if host else ")"))


def _ceiling(pct: int) -> tuple[list, int, int, int]:
    """The systemd-run options of a `pct` CPU ceiling (in SLICE where the host share is on), the cores, the
    quota and the host share."""
    cores = _cpus()
    quota = max(1, round(cores * pct / 100)) * 100
    host = host_pct()
    if host:
        _slice_quota(cores, host)
    return [*([f"--slice={SLICE}"] if host else []), "-p", f"CPUQuota={quota}%", "-p", f"CPUWeight={WEIGHT}"], cores, quota, host


def _in_scope(argv: list, name: str, opts: list, low: int) -> list:
    mark = os.path.join(tempfile.gettempdir(), f"{name}.starting")
    return ["sh", "-c", SCOPE_SH, NAME, mark, str(cpuquota.once_file()), str(low), " ".join(opts), *argv]


def cap_tasks(argv: list, n: int, name: str) -> tuple[list, str | None, str | None]:
    """`argv` in a scope of at most `n` tasks (TasksMax), its cgroup line (end_scope) and None, or `argv`,
    None and why no scope can hold one. Started in a ceilinged run (ENV), the scope keeps that run's ceiling:
    leaving the run's scope must not lift it."""
    if why := cpuquota._systemd("pids"):
        return list(argv), None, why
    cg, why = cpuquota.manager()
    if why:
        return list(argv), None, why
    ceiling = _ceiling(int(pct))[0] if (pct := os.environ.get(ENV)) else []
    opts = ["--user", "--scope", "--quiet", "--collect", f"--unit={name}.scope", "-p", f"TasksMax={n}", *ceiling]
    if not (line := scope_cgroup(f"0::{cg}", name, f"--slice={SLICE}" in opts)):
        return list(argv), None, f"no user@ service in the systemd --user manager's cgroup {cg}"
    return _in_scope(argv, name, opts, 0), line, None


def end_scope(cg: str) -> int:
    """SIGKILL every process left in cap_tasks' scope (`cg`: its /proc/self/cgroup line), whatever its session."""
    d = cpuquota.CGROUP_ROOT / cg.removeprefix("0::").lstrip("/")
    n = 0
    for _ in range(END_ROUNDS):   # a fork between the read and the kill shows in the next read
        try:
            pids = [int(x) for x in (d / "cgroup.procs").read_text().split()]
        except (OSError, ValueError):
            return n
        if not pids:
            break
        n += len(pids)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(END_GAP_S)
    return n


def scoped(argv: list) -> list | None:
    """The systemd-run options of a scoped command (wrap), or None when `argv` is not one."""
    return argv[7].split() if argv[:4] == ["sh", "-c", SCOPE_SH, NAME] and len(argv) > 7 else None


def enter(env: dict, pct: int, name: str, opts: list) -> None:
    """Set `env` for a command in ceiling scope `name` (systemd-run options `opts`): its own checks and jobs
    stay in the scope, and its run's cgroup is the scope now (push._boxed reads it)."""
    env[ENV] = str(pct)
    if cg := scope_cgroup(env.pop("TTP_CGROUP", None), name, f"--slice={SLICE}" in opts):
        env["TTP_CGROUP"] = cg


def unit_name(kind: str) -> str:
    return f"ttp-{kind}-{os.getpid()}-{time.time_ns() % 10**9}"


def _pct(env: dict) -> int:
    """The ceiling of the project in `env` (TTP_PROJECT) for a job, 0 when none applies: also when
    `env` says a ceilinged run already holds it, or the config cannot be read."""
    if env.get(ENV) or not env.get("TTP_PROJECT"):
        return 0
    try:
        from .project import Project
        p = Project(env["TTP_PROJECT"])
        return setting(p.raw_config(), p.name)
    except Exception:
        return 0


def for_command(argv: list, env: dict) -> list:
    """`argv` of a detached job in a ceiling scope when the project in `env` has one, else as it is."""
    pct = _pct(env)
    if not pct:
        return list(argv)
    got = wrap(argv, pct, name := unit_name("job"))[0]
    if (opts := scoped(got)) is not None:
        enter(env, pct, name, opts)
    elif shutil.which("nice"):
        got = ["nice", "-n", str(LOW_NICE), *got]
    return got


def lower(pid: int, nice: int = LOW_NICE) -> str:
    """Put the session `pid` leads at autogroup nice `nice` (never raised): "" when done or already lower,
    else why not (no autogroup here, the process gone)."""
    from . import occupancy
    now = occupancy._autogroup_get(pid)
    if now is None:
        return "no scheduler autogroup"
    return "" if now >= nice else occupancy._autogroup_set(pid, nice)


def _check_nice() -> int:
    """The nice a check command runs at (testslots: checks.nice, 0 when it is false)."""
    from . import testslots
    cfg = testslots._cfg()
    return 0 if testslots.priority_args(cfg) is None else testslots.nice_level(cfg)


def after_spawn(pid: int, argv: list, env: dict, kind: str = "job") -> None:
    """The fallback for a check or job started in a session of its own (`pid` leads it) that no scope holds:
    a job's session goes to LOW_NICE, a check's to its checks.nice. Never raises, so a started command is
    never left behind."""
    try:
        if scoped(argv) is None and _pct(env) and _why_not():
            if nice := LOW_NICE if kind == "job" else _check_nice():
                lower(pid, nice)
    except Exception:
        pass


def lower_tree(root: int, nice: int, done: set) -> int:
    """Lower every session led by `root` or a process under it, once each (`done`); how many are at
    `nice` or lower now."""
    from .jobstop import _proc_table
    tree = _proc_table() or {}
    kids: dict[int, list] = {}
    for pid, (ppid, _, _) in tree.items():
        kids.setdefault(ppid, []).append(pid)
    todo, n = [root], 0
    while todo:
        pid = todo.pop()
        todo += kids.get(pid, [])
        if pid in tree and tree[pid][2] == pid and pid not in done:
            done.add(pid)
            n += not lower(pid, nice)
    return n


def keep_low(child, nice: int, label: Path | None = None) -> None:
    """Runner thread for a run no scope holds: every SWEEP_S, until the agent `child` ends, each session it
    or its commands start goes to autogroup nice `nice`. A process that left the run's tree is not seen.
    With `label`, a scoped run's: only once SCOPE_SH wrote there that its scope did not start."""
    done: set = set()
    while child.poll() is None:
        try:
            unheld = label is None or label.read_text().startswith("no CPU ceiling")
        except OSError:
            unheld = False
        if unheld:
            lower_tree(child.pid, nice, done)
        time.sleep(SWEEP_S)
