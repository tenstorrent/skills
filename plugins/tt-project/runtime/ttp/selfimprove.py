# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The coordinator's self-improvement loop (each project improves its own rules itself;
only general fixes go upstream to tt-project). Model-free throughout:

- wake(): the per-wake record, kept on the coordinator run's row (runs.note "wake"): cost, tool calls,
  rejected actions, claims failed (a status or task claim that did not hold since the last wake: a sentence
  of the coordinator's own reply or notify checked false at send, claimcheck.KIND's events, and each
  obligations.CLAIM_KIND event, once: one for a message already judged false at send is not counted again),
  announced not started (work a reply announced that the
  daemon found not started: unstarted.announced's events since the last wake), orders late (open
  obligations past a deadline) and the minutes from order to first start (tasks a chat asked for whose
  first run started since the last wake, the median, each counted from when it could start, less any pause or lend of its resources: _wait). The daily review reads them (`ttp selfchange`).
- classify(): a fix is general when it needs a plugin file (runtime, template, skill) or the miss would
  recur in a fresh project from the template (the coordinator's `fresh_project`); all else is local.
- guard(): a local change stays in its scope (LOCAL_KINDS) and never names Restrictions, a cap, a budget,
  a gate, required checks, a review or the ask gate; a config one names a key chat may set. The undo is
  the change's own inverse (UNDO_FORM): config `ttp config <project> <key> <value>` of the same key,
  memory `ttp memory --forget <name>` of the entry it adds; a charter note or schedule names in words
  the charter_update or schedule_set that restores it (no CLI edits either). One sent with no undo gets its
  kind's own inverse where the kind alone gives it (_own_undo, then guarded as if sent).
- add() (the `self_change` action): a general fix is filed upstream with its evidence; a local one is
  recorded in kv KEY as {miss evidence, metric, baseline, check_at, undo}. The change itself is made by
  its own action or task in the same batch, under that action's gates.
- review(): at check_at the change is measured over the wakes since it was made, against its baseline
  (the mean over the same span before). It is kept when the metric (lower is better) dropped, else
  reverted, never by running its undo as a command: a config or memory change by the coordinator's own
  config_set or memory_forget action (coordinator.apply, so their gates apply again), a charter note or
  schedule by an observation asking the coordinator to send its charter_update or schedule_set, a
  prompt, script or code change by a harness task (its review and required checks apply). A revert that
  fails stays open (retried at the next review) and is raised to the coordinator once. Kept or reverted,
  it is a Tried ledger entry (tried.entries). A kept one marked `generic`, or whose miss class another project on this machine
  recorded too (MISSES), goes upstream with its numbers.
- A prompt, script or code change bound to the task that makes it (TASK_UNDO; `id`, or the batch's one
  harness or code task_add) is measured or reverted only with its applied-change receipt, written once
  and never changed: {commit, undo, at} once that task ends done with its commit merged (harness) or
  landed (code). Until then it is pending: neither measured nor reverted. A task that ends with no
  source change (a no-op, a diagnosis only, failed or cancelled), or none landed PENDING_DAYS after it
  ended, settles it "not_applied": no cost-effect claim, no Tried entry, no revert task. It is measured
  over the same span from its receipt on, against the baseline taken when it was recorded."""
from __future__ import annotations

import json
import re
import shlex
import statistics
import time

from .unstarted import ANNOUNCED_KIND
from .util import task_labels

KEY = "self_changes"               # kv: {"next": n, "items": [record, ...]}
LAST_WAKE_KEY = "self_wake_last"   # kv: when the last wake record was taken
METRICS = ("cost_usd", "tool_calls", "rejected", "claims_failed", "announced_not_started", "orders_late",
           "order_to_start_min")
LOCAL_KINDS = ("prompt", "memory", "charter_note", "schedule", "config", "script", "code")
ACTION_UNDO = ("memory", "config")             # reverted here by the coordinator's own gated action
COORD_UNDO = ("charter_note", "schedule")      # the coordinator reverts it (no CLI edits either)
UNDO_FORM = {"config": "ttp config <project> <key> <value>", "memory": "ttp memory --forget <name>"}
TASK_UNDO = ("prompt", "script", "code")       # made and reverted by a harness or code task
TASK_KINDS = ("harness", "code")               # the task kinds that make a TASK_UNDO change
PENDING_DAYS = 14                              # a done task's change still unlanded this long: not applied
REVERT_KIND = "observation"                    # a revert for the coordinator: rides with its next turn
MEMORY_SLACK_S = 3600                          # a memory entry created this long before the record is its own
MIN_CHECK_S = 12 * 3600
DEFAULT_CHECK = "3d"
MISSES = "selfmisses.jsonl"        # in project.HOME_DIR: {ts, project, cls}, one line per recorded miss
MISS_DAYS = 30
KEEP = 200                         # records kept
_PLUGIN_FILE = re.compile(r"(^|/)(plugins/tt-project/|runtime/ttp/|template/|skills/tt-project)")
_GUARDED = re.compile(r"restriction|budget|spend|usd|(^|[^a-z])caps?([^a-z]|$)|_cap|limit|max_|required|"
                      r"checks?([^a-z]|$)|gate|review|(^|[^a-z])ask|askauto|session|delivery|push", re.I)
_SHELL = re.compile(r"[;&|`$<>(){}\\\n]")
_CLASS = re.compile(r"[^a-z0-9_:.-]+")


def classify(files, fresh_project: bool = False) -> tuple[str, str]:
    """("general" | "local", why). General only when a file the fix needs is a plugin file, or the miss
    would recur in a fresh project from the template."""
    plugin = [str(f) for f in files or () if _PLUGIN_FILE.search(str(f).replace("\\", "/"))]
    if plugin:
        return "general", f"it needs plugin file {plugin[0]}"
    if fresh_project:
        return "general", "the miss would recur in a fresh project from the template"
    return "local", "no plugin file and specific to this project"


def inverse(kind: str, target: str, undo: str, project: str = "") -> dict | None:
    """The coordinator action an ACTION_UNDO undo stands for (UNDO_FORM, of this change's own target);
    ValueError for any other command. None for the other kinds, which never run their undo."""
    if kind not in ACTION_UNDO:
        return None
    try:
        argv = shlex.split(undo) if not _SHELL.search(undo) else []
    except ValueError:
        argv = []
    if kind == "config" and len(argv) == 5 and argv[:2] == ["ttp", "config"] and argv[2] == project \
            and argv[3] == target:
        return {"type": "config_set", "key": target, "value": argv[4]}
    if kind == "memory" and argv == ["ttp", "memory", "--forget", target]:
        return {"type": "memory_forget", "name": target}
    raise ValueError(f"its undo must be `{UNDO_FORM[kind]}` of this change's own {'key' if kind == 'config' else 'entry'}"
                     f" ({target!r}{', project ' + repr(project) if kind == 'config' else ''}), one command, no shell")


def guard(kind: str, target: str, undo: str, settable=None, project: str = "") -> None:
    """ValueError when a local self-change leaves its scope (module doc)."""
    if kind not in LOCAL_KINDS:
        raise ValueError(f"kind {kind!r} is not a local self-change scope ({', '.join(LOCAL_KINDS)})")
    undo = str(undo or "").strip()
    named = " ".join(a for a in undo.split() if a != project) if project else undo   # a project's own name
    for what, text in (("target", target), ("undo", named)):
        if m := _GUARDED.search(text or ""):
            raise ValueError(f"its {what} names {m.group(0).strip(' ._-')!r}: a self-change never touches "
                             "Restrictions, caps, budgets, gates, required checks, reviews or the ask gate")
    if not undo:
        raise ValueError("it needs an undo (`command`) that restores the state before it")
    if kind in COORD_UNDO and re.match(r"(ttp|git|sh|bash)\b", undo):
        raise ValueError(f"a {kind} change has no undo command: name in words the "
                         f"{'charter_update' if kind == 'charter_note' else 'schedule_set'} that restores it")
    act = inverse(kind, target, undo, project)
    if kind == "config":
        if settable is None:
            raise ValueError("a config self-change needs the settable-key check")
        settable(target)(act["value"])   # raises when chat may not set the key or that value


def _since_last(db, started: float) -> float:
    return float(db.kv(LAST_WAKE_KEY, 0) or 0) or float(started or 0)


def _wait(r, holds: dict) -> float:
    """Seconds a task waited to start: from _ready to its first run, less the time a pause or lend held one of
    its resources (throughput.pause_holds)."""
    from . import throughput
    first, ready = float(r["first"]), _ready(r)
    res = {lb.split(":", 1)[1] for lb in task_labels(r["labels"]) if ":" in lb
           and lb.split(":", 1)[0] in ("resource", "exclusive")}
    return first - ready - throughput._covered([h for x in res for h in holds.get(x, ())], ready, first)


def _ready(r) -> float:
    """When a task could first start: what the daemon's ready check recorded on its first run (its note's
    ready_wait "since", throughput._ready_since: after start_after, start_when, a released hold or a
    requeue). Runs without that record: its creation, or the end of a deferral it was given on purpose
    (its start_after, kept in not_before, or its start_when probe passing) before that run."""
    from . import throughput
    first = float(r["first"])
    since = throughput._ready_since({"note": r["first_note"]})
    if since is not None and since <= first:
        return since
    return max([float(r["created"])] + [float(v) for v in (r["not_before"], r["released"])
                                         if v is not None and float(v) <= first])


def _false_claims(db, prev: float, now: float) -> int:
    """The claims that did not hold in (prev, now]: the coordinator's own sentences checked false at send
    (claimcheck.KIND for its reply or notify), and the claim obligations that failed (obligations.CLAIM_KIND)
    except those of a message already judged false at send, so one claim counts once."""
    from . import claimcheck, obligations
    rows = lambda kind: db.q(   # noqa: E731
        "SELECT fingerprint FROM events WHERE kind = ? AND source = 'daemon' AND ts > ? AND ts <= ?", (kind, prev, now))
    judged = [r["fingerprint"] for r in rows(claimcheck.KIND) if r["fingerprint"].startswith(f"{claimcheck.KIND}:your ")]
    sent = {re.search(r"#(\d+)", fp).group(1) for fp in judged}   # "your reply #3 ..."/"your notify #3"
    message = {o["id"]: str((o.get("promise") or {}).get("message")) for o in obligations.items(db)}
    return len(judged) + sum(message.get(r["fingerprint"].split(":")[1]) not in sent
                             for r in rows(obligations.CLAIM_KIND))


def wake(db, usage, actions, problems, started: float, now: float | None = None) -> dict:
    """The per-wake record (module doc), saved by the caller on the run's note."""
    from . import db as dbmod, obligations
    now = time.time() if now is None else now
    prev = _since_last(db, started)
    announced = int(db.one("SELECT COUNT(*) n FROM events WHERE kind = ? AND source = 'daemon' AND ts > ? AND ts <= ?",
                           (ANNOUNCED_KIND, prev, now))["n"])
    late = 0
    for o in obligations.items(db):
        if o.get("receipt") is None and o.get("dropped") is None:
            try:
                late += bool(obligations.overdue(o, now))
            except Exception:   # a malformed record counts as not late
                pass
    from . import throughput
    holds = throughput.pause_holds(db, 0.0, now)
    starts = [_wait(r, holds) / 60 for r in db.q(
        "SELECT t.created, t.not_before, t.labels, (SELECT MIN(started) FROM runs WHERE task = t.id) first, "
        "(SELECT note FROM runs WHERE task = t.id ORDER BY started LIMIT 1) first_note, "
        "(SELECT MAX(e.ts) FROM events e WHERE e.task = t.id AND e.kind = ? AND "
        "e.ts <= (SELECT MIN(started) FROM runs WHERE task = t.id)) released FROM tasks t "
        "WHERE COALESCE(t.reply_chat, '') != '' AND t.id IN "
        "(SELECT task FROM runs WHERE started > ? AND started <= ? AND task IS NOT NULL)",
        (dbmod.START_PASSED, prev, now))
        if r["first"] is not None and float(r["first"]) > prev]
    db.set_kv(LAST_WAKE_KEY, now)
    return {"cost_usd": round(float(getattr(usage, "cost_usd", 0) or 0), 4),
            "tool_calls": int((getattr(usage, "extra", None) or {}).get("tool_calls") or 0),
            "rejected": len(problems or []), "claims_failed": _false_claims(db, prev, now),
            "announced_not_started": announced, "orders_late": late,
            "order_to_start_min": round(statistics.median(starts), 1) if starts else None,
            "starts": len(starts)}


def wakes(db, since: float, until: float) -> list[dict]:
    """The wake records of coordinator runs that ended in (since, until]."""
    out = []
    for r in db.q("SELECT note, ended FROM runs WHERE role = 'coordinator' AND ended > ? AND ended <= ? "
                  "AND note LIKE '%\"wake\"%' ORDER BY ended", (since, until)):
        try:
            w = json.loads(r["note"]).get("wake")
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(w, dict):
            if "announced_not_started" not in w:   # before the split, claims_failed counted announced work
                w = {**w, "announced_not_started": w.get("claims_failed"), "claims_failed": None}
            out.append({**w, "ended": float(r["ended"])})
    return out


def mean(recs: list[dict], metric: str) -> float | None:
    vals = [float(w[metric]) for w in recs if isinstance(w.get(metric), (int, float))]
    return round(sum(vals) / len(vals), 4) if vals else None


def _load(db) -> dict:
    st = db.kv(KEY) or {}
    # a change recorded before the split named claims_failed for announced work that did not start
    old = lambda i: i.get("metric") == "claims_failed" and not i.get("split")   # noqa: E731
    return {"next": int(st.get("next") or 1),
            "items": [{**i, "metric": "announced_not_started", "split": True} if old(i) else i for i in st.get("items") or []]}


def items(db) -> list[dict]:
    return _load(db)["items"]


def _miss_path():
    from . import project
    return project.HOME_DIR / MISSES


def _note_miss(name: str, cls: str, now: float) -> None:
    from . import project
    path = _miss_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # every project of this user appends here: one O_APPEND write per line keeps lines whole
    project.durable_append(path, json.dumps({"ts": now, "project": name, "cls": cls}, sort_keys=True) + "\n")


def projects_with(cls: str, now: float | None = None) -> set[str]:
    """The projects on this machine that recorded a miss of class `cls` in the last MISS_DAYS."""
    now = time.time() if now is None else now
    try:
        raw = _miss_path().read_text()
    except OSError:
        return set()
    out = set()
    for ln in raw.splitlines():
        try:
            m = json.loads(ln)
        except ValueError:
            continue
        if isinstance(m, dict) and m.get("cls") == cls and float(m.get("ts") or 0) >= now - MISS_DAYS * 86400:
            out.add(str(m.get("project")))
    return out


def _upstream(name: str, title: str, spec: str) -> int:
    from . import upstream
    return upstream.append(name, None, [{"title": f"upstream: coordinator self-improvement: {title}"[:200],
                                         "spec": spec}])


def add(p, a: dict, check_at: float | None, settable=None, now: float | None = None,
        task: int | None = None, config: dict | None = None) -> str:
    """The `self_change` action: file a general fix upstream, or record a local one (module doc). `task`:
    the task making a TASK_UNDO change, which gates its measurement on that task's receipt; `config`: the
    project's config before the batch, so a filled config undo never restores the batch's own new value."""
    now = time.time() if now is None else now
    kind, target = str(a.get("kind") or "").strip(), str(a.get("name") or "").strip()
    change, miss = " ".join(str(a.get("text") or "").split()), " ".join(str(a.get("evidence") or "").split())
    cls = _CLASS.sub("-", str(a.get("key") or "").strip().lower()).strip("-")[:80]
    metric, undo, files = str(a.get("metric") or ""), str(a.get("command") or "").strip(), a.get("files") or []
    if not change or not miss or not cls:
        raise ValueError("a self_change needs `text` (the change), `evidence` (the miss) and `key` (its miss class)")
    if metric not in METRICS:
        raise ValueError(f"metric {metric!r}: give one of {', '.join(METRICS)}")
    scope, why = classify(files, bool(a.get("fresh_project")))
    if scope == "general":
        n = _upstream(p.name, change[:100], f"Miss ({cls}, metric {metric}): {miss}\nProposed fix: {change}\n"
                      f"Files: {', '.join(map(str, files)) or 'none named'}\nGeneral because {why}.")
        return f"self_change {cls}: general ({why}): filed upstream ({'new note' if n else 'already filed'}), " \
               "not recorded as a local change"
    filled = "" if undo else _own_undo(p, kind, target, task, config)
    if filled:
        undo, filled = filled, f"; undo filled in as its kind's own inverse: {filled}"
    guard(kind, target, undo, settable, p.name)
    if check_at is None or check_at - now < MIN_CHECK_S:
        raise ValueError(f"start_after (when to measure it) must be at least {MIN_CHECK_S // 3600} h out")
    if task is not None and kind in TASK_UNDO:
        row = p.db.task(int(task))
        if not row or row.get("kind") not in TASK_KINDS:
            raise ValueError(f"id #{task}: give the {' or '.join(TASK_KINDS)} task that makes this change")
    else:
        task = None
    before = wakes(p.db, now - (check_at - now), now)
    rec = {"ts": now, "kind": kind, "target": target, "change": change[:300], "miss": miss[:600], "cls": cls,
           "metric": metric, "split": True, "baseline": mean(before, metric), "n_before": len(before), "check_at": check_at,
           "undo": undo[:500], "files": [str(f) for f in files][:10], "generic": bool(a.get("generic")),
           "status": "open", **({"task": int(task)} if task is not None else {})}
    with p.db.tx():
        st = _load(p.db)
        rec["id"] = f"s{st['next']}"
        st["next"] += 1
        st["items"] = (st["items"] + [rec])[-KEEP:]
        p.db.set_kv(KEY, st)
    try:
        _note_miss(p.name, cls, now)
    except OSError:   # the cross-project count only; the record stands
        pass
    return f"self-change {rec['id']} recorded: {metric} baseline {rec['baseline']} over {len(before)} wakes" + \
        (f"; measured once task #{task} lands its commit" if task is not None else "") + filled


def _own_undo(p, kind: str, target: str, task: int | None, config: dict | None = None) -> str:
    """The undo a self-change sent without one has by its kind alone, '' when none: a memory entry's
    forget (UNDO_FORM), a config key's scalar value before the batch (`config`, else current) set back (UNDO_FORM; an unset key has no
    value to restore), a bound task's change reverted from its applied-change receipt (TASK_UNDO).
    guard() then judges it as if sent."""
    if kind == "memory" and target:
        return f"ttp memory --forget {target}"
    if kind == "config" and target:
        val = p.config() if config is None else config
        for part in target.split("."):
            val = val.get(part) if isinstance(val, dict) else None
        if isinstance(val, (str, int, float)) and not isinstance(val, bool) and str(val).strip():
            return shlex.join(["ttp", "config", p.name, target, str(val)])
        return ""
    if kind in TASK_UNDO and task is not None:
        return f"revert the commit task #{int(task)} lands (its applied-change receipt names it)"
    return ""


def _commit(p, task: dict) -> tuple[str, bool]:
    """(the commit task `task` applied, still pending): a harness task's handed-off commit once merged
    in the harness checkout, a code task's landed commit; ("", True) while it may still land."""
    if task["kind"] == "harness":
        from . import harnesstree
        sha = harnesstree.merged_commit(p, task)
        return sha, not sha and harnesstree.unmerged(p, task["id"]) != 0
    from . import landed
    shas, _ = landed.recorded(p.db, task["id"])
    if shas:
        return shas[-1], False
    return "", bool(landed.task_shas(p, task["id"])[0])   # done with commits on its branch: not landed yet


def _receipt(p, rec: dict, now: float) -> tuple[str, dict]:
    """A bound change's state (module doc): ("applied", receipt), ("pending", {}) or ("not_applied",
    {"why"}). A receipt already written is returned as it is."""
    if rec.get("applied"):
        return "applied", rec["applied"]
    task = p.db.task(int(rec["task"]))
    if not task:
        return "not_applied", {"why": f"its task #{rec['task']} is gone"}
    if task["status"] in ("failed", "cancelled"):
        return "not_applied", {"why": f"its task #{task['id']} {task['status']} with no change applied"}
    if task["status"] != "done":
        return "pending", {}
    sha, pending = _commit(p, task)
    if sha:
        return "applied", {"commit": sha, "undo": rec["undo"], "at": now, "task": task["id"]}
    if pending and now - float(task.get("updated") or now) < PENDING_DAYS * 86400:
        return "pending", {}
    return "not_applied", {"why": f"its task #{task['id']} ended with no source change" +
                           (f" landed in {PENDING_DAYS} days" if pending else "")}


def _ask_coordinator(p, rec: dict, text: str, now: float) -> int | None:
    """Raise one observation per change for the coordinator (REVERT_KIND); its id, None when raised before."""
    fp = f"self_change_revert:{rec['id']}"
    if p.db.one("SELECT 1 FROM events WHERE fingerprint = ?", (fp,)):
        return None
    return p.db.x("INSERT INTO events(ts, source, kind, fingerprint, severity, text, status) "
                  "VALUES(?, 'daemon', ?, ?, 'normal', ?, 'queued')", (now, REVERT_KIND, fp, text[:4000]))


def _revert(p, rec: dict, now: float) -> tuple[str, str]:
    """Undo a change that did not help (module doc): ("reverted" | "revert_failed", how). No db transaction
    is open."""
    from . import coordinator
    why = f"self-change {rec['id']} reverted: it did not lower {rec['metric']}"
    if rec["kind"] in ACTION_UNDO:
        try:
            act = inverse(rec["kind"], rec["target"], rec["undo"], p.name)
            if act["type"] == "config_set":
                coordinator.settable(act["key"])(act["value"])   # still settable, and to that value
            else:
                live = next((e for e in p._memory_entries() if e["name"] == act["name"]), None)
                if live is None:
                    return "reverted", "its memory entry is already gone"
                from .project import _stamp_ts
                if _stamp_ts(live["created"]) < float(rec["ts"]) - MEMORY_SLACK_S:
                    raise ValueError(f"memory entry {act['name']!r} is older than the change, not one it added")
                act["why"] = why
            problems = coordinator.apply(p, [act])
        except Exception as e:   # noqa: BLE001 - any refusal leaves the change open, raised to the coordinator
            problems = [f"{type(e).__name__}: {e}"]
        if problems:
            return "revert_failed", " ".join(" ".join(problems).split())[:300]
        return "reverted", f"{act['type']} applied"
    if rec["kind"] in COORD_UNDO:
        ev = _ask_coordinator(p, rec, f"Revert self-change {rec['id']} ({rec['kind']} {rec['target']}): it did not "
                              f"lower {rec['metric']} ({rec.get('baseline')} before). Send the "
                              f"{'charter_update' if rec['kind'] == 'charter_note' else 'schedule_set'} that "
                              f"restores it: {rec['undo']}\nThe change was: {rec['change']}", now)
        return "reverted", f"asked the coordinator to revert it (event #{ev})"
    applied = rec.get("applied") or {}
    tid = p.db.add_task(f"revert self-change {rec['id']}: {rec['change'][:80]}",
                        f"Revert self-change {rec['id']} ({rec['kind']} {rec['target']}): it did not lower "
                        f"{rec['metric']}. Undo: {rec['undo']}\nThe change was: {rec['change']}" +
                        (f"\nApplied as commit {applied['commit']} by task #{applied['task']}." if applied else ""),
                        kind="harness", origin="daemon", priority=2)
    return "reverted", f"revert task #{tid}"


def review(p, now: float | None = None) -> list[str]:
    """Measure each self-change due by now; keep it or revert it (module doc). One line per change."""
    now = time.time() if now is None else now
    out = []
    for rec in [r for r in items(p.db) if r.get("status") == "open"]:
        start, end = float(rec["ts"]), float(rec["check_at"])
        if rec.get("task") is not None:   # measured or reverted only with its receipt (module doc)
            state, got = _receipt(p, rec, now)
            if state == "pending":
                continue
            if state == "not_applied":
                _update(p, rec["id"], {"status": "not_applied", "measured": now, "why": got["why"]})
                out.append(f"{rec['id']}: not applied ({got['why']}): not measured, nothing to revert")
                continue
            if not rec.get("applied"):
                _update(p, rec["id"], {"applied": got})
            start = max(start, float(got["at"]))
            end = max(end, start + float(rec["check_at"]) - float(rec["ts"]))
        if end > now:
            continue
        after = wakes(p.db, start, end)
        val, base = mean(after, rec["metric"]), rec.get("baseline")
        helped = val is not None and base is not None and val < base
        upd = {"measured": now, "after": val, "n_after": len(after)}
        if helped:
            upd["status"], how = "kept", "kept"
            others = projects_with(rec["cls"], now) - {p.name}
            if rec.get("generic") or others:
                n = _upstream(p.name, rec["change"][:100],
                              f"A local fix that helped ({rec['metric']} {base} -> {val} over {len(after)} wakes"
                              f"{'; same miss class in ' + str(len(others)) + ' other project(s)' if others else ''}). "
                              f"Miss ({rec['cls']}): {rec['miss']}\nFix ({rec['kind']}): {rec['change']}")
                upd["upstream"] = bool(n)
                how += ", filed upstream" if n else ", already upstream"
        else:
            upd["status"], how = _revert(p, rec, now)
            if upd["status"] == "revert_failed":   # unresolved: open again, retried at the next review
                upd.update(status="open", revert_error=how, revert_tries=int(rec.get("revert_tries") or 0) + 1)
                _ask_coordinator(p, rec, f"Self-change {rec['id']} ({rec['kind']} {rec['target']}) did not lower "
                                 f"{rec['metric']}, and its revert failed: {how}. Revert it with its own action "
                                 f"(undo: {rec['undo']}); the daily review retries it meanwhile.", now)
                how = f"revert failed, still open: {how}"
        _update(p, rec["id"], upd)
        out.append(f"{rec['id']} {rec['metric']} {base} -> {val} ({len(after)} wakes): {how}")
    return out


def _update(p, rid: str, upd: dict) -> None:
    """Update record `rid` by id (it may have moved meanwhile); a written receipt is never replaced."""
    with p.db.tx():
        st = _load(p.db)
        for r in st["items"]:
            if r.get("id") == rid:
                r.update({k: v for k, v in upd.items() if not (k == "applied" and r.get("applied"))})
        p.db.set_kv(KEY, st)


def tried_entries(db, since: float, where=None) -> list[dict]:
    """Measured self-changes as Tried ledger entries (tried.entries): kept, or rejected when reverted."""
    from . import timefmt
    from .tried import subject_key
    out = []
    for r in items(db):
        if r.get("status") in ("kept", "reverted") and float(r.get("measured") or 0) >= since:
            ts = float(r["measured"])
            out.append({"id": r["id"], "what": f"self-change {r['id']}", "status": "", "ts": ts,
                        "date": timefmt.long(ts, where), "title": r["change"][:200], "spec": r["miss"],
                        "key": subject_key(r["change"]),
                        "outcome": "kept" if r["status"] == "kept" else "rejected",
                        "result": f"{r['metric']} {r.get('baseline')} -> {r.get('after')}"})
    return out


def summary(db, now: float | None = None, days: float = 1.0, where=None) -> list[str]:
    """The daily review's view: mean per metric over the last `days` against the `days` before, and the
    open self-changes (times in the zone of `where`, the project: timefmt)."""
    from . import timefmt
    now = time.time() if now is None else now
    cur, prev = wakes(db, now - days * 86400, now), wakes(db, now - 2 * days * 86400, now - days * 86400)
    out = [f"wakes: {len(cur)} (before: {len(prev)})"]
    out += [f"{m}: {mean(cur, m)} (before: {mean(prev, m)})" for m in METRICS]
    out += [f"open {r['id']}: {r['change'][:80]} | {r['metric']} baseline {r.get('baseline')}, measured "
            f"{timefmt.long(float(r['check_at']), where)}" + (f" (revert failed: {r['revert_error']})"
                                                               if r.get("revert_error") else "")
            for r in items(db) if r.get("status") == "open"]
    return out
