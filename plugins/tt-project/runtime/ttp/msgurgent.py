# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Urgent messages never go silent: model-free intake, ack and a late-reply watchdog.

An inbound message (a chat message, `ttp say`, `ttp note --to`) is urgent when its sender marks it (an
`urgent:` or `[urgent]` prefix, `ttp say --urgent`) or a conservative classifier sees an urgent marker
word or a report that a person's live service is broken (classify; the `urgent_msg` settings add markers
or turn it off). For each one the daemon, with no model call:

1. posts an ack in the sender's chat within `ack_s` (60 s): who is on it (the coordinator, plus the task
   a `#<id>` in the text names, when open) and when the first finding is due (receipt + `first_s`,
   5 min), in the project's home zone, ending with the project's AI tag;
2. keeps the deadlines on disk (kv `urgent_msgs`), so a restart loses none and each fires once;
3. closes a record at the coordinator's first substantive reply in that chat after receipt (kind reply
   or ask: not the ack, a holding note, an alert, a digest line, the daemon's fallback line or an
   ack-only text), or once an owner task is attached to its order;
4. with still no reply `hold_s` (4.5 min) after receipt, posts a holding note in the sender's chat (marked
   as not a finding: when it was received, that the coordinator is on it, the next check), so the chat
   hears back within 5 minutes even when the turn is still thinking;
5. at a missed first-finding deadline raises one high `urgent_msg_late` event whose must-act item wakes
   the coordinator at once past the batching holds (or, with a turn running, reaches that turn as a steer
   update), and at a second miss (`second_s` later) notifies the user at high. With a turn running and no
   reply or owner yet, it also starts one light owner task (`owner_task`, default on) that reads the facts
   and posts the first finding with `ttp urgent-reply`; the record settles with it as the owner, and the
   running turn is not cut and writes the full answer.

A turn that has the message in its prompt is told first, before its digest (`lead`), to post what it
knows with `ttp urgent-reply` before it reads anything; one still silent `nudge_s` (2.5 min) after
receipt gets a steer update saying so, which its hook hands over at its next tool call (`_nudge`).

