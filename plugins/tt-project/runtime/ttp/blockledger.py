"""Blocked-time ledger: which rule held how much of the project's work, so the top blockers can be
retired or rewritten the same day.

`rows(db, since, until)` lists {rule, task, kind, start, end, minutes, safety, source[, n]} from four
sources: the stuck intervals of tasks (unblock.intervals), guard refusals in each run's
`refusals.jsonl` / `glm_refusals.jsonl` (minutes: until the task next ran, when that run handed off
blocked or waiting), queue-wait episodes (queuewait) and `state/blocklog.jsonl`, which `ttp block-log`
appends to. `safety` names the safety gate that holds the time, else "convenience". `window_share` is the
blocked share of ordered work's wall time (TARGET 5%): overlapping rows of one task count once, and rows of
WORK (a wait on the task's own detached job, a clock-gated planned window) are no blocked time. A wait on
another task's landing is rule "dependency", a wait on a fact outside the task (another repo, a watcher's
marker) "outside fact" (blocked time, no top blocker), a review hold rule "review"; a redirect refusal (the run was
told the allowed way and went on) holds 0 minutes but keeps its count. Refusals are keyed by the guard's name.

`top` lists the day's convenience rules with the most minutes (safety rows are listed apart and never
retire items; `listed` leaves out NOT_TOP and 0-minute rows); `digest_lines` shows each as a
'top blocker' until `ttp blocked --done <key> --how TEXT`
(kv `blockledger:done:<key>`), and 'came back' when a done rule holds time again in the last day, within BACK_S of its mark.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import blindreview, convgate, deadwait, glmguard, localfault, obligations, queuetrim, queuewait, rulecite, selfblock, unblock, unstarted, userpause
from .db import DB, START_PASSED, deferral
from .util import loads_dict

LOG = "blocklog.jsonl"
TARGET = 0.05
DONE = "blockledger:done:"   # + key_of(rule): {"how"}, stamped by the kv row's ts
BACK_S = 7 * 86400
SHOWN = 5
CITE_MAX = 200   # longest cited user word kept in a row
REFUSALS = ("refusals.jsonl", "glm_refusals.jsonl")
REDIRECT = "redirect"   # glmguard.REDIRECTED: the refusal told the allowed way and the run went on
USER_HOLD = "user hold"   # a wait whose start_why or hand-off cites the user's word (_held_rule): theirs, not blocked time
WORK = frozenset({"own job", "planned window", USER_HOLD})   # work in progress, a planned start or the user's own hold: no blocked time
NOT_TOP = WORK | {"dependency", "outside fact"}
LANDED = re.compile(r"\blanded:#?(\d+)|\bttp\s+landed\s+--task\s+(\d+)|\blanding of task #(\d+)")
GUARD_KINDS = frozenset({"no_device", "worker_role", "provenance", "user_site", "pyaudit"})   # refusals of a safety guard
# Refusals that show the run the allowed way and let it go on (no class logged): redirects, unless the run was
# handed back (glmguard.HIT in its folder) or the attempt was harmful.
MOVES_ON = frozenset({"worker_role", "provenance", "pyaudit"})
# Safety gates beyond selfblock.GATES: a held resource, a check, a review or push, a user message, a rule id.
SAFE = (("held resource", re.compile(r"\bresource:\S+|\block\b", re.I)), ("check", re.compile(r"\bcheck:\S+")),
        ("review or push", re.compile(r"\b(?:review|pushing)\b", re.I)), ("user message", rulecite._MSG),
        ("rule", re.compile(r"\bR-[0-9a-f]{4}")), ("user hold", re.compile(r"\buser hold\b", re.I)))


def _why(text: str, tid: int, title: str) -> str:
    """The reason of a task event's text, which opens with '#id title' and then ': ' or ' is blocked: '."""
    rest = text.removeprefix(f"#{tid} {title}")
    if rest == text:
        return re.split(r"(?:blocked|waiting)[: ]+", text, 1, re.I)[-1]
    return re.sub(r"^\s*(?:(?:is|→)?\s*(?:blocked|waiting)\b)?[\s:→]*", "", rest, flags=re.I)


