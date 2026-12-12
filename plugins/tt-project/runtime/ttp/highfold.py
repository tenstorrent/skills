"""A repeat high or critical event a coordinator turn already met and decided nothing on is folded, not a new turn.

Each coordinator turn records, per high or critical event it met, the event's signature (turngate.material_key: kind,
source, task, severity, its text with numbers masked, its task's status) and whether the turn decided anything. A later event with the same
signature within `coordinator.high_fold_window_s` (default 6 h; 0 turns this off) after a turn that
decided nothing on it (a stale_gate event after any turn that met it: its signature is the gate, not its text) is marked handled without a model run and counted in wake_decisions (gate `repeat`):
the same condition, already seen and left alone, is not a new fact. The window ends the fold, so a
condition that persists reaches a turn again; a turn that did decide on a signature clears it, so a repeat
after an action (the fix did not hold) wakes at once.

A blocked hand-off's high `task_blocked` event is folded the first time too (gate `anchored`) when its task is
still blocked on a probe or time the daemon itself waits on (a `when`, `until` or `resource` anchor, a start_when
or start_after deferral, or the hand-off's own `retry_when`): the sweep requeues it when that ends, so no turn
has anything to add; the digest still lists the task and its wait. An ask-anchored block is never folded.

Also settled here (gate `prescreen`, the same window; `high` only, a critical event always wakes, so does one
naming a user message): an event owned by an open task (the task's spec carries its fingerprint); an event about
a machine or resource that is paused or recorded as down (also the first of a kind; outagefold's rule for
what an event names). An unchanged repeat is the `repeat` gate's. An observation of a watcher whose heal check
is on a paused or recorded-down machine or resource is stored muted and counted (gate `watcher`; covered_source,
called by Daemon.observe). Nothing here lifts or moves a pause.

Three repeat classes are folded by what the event is about, not its exact text (gate `wait-own`, high only):
a `qwait-<task>-own` queue wait, or a `hold_escalate`, of a task that waits model-free on its own start probe,
when a no-op turn already met that kind for that task in the same task state (and, for the queue wait, with the
same options and a probe that does not name the task's own detached jobs, whose raise means they ended); and a blocked hand-off's `task_blocked` event when a `reply_due` event for the same
task, raised at the same time, already carries the hand-off to the coordinator. The first queue wait or escalate
of a task, and any change of task state, still wakes.

Never folded: user and chat sources, must-act items about promises, orders, urgent messages and missing
entries, a blocker sweep, an event of a task a deadline hangs on (eventhold.hot), and any event whose
signature no turn has met (a raised severity or a changed task status is a new signature), so a new or
changed high event wakes at once. Only events of a batch with no message are folded."""
from __future__ import annotations

import json
import re
import time

from . import turngate, util

KEY = "high_fold_seen"   # kv: {signature: {"ts", "noop", "run"}} the last turn that met each high event
GATE = "repeat"
ANCHORED_GATE = "anchored"
SEVERE = ("high", "critical")
DEFAULT_WINDOW_S = 6 * 3600.0
MAX_SEEN = 400
PRESCREEN_GATE = "prescreen"
_USER_MSG = re.compile(r"\buser msg\b|\bmsg #\d|\bmessage #\d", re.I)
OBSERVATION_GATE = "watcher"
WAIT_GATE = "wait-own"
_OWN_QWAIT = re.compile(r"^qwait-\d+-own\b")
_PAIR_S = 300.0   # a task_blocked event and the reply_due of the same hand-off are raised within this many seconds


def window(cfg: dict) -> float:
    try:
        return max(float((cfg.get("coordinator") or {}).get("high_fold_window_s", DEFAULT_WINDOW_S)), 0.0)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_S


