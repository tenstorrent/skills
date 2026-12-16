# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ttp stats --glm-share`: how much of a project's model time runs on GLM, and whether its quality holds.
Model-free: it reads the project's own runs, tasks, events, ledger and kv.

Share (report): every run started in the window, coordinator turns included, by role (ROLES: coordinator, a
worker run's task kind, device for device work (tierfloor.device_run), other for a run with no task) as
model-hours (wall time, started to ended or the window's end) and as runs. A run is on GLM when the model
that served its calls (served_model(): a mid-run swap's stand-in or the model the daemon records at run end,
else the last model its main-thread output.jsonl answers name) is a GLM model on the chat provider (route.TO):
the runs row keeps naming the asked-for model while the endpoint may have answered with another (a capacity
fallback).

Held off GLM (held): the runs of eligible kinds (code, work, question, harness) that ran on Claude in the
window, plus coordinator, plan and review runs, grouped by the rule that kept them there (KEEPERS: the user's
own rule, or a removable one), as model-hours and runs, with the share of the window's hours. A code run's
reason is its recorded code arm stay, any other run's the route entry's fallback (a lineage's misses, a
rerun) or the keep-core check run again on its task (glmwork.keeps_core), so a run that predates a rule is
named by today's rules; a run none of them explains is "unrecorded".

Quality per arm: each worker task (not a review) whose first worker run started in the window is in one arm
(arm_of; a GLM-arm task not one of whose runs a GLM model served — every run fell back for capacity — is in
neither arm): its glm_work arm (kv glm_work_arm:<id>: glm, or holdout = claude), else its code arm (kv
code_arm:<id>: glm, else claude), else glm when its first worker run was on GLM, else claude. Per arm: tasks,
done, failed, reopened (an explicit requeue after it ended), the first auto review's pass rate, fix rounds
(review fix hops) per reviewed task, bounces (a needs_opus fallback or a needs_deep hand-off), device incidents
on the arm's GLM runs (deviceab.incident_event) and tasks done per day. Beside them: Claude $/day (the ledger's
claude spend) and user corrections (correction.py's kv, kept 7 days): a correction names no task itself, so it
is a project count here, not per arm (the wave gate attributes it, below).

Wave gate (judge): the project's GLM arm (kv glm_work_arm arm glm, armed since its last re-arm) against its own
Claude baseline from the same period: its holdout tasks and the tasks off GLM whose first worker run started since
BASE_DAYS before its first arm record, counted only when their outcome (the first auto review's queue time, else
the end of their last run) falls in the GLM window being judged; with fewer than `min_window` (BASE_WINDOW_MIN)
reviewed ones there, the window reaches back only to the newest `min_window` reviewed outcomes. A review rule
that got stricter partway through then weighs on both arms alike. The verdict carries both first review pass
rates ("glm_pct", "base_pct") and the baseline window ("base_window": [from, to]). It
answers "worse" (roll the project back), "ok" (it may advance) or "wait" (hold the wave where it is). Every
setting is under `route.glm_work` (settings()); a signal is "worse by" the gap in the direction that hurts.
- Any device incident on a GLM run: "worse" at once, whatever the sample (a safety stop, not a statistic).
- Minimum sample: below `min_tasks` (MIN_TASKS) GLM tasks with an outcome (their first review decided, or ended
  with no review open) or `min_base` (BASE_MIN) baseline ones, "wait" with "not enough data", so noise on a small
  holdout neither advances nor rolls back a wave. The review signals also need `min_base` reviewed tasks in each
  arm; with fewer they are reported as not measured and gate nothing.
- Advance and rollback (GATED): first review pass rate and failed-or-reopened rate (points, `advance_pts`
  ADVANCE_PTS, `rollback_pts` ROLLBACK_PTS; the older `worse_pts` sets rollback_pts), fix rounds per reviewed
  task (rounds, `advance_rounds` ADVANCE_ROUNDS, `rollback_rounds` ROLLBACK_ROUNDS) and the bounce rate (points
  of tasks bounced to Opus or deep, `advance_bounce_pts` ADVANCE_BOUNCE_PTS, `rollback_bounce_pts`
  ROLLBACK_BOUNCE_PTS: a bounce still ends on Opus, so it costs time and money before quality, hence the wider
  margins). Worse by more than the rollback margin: "worse"; by more than the tighter advance margin: "wait".
- Advance only (HOLD_ONLY): the project's tasks done per day since the first arm record against the BASE_DAYS
  before it (a percent drop, `hold_done_pct` HOLD_DONE_PCT; needs `min_base` tasks before) and user corrections
  of GLM-arm work made while the flag was on (the rollout ledger's arm and rollback records, whole-flag ones
  too) in the last CORR_DAYS days: a correction counts only when its text or the reply before it names a task
  of the GLM arm (_named_tasks); one naming no task is the coordinator's own reading, which runs on Claude:
  reported as unattributed, never held on. More than `hold_corrections` HOLD_CORRECTIONS and a higher rate per
  task started than the project's own corrections of Claude-arm work. Both are per project and move with the user's
  own workload, so they hold a wave but never roll one back.
- glm_code (judge_code): the same judge over the code arm's own records (codearm.ARM_KV), on its three
  metrics alone: first review pass rate, bounce rate and tasks done per day.
- Reported only: Claude $/day and bad output by day (report()).
The verdict lists each signal ("signals": glm, base, worse_by, verdict ok | hold | worse | unmeasured).

Bad output by day (bad_output): each TT run's exit record (the chat bridge's stats, chatbridge.JUNK_PATTERNS
and the counters beside it) summed per home-zone day of its start: tool calls Claude Code rejected for bad
input, tool arguments that did not parse, answers with reasoning only, and answers holding junk; each with
its rate per answer (the answers the bridge scanned, usage.scanned) and the runs it hit. A run with no exit
record (still running, or killed) or from a bridge before these counters is not counted, never shown as clean. The daily review lists the last BAD_DAYS days.
"""
from __future__ import annotations

import bisect
import datetime
import json
import math
import re
import time
from collections import Counter
from pathlib import Path

from . import codearm, costlevers, glmassist, glmwait, modelquota, route, runclass, urgent
from .db import load_result
from .util import task_labels

DAY_S = 86400.0   # seconds per day: window lengths and per-day rates

ROLES = ("coordinator", "plan", "review", "code", "work", "question", "harness", "device", "other")
KINDS = ("plan", "review", "code", "work", "question", "harness")
ARM_KV = "glm_work_arm:"          # kv glm_work_arm:<task id>: {"arm": "glm" | "holdout", "why", "ts"}
CODE_ARM_KV = "code_arm:"         # codearm.ARM_KV
MIN_TASKS, BASE_DAYS, BASE_MIN = 25, 14, 10
BASE_WINDOW_MIN = 20   # reviewed Claude outcomes the same-period baseline holds before it reaches back further
ADVANCE_PTS, ROLLBACK_PTS = 5.0, 15.0
ADVANCE_ROUNDS, ROLLBACK_ROUNDS = 0.25, 0.5
ADVANCE_BOUNCE_PTS, ROLLBACK_BOUNCE_PTS = 10.0, 25.0
HOLD_DONE_PCT, HOLD_CORRECTIONS, CORR_DAYS = 25.0, 3, 7
WORSE_P = 0.05                    # the highest one-sided two-proportion p a "worse" verdict tolerates
MODEL_USED = "model_used"         # a run note's record of the model its session served
TAIL_BYTES = 262144               # the output.jsonl tail read for a run with no served-model record
# The wave gate's signals: (name, quality() key, higher is worse, advance setting, rollback setting,
# the arm counts that make the rate: (success keys, trials key), None for a signal that is no proportion).
GATED = (("first review pass rate", "first_pass_pct", False, "advance_pts", "rollback_pts",
          (("first_pass",), "reviewed")),
         ("failed or reopened rate", "bad_pct", True, "advance_pts", "rollback_pts",
          (("failed", "reopened"), "decided")),
         ("fix rounds per reviewed task", "fix_rounds_per_reviewed", True, "advance_rounds", "rollback_rounds", None),
         ("bounce rate", "bounce_pct", True, "advance_bounce_pts", "rollback_bounce_pts",
          (("bounces",), "tasks")))
CODE_METRICS = frozenset(("first review pass rate", "bounce rate", "tasks done per day"))
   # the glm_code flag gates on these alone (glmshare.judge_code): the code route's own quality, not the
   # work route's bad-output or fix-round signals
REVIEW_KEYS = ("first_pass_pct", "fix_rounds_per_reviewed")   # need min_base reviewed tasks in each arm
CHUNK = 500
BAD_KEYS = ("tool_input_errors", "args_unparsed", "args_repaired", "empty_content", "junk_responses")
# glmguard's fires, read from the run folder: guard_bounces are this project's GLM runs a guard refusal handed back to
# Opus (a HIT with a `back` refusal, the kind bounce_lines counts host-wide; plan, check and harness stops are not),
# shown as "guard hand-backs here"; guard_redirects are refusals the run was told the allowed way for and went on.
FIRE_KEYS = ("outward_drafts", "gate_stops", "guard_bounces", "guard_redirects")
LOOP_KEYS = {"loop_nudges": "nudges", "loop_stops": "stops"}   # chatbridge stats loop (the loop guard)
BAD_DAYS = 7
BOUNCE_RULES, BOUNCE_WHY_CHARS = 6, 90   # rules the guard-bounce line names, and each one's reason cut to this
HOURS_DP = 3   # decimal places the per-group model-hours are reported to


def served_model(model: str, note, run_dir=None) -> str:
    """The model that served a run's calls: its note's records (a mid-run swap's stand-in, or the model
    recorded at its end when the endpoint's fallback answered in its place), else the last model its
    output.jsonl names, else the model its runs row names. An endpoint that falls back for capacity
    serves another model while the row keeps naming the asked-for one."""
    from . import modelrank
    n = _note(note)
    got = str((n.get(modelrank.KEY) or {}).get("ran") or n.get(MODEL_USED) or "")
    return got or (_last_model(Path(run_dir) / "output.jsonl") if run_dir else "") or str(model or "")


def on_glm(provider, model: str, note, run_dir=None) -> bool:
    """The run ran on the chat provider with a GLM model: the one its note records as serving it (a
    mid-run swap's stand-in, or the model recorded at its end), else the last model its output.jsonl
    names, else the asked-for model its row names."""
    return provider == route.TO and "glm" in served_model(model, note, run_dir).lower()


def row_on_glm(r: dict) -> bool:
    """A runs row (note and dir) was served by a GLM model."""
    return on_glm(r.get("provider"), r.get("model"), r.get("note"), r.get("dir"))


def row_on_tt(r: dict) -> bool:
    """A runs row was served by its requested TT model, a recorded alternate or stand-in, not a core fallback."""
    from . import ctxfork, modelquota, modelrank
    if r.get("provider") != route.TO:
        return False
    asked = str(r.get("model") or "")
    served = served_model(asked, r.get("note"), r.get("dir"))
    standin_for = modelrank.ran(asked, r.get("note"))[1]
    core = lambda m: any(ctxfork.same_model(m, f) for f in ctxfork.FAMILIES)   # noqa: E731
    return bool(served) and not core(asked) and not core(served) and (
        served == asked or served == modelquota.served_by(r.get("note")) or bool(standin_for))


SERVED_FILE = "served-model.json"   # a run folder's record of the model its output.jsonl tail names


def record_served(model: str, note: dict, run_dir) -> None:
    """Record the model that served a chat run in its note, so judges never read its tail again: the last
    model its output.jsonl names when an endpoint that falls back for capacity served another model while the
    row keeps the asked-for one, else the session-reported or asked-for model."""
    m = _last_model(Path(run_dir) / "output.jsonl", keep=False)
    if m and m != str(model or "") and str(note.get(MODEL_USED) or model or "") == str(model or ""):
        note[MODEL_USED] = m   # the session-reported model was only the asked-for one
    elif not note.get(MODEL_USED) and model:
        note[MODEL_USED] = str(model)


def _last_model(path: Path, keep: bool = True) -> str:
    """The model the run's last main-thread answer names, from its output.jsonl tail (bounded: the last
    TAIL_BYTES); "" when it names none. A run that ended before its note recorded this keeps the answer in
    its folder's SERVED_FILE, keyed by the output's size and mtime, so each tail is read once across restarts."""
    try:
        st = path.stat()
    except OSError:
        return ""
    key, kept = [st.st_size, st.st_mtime], path.with_name(SERVED_FILE)
    try:
        hit = json.loads(kept.read_text())
        if hit.get("key") == key:
            return str(hit.get("model") or "")
    except (OSError, ValueError, AttributeError):
        pass
    out = ""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, st.st_size - TAIL_BYTES))
            for line in f.read().decode("utf-8", "replace").splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or ev.get("parent_tool_use_id"):
                    continue   # a subagent's turn names the subagent's model, not the run's
                m = ev.get("model")
                if not m and isinstance(ev.get("message"), dict):
                    m = ev["message"].get("model")
                if m and m != "<synthetic>":   # the CLI's own error and interrupt messages
                    out = str(m)
    except OSError:
        return ""
    try:
        if keep:   # a note that records it makes the file needless
            from .project import write_json
            write_json(kept, {"key": key, "model": out})
    except OSError:
        pass   # read again next time
    return out


def _note(raw) -> dict:
    try:
        v = json.loads(raw or "{}") if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def role_of(run: dict, task: dict | None, cfg: dict, cache: dict) -> str:
    if run.get("role") == "coordinator":
        return "coordinator"
    if not task:
        return "other"
    kind = str(task.get("kind") or "")
    if kind == "review":
        return "review"
    if task["id"] not in cache:
        from .tierfloor import device_run
        cache[task["id"]] = device_run(task, cfg)
    if cache[task["id"]]:
        return "device"
    return kind if kind in KINDS else "other"


def _worker_runs(db, ids) -> dict[int, list[dict]]:
    ids, out = sorted(ids), {}
    for i in range(0, len(ids), CHUNK):
        part = ids[i:i + CHUNK]
        for r in db.q(f"SELECT id, task, provider, model, status, started, ended, note, dir FROM runs WHERE role='worker' "
                      f"AND task IN ({','.join('?' * len(part))}) ORDER BY id", part):
            out.setdefault(r["task"], []).append(r)
    return out


def arm_records(db, prefix: str = ARM_KV) -> dict[int, dict]:
    """{task id: record} of the kv records under `prefix`."""
    out = {}
    for r in db.q("SELECT key, value FROM kv WHERE key LIKE ?", (f"{prefix}%",)):
        tail, rec = str(r["key"])[len(prefix):], _note(r["value"])
        if tail.isdigit() and rec.get("arm"):
            out[int(tail)] = rec
    return out


def arm_of(tid: int, runs: list[dict], work: dict, code: dict) -> str:
    """glm or claude (arm_of in the module doc)."""
    if tid in work:
        return "glm" if work[tid].get("arm") == "glm" else "claude"
    if tid in code:
        return "glm" if code[tid].get("arm") == "glm" else "claude"
    return "glm" if runs and row_on_tt(runs[0]) else "claude"   # a quota alternate's task is the TT arm's, never Claude's


def _reviews(db, since: float) -> dict[int, dict]:
    """{task id: {"first": done | failed | None, "at": the first deciding review's created time, "open": bool,
    "code_finding": the first failed review found a bug in the code (review_failure substantive or mixed)}}
    from its auto reviews created since `since`."""
    out: dict[int, dict] = {}
    for r in db.q("SELECT id, status, labels, created, result FROM tasks WHERE kind='review' AND labels LIKE '%\"auto_review:%' "
                  "AND created>=? ORDER BY id", (since,)):
        for lb in task_labels(r):
            if lb.startswith("auto_review:") and lb[12:].isdigit():
                v = out.setdefault(int(lb[12:]), {"first": None, "at": None, "open": False})
                if r["status"] in ("done", "failed") and v["first"] is None:
                    v["first"], v["at"] = r["status"], float(r["created"] or 0)
                    v["code_finding"] = (r["status"] == "failed"
                                         and load_result(r["result"]).get("review_failure") in ("substantive", "mixed"))
                v["open"] |= r["status"] not in ("done", "failed", "cancelled")
    return out


def probes_on_since(p) -> float:
    """When the glm_probes flag last turned on for `p`: its own setting's last change, else the last rollout
    change that took the flag from a level not covering `p`'s ring to one that does; 0 when none is recorded.
    A task made before then ran without the probe step, whatever its id's parity."""
    from . import configwho, rollout
    key = rollout.FLAGS["glm_probes"]["key"]
    if rollout.own_setting(p.raw_config(), key):
        rows = [r for r in configwho.history(p, key) if not r.get("refused") and "new" in r]
        return float(rows[-1]["ts"]) if rows else 0.0
    ring = rollout.ring_of(p.name)

    def covered(v) -> bool:
        return v in (0, 1, 2) and not isinstance(v, bool) and ring is not None and ring <= v
    return max((float(r.get("ts") or 0) for r in rollout.ledger("glm_probes")
                if r.get("kind") in ("set", "promote", "arm") and covered(r.get("to")) and not covered(r.get("from"))),
               default=0.0)


def probe_arms(ids, tasks: dict, reviews: dict, since: float = 0.0) -> dict:
    """The adversarial-probe A/B (codearm.probe_arm) over the GLM code tasks `ids` made since `since`, per arm: those with a first
    review, how many failed it, how many of those failed on a finding in the code (the share logic bugs make of the
    failures; the review's own `review_failure`, no model), and both as percents."""
    out = {a: {"reviewed": 0, "failed": 0, "code_findings": 0} for a in codearm.PROBE_ARMS}
    for t in ids:
        rv = reviews.get(t) or {}
        if (tasks.get(t) or {}).get("kind") != "code" or not rv.get("first") or float(tasks[t]["created"] or 0) < since:
            continue
        v = out[codearm.probe_arm(t)]
        v["reviewed"] += 1
        v["failed"] += rv["first"] == "failed"
        v["code_findings"] += bool(rv.get("code_finding"))
    for v in out.values():
        v["first_fail_pct"] = round(100.0 * v["failed"] / v["reviewed"], 1) if v["reviewed"] else None
        v["logic_bug_pct"] = round(100.0 * v["code_findings"] / v["failed"], 1) if v["failed"] else None
    return out


def _fix_rounds(db, since: float) -> dict[int, int]:
    """{root task id: review fix hops} of the review fixes created since `since` (chaincap's lineage)."""
    from . import chaincap
    out: dict[int, int] = {}
    for t in db.q("SELECT * FROM tasks WHERE kind!='review' AND created>=? AND "
                  "(labels LIKE '%\"review_fix:%' OR title LIKE '%fix review #%')", (since,)):
        if not chaincap.is_review_fix(t):
            continue
        cur, seen = t, set()
        while cur and cur["id"] not in seen and chaincap.is_review_fix(cur):
            seen.add(cur["id"])
            prev = chaincap.prev_of(cur)
            cur = db.task(prev) if prev is not None else None
        if cur:
            out[cur["id"]] = out.get(cur["id"], 0) + 1
    return out


def _incidents(db, cfg: dict, runs: list[dict], tasks: dict, until: float) -> int:
    """Runs of `runs` with a device incident during them or within deviceab.INCIDENT_AFTER_S after."""
    from . import deviceab
    if not runs:
        return 0
    lo = min(float(r["started"] or 0) for r in runs)
    kinds = sorted(deviceab.INCIDENT_KINDS)
    ev = db.q(f"SELECT id, ts, source, kind, text, data, task FROM events WHERE ts>=? AND ts<=? AND kind NOT LIKE "
              f"'device_ab%' AND (kind='observation' OR kind LIKE 'device%' OR kind LIKE 'broker%' OR kind IN "
              f"({','.join('?' * len(kinds))})) ORDER BY ts", (lo, until + deviceab.INCIDENT_AFTER_S, *kinds))
    ts, n, names = [float(e["ts"]) for e in ev], 0, {}
    for r in runs:
        t = tasks.get(r["task"]) or {}
        if r["task"] not in names:
            names[r["task"]] = deviceab.device_names(t, cfg)
        a = float(r["started"] or 0)
        b = float(r["ended"] or until) + deviceab.INCIDENT_AFTER_S
        n += any(deviceab.incident_event(e, r["task"], names[r["task"]], r["id"])
                 for e in ev[bisect.bisect_left(ts, a):bisect.bisect_right(ts, b)])
    return n


def quality(db, cfg: dict, tids, tasks: dict, runs: dict, reviews: dict, fixes: dict, requeued: set,
            days: float, until: float, fixed: dict | None = None, arm: str = "glm", mine=None, keeps=None,
            own_work: bool = False) -> dict:
    """One arm's quality over tasks `tids` (the module doc); a bounce `fixed` (rollout.fixed_stops) lists from
    before its fix went live is not counted: a task whose every bounce that is lands in q["not_counted"]. A
    task of the GLM arm that bounced and whose last run finished on the core provider keeps only its bounce
    count (a retry after GLM's own failed or reopened work still counts against GLM): its outcome is Opus's,
    not GLM's, so it moves none of the outcome metrics. A bounce that is our own fault counts against no arm:
    one of a task the router now keeps on core from its own words (glmwork.spec_keeps, a routing miss; its
    deep hand-back too; `keeps(task)`: a stay the code arm adds, its policy class) or of a run whose guard or advisor
    timed out (_infra_bounce). `mine(run)`: whether a run is the judged arm's (default: a TT model, GLM or an alternate);
    on the GLM arm a bounce or deep request counts only from such a run, and a task none of whose bounced runs is one
    is left out like a capacity fallback.
    `own_work`: a task counts for its outcome only if every run before its first review (all runs, with no review
    yet) is the arm's, so work another model wrote or finished is not scored against it; its bounce still counts."""
    from . import effort, glmwork, rollout
    mine = mine or row_on_tt
    q = {"tasks": 0, "done": 0, "failed": 0, "reopened": 0, "reviewed": 0, "first_pass": 0, "fix_rounds": 0,
         "bounces": 0, "decided": 0, "glm_runs": 0, "incidents": 0}
    glm_runs, q["not_counted"] = [], []
    for tid in tids:
        t = tasks.get(tid)
        if not t:
            continue
        rs, rv = runs.get(tid) or [], reviews.get(tid) or {}
        bounced = [r for r in rs if (_note(r["note"]).get(route.KEY) or {}).get("fallback") == route.BOUNCE]
        if arm == "glm" and rs and not any(mine(r) for r in (bounced or rs)):
            continue   # every bounced run (none bounced: every run) was served by another model, a capacity fallback
        bounced = [r for r in bounced if arm != "glm" or mine(r)]   # a bounce, or a deep request, is the arm's own run's
        wants = effort.wants_deep(t.get("result")) and (arm != "glm" or bool(rs) and mine(rs[-1]))
        kept = arm == "glm" and (bounced or wants) and (glmwork.spec_keeps(t, cfg, db) or keeps and keeps(t))   # a routing miss: the router keeps it on core now
        counted = [] if kept else [r for r in bounced if not _infra_bounce(r["dir"], r["task"])]
        finished_off = (arm == "glm" and bounced and not mine(rs[-1])
                        and (not rv.get("at") or float(bounced[0]["started"] or 0) < rv["at"]))   # Opus finished it before its first review
        if own_work:
            before = [r for r in rs if not rv.get("at") or float(r["started"] or 0) < rv["at"]]
            finished_off = finished_off or not (before and all(mine(r) for r in before))
        q["tasks"] += 1
        if not finished_off:
            q["done"] += t["status"] == "done"
            q["failed"] += t["status"] == "failed"
            q["reopened"] += tid in requeued
            if rv.get("first"):
                q["reviewed"] += 1
                q["first_pass"] += rv["first"] == "done"
                q["fix_rounds"] += fixes.get(tid, 0)
            q["decided"] += _outcome_at(t, rv, rs) is not None
        off = [f for r in counted if (f := rollout.not_counted(fixed or {}, r["id"], r["ended"] or r["started"]))]
        deep = wants and not kept
        q["not_counted"] += off if off and len(off) == len(counted) and not deep else []   # the task's bounce it took out
        q["bounces"] += len(off) < len(counted) or deep
        glm_runs += [r for r in rs if mine(r)]
    q["glm_runs"] = len(glm_runs)
    q["incidents"] = _incidents(db, cfg, glm_runs, tasks, until)
    rate = lambda a, b: round(100.0 * a / b, 1) if b else None   # noqa: E731
    q["first_pass_pct"] = rate(q["first_pass"], q["reviewed"])
    q["bad_pct"] = rate(q["failed"] + q["reopened"], q["decided"])
    q["fix_rounds_per_reviewed"] = round(q["fix_rounds"] / q["reviewed"], 2) if q["reviewed"] else None
    q["bounce_pct"] = rate(q["bounces"], q["tasks"])
    q["done_per_day"] = round(q["done"] / days, 2) if days > 0 else None
    return q


def _policy_keeps(p):
    """`keeps` for the code arm's tasks: whether the arm's policy-class check (codearm.policy_stay, the spec read with
    its named commit ranges' files) keeps a task on Claude now, in the project's own policy list."""
    from . import codearm, policyfiles
    policy = policyfiles.load(p.harness)
    return lambda t: bool(codearm.policy_stay(policy, policyfiles.with_range_paths(p.root, t),
                                              codearm.user_arm(p.db, t)[0]))


def _infra_bounce(run_dir, task=None) -> bool:
    """Whether a bounce of the run in `run_dir` (on task `task`) was the harness's own fault, which counts against no
    arm: its guard timed out (glmguard.TIMED_OUT), the guard refused a read-only command for naming the run's identity
    (glmguard.only_names_identity), an rm of a path the run may clear (glmguard.own_scratch_delete) or a write in the
    task's own worktree of another repository (glmguard.own_tree_write), or its last Opus advisor call timed out
    (glmassist.last_call_timed_out) and no guard refusal followed. A spec step the guard refuses keeps the task on
    core (glmwork.spec_keeps), so quality counts none of its bounces."""
    from . import glmassist, glmguard
    kind = glmguard.hit_kind(run_dir)
    return kind == glmguard.TIMED_OUT or bool(kind) and (glmguard.only_names_identity(run_dir)
                                                         or glmguard.own_scratch_delete(run_dir)
                                                         or task is not None and glmguard.own_tree_write(run_dir, task)) \
        or not kind and bool(run_dir) and glmassist.last_call_timed_out(run_dir)


def _requeued(db, since: float) -> set[int]:
    from .dispatchguard import REQUEUED
    return {int(r["task"]) for r in db.q("SELECT task, text FROM events WHERE kind=? AND ts>=? AND task IS NOT NULL",
                                         (REQUEUED, since))
            if " from done" in str(r["text"] or "") or " from failed" in str(r["text"] or "")}


# What keeps eligible work on Claude: the user's own rule (True: deep thinking, optimization or design, a run that
# talks to a person, a review or plan, the Claude holdout, outside text, an explicit pin or a bounce back for Opus)
# or a rule that is not (False).
CAPACITY_KEEPER = "GLM capacity fallback"
MIDRUN = "midrun_refusal"   # a run that started on GLM and fell back for capacity
WAIT_MATCH_S = 300   # a logged start wait this close to a run's start belongs to that run
KEEPERS = {"coordinator turn": True, "review": True, "plan": True, "deep": True, "needs_opus bounce": True,
           "design or optimization": True, "person": True, "person:reply_chat": True, "person:instruction": True,
           "person:conclusion": True, "holdout": True, "untrusted": True, "pin": True,
           "bounced": True, "device": True, "policy files": False, "lineage misses": False, "rerun after a fallback": False,
           "conclusion floor": False, "verdict wording": False, "retry": False, "urgent": False, "kind off the list": False,
           "unrecorded": False, "quota split": False, "fix round": False, CAPACITY_KEEPER: False}
SKIPS = ("wait_skipped_urgent", "wait_skipped_exempt")   # capacity causes where the start did not wait for GLM's window
CAPACITY = ("quota", "paced", "busy_wait_expired")   # route fallbacks for GLM having no room, not a rule keeping it off
LIMITED = ("rate_limit", "busy")   # the endpoint's own 429 or a held gate: GLM had no room for the run, read as capacity in the report only
_WHY = (("policy", "policy files"), ("lineage", "lineage misses"), ("needs opus", "needs_opus bounce"),
        ("needs_opus", "needs_opus bounce"), ("person", "person"), ("untrusted", "untrusted"),
        ("conclusion", "conclusion floor"), ("design", "design or optimization"), ("optim", "design or optimization"),
        ("verdict", "verdict wording"), ("deep", "deep"), ("retry", "retry"), ("urgent", "urgent"), ("pin", "pin"),
        ("device", "device"), ("bounced", "bounced"), ("holdout", "holdout"), ("user_ordered", "user-ordered"), ("fix round", "fix round"))


def _person(task: dict) -> str:
    """Which way a task reaches a person (the `person:` keeper names; old rows keep the bare "person"): a chat
    reply, an instruction to post or notify, else only a `conclusion:` line (which keeps nothing now)."""
    from . import codearm, glmwork
    if task.get("reply_chat"):
        return "person:reply_chat"
    if glmwork.PERSON.search(f"{task.get('title') or ''}\n{task.get('spec') or ''}"):
        return "person:instruction"
    return "person:conclusion" if codearm.CONCLUSION.search(str(task.get("spec") or "")) else ""


def _expired_waits(p, since: float) -> list[tuple]:
    """(task, started) of each start since `since` that waited for GLM and ended on its core model (glmwait.jsonl)."""
    out = []
    try:
        with open(Path(p.db.path).parent / glmwait.FILE) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("outcome") == "sonnet" and float(e.get("started") or 0) >= since - WAIT_MATCH_S:
                    out.append((e.get("task"), float(e["started"])))
    except OSError:
        pass
    return out


def capacity_cause(run: dict, ent: dict, task: dict | None, waits: list[tuple], cfg: dict) -> tuple[str, bool]:
    """(why a capacity-fallback run left GLM, whether its route entry recorded it). A run with no recorded
    cause is read back: it started on its routed provider and its entry names the fallback (MIDRUN), it ended
    a recorded wait (start_wait_expired), waited out the route's slot wait (waited_s: start_wait_expired),
    belongs to an urgent task (wait_skipped_urgent) or its window (glmwait.window at its start) ends past the
    wait bound (window_beyond_bound), else other. A back-fill cannot tell a user-ordered exemption or the flag
    off from `other`, nor a paced start with the quota exhausted (its reset is not kept), and window_beyond_bound hides an exempt start with a far window. A run that inherits an
    earlier run's route carries the fallback `rerun` or `escalated`, never one of CAPACITY, so none is here."""
    if ent.get("capacity_cause"):
        return str(ent["capacity_cause"]), True
    started = float(run.get("started") or 0)
    if _alt_served(ent):   # served by a listed alternate: it did not fall back
        return "quota_alternate", False
    if ent.get("to") and run.get("provider") == ent["to"]:
        return MIDRUN, False
    if ent.get("waited_s") is not None or any(t == run.get("task") and abs(s - started) < WAIT_MATCH_S for t, s in waits):
        return "start_wait_expired", False
    if urgent.is_urgent(task):
        return "wait_skipped_urgent", False
    beyond = glmwait.window(cfg, ent, started, started, live=False) > started + glmwait.max_s(cfg)
    return ("window_beyond_bound" if beyond else "other"), False


def room_at_start(run: dict, ent: dict) -> bool | None:
    """Whether GLM had room when a capacity-skip run started (True: the skip was not needed), None when it cannot
    be told. The entry's own `window_s` (glmwait.gate: seconds until GLM's window opened, 0 when open) decides;
    an older entry is read back from its quota record's `until` when the fallback was `quota`."""
    if ent.get("window_s") is not None:
        return float(ent["window_s"]) <= 0
    if ent.get("fallback") == "quota" and isinstance(ent.get(modelquota.KEY), dict):
        return float(ent[modelquota.KEY].get("until") or 0) <= float(run.get("started") or 0)
    return None


def _alt_served(ent: dict) -> bool:
    """Whether a listed quota alternate (modelquota record on the route entry) took the run: its fallback is none or
    the run's own end, never a fallback that started it on core (auth, flash, a cool-down)."""
    return bool(ent.get(modelquota.KEY)) and ent.get("fallback") in ("", None, "none", *route.RUN_CAUSES)


def _quota_alt_keeper(ent: dict) -> str:
    """The keeper of a run a listed quota alternate served instead of GLM (modelquota record on its route entry):
    the capacity fallback while GLM's bucket was empty or minute-capped, else `quota split` (GLM had room and the
    alternate had more); '' for a run with no such record."""
    alt = ent.get(modelquota.KEY)
    if not isinstance(alt, dict) or not _alt_served(ent):
        return ""
    return CAPACITY_KEEPER if float(alt.get("until") or 0) > 0 or alt.get("minute") else "quota split"


def keeper(p, cfg: dict, run: dict, task: dict | None, dev: dict) -> str:
    """The rule that kept a Claude run off GLM (KEEPERS' names, else the raw reason). A run that stayed on
    Claude for reaching a person is split by how (`_person`), also where today's rules would send it to GLM."""
    from . import glmwork
    if run.get("role") == "coordinator":
        return "coordinator turn"
    if not task:
        return "unrecorded"
    kind = str(task.get("kind") or "")
    if kind in ("plan", "review"):
        return kind
    if kind not in glmwork.KINDS:
        return "kind off the list"
    if role_of(run, task, cfg, dev) == "device":
        return "device"
    note = _note(run.get("note"))
    arm = note.get("code_arm") if isinstance(note.get("code_arm"), dict) else {}
    ent = note.get(route.KEY) if isinstance(note.get(route.KEY), dict) else {}
    why = str(arm.get("why") or "").lower()
    if arm.get("arm") == "glm" and why.startswith("coin at"):
        why = ""   # picked for GLM: "coin at holdout 0.1" names the coin, not the holdout arm; its route says why not
    if not why and ent.get("fallback") in (*CAPACITY, *LIMITED):
        return CAPACITY_KEEPER
    if not why and (named := _quota_alt_keeper(ent)):
        return named
    if not why and ent.get("fallback"):
        why = {"escalated": str(ent.get("escalated") or "escalated"), "rerun": "rerun after a fallback",
               route.BOUNCE: route.BOUNCE}.get(str(ent["fallback"]), "")
    if not why and ent.get("fallback") not in (None, "none", "rerun", route.ESCALATED, *CAPACITY):
        return f"route fallback: {ent['fallback']}"   # auth, down, busy, flash, a cool-down, a run's own end: the route's own words
    if not why:   # the rule the daemon recorded when no route took the run (route.core_why)
        why = str(note.get(route.CORE_WHY) or "").lower()
    if m := re.match(r"lineage of #(\d+)", why):   # an older follow-up: the rule that put its root on Claude
        why = str((p.db.kv(f"{CODE_ARM_KV}{m.group(1)}") or {}).get("why") or why).lower()
    if why.startswith("holdout:"):   # the work arm's "holdout: lineage of #N" is the holdout, not a lineage miss
        why = "holdout"
    if not why and (p.db.kv(f"{ARM_KV}{task['id']}") or {}).get("arm") == "holdout":
        why = "holdout"
    if not why and "conclusion_floor" in note:
        why = "conclusion"
    if not why:
        try:
            why = glmwork.keeps_core(p.db, cfg, task, str((note.get("pick") or {}).get("tier") or task.get("tier") or "standard"),
                                     None, {"by": "retry"} if (note.get("pick") or {}).get("by") == "retry" else None).lower()
        except Exception:   # in doubt, unnamed
            why = ""
    if why.startswith("rerun"):
        return "rerun after a fallback"
    if (not why or why.startswith("person")) and (how := _person(task)):
        return how
    return next((name for key, name in _WHY if key in why), why.split(":")[0][:40] or "unrecorded")


def held(p, since: float, now: float) -> dict:
    """The window's Claude runs of eligible kinds, coordinator, plan and review runs by keeping rule (the module doc)."""
    cfg, db = p.config(), p.db
    rows = db.q("SELECT id, task, role, provider, model, started, ended, note, dir FROM runs WHERE started>=? AND started<?",
                (since, now))
    tasks, dev, groups = db.tasks_by_ids((r["task"] for r in rows)), {}, {}
    total, waits = 0.0, _expired_waits(p, since)
    for r in rows:
        h = _run_h(r, now)
        total += h
        if row_on_glm(r):
            continue
        name = keeper(p, cfg, r, tasks.get(r["task"]), dev)
        g = groups.setdefault(name, {"runs": 0, "hours": 0.0, "tasks": set(), "user_rule": KEEPERS.get(name, False),
                                     "causes": {}})
        g["runs"] += 1
        g["hours"] += h
        if r["task"]:
            g["tasks"].add(r["task"])
        if name == CAPACITY_KEEPER:   # why each of these left GLM, with the part the route entry itself recorded
            note = _note(r.get("note"))
            why, kept = capacity_cause(r, note.get(route.KEY) if isinstance(note.get(route.KEY), dict) else {},
                                       tasks.get(r["task"]), waits, cfg)
            c = g["causes"].setdefault(why, {"runs": 0, "hours": 0.0, "recorded": 0})
            c["runs"] += 1
            c["hours"] += h
            c["recorded"] += kept
            if why in SKIPS:   # a skip's start-time room, recorded or read back: how many were not needed
                room = room_at_start(r, note.get(route.KEY) if isinstance(note.get(route.KEY), dict) else {})
                c.setdefault("room", {"checked": 0, "open": 0, "open_hours": 0.0})
                c["room"]["checked"] += room is not None
                c["room"]["open"] += bool(room)
                c["room"]["open_hours"] += h * bool(room)
    out = {k: {"runs": v["runs"], "hours": round(v["hours"], HOURS_DP), "tasks": len(v["tasks"]), "user_rule": v["user_rule"],
               "hour_pct": round(100.0 * v["hours"] / total, 1) if total else None,
               **({"causes": {c: {**x, "hours": round(x["hours"], HOURS_DP),
                                  **({"room": {**x["room"], "open_hours": round(x["room"]["open_hours"], HOURS_DP)}} if "room" in x else {})}
                              for c, x in sorted(
                   v["causes"].items(), key=lambda kv: -kv[1]["hours"])}} if v["causes"] else {})}
           for k, v in groups.items()}
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["hours"]))


