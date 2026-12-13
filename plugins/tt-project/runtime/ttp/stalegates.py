"""Stale-gate sweep: no task or promise sits behind a gate that no longer truly blocks it.

Model-free, from the database and the machine list and ledger only (no probe runs), once a minute and
in the Course check. A gate is a start_after or start_when deferral, an unmet depends_on, a retry
probe or a resource the task is queued on. Each finding is fixed here when that is safe, else raised
once as a must-act item `stale_gate-<task>` (mustact.STALE_GATE_KIND):

- a resource on a machine that is held (a pause, a fleet or lent-out hold), marked out of service or in
  repeated trouble: the task moves to another machine the project's config allows when the task does
  not name the machine itself, else it is raised. A hold is never lifted or bypassed;
  repeated trouble does not count against a task whose own detached job still shows progress (its log
  moved within `coordinator.stale_gate_progress_s`, default 5400 s; a job alive but idle longer does, unless the
  task's gate probe runs fine (progress.probe_fine: a recent plain exit 1), when it stays quiet until
  the job's declared `expected_wait_s` or about 3 h after its last progress mark). A task's own stops (a wait on
  its probe, a dependency or its jobs; a budget or run-limit stop; a guard refusal) are no machine failures
  (localfault.own_stop, left out in machines.stats), so they never name a machine;
- a task waiting on its own live detached jobs (onhost.live_jobs) that need a machine in a recorded outage
  is raised like a task gated on it, once the threshold passes;
- a gate older than `coordinator.stale_gate_min` (default 30, 0 = off) that states no reason (a why,
  a rule id, `needs #id` or `safety:`): cleared;
- a cancelled, failed or gone dependency, once that threshold passes: dropped and the task requeued,
  unless the task names it or shares a file with it, then raised; until then it keeps the task blocked,
  as the dead-dependency event says. An open dependency is dropped only from a queued task that is not
  a review and cites nothing, and neither names nor shares a file with it;
- a promise whose live owners all sit behind such a gate or are failed or cancelled: one clear
  replacement task is attached, else raised.

Raised gates on one machine's recorded outage are one item for the record, not one per task or promise:
`stale_gate-outage-<machine>` lists every held task and promise, and any answer to it (a noop naming the key,
a task_update of a listed task, an obligation on a listed promise) settles them all. It stays settled
until the machine's outage ends and a new one starts, or a cause not yet seen in this outage appears (each entry's
text with its dates, clock times and 'still ... at HH:MM' notes stripped). A re-stamp is neither: a moved end, a
rewritten time, or one project's entry lapsing and coming back with the same cause. A task gated later joins
the item without a new wake. Gates not on an outage record keep one item each.

Every fix leaves a handled observation on the task. A raised finding is handled once it is gone."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import machine_ledger, machines, obligations, progress
from .db import _first_dead, deferral, dependency_ids, load_result, review_subject, waiting_handoff, \
    without_deferral

KIND = "stale_gate"
DEFAULT_MIN = 30.0
DEFAULT_PROGRESS_S = 5400.0
DEFAULT_EXPECTED_S = 10800.0   # a job's expected duration when it declared none (about 3 h)
GATE_KEYS = ("resource", "exclusive", "read")
OUTAGES_KEY = "stale_gate_outages"   # kv: {machine: {causes, ep}}: the open item per machine, by episode
MAX_LISTED = 20
# A date, or a clock time with its am/pm and zone: what a renewed record may rewrite in the same reason.
CLOCK = re.compile(r"\b\d{4}-\d{2}-\d{2}T?|(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AaPp][Mm])?(?:\s?(?:[A-Z]{1,4}\b|[+-]\d{2}:?\d{2}))?")
_TIME = r"\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AaPp][Mm])?(?:\s?[A-Z]{1,4}\b)?"
# A re-stamp's progress note ('(still refused at 16:49 PST)'), and a month-day date beside a clock time
# ('16:15 PST 12-12'): a bare '0-3' elsewhere is part of the cause.
STILL = re.compile(rf"\s*\(\s*still\b[^()]*?\bat\s+{_TIME}\s*\)|\bstill\b[^();,.]*?\bat\s+{_TIME}")
DAY = re.compile(rf"(?<![\w-])\d{{1,2}}[-/]\d{{1,2}}(?![\w-])(?=,?\s+(?:at\s+)?\d{{1,2}}:\d{{2}})"
                 rf"|({_TIME}),?\s+\d{{1,2}}[-/]\d{{1,2}}(?![\w-])")
# What states why a gate holds: a rule or order id, a needed task's output, or a safety class.
CITE = re.compile(r"(?<![\w-])(?:[RPMH]-[\w.-]+|o\d+)(?![\w-])|needs #\d+|safety:")
IDENT = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b|\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+\b")
PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)+|[\w-]+\.(?:py|md|json|sh|js|ts|c|cc|cpp|h|yml|yaml|toml)\b")


def key(ident) -> str:
    return f"{KIND}-{ident}"


def threshold_s(cfg: dict) -> float:
    try:
        return max(0.0, float(((cfg or {}).get("coordinator") or {}).get("stale_gate_min", DEFAULT_MIN) or 0)) * 60
    except (TypeError, ValueError):
        return DEFAULT_MIN * 60


def _labels(t: dict) -> list:
    try:
        v = json.loads(t.get("labels") or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _outage_fields(b: dict) -> dict:
    """The machine and reason a finding is grouped under when its gate is a machine's recorded outage."""
    return {"machine": b["alias"], "reason": b.get("reason", "")} if b["cause"] == "outage" and b["alias"] else {}


