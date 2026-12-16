# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Queue waits over coordinator.queue_wait_escalate_min (default 30, 0: off) become must-act items.

Model-free, each minute (Daemon.check_queue_waits): collect() finds every task of the project waiting on a
queue, cap or admission: a host-wide checks slot (checkcap.state, queued or parked) or its own detached checks
it polls while queued (`ttp checks --result`, or a reason saying so), the push queue (`ttp push`), worker capacity (the next ready
task dispatch holds only because its provider's live worker runs fill every slot it may take; a review held by
its daemon pre-checks waiting for a host slot is a checks wait), a device or other `ttp lock` resource, an outside
batch pool (`ttp pool-wait`, Slurm) or CPU admission (a reason naming admission and CPU or load). An urgent task
waiting on any other probe (its own retry_when or start_when: a detached job, a smoke, a cluster job) is queue
"own": raised at coordinator.queue_wait_escalate_min (default 30 min), at once while a user pause holds one
of its resources, naming the probe's last words and its resources, with routes around it. A live detached job the probe checks
raises nothing; its end, a failed step or a probe with another condition such as a deadline still does. An urgent task whose gate
is only `landed:#<id>` is a dependency on that producer: no wait while the producer is on schedule, else queue "producer", raised
after min(configured mark, 15 min), naming the producer and its state. Each task and queue
waiting past the threshold raises one must-act event (KIND, mustact.py): the queue, its cap and occupancy,
who holds and waits for each place (rewritten each scan while the item is unread, so it names the holders of
the moment it is read), the wait so far, and options() computed from config and host state,
leaving out every route a user pause, a cap the user set or missing config forbids. Restrictions still bind.
A wait whose cause an open task already owns (an active throughput-class mute's owner, or the fix task an earlier
item on the same queue was acted on with) folds into it: one act per queue cause, not per waiting task.
The coordinator acts in that turn (mustact.acted: a config_set, a task_add or task_update naming the item's
key or updating the task, or a reply or notify naming the key and the safety rule that holds it). A task and
queue is one episode (`<task>:<queue>`) from its earliest start, so a start that flips between two sources
never reopens it; it ends when the task closes, an urgent wait changes queue, or GRACE_S passes with no sign
of the wait. Not acted on, it is raised again only
when its cause (queue, resource, host-held, options left) changes or the wait has doubled since the last raise.
A checks wait the host-wide checks slots hold (host_held: no coordinator action lifts it) is raised at normal
and rides along (alerts.RIDE_ALONG). With no option left the user is told once. Once the episode ends its
open events are settled. daily_line() is the daily review's metric.
Each event's data carries `fold` (FOLD): the parts the coordinator's NEW EVENTS joins into one line per queue.
An act on a wait's item with no fix owner also answers its queue's cause (the KV's `answers`: the cap and whether
someone set it, the spill hosts that can take checks, the queue depth): later routine (not urgent, not owed)
waits on that queue and resource under the same cause are counted as covered, not raised, until the cause changes
(cap or slot setting, spill admission, depth down by half), a covered wait passes COVER_X times the answered
wait, or the task becomes urgent or owed. Urgent and owed waits keep their own items; the queue's line names the
covered count. An answered key stays settled across a new episode of its wait (a restarted wait, another run)
under the same rules."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import msgparts, obligations

KIND = "queue_wait"
KV = "queue_wait"   # {"open": {episode: {task, queue, since, opened, seen, acted, raise, ans}}, "hist": [ended], "told": [episode],
#                     "answers": {"<queue>:<res>": {key, cause, depth, wait, at, keys}}}
DEFAULT_MIN = 30.0
PRODUCER_CAP_S = 15 * 60
GRACE_S = 1800.0   # a wait not seen this long ends its episode; a shorter gap is the same wait
HIST_KEEP_S = 7 * 86400.0
HIST_MAX = 300
MAX_RAISE = 3   # new items per scan, so a long queue never floods the coordinator with wakes
COVER_X = 3   # a covered wait past this many times the answered one is raised on its own
FOLD = "fold"   # in event data: {"group", "item", "ctx", "opts"} (coordinator.fold_events)
URGENT_QUEUES = ("own", "producer")   # an urgent task's own probe, and the producer its landing gate waits on
NAMES = {"checks": "checks queue", "push": "push queue", "workers": "worker slots", "device": "device queue",
         "lock": "lock", "pool": "outside batch pool", "cpu": "CPU admission",
         "spill": "busy spill hosts", "own": "its own wait", "producer": "its producer"}
# Words other observations use for a queue, so a mute of one (screen.mutes) matches its waits.
ALIASES = {"checks": ("host-wide checks slot", "checks slot", "checks queue")}


def threshold_s(cfg: dict) -> float:
    try:
        return max(0.0, float((cfg.get("coordinator") or {}).get("queue_wait_escalate_min", DEFAULT_MIN) or 0)) * 60
    except (TypeError, ValueError):
        return DEFAULT_MIN * 60


# A worker's own checks waiting for a slot, as its `ttp checks --result` probe's line says it (cli.checks_result).
# Its checks on a workstation (checkspill.remote_only) waiting for a busy spill host: no checks slot here, so the
# host-wide checks cap is no route (cli._spill_wait).
SPILL_WAIT_RE = re.compile(r"\bttp checks: waiting \([^)]*\) for a busy spill host\b")
CHECKS_WAIT_RE = re.compile(r"\bttp checks: (?:queued|waiting)\b|queued for a host-wide checks slot")


def classify(probe: str, reason: str, device: set | frozenset = frozenset()) -> tuple[str, str] | None:
    """(queue, resource) a waiting task's probe or blocked reason waits on; None for any other wait. The probe
    decides first; the reason only by its own words, never by the daemon's '; next try <time>' tail, which
    every waiting task's reason ends with."""
    from .sweepskip import NEXT_TRY
    pr, r = str(probe or ""), NEXT_TRY.sub("", str(reason or "").strip()).lower()
    if re.search(r"\bttp push\b", pr):
        return "push", ""
    if m := re.search(r"\bttp lock --probe\s+['\"]?([\w.,:/-]+)", pr):
        return ("device" if set(m[1].split(",")) & set(device) else "lock"), m[1]
    if re.search(r"\bttp devq\b", pr):
        return "device", ""
    if re.search(r"\bpool-wait\b|\bsqueue\b|\bsacct\b", pr):
        return "pool", ""
    if SPILL_WAIT_RE.search(r):   # a workstation's checks wait for a busy spill host, holding no slot here
        return "spill", ""
    if re.search(r"\bttp checks\b[^;|&]*--result\b", pr):
        return None if "ttp checks: running" in r else ("checks", "")   # running: holds its slot, no queue wait
    if CHECKS_WAIT_RE.search(r):
        return "checks", ""
    if re.search(r"\badmission\b", r) and re.search(r"\bcpu\b|\bcores?\b|\bload\b", r):
        return "cpu", ""
    return None