A classifier false positive costs one ack and, if no reply follows, a holding note: nothing else changes.
The coordinator's turn takes an urgent message ahead of the relay window, debounce and queue (`first`),
and a turn already running gets it mid-run (`reach`): as a steer update where the provider's hook hands
updates over. A working turn is never cut: one that holds an urgent message in its prompt, is compacting
in place or has read the update (a tool call since) keeps the steered message and the next turn, started
the moment it ends, answers what is still open. Only a turn that has not read the update within `read_s`
(5 min) and is none of those is cut, and at most once per `cut_window_s` (30 min), so a burst of urgent
messages cannot livelock the coordinator. A compaction after an answer (compactturn.py) holds the session and has no run row: none
starts while an urgent message waits, and one under way is cancelled (`_free_session`, within the same
`cut_window_s` limit), so the next turn starts at once. A cut turn's successor starts past the batching
holds and reads the urgent message first. With no turn running (a cut turn ended, a failed one, none yet) the daemon starts
that next turn in the same pass, past the coordinator's failure backoff (`next_turn_due`), not at the end
of a full daemon pass."""
from __future__ import annotations

import copy
import json
import re
import threading
import time
from pathlib import Path

from . import cacherefresh, chatdigest, coordroute, timefmt   # coordroute: a lane or shadow turn reads no messages
from .util import as_int

KV = "urgent_msgs"             # {message id: record}: the deadlines, kept on disk
CURSOR = "urgent_msg_cursor"   # the last inbound message id looked at
ACK_KIND, LATE_KIND = "urgent_ack", "urgent_late"
LOCK = threading.RLock()       # tick and ack_now (the urgent watch thread) read and write the records one at a time
ACK_LOCK_WAIT_S = 5.0          # ack_now gives up (the tick acks) rather than wait on a tick pass longer than this
EVENT_KIND = "urgent_msg_late"
CUT_KV = "urgent_last_cut"   # when the reach ladder last cut a coordinator turn
TAIL_BYTES = 65536   # how much of a run's output.jsonl tail is read to see whether it is compacting
ALERT_TEXT_CHARS = 600   # how much of the message an alert quotes
DEFAULTS = {"enabled": True, "ack_s": 60, "first_s": 300, "second_s": 300, "markers": [], "keep_h": 24,
            "stale_s": 900, "read_s": 300, "cut_window_s": 1800, "nudge_s": 150, "hold_s": 270,
            "fold_s": 3600,   # a follow-up folds into an unanswered episode no older than this
            "owner_task": True}   # a deadline missed under a running turn starts one owner task for the message
DONE_STATES = ("done", "failed", "cancelled")

_MARK_RE = re.compile(r"^\s*(?:\[urgent\]|urgent\s*[:!\-]|\*\*urgent\*\*)", re.I)
_WORD_RE = re.compile(r"\b(?:urgent(?:ly)?|asap|emergency|sev\s?[01]|p0|outage|drop everything|right now|"
                      r"immediately)\b", re.I)
_CALM_RE = re.compile(r"\b(?:not|isn'?t|non[- ]?|no)\s*(?:that\s+|very\s+)?urgent\b|\bno rush\b|\bwhenever\b", re.I)
_BROKEN_RE = re.compile(r"\b(?:down(?!-)|broken|dead|not working|doesn'?t work|stopped|offline|failing|failed|crash(?:ed|ing)?|"
                        r"frozen|stuck|black ?screen|no (?:video|audio|picture|signal)|unreachable|can'?t (?:see|watch|connect))\b",
                        re.I)
_LIVE_RE = re.compile(r"\b(?:live|stream(?:ing)?|production|prod|serving|customers?|users?|viewers?|on air)\b", re.I)
NEAR = 90   # characters between the broken word and the live-service word


def config(cfg: dict | None) -> dict:
    return {**DEFAULTS, **((cfg or {}).get("urgent_msg") or {})}


def classify(cfg: dict | None, text: str, context: str = "") -> tuple[bool, str]:
    """(urgent, why) for one inbound message: sender's mark, an urgent marker word, or a broken live
    service. The relayer's `context` is read for the last two, never for the sender's mark."""
    c = config(cfg)
    if not c.get("enabled", True):
        return False, ""
    text = str(text or "")
    if _MARK_RE.search(text) or _MARK_RE.search(str(context or "")):
        return True, "marked urgent by the sender"
    body = f"{text}\n{context or ''}"
    broken = _live_service_broken(body)
    if broken:
        return True, broken
    if _CALM_RE.search(body):
        return False, ""
    extra = [str(m).strip() for m in c.get("markers") or [] if str(m).strip()]
    if (m := _WORD_RE.search(body)):
        return True, f"urgent marker '{m.group(0).lower()}'"
    low = body.lower()
    for m in extra:
        if m.lower() in low:
            return True, f"urgent marker '{m}'"
    return False, ""


def _live_service_broken(body: str) -> str:
    live = [m.start() for m in _LIVE_RE.finditer(body)]
    if not live:
        return ""
    for b in _BROKEN_RE.finditer(body):
        if any(abs(b.start() - i) <= NEAR for i in live):
            return f"report that a live service is broken ('{b.group(0).lower()}')"
    return ""


def mark(text: str, context: str = "") -> tuple[str, str]:
    """`text` (or, with none, `context`) marked urgent for the sender: an `urgent:` prefix."""
    if text.strip():
        return (text if _MARK_RE.search(text) else f"urgent: {text.strip()}"), context
    return text, (context if _MARK_RE.search(context) else f"urgent: {context.strip()}")


# records ------------------------------------------------------------------------------------------
def records(db) -> dict:
    v = db.kv(KV, {})
    return v if isinstance(v, dict) else {}


def _owners(db, text: str) -> list[int]:
    ids = sorted({int(i) for i in re.findall(r"(?<![\w&])#(\d{1,7})\b", text or "")})
    if not ids:
        return []
    rows = db.q(f"SELECT id, status FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids)
    return [r["id"] for r in rows if r["status"] not in DONE_STATES]


def _answered(db, rec: dict) -> bool:
    """The record is settled: the coordinator's first substantive reply in its chat since the message
    arrived (a daemon fallback line or an ack-only text is none), an owner task on its order, or the owner
    task the daemon started for it (_start_owner). A daemon ack, holding note and alert settle nothing."""
    return bool(chatdigest.answered_since(db, rec.get("chat"), rec["mid"], rec.get("covers") or ()) or _order_owned(db, rec)
                or rec.get("owner_task"))


def _order_owned(db, rec: dict) -> bool:
    """An order of one of the record's messages, recorded or linked, has an owner task, or was delivered."""
    from . import obligations
    ids = {int(m) for m in (rec["mid"], *(rec.get("covers") or []))}
    return any(ids & {as_int(m) for m in ((o.get("promise") or {}).get("order"), *(o.get("orders") or []))}
               and (o.get("receipt") or obligations._owner_ids(o))
               for o in obligations._items_view(db) if not o.get("dropped"))