def _bad(db, now: float) -> list[dict]:
    """The names no task can run on now: [{name, alias, cause, why, match}], from the project's holds
    (its own, shared and fleet ones), the machine ledger's outages and the machines in repeated trouble."""
    from . import responsibilities as rs
    known = machines.load()
    def alias_of(name: str) -> str | None:
        return next((a for a in known if rs._names(a, name)), None)
    out = []
    for name, rec in db.paused_resources().items():
        rec = rec if isinstance(rec, dict) else {}
        who = "a fleet hold" if rec.get("fleet") else "the user's pause" if rec.get("by") == "user" else "a pause"
        out.append({"name": name, "alias": alias_of(name), "cause": "held",
                    "why": f"{name} is held ({who}: {str(rec.get('reason') or '')[:80]})",
                    "match": lambda r, n=name: r == n or rs._names(n, r)})
    for alias, rec in machine_ledger.outages(now).items():
        # The reason is the entries' texts in a fixed order: the merged record's order follows each entry's start,
        # which every renewal moves.
        out.append({"name": alias, "alias": alias, "cause": "outage",
                    "reason": "; ".join(sorted(str(e.get("why") or "") for e in rec.get("entries") or [rec])),
                    "why": f"{alias} is in a recorded outage ({str((rec.get('entries') or [rec])[0].get('why') or '')[:80]})",
                    "match": machine_ledger.on_machine(alias)})
    for name, rec in machines.trouble(db, now).items():
        # Waits say nothing about the machine: an external wait, a run-cap refusal or a
        # self-inflicted release counted on it is not its failure. Only its own failures
        # (crashed runs, failed hand-offs, reboots while held) name a machine as down.
        if alias_of(name) and (rec.get("failures") or 0) >= machines.TROUBLE_AT:
            out.append({"name": name, "alias": alias_of(name), "cause": "down", "why": f"{name} keeps failing its tasks",
                        "match": lambda r, n=name: r == n})
    return out


def progress_s(cfg: dict) -> float:
    try:
        return max(0.0, float(((cfg or {}).get("coordinator") or {}).get("stale_gate_progress_s", DEFAULT_PROGRESS_S) or 0))
    except (TypeError, ValueError):
        return DEFAULT_PROGRESS_S


def _expected(db, rc) -> float:
    """When job `rc` is due by its own word: the latest `ttp progress report` line of the job that gave an
    `expected_wait_s`, that many seconds on from the line; else 0.0 (the caller then falls back to DEFAULT_EXPECTED_S
    after its last progress mark)."""
    from .project import of_db
    got = [float(r.get("ts") or 0) + float(r["expected_wait_s"]) for r in progress.entries(of_db(db).state)
           if r.get("job") and Path(r["job"]) == rc and isinstance(r.get("expected_wait_s"), (int, float))]
    return max(got, default=0.0)