def rule_of(reason: str) -> str:
    """The first rule id the reason cites, else its first six words with digits and ids stripped."""
    m = rulecite._ID.search(reason)
    if m:
        return m.group(0)
    words = re.sub(r"#?\d+|\b[0-9a-f]{7,}\b", " ", re.split(r"(?:blocked|waiting)[: ]+", reason.lower(), 1)[-1])
    return " ".join(re.findall(r"[a-z]+", words)[:6]) or "unknown"


PLUGIN = re.compile(r"\b(?:task|run)[ _-]budget|budget_usd|over (?:its |the )?(?:task )?budget|change size|"
                    r"lines? over|too (?:large|big)|lean[- ]code|ponytail", re.I)
MONEY = selfblock.GATES[2][0]   # its words ("budget", "$") also read in the plugin's own task budget
CAPS = re.compile(r"\b(?:project|account|dollar|spend)[ _-]caps?\b", re.I)   # the dollar caps stay safety gates


def safety_of(reason: str, kind: str = "") -> str:
    if kind == "review":
        return "review or push"
    gates = (*selfblock.GATES, *SAFE)
    if PLUGIN.search(reason) and not CAPS.search(reason):   # the plugin's own task budget, change size and lean-code gates are ours to retire,
        gates = tuple(g for g in gates if g[0] != MONEY)   # unless a pause, a held resource, a user message or the like also holds it
    for name, rx in gates:
        if rx.search(reason):
            return name
    return "convenience"


STUCK = "stuck landing"   # a wait on a done change nothing open can land: blocked time, not an ordinary dependency


SCRIPT = re.compile(r"^(?!/(?:usr/)?s?bin/)(?:\S*/\S+|\S+\.(?:sh|py))$")   # a probe word that runs a script, not a tool like `test`
WORD = re.compile(r"^[A-Za-z0-9][\w.-]*$")   # a plain argument that may name a machine (no flag, no path)
SHELLS = frozenset({"bash", "sh", "python", "python3", "timeout"})
TASK_SHOW = re.compile(r"\bttp\s+task\s+(?:[\w.-]+\s+)?show\s+#?(\d+)")   # a wait on another task's record


def probe_class(probe: str, cfg: dict | None = None, down: dict | None = None, why: str = "",
                known: dict | None = None, runs=()) -> str:
    """The class of a held start_when or retry_when probe, for the scheduler log's split: user_hold (a user
    pause, or a wait whose `why` cites the user's word: convgate.user_word), own_job (the task's own detached job,
    or _own_run_wait in its run folders `runs`), landing (another task's landing), dependency (another task's
    record: `ttp task ... show <id>`; blocked time on the non-safety side), safety (a `why` citing a safety rule,
    as rulecite.SAFETY reads it), outage (it names a machine in `down`,
    machine_ledger.outages, as an ssh target, lock resource or plain argument of a probe script, under any of
    the machine's aliases in `known`, machines.load), outside_fact (unstarted.OUTSIDE, as _wait_rule), else other."""
    if userpause.is_probe(probe, cfg):
        return "user_hold"
    if queuewait.own_job(probe) or _own_run_wait(probe, runs):
        return "own_job"
    if LANDED.search(probe):
        return "landing"
    if TASK_SHOW.search(probe):
        return "dependency"
    if convgate.user_word(why):
        return "user_hold"
    if rulecite.SAFETY.search(why or ""):
        return "safety"
    if down and _names_down(probe, down, known):
        return "outage"
    return "outside_fact" if unstarted.OUTSIDE.search(probe) else "other"


