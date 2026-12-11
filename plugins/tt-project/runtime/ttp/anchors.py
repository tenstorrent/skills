# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What a hold waits on, so no blocked task stalls silently.

The coordinator sets a task blocked (task_update status=blocked) only with `waits_on`, one of:
- `ask:<id>`: an open ask (`ask:new`: the ask this turn sends); over once it is resolved or expired,
- `resource:<name>`: over once the resource is not paused and its lock is free,
- `until:<time>`: over at that time (a delay such as 6h or an ISO time, as start_after),
- `when:<probe>`: over once the shell probe exits 0 (as start_when; the daemon runs it).
A coordinator hold on only `until:` or `when:` (not a landing) is stored as a deferral instead: the
task is queued with start_after or start_when (coordinator._hold_as_deferral), so no blocker sweep
re-reads it. Any other is kept as the task label `waits:<kind>:<value>` (an until as epoch seconds). The daemon requeues an
anchored hold once its anchor is over, model-free (Daemon.sweep_holds). It lives only while the task is
blocked: a trigger in db.py drops it from any write that leaves it on a task in another status.

A worker's blocked hand-off that kept a `retry_when` probe is anchored on it (retry_anchor, by the sweep). A block with none whose reason or resources name a paused or busy resource, or a machine with a known outage, is anchored by the sweep (derive: `resource:<name>`, or `until:<the outage's end>`, as the outage ledger records no probe); one with nothing derivable raises one `unanchored_block` event after 30 minutes, and the blocker sweep and daily review list it. Other blocks carry no anchor, nor do holds from before anchors (one that also carries
a start_when or start_after counts as anchored: the daemon requeues it when that is over). Each daemon block
without an anchor raises a queued task_blocked event (alerts.raise_blocked), so the coordinator decides it. A hold with no
anchor is stale once held past coordinator.hold_max_h, or once the user wrote after it was held (that
message may be what it waited for). A stale set with a member not in the last one raises one
`stale_holds` event: a tricky coordinator turn (one the turn gates never skip) that lists them.
"""
from __future__ import annotations

import re
from typing import Any

from . import timefmt
from .db import load_result
from .util import task_labels

PREFIX = "waits:"
KINDS = ("ask", "resource", "until", "when")
SHARED_KINDS = ("ask", "resource")   # anchors many tasks share: the digest lists them on one line
NEW_ASK = "new"                 # `ask:new`: the ask sent in the same turn
STALE_EVENT = "stale_holds"
TRIGGER = "stale holds"
SINCE_KEY = "holds_since"       # kv {task id: when the sweep first saw it blocked (or its last update)}
STALE_KEY = "stale_holds_seen"  # kv: the stale set the last sweep saw
UNANCHORED_EVENT = "unanchored_block"
UNANCHORED_KEY = "unanchored_seen"   # kv: the ids already raised, so one block raises one event
UNANCHORED_MIN = 30.0   # minutes a block may sit with no derivable anchor before the coordinator hears of it
HOLD_MAX_H = 12.0
LIST_MAX = 20


def anchor(task: dict) -> tuple[str, str] | None:
    """The task's (kind, value) anchor, or None."""
    for lb in task_labels(task):
        if isinstance(lb, str) and lb.startswith(PREFIX):
            kind, _, value = lb[len(PREFIX):].partition(":")
            if kind in KINDS and value:
                return kind, value
    return None


def deferred(task: dict) -> bool:
    """Whether a blocked task also carries a start_when probe or a start_after time: the daemon requeues it
    when that is over (Daemon._release_deferred_holds), so it waits on something, though it has no anchor."""
    for lb in task_labels(task):
        if isinstance(lb, str) and lb.partition(":")[0] in ("start_when", "start_after") and \
                lb.partition(":")[2].strip().lower() not in ("", "now"):
            return True
    return False


PROBE_MAX = 2000   # longest probe kept as an anchor


def retry_anchor(task: dict) -> list | None:
    """The labels of a blocked task whose hand-off set a `retry_when` probe (a worker handed off blocked and kept
    the probe that ends its wait) with that probe recorded as a `when` anchor, so the sweep requeues it when the
    probe passes. None when it already has an anchor or a deferral, or its hand-off has no probe (or "now")."""
    if anchor(task) or deferred(task):
        return None
    res = load_result(task.get("result"))
    probe = res.get("retry_when") if res.get("status") == "blocked" else None   # a daemon block keeps an older, spent hand-off
    probe = probe.strip() if isinstance(probe, str) else ""
    return [*without(task_labels(task)), label("when", probe[:PROBE_MAX])] if probe and probe.lower() != "now" else None


def probe_wait(task: dict) -> str:
    """The model-free probe a blocked task waits on ('' for none): its `when` anchor, or a hand-off's `retry_when`
    the sweep has yet to anchor. The daemon requeues the task when the probe passes, so nothing else clears it."""
    a = anchor(task)
    if a:
        return a[1] if a[0] == "when" else ""
    labels = retry_anchor(task)
    return anchor({"labels": labels})[1] if labels else ""


def without(labels: list) -> list:
    return [lb for lb in labels if not (isinstance(lb, str) and lb.startswith(PREFIX))]


def label(kind: str, value: str) -> str:
    return f"{PREFIX}{kind}:{value}"


def describe(kind: str, value: str, where=None) -> str:
    """'waits on ask #12' and the like, for the digest; a time in the home zone `where`."""
    if kind == "ask":
        return f"waits on ask #{value}"
    if kind == "until":
        try:
            return "waits until " + timefmt.long(float(value), where)
        except ValueError:
            return f"waits until {value}"
    return f"waits on {kind} {value[:160]}"


def group_line(kind: str, value: str, tasks: list[dict], now: float, where=None) -> str:
    """One digest line for the blocked tasks held on the same anchor: their ids, the oldest and its title."""
    old = min(tasks, key=lambda t: t["created"])
    title = " ".join(str(old["title"] or "").split())[:80]
    ids = ", ".join(f"#{t['id']}" for t in tasks)
    return (f"- {ids} | blocked | {len(tasks)} tasks, each "
            f"{describe(kind, value, where)} | oldest #{old['id']} {(now - old['created']) / 3600:.1f}h: {title} | "
            "the daemon requeues them together once it is over")


def hold_max_h(cfg: dict) -> float:
    try:
        return max(0.0, float((cfg.get("coordinator") or {}).get("hold_max_h", HOLD_MAX_H)))
    except (TypeError, ValueError):
        return HOLD_MAX_H


def track(db: Any, now: float) -> dict[int, float]:
    """Since when each blocked task is held, {id: ts}, kept in SINCE_KEY so a spec edit does not make an
    old hold look new: the task's last update when first seen, which for a hold from before this sweep
    is the closest record of when it was blocked."""
    old = db.kv(SINCE_KEY, {}) or {}
    since = {}
    for t in db.q("SELECT id, updated FROM tasks WHERE status='blocked'"):
        v = old.get(str(t["id"]))
        since[t["id"]] = float(v) if isinstance(v, (int, float)) else float(t["updated"] or now)
    if {str(k): v for k, v in since.items()} != old:
        db.set_kv(SINCE_KEY, {str(k): v for k, v in since.items()})
    return since


def stale(db: Any, cfg: dict, now: float, since: dict[int, float]) -> list[dict]:
    """Holds with no anchor held past hold_max_h, or older than a user message: {task, title, age_s, why}."""
    limit = hold_max_h(cfg) * 3600
    last_msg = (db.one("SELECT MAX(ts) ts FROM messages WHERE direction='in'") or {}).get("ts")
    out = []
    for t in db.q("SELECT * FROM tasks WHERE status='blocked' ORDER BY id"):
        if anchor(t) or deferred(t):
            continue
        at = since.get(t["id"], float(t["updated"] or now))
        age = now - at
        why = (f"held {age / 3600:.1f}h" if limit and age >= limit else
               "the user wrote since" if last_msg and float(last_msg) > at else "")
        if why:
            out.append({"task": t["id"], "title": t["title"], "age_s": age, "why": why,
                        "reason": t["blocked_reason"] or ""})
    return out


def event_text(rows: list[dict]) -> str:
    shown = "; ".join(f"#{r['task']} {r['title'][:70]} ({r['why']}: {r['reason'][:120] or 'no reason given'})"
                      for r in rows[:LIST_MAX])
    more = f"; and {len(rows) - LIST_MAX} more" if len(rows) > LIST_MAX else ""
    return (f"{len(rows)} blocked task(s) wait on nothing anyone will act on: {shown}{more}. A hold never "
            f"replaces an ask or a decision. For each: decide it yourself and requeue or cancel it; or ask_user "
            f"with a valid blocking category and task_update status blocked waits_on ask:new; or give it an end "
            f"with waits_on until:<time>, when:<probe> or resource:<name>.")


def resources_of(task: dict) -> list[str]:
    return [lb.partition(":")[2] for lb in task_labels(task)
            if isinstance(lb, str) and lb.partition(":")[0] in ("resource", "exclusive", "read")]


def derive(task: dict, names, outages: dict, ready, now: float) -> str | None:
    """The anchor label a block with none can be given, or None. `names`: the resources and machines known
    to the harness; the task's own resources and the ones its blocked reason names count. A named machine
    with a known outage (machine_ledger.outage_entries: it records an end time, no probe) gives
    `until:<its end>`; else a named resource `ready(name)` says is busy or paused gives `resource:<name>`
    (a free one is no reason for the block, so it is not anchored). Only a worker's blocked hand-off is
    derived from: a daemon block (budget, cap) keeps its older hand-off and is the coordinator's to decide."""
    if load_result(task.get("result")).get("status") != "blocked":
        return None
    own = resources_of(task)
    reason = str(task.get("blocked_reason") or "")
    named = [n for n in dict.fromkeys([*own, *sorted(names, key=len, reverse=True)]) if n and (
        n in own or re.search(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", reason, re.I))]
    for n in named:
        ends = [float(e.get("until") or 0) for a, es in outages.items() if n == a or n.startswith((a + "-", a + ":"))
                for e in es.values()]
        if ends and max(ends) > now:
            return label("until", f"{max(ends):.0f}")
    for n in named:
        if not ready(n):
            return label("resource", n)
    return None


def unanchored(db: Any, now: float) -> list[tuple[dict, float]]:
    """(task, seconds blocked) of each blocked task that waits on nothing (no anchor, no start_when or
    start_after), longest first. The age is from SINCE_KEY, else the task's last update."""
    since = db.kv(SINCE_KEY, {}) or {}
    out = []
    for t in db.q("SELECT * FROM tasks WHERE status='blocked' ORDER BY id"):
        if anchor(t) or deferred(t):
            continue
        at = since.get(str(t["id"]))
        out.append((t, now - (float(at) if isinstance(at, (int, float)) else float(t["updated"] or now))))
    return sorted(out, key=lambda x: -x[1])


def unanchored_line(rows: list[tuple[dict, float]]) -> str:
    """The blocker sweep's and the daily review's list of blocks with no recorded end ('' when none)."""
    if not rows:
        return ""
    shown = ", ".join(f"#{t['id']} ({age / 3600:.1f}h)" for t, age in rows[:LIST_MAX])
    return f"unanchored blocks (no ask, resource, until or when; need an end or a decision): {shown}" + \
        (f", and {len(rows) - LIST_MAX} more" if len(rows) > LIST_MAX else "")


def unanchored_event_text(rows: list[tuple[dict, float]]) -> str:
    shown = "; ".join(f"#{t['id']} {t['title'][:70]} (blocked {age / 60:.0f} min: "
                      f"{str(t['blocked_reason'] or 'no reason given')[:120]})" for t, age in rows[:LIST_MAX])
    return (f"{len(rows)} blocked task(s) have no recorded end and none could be derived from a resource or "
            f"outage: {shown}. Give each an end with task_update status blocked waits_on ask:<id>, "
            f"resource:<name>, until:<time> or when:<probe>, or requeue or cancel it.")