def _job_stall(db, cfg: dict, tid: int, now: float, probe_ok: bool = False) -> str | None:
    """None when no job this task detached (or took over from a task it continues) still runs; "" while one
    shows progress (detach.rcs_progress: its log, .started, .queued or declared progress file moved, or a result of the task folded in
    (progress.load), within progress_s); else
    what the event says about the idle job. `probe_ok` (progress.probe_fine): the task's gate probe runs fine, so a job
    is also not idle within its declared expected duration (a `ttp progress report` line's expected_wait_s,
    else DEFAULT_EXPECTED_S since its last mark): a planned long session is not a stall."""
    from .detach import rcs_progress
    from .jobstop import task_live_jobs
    from .project import of_db
    from .timefmt import short
    rcs = task_live_jobs(of_db(db), tid, now)
    if not rcs:
        return None
    last, rc = max(((rcs_progress([r]) or 0.0, r) for r in rcs), key=lambda x: x[0])
    last = max(last, float(progress.load(db)["results"].get(f"task:{tid}") or 0))   # a folded result of the task counts as progress
    if not last or now - last < progress_s(cfg):   # no mark at all: it ended as we looked
        return ""
    if probe_ok and now < max(_expected(db, r) or (rcs_progress([r]) or 0.0) + DEFAULT_EXPECTED_S for r in rcs):
        return ""
    return f"detached job {rc.stem} alive, no progress since {short(last, cfg, now)}"


def _word(alias: str, text: str) -> bool:
    return bool(alias) and bool(re.search(rf"(?<![\w-]){re.escape(alias)}(?![\w-])", text))


def _paths(text: str) -> set[str]:
    """What a spec points at: file paths and code identifiers (snake_case, CamelCase)."""
    return set(PATH.findall(text or "")) | set(IDENT.findall(text or ""))


def _shares(db, text: str, dep: int) -> bool:
    dt = db.task(dep) or {}
    return bool(_paths(text) & _paths(f"{dt.get('title')}\n{dt.get('spec')}"))


def _since(db, t: dict, now: float) -> float:
    from . import sweep
    d = deferral(t)
    if d.get("since"):
        return float(d["since"])
    got = sweep.entered(db, t, now) if t["status"] in ("blocked", "waiting") else None
    return float(got or t.get("updated") or t.get("created") or now)


def _reasoned(t: dict, d: dict) -> bool:
    """Whether a deferral states why it holds: a why, a cite in its spec or title, or a probe that only
    waits on another task's landing."""
    return bool(str(d.get("why") or "").strip() or CITE.search(f"{t['title']}\n{t['spec']}")
                or str(d.get("when") or "").lstrip().startswith(("ttp landed", "landed:")))


def _rehome_clash(old: str, new: str, res, known: dict) -> bool:
    """Whether a resource of `old` renames onto `new` (new alias + the old suffix) to a name another
    machine owns: the re-home onto `new` is invalid then."""
    from . import responsibilities as rs
    return any(any(a != new and rs._names(a, new + r[len(old):]) for a in known)
               for r in res if rs._names(old, r))


def _swap(labels: list, old: str, new: str) -> list:
    return [f"{lb.split(':', 1)[0]}:{new}" if isinstance(lb, str) and lb.split(":", 1)[0] in GATE_KEYS
            and lb.split(":", 1)[-1] == old else lb for lb in labels]


def _job_outage(db, t: dict, bad: list[dict]) -> dict | None:
    """The raised cause whose machine one of the waiting task's own live detached jobs holds (onhost.live_jobs),
    else None."""
    outs = [b for b in bad if b["cause"] == "outage"]
    if not outs or t["status"] not in ("queued", "blocked", "waiting"):
        return None
    from .onhost import live_jobs
    from .project import of_db
    try:
        n, res, _, _ = live_jobs(of_db(db), t)
    except Exception:   # an unreadable job record or a spent reading budget holds nothing
        return None
    return next((b for b in outs if n and any(b["match"](r) for r in res)), None)


