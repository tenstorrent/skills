"""Repeat high-severity events about a machine under a known outage join its episode, not a new turn.

A machine with an open known outage (`ttp machines outage`, machine_ledger.outage_entries) is one episode,
from its earliest entry's start. The first high or critical event of each kind about it wakes the
coordinator as usual; a later one of the same kind, while the episode lasts, is folded into it: marked
handled without a model run and counted in wake_decisions (gate `outage`). An event is about the machine when
its fingerprint names it as one of its `:` parts (the alias, or `<alias>-...`; the longest known alias
wins, so a box named after another is its own machine), or its data's `machine` or `resource` does.
Folded too: repeat must-act stale-gate items, one per task waiting on the dead route. Never folded: user and
chat sources, must-act items about promises, orders, urgent messages and missing entries, a blocker sweep,
and events of a task a deadline hangs on (eventhold.hot). When an
episode that folded events ends (the machine has no known outage left; a renewed or partly cleared one goes
on), one normal event says so, which wakes the coordinator once."""
from __future__ import annotations

import json

KEY = "outage_folds"   # kv: {alias: {"since", "kinds": {kind: its first event id}, "count", "folded": [first ids]}}
GATE = "outage"
END_KIND = "outage_fold_end"
SEVERE = ("high", "critical")


def _episodes(now: float) -> dict[str, float]:
    from . import machine_ledger
    return {alias: min(float(e.get("since") or 0) for e in entries.values())
            for alias, entries in machine_ledger.outage_entries(now).items() if entries}


def _names(part: str, alias: str) -> bool:
    return part == alias or part.startswith(alias + "-")


def _about(fp: str, data: dict, known) -> str | None:
    """The machine an event names, the longest known alias first."""
    parts = [p for p in str(fp or "").split(":") if p]
    parts += [str(data.get(k)) for k in ("machine", "resource") if data.get(k)]
    return next((a for a in sorted(known, key=len, reverse=True) if any(_names(p, a) for p in parts)), None)


def _never(e: dict) -> bool:
    from . import mustact, obligations, sweep
    src = str(e.get("source") or "")
    return src.startswith(("chat", "user")) or e["kind"] == sweep.SWEEP_KIND or e["kind"] in (
        *obligations.MUST_ACT_KINDS, mustact.REWAKE_KIND, mustact.URGENT_MSG_KIND, mustact.MISSING_KIND)


def screen(db, queued: list[dict], now: float) -> list[dict]:
    """`queued` less the events folded into a known outage's episode, which are settled and counted."""
    from . import eventhold, machines, wakesettle
    severe = [e for e in queued if e.get("severity") in SEVERE and not _never(e)]
    if not severe:
        return queued
    episodes = _episodes(now)
    if not episodes:
        return queued
    fps = {r["id"]: r["fingerprint"] for r in db.q(
        f"SELECT id, fingerprint FROM events WHERE id IN ({','.join('?' * len(severe))})", [e["id"] for e in severe])}
    known = set(machines.load()) | set(episodes)
    state = {a: s for a, s in (db.kv(KEY) or {}).items() if a in episodes}
    folded = []
    for e in severe:
        data = json.loads(e.get("data") or "{}") if isinstance(e.get("data"), str) else (e.get("data") or {})
        alias = _about(fps.get(e["id"]), data if isinstance(data, dict) else {}, known)
        if alias not in episodes or eventhold.hot(db, [e], now):
            continue
        ep = state.setdefault(alias, {"since": episodes[alias], "kinds": {}, "count": 0, "folded": []})
        first = ep["kinds"].setdefault(e["kind"], e["id"])   # the episode's first event of a kind wakes
        if first != e["id"]:
            ep["count"] = ep.get("count", 0) + 1
            if len(ep["folded"]) < 20:   # the end event names the first few
                ep["folded"].append(e["id"])
            folded.append(e)
    db.set_kv(KEY, {**(db.kv(KEY) or {}), **state})
    if not folded:
        return queued
    ids = [e["id"] for e in folded]
    db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
    wakesettle.record(db, GATE, "skip", folded, now, why="joined a known outage's episode")
    return [e for e in queued if e["id"] not in ids]


def ended(db, now: float) -> int:
    """Raise one event for each episode that folded events and is over; forget the over ones. Returns how many."""
    state = db.kv(KEY) or {}
    if not state:
        return 0
    episodes = _episodes(now)
    over = {a: s for a, s in state.items() if a not in episodes}
    if not over:
        return 0
    for alias, s in over.items():
        if s.get("count"):
            db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
                 (now, "daemon", END_KIND, f"{END_KIND}:{alias}:{s.get('since')}", "normal",
                  f"The known outage on {alias} is over; {s['count']} high-severity events about it joined "
                  f"its episode without a turn (first events {s['folded']}). Check what it held.", "queued"))
    db.set_kv(KEY, {a: s for a, s in state.items() if a not in over})
    return sum(1 for s in over.values() if s.get("count"))
