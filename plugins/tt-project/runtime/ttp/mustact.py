"""Must-act wakes: the coordinator follows up on what it owes without being asked.

An overdue promise or order, an order whose owner never started and a claim whose check failed
(obligations.MUST_ACT_KINDS) each raise one high event whose data carries `must_act` (the item's key,
chat and owner tasks). Such an event wakes the coordinator at once, past the batching holds, and the
turn's prompt opens with block(): one line per item that this turn must act on. After the turn,
settle() checks each item got an applied action naming it (acted): a task_add or task_update naming
its key in a text field, a task_update of an owner (or a task_add continuing one), an `obligation`
action with its key, a reply to its chat, or a notify (it reaches every chat); for a promise or order
(DELIVERABLE_KINDS) only a step that moves it counts (replan.plan_change, a woken owner, a receipt or a
drop), never a reply, notify or noop. An item left untouched
is raised once more (REWAKE_KIND, `<fingerprint>:rewake`), which wakes the coordinator again at once;
left untouched again, the daemon posts a model-free update in its chat from the records (what is late,
its owners and their last progress) and raises a daemon issue. Every step is keyed by the item's
event fingerprint, which names its state (its due time), so the same state never wakes twice.
The same block() and settle() serve a persistent coordinator session: each wake is one turn."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path

from . import delivstall, obligations, replan
from .util import as_int

REWAKE_KIND = "must_act_rewake"
QUEUE_KIND = "queue_wait"   # queuewait.KIND: a wait on a queue or cap past its threshold, re-raised on a new cause or a doubled wait
URGENT_MSG_KIND = "urgent_msg_late"   # msgurgent.EVENT_KIND: an urgent message with no finding by its deadline
MISSING_KIND = "missing_entry"   # missingentry.KIND: a guard or allowlist refused a step the user ordered
STALE_GATE_KIND = "stale_gate"   # stalegates.KIND: a task or promise behind a gate that no longer truly blocks it
LIVE_CONT_KIND = "live_continue_unqueued"   # unstarted.live_continues: a live order's `continue:` follow-up not queued
PEER_KIND = "peer_request_unowned"   # peerreq.KIND: a request from another project with no owner, or an owner gone quiet
OWN_SUITE_KIND = "own_suite_long"   # ownsuite.KIND: a code task's own detached pytest run past 30 min
KINDS = (*obligations.MUST_ACT_KINDS, REWAKE_KIND, QUEUE_KIND, URGENT_MSG_KIND, MISSING_KIND, STALE_GATE_KIND,
         LIVE_CONT_KIND, OWN_SUITE_KIND, PEER_KIND)
DELIVERABLE_KINDS = (obligations.PROMISE_KIND, obligations.ORDER_KIND, obligations.ORDER_LATE_KIND, obligations.OVERDUE_KIND,
                     delivstall.KIND)
KV = "must_act"                 # {"told": {fingerprint: at}}: the model-free updates already posted
TOLD_KEPT = 200
SECTION = "Must act now"
LATE = {obligations.PROMISE_KIND: "promise overdue", obligations.ORDER_KIND: "order overdue",
        obligations.ORDER_LATE_KIND: "order not started", obligations.OVERDUE_KIND: "obligation overdue", obligations.CLAIM_KIND: "claim does not hold",
        obligations.LANDING_STUCK_KIND: "stuck behind a landing nothing can make",
        obligations.PROMISE_SLACK_KIND: "promise far beyond its work",
        delivstall.KIND: "no evidence for an open order or promise within its clock",
        QUEUE_KIND: "queue wait", URGENT_MSG_KIND: "urgent message unanswered",
        MISSING_KIND: "guard refused a user-ordered step",
        STALE_GATE_KIND: "stuck behind a gate that no longer blocks",
        LIVE_CONT_KIND: "a live order's continue: follow-up is not queued",
        OWN_SUITE_KIND: "a code task's own pytest run is long: pooled `ttp checks` is the way",
        PEER_KIND: "a request from another project needs an owner or a drop"}


def item(ev) -> dict | None:
    try:
        return (json.loads(ev["data"] or "{}") or {}).get("must_act")
    except (TypeError, ValueError, AttributeError):
        return None


def events(db, ids=None) -> list:
    """The queued must-act events, or those among `ids` (any status)."""
    q = ",".join("?" * len(KINDS))
    if ids is None:
        return db.q(f"SELECT * FROM events WHERE status='queued' AND kind IN ({q}) ORDER BY id", KINDS)
    ids = [int(i) for i in ids]
    if not ids:
        return []
    return db.q(f"SELECT * FROM events WHERE kind IN ({q}) AND id IN ({','.join('?' * len(ids))}) ORDER BY id",
                (*KINDS, *ids))


def queued(db) -> bool:
    return bool(events(db))


UNOWNED_S = 600   # an open order still with no owner task this long after its message gets a line


def _unowned(db, now: float) -> list[str]:
    out = []
    for o in obligations.items(db):
        pr = o.get("promise") or {}
        if pr.get("order") is None or not obligations._open(o) or obligations._owner_ids(o):
            continue
        m = db.one("SELECT ts, chat FROM messages WHERE id=?", (int(pr["order"]),))
        if not m or now - float(m["ts"]) < UNOWNED_S:
            continue
        out.append(f"- {o['id']}: user msg #{pr['order']} ({pr.get('class') or 'order'}) has no owner task "
                   f"{int((now - float(m['ts'])) // 60)} min after it: attach one (`obligation` with key {o['id']} "
                   f"and `owners`, or a task_add naming {o['id']}), or drop it with why")
    return out


UNOWNED_READ_S = 15   # the private read-only pass cannot hold the daemon's tick longer than this
INTERRUPT_RESERVE_S = 0.1   # time left to interrupt and close that read before the tick step ends
UNREAD = "Open orders not read this time (slow or unreadable database): an owner may still be needed"


class _ReadState:
    def __init__(self):
        self.by_path = {}   # database path -> its one in-flight read, until a later call collects it


_read_state = _ReadState()


def _read_unowned(db, now: float, opened: list) -> list[str]:
    """Read on a connection owned by the calling worker, never the daemon's shared connection."""
    from .responsibilities import ReadOnly
    from .userwords import open_ro
    conn = open_ro(Path(db.path).absolute())
    opened.append(conn)
    try:
        return _unowned(ReadOnly(conn, strict_kv=True), now)
    finally:
        conn.close()