def _hour_shares(p, since: float, now: float) -> dict:
    """{total, roles} shares plus the `rows` they were tallied from (report reuses them)."""
    db, cfg = p.db, p.config()
    rows = db.q("SELECT id, task, role, provider, model, started, ended, note, dir FROM runs WHERE started>=? AND started<?",
                (since, now))
    tasks = db.tasks_by_ids((r["task"] for r in rows))
    roles = {k: {"runs": 0, "glm_runs": 0, "hours": 0.0, "glm_hours": 0.0, "tt_hours": 0.0} for k in ROLES}
    dev: dict = {}
    for r in rows:
        v = roles[role_of(r, tasks.get(r["task"]), cfg, dev)]
        h = _run_h(r, now)
        g = row_on_glm(r)
        tt = row_on_tt(r)   # GLM or a quota alternate: the TT models
        # A GLM run's ask-Opus minutes (glmassist.py) count on the Claude side.
        adv = min(h, glmassist.hours(p.runs / str(r["id"]))) if (g or tt) and '"glm_assist"' in (r["note"] or "") else 0.0
        v["runs"] += 1
        v["glm_runs"] += g
        v["hours"] += h
        v["glm_hours"] += (h - adv) * g
        v["tt_hours"] += (h - adv) * tt
    total = {k: sum(v[k] for v in roles.values()) for k in ("runs", "glm_runs", "hours", "glm_hours", "tt_hours")}
    for v in (*roles.values(), total):
        for k in ("hours", "glm_hours", "tt_hours"):
            v[k] = round(v[k], 3)
        for out, num, den in (("tt_pct", "tt_hours", "hours"), ("hour_pct", "glm_hours", "hours"), ("run_pct", "glm_runs", "runs")):
            v[out] = round(100.0 * v[num] / v[den], 1) if v[den] else None
    return {"total": total, "roles": roles, "rows": rows}