def findings(db, cfg: dict, now: float | None = None) -> list[dict]:
    """Every stale gate now, no writes: {task, ident, cause, gate, since, action, ...}. `action` is what the
    sweep does: rehome (swap `old` for `new` in the task's resources), drop_dep (`dep`), clear (the
    deferral) or raise. Only a re-home skips the threshold."""
    now = time.time() if now is None else now
    limit = threshold_s(cfg)
    if limit <= 0:
        return []
    from .coordinator import task_resources
    from . import responsibilities as rs
    bad, known = _bad(db, now), machines.load()
    allowed = set(machine_ledger.project_machines(cfg or {}, known))
    avoid = {b["alias"] for b in bad if b["alias"]}
    out = []
    tasks = db.q("SELECT * FROM tasks WHERE status IN ('queued','blocked','waiting') ORDER BY id")
    states = db.task_states({d for t in tasks for d in dependency_ids(t)})
    for t in tasks:
        tid, d, text = t["id"], deferral(t), f"{t['title']}\n{t['spec']}"
        since = _since(db, t, now)
        old = now - since >= limit
        base = {"task": tid, "since": since}
        # A machine the task is queued on or its probes name.
        res = task_resources(t)
        probes = " ".join(str(x) for x in (d.get("when"), waiting_handoff(t).get("retry_when")) if x)
        # A machine's past failures say nothing about a task whose own detached jobs still make progress there.
        down = [b for b in bad if b["cause"] == "down" and (any(b["match"](r) for r in res) or _word(b["alias"], probes))]
        stall = _job_stall(db, cfg, tid, now, progress.probe_fine(db, t, now)) if down else None
        tb = [b for b in bad if b not in down] if stall == "" else \
            [{**b, "why": f"{b['why']}; {stall}"} if stall and b in down else b for b in bad]
        hit = [(r, b) for r in sorted(res) for b in tb if b["match"](r)]
        if hit:
            r, b = hit[0]
            alias = b["alias"]
            alts = [a for a in machines.alternatives(alias, known, avoid) if a in allowed] if alias else []
            named = alias and _word(alias, f"{text}\n{probes}")
            new = next((a for a in alts if not _rehome_clash(alias, a, res, known)), None)
            if new and rs._names(alias, r) and not named and all(
                    h[1]["alias"] and rs._names(h[1]["alias"], h[0]) for h in hit):
                out.append({**base, "ident": f"{b['cause']}:{r}", "cause": b["cause"], "gate": b["why"], "action": "rehome",
                            "old": alias, "res": r, "new": new, "fix": f"moved from {alias} to {new}"})
            elif old:
                why = "it names the machine itself" if named else "no other machine the config allows"
                out.append({**base, "ident": f"{b['cause']}:{r}", "cause": b["cause"], "gate": b["why"], "action": "raise",
                            "fix": f"{why}: re-home it by hand, wait for the machine or cancel", **_outage_fields(b)})
            continue
        if old and (b := next((b for b in tb if b["alias"] and _word(b["alias"], probes)), None)):
            out.append({**base, "ident": f"{b['cause']}:probe", "cause": b["cause"], "action": "raise",
                        "gate": f"its probe waits on {b['alias']}: {b['why']}",
                        "fix": "re-point the probe to a usable machine or drop the gate", **_outage_fields(b)})
            continue
        if old and (b := _job_outage(db, t, tb)):
            out.append({**base, "ident": f"{b['cause']}:jobs", "cause": b["cause"], "action": "raise",
                        "gate": f"its detached jobs need {b['alias']}: {b['why']}",
                        "fix": "wait for the machine's outage to end, or re-point the jobs", **_outage_fields(b)})
            continue
        # A dependency that is dead, or open and unneeded.
        deps = [x for x in dependency_ids(t) if x is not None]
        cont = {lb[10:] for lb in _labels(t) if isinstance(lb, str) and lb.startswith("continues:")}
        keep = {review_subject(t)} if t["kind"] == "review" else set()
        for dep in deps:
            dead = _first_dead([dep], states)
            named = bool(re.search(rf"#{dep}\b", text)) or str(dep) in cont or dep in keep
            if dead and old:
                drop = not named and not _shares(db, text, dep)
                # named or sharing a file with it: its output may still be needed, so raise instead of drop
                out.append({**base, "ident": f"dep:{dep}", "cause": "dead_dep", "action": "drop_dep" if drop else "raise",
                            "dep": dep, "gate": f"depends on #{dep}, which {dead[1]}",
                            "fix": f"dropped #{dep}" if drop else
                            f"its spec names or shares files with #{dep}: re-point it with depends_on or cancel it"})
            elif (not dead and old and not named and not CITE.search(text) and t["status"] == "queued"
                  and t["kind"] != "review"):   # a review always waits on its subject
                if states.get(dep) in ("queued", "blocked", "waiting") and not _shares(db, text, dep):
                    out.append({**base, "ident": f"dep:{dep}", "cause": "unneeded_dep", "action": "drop_dep", "dep": dep,
                                "gate": f"waits on #{dep}, which its spec neither names nor shares a file with",
                                "fix": f"dropped #{dep}"})
        # A start_after still in the future is a planned time deferral, never an unreasoned gate.
        if old and not (d.get("after") and d["after"] > now) and (d.get("after") or d.get("when")) \
                and not _reasoned(t, d):
            out.append({**base, "ident": "gate", "cause": "unreasoned", "action": "clear",
                        "gate": "its start_after/start_when states no reason (a why, rule id, needs #id or safety:)",
                        "fix": "gate cleared"})
    return out


