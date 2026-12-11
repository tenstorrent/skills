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

Never folded: user and chat sources, must-act items about promises, orders, urgent messages and missing
entries, a blocker sweep, an event of a task a deadline hangs on (eventhold.hot), and any event whose
signature no turn has met (a raised severity or a changed task status is a new signature), so a new or
changed high event wakes at once. Only events of a batch with no message are folded."""
from __future__ import annotations

import json
import re
import time

from . import turngate

KEY = "high_fold_seen"   # kv: {signature: {"ts", "noop", "run"}} the last turn that met each high event
GATE = "repeat"
ANCHORED_GATE = "anchored"
SEVERE = ("high", "critical")
DEFAULT_WINDOW_S = 6 * 3600.0
MAX_SEEN = 400
PRESCREEN_GATE = "prescreen"
_USER_MSG = re.compile(r"\buser msg\b|\bmsg #\d|\bmessage #\d", re.I)
OBSERVATION_GATE = "watcher"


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
        # A stale_gate event a turn met is answered whatever it did: a task_update or sweep that left the gate
        # as it was changes nothing in its key, and one that changed it makes a new key.
        seen[turngate.material_key(r)] = {"ts": now, "noop": not decided or r["kind"] == "stale_gate", "run": run}
    keep = sorted(seen.items(), key=lambda kv: float(kv[1].get("ts", 0)))[-MAX_SEEN:]
    db.set_kv(KEY, dict(keep))
    return len(rows)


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


def _payload(e: dict) -> dict:
    d = e.get("data")
    try:
        d = json.loads(d) if isinstance(d, str) else d
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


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
    hit = outagefold._about(row.get("fingerprint"), _payload(e), names | set(machines.load()))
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
    folded, owned, pre = [], [], {}
    for e in severe:
        row = by_id.get(e["id"])
        if not row or eventhold.hot(db, [e], now):
            continue
        prev = seen.get(turngate.material_key(row))
        if prev and prev.get("noop") and now - float(prev.get("ts", 0)) < keep:
            folded.append(e)
        elif _self_waiting(db, row):
            owned.append(e)
        elif e.get("severity") != "high" or _USER_MSG.search(str(row.get("text") or "")):
            continue   # a critical event or one naming a user message always wakes
        elif (t := _owning_task(db, e, row)) is not None:
            pre[e["id"]] = (e, f"owned by open task #{t}")
        elif (n := _quiet_machine(db, e, row, now)):
            pre[e["id"]] = (e, f"about {n}, which is paused or under a known outage")
    for evs, gate, why in ((folded, GATE, "the same high event a no-op turn already met"),
                           (owned, ANCHORED_GATE, "a blocked hand-off that waits on its own probe")):
        if evs:
            ids = [e["id"] for e in evs]
            db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
            wakesettle.record(db, gate, "skip", evs, now, why=why)
    for why in sorted({w for _, w in pre.values()}):
        evs = [e for e, w in pre.values() if w == why]
        ids = [e["id"] for e in evs]
        db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
        wakesettle.record(db, PRESCREEN_GATE, "skip", evs, now, why=why)
    gone = {e["id"] for e in folded + owned} | set(pre)
    return [e for e in queued if e["id"] not in gone]