def unowned(db, now: float | None = None) -> list[str]:
    """One line per open order with no owner task UNOWNED_S after its message: it clears once an owner is
    attached or it is closed, never by a reply (the order_late event at its start_by stays).
    A slow database instead gives an explicit unread line, never a false all-clear."""
    from . import stepclock
    now = time.time() if now is None else now
    left = stepclock.left()
    budget = UNOWNED_READ_S if left is None else min(UNOWNED_READ_S, left - INTERRUPT_RESERVE_S)
    if budget <= 0:
        return [UNREAD]
    key = str(Path(db.path).absolute())
    reading = _read_state.by_path.get(key)
    if reading:
        worker = reading["worker"]
        if worker.is_alive():
            return [UNREAD]
        del _read_state.by_path[key]   # finished between ticks: read afresh below, never serve its stale result
    reading = {"got": {}, "opened": []}

    def work():
        try:
            reading["got"]["lines"] = _read_unowned(db, now, reading["opened"])
        except Exception:
            reading["got"]["lines"] = [UNREAD]

    try:
        worker = reading["worker"] = threading.Thread(target=work, name="must-act-orders", daemon=True)
        _read_state.by_path[key] = reading
        worker.start()
    except Exception:
        _read_state.by_path.pop(key, None)
        return [UNREAD]
    worker.join(budget)
    if not worker.is_alive():
        del _read_state.by_path[key]
        return reading["got"].get("lines", [UNREAD])
    opened = list(reading["opened"])
    if opened:
        try:
            opened[0].interrupt()   # sqlite3 interrupt is safe across threads; the worker closes it
        except sqlite3.Error:   # it finished and closed between the liveness check and the interrupt
            pass
    return [UNREAD]


