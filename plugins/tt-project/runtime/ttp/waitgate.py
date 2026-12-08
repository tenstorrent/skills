# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The wait-wake gate: before a waiting task's wake starts a model turn, decide whether one is needed
now, so a wake that would only hand the same wait back costs no model turn.

The gate looks at a task that handed off `waiting` and is due again (its timer ran out, its probe
passed, or another wake path made it due). In this order:

1. Must-wake events always start the turn: an escalated wake, any wake reason other than a plain
   timer or "probe passed" (failed checks, a broken probe, a reboot, a resumed resource, ...), a probe
   whose exit or output changed since the gate's last skip,
   a probe that answered anything but "not yet" (its pass or failed job keeps its model-free path),
   and the cap (`max_skips` skips in a row, or `max_skip_h` hours since the last real turn; past the
   `cap_hard_h` ceiling only when its probe gave no "not yet" answer: a pending one sleeps). A planned
   check with an unchanged pending answer sleeps past these caps; its own planned end still wakes.
   A plain spec change is no event: it applies at the next
   real wake; its wake_now or `urgent:` line wakes through the daemon's spec wake (escalated).
2. Model-free rules re-defer what is mechanically still pending: a local detached job (`ttp detach
   --check`) still running with no exit code, a lock (`ttp lock --probe`) still held by a live
   holder, `ttp checks --result` / `ttp push --result` still pending (a detached job, alone or among
   model-free shell tests in its probe, only while its log advances within `checks_stall_s` or its
   processes' CPU time grew since the last look, read from /proc/<pid>/stat alone; a quiet, idle job's
   live process says nothing of its cells), and a probe that passed with the
   same answer the last turn already saw and handed the same wait back on (no new evidence). A planned
   check with the same pending answer sleeps the same way.
   A wait on its own `ttp checks --result` run is held before the events of step 1 (checks_hold): while
   those checks are queued, or run and their log still advances (within `waiting.wake_gate.checks_stall_s`), a
   timer, a planned check, a spec change or a changed progress line starts no turn (a spec change
   applies when they end: daemon._probe_passed); only an escalated wake, a real wake reason and the
   `cap_hard_h` ceiling (with no "not yet" answer) do. Checks that ended while the probe's last answer was still "not yet" re-defer
   a minute, so the probe's own model-free path (a pass records on_pass, a failure wakes as
   checks_failed) settles them, at most `max_skips` times. Neither counts toward the `max_skips` cap.
   Checks that died or stalled are not held: the fallback wake stays.
3. Jev, where its `wake_gate` use is allowed (jevuse) and it is reachable, judges the rest from the
   wait, the probe's last answer, the task's last note and its next step. It skips only when it is
   confident no turn is needed.
4. Anything else wakes the model as before: Jev off or unsure. A watcher or Jev that errors, times
   out or gives no answer while the probe still says "not yet" keeps the wait (a skip, so the cap
   still wakes it in the end): a timeout is no news.

Each skip puts the task back to sleep with a bounded backoff and keeps the evidence it saw; the
probe loop wakes it at once when that evidence changes. Every decision is logged in `wake_gate` and
settled by the next real turn (`settle_run`): a wake is a miss when that turn only handed the wait
back; a skip is a miss when the next turn came with nothing new (a timer, the cap, a Jev or fallback
wake) and still found work. Jev's calls are logged in jev_calls as the `wake_gate` use and resolved
the same way, so jevuse.review switches the Jev step off when it does not pay. `waiting.wake_gate.
enabled` false turns the whole gate off.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import budget as bud
from . import jevuse, jobuse, locks, probematch, probewake
from .db import DB
from .util import read_dict
from .liveness import pid_alive

USE = "wake_gate"
RULE_KEY_CHARS = 80   # chars of a skip reason that name its rule
DEFAULTS = {"enabled": True,
            "max_skips": 4,          # skips in a row before the task wakes anyway
            "max_skip_h": 4.0,       # hours since the last real turn before the watcher must re-decide
            "cap_hard_h": 24.0,      # hours since the last real turn before it wakes with no question
            "backoff_s": 600,        # the first re-defer when the hand-off asked for less; doubles per skip
            "max_backoff_s": 3600,   # the longest one re-defer lasts
            "jev_skip_below": 0.25,  # Jev skips only when its "a turn would find work" score is below this
            "checks_stall_s": 1800}  # running checks or a detached job whose log has not advanced this long are no longer held
SAME_ANSWER = "its probe passed with the answer its last turn already saw and waited on"
PLAN_SLEEP = "a planned check no rule or Jev judged: no event, so it sleeps"
OUTAGE_SLEEP = "its wait is on a machine with a known outage: no turn until the outage ends"
SOFT_WOKE = ("", "probe passed")     # wake reasons that are no event on their own
JEV_TIMEOUT_S = 10.0
# A wake the daemon could not start yet (slots full, a hold): (db path, task) -> (fingerprint, at,
# Decision). Re-gated before its turn starts, it is the same wake: no new row and no new watcher call.
_WOKE: dict[tuple[str, int], tuple[tuple, float, "Decision"]] = {}
EVIDENCE_CHARS = 4000
# Clock times, dates and durations change on every probe run without saying anything new.
_VOLATILE = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?Z?|\b\d{1,2}:\d\d(:\d\d)?\b"
                       r"|\b\d+(\.\d+)?\s*(ms|s|sec|secs|seconds?|m|min|mins|minutes?|h|hours?)\b", re.I)