# The share-drop watch (daemon.tt_share_watch): this project's TT-model share of model-hours over the last day
# against the 7 days before it. A drop is held against the baseline it fell from until the share is back to half of
# it, so a share that stays low keeps counting as a drop after the 7-day window has caught up with it.
DROP_KV = "tt_share_drop"
DROP_DAY_MIN_H = 4.0      # model-hours the last day needs before its share is judged
DROP_PRIOR_MIN_H = 20.0   # model-hours the 7 days before need for a baseline
DROP_PRIOR_MIN_PCT = 5.0   # a baseline share below this has no route worth guarding
DROP_RATIO = 0.5          # under this part of the baseline is a drop


def share_drop(p, now: float, held: dict | None = None) -> dict:
    """{day_pct, day_h, base_pct, since, drop}: whether this project's TT-model share fell under half its baseline
    (model-free). The baseline is the 7 days before the last day, or the held drop's own (`held`: the last result,
    while its drop stands). A day with too few model-hours changes nothing."""
    held = held if isinstance(held, dict) and held.get("drop") else {}
    day = _hour_shares(p, now - 86400, now)["total"]
    out = {"day_pct": day["tt_pct"], "day_h": day["hours"], "drop": False}
    if held:
        out.update(base_pct=held.get("base_pct"), since=held.get("since"))
    else:
        prior = _hour_shares(p, now - 8 * 86400, now - 86400)["total"]
        if prior["hours"] < DROP_PRIOR_MIN_H or (prior["tt_pct"] or 0) < DROP_PRIOR_MIN_PCT:
            return out
        out.update(base_pct=prior["tt_pct"], since=now)
    if day["hours"] < DROP_DAY_MIN_H:
        out["drop"] = bool(held)
        return out
    out["drop"] = (day["tt_pct"] or 0) < float(out["base_pct"] or 0) * DROP_RATIO
    return out