def block(db, ids, now: float | None = None) -> str:
    """The prompt section naming each must-act item among events `ids`, and each open order with no owner
    (unowned); '' with none."""
    out = []
    for ev in events(db, ids):
        it = item(ev)
        if not it:
            continue
        first = ((ev["text"] or "") if it.get("whole_text") else (ev["text"] or "").split("\n", 1)[0][:300])
        again = " (second wake: you did not act on it last turn)" if ev["kind"] == REWAKE_KIND else ""
        again += " (re-plan: missed twice)" if it.get("replan") else ""
        if ev["kind"] == QUEUE_KIND and it.get("once"):
            again = (" (queue wait: queue its fix now (config_set, task_add or task_update naming the key), or a "
                     "noop whose `why` names the key and the safety rule that holds it; it is raised once and "
                     "retired when the wait ends)")
        elif ev["kind"] == QUEUE_KIND:
            again = (" (queue wait: queue its fix now (config_set, task_add or task_update naming the key or "
                     "updating the task), or a noop whose `why` names the key and the safety rule that holds it; "
                     "else it "
                     "comes back once its cause changes or the wait doubles)")
        if ev["kind"] == STALE_GATE_KIND:
            again = (" (stale gate: re-home, re-point or clear it now (task_update naming the key, a config_set such "
                     "as machines.allowed, or an owner for the promise), or a noop whose `why` names the key and the "
                     "rule that truly holds it; never lift a user's hold or pause)")
        if ev["kind"] == URGENT_MSG_KIND and not it.get("owner_task"):   # an owner task posts it (msgurgent._start_owner)
            again = (" (urgent message with no finding yet: post the first finding in its chat now, with times, "
                     "before anything else; `ttp urgent-reply <chat> <text>` posts it mid-turn)")
        owners = f"; owners #{', #'.join(map(str, it.get('tasks') or []))}" if it.get("tasks") else "; no owner task"
        out.append(f"- {it['key']} in chat {obligations._chat(it['chat'])}{owners}{again}: {first}")
    out += [x for x in unowned(db, now) if x.split(":", 1)[0] not in {y.split(" in chat", 1)[0] for y in out}]
    if not out:
        return ""
    return (f"## {SECTION}\nEach item below is late or did not hold. Act on every one in this turn: re-order or start its "
            "work (task_add or task_update naming its key, or updating its owner), record or close it "
            "(`obligation` with its key), or a noop whose `why` names its key and what is true. A promise or "
            "order is cleared only by a step that moves it (an owner attached or woken, a task change, a `justify` "
            "naming what changed, a receipt, a drop with why), never by a reply, notify, noop or a new time alone. A chat reply "
            "only for a result, an outage or a blocker only the user can clear: routine updates wait for the "
            "chat's digest. An item with no such action wakes you once more, then goes in its chat's digest.\n"
            + "\n".join(out))


def _names(text, key: str) -> bool:
    return bool(re.search(rf"(?<![\w./-]){re.escape(key)}(?![\w-]|\.\d)", str(text or "")))


def _owner_step(a: dict, key: str, owners: set) -> str | None:
    """The steps replan.plan_change does not decide: an owner woken, a receipt or a drop with why (a reopen is none)."""
    if a.get("type") == "task_update" and a.get("wake_now") and as_int(a.get("id")) in owners:
        return f"task_update wakes owner #{a['id']}"
    why = str(a.get("why") or "").strip()
    if a.get("type") == "obligation" and str(a.get("key") or "").strip() == key \
            and (str(a.get("evidence") or "").strip() or why and not why.lower().startswith("reopen:")):
        return f"obligation action on {key}"
    return None