def _own_run_wait(probe: str, runs, root: str = "", files=()) -> bool:
    """Whether every command of `probe` waits on the task's own work: its detached jobs, checks or push
    (unblock.SELF_PROBES), or a script or `test` of a file in one of its run folders `runs` or whose path starts
    with one of `files` (`NAME=value;` variables resolved: unblock.wait_commands). A relative path is read from the folder of its last `cd`, else
    `root` (where probes run); `{ }` groups and `echo` wait on nothing. A probe that also waits on other work
    (unblock.OTHER_WORK_PROBE) or whose quoting does not parse is not."""
    if not (runs or files) or unblock.OTHER_WORK_PROBE.search(probe):
        return False
    homes = tuple(os.path.normpath(str(d)) + "/" for d in runs)
    here = str(root or "")
    mine = lambda t: os.path.normpath(os.path.join(here, t)).startswith((*homes, *files))
    seen = False
    for toks in unblock.wait_commands(probe) or []:
        while toks and (toks[0] in SHELLS or toks[0] in ("{", "}") or toks[0].startswith("-") or toks[0].isdigit()):
            toks = toks[1:]
        if not toks or toks[0] in ("exit", "echo"):
            continue
        if toks[0] == "cd" and len(toks) == 2:
            here = os.path.join(here, toks[1])
            continue
        if os.path.basename(toks[0]) == "ttp" and any(rx.search(" ".join(toks)) for _, rx in unblock.SELF_PROBES):
            seen = True
        elif toks[0] in ("test", "[") and (paths := [t for t in toks[1:] if "/" in t]) and all(map(mine, paths)):
            seen = True
        elif SCRIPT.match(toks[0]) and mine(toks[0]):
            seen = True
        else:
            return False
    return seen


def _names_down(probe: str, down: dict, known: dict | None) -> bool:
    """Whether `probe` names a machine in `down`: progress._outage_hosts, or an ssh target or a probe script's
    plain argument that is one of the down machine's aliases or its host name (machines.load)."""
    from . import netwait, progress
    if progress._outage_hosts(probe, down):
        return True
    words = {h.rsplit("@", 1)[-1] for h in netwait.hosts(probe)}
    for part in re.split(r"[;&|()]+", probe):
        toks = part.split()
        while toks and (toks[0] in SHELLS or toks[0].startswith("-") or toks[0].isdigit()):
            toks = toks[1:]
        if toks and SCRIPT.match(toks[0]):
            words |= {t for t in toks[1:] if WORD.match(t)}
    if not words:
        return False
    if known is None:
        from . import machines
        known = machines.load()

    def short(h: str) -> str:   # a host name's first label; an IP address stays whole
        return h if re.fullmatch(r"[\d.]+", h) else h.split(".")[0]

    def names(n: str) -> set:   # n and every alias or host name of the machine(s) it names
        out = {n, short(n)}
        for a, m in known.items():
            host = str((m or {}).get("hostname") or "")
            same = {a, host, short(host)} - {""}
            if out & same:
                out |= same
        return out
    seen = set().union(*(names(w) for w in words))
    return any(names(a) & seen for a in down)


def _wait_rule(data: dict, reason: str, db: DB | None = None, task: int | None = None) -> tuple[str, str] | None:
    """(rule, reason) of a wait its task_waiting `data` or reason places: the task's own detached job, another
    task's landing (STUCK once its target is done and deadwait.path finds nothing to land it), a planned
    window (a bare clock-gate probe, or the hand-off's own: unblock.classify_wait), an outside fact (a probe
    on another repo, a watcher's marker or another project: unstarted.OUTSIDE; blocked time, no top blocker)."""
    probe = str(data.get("probe") or "")
    if queuewait.own_job(probe):
        return "own job", reason
    if m := LANDED.search(probe) or LANDED.search(reason):
        x = int(next(g for g in m.groups() if g))
        if db is not None and task is not None and (db.task(x) or {}).get("status") == "done" \
                and not deadwait.path(db, x, {task}):
            return STUCK, f"#{x} is done, not landed, and nothing open can land it"
        return "dependency", f"needs #{x}"
    if m := TASK_SHOW.search(probe):
        return "dependency", f"waits on #{m[1]}"
    window = unstarted.TIME_ONLY.match(probe) or data.get("why") == "planned window"
    if window:
        return "planned window", reason
    return ("outside fact", reason) if unstarted.OUTSIDE.search(probe) else None