def _own_jobs(probe: str, base=None) -> list:
    """The detached-job paths a wait probe checks, resolved from its working directory; [] for any other wait."""
    from pathlib import Path
    from .unblock import wait_probes
    got = wait_probes(probe or "")
    return [Path(base or ".") / rc for rc in got[0]] if got and got[0] and not got[1] else []


def own_job(probe: str) -> bool:
    """Whether a wait probe waits only on the task's own detached jobs (`ttp detach --check`): work in progress."""
    return bool(_own_jobs(probe))


def _live_own_job(probe: str, state: dict | None, since: float, base=None) -> bool:
    """Whether current probe evidence shows only the task's own detached jobs running without a failed step."""
    from . import detach, ends
    current = bool(state) and state.get("probe") == probe and float(state.get("last") or 0) >= since
    jobs = _own_jobs(probe, base)
    if not current or state.get("rc") not in ends.NOT_YET_RCS or not jobs:
        return False
    try:
        return all(detach.state(rc)[0] == "running" and not detach.step_failures(rc) for rc in jobs)
    except (OSError, ValueError):
        return False


def _task_of(label: str, project: str) -> int | None:
    m = re.match(rf"{re.escape(project)} task #(\d+)\b", label or "")
    return int(m[1]) if m else None


def landing_gate(db, t: dict, now: float) -> str | None:
    """How task `t`'s landing-only start gate (`landed:#<id>`) stands: None when its gate is anything else;
    '' when every producer is on schedule (queued, running or in review within its conservative finish: a
    dependency, nobody to page); else the stopped or overdue producer with its state."""
    from . import deadwait, eta
    ids = eta.landing_waits(t)
    if not ids:
        return None
    for x in ids:
        row = db.one("SELECT status FROM tasks WHERE id=?", (x,))
        if not row:
            return f"producer #{x} is missing"
        if row["status"] == "done" and not deadwait.path(db, x, {t["id"]}):
            continue   # deadwait owns a done producer nothing can land
        if row["status"] in ("failed", "cancelled", "blocked"):
            return f"producer #{x} is {row['status']}"
        e = eta.estimate(db, x, now)
        if not (e.get("p90_end") or e.get("end")):
            return f"producer #{x} is {row['status']} with no expected finish"
        if e.get("overrun"):   # estimates count forward from now: only the overrun flag says a run is late
            return f"producer #{x} is {row['status']} past its expected finish"
        # shortcut: a queued producer never flags overrun (its estimate counts forward from now), so one starved
        # behind other work is not paged here
    return ""


def owns_landing_gate(db, cfg: dict, t: dict, now: float) -> bool:
    """True when queue-wait owns task `t`'s start-gate hold, so the daemon's own start-gate pages skip it: its
    gate is a landing gate on a producer on schedule (nothing to page), or a stalled one this scan pages
    (unless queue-wait pages are off, when the daemon's page stays)."""
    gate = landing_gate(db, t, now)
    return gate == "" or bool(gate) and threshold_s(cfg) > 0


def collect(p, cfg: dict, now: float, host: dict | None = None, device: set | None = None,
            hold=None) -> list[dict]:
    """The project's queue waits now: {task, queue, res, since, cap, running, queued}, one per task and queue.
    `hold(task)` is dispatch's own reason a ready task does not start (Daemon._queue_hold): None (it starts),
    {"queue": "workers", "cap", "provider", "why"} (its provider's live worker runs fill every slot it may
    take), {"queue": "checks", "since"} (a review's daemon pre-checks wait for a host checks slot) or any
    other hold (a pause, a lock, the spend gate: their own alarms name those). Only the first ready task
    held by full slots raises a workers wait; a task parked on its own checks or a detached wait runs no
    worker and never counts as a slot holder. A checks wait needs an open task with a live wait record (its
    label queued or parked on the host, its own run's checks waiting for a slot: _checks_waiting, or dispatch's
    hold) while the host queue has someone waiting: finished checks or 0 queued raise nothing."""
    from .db import TERMINAL_TASK_STATES, deferral, load_result
    db, name, out = p.db, p.name, {}
    host = host or {}
    device = set(device or ())
    running = list(host["held"]) if "held" in host else \
        list(host.get("running") or []) + list(host.get("priority") or []) + list(host.get("urgent") or [])
    queued = list(host.get("queued") or []) + [h for h, _ in host.get("parked") or []]
    checks = {"cap": host.get("limit"), "running": running, "queued": queued, "cap_set": bool(host.get("limit_set"))}
    busy = {_task_of(x, name) for x in running}
    marks = None

    def push_marks():
        from . import push
        try:
            return push.running(p)
        except OSError:
            return []

    def add(tid, queue, res, since, info):
        k = (tid, queue)
        if since is None or (k in out and out[k]["since"] <= since):
            return
        row = db.one("SELECT status FROM tasks WHERE id=?", (tid,))
        if row is None or row["status"] in TERMINAL_TASK_STATES:
            return   # a finished task's label left in the host queue: no wait of this project's to unblock
        out[k] = {"task": tid, "queue": queue, "res": res, "since": float(since), **info}

    for h, at in [*zip(host.get("queued") or [], host.get("queued_at") or []), *(host.get("parked") or [])]:
        if (tid := _task_of(h, name)) is not None and at:
            add(tid, "checks", "", at, checks)
    from . import jobstop, progress, unstarted, urgent
    from .coordinator import task_resources
    probes = progress.load(db).get("probes") or {}
    episodes = (db.kv(KV) or {}).get("open") or {}

    def own(t, since, probe):   # an urgent task's wait no queue explains: its probe, its last words and its resources
        if unstarted.TIME_ONLY.match(str(probe or "")):
            return   # a bare clock gate: a planned window, no queue to unblock
        stalled = landing_gate(db, t, now)
        if stalled == "":
            return   # a dependency on a producer on schedule: it lands by itself
        state = probes.get(str(t["id"])) or {}
        previous = episodes.get(f"{t['id']}:own") or {}
        started = min(float(since), float(previous.get("since") or since))
        add(t["id"], "producer" if stalled else "own", ",".join(sorted(task_resources(t))), since,
            {"cap": None, "running": [], "queued": [], "probe": str(probe or "")[:300],
             "says": stalled or str(state.get("reason") or "")[:200],
             "own_job": not stalled and (_live_own_job(probe, state, started, p.root)
                                         or jobstop.waits_on_live_job(p, t, now, str(probe or "")))})

    for t in map(dict, db.q("SELECT * FROM tasks WHERE status='queued'")):
        prev = load_result(t["result"])
        if prev.get("status") != "waiting" or not isinstance(prev.get("waiting_since"), (int, float)) \
                or t["not_before"] is None:
            if urgent.is_urgent(t) and (rec := probes.get(str(t["id"]))) and now - float(rec.get("last") or 0) < 900:
                # its start_when probe still says not yet
                own(t, float(rec.get("first") or now), deferral(t).get("when"))
            continue
        got = classify(prev.get("retry_when") or "", t["blocked_reason"] or "", device)
        if got is None and urgent.is_urgent(t):
            own(t, prev["waiting_since"], prev.get("retry_when") or "")
            continue
        if got and got[0] == "checks" and not (queued and _checks_waiting(p, prev.get("retry_when"))):
            continue   # its checks finished, run or never queued, or the host queue is empty: no slot to wait for
        since = prev["waiting_since"]
        if got and got[0] == "checks":   # from its checks run's arrival, as gatetime's checks to start counts
            d = _run_dir(p, prev.get("retry_when"))
            since = _slot_since(d) or since
        elif got and got[0] == "push":
            marks = push_marks() if marks is None else marks
            if (since := _push_since(p, t["id"], marks, since)) is None:
                continue   # its own push runs: a self-wait, no queue holds it
        if got and not (got[0] == "checks" and t["id"] in busy):
            info = checks if got[0] == "checks" else _holders(db, p, got[0], got[1], cfg, now)
            if not info.pop("live", False):   # a push in its turn, alive and in its time limit: a fair wait
                add(t["id"], got[0], got[1], since,
                    {**info, "dir": str(d)} if got[0] == "checks" and d else info)
    for t in db.ready_tasks():
        got = hold(t) if hold else _config_hold(db, cfg)
        if got is None:
            break   # dispatch starts it: no ready task behind it waits on a slot
        if got.get("queue") == "checks":   # a review held by its daemon pre-checks waiting for a host slot
            if queued:   # 0 queued on the host: the slot is not what holds it
                add(t["id"], "checks", "", got.get("since"), checks)
        elif got.get("queue") == "workers":   # the head of the line: more capacity unblocks every one behind it
            prov = got.get("provider")
            run = db.q("SELECT r.task, t.priority FROM runs r JOIN tasks t ON t.id=r.task WHERE r.role!='coordinator' "
                       "AND r.status='running'" + (" AND r.provider=?" if prov else ""), (prov,) if prov else ())
            last = db.one("SELECT MAX(ended) e FROM runs WHERE task=?", (t["id"],))
            add(t["id"], "workers", "", max(float(t["created"] or now), float((last or {}).get("e") or 0),
                                            float(t["not_before"] or 0)),
                {"cap": got.get("cap"), "cap_why": got.get("why") or "", "queued": [],
                 "running": [f"{name} task #{r['task']} (priority {r['priority']})" for r in run]})
            break
    return list(out.values())