def drop_text(got: dict, project: str, rollbacks: list, narrowed: list, open_tasks: list[int], task: int | None) -> str:
    """The share-drop event: the numbers, then what holds the TT models back and who acts on it."""
    held = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(got.get("since") or 0)))
    lines = [f"TT-model share in {project} fell to {got['day_pct'] or 0:.1f}% of {got['day_h']:.1f} model-hours over "
             f"the last 24 h, from {got['base_pct']:.1f}% (baseline as of {held})."]
    if rollbacks:
        lines.append("Rolled back here: " + "; ".join(f"{f} {k} since "
                     + time.strftime("%m-%d %H:%M UTC", time.gmtime(float(r.get("ts") or 0)))
                     + f" ({str(r.get('why') or '')[:120]})" for f, k, r in rollbacks) + ".")
    if narrowed:
        lines.append("Narrowed here: " + "; ".join(
            f"{f} scope {s} since " + time.strftime("%m-%d %H:%M UTC", time.gmtime(ts)) for f, s, ts in narrowed) + ".")
    if open_tasks:
        lines.append("Open re-arm or restore tasks: " + ", ".join(f"#{t}" for t in open_tasks) + ".")
    elif rollbacks:
        lines.append("Re-arm tasks: queued by the daemon once a rollback is rollout.rearm_after_h old.")
    if task:
        lines.append(f"No rollback or narrowed scope explains it: task #{task} finds the cause and restores the share.")
    return " ".join(lines)