def _covered_ids(rec: dict) -> str:
    """The message ids one episode covers, as "#3", "#3 and #4" or "#3, #4 and #5"."""
    ids = [f"#{m}" for m in (rec["mid"], *(rec.get("covers") or []))]
    return ids[0] if len(ids) == 1 else ", ".join(ids[:-1]) + " and " + ids[-1]


def _episode(db, recs: dict, chat, now: float, c: dict) -> dict | None:
    """The open episode of `chat`: its first urgent message, not yet answered and no older than `fold_s`
    (a folded one never leads)."""
    for r in recs.values():
        if r.get("chat") == chat and not r.get("closed") and not r.get("fold") \
                and now - r["ts"] < float(c["fold_s"]) and not _answered(db, r):
            return r
    return None


def ack_text(p, rec: dict) -> str:
    who = "The coordinator is on it" + (
        f" (task #{', #'.join(map(str, rec['tasks']))} " + ("owns" if len(rec["tasks"]) == 1 else "own") + " it)"
        if rec.get("tasks") else "")
    many = "s " + _covered_ids(rec) if rec.get("covers") else ""
    return _tagged(p.db, f"Got your urgent message{many} ({timefmt.short(rec['ts'], p, rec['ts'])}). {who}. First finding due by "
            f"{timefmt.short(rec['find_due'], p, rec['ts'])}.")


def _tagged(db, text: str) -> str:
    tag = getattr(db, "ai_tag", "") or ""
    return f"{text} {tag}" if tag else text


def any_urgent(cfg: dict | None, rows, now: float) -> bool:
    """Whether one of `rows` (inbound messages: id, ts, text, context) is urgent and fresh enough for
    scan to ack: the daemon's urgent watch then cuts the tick step running (Daemon.urgent_arrived)."""
    c = config(cfg)
    return bool(c.get("enabled", True)) and any(
        now - float(ts) <= float(c["stale_s"]) and classify(cfg, text or "", ctx or "")[0] for _i, ts, text, ctx in rows)


