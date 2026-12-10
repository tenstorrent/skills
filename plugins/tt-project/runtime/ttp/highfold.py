"""A repeat high or critical event a coordinator turn already met and decided nothing on is folded, not a new turn.

Each coordinator turn records, per high or critical event it met, the event's signature (kind, source,
task, its text with numbers masked) and whether the turn decided anything. A later event with the same
signature within `coordinator.high_fold_window_s` (default 6 h; 0 turns this off) after a turn that
decided nothing on it is marked handled without a model run and counted in wake_decisions (gate `repeat`):
the same condition, already seen and left alone, is not a new fact. The window ends the fold, so a
condition that persists reaches a turn again; a turn that did decide on a signature clears it, so a repeat
after an action (the fix did not hold) wakes at once.

Never folded: user and chat sources, must-act items about promises, orders, urgent messages and missing
entries, a blocker sweep, an event of a task a deadline hangs on (eventhold.hot), and any event whose
signature no turn has met, so a new or changed high event wakes at once. Only events of a batch with no
message are folded."""
from __future__ import annotations

import hashlib
import re
import time

KEY = "high_fold_seen"   # kv: {signature: {"ts", "noop", "run"}} the last turn that met each high event
GATE = "repeat"
SEVERE = ("high", "critical")
DEFAULT_WINDOW_S = 6 * 3600.0
MAX_SEEN = 400
_NUM = re.compile(r"\d+(?:\.\d+)?")


def window(cfg: dict) -> float:
    try:
        return max(float((cfg.get("coordinator") or {}).get("high_fold_window_s", DEFAULT_WINDOW_S)), 0.0)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_S


def signature(e: dict) -> str:
    text = " ".join(_NUM.sub("#", str(e.get("text") or "")).split())
    raw = "|".join(str(x) for x in (e.get("kind"), e.get("source"), e.get("task"), text))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _rows(db, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    return [dict(r) for r in db.q(
        f"SELECT id, kind, source, task, severity, text FROM events WHERE id IN ({','.join('?' * len(ids))})",
        list(ids))]


def record(db, cfg: dict, event_ids: list[int], decided: bool, run: int | None = None,
           now: float | None = None) -> int:
    """After a turn: remember each high event it met, and whether it acted. Returns how many were recorded."""
    if not window(cfg):
        return 0
    now = time.time() if now is None else now
    rows = [r for r in _rows(db, event_ids) if r["severity"] in SEVERE]
    if not rows:
        return 0
    seen = {s: v for s, v in (db.kv(KEY) or {}).items() if isinstance(v, dict) and now - float(v.get("ts", 0)) < 86400}
    for r in rows:
        seen[signature(r)] = {"ts": now, "noop": not decided, "run": run}
    keep = sorted(seen.items(), key=lambda kv: float(kv[1].get("ts", 0)))[-MAX_SEEN:]
    db.set_kv(KEY, dict(keep))
    return len(rows)


def _never(e: dict) -> bool:
    from . import mustact, obligations, sweep
    src = str(e.get("source") or "")
    return src.startswith(("chat", "user")) or e["kind"] == sweep.SWEEP_KIND or e["kind"] in (
        *obligations.MUST_ACT_KINDS, mustact.REWAKE_KIND, mustact.URGENT_MSG_KIND, mustact.MISSING_KIND)


def screen(db, cfg: dict, queued: list[dict], now: float) -> list[dict]:
    """`queued` less the high events a no-op turn already met within the window, which are settled and counted."""
    keep = window(cfg)
    if not keep:
        return queued
    from . import eventhold, wakesettle
    severe = [e for e in queued if e.get("severity") in SEVERE and not _never(e)]
    if not severe:
        return queued
    seen = db.kv(KEY) or {}
    if not seen:
        return queued
    by_id = {r["id"]: r for r in _rows(db, [e["id"] for e in severe])}
    folded = []
    for e in severe:
        row = by_id.get(e["id"])
        prev = seen.get(signature(row)) if row else None
        if not prev or not prev.get("noop") or now - float(prev.get("ts", 0)) >= keep or eventhold.hot(db, [e], now):
            continue
        folded.append(e)
    if not folded:
        return queued
    ids = [e["id"] for e in folded]
    db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
    wakesettle.record(db, GATE, "skip", folded, now, why="the same high event a no-op turn already met")
    return [e for e in queued if e["id"] not in ids]
