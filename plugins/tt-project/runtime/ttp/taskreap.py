# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Records kept in a task's name, released once the task ended (model-free, on the daemon tick).

Two records name a task rather than a live process, so the lock reaper (lockreap: a dead holder pid)
never frees them:
- a reservation (`<lock>.reserved`, locks.reserve): dispatch reserves an exclusive resource for a ready
  task so new `ttp lock` commands wait. It lapses after locks.RESERVE_STALE_S unless refreshed; this
  removes it at once, and removes one whose keeper died or whose expiry passed (locks.orphaned) or that
  an open task no longer needs (unneeded: its `exclusive:` label was removed, or it left the queue).
- a device-queue job (`ttp devq submit`): queued or running on a device runner's host under the task's
  id. Nothing else drops it when the task ends: it keeps the device until it ends or times out. Each
  submit records it here (LEDGER), and the sweep asks the runner's host to drop the task's jobs
  (`devq.py drop`): a queued one ends `cancelled` before it starts, a running one is stopped and ends
  `cancelled`, so `ttp devq probe` still answers.

A task's records are released once it is cancelled, failed, exhausted or done, no run of it is live
(runs.status 'running': the daemon marks a dead run lost, so a daemon restart reaps the rest on its
first sweeps) and its state is at least GRACE_S old, so a run still starting or a task requeued at once
keeps them. A task with a device job an open task's hand-off names (its id in its result), or a done task
whose own hand-off names one (a `continue:` follow-up, as jobstop.HANDED_OFF keeps detached jobs), keeps its
jobs. A running job is released only once the host says its runner honours the drop (devq.CAN_CANCEL): one
started before that (old code, still running until idle_exit_s) leaves the ledger entry, asked again after
RETRY_S, with no alert.
sweep returns each released record once; the daemon logs it and sends one low alert.

Gaps: a device job queued before submit recorded its project has no ledger entry and is never dropped
here; a host that does not answer is asked again after RETRY_S.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import hold, locks
from .project import durable_write

ENDED = ("cancelled", "failed", "exhausted", "done")
GRACE_S = 120          # a task that ended this recently keeps its records (a run still starting)
SWEEP_EVERY_S = 60
RETRY_S = 600          # a runner host that failed to answer is asked again after this
HOST_CALLS = 3         # host calls per sweep at most, so a slow host never stalls a tick long
LEDGER = "devq-jobs"   # state/devq-jobs/<runner>/<job>.json, written by `ttp devq submit`


def record_job(p, runner: str, spec: dict) -> None:
    """Note a submitted device job, so its task's end drops it. Best effort: a submit never fails here."""
    if not str(spec.get("task") or "").isdigit():
        return
    try:
        d = p.state / LEDGER / runner
        d.mkdir(parents=True, exist_ok=True)
        durable_write(d / f"{spec['id']}.json", json.dumps({"runner": runner, "job": spec["id"],
                                                           "task": int(spec["task"]), "ts": time.time()}))
    except (OSError, KeyError, ValueError):
        pass


def ended(db, tid: int, now: float, grace_s: float = GRACE_S) -> dict | None:
    """The task row when it ended at least grace_s ago with no live run, else None."""
    t = db.one("SELECT id, status, updated, result FROM tasks WHERE id=?", (tid,))
    if not t or t["status"] not in ENDED or now - float(t["updated"] or 0) < grace_s:
        return None
    if db.one("SELECT id FROM runs WHERE task=? AND status='running' LIMIT 1", (tid,)):
        return None
    return t


def _ended_why(t: dict) -> str:
    return f"the task is {t['status']} with no live run"


def unneeded(p, cfg: dict, tid: int, lock: str, r: dict, path: Path) -> str:
    """Why open task `tid` no longer needs reservation record `r` of `lock` at `path`: it no longer holds
    the resource exclusively, or it left the queue with no live run or detached job; "" while its own run
    waits for the slot in it (runner.py), its urgent lock yield wants it (check_lock_yield) or it may still
    start on it."""
    from . import jobstop, preempt
    from .daemon import _exclusive
    t = p.db.one("SELECT status, labels FROM tasks WHERE id=?", (tid,))
    if not t or t["status"] in ENDED:
        return ""
    live = {str(x["id"]) for x in p.db.q("SELECT id FROM runs WHERE task=? AND status='running'", (tid,))}
    y = locks.reservation_record(preempt.yield_path(path.parent, lock))
    if str(r.get("run")) in live or (y.get("project") == p.name and y.get("for_task") == tid):
        return ""
    if lock not in {locks.canonical(cfg, x) for x in _exclusive(t)}:
        return "the task no longer holds it exclusively"
    if t["status"] != "queued" and not live and not jobstop.task_job_count(p, tid):
        return _ended_why(t)
    return ""


