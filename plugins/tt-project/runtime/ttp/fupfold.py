# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Fold a done task's follow-ups into open tasks: fewer, bigger tasks.

A worker follow-up that names the same branch (its `pr_branch:` line), the same files (slash paths
in its spec, as settled.files_in reads them, overlap.same) or the same task lineage (chaincap.chain
root) as a queued task of its kind is folded into that task instead of being proposed as a new one:
appended to its spec. The first match wins in that order (branch, files, lineage), the newest task
among equals.

Targets: only queued tasks that can start now (no start_after or start_when, no unmet dependency): a
running task may already have written its hand-off and never read the fold, and a deferred one would
make the follow-up wait. Urgency must match (urgentfup.why): an urgent or obligation-owning source's
follow-up folds only into a target that is urgent or owns one of the same obligations, else urgentfup
queues it at once; a routine follow-up never folds into urgent or owed work.

Never folded: upstream notes, deferred follow-ups (start_after, start_when), post-landing steps,
`continue:` and `mechanical:` follow-ups (the chain hops and their caps own them), follow-ups of a
review or an approval, and any whose kind no open task shares. A follow-up is never dropped: one
that does not fold stays proposed, and each fold is logged, named in the task's hand-off event
('folded into #N') and its followup_proposed event, which is marked handled.
`chains.fold_followups` false turns this off (default on). Model-free, no git call.

