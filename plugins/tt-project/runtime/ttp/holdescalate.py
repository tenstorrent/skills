"""Hold escalation: ordered work held by a rule that is no safety gate proceeds on its own.

A task the user ordered (blockledger._ordered) that is blocked, waiting or deferred longer than
`coordinator.hold_escalate_min` (default 5; 0 off) is classified like the blocked-time ledger does
(blockledger.safety_of). A safety hold is never cleared: it raises one event per hold episode, none for a
held resource or a pause the user set. Any other hold raises one `hold_escalate` event naming the task,
the rule and the minutes, and, `coordinator.hold_proceed_min` (default 5; 0 escalate only) later, is
cleared unless a safety cite was added meanwhile. A deferral is an outside wait when it starts
itself: a `start_when` probe, or a start_after whose why or probe names a safety class by the same
classifier the deferral check uses (convgate.stored_class). It is shown, never raised. A hold escalates once, though it is recorded again. A hold on an open task, an ask, a resource or the task's own `retry_when` or `when` probe (not a `detach --check` one, whose job liveness
own_jobs_run reads) is left
alone: the root blocker is the thing to name. A check's self-fix task held at dispatch is released on a check result newer than its hold that still fails
(or after HEAL_WAIT_S with none), and cancelled once that passes (_healed). A task a hard run cap would refuse (runcap.why) is neither
escalated nor proceeded: its run_cap event is the one signal. A blocked or waiting hold starts no earlier than
the task's last run ended, so its age is this hold's. selfblock.raise_due runs this once a minute. A task on its own start_when or retry_when probe that runs fine (progress.probe_fine) or has had no check yet while a
detached job of its own runs is shown once as an own-wait (an event only where the hold would otherwise wake) and then settled with
no event (OWN_WAIT_KEY), until the probe or the job stops being fine."""
from __future__ import annotations

import json
import re
import time
import types
from pathlib import Path

from . import anchors, blockledger, convgate, progress, runcap, unblock
from .db import DB, deferral, without_deferral
from .project import DEFAULT_CONFIG
from .util import task_labels

KIND = "hold_escalate"
KEY = "holdescalate:episodes"   # kv: {"<task>:<hold start>": {"at": escalated, "rule", "safe"}}
QUIET_KEY = "holdescalate:quiet"   # kv: {"<task>": {"why", "seen"}} of holds kept quiet by known_cause
OWN_WAIT_KEY = "holdescalate:own_wait"   # kv: {"<task>": when} the own-wait holds already shown once
KEEP_S = 7 * 86400
DEFAULTS = {k: DEFAULT_CONFIG["coordinator"][k] for k in ("hold_escalate_min", "hold_proceed_min")}
OUTSIDE = "an outside wait"   # a deferral on a start_when probe: it starts itself once the outside condition holds
QUIET = ("held resource", "a pause or hold the user set", OUTSIDE)   # shown in the ledger, no wake
HEAL_WAIT_S = 3600   # how long a held self-fix waits for its heal check's next result before it is released
DETACH_CHECK = dict(unblock.SELF_PROBES)["detached jobs"]   # a probe on the task's own detached job: own_jobs_run reads its liveness
OPEN = re.compile(r"\bask:\d+|\blanded\b", re.I)   # waits on a user answer or another task's landing


def _cfg(raw: dict) -> dict:
    coord = raw.get("coordinator")
    return {**DEFAULTS, **{k: v for k, v in (coord if isinstance(coord, dict) else {}).items() if k in DEFAULTS}}


def _hold(db: DB, t: dict, now: float) -> dict | None:
    """{kind, start, reason} of the task's hold, or None when it is not one this module handles."""
    if t["status"] in ("blocked", "waiting"):
        eps = unblock._task_episodes(db, t, now)
        seg = eps[-1]["segments"][-1] if eps and eps[-1]["open"] else None
        ev = db.one("SELECT text FROM events WHERE task=? AND kind=? ORDER BY ts DESC, id DESC LIMIT 1",
                    (t["id"], f"task_{t['status']}"))
        reason = t["blocked_reason"] or blockledger._why((ev and ev["text"]) or "", t["id"], t["title"])
        start = seg["start"] if seg else float(t["updated"] or now)
        ran = db.one("SELECT MAX(ended) m FROM runs WHERE task=? AND role!='coordinator'", (t["id"],))
        return {"kind": t["status"], "start": max(start, float((ran and ran["m"]) or 0)), "reason": reason}
    if t["status"] == "queued" and (d := deferral(t)):
        reason = " ".join(str(d.get(k) or "") for k in ("why", "when")).strip() or "start_after"
        return {"kind": "deferred", "start": d.get("since") or float(t["created"] or now), "reason": reason,
                "probe": bool(d.get("when")), "cls": convgate.stored_class(t)}
    return None


