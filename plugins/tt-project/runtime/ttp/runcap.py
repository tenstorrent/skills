# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Per-task run cap at dispatch, beside chaincap's per-lineage caps: no task loops on its own.

A task whose runs since its last explicit requeue (dispatchguard.EXPLICIT_SOURCES: the coordinator, the
user or a chain continue; never the daemon's or push queue's own requeues) reach `chains.max_task_runs`
(4), or whose last `chains.max_idle_runs` (2) runs each spent money with no progress, is not started again. Daemon retries (a tier up after a failure, a lost or
stalled run, a waiting wake, a restart) all count; runs that never reached the model (FREE) or were preempted for urgent work do not.
A run that handed off `waiting` on its own progress (unblock.classify_wait 'self': its detached checks, a
batch or Slurm job, a planned window) is a step of one try, not a retry: it counts toward
`chains.max_self_waits` (12) instead, so a task mid-gate is not blocked while a fix-and-recheck loop still
ends; a spec-change wake that hands the wait back is also part of that try but is not a self-wait.
The idle rule and the task's budget bound it too.
The max_task_runs and max_self_waits counts restart at the task's last real step (since_step: a done hand-off or progress
filed on an obligation it owns; a commit or artifact alone is no step until the owner files it as evidence), so a wait
filed after a step wakes its task even when older, unrelated runs filled the cap; each done hand-off restarts the count
(max_attempts and the budget still bound that loop); the same
approach failing max_task_runs times with no step since still holds it, and its run_cap event names the owner,
the task's open deliverables and the last receipt.
Progress is a hand-off of done or waiting, or a commit made inside the run (chaincap.code_commits).
The task is blocked, and the coordinator gets one RUN_CAP_EVENT per hold (its requeue and the count's start,
so a second hold after a real step is told too) with a model-free summary:
each run's tier, end, spend and what it handed off, and the last error. The coordinator decides (a new
approach, a narrower spec, cancel); its requeue starts the count again. 0 turns a cap off.
Routine default (routinedefault.py): a task's first cap is only held and listed in the next digest, no
wake; the same task at its cap again wakes the coordinator. A waiting task its retry_when probe woke
(probewake: exit 0) wakes it once per pass even so: its wait is over and only the coordinator can start it."""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import chaincap, obligations, probewake, routinedefault, unblock, waketier
from .db import load_result
from .carry import ROLE as CARRY_ROLE
from .dispatchguard import EXPLICIT_SOURCES, REQUEUED

RUN_CAP_EVENT = "run_cap"
TRIGGER = "task at its run cap"
FREE = ("limit", "auth", "fallback")   # ends that never reached the model: not a run here
PROGRESS = ("done", "waiting")
LINE_CHARS = 160


def limits(cfg: dict) -> tuple[int, int, int]:
    c = cfg.get("chains") or {}
    out = []
    for k in ("max_task_runs", "max_idle_runs", "max_self_waits"):
        try:
            out.append(max(0, int(c.get(k, chaincap.DEFAULTS[k]))))
        except (TypeError, ValueError):
            out.append(chaincap.DEFAULTS[k])
    return out[0], out[1], out[2]


# An ok inline review run of a code task (carry.py) is no try of its task: it counts toward no run cap or rank.
NOT_CARRY_OK = f"NOT (role='{CARRY_ROLE}' AND status='ok' AND task IN (SELECT id FROM tasks WHERE kind='code'))"


def runs(db, task_id: int) -> tuple[list[dict], int]:
    """The task's ended runs since its last explicit requeue, oldest first, and that requeue's event id (0)."""
    last = db.one("SELECT id, ts FROM events WHERE task=? AND kind=? "
                  f"AND source IN ({','.join('?' * len(EXPLICIT_SOURCES))}) ORDER BY id DESC LIMIT 1",
                  (task_id, REQUEUED, *EXPLICIT_SOURCES))
    rows = db.q("SELECT * FROM runs WHERE task=? AND role!='coordinator' AND ended IS NOT NULL AND started>=? "
                f"AND status NOT IN ({','.join('?' * len(FREE))}) AND {NOT_CARRY_OK} ORDER BY id",
                (task_id, float((last or {}).get("ts") or 0), *FREE))
    cut = [float(e["ts"]) for e in db.q("SELECT ts FROM events WHERE task=? AND kind='task_preempted' AND ts>=?",
                                        (task_id, float((last or {}).get("ts") or 0)))]
    # A run stopped to give its slot to urgent work (preempt.py) was not the task's try: it does not count.
    rows = [r for r in rows if not (r["status"] == "shutdown" and any(r["started"] <= t <= r["ended"] + 1 for t in cut))]
    return rows, int((last or {}).get("id") or 0)


def handoff(run: dict) -> dict:
    try:
        return load_result((Path(run["dir"]) / "result.json").read_text()) if run.get("dir") else {}
    except OSError:
        return {}


def _spec_wake(run: dict) -> bool:
    wake = load_result(run.get("note")).get("wake")
    return isinstance(wake, dict) and wake.get("reason") in waketier.JUDGE


def spec_wait(p, task: dict, run: dict) -> bool:
    """Whether a spec-change wake handed the same wait back without a new commit."""
    return handoff(run).get("status") == "waiting" and _spec_wake(run) and committed(p, task, run) is False


def self_wait(run: dict) -> bool:
    """Whether `run` handed off `waiting` on the task's own progress (its checks, job or window)."""
    h = handoff(run)
    return (h.get("status") == "waiting" and not _spec_wake(run)
            and unblock.classify_wait(h)[0] == "self")