def outage_owners(db, cfg: dict, now: float) -> dict[str, str]:
    """{task id: machine} for each task findings raises on a machine's recorded outage; obligations.check
    leaves those owners out of obligation_overdue while the record stands."""
    if not machine_ledger.outages(now):
        return {}
    return {str(f["task"]): f["machine"] for f in findings(db, cfg, now) if f["action"] == "raise" and f.get("machine")}


def _owner_gated(db, tid: int, gated: dict[int, dict]) -> str | None:
    t = db.task(tid)
    if t is None or t["status"] in ("failed", "cancelled"):
        return f"#{tid} is {'gone' if t is None else t['status']}"
    return f"#{tid} waits: {gated[tid]['gate']}" if tid in gated else None


def promises(db, cfg: dict, found: list[dict], now: float | None = None) -> list[dict]:
    """Open promises and orders whose live owners all cannot run (each failed, cancelled or behind a stale
    gate in `found`) for over the threshold: {oid, owners, why, cands}. `cands` are the open tasks naming a
    former owner, a replacement when exactly one."""
    now = time.time() if now is None else now
    limit, out = threshold_s(cfg), []
    gated = {f["task"]: f for f in found if f["action"] == "raise"}   # the others are fixed this pass
    if limit <= 0:
        return out
    try:
        for o in obligations.items(db):
            if not obligations._open(o):
                continue
            owners = obligations.live_owner_ids(db, o)
            why = [_owner_gated(db, i, gated) for i in owners]
            if not owners or not all(why):
                continue
            since = max(float((db.task(i) or {}).get("updated") or now) for i in owners)
            if now - since >= limit:
                out.append({"oid": o["id"], "owners": owners, "why": "; ".join(why), "text": o["text"],
                            "since": since,
                            "cands": [c for c in obligations._candidates(db, o) if c["id"] not in gated]})
    except (AttributeError, TypeError, KeyError, ValueError):   # torn obligations state: its own detector reports it
        return []
    return out


def _observe(db, now: float, fp: str, text: str, tid: int | None) -> None:
    db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task) VALUES(?,?,?,?,?,?,?,?)",
         (now, "daemon", "observation", fp, "low", text[:600], "handled", tid))


def _block_text(t: dict) -> str:
    """What the task itself says holds it: its blocked reason, or the retry probe of its waiting
    hand-off (a task left in a literal waiting status keeps its hand-off in its result)."""
    if t["status"] == "blocked":
        return str(t.get("blocked_reason") or "")
    w = waiting_handoff(t) or (load_result(t.get("result")) if t["status"] == "waiting" else {})
    return str((w or {}).get("retry_when") or "")


def _fixed_gate_was_block(t: dict, f: dict) -> bool:
    """Whether the fixed gate `f` was the task's own block: its blocked reason, or its waiting
    hand-off's retry probe, names that dependency, machine or resource, or the cleared probe."""
    text = _block_text(t)
    if not text:
        return False
    if f["action"] == "drop_dep":
        return bool(re.search(rf"(?:dependency #|landed:?#|--task ){f['dep']}\b", text))
    if f["action"] == "rehome":
        return _word(f["old"], text) or _word(str(f.get("res") or ""), text)
    return text.strip() == str(deferral(t).get("when") or "").strip()   # clear: the probe itself


def _apply_gate(db, f: dict, now: float) -> None:
    from . import startgate
    t = db.task(f["task"])
    labels = _labels(t)
    kw: dict = {}
    if f["action"] == "rehome":
        names = {lb.split(":", 1)[1] for lb in labels if isinstance(lb, str) and ":" in lb
                 and lb.split(":", 1)[0] in GATE_KEYS}
        kw["labels"] = labels
        from . import responsibilities as rs
        known = machines.load()
        for r in sorted(n for n in names if rs._names(f["old"], n)):
            if _rehome_clash(f["old"], f["new"], {r}, known):
                raise ValueError(f"cannot re-home {r} onto {f['new']}: "
                                 f"{f['new'] + r[len(f['old']):]} is not its resource")
            kw["labels"] = _swap(kw["labels"], r, f["new"] + r[len(f["old"]):])
    elif f["action"] == "drop_dep":
        kw["depends_on"] = [x for x in dependency_ids(t) if x != f["dep"]]
    elif f["action"] == "clear":
        kw["labels"] = without_deferral(labels)
        if deferral(t).get("after"):   # the deferral's own timer; another source's hold stays
            kw["not_before"] = None
    # A task held by something else (a user ask, a hold, a budget cap) is never started past it.
    requeued = t["status"] in ("queued", "blocked", "waiting") and _fixed_gate_was_block(t, f)
    if requeued:
        kw.update(status="queued", blocked_reason=None, not_before=None)
    with db.tx():
        db.update_task(f["task"], **kw)
        _observe(db, now, f"stale_gate_cleared:{f['task']}:{f['ident']}:{now:.0f}",
                 f"#{f['task']} {t['title'][:80]}: {f['gate']}; {f['fix']}"
                 + (" and requeued" if requeued else "") + " (stale-gate sweep).", f["task"])
    startgate.forget(db, tid=f["task"])