def known_cause(db: DB, t: dict, now: float) -> str | None:
    """Why the task's hold already has a known end, or None: its machine has an open `ttp machines outage`
    (waitgate.outage_hold), or a resource it names is paused by the user (a pause lifts only on their word)."""
    from . import coordinator as coord, waitgate
    if (down := waitgate.outage_hold(t, {"retry_when": anchors.probe_wait(t) or ""}, now)):
        return f"known outage on {down[0]}"
    held = sorted(r for r, v in db.paused_resources().items() if v.get("by") == "user" and r in coord.task_resources(t))
    return f"user pause on {held[0]}" if held else None


def quiet_line(db: DB, now: float) -> str:
    """The daily review's one line: holds kept quiet in the last day because a recorded cause has a known end."""
    got = {k: v for k, v in (db.kv(QUIET_KEY, {}) or {}).items() if now - float(v.get("seen") or 0) < 86400}
    return ("Holds quiet under a known outage or user pause, 24 h: "
            + ("; ".join(f"#{k} ({v['why']})" for k, v in sorted(got.items(), key=lambda kv: int(kv[0]))) or "none"))


def on_open_task(db: DB, t: dict) -> bool:
    try:
        deps = json.loads(t["depends_on"] or "[]")
    except (TypeError, ValueError):
        return False
    return any((d := db.task(int(i))) and d["status"] not in unblock.ENDED for i in deps if str(i).isdigit())


def own_jobs_run(db: DB, t: dict, now: float) -> bool:
    """Its hand-off waits on its own detached jobs that still run (jobstop.waits_on_live_job): it is working on
    them, not held."""
    from .jobstop import waits_on_live_job
    return waits_on_live_job(types.SimpleNamespace(db=db, runs=Path(db.path).parent / "runs"), t, now)


def probe_on_own_jobs(db: DB, t: dict, now: float, since: float) -> bool:
    """The task waits on its own start_when or retry_when probe, which runs fine (progress.probe_fine: not yet,
    exit 1) or has not had its first check since the hold began at `since` (progress.probe_unchecked), while a detached job of its own
    still runs: it is working on its jobs, not held."""
    from . import detach
    from .jobstop import task_live_jobs
    ns = types.SimpleNamespace(db=db, runs=Path(db.path).parent / "runs")
    return (progress.probe_fine(db, t, now) or progress.probe_unchecked(db, t, since, now)) and any(
        not detach.step_failures(rc) for rc in task_live_jobs(ns, t["id"], now))   # a failed step is no work going on


def _event(db: DB, now: float, task: dict, text: str, data: dict) -> None:
    db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?,?)",
         (now, "daemon", KIND, f"{KIND}:{task['id']}:{data['start']:.0f}:{data['stage']}", "normal", text,
          json.dumps(data), "queued", task["id"]))


def _proceed(db: DB, t: dict, h: dict, rule: str, mins: int, now: float) -> bool:
    """Requeue the task (its attempt cap and a running run stand) and say so in its spec; False when refused."""
    if db.requeue(t["id"], by="holdescalate"):
        return False
    labels = without_deferral(json.loads(t["labels"] or "[]"))
    line = f"auto-proceeded past {rule} after {mins} min (holdescalate)"
    db.update_task(t["id"], labels=labels, not_before=None, spec=f"{t['spec'] or ''}\n{line}".strip())
    db.set_kv(f"holdescalate:proceeded:{t['id']}", {"rule": rule, "minutes": mins, "kind": h["kind"], "ts": now})
    blockledger.append(db, "auto-proceed", t["id"], 0, f"{rule} ({h['kind']}, {mins} min)", source="holdescalate")
    return True