def acted(it: dict, actions: list, applied, plan: str | None = None) -> str | None:
    """How an applied action of the turn acted on must-act item `it`; None when none did. For a deliverable
    (DELIVERABLE_KINDS) only a step counts, the one rule replan.plan_change decides (`plan`: its answer for the
    batch) or _owner_step: a reply, notify, noop or bare due move only talks."""
    deliverable = it.get("kind") in DELIVERABLE_KINDS
    if deliverable and plan:
        return plan
    key, chat, owners = it["key"], obligations._chat(it.get("chat")), set(it.get("tasks") or [])
    queue = it.get("kind") in (QUEUE_KIND, MISSING_KIND, STALE_GATE_KIND, OWN_SUITE_KIND)   # the fix is a setting change or naming the rule
    for i in sorted(applied or ()):
        a = actions[i] if 0 <= i < len(actions) else None
        if not isinstance(a, dict):
            continue
        t = a.get("type")
        if deliverable:
            if step := _owner_step(a, key, owners):
                return step
            continue
        if t in ("task_add", "task_update"):
            if any(_names(v, key) for v in a.values() if isinstance(v, str)):
                return f"{t} names {key}"
            if t == "task_update" and as_int(a.get("id")) in owners:
                return f"task_update of owner #{a['id']}"
            if t == "task_add" and as_int(a.get("continues")) in owners:
                return f"task_add continues owner #{a['continues']}"
        elif t == "obligation" and str(a.get("key") or "").strip() in {key, *(it.get("promises") or ())}:
            return f"obligation action on {key}"
        elif t == "noop" and any(_names(v, key) for v in a.values() if isinstance(v, str)):
            return f"noop names {key}"
        elif it.get("kind") == PEER_KIND:   # a reply or notify is no owner: only a task, an obligation or a noop acts
            continue
        elif queue:   # any config change, or words naming the item (the rule that holds it)
            if t == "config_set" and it.get("kind") != OWN_SUITE_KIND:
                return "config_set"
            if t in ("reply", "notify") and any(_names(v, key) for v in a.values() if isinstance(v, str)):
                return f"{t} names {key}"
        elif t == "reply" and (chat == "all" or obligations._chat(a.get("chat")) in (chat, "all")):
            return f"reply to chat {chat}"
        elif t == "notify":
            return "notify"
    return None


def _status(p, it: dict) -> str:
    from . import timefmt
    db = p.db
    o = obligations.get(db, it["key"]) or {}
    lines = [f"{LATE.get(it.get('kind'), 'late')}: {o.get('text') or it['key']}"]
    pr = o.get("promise") or {}
    if pr.get("due"):
        lines[0] += f" (due {timefmt.long(pr['due'], p)})"
    ids = it.get("tasks") or []
    for t in db.q(f"SELECT id, title, status, blocked_reason, updated FROM tasks WHERE id IN "
                  f"({','.join('?' * len(ids))})", ids) if ids else []:
        run = db.one("SELECT started, ended, status FROM runs WHERE task=? ORDER BY id DESC LIMIT 1", (t["id"],))
        last = (f"last run {run['status']}, started {timefmt.long(run['started'], p)}" if run and run["started"]
                else "no run started yet")
        why = f"; {str(t['blocked_reason'])[:120]}" if t["blocked_reason"] and t["status"] != "done" else ""
        lines.append(f"Owner #{t['id']} {str(t['title'])[:80]}: {t['status']}{why}; {last}; "
                     f"last change {timefmt.long(t['updated'], p)}")
    if not ids:
        lines.append("Owner: no task owns it yet")
    return "\n".join(lines)