def _post_item(db, now: float, fp: str, text: str, data: dict, task: int) -> bool:
    """Raise one stale_gate event once per fingerprint. An active mute naming it (source daemon:stale_gate, a
    match such as the task id or the key) holds it, counted each pass; once no mute does, a held event is
    queued. True when it was newly raised or released."""
    from .screen import count_muted
    ev = db.one("SELECT id, status FROM events WHERE fingerprint=?", (fp,))
    held = (not ev or ev["status"] == "muted") and count_muted(db, f"daemon:{KIND}", text, "high", now)
    if ev and ev["status"] == "muted" and not held:
        db.x("UPDATE events SET status='queued' WHERE id=?", (ev["id"],))
        return True
    if ev:
        if ev["status"] == "queued":   # still unanswered: a holder that joined since is listed in it
            db.x("UPDATE events SET text=?, data=? WHERE id=?", (text[:4000], json.dumps(data), ev["id"]))
        return False
    return obligations._raise(db, now, fp, KIND, text, task, data, status="muted" if held else "queued")


def _raise(db, f: dict, now: float, chat: str) -> bool:
    ident = f.get("oid") or f["task"]
    text = (f"Stale gate: {('promise ' + f['oid']) if f.get('oid') else 'task #' + str(f['task'])} sits behind a gate that "
            f"cannot clear: {f['gate']}. {f['fix'][:1].upper()}{f['fix'][1:]}; or a noop whose `why` names "
            f"{key(ident)} and the rule that truly holds it. Never lift a user's hold or pause.")
    tasks = f.get("owners") or [f["task"]]
    data = {"must_act": {"key": key(ident), "chat": chat, "tasks": [int(x) for x in tasks], "kind": KIND}}
    fp = f"{KIND}:{ident}:{f['cause']}:{f['ident']}:{int(f['since'])}"
    ev = db.one("SELECT id, status FROM events WHERE fingerprint=?", (fp,))
    if ev and ev["status"] == "queued":   # the per-item text never changes: leave a queued one as it is
        return False
    return _post_item(db, now, fp, text, data, int(tasks[0]))


def _outage_of(db, pr: dict, held: dict[int, dict]) -> str | None:
    """The one machine whose down-record holds a promise's owners (`held`: task -> finding), if every owner is
    held by it or can never run."""
    by = [held[i] for i in pr["owners"] if i in held]
    if by and len({f["machine"] for f in by}) == 1 and all(
            i in held or (db.task(i) or {}).get("status", "gone") in ("failed", "cancelled", "gone")
            for i in pr["owners"]):
        return by[0]["machine"]
    return None


def _cause(text: str) -> str:
    """An outage entry's cause: its text without the dates, clock times and 'still ... at HH:MM' notes a re-stamp
    rewrites."""
    text = CLOCK.sub("", STILL.sub("", DAY.sub(lambda m: m.group(1) or "", text)))
    return " ".join(text.split())


def _open_episodes(db, now: float, machines_gated) -> dict[str, int]:
    """{machine: episode} for each machine in `machines_gated`. An episode lasts while the machine stays in a
    recorded outage and every entry's cause (`_cause`) was already seen in it: a moved end, a rewritten time or an
    entry that lapses and comes back is the same one; an outage that ended and came back, or a new cause, is a new
    one. The `until` value is never read. shortcut: an outage that ends and returns between two sweeps (under a
    minute) stays the same episode."""
    open_now = machine_ledger.outages(now)
    kept = {a: e for a, e in (db.kv(OUTAGES_KEY) or {}).items() if isinstance(e, dict) and a in open_now}
    for alias in machines_gated:
        rec = open_now[alias]
        causes = {_cause(str(x.get("why") or "")) for x in rec.get("entries") or [rec]}
        e = kept.get(alias)
        if e and "causes" not in e:   # kept before causes were: this outage's episode, its causes as seen now
            kept[alias] = {"causes": sorted(causes), "ep": int(e.get("ep", 0))}
        elif not e or not causes <= set(e["causes"]):
            seen = set(e["causes"]) if e else set()
            kept[alias] = {"causes": sorted(seen | causes), "ep": max(int(now), int((e or {}).get("ep", 0)) + 1)}
    if kept != (db.kv(OUTAGES_KEY) or {}):
        db.set_kv(OUTAGES_KEY, kept)
    return {a: int(kept[a]["ep"]) for a in machines_gated}