def _healed(db: DB, t: dict, h: dict, now: float) -> bool | str:
    """A check's self-fix task (label heal:<name>) that dispatch held as a duplicate, so it never ran, is released on
    its check's own result, model-free: True once the check passed since the hold began (it healed by itself), "wait"
    until the check has run since then (HEAL_WAIT_S at most: a check that stopped running holds nothing), False when
    it still fails and for any other task or hold."""
    from . import heal
    name = next((x[len(heal.LABEL):] for x in task_labels(t) if x.startswith(heal.LABEL)), None)
    if name is None or not h["reason"].startswith("held at dispatch"):
        return False
    st = heal.state(db, name)
    if float(st.get("last_check") or 0) < h["start"]:
        return "wait" if now - h["start"] < HEAL_WAIT_S else False
    return st.get("status") == "healthy"


def _again(db: DB, t: dict, rule: str) -> bool:
    """True when this rule already let the task proceed and it has not run since: the rule put it straight back
    (a spent task budget), so another proceed would only loop."""
    prev = db.kv(f"holdescalate:proceeded:{t['id']}")
    return bool(prev and prev.get("rule") == rule and not db.one(
        "SELECT 1 FROM runs WHERE task=? AND started>?", (t["id"], float(prev.get("ts") or 0))))


def _left_out(db: DB, raw: dict, t: dict, rule: str, safety: str, fresh: bool) -> bool:
    """A convenience hold that raises nothing: a fresh one this rule let proceed and put straight back (one try
    per run, no loop), or one dispatch would refuse at once (its run_cap event already asks the coordinator)."""
    return safety == "convenience" and (fresh and _again(db, t, rule)
                                        or bool(runcap.why(None, raw, t, runcap.runs(db, t["id"])[0], db)))


def _prior(db: DB, state: dict, t: dict, rule: str) -> str | None:
    """The key of an earlier episode of this task under the same rule that no run has followed: a hold that
    is re-recorded (its start moves) is still the one hold and escalates once."""
    for key, v in state.items():
        if key.startswith(f"{t['id']}:") and v.get("rule") == rule and not db.one(
                "SELECT 1 FROM runs WHERE task=? AND started>?", (t["id"], float(v.get("at") or 0))):
            return key
    return None


def _say_own_wait(db: DB, raw: dict, t, h: dict, rule: str, safety: str, first: bool, mins: int, now: float) -> dict:
    """A hold that would wake says once why it will not; a quiet, left-out or already raised one stays quiet."""
    if first and safety not in QUIET and not _left_out(db, raw, t, rule, safety, True):
        _event(db, now, t, f"#{t['id']} {t['title'][:80]} waits on its own detached jobs; its probe has not failed "
               f"(no action; not raised again while that holds)",
               {"task": t["id"], "rule": "own jobs", "safety": OUTSIDE, "start": h["start"], "stage": "own-wait"})
    return {"task": t["id"], "rule": "own jobs", "minutes": mins, "safety": OUTSIDE, "did": "shown"}