def settings(cfg: dict) -> dict:
    raw = (cfg.get("waiting") or {}).get("wake_gate")
    if raw is False:
        return {**DEFAULTS, "enabled": False}
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k == "enabled":
                out[k] = v is not False and str(v).lower() not in ("off", "false", "0", "no")
            elif k in DEFAULTS:
                try:
                    out[k] = max(0.0, float(v))
                except (TypeError, ValueError):
                    pass
    return out


def evidence(rc: Any, out: str | None) -> str:
    """A probe answer's fingerprint: its exit and output, clock times and durations masked."""
    text = _VOLATILE.sub("<t>", " ".join(str(out or "")[-EVIDENCE_CHARS:].split()))
    return hashlib.sha256(f"{rc}\x00{text}".encode()).hexdigest()[:16]


def wait_key(result: dict) -> str:
    """What a waiting hand-off waits for (its waiting_for and retry_when), as the daemon compares it."""
    text = "\x00".join(" ".join(str(result.get(k) or "").split()).lower() for k in ("waiting_for", "retry_when"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass
class Decision:
    wake: bool
    by: str                    # event, cap, rule, babysit (the chat watcher), jev, fallback
    reason: str
    delay_s: float = 0.0
    seen: str = ""
    log_id: int | None = None
    jev_call: int | None = None
    extra: dict = field(default_factory=dict)

    def note(self, prev: dict, skips: list) -> dict:
        """What the dispatched run keeps (runs.note wake_gate) for settle_run and the next decision."""
        out = {"log": self.log_id, "by": self.by, "skips": skips, "seen": self.seen, "key": wait_key(prev)}
        out.update({k: self.extra[k] for k in ("tier", "flag", "model") if self.extra.get(k)})
        return out


def checks_hold(cfg: dict, probe: Any, now: float, answer: tuple | None = None) -> tuple[str, str] | None:
    """("running", why) while the `ttp checks --result` run a wait probe names is queued, or runs and its
    log advanced within `checks_stall_s` (checksgone.last_progress); ("ended", why) once its checks.rc is
    written while the probe's last `answer` is still a stale "not yet"; else None (no checks wait,
    checks that died or stalled, or a probe that already answered)."""
    got = bud.result_wait(probe)
    if not got or got[0] != "checks":
        return None
    from . import checksgone
    st = checksgone.state(Path(got[1]))
    if st == "finished":
        if answer is not None and (answer[0] in _not_yet() or answer[0] == "timeout"):
            return "ended", "its checks just ended; the probe's model-free path settles them"
        return None
    if st == "queued":
        return "running", "its checks are queued"
    if st != "running":
        return None
    stall = float(settings(cfg)["checks_stall_s"])
    last = checksgone.last_progress(str(probe))
    if last is None or stall and now - last >= stall:
        return None
    return "running", "its checks still run and their log advances"


def _cpu_grew(p, rcs: list) -> bool:
    """Whether any of these jobs used CPU over the daemon's recent samples (jobuse's ring in kv job_use)."""
    use = p.db.kv(jobuse.KV, {}) or {}
    for rc in rcs:
        ring = ((use.get(str(rc)) or {}).get("st") or {}).get("ring") or []
        if len(ring) > 1 and ring[-1][1] > ring[0][1]:
            return True
    return False


def pending(p, cfg: dict, probe: Any, since: float, now: float) -> str | None:
    """Why what a wait probe waits on is mechanically still pending, or None when no rule can tell. `since`
    is when a turn last looked at the wait: a detached job counts as stalled only `checks_stall_s` after it."""
    if not isinstance(probe, str) or not probe.strip():
        return None
    got = bud.result_wait(probe)
    if got and got[0] == "checks":
        from .cli import CHECKS_RC, _checks_alive, _read_checks_pid
        from . import detach
        d = Path(got[1])
        rc = d / CHECKS_RC
        if rc.exists():
            return None
        if detach.pending(rc):
            return "its checks are queued for the daemon"
        return "its checks still run" if _checks_alive(_read_checks_pid(d)) else None
    if got and got[0] == "push":
        m = read_dict(Path(got[1])) or {}
        if m.get("status") == "queued":
            return "its push is queued"
        if m.get("status") == "running" and pid_alive(m.get("pid")):
            return "its push still runs"
        return None
    from .daemon import _waited_jobs
    rcs = _waited_jobs(probe)
    if rcs:
        from . import detach
        states = [detach.state(rc)[0] for rc in rcs]
        if all(s in ("running", "queued") for s in states):
            # A job whose process lives but whose log has not advanced for `checks_stall_s` (since a turn
            # last looked) has stopped producing: its cells may have ended underneath it, so the missing
            # exit code is no evidence.
            # A job whose processes still use CPU is working, whatever its log shows.
            busy = _cpu_grew(p, rcs)
            last = detach.rcs_progress(rcs)
            stall = float(settings(cfg)["checks_stall_s"])
            if not busy and last is not None and stall and now - max(last, since) >= stall:
                return None
            return f"its detached job{'s' if len(rcs) > 1 else ''} still run{'' if len(rcs) > 1 else 's'} with no exit code"
        return None
    found, rest = locks.lock_probe_parts(probe)
    if len(found) == 1 and not rest:
        from . import lockprobe
        res, shared_mode = found[0]
        rc, said = lockprobe.answer(p, cfg, res, shared_mode)
        return f"the lock is still held ({said})" if rc == 75 else None
    return None


def own_checks(p, cfg: dict, result: dict) -> str | None:
    """Why a waiting hand-off's own `ttp checks --result` / `ttp push --result` wait is still live
    (pending: queued for the daemon, its checks or push process alive, a host checks slot wait
    included), else None: not such a wait, or its run is dead or lost, which is a real fault."""
    if result.get("status") != "waiting":
        return None
    probe = result.get("retry_when")
    got = bud.result_wait(probe)
    return pending(p, cfg, probe, 0.0, time.time()) if got and got[0] in ("checks", "push") else None


def log(db: DB, task: int, d: Decision, avoided_usd: float = 0.0, now: float | None = None) -> int:
    return db.x("INSERT INTO wake_gate(ts,task,decision,by,reason,jev_call,avoided_usd) VALUES(?,?,?,?,?,?,?)",
                (time.time() if now is None else now, task,   # a wait for Haiku's answer is no skip in the stats
                 "wake" if d.wake else "wait" if d.extra.get("pending") else "skip", d.by, d.reason[:300],
                 d.jev_call, float(avoided_usd or 0)))


def wake_cost(db: DB, cfg: dict, now: float | None = None) -> float:
    """What one wait wake's model turn costs: the mean of the gated wakes in the window, else of any
    wake, else jevuse's fallback price."""
    now = time.time() if now is None else now
    for like in ('%"wake_gate"%', '%"wake"%'):
        row = db.one("SELECT AVG(cost_usd) c FROM runs WHERE role!='coordinator' AND status!='running' "
                     "AND cost_usd>0 AND started>=? AND note LIKE ?", (now - jevuse.window_s(cfg), like))
        if row and row["c"]:
            return float(row["c"])
    return jevuse.WAKE_COST_FALLBACK_USD


def _last_note(run: dict | None) -> str:
    try:
        lines = [x for x in Path(run["dir"], "progress.md").read_text(errors="replace").splitlines() if x.strip()]
    except (OSError, TypeError, KeyError):
        return ""
    return lines[-1][-500:] if lines else ""


QUESTION = ("A task handed off `waiting` and is due to be woken. Would a model turn now find work to do, "
            "rather than only finding the wait still on and handing it back? Wake it when the wait looks over, "
            "something changed or failed, or the next step can be done now (the tier: light to check or report, "
            "standard for real work). Skip when nothing is new: the thing waited on is plainly still in progress "
            "or pending; a skip may name when to look next. Flag what looks wrong.")


def _ask_watcher(db: DB, cfg: dict, jev, task: dict, state: str, now: float) -> Decision | None:
    """The chat watcher's verb, acted on as given (babysit.Babysitter.decision); None when it did not
    answer (it logged and counted the fallback): Jev's score decides then."""
    ask = getattr(jev, "decision", None)
    if ask is None or not jevuse.watcher_allowed(db, cfg, USE):
        return None
    d = ask(state, QUESTION, target=str(task["id"]), purpose=USE)
    if not d:
        return None
    skip, model = d["verb"] == "skip", str(d.get("model") or "")
    what = d["verb"] + (f" {d['tier']}" if d["verb"] == "wake" else "") + (f": {d['reason']}" if d.get("reason") else "")
    call = jevuse.record(db, USE, {"task": task["id"], "by": "babysit", "model": model, "verb": d["verb"],
                                   "tier": d.get("tier") or "", "skip": skip}, 0.0,
                         avoided_usd=wake_cost(db, cfg, now) if skip else 0.0, ref=f"task:{task['id']}",
                         changed=skip, now=now)
    extra = {"model": model}
    if d["verb"] == "wake" and d.get("parsed"):
        extra["tier"] = d["tier"]
    if d["verb"] == "flag":
        extra["flag"] = d["reason"]
    if skip and d.get("delay_s"):
        extra["delay_s"] = float(d["delay_s"])
    return Decision(not skip, "babysit", f"babysit {model}: {what}"[:300], jev_call=call, extra=extra)


def _ask_jev(db: DB, cfg: dict, s: dict, jev, task: dict, prev: dict, probe: tuple | None,
             last_run: dict | None, now: float) -> Decision | None:
    if jev is None:
        return None
    rc, out = probe if probe else (None, "")
    since = prev.get("waiting_since")
    waited = f"{(now - float(since)) / 3600:.1f} h" if isinstance(since, (int, float)) else "unknown"
    state = "\n".join([
        f"task: #{task['id']} {task['title']}",
        f"waiting for: {str(prev.get('waiting_for') or '')[:500]}",
        f"its probe (retry_when): {str(prev.get('retry_when') or '(none: a timer only)')[:500]}",
        f"the probe's last answer: exit {rc}, output: {str(out or '')[-1500:]}" if probe else
        "the probe's last answer: none recorded",
        f"next step it named: {str(prev.get('next_step') or '')[:300]}",
        f"hand-off summary: {str(prev.get('summary') or '')[:800]}",
        f"its last note: {_last_note(last_run)}",
        f"waiting since: {waited}; asked to be retried after {prev.get('retry_after_s')} s",
    ])
    try:   # the chat watcher first: it costs nothing, so jevuse's pay check does not hold it
        if got := _ask_watcher(db, cfg, jev, task, state, now):
            return got
    except Exception as e:   # an error wakes the model, but decide() keeps a wait whose probe still says not yet
        return Decision(True, "fallback", f"watcher unavailable: {type(e).__name__}", extra={"unanswered": True})
    if hasattr(jev, "decision"):   # the watcher logged why it did not answer: Jev itself decides, never a re-ask
        jev = jev.jev
        if jev is None or not jev.enabled():
            return Decision(True, "fallback", "the watcher gave no answer and Jev is off")
    if not jev.enabled() or not jevuse.allowed(db, cfg, USE):
        return None
    try:
        ans = jev.decide(state=state, questions={"needed": {
            "type": "noul",
            "instructions": "A task handed off `waiting` and is due to be woken. Would a model turn now find "
                            "work to do, rather than only finding the wait still on and handing it back?",
            "criteria": {"true": "The wait looks over, something changed or failed, or the next step can be "
                                 "done now.",
                         "false": "Nothing new: the thing waited on is plainly still in progress or pending."}},
        }, purpose=USE, timeout=JEV_TIMEOUT_S)
    except Exception as e:   # an error wakes the model, but decide() keeps a wait whose probe still says not yet
        return Decision(True, "fallback", f"jev unavailable: {type(e).__name__}", extra={"unanswered": True})
    if not ans and getattr(jev, "pending", False):   # Haiku answers in the background: look again in a minute
        return Decision(False, "haiku", "Haiku's answer is on its way", extra={"delay_s": 60.0, "pending": True})
    if not ans:
        return Decision(True, "fallback", "jev gave no answer", extra={"unanswered": True})
    try:
        score = float(ans.get("needed", {}).get("noul", 0.5))
    except (TypeError, ValueError, AttributeError):
        score = 0.5
    skip = score < float(s["jev_skip_below"])
    cost = getattr(jev, "last_cost", 0.0)
    model = str(getattr(jev, "last_by", "") or "jev")   # cheapdecide.Fallback: "jev" or the Haiku model
    call = jevuse.record(db, USE, {"task": task["id"], "needed": round(score, 2), "skip": skip, "model": model},
                         cost, avoided_usd=wake_cost(db, cfg, now) if skip else 0.0, ref=f"task:{task['id']}",
                         changed=skip, now=now)
    return Decision(not skip, "jev", f"jev needed={score:.2f}" + ("" if model == "jev" else f" ({model})"),
                    jev_call=call, extra={"model": model})


def outage_hold(task: dict, prev: dict, now: float) -> tuple[str, float] | None:
    """(machine, its outage's end) of a machine with an open known outage (machine_ledger, any project's record)
    that waiting `task` sits on: one its retry_when reaches (blockledger._names_down) or a resource of the task
    is on (machine_ledger.on_machine); None for none."""
    from . import blockledger, effort, machine_ledger, machines
    if not (out := machine_ledger.outages(now)):
        return None
    probe, names, known = str(prev.get("retry_when") or ""), effort._resource_names(task), machines.load()
    for a in sorted(out):
        if probe and blockledger._names_down(probe, {a: out[a]}, known) or any(map(machine_ledger.on_machine(a), names)):
            return a, float(out[a].get("until") or 0)
    return None


def decide(p, cfg: dict, task: dict, prev: dict, now: float, probe: tuple | None = None,
           last_run: dict | None = None, jev=None, spec_sha: str | None = None,
           match_out: str | None = None) -> Decision | None:
    """Whether the due wake of waiting task `task` (its hand-off `prev`) starts a model turn now; None
    when the gate does not apply (it is off, or this is no daemon-tracked wait: a coordinator that ends
    a wait drops its waiting_since). `probe` is the probe's
    latest (exit, output), `last_run` the task's last run row, `spec_sha` the spec's digest now,
    `match_out` the raw output tail its probe_match reads (default: the probe's output). The
    decision is logged; a skip carries its re-defer."""
    s = settings(cfg)
    if not s["enabled"] or not isinstance(prev, dict) or prev.get("status") != "waiting" \
            or not isinstance(prev.get("waiting_since"), (int, float)):
        return None
    db = p.db
    key = (str(getattr(db, "path", "")), int(task["id"]))
    planby = prev.get("plan_by") if prev.get("plan_by") in ("jev", "plain") else None
    probe_fp = hashlib.sha256(repr((
        evidence(*probe), None if match_out is None else evidence(0, match_out),
    )).encode()).hexdigest()[:16] if planby and probe else ""
    seen = evidence(*probe) if probe else ""
    # The wake's reason and a planned check's probe answer are part of it: a planned check due soon after
    # an event wake on the same wait is judged by its plan and latest evidence, never that cached wake.
    fp = (prev.get("waiting_since"), wait_key(prev), spec_sha, last_run["id"] if last_run else None,
          prev.get("wake_reason"), prev.get("plan_by"), str(prev.get("woke") or "")[:200],
          probe_fp if planby else "",
          hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest())   # a settings change re-decides
    if (got := _WOKE.get(key)) and got[0] == fp and now - got[1] < float(s["max_backoff_s"] or 3600):
        return Decision(**{**got[2].__dict__, "extra": {**got[2].extra, "repeat": True}})
    gate = prev.get("wake_gate") if isinstance(prev.get("wake_gate"), dict) else {}
    skips = list(gate.get("log") or [])
    try:
        last = json.loads(last_run["note"] or "{}") if last_run else {}
    except (ValueError, TypeError):
        last = {}
    last_gate = last.get("wake_gate") if isinstance(last.get("wake_gate"), dict) else {}
    woke = str(prev.get("woke") or "").strip().rstrip(".")
    if planby:   # a planned check the gate judges (waketier): no event on its own
        woke = ""
    ended = float(last_run["ended"] or last_run["started"] or now) if last_run else float(prev["waiting_since"])
    # Its probe_match reads the probe's "not yet" output as a wait: a changed progress line is no event.
    over = len(skips) - int(gate.get("plan_skips") or 0) - int(gate.get("hold_skips") or 0) >= int(s["max_skips"]) or now - ended >= float(s["max_skip_h"]) * 3600
    capped = f"{len(skips)} skip(s), {(now - ended) / 3600:.1f} h since its last turn"
    matchwait = bool(probe and probe[0] in _not_yet() and probematch.verdict(prev, probe[1] if match_out is None else match_out) == "wait")
    hard = now - ended >= max(float(s["cap_hard_h"]), float(s["max_skip_h"])) * 3600
    # The cap is the gate's own re-ask of a wait it keeps skipping. A planned check is no event, so a
    # due one past the cap still takes its plan's rule (an unchanged "not yet" sleeps); its probe's
    # pass, failure or changed answer wakes it below as before. [note e12db02988af9727]
    cap = over and not planby
    try:
        held = None if prev.get("escalated_wake") or woke else checks_hold(cfg, prev.get("retry_when"), now, probe)
    except Exception:   # a rule that cannot tell holds nothing
        held = None
    # A planned check or a timer wake is no event: under a known outage it sleeps with no turn, and the
    # outage's end (cleared or expired, or its own probe answering other than "not yet") wakes it once.
    # wake_now, `urgent:` and user orders wake (escalated).
    quiet = not prev.get("escalated_wake") and (not woke or prev.get("wake_reason") == "plan_check") \
        and not _answered(probe)
    try:
        down = outage_hold(task, prev, now) if quiet else None
    except Exception:   # an unreadable ledger holds nothing
        down = None
    d = None
    if prev.get("escalated_wake"):
        d = Decision(True, "event", "an escalated wake")
    elif down:
        d = Decision(False, "rule", f"{OUTAGE_SLEEP} ({down[0]})", extra={"outage": down[0], "delay_s": min(
            float(s["max_backoff_s"] or 3600), max(60.0, down[1] - now))})   # re-read hourly (a clear), at its end
    elif quiet and gate.get("outage"):
        d = Decision(True, "event", f"the known outage on {gate['outage']} ended")
    elif woke not in SOFT_WOKE:
        d = Decision(True, "event", f"woken because: {woke[:200]}")
    elif held and held[0] == "running" and not hard:
        # A timer, a planned check, a spec change or a new progress line cannot make running checks
        # end sooner; their end (or their death or stall) wakes the task.
        d = Decision(False, "rule", held[1] + ("; its spec change applies when they end"
                                               if spec_sha and last.get("spec_sha") and last["spec_sha"] != spec_sha else ""),
                     extra={"hold": "checks"})
    elif held and held[0] == "ended" and int(gate.get("end_skips") or 0) < int(s["max_skips"]):
        d = Decision(False, "rule", held[1], extra={"delay_s": 60.0, "hold": "checks", "ended": True})
    # A plain spec edit is no event: it sleeps with the task and applies at the next real wake (a probe
    # pass, even with an answer its last turn saw). Its wake_now or `urgent:` line wakes through the
    # daemon's spec wake (escalated). [note 304aeeb6c165c1df]
    elif gate.get("seen") and seen and gate["seen"] != seen and not matchwait:
        d = Decision(True, "event", "its probe's answer changed since the gate's last skip")
    elif cap and hard and woke != "probe passed" and probe and probe[0] in _not_yet():
        # An age-only re-check of a wait its probe still calls pending is no paid turn: the probe's pass,
        # failure or broken exit still wakes it, and the daemon's one wait_stale line tells the coordinator.
        # [note 92489d063849bb30]
        d = Decision(False, "rule", f"past the hard ceiling (cap_hard_h; {capped}, waiting "
                                    f"{(now - float(prev['waiting_since'])) / 3600:.1f} h) its probe still says "
                                    f"not yet (exit {probe[0]}): no turn")
    elif cap and hard:
        d = Decision(True, "cap", f"{capped}: the hard ceiling (cap_hard_h)")
    elif cap and (woke == "probe passed" or _answered(probe)):
        d = Decision(True, "cap", capped)   # its probe answered: its model-free path, never a watcher skip
    elif cap:   # the cap re-asks the watcher, which may skip with a next look; no answer wakes as before
        got = _ask_jev(db, cfg, s, jev, task, prev, probe, last_run, now)
        if got is None or got.by == "fallback" or got.extra.get("pending") and gate.get("pending"):
            d = Decision(True, "cap", capped + (f"; {got.reason}" if got and got.by == "fallback" else ""))
        else:
            d = got
            d.reason = f"at the cap ({capped}): {got.reason}"[:300]
    elif woke == "probe passed":
        last_seen, last_key = last_gate.get("seen"), last_gate.get("key")
        rec = probewake.of_run(last_run["note"]) if last_run else None
        if rec and rec.get("cmd") != prev.get("retry_when"):
            last_seen = None
        hand = read_dict(Path(last_run["dir"], "result.json")) if last_run and last_run["dir"] else {}
        if not last_seen and rec and rec.get("seen") and rec.get("cmd") == prev.get("retry_when") \
                and hand.get("status") == "waiting":
            last_seen = rec["seen"]
            last_key = last_key or wait_key(hand)
        ends = str((last_run or {}).get("status") or "")
        if spec_sha and last.get("spec_sha") and last["spec_sha"] != spec_sha:
            d = Decision(True, "event", "its probe passed and its spec changed since the last turn")
        elif seen and last_seen == seen and ends != "ok":
            # A turn cut off (quota, logout, lost, killed) never acted on the answer it saw.
            d = Decision(True, "event", f"its probe passed and its last turn ended {ends or 'unknown'}, not ok")
        elif seen and last_seen == seen and last_key == wait_key(prev):
            d = Decision(False, "rule", SAME_ANSWER)
        else:
            d = Decision(True, "event", "its probe passed")
    elif _answered(probe):
        # The probe answered (a pass, a failed job, a broken probe): never skipped, so a skip's
        # evidence is always a "not yet" and its pass or failure still takes its model-free path.
        d = Decision(True, "event", f"its probe answered exit {probe[0]}")
    else:
        try:
            why = ("its probe's output still matches its probe_match wait" if matchwait
                   else None if planby == "jev" else pending(p, cfg, prev.get("retry_when"), ended, now))
        except Exception:   # a rule that cannot tell decides nothing
            why = None
        if why:
            d = Decision(False, "rule", why)
        else:
            d = None if planby == "plain" else _ask_jev(db, cfg, s, jev, task, prev, probe, last_run, now)
            if d and d.extra.get("pending") and gate.get("pending"):   # one wait for an answer per wait, never a loop
                d = Decision(True, "fallback", "Haiku gave no answer within a minute", extra={"unanswered": True})
            if planby and (d is None or d.by == "fallback"):
                # A planned check sleeps on the answer its last run waited on; its first not-yet answer
                # is also no event when a run the gate did not dispatch left no baseline.
                try:
                    why = None if planby == "plain" else pending(p, cfg, prev.get("retry_when"), ended, now)
                except Exception:
                    why = None
                known = gate.get("seen") or (last_gate.get("seen") if last_gate.get("key") == wait_key(prev) else None)
                same = bool(seen and probe[0] in _not_yet() and (not known or known == seen))
                d = Decision(False, "rule", why or PLAN_SLEEP + (f" ({d.reason})" if d else "")) if same else \
                    Decision(True, "event", "its planned check has a new or unrecorded probe answer")
            if (d is None or d.by == "fallback") and probe and probe[0] in _not_yet():
                # No verdict (a timeout, Jev off, no rule) is no news: the probe still says not yet, so
                # the wait stays and is looked at again later; the skip cap still wakes it in the end.
                d = Decision(False, "rule", f"{d.reason if d else 'no rule or Jev decided'}, and its probe "
                                            f"still says not yet (exit {probe[0]})")
            d = d or Decision(True, "fallback", "no rule or Jev decided")
    d.seen = seen
    if not d.wake:
        base = min(max(bud_retry_s(prev), float(s["backoff_s"])), float(s["max_backoff_s"]) or 3600)
        delay = min(base * 2 ** len(skips), float(s["max_backoff_s"]) or base)
        want = float(d.extra.get("delay_s") or delay)
        if over and not d.extra.get("pending") and d.extra.get("hold") != "checks":   # a skip at the cap is no re-ask each minute
            want = max(want, float(s["backoff_s"]))
        until = ended + max(float(s["cap_hard_h"]), float(s["max_skip_h"])) * 3600 \
            if over or d.extra.get("hold") == "checks" else ended + float(s["max_skip_h"]) * 3600
        d.delay_s = max(60.0, want if now >= until else min(want, until - now))   # past the ceiling: its backoff
    d.log_id = log(db, task["id"], d, wake_cost(db, cfg, now) if not d.wake and not d.extra.get("pending") else 0.0, now)
    d.extra = {**d.extra, "skips": skips}
    _WOKE.pop(key, None)
    if d.wake and d.by != "fallback":   # a fallback's next look may find a late answer to use
        for k in [k for k, v in _WOKE.items() if now - v[1] >= float(s["max_backoff_s"] or 3600)]:
            _WOKE.pop(k, None)
        _WOKE[key] = (fp, now, d)
    return d


def steer(prev: dict, note: dict) -> dict:
    """The hand-off a watcher's wake runs with: its tier as the wake's tier (budget.wake_tier still caps
    it at the task's own) and its flag as why it woke, so the run reads it."""
    out = dict(prev)
    if note.get("tier"):
        out["wake_tier"] = note["tier"]
    if note.get("flag"):
        out["woke"] = f"the watcher ({note.get('model') or 'chat model'}) flagged: {note['flag']}"[:500]
    return out


def _not_yet() -> tuple:
    from .daemon import NOT_YET_RCS
    return NOT_YET_RCS


def _answered(probe) -> bool:
    """Whether a wait's probe (rc, output) answered: a pass, a failed job or a broken probe, never a
    "not yet" or a timeout (a hung probe, as under an outage, tells nothing)."""
    return bool(probe) and probe[0] != "timeout" and probe[0] not in _not_yet()


def bud_retry_s(prev: dict) -> float:
    try:
        return max(0.0, float(prev.get("retry_after_s") or 0))
    except (TypeError, ValueError):
        return 0.0


def skipped(prev: dict, d: Decision, now: float) -> dict:
    """The hand-off a skip leaves on the task: the same wait, no wake reason (the probe loop treats it
    as asleep again), and the gate's memory: its skips' log ids and the evidence it saw."""
    gate = prev.get("wake_gate") if isinstance(prev.get("wake_gate"), dict) else {}
    out = {k: v for k, v in prev.items() if k not in ("woke", "wake_reason", "plan_by", "plan_tier")}
    pending = bool(d.extra.get("pending"))   # waiting for Haiku's answer is no skip: never counted as one
    out["wake_gate"] = {"log": list(gate.get("log") or []) + ([] if pending else [d.log_id]), "seen": d.seen,
                        "since": gate.get("since") or now, "by": d.by, "reason": d.reason[:200]}
    if pending:
        out["wake_gate"]["pending"] = True
    if d.extra.get("hold") == "checks" or gate.get("hold_skips"):   # nor does a skip while its own checks run
        out["wake_gate"]["hold_skips"] = int(gate.get("hold_skips") or 0) + (d.extra.get("hold") == "checks")
        out["wake_gate"]["end_skips"] = int(gate.get("end_skips") or 0) + bool(d.extra.get("ended"))
    if d.extra.get("outage"):   # its end wakes the task once
        out["wake_gate"]["outage"] = d.extra["outage"]
    if prev.get("plan_by") or gate.get("plan_skips"):   # a planned check's skip brings no cap wake closer
        out["wake_gate"]["plan_skips"] = int(gate.get("plan_skips") or 0) + bool(prev.get("plan_by"))
    return out


def holds(prev: dict, rc: Any, out: str | None) -> str | None:
    """For a task asleep after a gate skip, what a new probe answer means: 'same' (keep asleep: the
    gate already judged it), 'changed' (the probe loop's usual paths, else a wake), or None (no skip
    to compare with)."""
    gate = prev.get("wake_gate") if isinstance(prev, dict) else None
    if not isinstance(gate, dict) or not gate.get("seen") or not gate.get("log"):
        return None
    return "same" if evidence(rc, out) == gate["seen"] else "changed"


def _resolve(db: DB, row_id: int, outcome: str, note: str, now: float) -> None:
    db.x("UPDATE wake_gate SET outcome=?, outcome_ts=?, note=? WHERE id=? AND outcome IS NULL",
         (outcome, now, note[:300], row_id))


def settle_run(db: DB, note: dict, prev: dict, result: dict, waiting: bool, now: float | None = None) -> int:
    """Settle the gate decisions behind a finished run (its runs.note `wake_gate`): the wake that
    started it is a miss when the run only handed the same wait back; the skips before it are misses
    when that wake came with nothing new (cap, timer, Jev or fallback) and the run found work. Jev's
    calls among them are resolved in jev_calls too. Returns how many it settled."""
    g = note.get("wake_gate") if isinstance(note, dict) else None
    if not isinstance(g, dict):
        return 0
    now = time.time() if now is None else now
    back = bool(waiting and isinstance(result, dict) and wait_key(result) == wait_key(prev))
    n = 0
    rows = {r["id"]: r for r in db.q(
        f"SELECT * FROM wake_gate WHERE outcome IS NULL AND id IN ({','.join('?' * (1 + len(g.get('skips') or [])))})",
        tuple([g.get("log")] + list(g.get("skips") or [])))}
    w = rows.get(g.get("log"))
    if w:
        _resolve(db, w["id"], "miss" if back else "right",
                 "the turn only handed the wait back" if back else "the turn did work", now)
        if w["jev_call"]:
            jevuse.resolve(db, int(w["jev_call"]), not back, "handed the wait back" if back else "found work", now=now)
        n += 1
    soft = g.get("by") in ("cap", "babysit", "jev", "fallback")
    for sid in g.get("skips") or []:
        r = rows.get(sid)
        if not r:
            continue
        miss = soft and not back
        _resolve(db, r["id"], "miss" if miss else "right",
                 "the next turn came with nothing new and found work" if miss else
                 "the next turn handed the wait back" if back else "the next turn came on a new event", now)
        if r["jev_call"]:
            jevuse.resolve(db, int(r["jev_call"]), not miss, "skip " + ("missed work" if miss else "held"), now=now)
        n += 1
    return n


def stats(db: DB, cfg: dict, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    since = now - jevuse.window_s(cfg)
    r = db.one("SELECT COUNT(*) n, SUM(decision='skip') skips, SUM(decision='skip' AND by='rule') rule_skips, "
               "SUM(decision='skip' AND by='jev') jev_skips, SUM(decision='skip' AND by='babysit') babysit_skips, SUM(decision='wake') wakes, "
               "SUM(decision='skip' AND outcome='miss') skip_miss, SUM(decision='wake' AND outcome='miss') wake_miss, "
               "SUM(decision='skip' AND outcome='miss' AND by='rule') rule_miss, "
               "SUM(decision='skip' AND by='rule' AND reason LIKE ?) outage_skips, "
               "SUM(decision='skip' AND outcome='miss' AND by='babysit') babysit_miss, "
               "SUM(decision='skip' AND outcome='miss' AND by='jev') jev_miss, "
               "SUM(CASE WHEN decision='skip' AND COALESCE(outcome,'')!='miss' THEN avoided_usd ELSE 0 END) saved "
               "FROM wake_gate WHERE ts>=?", (OUTAGE_SLEEP + "%", since))
    by_rule: dict = {}
    for row in db.q("SELECT reason, outcome FROM wake_gate WHERE ts>=? AND decision='skip' AND by='rule'", (since,)):
        k = re.sub(r"\d+(\.\d+)?", "N", str(row["reason"] or ""))[:RULE_KEY_CHARS]   # numbers differ per skip: one key per rule
        c = by_rule.setdefault(k, [0, 0])
        c[0] += 1
        c[1] += row["outcome"] == "miss"
    j = jevuse.stats(db, cfg, now).get(USE) or {}   # Jev's own calls: the watcher's are counted apart
    w = jevuse.watcher_stats(db, cfg, now).get(USE) or {}
    return {k: (float(r[k] or 0) if k == "saved" else int(r[k] or 0)) for k in
            ("n", "skips", "rule_skips", "outage_skips", "jev_skips", "babysit_skips", "wakes", "skip_miss", "wake_miss",
             "rule_miss", "babysit_miss", "jev_miss", "saved")} | {
        "jev_calls": int(j.get("calls", 0)), "jev_cost": float(j.get("cost", 0.0)),
        "watcher_calls": int(w.get("calls", 0)),
        "rule_misses": sorted(((k, n, m) for k, (n, m) in by_rule.items() if m), key=lambda t: (-t[2], t[0]))}


def line(db: DB, cfg: dict, now: float | None = None) -> str:
    """The daily review's line: gate decisions, skips (rules, the watcher, Jev), misses, Jev's calls and
    cost, the watcher's calls apart, and the saving."""
    s = stats(db, cfg, now)
    if not s["n"]:
        return ""
    days = jevuse.window_s(cfg) / 86400
    net = s["saved"] - s["jev_cost"]
    per = f"{_usd(s['jev_cost'] / s['jev_calls'])} a Jev call" if s["jev_calls"] else "no Jev calls"
    off = USE in (db.kv(jevuse.OFF_KEY, {}) or {}) or jevuse.mode(cfg, USE) == "off"
    return (f"Wait-wake gate over the last {days:g} d: {s['n']} decisions, {s['skips']} skipped "
            f"({s['rule_skips']} by rules{f' ({o} under a known outage)' if (o := s['outage_skips']) else ''}, {s['babysit_skips']} by the watcher, {s['jev_skips']} by Jev), {s['wakes']} woke; misses: "
            f"{s['skip_miss']} skips ({s['rule_miss']} by rules, {s['babysit_miss']} by the watcher, {s['jev_miss']} by Jev), "
            f"{s['wake_miss']} wakes{_worst(s['rule_misses'])}; Jev {s['jev_calls']} calls {_usd(s['jev_cost'])} "
            f"({per}){' (Jev step off)' if off else ''}; the watcher {s['watcher_calls']} calls (free); estimated saving {_usd(s['saved'])}, net {_usd(net)}"
            + (f", {_usd(net / s['skips'])} a skip" if s["skips"] else ""))


def _worst(rules: list) -> str:
    """The rule skip with the most misses, as `; most rule misses: <rule> (m of n skips)`."""
    return f"; most rule misses: {rules[0][0]} ({rules[0][2]} of {rules[0][1]} skips)" if rules else ""


def _usd(v: float) -> str:
    return f"-${-v:.2f}" if v < 0 else f"${v:.2f}"