def scan(p, cfg: dict | None, now: float) -> list[dict]:
    """Classify the inbound messages since the cursor; a record and the ack for each urgent one, at most
    `stale_s` old (an older one is a restart's backlog: the turn reads it, nobody waits on an ack)."""
    db, c, new = p.db, config(cfg), []
    if not c.get("enabled", True):
        return new
    cur = int(db.kv(CURSOR, 0) or 0)
    rows = db.q("SELECT * FROM messages WHERE direction='in' AND id>? ORDER BY id LIMIT 200", (cur,))
    if not rows:
        return new
    recs = records(db)
    for m in rows:
        cur = m["id"]
        if now - float(m["ts"]) > float(c["stale_s"]) or str(m["id"]) in recs:
            continue
        urgent, why = classify(cfg, m["text"], m["context"] or "")
        if not urgent:
            continue
        ts = float(m["ts"])
        lead_rec = _episode(db, recs, m["chat"], now, c)
        if lead_rec:
            # A follow-up in the chat of an episode not yet answered: the episode's one ack, holding note
            # and alert cover it, so its own post flags are set and only the reach ladder and the
            # reply that closes it run for it.
            lead_rec["covers"] = [*(lead_rec.get("covers") or []), m["id"]]
            lead_rec["tasks"] = sorted({*(lead_rec.get("tasks") or []), *_owners(db, m["text"] or "")})
            recs[str(m["id"])] = {"mid": m["id"], "chat": m["chat"], "ts": ts, "why": why, "tasks": [],
                                  "fold": lead_rec["mid"], "acked": now, "held": now, "late": now,
                                  "escalated": now, "nudged": now, "closed": None, "reached": None}
            new.append(recs[str(m["id"])])
            continue
        rec = {"mid": m["id"], "chat": m["chat"], "ts": ts, "why": why, "tasks": _owners(db, m["text"] or ""),
               "ack_due": ts + float(c["ack_s"]), "find_due": ts + float(c["first_s"]),
               "second_due": ts + float(c["first_s"]) + float(c["second_s"]),
               "acked": None, "late": None, "escalated": None, "closed": None, "reached": None,
               "nudged": None, "held": None}
        recs[str(m["id"])] = rec
        new.append(rec)
    db.set_kv(CURSOR, cur)
    if new:
        db.set_kv(KV, recs)
    return new


def _ack(p, rec: dict, now: float) -> None:
    """Post the ack of urgent record `rec` on p.db and mark it acked at `now`."""
    p.db.post("out", ack_text(p, rec), chat=rec["chat"], kind=ACK_KIND, severity="normal", keep_tag=True)
    rec["acked"] = now


def ack_now(p, cfg: dict | None, db, now: float | None = None) -> list[str]:
    """The ack of each urgent message not yet acked, posted at once on `db`, a connection of the calling
    thread (Project.open_db): the urgent watch thread acks from outside a long tick. The reach and
    deadline ladder stays with tick. Returns the ids acked."""
    now = time.time() if now is None else now
    if not config(cfg).get("enabled", True) or not LOCK.acquire(timeout=ACK_LOCK_WAIT_S):
        return []
    try:
        q = copy.copy(p)
        q._db = db   # Project.db is this connection on the copy
        scan(q, cfg, now)
        recs, acked = records(db), []
        for key, rec in recs.items():
            if rec.get("acked") is None and not rec.get("closed") and not _answered(db, rec):
                _ack(q, rec, now)
                acked.append(key)
        if acked:
            db.set_kv(KV, recs)
        return acked
    finally:
        LOCK.release()


def tick(p, cfg: dict | None, now: float | None = None, steer=None) -> list[str]:
    """One daemon pass: scan, ack, watch the deadlines. `steer(text, key)` delivers a late item into a
    running coordinator turn (True when one took it). Returns what happened, for the log."""
    with LOCK:
        return _tick(p, cfg, now, steer)