def pct_str(g: float, h: float) -> str:
    """A share as a percent string, or 'no runs' when the denominator is empty."""
    return f"{100.0 * g / h:.1f}%" if h else "no runs"


SHARE_PREFIX = "- GLM share"   # the line's identity: rollout collapses the section on it


def share_line(p, now: float, cfg: dict | None = None) -> str:
    """One digest line: this project's GLM share of model-hours over a fixed trailing window
    (coordinator.share_window_d days, whatever the wake's own span), every local project's, and the
    same share without one project (coordinator.share_exclude; unset: the largest contributor),
    so a wake needs no `ttp stats --glm-share` call for it."""
    from .project import DEFAULT_CONFIG
    c = ((cfg if cfg is not None else p.config()).get("coordinator") or DEFAULT_CONFIG["coordinator"])
    window = c.get("share_window_d")
    window_d = float(window) if isinstance(window, (int, float)) and window > 0 \
        else float(DEFAULT_CONFIG["coordinator"]["share_window_d"])
    since = now - window_d * DAY_S
    mine = _hour_shares(p, since, now)["total"]
    shares = {p.name: mine}
    dropped = []
    from .rollout import local_projects
    for name, q in local_projects().items():
        if name != p.name:
            try:
                shares[name] = _hour_shares(q, since, now)["total"]
            except Exception:
                dropped.append(name)
    hours = sum(v["hours"] for v in shares.values())
    glm = sum(v["glm_hours"] for v in shares.values())
    tt = sum(v["tt_hours"] for v in shares.values())
    named = str(c.get("share_exclude") or "")
    top = named if named in shares else max(shares, key=lambda n: shares[n]["hours"])
    without = [(k, v) for k, v in shares.items() if k != top]
    hours_wo = sum(v["hours"] for k, v in without)
    glm_wo = sum(v["glm_hours"] for k, v in without)

    return (f"{SHARE_PREFIX} of model-hours ({window_d:g} d): this project "
            f"{pct_str(mine['glm_hours'], mine['hours'])} of {mine['hours']:.1f}h; all projects "
            f"{pct_str(glm, hours)}; TT models (GLM and alternates) this project "
            f"{pct_str(mine['tt_hours'], mine['hours'])}, all projects {pct_str(tt, hours)}"
            + (f"; without {top} {pct_str(glm_wo, hours_wo)}" if without else "")
            + (f" ({len(dropped)} project(s) unreadable and left out)" if dropped else ""))


def report(p, since: float, now: float) -> dict:
    """The project's GLM share by role and quality per arm over [since, now) (the module doc)."""
    days, db, cfg = max(0.0, now - since) / DAY_S, p.db, p.config()
    tallies = _hour_shares(p, since, now)
    total, roles, rows = tallies["total"], tallies["roles"], tallies["rows"]
    tasks = db.tasks_by_ids((r["task"] for r in rows))
    work_ids = {t for t, x in tasks.items() if x.get("kind") != "review"}
    runs = _worker_runs(db, work_ids)
    firsts = {t for t in work_ids if runs.get(t) and since <= float(runs[t][0]["started"] or 0) < now}
    work, code = arm_records(db), arm_records(db, CODE_ARM_KV)
    by_arm: dict[str, list[int]] = {"glm": [], "claude": []}
    for t in sorted(firsts):
        by_arm[arm_of(t, runs[t], work, code)].append(t)
    ctx = (_reviews(db, since), _fix_rounds(db, since), _requeued(db, since))
    arms = {a: quality(db, cfg, ids, tasks, runs, *ctx, days, now, arm=a) for a, ids in by_arm.items()}
    usd = (db.one("SELECT SUM(usd) s FROM ledger WHERE provider='claude' AND ts>=? AND ts<?", (since, now)) or {}).get("s")
    from . import correction
    corr = [c for c in (db.kv(correction.KEY, []) or []) if isinstance(c, dict) and since <= float(c.get("ts") or 0) < now]
    return {"project": p.name, "since": since, "until": now, "days": days, "total": total, "roles": roles,
            "arms": arms, "probes": probe_arms(by_arm["glm"], tasks, ctx[0], probes_on_since(p)) if costlevers.lever_on(p, "glm_probes") else {}, "held": held(p, since, now), "claude_usd_per_day": round(float(usd or 0) / days, 2) if days > 0 else None,
            "corrections": {"n": len(corr), "per_arm": None,
                            "note": "a correction names no task, so it is counted per project; kept 7 days"},
            "bad_output": bad_output(p, rows), "bucket_empty": modelquota.empty_minutes(since, now), "bucket_why": modelquota.empty_why(since, now),
            "reviews_on_tt": [{"run": r["id"], "started": r["started"], "class": _note(r["note"]).get(runclass.KEY) or "-"}
                               for r in rows if (tasks.get(r["task"]) or {}).get("kind") == "review"
                               and row_on_tt(r)]}


def _bridge_of(p, r) -> dict | None:
    """A run's exit-record bridge stats ({} when it had none), None when it has no exit record yet."""
    d = Path(r["dir"]) if r["dir"] else p.runs / str(r["id"])
    from . import chatjob
    return chatjob.run_stats(d)


def guard_fires(d: Path) -> dict:
    """glmguard's fires in one run folder: outward posts it drafted, its gate stop or refusal-driven bounce, and
    the refusals it was redirected on and went on (glmguard.REFUSALS)."""
    from . import glmguard
    n = {k: 0 for k in FIRE_KEYS}
    for name in (glmguard.DRAFTS, glmguard.DRAFTS + ".sent"):
        try:
            n["outward_drafts"] += sum(1 for ln in (d / name).read_text().splitlines() if ln.strip())
        except OSError:
            pass
    try:
        hit = json.loads((d / glmguard.HIT).read_text())
    except (OSError, ValueError):
        hit = None
    refusals = glmguard.refusals(d)
    if isinstance(hit, dict):
        if hit.get("kind") == glmguard.GATE:
            n["gate_stops"] += 1
        elif any(r.get("back") for r in refusals):
            n["guard_bounces"] += 1
    n["guard_redirects"] = sum(1 for r in refusals if not r.get("back"))
    return n


def bad_output(p, rows) -> list[dict]:
    """The TT runs' bad output per home-zone day, oldest first (the module doc), with glmguard's fires
    (FIRE_KEYS), which count on every TT run, measured by the bridge or not."""
    from . import timefmt
    tz, days = timefmt.zone(p), {}
    for r in rows:
        if not row_on_tt(r):
            continue
        b = _bridge_of(p, r)
        fires = guard_fires(Path(r["dir"]) if r["dir"] else p.runs / str(r["id"]))
        scanned = (b or {}).get("usage", {}).get("scanned") if isinstance((b or {}).get("usage"), dict) else None
        day = datetime.datetime.fromtimestamp(float(r["started"] or 0), tz).strftime("%Y-%m-%d")
        if not isinstance(scanned, int):   # no exit record, or a bridge from before the counters: not measured
            if any(fires.values()):
                v = days.setdefault(day, _day(day))
                for k in FIRE_KEYS:
                    v[k] += fires[k]
            continue
        v = days.setdefault(day, _day(day))
        for k in FIRE_KEYS:
            v[k] += fires[k]
        bad = b.get("bad_output") if isinstance(b.get("bad_output"), dict) else {}
        n = {k: int(bad.get(k) or 0) for k in BAD_KEYS}
        loop = b.get("loop") if isinstance(b.get("loop"), dict) else {}
        n.update({k: int(loop.get(f) or 0) for k, f in LOOP_KEYS.items()})
        v["runs"] += 1
        v["answers"] += scanned
        v["runs_hit"] += any(n.values())
        for k in n:
            v[k] += n[k]
    for v in days.values():
        v["pct"] = {k: round(100.0 * v[k] / v["answers"], 2) if v["answers"] else None for k in BAD_KEYS}
    return [days[d] for d in sorted(days)]


def _day(day: str) -> dict:
    return {"day": day, "runs": 0, "answers": 0, "runs_hit": 0, **{k: 0 for k in (*BAD_KEYS, *LOOP_KEYS, *FIRE_KEYS)}}


