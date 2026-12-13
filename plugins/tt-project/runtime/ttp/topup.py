# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Budget top-ups: an urgent or user-ordered task never waits on its per-task budget.

A task qualifies (eligible) when it is urgent (urgent.is_urgent: priority 1, a spec `urgent:` line),
was created for a user's order (origin 'user', or it answers a chat: reply_chat), owns an open
obligation (obligations.owned_open), or is a review hop (chainprio.is_hop: `Review #`, `Fix review #`,
`Re-review #`) of a task that qualifies. When dispatch finds
such a task with its budget spent, the daemon raises its budget by its tier's default
(budget.task_default_usd) plus what its last run's first call cost (first_call_usd: a resumed run reloads
its context there, so a smaller top-up would be spent before any work) and starts it in the same tick, with no coordinator turn
(Daemon._dispatch). A run of one stopped by its budget mid-run goes back to the queue, not to failed,
so the next tick tops it up and continues it (Daemon._finish_worker); a budget stop is either the
runner's check (run status 'budget') or the agent's own cap (a failed run, error_max_budget_usd:
turnsize.over_budget), recorded on the run (mark_stop) for the runaway guard. Each top-up is one KIND event on
the task (data: the budget before and after, the branch head, the count), handled at once so it wakes
no turn, and one low notice to the chat.