def _tick(p, cfg: dict | None, now: float | None, steer) -> list[str]:
    now = time.time() if now is None else now
    db, c, out = p.db, config(cfg), []
    scan(p, cfg, now)
    recs = records(db)
    if not recs:
        return out
    changed = False
    for key, rec in list(recs.items()):
        if rec.get("closed"):
            if now - float(rec["closed"]) > float(c["keep_h"]) * 3600:
                del recs[key]
                changed = True
            continue
        if _answered(db, rec):
            rec["closed"] = now
            changed = True
            if rec.get("acked") is None:
                rec["acked"] = now   # answered before the ack: the answer is the ack
            continue
        if rec.get("acked") is None:
            _ack(p, rec, now)
            changed = True
            out.append(f"ack {key}")
        # A turn that had it and ended with no reply (cut, failed, lost): reached again, so the next turn
        # is started for it at once (next_turn_due). A record waiting for the next turn is looked at every
        # pass: a turn that started since has it (or is steered), and a compaction in the way is cancelled.
        if rec.get("reached") in (None, "steer", "next") or rec.get("reached") in ("in_turn", "cut") and (
                not turn_running(db) or not _running(db) and _kept_open(db, rec["mid"])):
            how = reach(p, rec, c, now)
            if how != rec.get("reached"):
                rec["reached"] = how
                changed = True
                if how:
                    out.append(f"reach {key} {how}")
        if rec.get("nudged") is None and now >= rec["ts"] + float(c["nudge_s"]) and _nudge(p, rec, now, steer):
            rec["nudged"] = now
            changed = True
            out.append(f"nudge {key}")
        if rec.get("held") is None and rec.get("late") is None and now >= min(rec["ts"] + float(c["hold_s"]),
                                                                              rec["find_due"]):
            rec["held"] = now
            changed = True
            out.append(f"hold {key}")
            many = rec.get("covers")
            db.post("out", _tagged(db, f"Holding note, not a finding: your urgent message{'s ' + _covered_ids(rec) if many else ''} from "
                                       f"{timefmt.short(rec['ts'], p, now)} {'are' if many else 'is'} with the coordinator, which has not "
                                       f"posted its first finding yet ({_reached_text(rec, p, now)}). Next check {timefmt.short(max(rec['find_due'], now + 60), p, now)}."),
                    chat=rec["chat"], kind="urgent_late", severity="high", keep_tag=True)
        if rec.get("late") is None and now >= rec["find_due"]:
            rec["late"] = now
            changed = True
            out.append(f"late {key}")
            if c["owner_task"] and turn_running(db):
                rec["owner_task"] = _start_owner(p, rec, now)
                out.append(f"owner {key} #{rec['owner_task']}")
                db.set_kv(KV, recs)   # saved before the alert, so a failing tick never starts a second one
            _late(p, db, rec, now, steer)
        if rec.get("late") is not None and rec.get("escalated") is None and now >= rec["second_due"]:
            rec["escalated"] = now
            changed = True
            out.append(f"escalated {key}")
            db.post("out", f"Urgent message{'s' if rec.get('covers') else ''} {_covered_ids(rec)} in chat {rec['chat'] or 'all'} still "
                      f"{'have' if rec.get('covers') else 'has'} no reply after "
                      f"{int((now - rec['ts']) // 60)} min (received {timefmt.short(rec['ts'], p, now)}). "
                      f"{_reached_text(rec, p, now)}; nothing has answered by {timefmt.short(rec['late'], p, now)}.",
                  chat=None, kind="alert", severity="high")
    if changed:
        db.set_kv(KV, recs)
    return out


def _reached_text(rec: dict, p, now: float) -> str:
    """The coordinator's turn state as it is now, and what the reach ladder did with the message, for the
    holding note and the escalated alert."""
    run = _running(p.db)
    since = run["started"] if run else cacherefresh.in_flight_since()   # a refresh or compaction turn has no run row
    state = (f"A coordinator turn has been running since {timefmt.short(since, p, now)}" if since is not None
             else "No coordinator turn is running")
    how = (f"a turn that had read nothing was cut for it at {timefmt.short(rec['cut'], p, now)}" if rec.get("cut")
           else {"steer": "it was steered into a running turn", "in_turn": "a turn has it in its prompt",
                 "next": "it waits for the next turn"}.get(rec.get("reached")))
    return f"{state}{'; ' + how if how else ''}"


def _start_owner(p, rec: dict, now: float) -> int:
    """The one owner task of urgent message `rec`: it posts the first finding in the message's chat, so the
    running turn writes the full answer. Recording the message's order stays the coordinator's."""
    from . import spans
    chat, ids, many = rec["chat"] or "all", _covered_ids(rec), "s" if rec.get("covers") else ""
    tag = spans.new_tag()   # one delimiter for every message of the episode
    quoted = "\n\n".join(
        spans.wrap(str((p.db.one("SELECT text FROM messages WHERE id=?", (m,)) or {}).get("text") or "")[:ALERT_TEXT_CHARS],
                   f"urgent message #{m}", tag) for m in (rec["mid"], *(rec.get("covers") or [])))
    spec = (f"Urgent message{many} {ids} in chat {chat} (received {timefmt.short(rec['ts'], p, now)}) got no finding "
            f"and the coordinator's turn is busy.\n\n{quoted}\n\n"
            f"Read only the facts it needs (`ttp status`, `ttp task <project> show <id>`), then post the first finding "
            f"once: `ttp urgent-reply {chat} \"<what you found, the time, who acts, the next check>\"`. Change no code, task "
            f"or setting. Hand off done with the same text.")
    return p.db.add_task(f"Urgent first finding for message{many} {ids}", spec, kind="question", tier="light",
                         priority=1, origin="daemon", reply_chat=chat)


