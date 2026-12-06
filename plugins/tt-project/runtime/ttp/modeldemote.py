# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Live model demotion: a chat model that does worse than the next eligible model in a task class stops
being picked for that class. Model-free; it generalizes modeltrip.py's routed-vs-core tripwire to model vs
model.

A sample is a task that ended done or failed in the last `days` whose first worker run ran on the chat
provider: its model and class ("review" for a review, else the run's tier) are that run's; a run a mid-run
swap (chatbridge.py) finished on a stand-in is the stand-in's sample (modelrank.ran), never the asked-for model's. It is bad by
modeltrip's rules (failed, a run's checks failed, a review of it failed, rework) or when a run of it fell
back on the model's own malformed output or missing hand-off, handed off failed or handed back work it could do
(_run_end). A task whose last chat run ended outside the model (an endpoint, transport, refusal, quota or timeout end,
or a hand-back of a task that talks to a person, glmwork.talks_to_person) is inconclusive, neither a success nor a
failure, unless a run of it shows the model's own fault. Per class, the models are ordered by the class's
ranking (providers.chat.class_ranking.<class> where set, else modelrank.ranking). A model's peer is the
next model below it with `min_samples` samples that is not demoted or parked (else the nearest above).
check demotes a model for a class once both have `min_samples` samples and its bad rate exceeds the
peer's by more than `margin_pts` points, or, in a `fast_classes` class, its median wall time is over
`slow_x` times the peer's. It parks the model (modelrank.PARKED: weekly bench recheck only) once its
malformed or no_handoff share passes `fault_share`, or its last bench score is under `floor` of the best
benched. Only samples and bench scores newer than the model's last record count, so a demotion ended by a
bench pass or a promote starts from fresh evidence. Each new action is one low alert and one coordinator
digest line (digest_lines).