def _episode_wait(db: DB, e: dict, why: str) -> tuple[str, str] | None:
    """(rule, reason) of an urgent queue episode's wait, from its probe: the one it kept, else (an episode
    stored before they kept it) the start_when the task passed as the wait ended. A probe that names nothing
    falls back to the task's waiting hand-off in force then: a self-wait is its own job, as a planned
    window is, however the worker wrote the probe (a script polling its jobs)."""
    tid, since, end = e.get("task"), float(e["since"]), float(e.get("end") or time.time())
    probe = e.get("probe")
    if probe is None and tid is not None and (ev := db.one(
            "SELECT data FROM events WHERE task=? AND kind=? AND ts>=? AND ts<=? ORDER BY ts LIMIT 1",
            (tid, START_PASSED, since, end + 600))):
        probe = loads_dict(ev["data"]).get("when")
    ev = tid is not None and db.one("SELECT data FROM events WHERE task=? AND kind='task_waiting' "
                                    "AND ts>=? AND ts<=? ORDER BY ts DESC LIMIT 1", (tid, since - 600, end))
    data = unblock.wait_data(ev and ev["data"])
    if not probe:
        probe = data.get("probe")
    return _held_rule({**data, "probe": probe}, why, db, tid, parked=bool(e.get("parked")))


def own_files(db: DB, tid: int) -> tuple[list[str], tuple[str, ...]]:
    """(folders, file prefixes) that are task `tid`'s own work, for _own_run_wait: its run folders, its worktree
    and scratch folder (worktrees/t<N>, ~/t<N>) and the probe scripts its coordinator wrote for it
    (state/runs/coord-<N>-*)."""
    state = Path(db.path).parent
    mine = [state.parent / "worktrees" / f"t{tid}", Path.home() / f"t{tid}"]
    return [*blindreview.run_dirs(db, tid), *map(str, mine)], (str(state / "runs" / f"coord-{tid}-"),)


def _held_rule(data: dict, why: str, db: DB, tid: int | None, parked: bool = False) -> tuple[str, str] | None:
    """(rule, reason) of a wait `data` (its hand-off's, with the probe in force) places beyond a queue fault:
    _wait_rule's, else a self-wait or one a live detached job parked (own job), a wait whose start_why or
    hand-off cites a user message or a safety rule (a user or safety hold, whatever the reason's own words), or
    a probe script of the task's own run folders (a poller it wrote: own job). None: a real queue or hold fault."""
    rule = _wait_rule(data, why, db, tid)
    if rule or data.get("wait") == "self" or parked:
        return rule or ("own job", why)   # a parked episode has a live detached job of the task's own
    task = (db.task(tid) if tid is not None else None) or {}
    cite = " ".join(str(x) for x in (deferral(task).get("why"), data.get("waiting_for"), data.get("why")) if x)
    if convgate.user_word(cite) or rulecite.SAFETY.search(cite):
        return USER_HOLD if convgate.user_word(cite) else "safety hold", cite[:CITE_MAX]
    runs, files = own_files(db, tid) if tid is not None else ([], ())
    if _own_run_wait(str(data.get("probe") or ""), runs, str(Path(db.path).parent.parent.parent), files):
        return "own job", why
    return None


def _row(rule, task, kind, start, end, reason, source, **extra) -> dict:
    return {"rule": rule, "task": task, "kind": kind, "start": start, "end": end,
            "minutes": round(max(0.0, end - start) / 60, 1), "safety": safety_of(f"{rule} {reason}", kind),
            "source": source, **extra}


def _handed_next(db: DB, r: dict, until: float) -> float | None:
    """When the task next ran after run `r` handed off blocked or waiting, else None."""
    hand = db.one("SELECT ts FROM events WHERE task=? AND kind IN ('task_blocked','task_waiting') "
                  "AND ts>=? AND ts<=? ORDER BY ts LIMIT 1", (r["task"], r["started"], (r["ended"] or until) + 60))
    nxt = hand and db.one("SELECT started FROM runs WHERE task=? AND role!='coordinator' AND started>? "
                          "ORDER BY started LIMIT 1", (r["task"], hand["ts"]))
    return nxt and nxt["started"]