def bad_lines(got: list[dict]) -> list[str]:
    """One line per day of bad_output's list."""
    pct = lambda v: "-" if v is None else f"{v:g}%"   # noqa: E731
    return [f"{v['day']}: {v['runs']} GLM runs, {v['answers']} answers; tool input errors {v['tool_input_errors']} "
            f"({pct(v['pct']['tool_input_errors'])}), args unparsed {v['args_unparsed']} ({pct(v['pct']['args_unparsed'])}, "
            f"mended {v['args_repaired']}), "
            f"reasoning-only {v['empty_content']} ({pct(v['pct']['empty_content'])}), junk {v['junk_responses']} "
            f"({pct(v['pct']['junk_responses'])}); loop nudges {v.get('loop_nudges', 0)}, loop stops "
            f"{v.get('loop_stops', 0)}; runs hit {v['runs_hit']}; outward drafts {v.get('outward_drafts', 0)}, "
            f"gate stops {v.get('gate_stops', 0)}, guard hand-backs here {v.get('guard_bounces', 0)}, "
            f"guard redirects {v.get('guard_redirects', 0)}" for v in got]


def daily_lines(p, now: float) -> list[str]:
    """The daily review's lines: the last BAD_DAYS days of bad_output, then the last day's empty quota buckets;
    [] with neither."""
    since = now - BAD_DAYS * 86400
    rows = p.db.q("SELECT id, task, role, provider, model, started, ended, note, dir FROM runs WHERE started>=? "
                  "AND started<?", (since, now))
    return bad_lines(bad_output(p, rows)) + empty_lines(modelquota.empty_minutes(now - modelquota.DAY_S, now),
                                                         modelquota.empty_why(now - modelquota.DAY_S, now))


def _run_h(r, now: float) -> float:
    """A run's hours up to now: an unfinished one counts until now."""
    return max(0.0, min(float(r["ended"] or now), now) - float(r["started"] or now)) / 3600


def guard_bounces(p, since: float, now: float, tz=None) -> list[dict]:
    """The project's runs on a TT model (route.TO: GLM or an alternate) started in [since, now) that a guard refusal
    sent back to Opus (a glmguard.REFUSALS record with `back`), oldest first: day (home zone of `tz`, else the
    project's), run, task, rule, why, and claude_h, the hours of the task's next run when Claude ran it."""
    from . import glmguard, timefmt
    tz = tz or timefmt.zone(p)
    out = []
    for r in p.db.q("SELECT id, task, provider, started, dir FROM runs WHERE started>=? AND started<? ORDER BY id",
                    (since, now)):
        if r["provider"] != route.TO:
            continue
        back = [x for x in glmguard.refusals(Path(r["dir"]) if r["dir"] else p.runs / str(r["id"])) if x.get("back")]
        if not back:
            continue
        nxt = p.db.one("SELECT provider, started, ended FROM runs WHERE task=? AND id>? ORDER BY id LIMIT 1",
                       (r["task"], r["id"])) if r["task"] else None
        claude_h = _run_h(nxt, now) if nxt and nxt["provider"] == "claude" else 0.0
        out.append({"day": datetime.datetime.fromtimestamp(float(r["started"] or 0), tz).strftime("%Y-%m-%d"),
                    "run": r["id"], "task": r["task"], "rule": str(back[-1].get("rule") or "-"),
                    "why": str(back[-1].get("why") or "-"), "claude_h": claude_h})
    return out