def settle(p, ids, actions, applied, now: float | None = None, before: dict | None = None,
           since: float | None = None) -> list[tuple[str, str]]:
    """After a turn that handled events `ids` and applied `applied` (indexes into `actions`): an item no
    action touched is raised once more, or, the second time, told to its chat model-free. Returns
    (issue key, issue text) per item told, for the daemon to raise. `before`, `since`: the batch's
    replan.snapshot and the time it started applying, for plan_change."""
    now = time.time() if now is None else now
    db = p.db
    issues: list[tuple[str, str]] = []
    for ev in events(db, ids):
        it = item(ev)
        if not it or not isinstance(actions, list):
            continue
        it = {**it, "kind": it.get("kind") or ev["kind"]}   # the obligation items carry none: their event's kind is it
        if it.get("kind") == URGENT_MSG_KIND:   # msgurgent's watchdog owns the follow-up (holding note, user alert)
            continue
        if it.get("kind") == QUEUE_KIND:   # acted: no more raises for this wait; else a new cause or doubled wait does
            if acted(it, actions, applied):
                from . import queuewait
                queuewait.record_act(db, str(it.get("episode") or ""), now,
                                     queuewait.fix_owner(db, it, actions, applied))
            continue
        o = obligations.get(db, it["key"])
        plan = replan.plan_change(db, o, actions, set(range(len(actions))) - set(applied or ()), since, before) \
            if o and it.get("kind") in DELIVERABLE_KINDS else None
        if acted(it, actions, applied, plan):
            continue
        if o and not obligations._open(o):
            continue   # closed meanwhile (kept, dropped): nothing is owed
        if it.get("kind") == OWN_SUITE_KIND:   # the run ended meanwhile: nothing is owed
            from . import ownsuite
            if not ownsuite.live({"rc": it.get("rc")}):
                continue
        if it.get("kind") == PEER_KIND:   # answered, received or dropped meanwhile: nothing is owed
            from . import peerreq
            if not peerreq.is_open(db, it["key"]):
                continue
        if it.get("kind") == LIVE_CONT_KIND:   # dropped or taken up meanwhile: nothing is owed
            from . import unstarted
            fe = db.q("SELECT id, task, text, data FROM events WHERE id=?", (as_int(it.get("followup")),))
            if not fe or not unstarted.live_continue(db, fe[0], obligations.open_keys_by_task(db)):
                continue
        fp = ev["fingerprint"]
        if ev["kind"] != REWAKE_KIND:
            data = {"must_act": {**it, "of": fp, "kind": ev["kind"]}}
            talked = " (talked, not acted: only a reply, notify, noop or new time)" if it.get("kind") in DELIVERABLE_KINDS \
                and any(isinstance(actions[i], dict) and actions[i].get("type") in ("reply", "notify", "noop", "obligation")
                        for i in applied or () if 0 <= i < len(actions)) else ""
            obligations._raise(db, now, f"{fp}:rewake", REWAKE_KIND,
                               f"Not acted on last turn{talked}. {ev['text'] or ''}", ev["task"], data)
            continue
        first = str(it.get("of") or fp)
        if first in ((db.kv(KV) or {}).get("told") or {}):
            continue
        text = (f"Automatic update from the project's records (the coordinator did not act on this in two "
                f"turns): {_status(p, it)}")
        chat = obligations._chat(it.get("chat"))
        from . import chatdigest   # routine: the chat's next digest carries it; an outage or user-only blocker goes now
        owners = [i for i in (it.get("tasks") or []) if str(i).isdigit()]
        blocked = [str(t["blocked_reason"] or "") for t in db.q(
            f"SELECT blocked_reason FROM tasks WHERE status='blocked' AND id IN ({','.join('?' * len(owners))})",
            owners)] if owners else []
        now_ = (it.get("kind") == obligations.CLAIM_KIND or it.get("outage") is True
                or chatdigest.urgent(" ".join([str((o or {}).get("text") or ""), *blocked])))   # not the event:
        # its text is the coordinator's instructions, not what the user was told
        heard = ("its chat's next digest carries the update from the records"
                 if chatdigest.routine(p, chat, text, "must-act not acted on", now, at_once=now_)
                 else "its chat was told model-free")
        with db.tx():   # marked only once held or posted: a failed hold is tried again next turn
            st = db.kv(KV) or {}
            told = st.setdefault("told", {})
            told[first] = now
            if len(told) > TOLD_KEPT:
                for k in sorted(told, key=told.get)[:len(told) - TOLD_KEPT]:
                    del told[k]
            db.set_kv(KV, st)
        issues.append((f"must-act:{first}", f"must-act item {it['key']} ({LATE.get(it.get('kind'), 'late')}) "
                                             f"got no action in two coordinator turns; {heard}. Event {first}."))
    return issues