def record(db, cfg: dict, event_ids: list[int], decided: bool, run: int | None = None,
           now: float | None = None) -> int:
    """After a turn: remember each high event it met, and whether it acted. Returns how many were recorded."""
    if not window(cfg):
        return 0
    now = time.time() if now is None else now
    rows = [r for r in turngate.event_rows(db, event_ids) if r["severity"] in SEVERE]
    if not rows:
        return 0
    seen = {s: v for s, v in (db.kv(KEY) or {}).items() if isinstance(v, dict) and now - float(v.get("ts", 0)) < 86400}
    for r in rows:
        if c := _class_key(r):
            seen[c] = {"ts": now, "noop": not decided, "run": run}
        # A stale_gate event a turn met is answered whatever it did: a task_update or sweep that left the gate
        # as it was changes nothing in its key, and one that changed it makes a new key.
        seen[turngate.material_key(r)] = {"ts": now, "noop": not decided or r["kind"] == "stale_gate", "run": run}
    keep = sorted(seen.items(), key=lambda kv: float(kv[1].get("ts", 0)))[-MAX_SEEN:]
    db.set_kv(KEY, dict(keep))
    return len(rows)


def _class_key(row: dict) -> str | None:
    """The signature of a repeat-prone wait event by kind, task, task state and, for a queue wait, the options it
    offers, not its text (a queue wait quotes its probe's last words, which change): an own-wait queue wait or
    a hold_escalate. A queue wait whose options changed is a new fact and a new signature."""
    if row["kind"] == "hold_escalate":
        return turngate._h([WAIT_GATE, row["kind"], row["task"], row["severity"], row["status"]])
    if row["kind"] == "queue_wait" and _OWN_QWAIT.match(str(row.get("text") or "")):
        opts = (util.loads_dict(row.get("data")).get("fold") or {}).get("opts")
        return turngate._h([WAIT_GATE, row["kind"], row["task"], row["severity"], row["status"], opts])
    return None


def _waits_on_own_probe(db, row: dict, now: float) -> bool:
    """Whether the task of a `qwait-<task>-own` or hold_escalate event still waits model-free on its own probe
    (a start gate, a retry_when). The queue wait scan raises a high own wait only once no live detached job of
    the task is running, so a task that still has its probe is waiting on its own gate, not stuck on a queue.
    A queue wait whose probe names the task's own detached jobs is not one: its raise means those jobs ended."""
    from . import anchors, queuewait
    from .db import deferral
    t = db.task(int(row["task"])) if row.get("task") else None
    if not t or t["status"] not in ("queued", "blocked", "waiting"):
        return False
    probe = deferral(t).get("when") or anchors.probe_wait(t) or str(util.loads_dict(t["result"]).get("retry_when") or "")
    return bool(probe) and not (row["kind"] == "queue_wait" and queuewait.own_job(probe))


def _paired_reply(db, e: dict, row: dict) -> bool:
    """Whether `e` is a blocked hand-off's task_blocked event whose reply_due, raised for the same task at the
    same time, already hands that hand-off to the coordinator."""
    return row["kind"] == "task_blocked" and bool(row.get("task")) and db.one(
        "SELECT 1 FROM events WHERE kind='reply_due' AND task=? AND ABS(ts-?) <= ? LIMIT 1",
        (row["task"], float(e.get("ts") or 0), _PAIR_S)) is not None


def _never(e: dict) -> bool:
    from . import mustact, obligations, sweep
    src = str(e.get("source") or "")
    return src.startswith(("chat", "user")) or e["kind"] == sweep.SWEEP_KIND or e["kind"] in (
        *obligations.MUST_ACT_KINDS, mustact.REWAKE_KIND, mustact.URGENT_MSG_KIND, mustact.MISSING_KIND)


def _self_waiting(db, e: dict) -> bool:
    """Whether `e` is a task_blocked event of a task still blocked on something the daemon waits on itself."""
    from . import anchors
    if e.get("kind") != "task_blocked" or not e.get("task"):
        return False
    t = db.task(int(e["task"]))
    if not t or t.get("status") != "blocked":
        return False
    a = anchors.anchor(t)
    return bool(a[0] != "ask" if a else anchors.deferred(t) or anchors.retry_anchor(t))