def owner_may_post(db, chat, task) -> bool:
    """`task` is the owner task started for an urgent message of `chat` that no real reply has answered:
    it may post that one first finding (`ttp urgent-reply`)."""
    tid = as_int(task)
    return tid is not None and any(
        r.get("owner_task") == tid and r.get("chat") == chat and not chatdigest.answered_since(db, chat, r["mid"], r.get("covers") or ())
        for r in records(db).values())


def _late(p, db, rec: dict, now: float, steer) -> None:
    text = (f"Urgent message{'s' if rec.get('covers') else ''} {_covered_ids(rec)} in chat {rec['chat'] or 'all'} got no finding by "
            f"{timefmt.short(rec['find_due'], p, now)} ({rec['why']}). " + (
                f"Task #{rec['owner_task']} reads the facts and posts the first finding; write the full answer."
                if rec.get("owner_task") else
                "Post the first finding in that chat now (`ttp urgent-reply`, or a reply action), with times."))
    it = {"key": f"urgent#{rec['mid']}", "chat": rec["chat"] or "all", "kind": EVENT_KIND, "owner_task": rec.get("owner_task"),
          "tasks": sorted({*(rec.get("tasks") or []), *([rec["owner_task"]] if rec.get("owner_task") else [])})}
    from . import obligations
    obligations._raise(db, now, f"urgent#{rec['mid']}:late", EVENT_KIND, text, None, {"must_act": it})
    if steer is not None:
        try:
            steer(text, f"urgent-late-{rec['mid']}")
        except Exception:   # the event still wakes the next turn
            pass


def _nudge(p, rec: dict, now: float, steer) -> bool:
    """A running turn that has the urgent message in its prompt but posted nothing yet: one steer update
    telling it to post what it knows now (its hook hands it over at the next tool call). True once sent."""
    if steer is None or rec.get("reached") == "steer":   # a steered turn was already told to post first
        return False
    run = _running(p.db)
    row = p.db.one("SELECT handled FROM messages WHERE id=?", (rec["mid"],))
    if not run or not (_in_turn(run, rec["mid"]) or (row and row["handled"])):
        return False
    try:
        return bool(steer(f"Urgent message #{rec['mid']} in chat {rec['chat'] or 'all'} (received "
                          f"{timefmt.short(rec['ts'], p, now)}) still has no finding; due "
                          f"{timefmt.short(rec['find_due'], p, now)}. Post what you know now: `ttp urgent-reply "
                          f"{rec['chat'] or 'all'} \"<finding so far, with times>\"`, then keep going.",
                          f"urgent-nudge-{rec['mid']}"))
    except Exception:   # the holding note still reaches the chat
        return False


def lead(p, cfg: dict | None, msgs: list, ids) -> str:
    """The wake prompt's first lines for the urgent messages among `msgs` (`first`'s ids, a record made
    or not yet): post first, then read."""
    rows = [m for m in msgs if m["id"] in (ids or ())]
    if not rows:
        return ""
    now, first_s = time.time(), float(config(cfg)["first_s"])
    return ("## Urgent: post first\nBefore you read or run anything else, post what you know now in each chat "
            "below (one line, with times), then investigate:\n" + "\n".join(
                f"- message #{r['id']}, received {timefmt.short(float(r['ts']), p, now)}, first finding due "
                f"{timefmt.short(float(r['ts']) + first_s, p, now)}: `ttp urgent-reply {r['chat'] or 'all'} \"<what you know "
                f"now, with times>\"`" for r in rows))


