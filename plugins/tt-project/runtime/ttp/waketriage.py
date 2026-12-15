"""Before an event-only coordinator wake, the watcher model decides whether it needs the coordinator now.

The daemon asks babysit.ask(..., target="coordinator") once per set of queued events. "skip" folds the
batch: no turn starts, the events stay queued on disk and ride the next wake's digest. The same set is
asked again once its last answer is coordinator.wake_triage_max_s old (default 1800), so a batch with
nothing to do never forces a turn by age alone; it wakes without asking only once its oldest event is
coordinator.wake_triage_hold_max_s old (default 14400, never below max_s). A new event changes the set
and asks again. "wake" or "flag" wakes as before; the
coordinator's effort tier never changes here. A watcher error Haiku cannot settle wakes and logs the
model and the error. Off with coordinator.wake_triage false.

Without a usable chat provider the core provider's cheap model decides instead (cheapdecide.Haiku: Claude
Haiku at low effort, no tools): when none is set (babysit.settings is None), and while its key is known
missing or refused as logged out (babysit.key_problem, read model-free, so no failed chat call per wake;
a newly saved key brings the chat model back at once, with no restart). A chat call that fails
(Unavailable, an unparsed answer) is put to Haiku the same way before anything wakes. On by default
while Haiku is on (cheapdecide.settings); off with coordinator.wake_triage_fallback false. It only decides whether the
coordinator wakes now; it never answers in the coordinator's place. Its call runs in the background: while the answer
is on its way the batch waits (never past wake_triage_max_s), and a later tick reads it. Its cost is
booked by Haiku's own path under purpose wake_decision. The same exclusions hold for both: the daemon
asks only for an event-only batch (no user message) that may wait (eventhold.can_wait: no high or
critical event, no ask_, charter_, obligation_, pause_, machine_, resource_, provider_ or must-act
kind) and holds no unblock event (coordinator.UNBLOCK_KINDS)."""
from __future__ import annotations

import functools

from . import babysit, cheapdecide

KEY = "wake_triage"
MAX_S = 1800.0
HOLD_MAX_S = 14400.0   # the longest a batch a watcher keeps skipping is held before it wakes regardless
# The question without its answer form: the chat provider answers babysit's schema line (skip or wake
# coordinator), Haiku answers ASK's yes or no; a mixed form lets Haiku answer "skip", which ASK cannot read
EVENTS = ("A batch of project events (below) would wake the project's coordinator, an expensive model run. "
          "Routine progress the coordinator can read on its next wake: a task finished as planned, a timer, "
          "a note. Needs a decision or action now: a failure, a blocker, a stuck or idle project, something "
          "that would be lost or late if it waited.")
QUESTION = EVENTS + (" Answer skip when every event is routine progress; answer wake coordinator when any "
                     "event needs a decision or action now.")


def max_s(cfg: dict) -> float:
    try:
        return max(float((cfg.get("coordinator") or {}).get("wake_triage_max_s", MAX_S)), 0.0)
    except (TypeError, ValueError):
        return MAX_S


def hold_max_s(cfg: dict) -> float:
    try:
        v = float((cfg.get("coordinator") or {}).get("wake_triage_hold_max_s", HOLD_MAX_S))
    except (TypeError, ValueError):
        v = HOLD_MAX_S
    return max(v, max_s(cfg))


PURPOSE = "wake_decision"
ASK = {"wake": {"type": "noul",
                "instructions": EVENTS + " Does any event need the coordinator now? Answer yes or no.",
                "criteria": {"true": "an event needs a decision or action now",
                             "false": "every event is routine progress that can wait for the next wake"}}}


def haiku_ok(cfg: dict) -> bool:
    """Whether Haiku may decide in the chat provider's place."""
    return (cfg.get("coordinator") or {}).get("wake_triage_fallback", True) is not False and \
        cheapdecide.settings(cfg) is not None


def fallback_on(cfg: dict) -> bool:
    """Whether Haiku decides because there is no usable chat provider (none set, or no key, or logged out)."""
    return haiku_ok(cfg) and (babysit.settings(cfg) is None or bool(babysit.key_problem(cfg)))


def on(cfg: dict) -> bool:
    return (cfg.get("coordinator") or {}).get("wake_triage", True) is not False and \
        (babysit.settings(cfg) is not None or fallback_on(cfg))


def _haiku_ask(haiku):
    """babysit.ask's shape from Haiku: {"verb", "model"}; {"verb": "pending"} while the answer is on its way."""
    def ask(cfg, text, question, target="coordinator", db=None, purpose=PURPOSE):
        h = haiku or cheapdecide.Haiku(cfg, db)
        model = (cheapdecide.settings(cfg) or {}).get("model") or "haiku"
        ans = h.decide(text, ASK, purpose=PURPOSE)
        if ans is None:
            if getattr(h, "pending", False):
                return {"verb": "pending", "model": model}
            raise babysit.Unavailable("Haiku gave no answer")
        return {"verb": "wake" if float(ans["wake"].get("noul", 1.0)) >= 0.5 else "skip", "model": model}
    return ask