A demotion (kv DEMOTED per "<model>|<class>", class "*": every class) makes modelrank treat the model as
down for that class: routed starts run the next ranked model instead, and better() never picks it. Only
a newer passing bench score (modelbench.verdict) ends the detector's demotion. `ttp model
demote|promote|park|unpark` records the setter (configwho); a lower setter (harness < coordinator <
user) never overrides a higher one's record, except that a coordinator's promote or unpark only resets
the evidence: the detector may act again on new samples. A user's record, and a coordinator's demote or park,
hold the detector off. Where a run's records cannot show that its end was ours (a run
that lost a bridge we cut, a guard refusing a step the model was asked to take), `ttp model neutral <run>
--why <cause>` records the cause (NEUTRAL_RUN) and _run_end reads that run as ours. Settings: providers.chat.demote (DEFAULTS).
"""
from __future__ import annotations

import statistics
import time
from pathlib import Path
from fractions import Fraction

from . import codearm, credits, glmwork, inflight, modelrank, modeltrip, route
from .hook import HANDOFF_STATES
from .util import read_dict

DEMOTED = "model_demoted:"    # kv per "<model>|<class>": {"state": "demoted"|"promoted", "at", "by", "why", ...}
UNPARKED = "model_unparked:"  # kv per model: {"at", "by"} of the last unpark (a user's holds parks off)
NEUTRAL_RUN = "model_neutral:"  # kv per run id: {"at", "by", "why"}, a coordinator's or user's override (set_neutral)
ANY = "*"
LOG_KEY = "model_demote_log"  # kv: the last actions [{at, model, class, action, why}] (digest_lines)
DEFAULTS = {"min_samples": 8, "margin_pts": 15.0, "days": 7, "slow_x": 2.0, "floor": 0.5, "fault_share": 0.2,
            "fast_classes": ["babysit"]}
FAULTS = ("malformed", "no_handoff")   # a fallback that is the model's own malformed output or missing hand-off
NEUTRAL = tuple(x for x in (*route.FAULTS, *glmwork.INFRA_CAUSES) if x not in FAULTS)
RANK = {"user": 3, "coordinator": 2}   # setters above the detector ("harness", 1); anyone else is 0
KEEP = 50


def settings(cfg: dict) -> dict:
    raw = (((cfg.get("providers") or {}).get(route.TO) or {}).get("demote"))
    out = dict(DEFAULTS)
    for k, v in (raw.items() if isinstance(raw, dict) else ()):
        if k == "fast_classes" and isinstance(v, list) and all(isinstance(c, str) for c in v):
            out[k] = list(v)
        elif k in DEFAULTS and k != "fast_classes" and isinstance(v, (int, float)) and not isinstance(v, bool) \
                and v >= (k == "min_samples"):
            out[k] = v
    prefs = (((cfg.get("providers") or {}).get(route.TO) or {}).get("class_prefs")) or {}
    out["fast_classes"] = sorted({*out["fast_classes"], *(c for c, v in (prefs.items() if isinstance(prefs, dict)
                                                                         else ()) if (v or {}).get("prefer") == "fast")})
    return out


def class_ranking(cfg: dict, cls: str) -> list[str]:
    """The class's own ranking (an account value where the project sets none), else model_ranking."""
    v = ((((cfg.get("providers") or {}).get(route.TO) or {}).get("class_ranking")) or {}).get(cls)
    if v is None:
        from .project import account_value
        acct = account_value(f"providers.{route.TO}.class_ranking")
        v = acct.get(cls) if isinstance(acct, dict) else None
    try:
        own = modelrank.ranking_of(v)
    except ValueError:
        own = []
    off = modelrank.excluded(cfg) if own else set()
    return [m for m in own if m not in off] or modelrank.ranking(cfg)


def _rank(setter: dict | None) -> int:
    r = (setter or {}).get("by")
    return RANK.get(r, 1 if r == "harness" else 0)


def _pins_harness(rec: dict, action: str) -> bool:
    """Whether a user's record or a coordinator's negative action holds the automatic judge off."""
    rank = _rank(rec.get("by"))
    return rank == RANK["user"] or rank == RANK["coordinator"] and (
        rec.get("state") == "demoted" if action == "demote" else not rec.get("unpark"))


def record(db, model: str, cls: str) -> dict:
    return db.kv(f"{DEMOTED}{model}|{cls or ANY}") or {}


def demoted(db, model: str, cls: str, now: float) -> bool:
    """`model` is demoted for `cls` (or every class); a detector demotion ends at a newer passing bench."""
    from . import modelbench
    for c in dict.fromkeys([cls or ANY, ANY]):
        rec = record(db, model, c)
        if rec.get("state") == "demoted" and not (
                _rank(rec.get("by")) <= 1 and modelbench.verdict(model, float(rec.get("at") or 0), now) == "passed"):
            return True
    return False


def set_state(db, model: str, cls: str, action: str, setter: dict, now: float, why: str = "", **stats) -> str:
    """Apply `action` (demote, promote, park, unpark) for `model` by `setter` (configwho.by); '' once done,
    else why it was refused (a higher setter's record stands)."""
    key = f"{DEMOTED}{model}|{cls or ANY}"
    if action in ("park", "unpark"):   # the newer of the model's park and unpark records
        old = max((db.kv(k + model) or {} for k in (modelrank.PARKED, UNPARKED)),
                  key=lambda r: float(r.get("at") or 0))
    else:
        old = db.kv(key)
    if old and _rank(old.get("by")) > _rank(setter) and (_rank(setter) != 1 or _pins_harness(old, action)):
        who = (old.get("by") or {}).get("by")
        state = ("unparked" if old.get("unpark") else "parked") if action in ("park", "unpark") else old.get("state")
        return f"{model} was {state} by the {who}; " \
               f"only the {who} changes that"
    if action == "park":
        db.set_kv(modelrank.PARKED + model, {"at": now, "why": why or "set", "by": setter, **stats})
    elif action == "unpark":
        db.x("DELETE FROM kv WHERE key=?", (modelrank.PARKED + model,))
        db.set_kv(UNPARKED + model, {"at": now, "by": setter, "unpark": True})
    else:
        db.set_kv(key, {"state": "demoted" if action == "demote" else "promoted", "at": now, "by": setter,
                        "why": why or "set", **stats})
    entry = {"at": now, "model": model, "class": cls or ANY, "action": action, "why": why or "set",
             "by": setter.get("by")}
    db.set_kv(LOG_KEY, [*(db.kv(LOG_KEY) or []), entry][-KEEP:])
    return ""


def neutral_run(db, run_id: int) -> bool:
    """Whether a coordinator or the user marked this run's end as ours, not the model's."""
    return bool(db.kv(f"{NEUTRAL_RUN}{run_id}"))


def neutral_outcome(s: dict) -> None:
    """Reconcile one task's model faults, our last run, its task end and any review or rework."""
    # The model's own fault outweighs an inconclusive end: a bad run, a failed review, or rework of
    # work it handed off itself (not of core's redo after it).
    own = s.pop("own")
    s["neutral"] &= not (s["bad"] and own)
    s["bad"] |= s.pop("failed") and not s["neutral"]


def set_neutral(db, run_id: int, setter: dict, now: float, why: str) -> str:
    """Record that run `run_id` ended on our side, not the model's; '' once done, else why it was refused."""
    if _rank(setter) < RANK["coordinator"]:
        return "only the coordinator or the user marks a run neutral"
    if not why.strip():
        return "say the cause with --why"
    if not db.one("SELECT 1 FROM runs WHERE id=?", (run_id,)):
        return f"this project has no run {run_id}"
    db.set_kv(f"{NEUTRAL_RUN}{run_id}", {"at": now, "by": setter, "why": why.strip()})
    return ""


def _run_end(p, r, fell: str) -> str:
    """How a chat run `r` of a judged task ended: "bad" on the model's own fault (malformed output, no hand-off,
    failed checks, a failed hand-off, a hand-back of work it could do), "ours" outside the model (an endpoint,
    transport, refusal, quota or timeout end, a hand-back of a task that talks to a person or on an advisor's
    transport error), else "" (its hand-off: the task's end judges it). A run marked neutral (set_neutral) is
    "ours" whatever its records say."""
    if neutral_run(p.db, r["id"]):
        return "ours"
    if fell in FAULTS or modeltrip.checks_failed(p, r["id"]):
        return "bad"
    if fell in NEUTRAL:
        return "ours"
    run_dir = Path(r["dir"]) if r["dir"] else p.runs / str(r["id"])
    result = read_dict(run_dir / "result.json")
    bounce = codearm.bounce_reason(result)
    if fell == route.BOUNCE or bounce:
        return "ours" if glmwork.talks_to_person(dict(r)) or credits.transport_error(bounce) else "bad"
    if result.get("status") == "failed":
        ended = read_dict(run_dir / "exit.json")
        bridge = ended["bridge"] if isinstance(ended.get("bridge"), dict) else {}
        upstream = bridge["upstream"] if isinstance(bridge.get("upstream"), dict) else {}
        return "ours" if ended.get("stopped") == "timeout" or str(bridge.get("last_fault") or "") not in ("", *FAULTS) \
            or upstream.get("status") in inflight.REFUSALS else "bad"
    return "ours" if result.get("status") not in HANDOFF_STATES and r["status"] in glmwork.INFRA_ENDS else ""


def samples(p, cfg: dict, since: float, until: float) -> dict[int, dict]:
    """{task id: {model, cls, at, wall, bad, fault, neutral}} for tasks whose first worker run ran on chat."""
    import json
    out: dict[int, dict | None] = {}
    for r in p.db.q("SELECT r.id, r.task, r.provider, r.model, r.status, r.started, r.note, r.dir, "
                    "t.kind, t.status AS task_status, t.title, t.spec, t.reply_chat FROM runs r "
                    "JOIN tasks t ON t.id=r.task WHERE r.role='worker' AND r.started>=? AND r.started<? "
                    "AND t.status IN ('done','failed') ORDER BY r.id", (since, until)):
        try:
            ent = json.loads(r["note"] or "{}").get(route.KEY) or {}
        except (TypeError, ValueError, AttributeError):
            ent = {}
        on = r["provider"] == route.TO and bool(r["model"])
        if r["task"] not in out:   # the first run decides the task's model and class
            out[r["task"]] = {"model": modelrank.ran(r["model"], r["note"])[0], "cls": "review" if r["kind"] == "review"
                              else str(ent.get("tier") or "standard"), "at": float(r["started"]),
                              "wall": ent.get("wall_s"), "bad": False, "fault": False, "neutral": False, "own": False,
                              "failed": r["task_status"] == "failed"} if on else None
        if (s := out[r["task"]]) is None or not on or modelrank.ran(r["model"], r["note"])[0] != s["model"]:
            continue   # another model's run (a quota alternate, a stand-in) is not this model's outcome
        fell = str(ent.get("fallback") or "")
        end = _run_end(p, r, fell)
        s["fault"] |= fell in FAULTS
        s["bad"] |= end == "bad"
        s["own"] |= end != "ours"
        s["neutral"] = end == "ours"   # the task's last chat run decides whether its end is the model's
    marked = modeltrip.mark_reworked(p.db, {i: s for i, s in out.items() if s}, since)
    for s in marked.values():
        neutral_outcome(s)
    return marked


def _excluded(db, model: str, cls: str, now: float) -> bool:
    return demoted(db, model, cls, now) or modelrank.parked(db, model, now)


def check(p, cfg: dict, now: float | None = None) -> list[dict]:
    """Demote or park each model past its gates; returns the new actions ({model, class, action, why, ...})."""
    from . import configwho, modelbench
    st, now = settings(cfg), time.time() if now is None else now
    db, harness, new = p.db, configwho.by("harness", via="modeldemote"), []
    per: dict[tuple[str, str], list[dict]] = {}
    for s in samples(p, cfg, now - st["days"] * 86400, now).values():
        if s["neutral"]:
            continue
        per.setdefault((s["cls"], s["model"]), []).append(s)
    bench = modelbench.models()
    best = max((float(r.get("score") or 0) for r in bench.values()), default=0.0)
    for m in sorted({m for _, m in per} | {m for m in modelrank.ranking(cfg) if m in bench}):   # parked: a buggy
        # model (its own faults) or a bench under the floor
        last = max(float((db.kv(k + m) or {}).get("at") or 0) for k in (modelrank.PARKED, UNPARKED))
        got = [s for (_, mm), ss in per.items() if mm == m for s in ss if s["at"] > last]   # since its last park
        faults = sum(s["fault"] for s in got)
        rec = bench.get(m) or {}
        score = rec.get("score") if float(rec.get("at") or 0) > last else None
        why = f"malformed or no hand-off in {faults}/{len(got)} tasks" if len(got) >= st["min_samples"] and \
            faults > st["fault_share"] * len(got) else f"bench {score:.2f}, under {st['floor']:g} of the best " \
            f"{best:.2f}" if score is not None and best and float(score) < st["floor"] * best else ""
        if why and not modelrank.parked(db, m, now) and not set_state(db, m, ANY, "park", harness, now, why):
            new.append({"model": m, "class": ANY, "action": "park", "why": why})
    for (cls, m), mine in sorted(per.items()):
        rec = record(db, m, cls)
        mine = [s for s in mine if s["at"] > float(rec.get("at") or 0)]   # an ended demotion or promote resets it
        if len(mine) < st["min_samples"] or _excluded(db, m, cls, now) or _pins_harness(rec, "demote"):
            continue
        order = [*class_ranking(cfg, cls)]
        order += sorted(x for (c, x) in per if c == cls and x not in order)
        i = order.index(m)
        ok = [x for x in order if x != m and len(per.get((cls, x), ())) >= st["min_samples"]
              and not _excluded(db, x, cls, now)]
        peer = next((x for x in ok if order.index(x) > i), None) or next((x for x in reversed(ok)), None)
        if peer is None:
            continue
        theirs = per[(cls, peer)]
        mb, mn, pb, pn = sum(s["bad"] for s in mine), len(mine), sum(s["bad"] for s in theirs), len(theirs)
        why = ""
        if 100 * (mb * pn - pb * mn) > Fraction(st["margin_pts"]) * mn * pn:   # exact, as in modeltrip
            why = f"went wrong {mb}/{mn} against {peer}'s {pb}/{pn}, over {st['margin_pts']:g} points worse"
        elif cls in st["fast_classes"]:
            mw = [float(s["wall"]) for s in mine if isinstance(s["wall"], (int, float))]
            pw = [float(s["wall"]) for s in theirs if isinstance(s["wall"], (int, float))]
            if mw and pw and statistics.median(mw) > st["slow_x"] * statistics.median(pw):
                why = f"median {statistics.median(mw):.0f}s against {peer}'s {statistics.median(pw):.0f}s, " \
                      f"over {st['slow_x']:g}x slower in a fast class"
        if why and not set_state(db, m, cls, "demote", harness, now, why, peer=peer, bad=[mb, mn], peer_bad=[pb, pn]):
            new.append({"model": m, "class": cls, "action": "demote", "why": why, "peer": peer})
    return new


def text(a: dict) -> str:
    where = "every class" if a["class"] == ANY else f"{a['class']} tasks"
    if a["action"] == "park":
        return (f"Chat model {a['model']} is parked ({a['why']}): no route picks it; the bench rechecks it weekly.")
    return (f"Chat model {a['model']} is demoted for {where}: it {a['why']}. Routed starts there run the next "
            f"ranked model; only a newer passing bench score ends it (`ttp model promote` overrides).")


def digest_lines(db, since: float, now: float | None = None) -> list[str]:
    """One coordinator digest line per demotion or park since `since` (the last coordinator turn)."""
    return [f"- {e['action']} {e['model']} ({'every class' if e['class'] == ANY else e['class']}, by "
            f"{e.get('by') or '?'}): {e['why']}" for e in (db.kv(LOG_KEY) or [])
            if float(e.get("at") or 0) > since][-10:]