def committed(p, task: dict, run: dict) -> bool | None:
    """Whether a code or harness `run` made a commit inside it; None when git (or no `p`) cannot tell. The
    waste ledger reads the same test (waste.py, over_runs)."""
    if task.get("kind") not in ("code", "harness"):
        return False
    try:
        win = [(int(run["started"]), -int(-float(run["ended"]) // 1))]
        return bool(chaincap.code_commits(p, task, wins=win))
    except Exception:
        return None


def idle(p, task: dict, run: dict) -> bool:
    """Whether `run` spent money and made no progress; git unreadable is no proof it made nothing."""
    return (bool(float(run.get("cost_usd") or 0)) and handoff(run).get("status") not in PROGRESS
            and committed(p, task, run) is False)


def filed_steps(db, tid: int) -> list[tuple[float, str]]:
    """What task `tid` filed on an obligation it owns as durable progress, a closing receipt or a delivery
    (a coordinator reply that delivered its key), oldest first. Evidence it already filed once is no second
    step, so a loop that repeats its progress is still a loop."""
    got = []
    for o in obligations._items_view(db):
        mine = (o.get("owners") or {}).get(str(tid))
        got += [(float(e.get("at") or 0), e.get("text")) for e in (mine or {}).get("evidence") or []]
        if (o.get("receipt") or {}).get("task") == tid:
            got.append((float(o["receipt"].get("at") or 0), o["receipt"].get("evidence")))
        if mine is not None and (dv := o.get("delivered")) and not obligations._stale_delivery(db, o, dv):
            got.append((float(dv.get("at") or 0), f"reply #{dv['message']} delivered {o['id']}"))
    seen: set = set()
    fresh = []
    for at, text in sorted(got, key=lambda g: g[0]):
        if text not in seen and at > 0:
            fresh.append((at, str(text or "")))
        seen.add(text)
    return fresh


def step_starts(p, task: dict, rows: list[dict], db=None) -> tuple[list[int], str]:
    """Indexes of `rows` where a new count starts (the first run after each real step), and the last receipt
    ('' when none). A step is a done hand-off, or progress, a receipt or a delivery filed on an obligation the
    task owns: runs that began before it were spent on earlier work. A commit or artifact alone is no step."""
    db = db or getattr(p, "db", None)
    steps = filed_steps(db, task["id"]) if db is not None else []
    at, receipt = steps[-1] if steps else (0.0, "")
    marks = [next((i for i, r in enumerate(rows) if r["started"] > a), len(rows)) for a, _ in steps]
    for i, r in enumerate(rows):
        if handoff(r).get("status") == "done":
            marks.append(i + 1)
            if r["started"] > at:
                receipt = str(handoff(r).get("summary") or receipt)
    return marks, receipt


def since_step(p, task: dict, rows: list[dict], db=None) -> tuple[list[dict], str]:
    """`rows` after the task's last real step (step_starts), and its last receipt."""
    marks, receipt = step_starts(p, task, rows, db)
    return rows[max(marks, default=0):], receipt


def _tries(p, task: dict, rows: list[dict]) -> tuple[int, int, int]:
    """(tries, waits, own waits) among `rows`: waits on the task's own checks, jobs or spec changes are no try."""
    own_waits = sum(1 for r in rows if self_wait(r))
    waits = own_waits + sum(1 for r in rows if spec_wait(p, task, r))
    return len(rows) - waits, waits, own_waits


def why(p, cfg: dict, task: dict, rows: list[dict], db=None) -> str:
    most, nidle, nself = limits(cfg)
    tries, waits, own_waits = _tries(p, task, since_step(p, task, rows, db)[0])
    if most and tries >= most:
        also = f", not counting {waits} waits on its own checks, jobs or spec changes" if waits else ""
        return (f"it already ran {tries} times since its last real step or explicit requeue{also} "
                f"(chains.max_task_runs {most})")
    if nself and own_waits >= nself:
        return (f"it handed off {own_waits} waits on its own checks or jobs since its last real step or "
                f"explicit requeue (chains.max_self_waits {nself})")
    tail = rows[-nidle:] if nidle else []
    if tail and len(tail) == nidle and all(idle(p, task, r) for r in tail):
        return (f"its last {nidle} runs spent ${sum(float(r['cost_usd'] or 0) for r in tail):.2f} with no hand-off "
                f"and no commit (chains.max_idle_runs {nidle})")
    return ""


def summary(task: dict, rows: list[dict]) -> str:
    lines = []
    for r in rows:
        h = handoff(r)
        note = load_result(r.get("note"))
        said = str(h.get("summary") or note.get("error") or note.get("launch_error") or "no hand-off")
        lines.append(f"run {r['id']} ({r.get('effort') or r.get('model') or '?'}): {r['status']}, "
                     f"${float(r['cost_usd'] or 0):.2f}, {h.get('status') or 'none'}: {' '.join(said.split())[:LINE_CHARS]}")
    last = load_result(task.get("result"))
    err = str(last.get("error") or last.get("summary") or task.get("blocked_reason") or "none")
    total = sum(float(r["cost_usd"] or 0) for r in rows)
    return (f"{len(rows)} runs, ${total:.2f}. " + "; ".join(lines)
            + f". Last error: {' '.join(err.split())[:LINE_CHARS * 2]}")


def due(p, cfg: dict, task: dict) -> str:
    """Why `task` is at its run cap now, or '' when it is not; no side effect (check acts on it)."""
    rows, _ = runs(p.db, task["id"])
    return why(p, cfg, task, rows) if rows else ""


def check(p, cfg: dict, task: dict, reason: str = "") -> str:
    """Why `task` must not start (it is blocked and the coordinator told once), or '' when it may.
    `reason`: what `due` already found, so the cap is not worked out twice."""
    db = p.db
    rows, req = runs(db, task["id"])
    if not rows or not (reason := reason or why(p, cfg, task, rows)):
        return ""
    text = summary(task, rows)
    keys = obligations.owned_open(db, task["id"])
    fresh, receipt = since_step(p, task, rows)
    receipt = ' '.join(receipt.split())[:LINE_CHARS] or "none since its last requeue"
    who = f"Owner: the coordinator. Deliverables: {', '.join(keys) or 'none'}. Last receipt: {receipt}."
    pr = passed(task)
    woke = f"Its retry_when probe `{pr['cmd']}` passed (exit {pr['rc']}), so its wait is over, but no run starts. " if pr else ""
    start = len(rows) - len(fresh)   # runs since the requeue before the last real step: each step starts a new hold
    fp = f"{RUN_CAP_EVENT}:{task['id']}:{req}" + (f":{start}" if start else "")
    # Routine default: the first cap only holds it and lists it in the next digest; the same task back wakes.
    quiet = (routinedefault.on(cfg) and not keys   # an owed deliverable is never held silently
             and not db.one("SELECT 1 FROM events WHERE task=? AND kind=?", (task["id"], RUN_CAP_EVENT)))
    with db.tx():
        db.x("UPDATE tasks SET status='blocked', blocked_reason=?, updated=? WHERE id=? AND status='queued'",
             (f"run cap: {reason}"[:500], time.time(), task["id"]))
        if not db.one("SELECT 1 FROM events WHERE fingerprint=?", (fp,)):
            db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,data,status,task) "
                 "VALUES(?,?,?,?,?,?,?,?,?)",
                 (time.time(), f"task:{task['id']}", RUN_CAP_EVENT, fp, "normal",
                  f"{TRIGGER}: #{task['id']} {task['title']}: {reason}. The daemon starts no same-approach retry. "
                  f"{text} {who} {'' if quiet else woke}Decide: requeue it with a new approach or narrower spec, or cancel it.",
                  json.dumps({"reason": reason, "runs": [r["id"] for r in rows],
                              **({"probe_at": pr["at"]} if pr and not quiet else {})}),
                  "handled" if quiet else "queued", task["id"]))
            if quiet:
                routinedefault.record(db, RUN_CAP_EVENT, f"#{task['id']}",
                                      f"held {task['title'][:80]}: {reason}. {text}"[:300],
                                      "requeue it with a new approach or narrower spec, or cancel it")
        # one queued item: a main item filed with this probe pass already says so
        main = db.one("SELECT data FROM events WHERE fingerprint=?", (fp,))
        if pr and (json.loads(main["data"] or "{}").get("probe_at") != pr["at"]) and not db.one(
                "SELECT 1 FROM events WHERE fingerprint=?", (pfp := f"{fp}:probe:{pr['at']:.0f}",)):
            db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,data,status,task) "
                 "VALUES(?,?,?,?,?,?,?,?,?)",
                 (time.time(), f"task:{task['id']}", RUN_CAP_EVENT, pfp, "normal",
                  f"{TRIGGER}: #{task['id']} {task['title']}: its retry_when probe `{pr['cmd']}` passed "
                  f"(exit {pr['rc']}), so its wait is over, but {reason}; the daemon started no run. "
                  f"{who} Decide: requeue it with a new approach or narrower spec, or cancel it.",
                  json.dumps({"reason": reason, "probe": pr["cmd"], "rc": pr["rc"]}), "queued", task["id"]))
    return reason


def passed(task: dict) -> dict | None:
    """The probe run that woke this waiting task when it passed (exit 0), else None."""
    rec = load_result(task.get("result")).get(probewake.KEY)
    return rec if probewake.valid(rec) and rec.get("rc") == 0 else None
