# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A model-free watch on this project's own host and process tree that stops its own runaway
(Daemon.check_self_watch).
About every EVERY_S the daemon samples the host (load against its cores, processes created per second
from `processes` in /proc/stat, available memory, free disk under the project) and the project's own
process tree: every process whose environment marks it as this project's (procowner.owns_env: its
TTP_PROJECT, else its TTP_RUN_DIR) and the daemon with its own children. They are grouped by run
(TTP_RUN_ID, with TTP_TASK_ID) and counted: processes, spawn rate, CPU cores used and memory (RSS).
A run's spawn rate counts only its own processes the watch sees: pids in its tree first seen at a
sample (against the last one) or in a burst, each counted once, as a rate over the time it watched.
While the host's fork rate (from /proc/stat, which counts every process and thread any user creates)
is at or above the spawn limit, the watch also takes BURST_N quick pid listings over BURST_S (environ
read only for new pids); a run's rate is the higher of its new pids per second since the last sample
and its pids first seen in the burst per second of the burst. The host's fork rate is never shared
out to a run: host churn at or above the spawn limit that the runs' own counted rates do not explain
is shown as unattributed churn in the status line, a warning, never a stop; the line then also names the top
forking parent (its pid, rate, tt-project cgroup and command) wherever it lives. Known gap: a run's storm of
processes that each live shorter than the gap between two listings (BURST_S / BURST_N) may be
under-counted, and then shows only as unattributed churn.
A run runs away when, at every sample for WINDOW_S, one limit holds: its spawn rate is at or above
SPAWN_S, its processes at or above PROCS, or the host's load is at least LOAD_X times its cores while
the run uses at least LOAD_SHARE of them. Then the daemon (act()) asks the run's supervisor to stop,
sends TERM to each process group of the run whose members are all this project's own (one with any
other process gets its owned members signalled one by one) and KILL after GRACE_S to what is left; the
kernel drops the flock locks they held and the lock reaper clears their labels. The task gets one
event with the reason and numbers, and the user one notify. The daemon's own group and processes are
never signalled; a fork storm on the host that this project's processes do not account for is only
reported in the line, never acted on.
Leftovers: a process of this project (by its environment, not by tree) that names a task (TTP_TASK) with no
running run, no live detached job or checks of it, no keeper hold and no held lock, and that sits under no such
process and not under the daemon, is ended after LEAK_GRACE_S (Leaks, end_leaks: TERM, KILL after LEAK_TERM_S, one
pid at a time and only while its start time is unchanged). Each end is audited (pid, task, command line, CPU,
age) in an event and the log, and alerted once. Never selected by name, never another project's.
Orphans (leftoverstop.own_orphans, Daemon._self_orphans): a process in this project's own service cgroup whose
project folder is gone, or whose working folder is a deleted test sandbox, with no live run or the daemon
above it, is stopped at once (sandbox) or when it forks at ORPHAN_SPAWN_S or more for two
samples (needs the burst above); TERM, KILL after 5 s, by process group, one low receipt event. A process
holding a device, a device broker's client, or outside the cgroup, is never touched, only reported. `ttp leftover-procs --orphans [--stop]
[--dry-run]` is the same rule by hand.
Broker loops (brokerloop): a run with broker_fast_n jobs that failed within broker_fast_s, or completed within
broker_idle_s, in the last broker_window_s has its task's live detached jobs stopped and one event raised; its
other settings broker_logs.
Settings: config `selfwatch.<key>` (every_s, window_s, spawn_s, procs, load_x, load_share, grace_s,
leak_grace_s, leak_term_s, orphan_spawn_s, act), else env TTP_SELFWATCH_<KEY>; 0 turns a limit (leak_grace_s: the leftover reaper) off, act false only reports. The defaults sit
well above a heavy build or test suite (make -j64 starts some hundreds of processes a second and keeps
a few hundred alive; pytest -n 64 a few hundred) and well below a fork storm (thousands a second).
The last snapshot goes to db kv KV; line() is its one line in ttp status, the web app and the
coordinator's Host section, with selfaudit's held machines, installed entries and holdings. Linux only:
without /proc nothing is sampled."""
from __future__ import annotations

import os
import shutil
import signal
import time
from collections.abc import Callable
from pathlib import Path

from . import brokerloop, churnwatch, procowner

PROC = Path("/proc")
KV = "selfwatch"
EVERY_S = 30.0
BREACH_EVERY_S = 10.0   # sampled faster while a limit holds, so a runaway is stopped near WINDOW_S
WINDOW_S = 60.0
SPAWN_S = 1000.0        # new processes per second from one run
BURST_N, BURST_S = 20, 1.0   # pid listings over seconds taken while the host forks at or above SPAWN_S
PROCS = 3000            # live processes of one run
LOAD_X = 2.0            # host load over its cores ...
LOAD_SHARE = 0.5        # ... while the run uses this share of them
GRACE_S = 5.0
LEAK_GRACE_S = 600.0    # a process of an ended task is left this long before it is ended
LEAK_TERM_S = 5.0       # between TERM and KILL for a leftover process
BROKER_FAST_N = 5.0     # broker jobs of one run that failed within BROKER_FAST_S ...
BROKER_WINDOW_S = 600.0  # ... inside this window stop its task
BROKER_FAST_S = 30.0    # a broker job that failed this quickly counts
BROKER_IDLE_S = 3.0     # ... and one that completed this quickly: it found nothing to do
ORPHAN_SAMPLES = 2       # samples in a row an orphan must fork above orphan_spawn_s to be ended
ORPHAN_SHOWN_S = 3600.0  # an orphan receipt stays on the status line this long
ORPHAN_CMD_CHARS = 80
ORPHAN_SPAWN_S = 50.0   # an orphan (leftoverstop.own_orphans) of this project forking this fast for two samples is ended
DEFAULTS = {"every_s": EVERY_S, "window_s": WINDOW_S, "spawn_s": SPAWN_S, "procs": PROCS,
            "load_x": LOAD_X, "load_share": LOAD_SHARE, "grace_s": GRACE_S, "act": True,
            "leak_grace_s": LEAK_GRACE_S, "leak_term_s": LEAK_TERM_S, "broker_fast_n": BROKER_FAST_N,
            "broker_window_s": BROKER_WINDOW_S, "broker_fast_s": BROKER_FAST_S, "broker_idle_s": BROKER_IDLE_S, "broker_logs": brokerloop.LOGS,
            "orphan_spawn_s": ORPHAN_SPAWN_S}
TICK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def settings(cfg: dict | None) -> dict:
    out, conf = dict(DEFAULTS), (cfg or {}).get("selfwatch") or {}
    for k, d in DEFAULTS.items():
        v = conf.get(k, os.environ.get(f"TTP_SELFWATCH_{k.upper()}"))
        if v in (None, ""):
            continue
        if isinstance(d, bool):
            out[k] = v if isinstance(v, bool) else str(v).strip().lower() not in ("0", "false", "no", "off")
        elif isinstance(d, str):
            out[k] = str(v)
        else:
            try:
                out[k] = max(0.0, float(v))
            except (TypeError, ValueError):
                pass
    return out


def _stat(proc: Path, pid: int) -> tuple[int, int, int, int, int] | None:
    """(ppid, pgid, start, cpu ticks, rss bytes) of pid, None once gone."""
    try:
        f = (proc / str(pid) / "stat").read_text().rpartition(")")[2].split()
        return int(f[1]), int(f[2]), int(f[19]), int(f[11]) + int(f[12]), int(f[21]) * PAGE
    except (OSError, ValueError, IndexError):
        return None


def _environ(proc: Path, pid: int) -> dict | None:
    try:
        raw = (proc / str(pid) / "environ").read_bytes()
    except OSError:
        return None   # another user's process, or gone: never ours
    return dict(kv.split("=", 1) for kv in raw.decode(errors="replace").split("\0") if "=" in kv)


def host(proc: Path, base: Path, cores: int) -> dict:
    out: dict = {"cores": cores, "forks": None, "load1": None, "mem_avail_gb": None, "disk_free_gb": None}
    try:
        for line in (proc / "stat").read_text().splitlines():
            if line.startswith("processes "):
                out["forks"] = int(line.split()[1])
        out["load1"] = float((proc / "loadavg").read_text().split()[0])
        for line in (proc / "meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                out["mem_avail_gb"] = round(int(line.split()[1]) / 2**20, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        out["disk_free_gb"] = round(shutil.disk_usage(base).free / 2**30, 1)
    except OSError:
        pass
    return out


class Watch:
    """Samples kept across daemon ticks. step() returns the snapshot, with `runaway`: the runs past a
    limit for the whole window (each once per episode)."""

    def __init__(self, base, proc: Path = PROC, daemon_pid: int | None = None, cores: int | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.base, self.proc, self.sleep, self.clock = Path(base), Path(proc), sleep, clock
        self.daemon_pid = daemon_pid or os.getpid()
        self.cores = cores or os.cpu_count() or 1
        self.env: dict[tuple[int, int], tuple] = {}     # (pid, start) -> (owned, run, task)
        self.last: dict | None = None                   # previous sample: ts, forks, procs {(pid, start): ticks}
        self.since: dict[str, float] = {}               # run -> first sample past a limit
        self.acted: set[str] = set()
        self.procs: dict[int, tuple] = {}               # the last scan (see scan())
        self.parents: dict[int, int] = {}               # parent pid -> pids first seen under it in the last burst
        self.forkers: list[dict] = []                   # the parents forking at 1/s or more in the last sample, fastest first: {pid, spawn_s}
        self.hunt = False                               # set by the daemon while orphans exist: burst at orphan_spawn_s too

    def _whose(self, pid: int, start: int, ppid: int, seen: dict) -> tuple:
        if (pid, start) not in self.env:
            env = _environ(self.proc, pid)
            if pid == self.daemon_pid or (ppid in seen and seen[ppid][0] == "daemon" and not (env or {}).get("TTP_RUN_ID")):
                self.env[(pid, start)] = ("daemon", "daemon", None)
            elif procowner.foreign_env(self.base, env) or (ppid in seen and seen[ppid][1] == "foreign"):
                self.env[(pid, start)] = (None, "foreign", None)   # another project's, and so is all under it
            elif procowner.owns_env(self.base, env):
                self.env[(pid, start)] = ("own", env.get("TTP_RUN_ID") or "other",
                                          env.get("TTP_TASK_ID") or env.get("TTP_TASK"))
            else:
                self.env[(pid, start)] = (None, None, None)
        return self.env[(pid, start)]

    def scan(self) -> dict[int, tuple]:
        """pid -> (owner, run, task, ppid, pgid, start, ticks, rss) of every live process, parents first."""
        try:
            pids = sorted(int(d) for d in os.listdir(self.proc) if d.isdigit())
        except OSError:
            return {}
        out: dict[int, tuple] = {}
        for pid in pids:
            if (st := _stat(self.proc, pid)) is None:
                continue
            ppid, pgid, start, ticks, rss = st
            out[pid] = (*self._whose(pid, start, ppid, out), ppid, pgid, start, ticks, rss)
        return out

    def burst(self, procs: dict) -> tuple[dict, float, dict]:
        """BURST_N pid listings over BURST_S after the sample: (run (None: not this project's) -> pids
        first seen in them, seconds watched, {(pid, start): ticks} of those pids, so the next sample
        does not count them again). environ is read only for pids not seen before."""
        seen: dict[int, tuple] = dict(procs)
        counts: dict = {}
        extra: dict = {}
        self.parents = {}
        t0 = self.clock()
        for _ in range(BURST_N):
            self.sleep(BURST_S / BURST_N)
            try:
                pids = [int(d) for d in os.listdir(self.proc) if d.isdigit()]
            except OSError:
                break
            for pid in pids:
                if pid in seen or (st := _stat(self.proc, pid)) is None:
                    continue
                seen[pid] = self._whose(pid, st[2], st[0], seen)
                counts[seen[pid][1]] = counts.get(seen[pid][1], 0) + 1
                self.parents[st[0]] = self.parents.get(st[0], 0) + 1
                extra[(pid, st[2])] = st[3]
        # The sleeps alone take BURST_S; more only when listing took longer (never a shorter window).
        return counts, max(BURST_S, self.clock() - t0), extra

    def step(self, s: dict, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        h = host(self.proc, self.base, self.cores)
        procs = self.procs = self.scan()
        live = {(pid, v[5]) for pid, v in procs.items()}
        self.env = {k: v for k, v in self.env.items() if k in live}
        prev = self.last or {}
        dt = max(1e-3, now - prev.get("ts", now - 1))
        forks_s = max(0.0, (h["forks"] - prev["forks"]) / dt) if prev.get("forks") is not None and h["forks"] is not None else None
        old = prev.get("procs", {})
        storm = bool(forks_s and s["spawn_s"] and forks_s >= s["spawn_s"])
        watch = storm or bool(self.hunt and s["orphan_spawn_s"] and forks_s and forks_s >= s["orphan_spawn_s"])
        seen_new, burst_s, extra = self.burst(procs) if watch and self.last else ({}, BURST_S, {})
        runs: dict[str, dict] = {}
        for pid, (who, run, task, _pp, pgid, start, ticks, rss) in procs.items():
            if not who:
                continue
            r = runs.setdefault(run, {"run": run, "task": task, "procs": 0, "new": 0, "ticks": 0, "rss": 0, "pgids": set()})
            r["procs"] += 1
            r["rss"] += rss
            r["pgids"].add(pgid)
            r["task"] = r["task"] or task
            r["ticks"] += ticks - old.get((pid, start), 0 if self.last else ticks)
            r["new"] += (pid, start) not in old if self.last else 0
        for r in runs.values():
            r["spawn_s"] = round(max(r["new"] / dt, seen_new.get(r["run"], 0) / burst_s), 1)
            r["cpu"] = round(max(0, r["ticks"]) / TICK / dt, 2)
            r["why"] = _past(r, h, s) if r["run"] != "daemon" else ""
        self.last = {"ts": now, "forks": h["forks"], "procs": {(pid, v[5]): v[6] for pid, v in procs.items()} | extra}
        runaway = []
        for run in list(self.since):
            if not runs.get(run, {}).get("why"):
                self.since.pop(run)
                self.acted.discard(run)
        for run, r in runs.items():
            if r["why"]:
                first = self.since.setdefault(run, now)
                if now - first >= s["window_s"] and run not in self.acted and run != "other":
                    self.acted.add(run)
                    runaway.append(r)
        mine = sum(r["spawn_s"] for r in runs.values())
        tree = {"procs": sum(r["procs"] for r in runs.values()), "spawn_s": round(mine, 1),
                "cpu": round(sum(r["cpu"] for r in runs.values()), 2), "rss_gb": round(sum(r["rss"] for r in runs.values()) / 2**30, 2),
                "runs": len([r for r in runs if r not in ("daemon", "other")])}
        churn = round(forks_s - mine, 1) if storm and forks_s - mine >= s["spawn_s"] else None
        top = max(runs.values(), key=lambda r: (r["spawn_s"], r["procs"]), default=None)
        return {"ts": now, "host": {**h, "forks_s": None if forks_s is None else round(forks_s, 1)}, "tree": tree,
                "top": _public(top) if top else None, "breach": [_public(r) for r in runs.values() if r["why"]],
                "churn": "unattributed" if churn else None, "churn_s": churn,
                "parent": self._parent(procs, old, dt, burst_s) if watch and prev else None,
                "forkers": self.forkers if watch and prev else [],
                "runaway": runaway, "sampled": bool(procs)}

    def _parent(self, procs: dict, old: dict, dt: float, burst_s: float) -> dict | None:
        """The parent that forked most in this sample, whoever's it is: {pid, spawn_s (the higher of its new
        children per second since the last sample and its children first seen in the burst per second of
        it), cgroup (its tt-project unit, None for any other), cmd}."""
        new: dict[int, int] = {}
        for pid, v in procs.items():
            if (pid, v[5]) not in old:
                new[v[3]] = new.get(v[3], 0) + 1
        rate = {pp: max(new.get(pp, 0) / dt, self.parents.get(pp, 0) / burst_s) for pp in new.keys() | self.parents.keys()}
        self.forkers = [{"pid": p, "spawn_s": round(r, 1)} for p, r in sorted(rate.items(), key=lambda kv: -kv[1]) if p > 1 and r >= 1]
        pp = max(rate, key=rate.get, default=None)
        if pp is None or pp <= 1:
            return None
        return {"pid": pp, "spawn_s": round(rate[pp], 1), "cgroup": churnwatch.owner(pp, self.proc),
                "cmd": churnwatch.clean(_cmdline(self.proc, pp, ORPHAN_CMD_CHARS))}


def _past(r: dict, h: dict, s: dict) -> str:
    if s["spawn_s"] and r["spawn_s"] >= s["spawn_s"]:
        return f"{r['spawn_s']:.0f} processes/s (limit {s['spawn_s']:.0f})"
    if s["procs"] and r["procs"] >= s["procs"]:
        return f"{r['procs']} processes (limit {s['procs']:.0f})"
    if s["load_x"] and s["load_share"] and h["load1"] is not None and h["load1"] >= s["load_x"] * h["cores"] \
            and r["cpu"] >= s["load_share"] * h["cores"]:
        return f"host load {h['load1']:.0f} on {h['cores']} cores with {r['cpu']:.0f} cores used by it"
    return ""


def _public(r: dict) -> dict:
    return {k: r[k] for k in ("run", "task", "procs", "spawn_s", "cpu", "why")} | {"rss_gb": round(r["rss"] / 2**30, 2)}


def stop(w: Watch, r: dict, grace_s: float, kill: Callable[[int, int, bool], None] | None = None,
         sleep: Callable[[float], None] = time.sleep) -> dict:
    """TERM, then KILL after grace_s, each of run r's processes this project owns (see the module doc).
    kill(target, sig, group) is os.killpg / os.kill by default. Returns what was signalled."""
    kill = kill or (lambda t, sig, group: (os.killpg if group else os.kill)(t, sig))
    own_pgid = os.getpgid(0) if hasattr(os, "getpgid") else None

    def targets() -> tuple[set[int], set[int]]:
        procs = w.scan()
        mine = {pid for pid, v in procs.items() if v[0] == "own" and v[1] == r["run"] and pid != w.daemon_pid}
        daemon_pgids = {procs[w.daemon_pid][4]} if w.daemon_pid in procs else set()
        groups, singles = set(), set()
        for pgid in {procs[pid][4] for pid in mine}:
            members = {pid for pid, v in procs.items() if v[4] == pgid}
            if members <= mine and pgid not in daemon_pgids and pgid != own_pgid:
                groups.add(pgid)
            else:
                singles |= members & mine
        return groups, singles

    done: dict = {"groups": [], "pids": [], "killed": []}
    for sig in (signal.SIGTERM, signal.SIGKILL):
        groups, singles = targets()
        if sig == signal.SIGKILL and not (groups or singles):
            break
        for t, group in [(g, True) for g in sorted(groups)] + [(p, False) for p in sorted(singles)]:
            try:
                kill(t, sig, group)
            except OSError:
                continue
            if sig == signal.SIGTERM:
                done["groups" if group else "pids"].append(t)
            else:
                done["killed"].append(t)
        if sig == signal.SIGTERM:
            sleep(grace_s)
    return done


def _cmdline(proc: Path, pid: int, n: int = 160) -> str:
    try:
        raw = (proc / str(pid) / "cmdline").read_bytes()
    except OSError:
        return ""
    return " ".join(a for a in raw.decode(errors="replace").split("\0") if a)[:n]


def _uptime(proc: Path) -> float | None:
    try:
        return float((proc / "uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def leftovers(procs: dict[int, tuple], daemon_pid: int) -> dict[int, dict]:
    """pid -> {pid, start, task, run, ticks} of this project's processes that name a task (owner "own",
    a numeric TTP_TASK), never the daemon or a process under it, nor one under another project's process. Whether its task still has a live run is
    decided by the caller (Leaks.step)."""
    out: dict[int, dict] = {}
    for pid, (who, run, task, ppid, _pg, start, ticks, _rss) in procs.items():
        if who != "own" or not str(task or "").isdigit() or pid == daemon_pid:
            continue
        up, hops, foreign = ppid, 0, False
        while up in procs and up != daemon_pid and hops < 64:
            foreign = foreign or procs[up][1] == "foreign"
            up, hops = procs[up][3], hops + 1
        if foreign or (up == daemon_pid and daemon_pid in procs):
            continue   # under another project's process (its own), or a child of the daemon (a push, a check)
        out[pid] = {"pid": pid, "start": start, "task": str(task), "run": run, "ticks": ticks, "ppid": ppid}
    return out


class Leaks:
    """Processes of this project that name a task with no live run (see the module doc), first seen at a
    sample; step() returns those past the grace. Kept across daemon ticks, in memory: a daemon restart
    starts the grace again."""

    def __init__(self, proc: Path = PROC):
        self.proc = Path(proc)
        self.first: dict[tuple[int, int], float] = {}

    def step(self, cand: dict[int, dict], procs: dict[int, tuple], live: set[str], keep: set[str],
             now: float, grace_s: float) -> tuple[list[dict], list[dict]]:
        """(waiting, due): each a list of candidates. A candidate whose task is live or kept (a running
        run, a detached job, a held lock, a keeper) or that sits under such a process is no leftover
        and its clock is dropped."""
        safe = live | keep
        seen: dict[tuple[int, int], dict] = {}
        for pid, c in cand.items():
            up, hops, under = c["ppid"], 0, False
            while up in procs and hops < 64:
                if str(procs[up][2] or "") in safe:
                    under = True
                    break
                up, hops = procs[up][3], hops + 1
            if c["task"] in safe or under:
                continue
            seen[(pid, c["start"])] = c
        self.first = {k: self.first.get(k, now) for k in seen}
        waiting, due = [], []
        for k, c in seen.items():
            (due if now - self.first[k] >= grace_s else waiting).append({**c, "since": self.first[k]})
        return waiting, due


def end_leaks(proc: Path, due: list[dict], term_s: float,
              kill: Callable[[int, int], None] | None = None,
              sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """TERM, then KILL after term_s, each pid of `due` still the same process (its start time unchanged:
    a reused pid is never signalled), singly, never its group. Returns one audit record per pid: pid,
    task, run, args, CPU seconds, age, and `killed` (it needed KILL) or `gone` (it was gone before)."""
    kill = kill or os.kill
    up = _uptime(proc)
    recs: list[dict] = []
    for c in due:
        st = _stat(proc, c["pid"])
        if st is None or st[2] != c["start"]:
            continue
        recs.append({"pid": c["pid"], "start": c["start"], "task": c["task"], "run": c["run"],
                     "args": _cmdline(proc, c["pid"]), "cpu_s": round(st[3] / TICK, 1),
                     "age_s": None if up is None else round(max(0.0, up - c["start"] / TICK)),
                     "killed": False})

    def same(r: dict) -> bool:
        st = _stat(proc, r["pid"])
        return st is not None and st[2] == r["start"]

    for r in recs:
        try:
            kill(r["pid"], signal.SIGTERM)
        except OSError:
            pass
    if recs:
        sleep(term_s)
    for r in recs:
        if same(r):
            try:
                kill(r["pid"], signal.SIGKILL)
                r["killed"] = True
            except OSError:
                pass
    return recs


def leak_text(r: dict) -> str:
    age = "" if r.get("age_s") is None else f", running {r['age_s'] / 3600:.1f} h"
    return (f"pid {r['pid']} of task #{r['task']} (run {r['run']}), {r['cpu_s']:g} s of CPU{age}: "
            f"{r['args'] or '(no command line)'}")


def line(snap: dict | None, now: float | None = None) -> str:
    """One line: host, own tree, and the last runaway stopped within the hour."""
    if not snap or not snap.get("sampled"):
        return ""
    now = time.time() if now is None else now
    h, t = snap["host"], snap["tree"]
    gb = lambda v: "?" if v is None else f"{v:g}"
    out = (f"self-watch: host load {gb(h.get('load1'))} on {h['cores']} cores, {gb(h.get('forks_s'))} new processes/s, "
           f"{gb(h.get('mem_avail_gb'))} GB memory and {gb(h.get('disk_free_gb'))} GB disk free; own tree {t['procs']} "
           f"processes in {t['runs']} run(s), {t['spawn_s']:g}/s spawned, {t['cpu']:g} cores, {t['rss_gb']:g} GB")
    if snap.get("breach"):
        out += "; past a limit: " + ", ".join(f"run {b['run']} ({b['why']})" for b in snap["breach"][:3])
    if snap.get("churn") == "unattributed":
        out += (f"; unattributed churn: {gb(snap.get('churn_s'))} new processes/s on the host that this project's "
                "own counted processes do not explain (reported, not acted on)")
        if (pr := snap.get("parent")) and pr["spawn_s"] >= 1:
            out += (f"; top forking parent pid {pr['pid']} ({pr['spawn_s']:g}/s) in "
                    f"{pr['cgroup'] or 'no tt-project'} cgroup: {pr['cmd'] or '(no command line)'}")
    from .selfaudit import line as audit_line
    if extra := audit_line(snap):   # held machines, installed entries, holdings (selfaudit)
        out += "; " + extra
    if snap.get("leaks"):
        out += (f"; {len(snap['leaks'])} leftover process(es) of ended tasks, ended after "
                f"{snap.get('leak_grace_s', LEAK_GRACE_S):g} s: " + ", ".join(
                    f"pid {x['pid']} (task #{x['task']})" for x in snap["leaks"][:3]))
    if snap.get("leaks_refused"):
        out += "; left alone: " + ", ".join(
            f"pid {x['pid']} (task #{x['task']}: {x['why']})" for x in snap["leaks_refused"][:2])
    for x in [e for e in snap.get("leaks_ended") or [] if now - float(e.get("ts", 0)) < 3600][-2:]:
        out += f"; ended leftover {leak_text(x)}"
    if snap.get("orphans"):
        out += (f"; {len(snap['orphans'])} orphaned process(es) of this project in its own cgroup: " + ", ".join(
            f"pid {x['pid']} ({x['why']})" for x in snap["orphans"][:3]))
    if snap.get("orphans_kept"):
        out += "; orphans left alone: " + ", ".join(f"pid {x['pid']} ({x['why']})" for x in snap["orphans_kept"][:2])
    for x in [e for e in snap.get("orphans_ended") or [] if now - float(e.get("ts", 0)) < ORPHAN_SHOWN_S][-2:]:
        out += f"; ended orphaned pid {x['pid']} ({x['cmd'] or '?'}: {x['why']})"
    last = snap.get("stopped") or {}
    if last and now - float(last.get("ts", 0)) < 3600:
        out += f"; stopped runaway run {last['run']} (task #{last.get('task')}): {last['why']}"
    return out