Hard limits stay: the dollar caps (the budget gate, _start_hold's 'caps') still hold or stop it, as
for any task. Runaway guard (runaway): when a run stopped by its budget follows a top-up that itself
followed a run stopped by its budget, with no hand-off and the branch head unchanged since that
top-up, the task ends failed with that evidence: it is never topped up forever nor held on budget.
Every other task keeps the plain budget hold (task_budget_exhausted). `budget.urgent_topup` false
turns this off (default on).

Any other task's budget is raised by the coordinator: a task_update `budget_usd` above its current
budget, on a blocked, queued (waiting) or running task (raise_refusal), recorded as one RAISE_KIND event
(record_raise); a task blocked on its spent budget is queued again by it. A running task's runs get the
new limit at once (reach_run: the runner's check rereads it); a run the agent's own fixed cap stopped
after the raise goes back to the queue, no attempt spent, and goes on under it (raised_during). The
dollar caps stay."""
from __future__ import annotations

import json
import time

from . import urgent
from .budget import estimate_cost, task_default_usd

KIND = "task_budget_topup"
SETTING = "urgent_topup"   # budget.urgent_topup
FLOOR_SHARE = 0.5         # the share of a task's budget a run may need at most, so a small budget still runs (short_floor)
SPENT_LEFT = 0.05          # a task with this much or less left has spent its budget (_start_hold)


def enabled(cfg: dict) -> bool:
    return (cfg.get("budget") or {}).get(SETTING, True) is not False


def eligible(task: dict | None, db=None, _seen: frozenset = frozenset()) -> bool:
    """Urgent, or created for a user's order (origin 'user', or it answers a chat); with `db`, also an
    owner of an open obligation, or a review hop of a task that is eligible."""
    if not task:
        return False
    if urgent.is_urgent(task) or task.get("origin") == "user" or bool(task.get("reply_chat")):
        return True
    if db is None or task["id"] in _seen:
        return False
    from . import chainprio, obligations
    if obligations.owned_open(db, task["id"]):
        return True
    return chainprio.is_hop(task) and any(eligible(db.task(i), db, _seen | {task["id"]})
                                          for i in chainprio.covered(task))


RAISE_KIND = "task_budget_raise"
RAISE_STATES = ("blocked", "queued", "running")   # no task has status waiting (coordinator.NO_WAITING_STATUS)
HOLD_REASON = "task budget exhausted"   # a task blocked on its spent budget (Daemon._dispatch)


def raise_refusal(task: dict, usd) -> str:
    """Why a task_update `budget_usd` of `usd` is refused on `task`, or "" when it may raise it."""
    if task["status"] not in RAISE_STATES:
        return f"its budget is raised only while it is blocked, queued (waiting) or running, not {task['status']}"
    try:
        usd = float(usd)
    except (TypeError, ValueError):
        return "`budget_usd` must be a number"
    before = float(task.get("budget_usd") or 0)
    if usd <= before:
        return f"`budget_usd` only raises a budget: ${usd:.2f} is not above its ${before:.2f}"
    return ""


def record_raise(db, task: dict, after: float) -> None:
    """One handled RAISE_KIND event for a budget raised from task's budget_usd to `after`."""
    before = float(task.get("budget_usd") or 0)
    text = (f"#{task['id']} {task['title'][:100]}: budget raised from ${before:.2f} to ${after:.2f} by the coordinator; "
            f"the dollar caps still apply")
    db.x("INSERT INTO events(ts,source,kind,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?)",
         (time.time(), "coordinator", RAISE_KIND, "low", text,
          json.dumps({"before": before, "after": after}), "handled", task["id"]))


def reach_run(db, runs_dir, task_id: int, usd: float) -> list[int]:
    """Give each running run of the task its raised limit (runner.LIVE_BUDGET in its directory, which its
    budget check rereads). Returns the run ids reached."""
    from .project import durable_write
    from .runner import LIVE_BUDGET, running_dirs
    for _, run_dir in (found := running_dirs(db, runs_dir, task_id)):
        durable_write(run_dir / LIVE_BUDGET, f"{float(usd):.2f}\n")
    return [i for i, _ in found]


def raised_during(db, task: dict, run: dict) -> bool:
    """Whether the coordinator raised the task's budget after `run` started, above what it had then."""
    return bool(run.get("started")) and bool(db.q(
        "SELECT 1 FROM events WHERE kind=? AND task=? AND ts>=? LIMIT 1",
        (RAISE_KIND, task["id"], float(run["started"]))))


def spent(task: dict) -> bool:
    return bool(task.get("budget_usd")) and \
        float(task["budget_usd"] or 0) - float(task.get("spent_usd") or 0) <= SPENT_LEFT


def short_floor(cfg: dict, task: dict, db=None) -> float:
    """The dollars a started run needs, when this task has spent before and has less left (else 0):
    budget.min_run_usd (0: off), at most FLOOR_SHARE of the task's budget so a small budget still runs. A run
    that starts near its budget ends mid-work and is paid for again. Urgent and ordered tasks (eligible)
    keep their own rules: topped up once spent, never held by this floor."""
    floor = float((cfg.get("budget") or {}).get("min_run_usd") or 0)
    budget, used = float(task.get("budget_usd") or 0), float(task.get("spent_usd") or 0)
    if floor <= 0 or not budget or used <= 0 or eligible(task, db):
        return 0.0
    floor = min(floor, budget * FLOOR_SHARE)
    return floor if budget - used < floor else 0.0


def events(db, tid: int) -> list[dict]:
    """The task's top-ups, oldest first, each with its data decoded."""
    out = []
    for r in db.q("SELECT id, ts, text, data FROM events WHERE kind=? AND task=? ORDER BY id", (KIND, tid)):
        try:
            data = json.loads(r["data"] or "{}")
        except ValueError:
            data = {}
        out.append({**r, "data": data if isinstance(data, dict) else {}})
    return out


def count(db, tid: int) -> int:
    return int(db.q("SELECT COUNT(*) n FROM events WHERE kind=? AND task=?", (KIND, tid))[0]["n"] or 0)


def first_call(db, tid: int, role: str = "worker") -> tuple[dict | None, int, int]:
    """The task's last `role` run that recorded its first model call: (its row, that call's prompt
    tokens, the cached part of them); (None, 0, 0) when none did."""
    row = db.one("SELECT provider, model, note FROM runs WHERE task=? AND role=? "
                 "AND note LIKE '%first_context%' ORDER BY id DESC LIMIT 1", (tid, role))
    try:
        tel = json.loads((row or {}).get("note") or "{}").get("cache_telemetry") or {}
        first, read = int(tel.get("first_context") or 0), int(tel.get("first_cache_read") or 0)
    except (ValueError, TypeError, AttributeError):
        return None, 0, 0
    return (row, first, read) if first > 0 else (None, 0, 0)


def first_call_usd(db, cfg: dict, tid: int) -> float:
    """What the first model call of the task's last worker run that recorded one cost, priced at the
    project's own rate from its cache telemetry (budget.estimate_cost); 0.0 when none did."""
    row, first, read = first_call(db, tid)
    if not row:
        return 0.0
    read = min(max(read, 0), first)
    return round(estimate_cost(db, cfg, row["provider"] or "", row["model"] or "",
                               {"cache_read": read, "cache_write": first - read}), 2)


def top_up(db, cfg: dict, task: dict, head: str = "", now: float | None = None) -> dict:
    """Raise task's budget by its tier's default plus its last run's first-call cost (first_call_usd);
    record it (one event, one low notice). Returns the task with its new budget_usd."""
    now = time.time() if now is None else now
    step = float(task_default_usd(cfg, task.get("tier") or "standard")) + first_call_usd(db, cfg, task["id"])
    before = float(task.get("budget_usd") or 0)
    after = round(max(before, float(task.get("spent_usd") or 0)) + step, 2)
    n = count(db, task["id"]) + 1
    db.update_task(task["id"], budget_usd=after)
    why = urgent.why(task) or "ordered by the user"
    text = (f"#{task['id']} {task['title'][:100]} ({why}) spent its ${before:.2f} budget: raised to ${after:.2f} "
            f"(top-up {n}, +${step:.2f}); the dollar caps still apply")
    db.x("INSERT INTO events(ts,source,kind,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?)",
         (now, "daemon", KIND, "low", text,
          json.dumps({"before": before, "after": after, "step": step, "head": head, "n": n}), "handled", task["id"]))
    db.post("out", f"tt-project: budget top-up: {text}", chat=None, kind="info", severity="low")
    return {**task, "budget_usd": after}


STOP_KEY = "budget_stop"   # in a run's note: it ended on its budget (turnsize.over_budget)


def mark_stop(db, run: dict) -> None:
    """Record on the run that its budget stopped it, whichever way (the runner's check: status 'budget';
    the agent's own cap: a failed run with error_max_budget_usd), so runaway reads one cause."""
    if not run.get("id"):
        return
    row = db.one("SELECT note FROM runs WHERE id=?", (run["id"],))
    try:
        note = json.loads((row or {}).get("note") or "{}")
    except ValueError:
        note = {}
    if not isinstance(note, dict):
        note = {}
    db.x("UPDATE runs SET note=? WHERE id=?", (json.dumps({**note, STOP_KEY: True}), run["id"]))


def stopped_on_budget(row: dict) -> bool:
    if row.get("status") == "budget":
        return True
    try:
        note = json.loads(row.get("note") or "{}")
    except ValueError:
        return False
    return isinstance(note, dict) and note.get(STOP_KEY) is True


def runaway(db, task: dict, run: dict, head: str, handed_off: bool) -> str:
    """Evidence when `run`, which just stopped on its budget, repeats the run before the last top-up:
    that top-up came after a worker run stopped by its budget, `run` started after it, handed off
    nothing and the branch head is unchanged since. "" otherwise."""
    if handed_off or not run.get("id"):
        return ""
    ups = events(db, task["id"])
    if not ups:
        return ""
    last = ups[-1]
    prev = db.q("SELECT id, status, started, note FROM runs WHERE task=? AND role='worker' AND id<? "
                "ORDER BY id DESC LIMIT 1", (task["id"], run["id"]))
    if not prev or not stopped_on_budget(prev[0]) or float(prev[0]["started"] or 0) > last["ts"] \
            or float(run.get("started") or 0) < last["ts"]:
        return ""
    if (last["data"].get("head") or "") != (head or ""):
        return ""
    return (f"runaway guard: runs {prev[0]['id']} and {run['id']} both stopped on their budget with no "
            f"hand-off and no new commit (head {(head or 'none')[:12]}) across top-up {last['data'].get('n')} "
            f"(${float(last['data'].get('before') or 0):.2f} -> ${float(last['data'].get('after') or 0):.2f}); "
            f"not topped up again")


def digest_lines(db, since: float) -> list[str]:
    """Top-ups since the last coordinator turn, one line each."""
    return [f"- {r['text']}" for r in db.q("SELECT text FROM events WHERE kind=? AND ts>? ORDER BY id LIMIT 20",
                                            (KIND, since))]


def counts(db) -> dict[int, dict]:
    """Per task with top-ups: {"n": how many, "usd": dollars added}, one query."""
    out: dict[int, dict] = {}
    for r in db.q("SELECT task, data FROM events WHERE kind=? AND task IS NOT NULL", (KIND,)):
        try:
            step = float((json.loads(r["data"] or "{}") or {}).get("step") or 0)
        except (ValueError, TypeError, AttributeError):
            step = 0.0
        c = out.setdefault(int(r["task"]), {"n": 0, "usd": 0.0})
        c["n"] += 1
        c["usd"] = round(c["usd"] + step, 2)
    return out


def words(c: dict | None) -> str:
    """'budget topped up 2x (+$16.00)', or "" for none."""
    return f"budget topped up {c['n']}x (+${c['usd']:.2f})" if c and c.get("n") else ""