def _refusals(db: DB, since: float, until: float) -> list[dict]:
    """One row per run and refusal rule: from the first refusal, `n` counting them, until the task next ran."""
    out = []
    for r in db.q("SELECT id, task, started, ended FROM runs WHERE task IS NOT NULL AND started<=? "
                  "AND COALESCE(ended, ?)>=?", (until, until, since)):
        end = _handed_next(db, r, until)
        by: dict = {}
        run = Path(db.path).parent / "runs" / str(r["id"])
        back = (run / glmguard.HIT).is_file()   # the run was handed back to Opus
        for name in REFUSALS:
            f = run / name
            for line in (f.read_text(errors="replace").splitlines() if f.is_file() else ()):
                try:
                    rec = json.loads(line)
                    ts = float(rec["ts"])
                except (ValueError, TypeError, KeyError):
                    continue
                if not isinstance(rec, dict) or not since <= ts <= until:
                    continue
                kind = str(rec.get("guard") or rec.get("kind") or rec.get("rule") or "refusal")
                e = by.setdefault(kind, {"ts": ts, "n": {}, "guard": False, "moved": True})
                e["ts"], e["n"][name] = min(e["ts"], ts), e["n"].get(name, 0) + 1
                e["guard"] |= (rec.get("class") == "harmful" or rec.get("kind") in GUARD_KINDS
                               or localfault.guard_kind(rec.get("kind")))   # a project's own `local:<file>` guard too
                e["moved"] &= rec.get("class") == REDIRECT or (
                    not back and rec.get("class") is None and rec.get("kind") in MOVES_ON)
        for kind, e in by.items():   # the hook and glmguard both log a GLM refusal: count it once
            stop = e["ts"] if e["moved"] else max(e["ts"], min(end or e["ts"], until))
            row = _row(kind, r["task"], "refusal", e["ts"], stop, "", "refusal", n=max(e["n"].values()))
            if e["guard"]:
                row["safety"] = "guard"   # a safety guard's refusal is no rule to retire
            out.append(row)
    return out


def _cut(gaps: list, a: float, b: float) -> list:
    """`gaps` (start, end) pairs less the span [a, b]."""
    return [g for lo, hi in gaps for g in ((lo, min(hi, a)), (max(lo, b), hi)) if g[1] > g[0]]