A coordinator's task_add or task_update folds a follow-up too when its title or spec names it (named):
by its id ('follow-up 123'), or by its source task (#N) together with its whole title. mark() records
the fold on the follow-up's event (data folded_into), so it leaves the open list; held_by() refuses a
later task_add of a follow-up already folded into another task that is open or done within FOLDED_DAYS,
naming that task."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from . import chaincap, overlap, settled, upstream, urgent, urgentfup, worktree
from .db import TERMINAL_TASK_STATES, deferral, load_result

SETTING = "fold_followups"   # chains.fold_followups
MAX_OPEN = 200               # open tasks read per hand-off
SPEC_CHARS = 4000            # of a folded follow-up's spec carried into its target
FOLDED_DAYS = 14             # a follow-up folded into a task done this recently is still that task's work
QUOTE_MIN = 20               # a title shorter than this matches only as the whole new title
_INTO = re.compile(r"\(folded into #(\d+)")
_FUP_ID = re.compile(r"(?i)\bfollow-?up\s+(?:id\s+)?#?(\d+)\b")
_TASK_REF = re.compile(r"#(\d+)\b")


def enabled(cfg: dict) -> bool:
    return (cfg.get("chains") or {}).get(SETTING, True) not in (False, 0, "off", "false")


def eligible(fup: dict, task_id: int) -> bool:
    return not upstream.is_note(fup) and not fup.get("start_after") and not fup.get("start_when") \
        and not fup.get("continues") and not chaincap.CONT_TITLE.match(str(fup.get("title") or "")) \
        and not chaincap.post_landing(fup, task_id)


def _branches(t: dict) -> set[str]:
    out = {str(t["branch"])} if t.get("branch") else set()
    try:
        labels = json.loads(t.get("labels") or "[]")
    except (TypeError, ValueError):
        labels = []
    out |= {lb.split(":", 1)[1] for lb in labels if isinstance(lb, str) and lb.startswith("pr_branch:")}
    out |= {m.group("branch") for m in worktree.SPEC_PR_BRANCH.finditer(str(t.get("spec") or ""))}
    return {b for b in out if b}


AGGREGATORS = ("tests/test_tt_project_runtime.py", "tests/test_tt_project_plugin.py", "tests/test_plugin_catalogue.py")


def aggregator(path: str, root=None) -> bool:
    """A shared test aggregator: the named suite files, or a tests/test_<dir>.py whose tests/<dir>/ holds
    *_cases.py (every change to that area edits it, so it says nothing about a shared change)."""
    if path.endswith(AGGREGATORS):
        return True
    m = re.search(r"(^|/)(tests)/test_(\w+)\.py$", path)
    return bool(m and root and next((Path(root) / "tests" / m.group(3)).glob("*_cases.py"), None))


def _files(text: str, root=None) -> list[str]:
    return [f for f in settled.files_in(text) if "/" in f and not aggregator(f, root)]


def _root(db, tid: int) -> int:
    try:
        return int(chaincap.chain(db, tid)[0]["id"])
    except (IndexError, KeyError, TypeError, ValueError):
        return tid


def _owned(db, tid: int) -> set[str]:
    from . import obligations
    try:
        return set(obligations.owned_open(db, int(tid)))
    except Exception:
        return set()


def _targets(db, task: dict, rows: list[dict]) -> list[dict]:
    """The rows `task`'s follow-ups may fold into: queued, not deferred, dependencies met, same urgency."""
    rows = [t for t in rows if t["status"] == "queued" and not deferral(t)]
    try:
        unmet = db.unmet_dependencies(rows) if rows else {}
    except Exception:
        return []
    rows = [t for t in rows if not unmet.get(t["id"])]
    if not urgentfup.why(db, task):
        return [t for t in rows if not urgentfup.why(db, t)]
    mine = _owned(db, task["id"])
    return [t for t in rows if urgent.is_urgent(t) or (mine & _owned(db, t["id"]))]


def match(db, task: dict, fup: dict, open_rows: list[dict], repo=None) -> tuple[dict, str] | None:
    """(the open task `fup` folds into, why), or None."""
    kind = str(fup.get("kind") or task["kind"]).strip().lower()
    rows = _targets(db, task, [t for t in open_rows if t["kind"] == kind and t["id"] != task["id"]])
    if not rows:
        return None
    rows.sort(key=lambda t: -int(t["id"]))
    spec = str(fup.get("spec") or "")
    want = {m.group("branch") for m in worktree.SPEC_PR_BRANCH.finditer(spec)}
    if fup.get("pr_branch"):
        want.add(str(fup["pr_branch"]))
    for t in rows:
        if both := sorted(want & _branches(t)):
            return t, f"same branch {both[0]}"
    mine = _files(f"{fup.get('title') or ''}\n{spec}", repo)
    for t in rows if mine else []:
        theirs = _files(str(t.get("spec") or ""), repo)
        if hit := next((a for a in mine if any(overlap.same(a, b) for b in theirs)), None):
            return t, f"same file {hit}"
    root = _root(db, int(task["id"]))
    for t in rows:
        if _root(db, int(t["id"])) == root:
            return t, f"same lineage (#{root})"
    return None


def _text(task: dict, fup: dict, why: str) -> str:
    return (f"Folded follow-up from #{task['id']} ({why}): {str(fup.get('title') or '')[:200]}\n"
            f"{str(fup.get('spec') or '')[:SPEC_CHARS]}")


def fold(p, cfg: dict, task: dict, fups: list[dict], skip: set[int], log=None) -> dict:
    """Fold done `task`'s eligible follow-ups (not in `skip`) into open tasks: {id(follow-up): (target id,
    why)}. A write that fails leaves that follow-up proposed."""
    if not enabled(cfg) or task.get("kind") == "review":
        return {}
    want = [f for f in fups if id(f) not in skip and eligible(f, task["id"])]
    if not want:
        return {}
    db = p.db
    open_rows = [dict(r) for r in db.q("SELECT * FROM tasks WHERE status='queued' AND kind!='review' "
                                       f"ORDER BY id DESC LIMIT {MAX_OPEN}")]
    out: dict = {}
    for f in want:
        hit = match(db, task, f, open_rows, getattr(p, "root", None))
        if not hit:
            continue
        t, why = hit
        text = _text(task, f, why)
        try:
            cur = db.task(t["id"]) or t
            if cur["status"] != "queued":   # started since: its run may never read the fold
                continue
            db.update_task(t["id"], spec=f"{str(cur.get('spec') or '').rstrip()}\n\n{text}")
        except Exception as e:   # never dropped: it stays proposed
            if log:
                log(f"task {task['id']}: follow-up {str(f.get('title'))[:80]!r} not folded into #{t['id']}: {e}")
            continue
        out[id(f)] = (int(t["id"]), why)
        if log:
            log(f"task {task['id']}: follow-up {str(f.get('title'))[:80]!r} folded into #{t['id']} "
                f"({cur['status']}; {why})")
    return out


def named(db, title: str, spec: str, now: float | None = None) -> list[tuple[dict, str]]:
    """The follow-ups proposed in the last FOLDED_DAYS that a task titled `title` with `spec` takes up:
    [(its followup_proposed event, its title)]. One counts when the title or spec names its id, or names
    its source task (#N) and either is the follow-up's title or quotes it whole (QUOTE_MIN)."""
    from .unstarted import fup_title
    text = f"{title}\n{spec}"
    ids, srcs = {int(m) for m in _FUP_ID.findall(text)}, {int(m) for m in _TASK_REF.findall(text)}
    if not ids and not srcs:
        return []
    now = time.time() if now is None else now
    keys = sorted(ids | srcs)
    marks = ",".join("?" * len(keys))
    out, low = [], text.lower()
    for e in db.q(f"SELECT id, task, text, data FROM events WHERE kind='followup_proposed' AND ts>=? "
                  f"AND (id IN ({marks}) OR task IN ({marks})) ORDER BY id", (now - FOLDED_DAYS * 86400, *keys, *keys)):
        ft = fup_title(db, e)
        if e["id"] in ids or (ft and e["task"] in srcs and (ft.lower() == title.strip().lower()
                                                           or (len(ft) >= QUOTE_MIN and ft.lower() in low))):
            out.append((e, ft))
    return out


def owner(e: dict) -> int | None:
    """The task follow-up event `e` was folded into (mark's data, or the daemon's fold in its text), else None."""
    into = load_result(e.get("data")).get("folded_into")
    if into is not None:
        return int(into)
    m = _INTO.search(e.get("text") or "")
    return int(m.group(1)) if m else None


def held_by(db, title: str, spec: str, skip=(), now: float | None = None) -> tuple[dict, str, dict] | None:
    """(event, follow-up title, owner task) when a new task would repeat a follow-up already folded into
    another task, open or done within FOLDED_DAYS; `skip` holds the task ids it continues. A failed or
    cancelled owner did not do the work: the follow-up may be added again."""
    now = time.time() if now is None else now
    for e, ft in named(db, title, spec, now):
        into = owner(e)
        t = db.task(into) if into is not None and str(into) not in {str(s) for s in skip} else None
        if t and (t["status"] not in TERMINAL_TASK_STATES
                  or (t["status"] == "done" and float(t.get("updated") or t.get("created") or 0)
                      >= now - FOLDED_DAYS * 86400)):
            return e, ft, t
    return None


def mark(db, task_id: int, title: str, spec: str, now: float | None = None) -> list[int]:
    """Record that task `task_id` took up each follow-up its title or spec names (named) and no task owns
    yet, or whose owner failed or was cancelled: handled, data folded_into. Returns the follow-up ids marked."""
    out = []
    for e, _ in named(db, title, spec, now):
        data, into = load_result(e["data"]), owner(e)
        prev = db.task(into) if into is not None else None
        if (not prev or prev["status"] in ("failed", "cancelled")) and into != task_id \
                and "dropped" not in data and e["task"] != task_id:
            db.x("UPDATE events SET status='handled', data=? WHERE id=?",
                 (json.dumps({**data, "folded_into": task_id}), e["id"]))
            out.append(e["id"])
    return out