def reservations(p, cfg: dict, dirs: list[Path], now: float, grace_s: float = GRACE_S) -> list[dict]:
    """Remove each reservation in `dirs` held for a task of this project that ended, that an open task no
    longer needs (unneeded; quiet), or whose keeper is gone or whose expiry passed (locks.orphaned; quiet
    while the task is open): another project's reservation is never touched."""
    out = []
    for d in dirs:
        try:
            marks = sorted(Path(d).glob("*.reserved"))
        except OSError:
            continue
        for path in marks:
            r = locks.reservation_record(path)
            name = path.name[:-len(".reserved")]
            who = str(r.get("holder") or "")
            tid = hold.task_of(hold.label(who, "?"), p.name) if who else None
            if tid is None:
                continue
            quiet = False
            if got := locks.drop_orphan(path, p):
                # The task is still open: the daemon reserves for it again if it still needs one (a
                # daemon restart orphans its reservations), so this is logged but not alerted.
                why, quiet = got[1], not ended(p.db, tid, now, grace_s)
            elif locks.reserved_by(path) != who:
                continue
            elif t := ended(p.db, tid, now, grace_s):
                locks.unreserve(path, who)
                why = _ended_why(t)
            elif why := unneeded(p, cfg, tid, name, r, path):
                locks.unreserve(path, who)
                quiet = True
            else:
                continue
            if not path.exists():
                out.append({"kind": "resource reservation", "name": name, "task": tid, "why": why, "quiet": quiet,
                            "key": f"{name}:{tid}:{r.get('since')}"})
    return out


def names(text, job: str) -> bool:
    """Whether a hand-off's text names this device job id (a longer id such as <job>2 is not it)."""
    import re
    return bool(re.search(rf"(?<![\w.-]){re.escape(job)}(?![\w.-])", str(text or "")))


def waited_on(db, job: str) -> int | None:
    """An open task whose hand-off names this device job id, else None."""
    for t in db.q("SELECT id, result FROM tasks WHERE status NOT IN (?,?,?,?) AND result LIKE ?",
                  (*ENDED, f"%{job}%")):
        if names(t["result"], job):
            return t["id"]
    return None


def device_jobs(p, runners: dict, call, now: float, grace_s: float = GRACE_S, state: dict | None = None) -> list[dict]:
    """Ask each runner host to drop the jobs of ended tasks in the ledger. call(runner, rc, task, why)
    returns the host's (rc, stdout). `state` keeps the next try per (runner, task) across sweeps."""
    state = state if state is not None else {}
    out, calls = [], 0
    root = p.state / LEDGER
    try:
        entries = sorted(root.glob("*/*.json"))
    except OSError:
        return out
    tasks: dict[tuple, list[Path]] = {}
    for e in entries:
        try:
            rec = json.loads(e.read_text())
            key = (str(rec["runner"]), int(rec["task"]))
        except (OSError, ValueError, KeyError, TypeError):
            e.unlink(missing_ok=True)
            continue
        if key[0] not in runners:
            e.unlink(missing_ok=True)   # the runner is no longer configured: nothing to ask
            continue
        tasks.setdefault(key, []).append(e)
    for (runner, tid), files in tasks.items():
        t = ended(p.db, tid, now, grace_s)
        if not t or state.get((runner, tid), 0) > now:
            continue
        if any(waited_on(p.db, f.stem) for f in files):
            continue   # an open task still waits on one: the host drops all of the task's jobs at once
        if t["status"] == "done" and any(names(t["result"], f.stem) for f in files):
            continue   # its own hand-off names one (a `continue:` follow-up): kept, as jobstop.HANDED_OFF
        if calls >= HOST_CALLS:
            break
        calls += 1
        rc, text = call(runner, runners[runner], str(tid), f"task #{tid} is {t['status']}")
        try:
            dropped = json.loads((text or "").strip().splitlines()[-1]) if rc == 0 else None
        except (ValueError, IndexError):
            dropped = None
        if not isinstance(dropped, list):
            state[(runner, tid)] = now + RETRY_S
            continue
        # A running job on a runner that predates CANCEL keeps running: keep its entry, ask again later.
        kept = {str(j.get("id")) for j in dropped if isinstance(j, dict) and j.get("was") == "running-unsupported"}
        if kept:
            state[(runner, tid)] = now + RETRY_S
        else:
            state.pop((runner, tid), None)
        for f in files:
            if f.stem not in kept:
                f.unlink(missing_ok=True)
        for j in dropped:
            if isinstance(j, dict) and j.get("id") and str(j["id"]) not in kept:
                out.append({"kind": f"device-queue job ({j.get('was', '?')})", "name": f"{runner}/{j['id']}",
                            "task": tid, "why": _ended_why(t), "key": f"{runner}/{j['id']}"})
    return out
