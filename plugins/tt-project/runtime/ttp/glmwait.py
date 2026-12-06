"""A bounded, visible wait for GLM's window (release flag `glm_quota_wait`, rollout.py; off by default).

A GLM-picked run (its route entry carries codearm.KEY or glmwork.KEY 'glm') that would start on its core
fallback model because GLM's quota bucket is empty (quota), the endpoint's pacing sheds it (paced) or its
routed slots stayed full past route.wait_s (busy_wait_expired) waits model-free for GLM's next window
instead, but only while that window opens within providers.chat.glm_wait_max_min (default 30) of now, and
never longer than that in total for the task: the minutes of its earlier waits (kv `glm_waited`, kept across
restarts) count, so a task held, fallen back and held again waits only what is left; then it falls back as before. A wait counts
only up to its window (`_waited`): a task another gate holds past it (a full slot, a busy resource, the budget) is not waiting for GLM.
`end_unheld`, run at every start-loop pass, ends a wait whose task is no longer held by the wait itself (another gate holds it, it is not
re-tried, the wait is older than the bound, or its waits reached the bound in total). Urgent and user-ordered work
never waits (the caller's `exempt`: the cause name it stores, `fallback_stay_cause`). The quota alternate (modelquota.route) comes first: a run it takes
routes with fallback 'none' and never waits here. No in-flight cap is raised.

The wait shows: kv `glm_wait` ({task id: {since, until, reason, tier, max_min, then}}) feeds `ttp status`
(words) and is cleared once the task starts. Each wait that ends appends one line to state/glmwait.jsonl
(task, project, tier, since, started, waited_s, total_s (all the task's waits so far), reason, outcome
glm|alternate|sonnet, or held for a wait another gate ended, end) and its seconds to the block ledger (rule glm_wait)."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Callable

FLAG = "glm_quota_wait"
KV = "glm_wait"
KV_TOTAL = "glm_waited"                        # {task id: {"s": seconds waited in all its ended waits, "ts": last end}}
FILE = "glmwait.jsonl"
RULE = "glm_wait"                              # its block ledger rule (blockledger.append)
REASONS = ("quota", "paced", "busy_wait_expired")   # route fallbacks a GLM-picked run waits out
MAX_KEY = "glm_wait_max_min"                   # providers.chat setting
MAX_MIN = 30.0
STALE_S = 86400                                # a kept wait whose task never started again is dropped


def on(project: str, raw: dict | None) -> bool:
    """Whether the flag is on: the project's own `route.glm_work.quota_wait` value wins, else the rollout."""
    from . import rollout
    try:
        key = rollout.FLAGS[FLAG]["key"]
        if rollout.own_setting(raw, key):
            node = raw
            for part in key.split("."):
                node = node[part]
            return bool(node)
        return rollout.by_rollout(FLAG, project)[0]
    except Exception:
        return False


def max_s(cfg: dict) -> float:
    v = ((cfg.get("providers") or {}).get("chat") or {}).get(MAX_KEY)
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
    return 60.0 * (float(v) if ok else MAX_MIN)


def picked(routed: dict | None) -> bool:
    from . import codearm, glmwork
    return bool(routed) and "glm" in (routed.get(codearm.KEY), routed.get(glmwork.KEY))