def run(db: DB, cfg: dict | None, now: float) -> list[dict]:
    """Escalate and clear due holds; returns what it did: {task, rule, minutes, safety, did}."""
    from . import selfblock
    raw = selfblock._raw_config(db) or {}
    cfg = {**DEFAULTS, **(cfg if cfg is not None else _cfg(raw))}
    esc_s, proceed_s = float(cfg["hold_escalate_min"]) * 60, float(cfg["hold_proceed_min"]) * 60
    if esc_s <= 0:
        return []
    held = db.q("SELECT * FROM tasks WHERE status IN ('blocked','waiting','queued') ORDER BY id")
    ordered = blockledger._ordered(db, held)
    state = {k: v for k, v in (db.kv(KEY, {}) or {}).items()
             if isinstance(v, dict) and now - float(v.get("at") or 0) < KEEP_S}
    quiet = {k: v for k, v in (db.kv(QUIET_KEY, {}) or {}).items() if now - float(v.get("seen") or 0) < 86400}
    shown = {k: v for k, v in (db.kv(OWN_WAIT_KEY, {}) or {}).items() if now - float(v or 0) < KEEP_S}
    own = dict(shown)   # a task skipped this tick keeps its key; one checked and no longer settled drops it
    out = []
    for t in held:
        if t["id"] not in ordered or not (h := _hold(db, t, now)) or now - h["start"] < esc_s:
            continue
        if OPEN.search(h["reason"]) or on_open_task(db, t) or own_jobs_run(db, t, now):
            continue
        if h["kind"] == "blocked" and (probe := anchors.probe_wait(t)) and not DETACH_CHECK.search(probe):
            continue   # it waits on its own probe (exit 1: not yet): the sweep requeues it when that passes
        if why := known_cause(db, t, now):   # a recorded cause with a known end: no wake before it
            if (was := quiet.get(str(t["id"]))) is None or was["why"] != why or now - float(was["seen"]) > 3600:
                quiet[str(t["id"])] = {"why": why, "seen": now}   # seen moves hourly: no write per tick
            continue
        k = str(t["id"])
        rule = blockledger.rule_of(h["reason"])
        safety = OUTSIDE if h.get("probe") or h.get("cls") else blockledger.safety_of(f"{rule} {h['reason']}", "")
        mins = int((now - h["start"]) / 60)
        ep = f"{t['id']}:{h['start']:.0f}"
        if ep not in state and (prior := _prior(db, state, t, rule)):
            ep = prior
        seen = state.get(ep)
        if probe_on_own_jobs(db, t, now, h["start"]):   # a wait on its own jobs and a probe that runs fine: shown once, then no wake
            own[k] = shown.get(k) or now
            if k not in shown:
                out.append(_say_own_wait(db, raw, t, h, rule, safety, seen is None, mins, now))
            continue
        own.pop(k, None)
        if _left_out(db, raw, t, rule, safety, seen is None):
            continue
        if safety != "convenience":
            if seen is None and safety not in QUIET:
                _event(db, now, t, f"#{t['id']} {t['title'][:80]} held {mins} min by {rule} (safety: {safety})",
                       {"task": t["id"], "rule": rule, "safety": safety, "start": h["start"], "stage": "safety"})
            if seen is None:
                state[ep] = {"at": now, "rule": rule, "safe": True}
                out.append({"task": t["id"], "rule": rule, "minutes": mins, "safety": safety, "did": "shown"})
            continue
        if seen is None or seen.get("safe"):   # the hold was safety until a cite changed; its proceed clock starts now
            at = now
            state[ep] = {"at": at, "rule": rule, "safe": False}
            at_hhmm = time.strftime("%H:%M", time.localtime(at + proceed_s))
            tail = (f"; proceeds at {at_hhmm} unless you cite a safety gate" if proceed_s > 0
                    else "; it needs a safety cite or a fix")
            _event(db, now, t, f"#{t['id']} {t['title'][:80]} held {mins} min by {rule} (no safety gate named){tail}",
                   {"task": t["id"], "rule": rule, "safety": safety, "start": h["start"], "stage": "escalate",
                    "proceeds_at": at + proceed_s if proceed_s > 0 else None})
            out.append({"task": t["id"], "rule": rule, "minutes": mins, "safety": safety, "did": "escalated"})
        elif proceed_s > 0 and now - float(seen["at"]) >= proceed_s and not seen.get("done"):
            if (healed := _healed(db, t, h, now)) == "wait":
                continue
            seen["done"] = True
            if healed:
                db.update_task(t["id"], status="cancelled", blocked_reason="its heal check passed again: healed by itself")
                out.append({"task": t["id"], "rule": rule, "minutes": mins, "safety": safety, "did": "healed"})
            elif _proceed(db, t, h, rule, mins, now):
                out.append({"task": t["id"], "rule": rule, "minutes": mins, "safety": safety, "did": "proceeded"})
    if state != (db.kv(KEY, {}) or {}):
        db.set_kv(KEY, state)
    if quiet != (db.kv(QUIET_KEY, {}) or {}):
        db.set_kv(QUIET_KEY, quiet)
    ids = {t["id"] for t in held}
    own = {k: v for k, v in own.items() if int(k) in ids}   # a task no longer held: raised afresh next time
    if own != (db.kv(OWN_WAIT_KEY, {}) or {}):
        db.set_kv(OWN_WAIT_KEY, own)
    return out