def _forget_episode(db, fp: str) -> None:
    """An outage item swept away unanswered (its holders all left) ends its episode: a task gated later under
    the same record is a new one, not settled by an answer nobody gave. Only the item's own episode ends: a
    newer one (a new cause appeared meanwhile) stays."""
    pre = f"{KIND}:outage:"
    if not fp.startswith(pre):
        return
    alias, _, ep = fp[len(pre):].rpartition(":")
    kept = dict(db.kv(OUTAGES_KEY) or {})
    if str((kept.get(alias) or {}).get("ep")) == ep:
        del kept[alias]
        db.set_kv(OUTAGES_KEY, kept)


def _raise_outage(db, alias: str, ep: int, held: list[dict], oids: list[dict], reason: str, now: float,
                  chat: str) -> bool:
    """The one item for a machine's outage record: every held task (`held`: {task, title}) and promise."""
    k = key(f"outage-{alias}")
    ids = sorted({int(h["task"]) for h in held} | {int(i) for o in oids for i in o["owners"]})
    lines = [f"promise {o['oid']}" for o in oids]   # first: a cut list never hides the promises
    lines += [f"task #{h['task']} {str(h['title'])[:60]} ({h['fix']})" for h in sorted(held, key=lambda h: h["task"])]
    more = f", and {len(lines) - MAX_LISTED} more" if len(lines) > MAX_LISTED else ""
    text = (f"Stale gate: {len(lines)} items wait on {alias}, which is in a recorded outage ({reason[:200]}): "
            f"{'; '.join(lines[:MAX_LISTED])}{more}. One answer settles all of them: "
            f"act on any one, or a noop whose `why` names {k} and the rule that truly holds "
            f"them. It stays settled until the outage ends and a new one starts, or a new cause appears; a re-stamp "
            f"(a moved end, rewritten times) is neither. Never lift a user's "
            f"hold or pause.")
    data = {"must_act": {"key": k, "chat": chat, "tasks": ids, "kind": KIND,
                         "promises": [o["oid"] for o in oids]}}
    return _post_item(db, now, f"{KIND}:outage:{alias}:{ep}", text, data, ids[0])


def sweep(p, cfg: dict, now: float | None = None) -> list[str]:
    """One pass: fix what is safe, raise the rest once, settle raised events whose gate is gone. Returns the
    fingerprints of the items raised or fixed."""
    from .screen import count_muted
    now = time.time() if now is None else now
    db, done = p.db, []
    found = findings(db, cfg, now)
    for f in found:
        if f["action"] != "raise":
            try:
                _apply_gate(db, f, now)
                done.append(f"{f['task']}:{f['ident']}")
            except Exception as e:   # a task changed under us: the next pass sees it again
                from .daemon import log
                log(p, f"stale gate fix for #{f['task']} failed: {e}")
    left = [f for f in found if f["action"] == "raise"]
    prom = promises(db, cfg, found, now)
    live = set()
    held = {f["task"]: f for f in left if f.get("machine")}   # tasks behind a machine's outage record
    groups: dict[str, dict] = {}   # machine -> {reason, held: [finding], oids: [promise]}
    for f in left:
        if f.get("machine"):
            groups.setdefault(f["machine"], {"reason": f["reason"], "held": [], "oids": []})["held"].append(f)
            continue
        live.add(f"{KIND}:{f['task']}:{f['cause']}:{f['ident']}:{int(f['since'])}")
        if _raise(db, f, now, "all"):
            done.append(f"{f['task']}:{f['ident']}")
    for pr in prom:
        if len(pr["cands"]) == 1:   # one clear replacement: attach it, as the promise's owner
            try:
                obligations.attach(p, pr["oid"], [pr["cands"][0]["id"]], now)
                _observe(db, now, f"stale_gate_repointed:{pr['oid']}:{now:.0f}",
                         f"{pr['oid']}: owners {pr['why']}; re-pointed to #{pr['cands'][0]['id']} (stale-gate sweep).",
                         pr["owners"][0])
                done.append(f"{pr['oid']}:repoint")
                continue
            except ValueError:
                pass
        if machine := _outage_of(db, pr, held):
            groups[machine]["oids"].append(pr)   # its owners wait on one outage: part of that item
            continue
        f = {"oid": pr["oid"], "task": pr["owners"][0], "owners": pr["owners"], "cause": "promise", "ident": "owners",
             "since": pr["since"], "gate": f"all its owners cannot run ({pr['why']})",
             "fix": "give it a new owner (task_add naming it, or `obligation` with `owners`)"}
        live.add(f"{KIND}:{pr['oid']}:promise:owners:{int(f['since'])}")
        if _raise(db, f, now, "all"):
            done.append(f"{pr['oid']}:promise")
    eps = _open_episodes(db, now, groups)
    for alias, g in groups.items():
        # a mute on daemon:stale_gate names a holder by its id (`task #<id> `, `promise <id> `) or its per-item key
        tasks = [{"task": f["task"], "fix": f["fix"], "title": (db.task(f["task"]) or {}).get("title") or ""}
                 for f in g["held"]
                 if not count_muted(db, f"daemon:{KIND}", f"task #{f['task']} {key(f['task'])} {f['gate']}", "high", now)]
        g["oids"] = [o for o in g["oids"]
                     if not count_muted(db, f"daemon:{KIND}", f"promise {o['oid']} {key(o['oid'])} {o['why']}", "high", now)]
        if not tasks and not g["oids"]:
            continue
        live.add(f"{KIND}:outage:{alias}:{eps[alias]}")
        if _raise_outage(db, alias, eps[alias], tasks, g["oids"], g["reason"], now, "all"):
            done.append(f"outage:{alias}")
    for ev in db.q("SELECT id, fingerprint FROM events WHERE kind=? AND status='queued'", (KIND,)):
        if ev["fingerprint"] not in live:
            db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
            _forget_episode(db, ev["fingerprint"])
    return done