# the turn ---------------------------------------------------------------------------------------
def open_for_chat(db, chat) -> list[dict]:
    """Records still awaiting a reply in `chat` (None: any), for `ttp urgent-reply` and the turn."""
    return [r for r in records(db).values() if not r.get("closed") and (chat is None or r.get("chat") == chat)]


def pending(db) -> list[dict]:
    return open_for_chat(db, None)


def deliver_running(p, text: str, key: str) -> bool:
    """Append `text` to the steer.md of a running coordinator turn (its hook hands it over after the next
    tool call); True when a turn is running to take it."""
    from .coordinator import _append_update
    r = p.db.one("SELECT dir FROM runs WHERE role='coordinator' AND status='running' AND " + coordroute.OWN_SQL + " ORDER BY id DESC LIMIT 1")
    if not r or not r["dir"]:
        return False
    _append_update(Path(r["dir"]) / "steer.md", text, key)
    return True


# the turn: urgent first, and mid-run ---------------------------------------------------------------
def first(db, cfg: dict | None, msgs: list) -> tuple[list, set]:
    """`msgs` (unhandled inbound rows) with the urgent ones first, in their own order, and the set of
    their ids: a record already open for it, or the classifier (the same conservative one the ack uses)."""
    c = config(cfg)
    if not c.get("enabled", True) or not msgs:
        return list(msgs), set()
    recs = records(db)
    ids = set()
    for m in msgs:
        rec = recs.get(str(m["id"]))
        if (rec and not rec.get("closed")) or (not rec and classify(cfg, m["text"], m["context"] or "")[0]):
            ids.add(m["id"])
    return sorted(msgs, key=lambda m: m["id"] not in ids), ids


def next_turn_due(db, cfg: dict | None) -> bool:
    """An open urgent message no turn has yet and no coordinator turn running: the daemon starts the next
    turn now, in the same pass and past its failure backoff, not at the end of a full daemon pass. A paused
    project starts none."""
    return not db.kv("paused", False) and not turn_running(db) and awaiting_turn(db, cfg)


def awaiting_turn(db, cfg: dict | None, read=()) -> bool:
    """An urgent message no turn has read yet, acknowledged or not (one that came in during the turn waits
    for the tick): a compaction after an answer is delayed for it. `read`: message ids the turn that just
    ended read (not yet marked handled)."""
    c = config(cfg)
    if not c.get("enabled", True):
        return False
    recs, now = records(db), time.time()
    rows = [m for m in db.q("SELECT id, ts, text, context FROM messages WHERE direction='in' AND handled=0")
            if m["id"] not in set(read)
            and (str(m["id"]) in recs or now - float(m["ts"]) <= float(c["stale_s"]))]
    return bool(first(db, cfg, rows)[1])


def turn_running(db) -> bool:
    """Whether a coordinator turn runs now: a run row, or a session refresh or compaction (it has no row)."""
    return bool(_running(db)) or cacherefresh.in_flight()


def _kept_open(db, mid: int) -> bool:
    """A turn that read the message did not settle it (kept for its next turn): a compaction after that
    answer is cancelled for it like for any open urgent message."""
    row = db.one("SELECT handled FROM messages WHERE id=?", (mid,))
    return bool(row) and not row["handled"]


def _running(db):
    return db.one("SELECT id, dir, provider, started, note FROM runs WHERE role='coordinator' AND "
                  "status='running' AND " + coordroute.OWN_SQL + " ORDER BY id DESC LIMIT 1")


def _in_turn(run, mid: int) -> bool:
    try:
        return mid in ((json.loads(run["note"] or "{}") or {}).get("messages") or [])
    except (TypeError, ValueError, AttributeError):
        return False