def state(db, ids: list[int]) -> str:
    rows = db.q(f"SELECT id, kind, severity, task, text FROM events WHERE id IN ({','.join('?' * len(ids))}) "
                "ORDER BY id", tuple(ids))
    lines = [f"event {r['id']} {r['kind']} ({r['severity']})" + (f" task #{r['task']}" if r["task"] else "")
             + f": {' '.join(str(r['text'] or '').split())[:300]}" for r in rows]
    return "\n".join(lines)[:6000]


def never_fold(evs: list[dict], cfg: dict) -> str | None:
    """The first configured never-fold kind or exact source in these events, if any."""
    from . import project
    coordinator = cfg.get("coordinator") or {}
    kinds_sources = set(project.DEFAULT_CONFIG["coordinator"]["wake_triage_never_fold"])
    kinds_sources.update(coordinator.get("wake_triage_never_fold") or ())
    return next((value for e in evs for value in (e.get("kind"), e.get("source"))
                 if isinstance(value, str) and value in kinds_sources), None)


def look_due(db, cfg: dict, now: float) -> bool:
    """Whether a pending look is due now or within the current wake gap."""
    from . import eventhold, looks
    at = looks.next_at(db)
    return at is not None and at <= now + eventhold.gap_s(cfg)


def fold(db, cfg: dict, evs: list[dict], now: float, ask=None, haiku=None, buckets=None) -> tuple[bool, str]:
    """(True, log line) when this batch folds into the next wake, else (False, log line or "").
    `buckets`: the state folder while glm_quota_alt is on, so the chat ask skips empty quota buckets."""
    if not evs:
        return False, ""
    protected_value = never_fold(evs, cfg)
    if protected_value is not None:
        return False, f"coordinator wake: {protected_value} is never folded, waking"
    if look_due(db, cfg, now):
        return False, "coordinator wake: a look is due within the wake gap, waking"
    injected = ask is not None
    fallback = not injected and fallback_on(cfg)
    ask = ask or (_haiku_ask(haiku) if fallback else functools.partial(babysit.ask, buckets=buckets))
    ids = sorted(e["id"] for e in evs)
    seen = db.kv(KEY, {}) or {}
    age = now - min(e["ts"] for e in evs)
    if age >= hold_max_s(cfg):
        return False, f"coordinator wake: events {ids} held {int(hold_max_s(cfg))} s by watcher skips, waking"
    if seen.get("ids") == ids and seen.get("verb") == "skip" and now - float(seen.get("at") or 0) < max_s(cfg):
        return True, ""
    model = ((cheapdecide.settings(cfg) if fallback else babysit.settings(cfg)) or {}).get("model") or "none"
    text, chat_err = state(db, ids), ""
    try:
        d = ask(cfg, text, QUESTION, target="coordinator", db=db, purpose="coordinator_wake")
    except Exception as e:   # the watcher only saves money: any error wakes, after Haiku had its say
        chat_err = f"{type(e).__name__}: {str(e)[:300]}"
        if fallback or (injected and haiku is None) or not haiku_ok(cfg):
            return False, f"coordinator wake triage failed, waking ({model}): {chat_err}"
        chat, model = model, (cheapdecide.settings(cfg) or {}).get("model") or "haiku"
        try:
            d = _haiku_ask(haiku)(cfg, text, QUESTION, target="coordinator", db=db, purpose=PURPOSE)
        except Exception as e2:
            return False, (f"coordinator wake triage failed, waking ({chat}, then {model}): {chat_err}; "
                           f"{type(e2).__name__}: {str(e2)[:200]}")
        chat_err = f"; chat model {chat} failed: {chat_err[:200]}"
    if d["verb"] == "pending":   # Haiku's answer is on its way: wait for it, never past max_s after the
        # oldest event, or after this set's last skip when it is asked again
        start = max(min(e["ts"] for e in evs), float(seen.get("at") or 0) if seen.get("ids") == ids else 0.0)
        if now - start < max_s(cfg):
            return True, ""
        return False, f"coordinator wake: events {ids} waited {int(max_s(cfg))} s for the watcher, waking"
    db.set_kv(KEY, {"ids": ids, "verb": d["verb"], "at": now, "model": d.get("model") or model})
    if d["verb"] == "skip":
        return True, (f"coordinator wake folded by the watcher ({d.get('model') or model}{chat_err}): events "
                      f"{ids} stay queued for the next wake, asked again in {int(max_s(cfg))} s")
    return False, (f"coordinator wake: the watcher ({d.get('model') or model}{chat_err}) says wake"
                   if chat_err else "")
