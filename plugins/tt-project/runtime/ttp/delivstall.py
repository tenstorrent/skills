"""Per-deliverable stall clock for open orders and promises (obligations.check calls check() per item).

An order's owner can keep running other work while the order itself gets nothing, so no run of the
owner counts here, nor daemon activity, a note, a chat reply or an alert about the item. Once an order
started (a promise: once made), its clock runs from its last evidence for this key: an owner's `ttp
obligation progress <key>` or milestone receipt, or the end of a hold that covered an owner (an open
user ask, a recorded outage, a model-free wait: obligations._ask_clocks and _sleep_clocks). While an
owner is so covered, nothing is raised. Past `coordinator.deliverable_clock_h` (default
obligations.CLOCK_S) one high must-act `deliverable_stalled` event per episode; new evidence ends the
episode and retires its event, and only a later stall opens the next one.
"""
from __future__ import annotations

import math

KIND = "deliverable_stalled"
HOLDS = ("ask", "outage", "sleep")


def clock_s(cfg) -> float:
    from .obligations import CLOCK_S
    try:
        v = float(((cfg or {}).get("coordinator") or {}).get("deliverable_clock_h")) * 3600
    except (TypeError, ValueError):
        return CLOCK_S
    return v if math.isfinite(v) and v > 0 else CLOCK_S


def adopt(p, st: dict, now: float) -> bool:
    """Make each open order's tasks that are still open its owners (obligations._attach): they get the owner
    note and can file evidence and holds for its key. A chat promise's tasks stay as they are. Returns whether
    a record changed."""
    from .obligations import CLOSED, _attach, _open
    changed = False
    for o in st["items"].values():
        pr = o.get("promise") or {}
        if pr.get("order") is not None and not pr.get("claim") and _open(o):
            tids = [t for t in pr.get("tasks") or [] if str(t) not in o["owners"]
                    and (row := p.db.task(int(t))) and row["status"] not in CLOSED]
            changed = bool(tids and _attach(p, o, tids, now, automatic=True)) or changed
    return changed


def start(o: dict) -> float | None:
    """When the clock of open order or promise `o` starts: an order's first owner run, a promise's record
    time or its first owner's attach if later; None for a claim, an unstarted order or one with no owner to file evidence (mustact and the due
    events cover those)."""
    pr = o.get("promise") or {}
    if not pr or pr.get("claim") or not o["owners"]:
        return None
    if pr.get("order") is not None:
        return pr.get("started")
    return max(float(o["created"]), min(float(own.get("since") or 0) for own in o["owners"].values()))


def last_evidence(o: dict, since: float) -> tuple[float, str]:
    """(when, what) of the newest evidence for `o`'s key, never before `since`."""
    at, what = since, "started, nothing filed since"
    for tid, own in o["owners"].items():
        ev = max(own.get("evidence") or [], key=lambda e: e["at"], default=None)
        for t, text in ((own.get("progress"), f"#{tid}: {ev['text'] if ev else 'progress'}"),
                        *((own.get(f"{h}_end"), f"#{tid}'s {h} hold ended") for h in HOLDS)):
            if t is not None and float(t) > at:
                at, what = float(t), text
    for name, m in (o.get("milestones") or {}).items():
        if (r := m.get("receipt")) and float(r["at"]) > at:
            at, what = float(r["at"]), f"milestone {name}: {r.get('evidence') or 'receipt'}"
    return at, what


def held(o: dict, cover: dict[str, tuple]) -> str | None:
    """'#<id> (<hold>)' of the first owner when every unfinished owner is held by an open ask, a recorded
    outage or a model-free wait; 'all finished' once every owner finished (the order's landing checks own
    that state); None while any owner could act."""
    kinds = {t: (cover.get(t) or ("",))[0] for t in o["owners"]}
    live = sorted((t for t, k in kinds.items() if k != "finished"), key=int)
    if not live:
        return "all finished"
    if all(kinds[t] in ("ask", "outage", "asleep") for t in live):
        return f"#{live[0]} ({' '.join(map(str, cover[live[0]][:2]))})"
    return None


def check(p, o: dict, cover: dict[str, tuple], now: float, cfg, raised: list[str]) -> bool:
    """Raise or end `o`'s stall episode. Returns whether `o` changed."""
    from .obligations import _must_act_data, _open, _raise, _retire, _order_line
    stall = o.get("stall") or {}
    since = start(o) if _open(o) else None
    if since is None:   # closed, dropped or no clock: an episode still open ends with it
        if stall.get("at") is None:
            return False
        o["stall"] = {"episode": stall["episode"], "at": None}
        _retire(p.db, now, "closed", prefix=f"obligation:{o['id']}:stall:")
        return True
    at, what = last_evidence(o, float(since))
    fp = f"obligation:{o['id']}:stall:{stall.get('episode', 0)}"
    if stall.get("at") is not None and at > stall["at"]:
        o["stall"] = {"episode": stall["episode"], "at": None}
        _retire(p.db, now, "new evidence", fp)
        return True
    if stall.get("at") is not None or now - at < clock_s(cfg) or held(o, cover):
        return False
    o["stall"] = {"episode": stall.get("episode", 0) + 1, "at": at}
    fp = f"obligation:{o['id']}:stall:{o['stall']['episode']}"
    ids = sorted(int(t) for t in o["owners"])
    status = {str(t["id"]): t["status"] for t in
              p.db.q(f"SELECT id, status FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids)}
    owners = ", ".join(f"#{t} ({status.get(str(t), 'gone')})" for t in ids)
    text = ((_order_line(o) if o["promise"].get("order") is not None else f"Promise {o['id']}: {o['text']}")
            + f"\nNo evidence for {o['id']} in {(now - at) / 3600:.1f} h (last: {what}); owners {owners}. "
              f"Their other work does not count. Have an owner record what it made "
              f"(`ttp obligation progress {o['id']} \"<commit, file or URL>\"`), wake or start the task that "
              f"produces it; a reply alone does not move it. Never start around a hold, pause or spend cap: say "
              f"in that chat what holds it and until when.")
    if _raise(p.db, now, fp, KIND, text, ids[0], _must_act_data(o)):
        raised.append(fp)
    return True


def digest(o: dict, now: float) -> str:
    """'; last evidence <h> h ago: <what>' for a started order or promise, else ''."""
    since = start(o)
    if since is None:
        return ""
    at, what = last_evidence(o, float(since))
    return f"; last evidence {(now - at) / 3600:.1f} h ago: {what[:120]}"
