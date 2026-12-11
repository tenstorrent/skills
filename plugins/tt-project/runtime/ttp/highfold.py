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

Also settled here (gate `prescreen`, the same window; `high` only, a critical event always wakes): an event
owned by an open task (its data names `owner_task`, `fix_task` or `task_owner`, or the open task's spec carries
its fingerprint); an event with the same fingerprint and text, numbers masked, as one handled within the window
that no turn acted on since; an event about a paused resource (its fingerprint's `:` parts, or its data's
`machine` or `resource`). An observation of a watcher whose schedule names a paused or known-outage machine or
resource is counted, not woken (covered_source, called by Daemon.observe). A known outage's own repeat events
are outagefold's. Nothing here lifts or moves a pause.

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
_OWNER_KEYS = ("owner_task", "fix_task", "task_owner")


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


def _data(e: dict) -> dict:
    d = e.get("data")
    try:
        d = json.loads(d) if isinstance(d, str) else d
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def _owner(db, e: dict, row: dict) -> int | None:
    """The open task that owns event `e`: named in its data, else carrying its fingerprint in its spec."""
    for k in _OWNER_KEYS:
        t = db.task(int(_data(e)[k])) if str(_data(e).get(k) or "").isdigit() else None
        if t and t.get("status") not in ("done", "failed", "cancelled") and t["id"] != e.get("task"):
            return int(t["id"])
    fp = str(row.get("fingerprint") or "")
    if len(fp) >= 12:
        hit = db.one("SELECT id FROM tasks WHERE status NOT IN ('done','failed','cancelled') AND id IS NOT ? "
                     "AND instr(spec, ?) > 0 LIMIT 1", (e.get("task"), fp))
        return int(hit["id"]) if hit else None
    return None


def _unchanged(db, row: dict, seen: dict, now: float, keep: float) -> bool:
    """Whether an event of `row`'s fingerprint and signature was handled within `keep` and no turn acted on
    that signature since (a decided one means the fix did not hold)."""
    key = turngate.material_key(row)
    if row.get("fingerprint") and (seen.get(key) or {}).get("noop", True):
        prior = db.q("SELECT id FROM events WHERE fingerprint=? AND status='handled' AND ts>? AND id<? "
                     "ORDER BY id DESC LIMIT 5", (row["fingerprint"], now - keep, row["id"]))
        return bool(prior) and key in turngate.event_keys(db, [r["id"] for r in prior])
    return False


def _paused(db, e: dict, row: dict) -> str | None:
    """The paused resource event `e` is about: a `:` part of its fingerprint, or its data's machine or resource."""
    d = _data(e)
    parts = {p for p in str(row.get("fingerprint") or "").split(":") if p} | {
        str(d[k]) for k in ("machine", "resource") if d.get(k)}
    return next((n for n in sorted(db.paused_resources(), key=len, reverse=True)
                 if any(p == n or p.startswith(n + "-") for p in parts)), None)


def covered_source(db, source: str, now: float) -> str | None:
    """The paused or known-outage machine or resource a watcher's schedule names (payload `machine` or
    `resource`, or its heal's), else None: its observations are counted, not woken."""
    from . import machine_ledger
    row = db.one("SELECT payload FROM schedules WHERE name=?", (source.split(":", 1)[1],)) \
        if source.startswith("watcher:") else None
    try:
        pay = json.loads(row["payload"] or "{}") if row else {}
    except (TypeError, ValueError):
        return None
    heal = pay.get("heal") if isinstance(pay.get("heal"), dict) else {}
    names = sorted({str(v) for v in (pay.get("machine"), pay.get("resource"), heal.get("machine"),
                                     heal.get("resource")) if v})
    if not names:
        return None
    down, paused = machine_ledger.outage_entries(now), db.paused_resources()
    return next((n for n in names if n in down or n in paused), None)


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
        elif (t := _owner(db, e, row)) is not None:
            pre[e["id"]] = (e, f"owned by open task #{t}")
        elif _unchanged(db, row, seen, now, keep):
            pre[e["id"]] = (e, "unchanged since it was last handled")
        elif (n := _paused(db, e, row)):
            pre[e["id"]] = (e, f"about {n}, which is paused")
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