def tick(daemon, every_s: float = 60) -> None:
    """The daemon's periodic step (once a minute, not while it settles after a sleep)."""
    now = time.time()
    if now - getattr(daemon, "_stale_gates_checked", 0.0) < every_s or daemon.settling():
        return
    daemon._stale_gates_checked = now
    if threshold_s(daemon.cfg) > 0:
        from .daemon import log
        for fp in sweep(daemon.p, daemon.cfg, now):
            log(daemon.p, f"stale gate: {fp}")


def course_lines(db, cfg: dict, now: float) -> list[tuple[str, str]]:
    """(Course check line, identity) per task or promise that has sat over the threshold behind a held, lent
    or down machine, a dead dependency or a gate with no reason: the check that fails when it happens. Tasks and
    promises held by one machine's down-record share one line, as they share one event."""
    found = [f for f in findings(db, cfg, now) if now - f["since"] >= threshold_s(cfg)]
    held = {f["task"]: f for f in found if f.get("machine")}
    prom = promises(db, cfg, found, now)
    groups: dict[str, dict] = {}
    for f in found:
        if f.get("machine"):
            groups.setdefault(f["machine"], {"reason": f["reason"], "since": f["since"], "ids": []})
    out = []
    for f in found:
        if g := groups.get(f.get("machine")):
            g["ids"].append(f"#{f['task']}")
            g["since"] = min(g["since"], f["since"])
            continue
        out.append((f"- stale gate: #{f['task']} {f['gate']} for {int((now - f['since']) / 60)} min | {f['fix']}; "
                    f"a gate that no longer blocks is dropped, never waited out", f"stale_gate:{f['task']}:{f['ident']}"))
    for pr in prom:
        if machine := _outage_of(db, pr, held):
            groups[machine]["ids"].insert(0, f"promise {pr['oid']}")
            continue
        out.append((f"- stale gate: promise {pr['oid']} has no owner that can run ({pr['why']}) | give it a new owner "
                    f"this turn", f"stale_gate:{pr['oid']}"))
    lines = []
    for alias, g in groups.items():
        ids, more = g["ids"], len(g["ids"]) - MAX_LISTED
        lines.append((f"- stale gate: {len(ids)} items wait on {alias}, in a recorded outage ({g['reason'][:120]}) for "
                      f"{int((now - g['since']) / 60)} min: {'; '.join(ids[:MAX_LISTED])}{f', and {more} more' if more > 0 else ''}"
                      f" | one answer settles them all: a noop whose `why` names {key(f'outage-{alias}')} and the rule "
                      f"that holds them", f"stale_gate:outage:{alias}"))
    return lines + out