def _run_dir(p, probe) -> Path | None:
    """The run dir a `ttp checks --result <run dir>` probe names; None for any other probe."""
    m = re.search(r"\bttp checks\b[^;|&]*?--result\s+('[^']*'|\"[^\"]*\"|[^\s;|&]+)", str(probe or ""))
    if not m or "$" in m[1]:
        return None
    d = Path(m[1].strip("'\"")).expanduser()
    return d if d.is_absolute() else p.base / d


def _slot_since(d: Path | None) -> float | None:
    """When run dir `d`'s checks arrived in the host checks queue (checks-slot.wait's arrived, the queue place
    a handed-over run keeps, else its since), or None."""
    from . import cli
    try:
        rec = json.loads((d / cli.CHECKS_SLOT_WAIT).read_text()) if d else {}
        v = [x for x in (rec.get("arrived"), rec.get("since")) if isinstance(x, (int, float)) and x > 0]
        return float(v[0]) if v else None
    except (OSError, ValueError, AttributeError):
        return None


def _push_self(p, tid) -> bool:
    """Task `tid` holds a live branch push lock: its own push runs, so it waits on no queue (a self-wait)."""
    from . import locks
    try:
        paths = [x for x in sorted((p.state / "locks").glob("push:*.lock")) if not x.name.startswith("push:run-")]
        recs = locks.holder_records(paths, p)
    except OSError:
        return False
    return any(re.search(rf"\btask #{int(tid)}\b", str(h.get("holder") or "")) for h in recs
               if h.get("alive") is not False and not h.get("stale"))


def _push_since(p, tid: int, marks: list, fallback) -> float | None:
    """When task `tid`'s push entered a queue it still waits in: its push-queue row approved and not yet in a
    batch (the row's created), or its own detached push queued or waiting for the branch push lock (the
    marker's queued or started); `fallback` (its hand-off) when no record of either is left. None while it
    holds the push lock itself: its push runs, a self-wait no queue causes."""
    if _push_self(p, tid):
        return None
    row = p.db.one("SELECT created FROM push_queue WHERE task=? AND status='approved' ORDER BY id LIMIT 1", (tid,))
    at = [float(row["created"])] if row and row["created"] else []
    for m in marks:
        if str(m.get("task")) == str(tid) and m.get("status") in ("queued", "running"):
            v = m.get("queued") or m.get("started")
            if isinstance(v, (int, float)) and v:
                at.append(float(v))
    return min(at) if at else fallback


def _began(p, rec: dict, host: dict) -> bool:
    """Episode `rec`'s run started (or ended): a worker run for a worker-capacity wait, its checks
    holding a host slot or past their slot wait, or its push out of the queue. Its mark closes then,
    not after GRACE_S. An urgent probe wait keeps its episode through the wake run that may re-wait it."""
    from . import cli
    db, tid, q, since = p.db, rec["task"], rec.get("queue"), float(rec.get("since") or 0)
    if q == "workers":
        return bool(db.one("SELECT 1 FROM runs WHERE task=? AND role!='coordinator' AND started>=?", (tid, since)))
    if q == "checks":
        held = list(host["held"]) if "held" in host else [
            *(host.get("running") or []), *(host.get("priority") or []), *(host.get("urgent") or [])]
        d = Path(rec["dir"]) if rec.get("dir") else None
        return any(_task_of(x, p.name) == tid for x in held) or bool(
            d and d.is_dir() and not (d / cli.CHECKS_SLOT_WAIT).exists())
    if q == "push":   # its push holds the branch lock, or its row went into a batch
        return _push_self(p, tid) or bool(db.one(
            "SELECT 1 FROM push_queue WHERE task=? AND status IN ('pushing','pushed') AND updated>=?", (tid, since)))
    return False


def _checks_waiting(p, probe) -> bool:
    """A worker's `ttp checks --result <run dir>` wait has a live record of waiting for a host-wide checks
    slot: no checks.rc yet, its checks process alive (or in a PID namespace this one cannot judge) and its
    checks-slot.wait file present. Read-only (never cli._checks_result, which settles the run). A run whose
    checks finished, run or are gone, or a probe naming no run dir, has none."""
    from . import cli
    if (d := _run_dir(p, probe)) is None:
        return False
    if (d / cli.CHECKS_RC).exists() or not (d / cli.CHECKS_SLOT_WAIT).exists():
        return False
    info = cli._read_checks_pid(d)
    return bool(info) and (cli._checks_alive(info) or cli._checks_elsewhere(info))