def bounce_lines(p, now: float, days: int = BAD_DAYS) -> list[str]:
    """Guard bounces of every project on this host (rollout.local_projects, read only, each from its own records),
    one line per home-zone calendar day of the last `days`, today's included (zero days too, for the trend): the total, per project and the
    model-hours moved to Claude; then the refusals by rule and reason, worst first. [] with no bounce."""
    from . import timefmt
    from .rollout import local_projects
    tz = timefmt.zone(p)
    today = datetime.datetime.fromtimestamp(now, tz).date()
    shown = [(today - datetime.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    since = datetime.datetime.combine(today - datetime.timedelta(days=days - 1), datetime.time(), tz).timestamp()
    got, dropped = {p.name: guard_bounces(p, since, now, tz)}, []
    for name, q in local_projects().items():
        if name != p.name:
            try:
                got[name] = guard_bounces(q, since, now, tz)
            except Exception:
                dropped.append(name)
    rows = [(n, b) for n, bs in got.items() for b in bs]
    if not rows:
        return []
    lines = []
    for day in shown:
        on = [(n, b) for n, b in rows if b["day"] == day]
        per = Counter(n for n, _ in on)
        lines.append(f"{day}: {len(on)} guard bounce{'' if len(on) == 1 else 's'}"
                     + (" (" + ", ".join(f"{n} {c}" for n, c in per.most_common()) + ")" if on else "")
                     + f", {sum(b['claude_h'] for _, b in on):.1f} model-h moved to Claude")
    by = Counter(b["rule"] for _, b in rows)
    lines.append("by rule, worst first (its commonest reason): " + "; ".join(
        f"{rule} {c} ({_top_why(rows, rule)})" for rule, c in by.most_common(BOUNCE_RULES))
        + (f"; {len(by) - BOUNCE_RULES} more rule(s)" if len(by) > BOUNCE_RULES else ""))
    if dropped:
        lines.append(f"{len(dropped)} project(s) unreadable and left out: {', '.join(sorted(dropped))}")
    return lines


def _top_why(rows, rule: str) -> str:
    """The rule's commonest refusal reason, up to its first ': ' (the path or command it named), so one reason groups
    across the commands it refused."""
    why, n = Counter(b["why"].split(": ")[0] for _, b in rows if b["rule"] == rule).most_common(1)[0]
    return f"{why[:BOUNCE_WHY_CHARS]}{'...' if len(why) > BOUNCE_WHY_CHARS else ''} x{n}"


def empty_lines(got: dict, why: dict | None = None) -> list[str]:
    """One line per model of modelquota.empty_minutes: the UTC hours its quota bucket was empty, in minutes, then
    (empty_why) the limit that emptied it, since when, and its reset."""
    hour = lambda h: f"{datetime.datetime.fromtimestamp(h, datetime.timezone.utc):%m-%d %H}h"   # noqa: E731
    clock = lambda t: f"{datetime.datetime.fromtimestamp(t, datetime.timezone.utc):%m-%d %H:%M}"   # noqa: E731
    return [f"quota bucket of {m} empty (min per UTC hour): " + ", ".join(f"{hour(h)} {v:g}" for h, v in sorted(hs.items()))
            + (f"; {modelquota.limit_name(*why[m][:2])} reached {clock(why[m][2])} UTC, resets {clock(why[m][4])} UTC"
               if m in (why or {}) else "")
            for m, hs in sorted(got.items()) if hs]


def text(s: dict) -> str:
    t = s["total"]
    pct = lambda v: "-" if v is None else f"{v:g}%"   # noqa: E731
    lines = [f"{s['project']}: GLM {pct(t['hour_pct'])} of {t['hours']:.1f} model-h, {pct(t['run_pct'])} of "
             f"{t['runs']} runs ({s['days']:g} d); TT models (GLM and alternates) {pct(t.get('tt_pct'))} of the hours"]
    parts = [f"{k} {pct(v['hour_pct'])} of {v['hours']:.1f}h" for k, v in s["roles"].items() if v["runs"]]
    if parts:
        lines.append("  GLM share of hours by role: " + "; ".join(parts))
    if s.get("held"):
        lines.append("  held off GLM by rule (model-h, runs; * = the user's own rule):")
        for k, v in s["held"].items():
            lines.append(f"    {k}{'*' if v['user_rule'] else ''}: {v['hours']:.2f} h ({pct(v['hour_pct'])} of the window), {v['runs']} runs")
            for c, x in v.get("causes", {}).items():
                lines.append(f"      {c}: {x['hours']:.2f} h, {x['runs']} runs ({x['recorded']} recorded, {x['runs'] - x['recorded']} read back)")
                if r := x.get("room"):   # a skip's start-time check: GLM had room, so the skip was not needed
                    lines.append(f"        GLM had room at the start (skip not needed): {r['open']} of {r['checked']} checked "
                                 f"({r['open_hours']:.2f} h); {x['runs'] - r['checked']} could not be told")
            if any(x["runs"] > x["recorded"] for x in v.get("causes", {}).values()):
                lines.append("      read back: wait_skipped_exempt and wait_off count as other; an exempt start with a far "
                             "window counts as window_beyond_bound; a paced start with the quota exhausted counts as other; no run inherits a capacity route (a rerun is its own rule); "
                             "wait_skipped_urgent is judged by the task's priority now, not at its start; "
                             "quota_alternate is a run a listed alternate served, not a fallback")
    for a, q in s["arms"].items():
        lines.append(f"  {a}: {q['tasks']} tasks, {q['done']} done ({q['done_per_day'] or 0:g}/day), {q['failed']} failed, "
                     f"{q['reopened']} reopened, first review passed {pct(q['first_pass_pct'])} of {q['reviewed']}, "
                     f"fix rounds/reviewed {q['fix_rounds_per_reviewed'] if q['fix_rounds_per_reviewed'] is not None else '-'}, "
                     f"{q['bounces']} bounced, {q['incidents']} device incidents on GLM runs")
    for a, v in (s.get("probes") or {}).items():
        if v["reviewed"]:
            lines.append(f"  GLM code probes {a}: first review failed {pct(v['first_fail_pct'])} of {v['reviewed']}, "
                         f"{pct(v['logic_bug_pct'])} of the failures on a code finding")
    lines.append(f"  Claude ${s['claude_usd_per_day'] or 0:.2f}/day; user corrections {s['corrections']['n']} "
                 "(per project: a correction names no task)")
    if (rv := s.get("reviews_on_tt")):
        last = max(rv, key=lambda x: x["started"])
        lines.append(f"  reviews on TT models: {len(rv)}, newest {datetime.datetime.fromtimestamp(last['started']):%Y-%m-%d} "
                     f"(run class {last['class']})")
    if s.get("bad_output"):
        lines.append("  TT bad output by day (rate per answer):")
        lines += [f"    {x}" for x in bad_lines(s["bad_output"])]
    lines += [f"  {x}" for x in empty_lines(s.get("bucket_empty") or {}, s.get("bucket_why") or {})]
    return "\n".join(lines)


def settings(cfg: dict) -> dict:
    """The wave gate's sample minimums and margins: route.glm_work's own values, else the defaults (module doc)."""
    raw = ((cfg.get("route") or {}).get("glm_work")) if isinstance(cfg.get("route"), dict) else None
    raw = raw if isinstance(raw, dict) else {}
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0   # noqa: E731
    got = lambda k, d: type(d)(raw[k]) if num(raw.get(k)) else d   # noqa: E731
    return {"min_tasks": got("min_tasks", MIN_TASKS), "min_base": got("min_base", BASE_MIN),
            "min_window": got("min_window", BASE_WINDOW_MIN),
            "advance_pts": got("advance_pts", ADVANCE_PTS),
            "rollback_pts": got("rollback_pts", got("worse_pts", ROLLBACK_PTS)),
            "advance_rounds": got("advance_rounds", ADVANCE_ROUNDS),
            "rollback_rounds": got("rollback_rounds", ROLLBACK_ROUNDS),
            "advance_bounce_pts": got("advance_bounce_pts", ADVANCE_BOUNCE_PTS),
            "rollback_bounce_pts": got("rollback_bounce_pts", ROLLBACK_BOUNCE_PTS),
            "hold_done_pct": got("hold_done_pct", HOLD_DONE_PCT),
            "hold_corrections": got("hold_corrections", HOLD_CORRECTIONS),
            "worse_p": got("worse_p", WORSE_P)}


def _first_runs(db, lo: float, hi: float) -> set[int]:
    """Tasks whose first worker run started in [lo, hi)."""
    return {r["task"] for r in db.q("SELECT task, MIN(started) s FROM runs WHERE role='worker' AND task IS NOT NULL "
                                    "GROUP BY task HAVING s>=? AND s<?", (lo, hi))}


def _outcome_at(t: dict | None, rv: dict, rs: list[dict]) -> float | None:
    """When a task's outcome fell: its first auto review's created time, else (ended with no review open) the end
    of its last worker run, else its last update; None while it has none."""
    if rv.get("first"):
        return rv.get("at")
    if t and t["status"] in ("done", "failed") and not rv.get("open"):
        ends = [float(r["ended"]) for r in rs if r["ended"]]
        return max(ends) if ends else float(t.get("updated") or 0)
    return None


def base_window(cand, tasks: dict, runs: dict, reviews: dict, w0: float, floor: float, need: int) -> tuple:
    """(baseline task ids, window start): the Claude candidates whose outcome fell from w0 on, the GLM window's
    start; with fewer than `need` reviewed ones there, from the newest `need` reviewed outcomes' oldest (never
    before `floor`)."""
    at = {t: x for t in cand if (x := _outcome_at(tasks.get(t), reviews.get(t) or {}, runs.get(t) or [])) is not None}
    rev = sorted((at[t] for t in at if (reviews.get(t) or {}).get("first")), reverse=True)
    if sum(x >= w0 for x in rev) >= need:
        lo = w0
    else:
        lo = max(floor, rev[need - 1]) if len(rev) >= need else floor
    return [t for t in cand if t in at and at[t] >= lo], lo


def _on_spans(key: str, flags: tuple, t0: float, lo: float, now: float, own: bool = False) -> list[tuple[float, float]]:
    """The stretches of [lo, now] the flag was on for `key` (a project, or project:model): from the first arm
    record `t0` to a rollback of this project or of the whole flag in the rollout ledger, or a whole-flag set or
    promote that leaves it off here, and again from the re-arm that ends it (the project's own, or the whole
    flag's unfreeze or a set that turns it on); a whole-flag arm that leaves it off here opens none. `own`: the
    project's own setting keeps the flag on, so no whole-flag level leaves it off here."""
    from . import rollout
    cfg, project = rollout.settings(), key.split(":")[0]

    def off_here(to) -> bool:   # a flag level that does not cover this project (auto: left to its waves)
        ring = rollout.ring_of(project, cfg)
        return not own and (ring is None or to == rollout.OFF or to in (0, 1, 2) and ring > to)

    ev = []
    for f in flags:
        for r in rollout.ledger(f):
            kind = r.get("kind")
            if not r.get("ts"):
                continue
            if kind in ("set", "promote", "arm") and "to" in r:
                if kind == "arm" and off_here(r["to"]):
                    continue
                kind = "rollback" if off_here(r["to"]) else "arm"
            if kind in ("rollback", "arm") or kind in ("project_rollback", "project_arm") and rollout._key(r) == key:
                ev.append((float(r["ts"]), kind))
    ev.sort(key=lambda e: e[0])   # stable: records of one timestamp keep their ledger order
    spans, start, down = [], t0, set()
    for ts, op in ev:
        was_on = not down
        who = "project" if op.startswith("project") else "flag"
        down = down | {who} if op.endswith("rollback") else down - {who}
        if was_on and down:
            spans.append((start, ts))
        elif not was_on and not down:
            start = ts
    spans = spans + [(start, now)] if not down else spans
    return [(max(a, lo), min(b, now)) for a, b in spans if min(b, now) > max(a, lo)]


def _named_tasks(db, rows: list[dict]) -> list[set[int]]:
    """Per correction, the task ids its text or the reply before it (the last outbound message of its chat) names."""
    from . import correction
    out = []
    for c in rows:
        m = db.one("SELECT ts, chat, text FROM messages WHERE id=?", (int(c["msg"]),)) if str(c.get("msg")).isdigit() else None
        prev = m and db.one("SELECT text FROM messages WHERE direction='out' AND ts<? AND (chat=? OR chat IS NULL) "
                            "ORDER BY ts DESC, id DESC LIMIT 1", (m["ts"], m["chat"]))
        cited = correction._cited(db, [m, prev or {}]).get(m["chat"], ()) if m else ()   # a bare #N that is a message
        out.append({int(a[1:]) for a in correction.anchors(f"{m['text']} {(prev or {}).get('text', '')}", cited)
                    if a.startswith("#")} if m else set())
    return out


def corrections_split(db, spans: list, lo: float, now: float) -> dict:
    """The user corrections made in [lo, now) of the GLM arm's work while the flag was on (`spans`, _on_spans) and
    of the Claude arm's, each per task the arm started in that window. A correction is of GLM's work when its text
    or the reply before it names a task of the GLM arm, else of Claude's when it names a Claude-arm task (review
    tasks count on neither side, as `began` leaves them out); one that names no task is the coordinator's own
    reading: counted apart as `unattributed`, never held on."""
    from . import correction
    rows = sorted((c for c in (db.kv(correction.KEY, []) or []) if isinstance(c, dict) and lo <= float(c.get("ts") or 0) < now),
                  key=lambda c: float(c["ts"]))
    named, started = _named_tasks(db, rows), _first_runs(db, lo, now)
    seen = started | set().union(*named)
    tasks, runs = db.tasks_by_ids(seen), _worker_runs(db, seen)
    work, code = arm_records(db), arm_records(db, CODE_ARM_KV)
    arm = lambda t: arm_of(t, runs[t], work, code)   # noqa: E731
    counted = lambda t: t in runs and (tasks.get(t) or {}).get("kind") != "review"   # noqa: E731
    arms = [{arm(t) for t in ids if counted(t)} or {None} for ids in named]   # a correction naming both counts for each
    began = Counter(arm(t) for t in started if counted(t))
    on = [a for c, a in zip(rows, arms) if any(x <= float(c["ts"]) < y for x, y in spans)]
    n = lambda who, of: sum(who in a for a in of)   # noqa: E731
    return {"on": n("glm", on), "unattributed": n(None, on), "glm_rate": n("glm", on) / max(began["glm"], 1),
            "claude_rate": n("claude", arms) / max(began["claude"], 1)}


def _worse_p(g: dict, b: dict, counts: tuple) -> float | None:
    """The one-sided two-proportion z-test p-value that the GLM arm's rate is the worse one (None when
    the counts make no test); `counts`: (success keys, trials key) of the quality dicts."""
    gn, bn = int(g[counts[1]]), int(b[counts[1]])
    if not gn or not bn:
        return None
    gs, bs = sum(int(g[k]) for k in counts[0]), sum(int(b[k]) for k in counts[0])
    pool = (gs + bs) / (gn + bn)
    if not 0 < pool < 1:   # no spread to test (or counts past their trials: failed and reopened both)
        return None
    se = (pool * (1 - pool) * (1.0 / gn + 1.0 / bn)) ** 0.5
    # The continuity correction: a wave rolls back on a real gap, not on a small-sample tail
    z = (abs(gs / gn - bs / bn) - 0.5 * (1.0 / gn + 1.0 / bn)) / se
    return 0.5 * math.erfc(z / math.sqrt(2))


def signals(g: dict, b: dict, before: dict, after: dict, corrections: dict, st: dict) -> list[dict]:
    """Each wave-gate signal (module doc): the GLM arm `g` against the baseline `b`, the project's throughput
    `after` its first arm record against `before`, and the user corrections made while the flag was on
    (corrections_split); verdict ok | hold | worse | unmeasured."""
    out = []
    for name, key, up, adv, back, counts in GATED:
        gv, bv = g.get(key), b.get(key)
        few = key in REVIEW_KEYS and min(g["reviewed"], b["reviewed"]) < st["min_base"]
        if gv is None or bv is None or few:
            out.append({"signal": name, "glm": gv, "base": bv, "worse_by": None, "verdict": "unmeasured"})
            continue
        by = round((gv - bv) if up else (bv - gv), 2)
        p = _worse_p(g, b, counts) if counts else None   # a gap past the rollback margin is noise unless the test says otherwise
        sig = {"signal": name, "glm": gv, "base": bv, "worse_by": by, "advance": st[adv], "rollback": st[back],
               "verdict": "worse" if by > st[back] and (p is None or p <= st["worse_p"])
               else "hold" if by > st[adv] else "ok"}
        if p is not None:
            sig["p"] = round(p, 4)
        out.append(sig)
    bd, ad = before.get("done_per_day"), after.get("done_per_day")
    if before["decided"] < st["min_base"] or not bd or ad is None:
        out.append({"signal": "tasks done per day", "glm": ad, "base": bd, "worse_by": None, "verdict": "unmeasured"})
    else:
        by = round(100.0 * (bd - ad) / bd, 1)
        out.append({"signal": "tasks done per day", "glm": ad, "base": bd, "worse_by": by, "advance": st["hold_done_pct"],
                    "verdict": "hold" if by > st["hold_done_pct"] else "ok"})
    c = corrections["on"]
    out.append({"signal": "user corrections", "glm": c, "base": corrections["claude_rate"], "worse_by": None,
                "unattributed": corrections["unattributed"], "advance": st["hold_corrections"],
                "glm_rate": corrections["glm_rate"],
                "verdict": "hold" if c > st["hold_corrections"] and corrections["glm_rate"] > corrections["claude_rate"]
                else "ok"})
    return out


def _rate_txt(v) -> str:
    """A rate for a why line: '-' when unmeasured."""
    return "-" if v is None else f"{v:g}"


def _says(s: dict, who: str = "GLM") -> str:
    """One signal for a why line: the arm's value (`who` names the arm), the baseline's and the margin it is held
    to; a signal past a margin names that margin, a passing one says so plainly (never "worse by -20.6")."""
    if s["signal"] == "user corrections":
        return (f"user corrections of {who} work while on {s['glm']} in {CORR_DAYS} days ({s['glm_rate']:.2f} per {who} task, "
                f"Claude work {s['base']:.2f} per task; {s['unattributed']} name no task and never hold; "
                f"holds above {_rate_txt(s['advance'])})")
    head = f"{s['signal']} {who} {_rate_txt(s['glm'])} vs Claude {_rate_txt(s['base'])}"
    by, v = s["worse_by"], s["verdict"]
    if by is None:
        return f"{head} (too few outcomes to compare yet)"
    unit = "%" if s["signal"] == "tasks done per day" else ""
    if v in ("worse", "hold"):
        kind, margin = ("rollback", s.get("rollback")) if v == "worse" else ("advance", s["advance"])
        return f"{head}, worse by {_rate_txt(by)}{unit}, past the {kind} margin of {_rate_txt(margin)}{unit}"
    if not by:
        return f"{head}, level, within the margins"
    return f"{head}, {'better' if by < 0 else 'worse'} by {_rate_txt(abs(by))}{unit}, within the margins"


def _failing_first(sig: list[dict]) -> list[dict]:
    """The signals past a margin first (rollback, then advance), the rest in gate order."""
    rank = {"worse": 0, "hold": 1}
    return sorted(sig, key=lambda s: rank.get(s["verdict"], 2))


def judge(p, cfg: dict, now: float) -> dict:
    """{"state": "ok" | "worse" | "wait", "why", "n", "signals"}: the project's GLM arm against its own Claude
    baseline (the module doc); n is the GLM tasks with an outcome. Only GLM-served tasks count, plus those the
    GLM route bounced to Claude; a quota alternate's are judge_quota's, other Claude fallbacks are left out."""
    return _judge_arms(p, cfg, now, False)


def judge_code(p, cfg: dict, now: float) -> dict:
    """The glm_code flag's judge: the project's code-arm tasks (codearm's records) against its own Claude
    baseline on the metrics the flag owns: first review pass rate, bounce rate and tasks done per day. It waits
    where the GLM work route covers the project: that route decides its code tasks (codearm.settings) and
    glm_work's judge judges them."""
    from . import glmwork
    if glmwork.settings(glmwork.ring_gate(dict(cfg), getattr(p, "name", ""), p.raw_config())):
        return {"state": "wait", "why": "glm_work covers the code tasks here: its judge judges them", "n": 0,
                "signals": []}
    return _judge_arms(p, cfg, now, True)


def judge_quota(p, cfg: dict, now: float) -> dict:
    """The glm_quota_alt wave judge: each quota alternate's tasks in this project (first run there) against its own
    Claude baseline; the worst alternate's verdict, naming it in `model` (rollout rolls back `<project>:<model>`)."""
    alts: dict[str, dict] = {}
    for r in p.db.q("SELECT task, started, note FROM runs WHERE role='worker' AND task IS NOT NULL "
                    "AND note LIKE ? ORDER BY id", (f'%"{modelquota.KEY}"%',)):
        to = modelquota.served_by(r["note"])
        if to and not any(r["task"] in a for a in alts.values()):
            alts.setdefault(to, {})[r["task"]] = {"arm": "glm", "ts": r["started"]}
    skip, off = {t for r in alts.values() for t in r}, modelquota.rolled_back_models(getattr(p, "name", ""))
    rank = {"worse": 0, "wait": 1, "ok": 2}
    got = [{**v, "why": f"alternate {m}: {v['why']}", "model": m}
           for m, r in sorted(alts.items()) if m not in off for v in [_judge_arms(p, cfg, now, False, (m, r, skip))]]
    return min(got, key=lambda v: rank.get(v["state"], 1), default={
        "state": "wait", "why": "not enough data: no runs on a quota alternate yet", "n": 0, "signals": []})


def _judge_arms(p, cfg: dict, now: float, code: bool, alt: tuple | None = None) -> dict:
    """The wave gate judge shared by glm_work and glm_code (`code`: the code arm's records, a baseline of code
    tasks and CODE_METRICS alone) and glm_quota_alt (`alt`: (model, its tasks' records, every alternate task, kept
    out of the baseline))."""
    from . import deviceplan, glmwork, modelrank, rollout
    db, st = p.db, settings(cfg)
    recs = alt[1] if alt else arm_records(db, CODE_ARM_KV if code else ARM_KV)
    if not recs:
        return {"state": "wait", "why": f"not enough data: no {'glm_code' if code else 'glm_work'} arm records yet",
                "n": 0, "signals": []}
    t0 = min(float(r.get("ts") or now) for r in recs.values())
    since = t0 - BASE_DAYS * 86400
    pre, post = _first_runs(db, since, t0), _first_runs(db, t0, now)
    ids = set(recs) | pre | post
    tasks, runs = db.tasks_by_ids(ids), _worker_runs(db, ids)
    work = lambda ts: [t for t in ts if (tasks.get(t) or {}).get("kind") != "review"]   # noqa: E731
    armed = rollout.armed_at(f"{getattr(p, 'name', '')}:{alt[0]}", modelquota.FLAG) if alt else \
        rollout.armed_at(getattr(p, "name", ""), "glm_work", "glm_code")   # a re-arm starts a new window
    device = lambda t: deviceplan.device(tasks.get(t) or {}, cfg)   # noqa: E731
    glm = [t for t, r in recs.items() if r.get("arm") == "glm" and float(r.get("ts") or now) >= armed]
    if not alt:   # a task a quota alternate served is that alternate's (judge_quota), never GLM's
        glm = [t for t in glm if not any(modelquota.served_by(r["note"]) for r in runs.get(t, []))]
    dev_glm = [t for t in glm if device(t)]   # device runs are judged by glm_device's own judge: only incidents count here
    glm = [t for t in glm if t not in dev_glm]
    cand = [t for t, r in recs.items() if r.get("arm") != "glm" and not device(t)] + [
        t for t in work(pre | post) if t not in recs and runs.get(t) and not device(t)
        and (not code or (tasks.get(t) or {}).get("kind") == "code") and t not in (alt[2] if alt else ())
        and not row_on_tt(runs[t][0])]   # the Claude baseline holds no TT-model task (an alternate's included)
    cand = [t for t in cand if not glmwork.scope_keeps(tasks.get(t) or {}, cfg)]   # a narrowed arm is judged on its scope's tasks
    ctx = (_reviews(db, since), _fix_rounds(db, since), _requeued(db, since))
    w0 = max(t0, armed)   # the GLM window being judged: the baseline is Claude's outcomes from the same period
    base, lo = base_window(cand, tasks, runs, ctx[0], w0, since, st["min_window"])
    days = max((now - t0) / 86400, 1e-9)
    fixed = rollout.fixed_stops(getattr(p, "name", ""), "glm_work", "glm_code")
    mine = (lambda r: modelrank.ran(r["model"], r["note"])[0] == alt[0]) if alt else row_on_glm   # noqa: E731
    g = quality(db, cfg, glm, tasks, runs, *ctx, days, now, fixed, mine=mine, keeps=_policy_keeps(p) if code else None,
            own_work=bool(alt))
    g["incidents"] += _incidents(db, cfg, [r for t in dev_glm for r in runs.get(t, []) if mine(r)], tasks, now)
    b = quality(db, cfg, base, tasks, runs, *ctx, days, now, arm="claude")
    before = quality(db, cfg, work(pre), tasks, runs, *ctx, BASE_DAYS, t0, arm="claude")
    after = quality(db, cfg, work(post), tasks, runs, *ctx, days, now, arm="claude")
    key, flags = (f"{getattr(p, 'name', '')}:{alt[0]}", (modelquota.FLAG,)) if alt else (
        getattr(p, "name", ""), ("glm_work",))   # glm_code is rolled back and re-armed on its own
    cl = now - CORR_DAYS * 86400
    own = bool(alt) and rollout.own_setting(rollout._raw(p), rollout.FLAGS[modelquota.FLAG]["key"])
    sig = signals(g, b, before, after, corrections_split(db, _on_spans(key, flags, t0, cl, now, own), cl, now), st)
    if code:
        sig = [s for s in sig if s["signal"] in CODE_METRICS]
    n = g["decided"]
    frm = datetime.datetime.fromtimestamp(lo, datetime.timezone.utc)
    who = f"alternate {alt[0]}" if alt else "GLM"
    nums = (("" if alt else "GLM-served only: ")
            + f"{who} {n} tasks with an outcome; Claude baseline {b['decided']} with an outcome since "
            f"{frm:%Y-%m-%d %H:%M} UTC; " + "; ".join(_says(s, who) for s in _failing_first(sig))
            + (f"; {rollout.not_counted_line(g['not_counted'], p)}" if g["not_counted"] else ""))
    out = lambda state, why: {"state": state, "why": f"{why}; {nums}", "n": n, "signals": sig,   # noqa: E731
                              "glm_pct": g["first_pass_pct"], "base_pct": b["first_pass_pct"],
                              "base_window": [round(lo, 3), round(now, 3)]}
    if g["incidents"]:
        return out("worse", f"{g['incidents']} device incident(s) on {who} runs")
    if n < st["min_tasks"] or b["decided"] < st["min_base"]:
        return out("wait", f"not enough data: {n} of {st['min_tasks']} {who} tasks and {b['decided']} of "
                           f"{st['min_base']} baseline tasks with an outcome")
    worse = [s["signal"] for s in sig if s["verdict"] == "worse"]
    if worse:
        return out("worse", f"worse than the Claude baseline past the rollback margin: {', '.join(worse)}")
    held = [s["signal"] for s in sig if s["verdict"] == "hold"]
    if held:
        return out("wait", f"holding the wave: {', '.join(held)} past the advance margin")
    return out("ok", "within every advance margin of the Claude baseline")