def rows(db: DB, since: float, until: float | None = None) -> list[dict]:
    """The ledger's rows whose time overlaps [since, until], longest first."""
    until = time.time() if until is None else until
    out = []
    for seg in unblock.overlapping(db, since, until):
        start, end = seg["start"], min(seg.get("end") or until, until)
        ev = db.one("SELECT text, data FROM events WHERE task=? AND kind=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                    (seg["task"], f"task_{seg['kind']}", start))
        task = db.task(seg["task"]) or {}
        reason = _why((ev and ev["text"]) or task.get("blocked_reason") or seg["title"], seg["task"], seg["title"])
        rule, why = ("review", reason) if seg["kind"] == "review" else \
            _held_rule(loads_dict(ev and ev["data"]), reason, db, seg["task"]) or (rule_of(reason), reason)
        out.append(_row(rule, seg["task"], seg["kind"], max(start, since), end, why, "task"))
    out += _refusals(db, since, until)
    st = db.kv(queuewait.KV) or {}
    held = [(r["task"], r["start"], r["end"]) for r in out if r["source"] == "task"]
    seen: dict[tuple, list] = {}   # (task, queue): the spans its episodes already counted
    for e in [*(st.get("hist") or []), *(st.get("open") or {}).values()]:
        if e.get("pending"):
            continue   # an urgent episode tracked before its escalation mark is not yet a queue wait
        end = min(float(e.get("end") or until), until)
        if end >= since and float(e["since"]) <= until:
            rule, why = f"queue:{e['queue']}", e["queue"]
            gaps = [(max(float(e["since"]), since), end)]
            if e.get("task") is not None:   # overlapping episodes of one task's wait on one queue count that time once
                done = seen.setdefault((e["task"], e["queue"]), [])
                for a, b in done:
                    gaps = _cut(gaps, a, b)
                done += gaps
            if e["queue"] in queuewait.URGENT_QUEUES:   # an urgent task's probe: its detached job, a landing, a clock
                for t, a, b in sorted(h for h in held if h[0] == e.get("task")):
                    gaps = _cut(gaps, a, b)   # cut out the held part: the task's own blocked or waiting row counts that time
                rule, why = _episode_wait(db, e, why) or (rule, why) if gaps else (rule, why)
            ep = [_row(rule, e.get("task"), "queue", lo, hi, why, "queue", n=0) for lo, hi in gaps]
            for r in [*(r for r in ep if r["minutes"]), *ep][:1]:   # one episode counts once, however many gaps, on a gap listed() keeps
                r["n"] = 1
            out += ep
    log = Path(db.path).parent / LOG
    for line in (log.read_text(errors="replace").splitlines() if log.is_file() else ()):
        try:
            rec = json.loads(line)
            ts, secs = float(rec["ts"]), float(rec.get("seconds") or 0)
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(rec, dict) and since <= ts <= until + secs:
            out.append(_row(str(rec["rule"]), rec.get("task"), "log", max(ts - secs, since), ts, str(rec.get("why") or ""),
                            str(rec.get("source") or "log")))
    return sorted(out, key=lambda r: -r["minutes"])


def append(db: DB, rule: str, task: int | None = None, seconds: float = 0, why: str = "", source: str = "cli") -> None:
    """One `blocklog.jsonl` line: time the harness or a worker lost to `rule` outside a task's blocked state."""
    with open(Path(db.path).parent / LOG, "a") as f:
        f.write(json.dumps({"ts": time.time(), "rule": rule, "task": task, "seconds": seconds, "why": why,
                            "source": source}) + "\n")


def _ordered(db: DB, tasks: list) -> set[int]:
    """The ids among `tasks` (task rows) that serve an open user order, are priority 1 or user-ordered."""
    owned = obligations.order_tasks(db)
    return {t["id"] for t in tasks if t["id"] in owned or int(t["priority"]) <= 1 or queuetrim.user_ordered(t)}


def _union_min(spans: list[tuple[float, float]]) -> float:
    total, edge = 0.0, 0.0
    for a, b in sorted(spans):
        total += max(0.0, b - max(a, edge))
        edge = max(edge, b)
    return total / 60


def window_share(db: DB, start: float, end: float, rs: list[dict] | None = None) -> dict:
    """{share, blocked_min, ordered_min} over [start, end] from the ledger's `rs` (rows() of that window): blocked
    minutes of ordered tasks over their wall minutes."""
    rs = rows(db, start, end) if rs is None else rs
    ended = sorted(unblock.ENDED)
    # Only tasks alive in the window have wall time there; tasks the ledger names are read too.
    alive = db.q(f"SELECT * FROM tasks WHERE created<? AND (updated>? OR status NOT IN ({','.join('?' * len(ended))}))",
                 (end, start, *ended))
    seen = {t["id"] for t in alive}
    alive += db.tasks_by_ids(r["task"] for r in rs if r["task"] not in seen).values()
    ordered = _ordered(db, alive)
    wall = sum(max(0.0, min(float(t["updated"] if t["status"] in unblock.ENDED else end), end)
                    - max(float(t["created"] or 0), start))
               for t in alive if t["id"] in ordered) / 60
    by: dict = {}
    safe: dict = {}
    dep: dict = {}
    for r in rs:
        if r["task"] in ordered and r["minutes"] and r["rule"] not in WORK:
            span = (max(r["start"], start), min(r["end"], end))
            by.setdefault(r["task"], []).append(span)
            if r["safety"] != "convenience":
                safe.setdefault(r["task"], []).append(span)
            elif r["rule"] == "dependency":
                dep.setdefault(r["task"], []).append(span)
    blocked = sum(_union_min(v) for v in by.values())
    held = sum(_union_min(v) for v in safe.values())   # time a safety gate also held counts as safety
    share = lambda m: round(m / wall, 4) if wall else 0.0
    return {"share": share(blocked), "blocked_min": round(blocked, 1), "ordered_min": round(wall, 1),
            "safety_share": share(held), "non_safety_share": share(blocked - held),
            # waits on another task stay inside non_safety_share; only their part of it is shown apart
            "dependency_share": share(sum(_union_min(v + safe.get(t, [])) - _union_min(safe.get(t, []))
                                          for t, v in dep.items()))}


def key_of(rule: str) -> str:
    """The one-word key `ttp blocked --done` takes: the rule id, else the rule's words joined by '-'."""
    m = rulecite._ID.search(rule)
    return m.group(0) if m else re.sub(r"[^a-z0-9]+", "-", rule.lower()).strip("-")[:40]


def by_rule(rs: list[dict], n: int = 10) -> list[dict]:
    """The n rules with the most minutes: {rule, key, minutes, count, safety, tasks}."""
    by: dict = {}
    for r in rs:
        e = by.setdefault(r["rule"], {"rule": r["rule"], "key": key_of(r["rule"]), "minutes": 0.0, "count": 0,
                                      "safety": r["safety"], "tasks": set()})
        e["minutes"] += r["minutes"]
        e["count"] += r.get("n", 1)
        e["tasks"] |= {r["task"]} if r["task"] is not None else set()
    return [{**e, "minutes": round(e["minutes"], 1), "tasks": sorted(e["tasks"])}
            for e in sorted(by.values(), key=lambda e: -e["minutes"])[:n]]


def daily_line(db: DB, now: float | None = None) -> str:
    now = time.time() if now is None else now
    rs = rows(db, now - 86400, now)
    s = window_share(db, now - 86400, now, rs)
    t = top(db, now, 3, rs=rs)
    opened, back = status(db, now, rs)
    return (f"Blocked time: {s['share'] * 100:.1f}% of ordered work (target {TARGET * 100:g}%); top: "
            + (", ".join(f"{e['rule']} {e['minutes']:g}m" for e in t) or "none")
            + f"; top blockers open: {len(opened)}, came back: {len(back)}"
            + f"; waits on other tasks {s['dependency_share'] * 100:.1f}% (inside the share)")


def top(db: DB, now: float | None = None, n: int = SHOWN, safety: bool = False, rs: list[dict] | None = None) -> list[dict]:
    """The day's n rules with the most minutes: the convenience ones (retire or rewrite them), or with `safety`
    the safety-gate ones, listed apart and never retire items."""
    now = time.time() if now is None else now
    rs = rows(db, now - 86400, now) if rs is None else rs
    return by_rule([r for r in listed(rs) if (r["safety"] != "convenience") == safety], n)


def listed(rs: list[dict]) -> list[dict]:
    """The rows a top-blockers list names: real blocked minutes, no work, planned window or dependency."""
    return [r for r in rs if r["minutes"] and r["rule"] not in NOT_TOP]


def done(db: DB, key: str, how: str) -> None:
    db.set_kv(DONE + key, {"how": how})


def status(db: DB, now: float, rs: list[dict] | None = None) -> tuple[list[dict], list[tuple[str, str]]]:
    """(the day's top convenience rules not yet done, [(key, how)] of done ones that held time again in the last day).
    A mark stays BACK_S, but a return that ended over a day ago is old news and lists its key no more."""
    marks = {r["key"][len(DONE):]: (r["ts"], json.loads(r["value"]).get("how", ""))
             for r in db.q("SELECT key, value, ts FROM kv WHERE key LIKE ? AND ts>=?", (DONE + "%", now - BACK_S))}
    opened = top(db, now, 50, rs=rs)
    back = []
    if marks:
        since = min(ts for ts, _ in marks.values())
        for r in listed(rows(db, since, now)):
            k = key_of(r["rule"])
            if (k in marks and r["safety"] == "convenience" and r["start"] > marks[k][0]
                    and r["end"] >= now - 86400):
                back.append((k, marks[k][1]))
                marks.pop(k)
    gone = {k for k, _ in back} | set(marks)
    return [e for e in opened if e["key"] not in gone], back


def digest_lines(db: DB, now: float | None = None) -> list[str]:
    """Course check lines: each top convenience blocker of the day until it is done, and each done one that came back."""
    now = time.time() if now is None else now
    opened, back = status(db, now)
    return [f"- top blocker {e['key']}: {e['rule']} held {', '.join(f'#{t}' for t in e['tasks'][:4]) or 'work'} for "
            f"{e['minutes']:g} min today; retire it (memory_forget / config_set / code task) or rewrite it, then "
            f"`ttp blocked --done {e['key']} --how \"<what>\"`" for e in opened[:SHOWN]] + \
           [f"- came back: {k} ({how} did not stop it)" for k, how in back[:SHOWN]]