def window(cfg: dict, routed: dict, since: float, now: float, live: bool = True) -> float:
    """When GLM's next window opens for this fallback: the empty bucket's refill (quota); the quota's reset
    when it is exhausted, else the next UTC hour but never before a reset the quota reports (paced);
    unknown, so the bound (busy_wait_expired). `live` False (a past run read back) ignores the quota file's
    current state, which says nothing of that moment: a paced window is then the next UTC hour."""
    from . import glmquota, modelquota
    if routed["fallback"] == "quota":
        return float((routed.get(modelquota.KEY) or {}).get("until") or 0)
    if routed["fallback"] == "paced":
        v = glmquota.view(cfg, now) if live else {}
        if v.get("exhausted") and v.get("reset"):
            return float(v["reset"])
        return max((now // glmquota.HOUR_S + 1) * glmquota.HOUR_S, float(v.get("reset") or 0))
    return since + max_s(cfg)


def room_in(cfg: dict, routed: dict, now: float) -> float | None:
    """Seconds until GLM had room at this start, 0 when it had room now, None when that cannot be told: stored
    as `window_s` on a start that stays on its core model, so a skip that was not needed shows up afterwards.
    A quota fallback reads its bucket's refill; a paced one reads GLM's live quota (short: the wait to its
    reset, else the next UTC hour); a busy_wait_expired start is about full slots, not GLM's quota, and
    stays None."""
    from . import glmquota, modelquota
    if routed.get("fallback") == "quota":
        until = float((routed.get(modelquota.KEY) or {}).get("until") or 0)
        return round(max(0.0, until - now), 1) if until else None
    if routed.get("fallback") == "paced":
        v = glmquota.view(cfg, now)
        if not v:
            return None
        if not v.get("short"):
            return 0.0
        return round(max(0.0, window(cfg, routed, now, now) - now), 1)
    return None


def _then(cfg: dict) -> str:
    from . import glmwork
    fb = (((cfg.get("route") or {}).get(glmwork.KEY) or {}).get("fallback") or {})
    return str(fb.get("model") or glmwork.FALLBACK["model"]).capitalize()


def waits(db, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    got, _ = db.kv_dict(KV)
    return {k: w for k, w in got.items() if isinstance(w, dict) and now - float(w.get("since") or 0) < STALE_S}


def totals(db, now: float | None = None) -> dict:
    """{task id: seconds the task has waited in its ended waits}; one not extended for STALE_S is dropped."""
    now = time.time() if now is None else now
    got, _ = db.kv_dict(KV_TOTAL)
    return {k: v for k, v in got.items() if isinstance(v, dict) and now - float(v.get("ts") or 0) < STALE_S}


def fallback_stay_cause(routed: dict, exempt, enabled: bool, waited: bool, beyond: bool) -> str:
    """Why a REASONS fallback starts on its core model, stored on the route entry as `capacity_cause`:
    `exempt` (a cause name, or true for wait_skipped_exempt), a wait before it (start_wait_expired), the flag
    off (wait_off), GLM's window ending past the wait left (`beyond`: window_beyond_bound), else other (no
    window known, or one already open)."""
    if routed.get("fallback") not in REASONS:
        return ""
    if exempt:
        return exempt if isinstance(exempt, str) else "wait_skipped_exempt"
    if waited or routed.get("waited_s") is not None:
        return "start_wait_expired"
    if not enabled:
        return "wait_off"
    return "window_beyond_bound" if beyond else "other"


def gate(db, cfg: dict, project: str, task: dict, routed: dict, now: float, exempt: bool | str, enabled: bool) -> dict | None:
    """The wait `task` keeps now (its kv entry), or None: it starts as routed, and a wait it kept ends
    (recorded). It waits only with the flag `enabled`, not `exempt`, GLM-picked and a REASONS fallback;
    a start that does not wait carries its `fallback_stay_cause`."""
    all_w = waits(db, now)
    tid = str(task["id"])
    w = all_w.get(tid)
    left, until = 0.0, 0.0
    if not exempt and routed["fallback"] in REASONS:
        since = now - _waited(w, now) if w else now   # a wait renewed past its window: that time is not GLM wait
        left = max_s(cfg) - float(totals(db, now).get(tid, {}).get("s") or 0) - (now - since)
        until = window(cfg, routed, since, now)
        if routed["fallback"] == "busy_wait_expired":
            until = min(until, now + left)   # no window is known: it waits what is left of the bound
        if enabled and picked(routed) and left > 0 and now < until <= now + left:
            all_w[tid] = {"since": since, "until": until, "reason": routed["fallback"], "tier": routed.get("tier"),
                          "max_min": max(1, math.ceil((now + left - since) / 60)), "then": _then(cfg)}
            db.set_kv(KV, all_w)
            return all_w[tid]
    if w:
        all_w.pop(tid)
        db.set_kv(KV, all_w)
        _record(db, project, task, routed, w, now, "exempt" if exempt else routed["fallback"])
    if cause := fallback_stay_cause(routed, exempt, enabled, bool(w) or left <= 0, until > now + left):
        routed["capacity_cause"] = cause
        if (room := room_in(cfg, routed, now)) is not None:
            routed["window_s"] = room
    return None


def end_unheld(db, cfg: dict, project: str, now: float, ready: set) -> None:
    """End each kept wait its task is no longer holding: its task is not queued and ready this pass
    (another gate holds it, or it is not re-tried) or the wait is older than glm_wait_max_min (its
    window passed and another gate kept the task since), or its waits reached that bound in total, so
    the task falls back at once."""
    all_w = waits(db, now)
    if not all_w:
        return
    tot = totals(db, now)
    for tid, w in list(all_w.items()):
        t = db.task(int(tid)) if tid.isdigit() else None
        held = bool(t) and t.get("status") == "queued" and t["id"] in ready
        bound = float(tot.get(tid, {}).get("s") or 0) + _waited(w, now) >= max_s(cfg)
        if held and not bound and now - float(w["since"]) < max_s(cfg):
            continue   # its task is ready, within the bound in total and in age: gate ends or renews the wait
        all_w.pop(tid)
        db.set_kv(KV, all_w)   # before its record, as in gate: a record that fails is not counted again
        own = held and bound
        _record(db, project, t or {"id": int(tid)}, None, w, now, (w.get("reason") or "quota") if own
                else "other hold", outcome_v="sonnet" if own else "held")


def outcome(routed: dict) -> str:
    from . import modelquota
    if routed["fallback"] != "none":
        return "sonnet"
    return "alternate" if (routed.get(modelquota.KEY) or {}).get("to") else "glm"


def _waited(w: dict, now: float) -> float:
    """A kept wait's GLM wait by `now`: from its since to its window at most."""
    return max(0.0, min(now, float(w.get("until") or 0)) - float(w["since"]))


def _record(db, project: str, task: dict, routed: dict | None, w: dict, now: float, end: str,
            outcome_v: str | None = None) -> None:
    """`outcome_v` overrides the outcome: a wait `end_unheld` ends has no start routed, so it is "held"
    (another gate holds its task) or "sonnet" (its waits reached the bound)."""
    from . import blockledger
    waited = round(_waited(w, now), 1)
    tot = totals(db, now)
    total = round(float(tot.get(str(task["id"]), {}).get("s") or 0) + waited, 1)
    tot[str(task["id"])] = {"s": total, "ts": now}
    db.set_kv(KV_TOTAL, tot)
    line = {"ts": now, "project": project, "task": task["id"], "tier": w.get("tier"), "since": w["since"],
            "started": now, "waited_s": waited, "total_s": total, "reason": w.get("reason"),
            "outcome": outcome_v if outcome_v is not None else outcome(routed), "end": end}
    with open(Path(db.path).parent / FILE, "a") as f:
        f.write(json.dumps(line) + "\n")
    blockledger.append(db, RULE, task["id"], waited, f"GLM window wait ({w.get('reason')}): {line['outcome']}",
                       source="daemon")


def words(w: dict, when: Callable[[float], str]) -> str:
    """The status words of a kept wait; `when` formats a time in the home zone."""
    return f"waiting for GLM's window at {when(float(w['until']))} (at most {w.get('max_min', round(MAX_MIN))} min), " \
           f"then {w.get('then') or 'its fallback model'}"


def shown(db, now: float | None = None) -> list[tuple[dict, dict]]:
    """(queued task, its wait) for each kept wait whose window is still ahead."""
    now = time.time() if now is None else now
    out = []
    for k, w in waits(db, now).items():
        if float(w.get("until") or 0) <= now:
            continue
        t = db.task(int(k)) if k.isdigit() else None
        if t and t["status"] == "queued":
            out.append((t, w))
    return out