def _config_hold(db, cfg: dict) -> dict | None:
    """Without the daemon's dispatch check (Daemon._queue_hold): dispatch's own rule with no budget gate, every
    live worker run against budget.max_parallel_workers. None: a slot is free."""
    cap = int((cfg.get("budget") or {}).get("max_parallel_workers", 6) or 0)
    n = db.one("SELECT COUNT(*) n FROM runs WHERE role!='coordinator' AND status='running'")["n"]
    return {"queue": "workers", "cap": cap} if cap and n >= cap else None


def _holders(db, p, queue: str, res: str, cfg: dict, now: float | None = None) -> dict:
    if queue == "push":
        rows = db.q("SELECT task, status FROM push_queue WHERE status IN ('approved','pushing') ORDER BY id")
        out = {"cap": 1, "running": [f"{p.name} task #{r['task']}" for r in rows if r["status"] == "pushing"],
               "queued": [f"{p.name} task #{r['task']}" for r in rows if r["status"] == "approved"]}
        _push_turns(p, out, time.time() if now is None else now)
        return out
    if queue in ("device", "lock") and res:
        from . import locks
        try:
            held = [h for h in locks.held(p.state / "locks", p) if h.split(":", 1)[0] in res.split(",")]
        except OSError:
            held = []
        return {"cap": None, "running": held, "queued": []}
    return {"cap": None, "running": [], "queued": []}


PUSH_HOLD_LIMIT_S = 4 * 3600.0   # push.CHECK_LIMIT_FLOOR_S: a push turn held longer is overdue, not a fair wait


def _push_turns(p, out: dict, now: float) -> None:
    """Add to push occupancy `out` the pushes that never write push_queue (`ttp push`, detached or not):
    each live holder of a branch push lock as running, with its step and minutes held (`live` while one is
    within PUSH_HOLD_LIMIT_S, so no wait behind it is raised), and each other running detached push
    (push.running) as queued, with its last `ttp push:` log line. The lock and markers are what the
    waiting task's blocked reason reads; a holder whose pid died left the lock free, so it is not counted."""
    from . import locks, push
    try:
        paths = [x for x in sorted((p.state / "locks").glob("push:*.lock")) if not x.name.startswith("push:run-")]
        recs = locks.holder_records(paths, p)
    except OSError:
        recs = []
    pids, labels = set(), []
    for h in recs:
        if h.get("alive") is False or h.get("stale"):
            continue
        pids.add(h.get("pid"))
        labels.append(str(h.get("holder") or ""))
        try:
            held = max(0.0, now - float(h.get("since") or now))
        except (TypeError, ValueError):
            held = PUSH_HOLD_LIMIT_S + 1   # an unreadable start: counted, never trusted as within its limit
        step = f"step {h['step']}, " if h.get("step") else ""
        out["running"].append(f"{p.name} {h.get('holder') or 'a push'} ({step}held {held / 60:.0f} min)")
        out["live"] = out.get("live") or held <= PUSH_HOLD_LIMIT_S
    try:
        marks = push.running(p)
    except OSError:
        marks = []
    for m in marks:
        if m.get("status") != "running" or (m.get("pid") is not None and m.get("pid") in pids):
            continue
        if m.get("id") and any(str(m["id"]) in x for x in labels):   # a batch's run lock: the holder's own
            continue
        last = next((x for x in reversed(push._detach_log_tail(m.get("log"), 40).splitlines()) if x.startswith("ttp push:")), "")
        out["queued"].append(f"{p.name} {'task #' + str(m['task']) if m.get('task') else 'push'} "
                             f"(push {m.get('id')}{': ' + last[:160] if last else ''})")


def spill_ready(p, cfg: dict) -> tuple[list[str], list[str]]:
    """(the spill hosts that can take checks now, why each other one cannot): allowed for this project's checks
    and not paused here or by another project (checkspill.allowed), and their machine lock not refused
    (checkspill.lock_busy, as `ttp lock --probe --shared` answers). Local reads only."""
    from . import checkspill
    ok, why = [], []
    for h in checkspill.hosts(cfg):
        try:
            no = checkspill.allowed(p, cfg, h) or checkspill.lock_busy(p, cfg, h)
        except Exception as e:   # unreadable: never offered as a route
            no = f"could not be read ({e})"
        if no:
            why.append(f"{h}: {no}")
        else:
            ok.append(h)
    return ok, why


def spill_note(spill: tuple[list[str], list[str]] | None, cfg: dict | None = None) -> str:
    """The item's line when spill hosts are set but none can take checks now (spill_ready), else "". With the
    project's checks.wrap_cmd keeping the checks behind it here (checkspill.wrap_note), it says so and names the
    settings, first: a host's pause is not why those never spill."""
    from . import checkspill
    wrapped = checkspill.wrap_note(cfg) if spill and (spill[0] or spill[1]) else ""
    if wrapped:
        rest = (f" Other checks: no spill host can take them now ({'; '.join(spill[1][:3])})."
                if not spill[0] and spill[1] else "")
        return f"No spill host can take checks behind checks.wrap_cmd: {wrapped}.{rest}"
    if not spill or spill[0] or not spill[1]:
        return ""
    return f"No spill host can take checks now ({'; '.join(spill[1][:3])}), so none is offered."