def _owning_task(db, e: dict, row: dict) -> int | None:
    """The open task whose spec carries event `e`'s fingerprint, else None."""
    fp = str(row.get("fingerprint") or "")
    hit = db.one("SELECT id FROM tasks WHERE status NOT IN ('done','failed','cancelled') AND id IS NOT ? "
                 "AND instr(spec, ?) > 0 LIMIT 1", (e.get("task"), fp)) if len(fp) >= 12 else None
    return int(hit["id"]) if hit else None


def _quiet_machine(db, e: dict, row: dict, now: float) -> str | None:
    """The machine or resource event `e` is about when it is paused or recorded as down (outagefold's rule
    for what an event names)."""
    from . import machines, outagefold
    names = set(outagefold._episodes(now)) | set(db.paused_resources())
    if not names:
        return None
    hit = outagefold._about(row.get("fingerprint"), util.loads_dict(e.get("data")), names | set(machines.load()))
    return hit if hit in names else None


def covered_source(db, source: str, now: float) -> str | None:
    """The machine or resource a watcher's heal spec names when it is paused or recorded as down in a way that
    explains it (heal.known_outage, heal._paused_resource), else None: its observations are counted, not woken."""
    from . import heal
    row = db.one("SELECT payload FROM schedules WHERE name=?", (source.split(":", 1)[1],)) \
        if source.startswith("watcher:") else None
    try:
        spec = heal.of(json.loads(row["payload"] or "{}")) if row else None
    except (TypeError, ValueError):
        return None
    if not spec:
        return None
    known = heal.known_outage(spec, now)
    if known and heal.outage_explains(known[1], source.split(":", 1)[1], spec, 0, ""):
        return known[0]
    return heal._paused_resource(db, spec) or None


def screen(db, cfg: dict, queued: list[dict], now: float) -> list[dict]:
    """`queued` less the high events a no-op turn already met within the window and the blocked hand-offs that
    wait on their own probe, which are settled and counted."""
    keep = window(cfg)
    if not keep:
        return queued
    from . import eventhold, wakesettle
    severe = [e for e in queued if e.get("severity") in SEVERE and not _never(e)]
    if not severe:
        return queued
    seen = db.kv(KEY) or {}
    by_id = {r["id"]: r for r in turngate.event_rows(db, [e["id"] for e in severe])}
    folded, owned, pre, waits = [], [], {}, []
    for e in severe:
        row = by_id.get(e["id"])
        if not row or eventhold.hot(db, [e], now):
            continue
        prev = seen.get(turngate.material_key(row))
        if prev and prev.get("noop") and now - float(prev.get("ts", 0)) < keep:
            folded.append(e)
        elif e.get("severity") == "high" and not _USER_MSG.search(str(row.get("text") or "")) and (
                (c := _class_key(row)) and (p := seen.get(c)) and p.get("noop") and now - float(p.get("ts", 0)) < keep
                and _waits_on_own_probe(db, row, now) or _paired_reply(db, e, row)):
            waits.append(e)
        elif _self_waiting(db, row):
            owned.append(e)
        elif e.get("severity") != "high" or _USER_MSG.search(str(row.get("text") or "")):
            continue   # a critical event or one naming a user message always wakes
        elif (t := _owning_task(db, e, row)) is not None:
            pre[e["id"]] = (e, f"owned by open task #{t}")
        elif (n := _quiet_machine(db, e, row, now)):
            pre[e["id"]] = (e, f"about {n}, which is paused or under a known outage")
    for evs, gate, why in ((folded, GATE, "the same high event a no-op turn already met"),
                           (owned, ANCHORED_GATE, "a blocked hand-off that waits on its own probe"),
                           (waits, WAIT_GATE, "a wait on its own probe a no-op turn already met, or a hand-off its reply_due carries")):
        if evs:
            ids = [e["id"] for e in evs]
            db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
            wakesettle.record(db, gate, "skip", evs, now, why=why)
    for why in sorted({w for _, w in pre.values()}):
        evs = [e for e, w in pre.values() if w == why]
        ids = [e["id"] for e in evs]
        db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
        wakesettle.record(db, PRESCREEN_GATE, "skip", evs, now, why=why)
    gone = {e["id"] for e in folded + owned + waits} | set(pre)
    return [e for e in queued if e["id"] not in gone]