def reach(p, rec: dict, c: dict, now: float) -> str | None:
    """Get the urgent message to the coordinator now. Returns where it stands, kept in the record:
    "next" (no turn runs: the next one starts past the holds), "in_turn" (the running turn already has it
    in its prompt), "steer" (an update is in the running turn's steer.md: kept while the turn works, the
    next turn answers what is still open when it ends), "cut" (a turn that read nothing within `read_s`
    was stopped to restart with it first: its messages and events stay queued; the session resumes),
    None (a turn that cannot read updates is younger than `read_s`: tried again next pass). A working
    turn is never cut: it holds an urgent message in its prompt, is compacting in place, or has read the
    update. At most one cut per `cut_window_s`, so a burst of messages cannot livelock the coordinator."""
    db = p.db
    run = _running(db)
    if not run or not run["dir"]:
        return _free_session(db, c, now)
    row = db.one("SELECT handled FROM messages WHERE id=?", (rec["mid"],))
    if _in_turn(run, rec["mid"]) or (row and row["handled"]):   # a turn read it already
        return "in_turn"
    run_dir = Path(run["dir"])
    if (run_dir / "STOP").exists():
        return "next"   # already ending: the next turn reads it
    from .hook import OFFSET_FILE, steer_hooked
    hooked = steer_hooked(run_dir, run["provider"])
    if hooked and rec.get("reached") != "steer":
        m = db.one("SELECT text, context FROM messages WHERE id=?", (rec["mid"],))
        from .coordinator import _append_update
        _append_update(run_dir / "steer.md", (
            f"URGENT message #{rec['mid']} in chat {rec['chat'] or 'all'} arrived while you work ({rec['why']}): "
            f"{(m['text'] if m else '')[:ALERT_TEXT_CHARS]}\nPost the first finding in that chat now, with times "
            f"(`ttp urgent-reply`), before anything else."), f"urgent-{rec['mid']}")
        rec["steered"] = now
        rec["steer_end"] = (run_dir / "steer.md").stat().st_size
        return "steer"
    try:
        read = hooked and int((run_dir / OFFSET_FILE).read_text()) >= int(rec.get("steer_end") or 0)
    except (OSError, ValueError):
        read = False
    if read:   # a tool call since the steer: the turn has it, whatever lands in steer.md later
        return "steer"
    if any(_in_turn(run, r["mid"]) for r in records(db).values() if r["mid"] != rec["mid"]):
        return "steer" if hooked else None   # the turn works an urgent message: its tail answers this one
    waited = now - float(rec.get("steered") or rec["ts"])
    if (waited < float(c["read_s"]) or _compacting(run_dir) or (not hooked and _output_recent(run_dir, now, c))
            or now - float(db.kv(CUT_KV, 0) or 0) < float(c["cut_window_s"])):
        return "steer" if hooked else None
    db.set_kv(CUT_KV, now)
    rec["cut"] = now
    return _cut(run_dir)


def _free_session(db, c: dict, now: float) -> str:
    """No turn has a run row: a compaction after an answer may hold the session, and a turn cannot read
    an update meanwhile. It is cancelled (compactturn.cancel_running), at most once per `cut_window_s` like a turn
    cut, so the next turn starts now; its answer's due check compacts again."""
    from . import compactturn
    if compactturn.compaction_running() and now - float(db.kv(CUT_KV, 0) or 0) >= float(c["cut_window_s"]):
        if compactturn.cancel_running():
            db.set_kv(CUT_KV, now)
    return "next"


def _output_recent(run_dir: Path, now: float, c: dict) -> bool:
    """A turn that cannot read updates (no hook) and wrote output within `read_s`: it is working."""
    try:
        return now - (run_dir / "output.jsonl").stat().st_mtime < float(c["read_s"])
    except OSError:
        return False


def _compacting(run_dir: Path) -> bool:
    """A Claude turn compacting in place: its latest system status is "compacting" and no assistant, user
    or result event follows. It makes no tool call meanwhile, so it cannot read an update."""
    try:
        with open(run_dir / "output.jsonl", "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL_BYTES))
            lines = f.read().splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") in ("assistant", "user", "result"):
            return False
        if ev.get("type") == "system" and ev.get("subtype") in ("status", "compact_boundary", "init"):
            return ev.get("status") == "compacting"
    return False


def _cut(run_dir: Path) -> str:
    from . import runner
    runner.request_stop(run_dir, "preempt")   # a resumable stop: nothing is marked failed, the batch stays queued
    return "cut"