def options(db, w: dict, cfg: dict, paused: dict, device: set | None = None, cores: int = 0,
            spill: tuple[list[str], list[str]] | None = None) -> list[str]:
    """Concrete unblock options for wait `w`, from config and host state; none that a user pause, a cap the
    user set or missing config forbids. Empty: only the user can clear it. A spill host is offered only from
    `spill` (spill_ready): one that can take checks now; none without it."""
    from . import configwho
    t = db.one("SELECT priority, origin FROM tasks WHERE id=?", (w["task"],)) or {}
    res = [r for r in str(w.get("res") or "").split(",") if r]
    if w["queue"] == "producer":   # its producer stopped or ran late: unblock that task, nothing here to route around
        return [f"requeue, re-point or unblock its producer ({w.get('says') or 'see its state'}): task_update on it, "
                "or re-point or cancel this task's start_when"]
    if w["queue"] == "own":   # its own probe: a user-held resource is routed around, never waited out
        other = sorted(set(device or ()) - set(res) - {k for k, v in paused.items() if v})
        return ([f"route to another allowed resource ({', '.join(other[:3])}): task_update resources"] if other
                else []) + ["hand it off for review now and run its smoke or outside job beside the review: "
                            "task_update spec", "check its probe still tracks a live job (one that ended, or failed, "
                            "may read as still running): task_update spec, or cancel the wait"]
    if any((paused.get(r) or {}).get("by") == "user" for r in res):
        return []
    user_set = lambda key: configwho.role(configwho.get(db, key)) == "user"   # noqa: E731
    out, q = [], w["queue"]
    if q in ("checks", "cpu", "pool", "spill"):
        hosts = list((spill or ([], []))[0])
        if hosts and not user_set("delivery.checks_spill_after_s"):
            out.append(f"spill to an allowed check host ({', '.join(hosts[:3])}): config_set "
                       f"delivery.checks_spill_after_s lower so it spills sooner")
        cap = w.get("cap")
        top = cores // 8 if cores else 0   # checkcap.CORES_PER_SLOT_MAX: the host's limit
        if q == "checks" and isinstance(cap, int) and 0 < cap < top and not w.get("cap_set"):
            out.append(f"raise the host-wide checks cap from {cap} to {min(top, cap + 2)} (host limit {top}): "
                       f"`ttp config --account checks.host_max {min(top, cap + 2)}`")
        if sum(1 for x in w.get("queued") or [] if x.startswith(f"{w.get('project')} task #")) > 1:
            out.append("cut the stale queued tail: cancel this project's older or superseded queued checks runs")
    if q == "workers":
        cap = int(w.get("cap") or 0)
        top = max(1, cores // 4) if cores else 0
        conf = int((cfg.get("budget") or {}).get("max_parallel_workers", 6) or 0)
        # slots a budget gate or the urgent reserve cut below the setting (cap_why) rise with no config raise
        if not user_set("budget.max_parallel_workers") and cap and cap == conf and cap < top and not w.get("cap_why"):
            out.append(f"raise budget.max_parallel_workers from {cap} to {cap + 1} (host limit {top}): config_set")
        out.append("cut the stale queued tail: cancel queued tasks a newer order superseded")
    if q in ("device", "lock"):
        other = sorted(set(device or ()) - set(res) - {k for k, v in paused.items() if v})
        if other:
            out.append(f"route to another allowed resource ({', '.join(other[:3])}): task_update resources")
    if int(t.get("priority") or 3) > 1:
        out.append(f"let it go ahead of routine work: task_update {w['task']} priority 1")
    if t.get("origin") != "user":
        out.append(f"cancel it if it is no longer needed: task_update {w['task']} status cancelled")
    return out


def key(w: dict) -> str:
    return f"qwait-{w['task']}-{w['queue']}"


NO_OPTION = "No option is open to the project (a user pause or a cap the user set holds it): the user is told."


def _parts(w: dict, now: float, note: str = "") -> tuple[str, str, str]:
    """(queue name, the item's own words, the queue's state now) of wait `w`."""
    cap = w.get("cap")
    run, que = list(w.get("running") or []), list(w.get("queued") or [])
    some = lambda xs: "; ".join(xs[:4]) + ("; ..." if len(xs) > 4 else "") or "none seen"   # noqa: E731
    name = f"{NAMES.get(w['queue'], w['queue'])}{' ' + w['res'] if w.get('res') else ''}"
    if w["queue"] in URGENT_QUEUES:
        return name, f"{key(w)}: urgent #{w['task']} has waited {(now - w['since']) / 60:.0f} min", (
            f"Its probe last said: {w.get('says') or 'nothing yet'}. Its resources: {w.get('res') or 'none'}"
            + (f" ({w['held']})" if w.get("held") else "") + "." + (f" {note}" if note else ""))
    ctx = (f"{len(run)} running (cap {cap if cap else 'unknown'}{', ' + w['cap_why'] if w.get('cap_why') else ''}),"
           f" {len(que)} queued. Holding: {some(run)}. Waiting: {some(que)}." + (f" {note}" if note else ""))
    return name, f"{key(w)}: #{w['task']} has waited {(now - w['since']) / 60:.0f} min", ctx


def text(w: dict, opts: list[str], now: float, note: str = "") -> str:
    name, item, ctx = _parts(w, now, note)
    head = f"{item} on the {name}: {ctx}"
    if not opts:
        return f"{head} {NO_OPTION}"
    return head + " Options: " + " | ".join(f"({i}) {o}" for i, o in enumerate(opts, 1))


def fold(w: dict, opts: list[str], now: float, note: str = "") -> dict:
    """The event's FOLD data: one line per queue in NEW EVENTS, the newest state once, each item's key and
    its options kept (an empty `opts`: NO_OPTION)."""
    name, item, ctx = _parts(w, now, note)
    return {"group": f"the {name}", "item": item, "ctx": ctx, "opts": list(opts) or [NO_OPTION]}


def episode(w: dict) -> str:
    """The episode key of wait `w`: one per task and queue, whatever start time a scan saw."""
    return f"{w['task']}:{w['queue']}"


def host_held(w: dict) -> bool:
    """A checks wait held host-wide: every host checks slot is taken (or no host view, so the account's test
    pool or test-worker budget holds it). No coordinator action lifts it; a wait with a slot free is a fault."""
    cap = w.get("cap")
    return w["queue"] == "checks" and (not cap or len(w.get("running") or []) >= int(cap))


def _rekey(opened: dict) -> None:
    """Open episodes recorded under the old `<task>:<queue>:<since>` key merge into `<task>:<queue>`; their
    raise state is unknown, so the current cause is adopted without a raise."""
    for ep in [e for e in opened if e.count(":") >= 2]:
        rec = opened.pop(ep)
        cur = opened.get(f"{rec['task']}:{rec['queue']}")
        if cur is not None:
            cur["since"] = min(float(cur["since"]), float(rec["since"]))
            cur["acted"] = cur.get("acted") or rec.get("acted")
            continue
        rec.setdefault("raise", {"cause": None, "len": None, "n": 0})
        opened[f"{rec['task']}:{rec['queue']}"] = rec


def _settle(db, ep: str) -> None:
    db.x("UPDATE events SET status='handled' WHERE kind=? AND status='queued' AND (data LIKE ? OR data LIKE ?)",
         (KIND, f'%"episode": "{ep}"%', f'%"episode": "{ep}:%'))


def _finish_episode(db, st: dict, ep: str, now: float) -> None:
    """Close one episode into history and settle its unread item."""
    rec = st["open"].pop(ep)
    rec.pop("parked", None)
    rec["end"] = float(rec.get("seen") or now)
    st.setdefault("hist", []).append(rec)
    _settle(db, ep)


def _park_event(db, ep: str, parked: int | None = None) -> int | None:
    """Park this episode's unread event, or requeue its parked id; None when there is no event to park."""
    if parked is not None:
        db.x("UPDATE events SET status='queued' WHERE id=? AND status='handled'", (parked,))
        return None
    ev = db.one("SELECT id FROM events WHERE kind=? AND status='queued' AND data LIKE ?",
                (KIND, f'%"episode": "{ep}"%'))
    if ev:
        db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    return ev["id"] if ev else None


CHECKS_SPILL = "checks-spill:"   # episode prefix of a held-host spill item (checkspill.spill_wait_event), per cause
WAITED_LIKE = '%"waiters": [{%'   # an item some checks run still waits on


def leave_checks_spill(db, gone) -> None:
    """Drop the waiting runs `gone` picks from each open held-host spill item; an item left with none is retired
    (settled if unread). An item raised before waiters were listed counts its one `owner` as its waiter."""
    with db.tx():
        for ev in db.q("SELECT id, status, data FROM events WHERE kind=? AND data LIKE ? AND (status='queued' "
                       "OR data LIKE ?)", (KIND, f'%"episode": "{CHECKS_SPILL}%', WAITED_LIKE)):
            try:
                data = json.loads(ev["data"])
                it = data["must_act"]
                waiters = it.get("waiters") or [{"owner": it.get("owner")}]
                keep = [w for w in waiters if not gone(w)]
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if len(keep) < len(waiters):
                it["waiters"] = keep
                if all("task" in w for w in keep):   # the item names only the tasks still waiting on it
                    it["tasks"] = list(dict.fromkeys(w["task"] for w in keep if w["task"] is not None))
                db.x("UPDATE events SET data=?, status=? WHERE id=?", (json.dumps(data), "handled" if not keep and
                                                                       ev["status"] == "queued" else ev["status"], ev["id"]))


def sweep_dead_checks(db) -> None:
    """Drop each checks process that is gone from the held-host spill items it waits on (a killed process never
    leaves its own). Its owner is judged as a lock keeper is: another host or PID namespace, or no owner, keeps
    it. From a sandboxed shell the owner is the run's agent (locks.taker), so it leaves when that agent is gone."""
    from . import liveness, locks
    leave_checks_spill(db, lambda w: locks.keeper_state(w.get("owner") or {}) == liveness.DEAD)
    hold_muted_checks_spill(db)


def hold_muted_checks_spill(db, now: float | None = None) -> None:
    """Keep the clock of the `daemon` mute covering each muted held-host spill item some run still
    waits on running toward its escalate_after_h, counting no sighting: the sweep only rechecks an
    item spill_wait_event already counted. Once no mute covers it, the item is queued (a wake)."""
    from . import screen
    now = time.time() if now is None else now
    for ev in db.q("SELECT id, text, data FROM events WHERE kind=? AND status='muted' AND data LIKE ? AND data LIKE ?",
                   (KIND, f'%"episode": "{CHECKS_SPILL}%', WAITED_LIKE)):
        try:
            ep = json.loads(ev["data"])["must_act"]["episode"]
        except (ValueError, KeyError, TypeError):
            continue
        if not screen.count_muted(db, "daemon", ev["text"], "normal", now, key=ep, count=False):
            db.x("UPDATE events SET status='queued' WHERE id=? AND status='muted'", (ev["id"],))


def scan(p, cfg: dict, now: float | None = None, host: dict | None = None, device: set | None = None,
         cores: int = 0, hold=None) -> list[str]:
    """Raise, re-raise and clear queue-wait items; returns the fingerprints raised. `hold`: collect's."""
    from . import alerts, unstarted
    now = time.time() if now is None else now
    db, thr = p.db, threshold_s(cfg)
    if thr <= 0:
        return []
    st = db.kv(KV) or {}
    opened, told = st.setdefault("open", {}), st.setdefault("told", [])
    _rekey(opened)
    waits, live = [], set()
    paused = db.paused_resources()
    for w in collect(p, cfg, now, host, device, hold):
        ep = episode(w)
        if w["queue"] in URGENT_QUEUES:
            for old_ep, old in list(opened.items()):
                if old["task"] == w["task"] and old["queue"] in URGENT_QUEUES and old_ep != ep:
                    _finish_episode(db, st, old_ep, now)   # a new condition, not the parked wait resuming
        rec = opened.get(ep)
        if rec is None and w["queue"] in URGENT_QUEUES:
            rec = opened.setdefault(ep, {"task": w["task"], "queue": w["queue"], "res": w["res"], "since": w["since"],
                                         "opened": int(now), "seen": now, "acted": None, "pending": True,
                                         "probe": w.get("probe") or ""})
        if rec is not None:   # the same wait: its earliest start, seen now
            live.add(ep)
            rec["since"], rec["seen"] = min(float(rec["since"]), w["since"]), now
            if w.get("dir"):
                rec["dir"] = w["dir"]
            if w["queue"] in URGENT_QUEUES:
                rec["probe"] = w.get("probe") or ""
            w = {**w, "since": rec["since"]}
        if w["queue"] in URGENT_QUEUES:   # urgent: at the configured mark, at once on a user-held resource
            held = [r for r in w["res"].split(",") if (paused.get(r) or {}).get("by") == "user"]
            w["held"] = f"held by a user pause: {', '.join(held)}" if held else ""
        if w.get("own_job") and not w.get("held"):
            if not rec.get("parked"):
                rec["parked"] = _park_event(db, ep)
            continue   # its own detached job is live; keep the episode fresh without raising it
        if rec is not None and not rec.get("acted") and rec.get("parked"):
            _park_event(db, ep, rec.pop("parked"))
        urgent_limit = 0 if w["queue"] in URGENT_QUEUES and w["held"] else \
            (thr if w["queue"] == "own" else min(thr, PRODUCER_CAP_S)) if w["queue"] in URGENT_QUEUES else thr
        if rec is not None and now - w["since"] >= urgent_limit:
            rec.pop("pending", None)
        if now - w["since"] >= urgent_limit:
            waits.append(w)
    waits.sort(key=lambda w: w["since"])
    raised, spill = [], None
    for w in waits:
        ep = episode(w)
        live.add(ep)
        rec = opened.get(ep)
        if rec is None:
            rec = opened.setdefault(ep, {"task": w["task"], "queue": w["queue"], "res": w["res"], "since": w["since"],
                                         "opened": int(now), "seen": now, "acted": None,
                                         **({"dir": w["dir"]} if w.get("dir") else {})})
        if w["queue"] in URGENT_QUEUES:
            rec["probe"] = w.get("probe") or ""   # its current probe: the blocked-time ledger's rule for it
            if unstarted.OUTSIDE.search(rec["probe"]):
                _settle(db, ep)
                continue   # a fact outside the task: counted as an outside wait, no queue to unblock
        if rec.get("acted"):
            continue
        k = key(w)
        if spill is None and w["queue"] in ("checks", "cpu", "pool"):
            spill = spill_ready(p, cfg)   # once a scan, only when a wait could spill
        sp = spill if w["queue"] in ("checks", "cpu", "pool") else None
        opts = options(db, {**w, "project": p.name}, cfg, paused, device, cores, sp)
        routine, acause = _routine(db, w["task"]), _cause(w, sp)
        note = " ".join(x for x in (spill_note(sp, cfg), _covered_note(st, w)) if x)
        msg = text(w, opts, now, note)
        if ev := db.one("SELECT id, text, data FROM events WHERE kind=? AND status='queued' AND data LIKE ?",
                        (KIND, f'%"key": "{k}"%')):
            got = json.loads(ev["data"] or "{}")
            now_fold = fold(w, opts, now, note)
            if ev["text"] != msg[:4000] or got.get(FOLD) != now_fold:   # still unread: the holders, occupancy
                got[FOLD] = now_fold   # and options of this scan, not the raise's, in its text and its FOLD data
                db.x("UPDATE events SET text=?, data=? WHERE id=?", (msg[:4000], json.dumps(got), ev["id"]))
            continue
        if _cause_owner(db, st, w, now) is not None:
            continue   # one act per queue cause: its fix is already owned; raised again once that owner ends
        if (ans := _answer(st, w, acause, now)) and (routine or (ans.get("keys") or {}).get(k) is False):
            rec["covered"] = ans["key"]   # counted under the answer, not raised; raised once the cause changes
            continue
        rec.pop("covered", None)
        held, age = host_held(w), now - w["since"]
        cause = [w["queue"], w["res"], held, bool(opts)]
        last = rec.get("raise") or {}
        if last and last.get("cause") is None:   # an episode carried over from the old key: adopt, no raise
            last.update(cause=cause, len=last.get("len") or age)
        if last and last.get("cause") == cause and age < 2 * float(last.get("len") or age):
            continue   # raised already: again only on a changed cause or a doubled wait
        n = int(last.get("n") or 0) + 1
        data = {"must_act": {"key": k, "chat": "all", "tasks": [w["task"]], "kind": KIND, "episode": ep},
                FOLD: fold(w, opts, now, note)}
        if held:
            data[alerts.RIDE_ALONG] = True   # no coordinator action lifts it: joins the next turn
        # the episode's open time keeps a later episode of the same task and queue off this one's fingerprints
        fp = f"{KIND}:{ep}:{int(rec.get('opened') or rec['since'])}:{n}"
        if len(raised) < MAX_RAISE and obligations._raise(db, now, fp, KIND, msg, w["task"], data,
                                                          severity="normal" if held else "high"):
            raised.append(fp)   # the longest waits first; the rest at a later scan
            rec["raise"] = {"cause": cause, "len": age, "n": n}
            rec["ans"] = {"cause": acause, "depth": len(w.get("queued") or []), "routine": routine}
        if not opts and ep not in told:
            told.append(ep)
            msgparts.post(db, f"#{w['task']} has waited {(now - w['since']) / 60:.0f} min on the "
                              f"{NAMES.get(w['queue'], w['queue'])} and only you can clear it: {msg}",
                          kind="info", severity="normal")
    for ep in [e for e in opened if e not in live]:
        rec = opened[ep]
        if now - float(rec.get("seen") or rec["since"]) < GRACE_S and _open(db, rec["task"]) and \
                not _began(p, rec, host or {}):
            # a gap shorter than the grace: the same wait if it shows again; its unread item waits parked
            if not rec.get("parked"):
                rec["parked"] = _park_event(db, ep)
            continue
        _finish_episode(db, st, ep, now)
    st["hist"] = [h for h in st.get("hist", []) if now - float(h.get("end") or now) <= HIST_KEEP_S][-HIST_MAX:]
    st["told"] = [e for e in told if e in opened][-HIST_MAX:]
    held = {f"{r.get('queue')}:{r.get('res') or ''}" for r in opened.values()}
    st["answers"] = {k: v for k, v in (st.get("answers") or {}).items() if k in held}   # the queue drained
    db.set_kv(KV, st)
    return raised


def _routine(db, tid) -> bool:
    """Task `tid` is routine: not urgent (urgent.is_urgent), answering no user chat and owning no open obligation.
    Unreadable: not routine, so its wait keeps its own item."""
    from . import urgent
    try:
        row = db.one("SELECT * FROM tasks WHERE id=?", (tid,)) if isinstance(tid, int) else None
        return bool(row) and not (urgent.is_urgent(dict(row)) or dict(row).get("reply_chat")
                                  or obligations.owned_open(db, int(tid)))
    except Exception:
        return False


def _cause(w: dict, spill: tuple[list[str], list[str]] | None) -> dict:
    """What an answer to a wait answers: the queue's cap, whether someone set it, the spill hosts that can take
    checks now (None: the queue never spills)."""
    return {"cap": w.get("cap"), "cap_set": bool(w.get("cap_set")), "spill": sorted(spill[0]) if spill else None}


def _answer(st: dict, w: dict, cause: dict, now: float) -> dict | None:
    """The answer (the KV's `answers`) that covers routine wait `w`: one on its queue and resource under the same cause,
    with the queue still over half as deep and `w` under COVER_X times the answered wait. A changed cause or a
    queue down by half drops the answer, so the waits raise again. The answer's `keys` (key: routine when
    answered) also cover a new episode of an answered key (its wait restarted or moved runs): routine, or urgent
    or owed both then and now; a routine key turned urgent or owed raises."""
    answers = st.get("answers") or {}
    ak = f"{w['queue']}:{w.get('res') or ''}"
    ans = answers.get(ak)
    if not ans:
        return None
    if ans.get("cause") != cause or 2 * len(w.get("queued") or []) <= int(ans.get("depth") or 0):
        answers.pop(ak, None)
        return None
    if now - w["since"] >= COVER_X * float(ans.get("wait") or 0):
        return None
    return ans


def _covered_note(st: dict, w: dict) -> str:
    """The queue line's count of other waits on `w`'s queue and resource covered by an earlier answer."""
    ans = (st.get("answers") or {}).get(f"{w['queue']}:{w.get('res') or ''}")
    n = sum(1 for r in (st.get("open") or {}).values() if r.get("covered") and r.get("task") != w["task"]
            and (r.get("queue"), r.get("res") or "") == (w["queue"], w.get("res") or ""))
    if not n or not ans:
        return ""
    return (f"{n} more wait(s) on this queue are covered by the answer to {ans['key']} (same cause), "
            f"not raised.")


def _open(db, tid) -> bool:
    from .db import TERMINAL_TASK_STATES
    row = db.one("SELECT status FROM tasks WHERE id=?", (tid,)) if isinstance(tid, int) else None
    return bool(row) and row["status"] not in TERMINAL_TASK_STATES


TASK_ID_RE = re.compile(r"(?:probe:)?#\d+|\btask \d+", re.I | re.A)   # task ids a reason names, not the queue


def _cause_owner(db, st: dict, w: dict, now: float) -> int | None:
    """An open task, other than the waiting one, that already owns this wait's cause: the owner of an active
    throughput-class observation mute whose match names this queue (screen.mutes, throughmute), or the fix
    task an earlier item on the same queue and resource was acted on with (record_act's `owner`). A mute
    matches only the queue's own words and the task's reason without its task ids and 'next try' tail, never
    other tasks' labels in the item text; a mute keyed to one task ('#<id>') only that task's wait. None:
    raise the per-task item."""
    from . import screen, throughmute
    from .sweepskip import NEXT_TRY
    row = db.one("SELECT blocked_reason FROM tasks WHERE id=?", (w["task"],)) or {}
    reason = TASK_ID_RE.sub(" ", NEXT_TRY.sub("", str(row.get("blocked_reason") or "")))
    hay = " | ".join([NAMES.get(w["queue"], w["queue"]), *ALIASES.get(w["queue"], ()), str(w.get("res") or ""),
                      reason]).lower()
    for m in screen.mutes(db, now):
        match = str(m.get("match") or "").strip().lower()
        if not throughmute.marked(m) or not match:
            continue
        if (t := screen.task_of(match)) is not None:
            if t != w["task"]:
                continue
        elif not re.search(r"(?<!\w)" + re.escape(match) + r"(?!\w)", hay):
            continue
        own = ((m.get("throughput") or {}).get("owner") or {}).get("task")
        ids = [own] + throughmute.named_tasks(m.get("why")) + [
            int(x) for x in throughmute.PROBE_TASK_RE.findall(str(m.get("end_when") or ""))]
        if tid := next((t for t in ids if t != w["task"] and _open(db, t)), None):
            return tid
    if w["queue"] == "producer":
        return None   # each producer is its own cause: a fix on one is no fix of another
    for rec in [*(st.get("open") or {}).values(), *(st.get("hist") or [])]:
        if (rec.get("queue"), rec.get("res", "")) == (w["queue"], w["res"]) and rec.get("owner") != w["task"] \
                and _open(db, rec.get("owner")):
            return rec["owner"]
    return None


def fix_owner(db, it: dict, actions: list, applied) -> int | None:
    """The task a queue item was acted on with that owns its cause: a task_update naming the item's key on
    another task not itself waiting on that queue (a priority bump of another waiter owns no cause), or the
    open task a task_add naming the key created (open titles are unique). A task_update of the waiting task
    itself (priority, cancel) acts on that task only: None."""
    from . import mustact
    k, own = str(it.get("key") or ""), set(it.get("tasks") or [])
    queue = (str(it.get("episode") or "").split(":") + ["", ""])[1]
    waiters = {r.get("task") for r in ((db.kv(KV) or {}).get("open") or {}).values() if r.get("queue") == queue}
    for i in sorted(applied or ()):
        a = actions[i] if 0 <= i < len(actions) else None
        if not isinstance(a, dict) or not any(k and mustact._names(v, k) for v in a.values() if isinstance(v, str)):
            continue
        if a.get("type") == "task_update" and str(a.get("id")).isdigit() and int(a["id"]) not in own | waiters \
                and not _waits_on(db, int(a["id"]), queue):
            return int(a["id"])
        if a.get("type") == "task_add" and (row := db.one(
                "SELECT id FROM tasks WHERE title=? AND status NOT IN ('done','failed','cancelled') ORDER BY id DESC",
                (str(a.get("title") or "").strip(),))):
            return int(row["id"])
    return None


def _waits_on(db, tid: int, queue: str) -> bool:
    """Task `tid` is itself waiting on `queue`, by its last waiting hand-off (collect's classify)."""
    from .db import load_result
    row = db.one("SELECT blocked_reason, result FROM tasks WHERE id=? AND status='queued'", (tid,))
    prev = load_result(row["result"]) if row else {}
    got = prev.get("status") == "waiting" and classify(prev.get("retry_when") or "", row["blocked_reason"] or "")
    lockish = {"device", "lock"}   # without the device set a device lock classifies as a plain lock
    return bool(got) and (got[0] == queue or {got[0], queue} <= lockish)


def record_act(db, ep: str, now: float | None = None, owner: int | None = None) -> None:
    """The coordinator acted on the item of episode `ep`: no more raises for this wait; the metric's mark.
    `owner` (fix_owner): the task that owns the cause, so other waits on that queue fold into it."""
    with db.tx():
        st = db.kv(KV) or {}
        opened = st.get("open") or {}
        rec = opened.get(ep) or opened.get(":".join(ep.split(":")[:2]))   # an item raised under the old key
        if rec is not None and not rec.get("acted"):
            rec["acted"] = time.time() if now is None else now
            if owner is not None:
                rec["owner"] = owner
            elif a := rec.get("ans"):   # answers the queue's cause for later routine waits and this key's next episodes
                answers, ak = st.setdefault("answers", {}), f"{rec['queue']}:{rec.get('res') or ''}"
                k = f"qwait-{rec['task']}-{rec['queue']}"
                prev = answers.get(ak) or {}
                keys = dict(prev.get("keys") or {}) if prev.get("cause") == a["cause"] else {}
                answers[ak] = {"key": k, "cause": a["cause"], "depth": int(a.get("depth") or 0),
                               "wait": rec["acted"] - float(rec["since"]), "at": rec["acted"],
                               "keys": {**keys, k: bool(a.get("routine"))}}
            db.set_kv(KV, st)


def daily_line(db, cfg: dict | None = None, now: float | None = None, window_s: float = 86400.0) -> str:
    """queue_wait_over: waits past the threshold in the window (ended or open), max and p95 wait, and the
    minutes from the threshold mark to the first unblock action, and the waits an earlier answer covered."""
    now = time.time() if now is None else now
    thr = threshold_s(cfg or {}) or DEFAULT_MIN * 60
    st = db.kv(KV) or {}
    eps = [h for h in st.get("hist", []) if now - float(h.get("end") or now) <= window_s] \
        + list((st.get("open") or {}).values())
    eps = [e for e in eps if not e.get("pending") and float(e.get("end") or now) - float(e["since"]) >= thr]
    if not eps:
        return f"queue_wait_over: no queue wait over {thr / 60:g} min in the last {window_s / 3600:g} h"
    waits = sorted((float(e.get("end") or now) - float(e["since"])) / 60 for e in eps)
    p95 = waits[min(len(waits) - 1, int(0.95 * len(waits)))]
    acts = [(float(e["acted"]) - float(e["since"]) - thr) / 60 for e in eps if e.get("acted")]
    by = {}
    for e in eps:
        by[e["queue"]] = by.get(e["queue"], 0) + 1
    acts.sort()
    cov = sum(1 for e in eps if e.get("covered") and not e.get("acted"))
    act = (f"minutes from the mark to the first unblock action: median {acts[len(acts) // 2]:.0f}, max {acts[-1]:.0f}"
           if acts else "no unblock action")
    return (f"queue_wait_over: {len(eps)} queue wait(s) over {thr / 60:g} min in the last {window_s / 3600:g} h "
            f"({', '.join(f'{k} {v}' for k, v in sorted(by.items()))}); max {waits[-1]:.0f} min, p95 {p95:.0f} min; "
            f"{act}; {len(eps) - len(acts) - cov} with none" + (f", {cov} covered by an earlier answer" if cov else ""))
