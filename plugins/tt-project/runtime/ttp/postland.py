# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""After each landing, the project's slow tests (delivery.post_land_checks), model-free.

The push checks are the smoke suite that gates a landing; the slower tests run here, after it, never
holding the queue. Each daemon pass (tend()):

- With no run in flight and a landing since the last one checked (a push queue batch, an express landing
  or a task's own `ttp push` to the push branch, task_landings), it starts one detached driver
  (`python -m ttp.postland <job>`, niced like the workers) on the newest landed sha. Every landing since
  the last check is in its range, by position on the branch: a batch's entries' landed shas after the tip
  before them, and each own push as one point from the landing before it (its base..sha is what a revert
  takes out).
- The driver (drive()) runs each check in a clean checkout of that sha, by push._run_one (its check host
  and lock rules); its first full run goes to a spill host the project's settings allow (checkspill.spill_run,
  as the push batch's first runs do), else here. Failing pytest ids rerun once there, always here: those that
  pass are flaky (quarantined, never reverted). Those failing again that are already quarantined with an
  open deflake task (gatejudge.owned) are that task's: a line naming the sha and the tests goes on its spec,
  and no revert or fix task covers them (a quarantined test with no open owner counts as any other failure).
  The rest rerun at the range's start: failing there too, they were not this landing's. Of the others, those that
  pass at the target's current tip were fixed since (recorded, never reverted); each of the rest bisects over
  the entries' landed shas to the first that fails it: the guilty change of that test.
  The tip is checked again after the bisect and after a revert is verified (both can take long): a landing
  meanwhile that fixes them makes the outcome fixed, with no revert and no fix task.
- Guilty: for each guilty change, a revert on the current tip (never a force push), checked to pass the ids it
  broke, goes in as ttp/postland-revert-<sha>. It is the narrowest that passes: when the entry's range holds
  more than one commit (a batch entry can carry other tasks' commits), a bisect of those commits on the ids
  alone (version bumps skipped, at most BISECT_S) finds the guilty commit and only it is reverted; if that
  revert conflicts or still fails, the guilty commit's task's commits; then the entry's whole range, the reason
  in the revert's message. The daemon approves it into the push queue (it
  lands with the next batch, after the smoke checks) and queues one code task to fix the change on its own
  failing tests alone. Anything it cannot tell or attribute goes to the coordinator as one observation.
- An express landing (pushq.py's express path, batch id express-*) checked only its smoke and touched tests: its job
  runs the full push checks and the post-landing checks, also where post_land_checks is unset.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import checkwall, gitmemo, landed, leakfile, testcover
from .db import without_deferral
from .project import Project, durable_write
from .liveness import pid_alive

KEY = "post_land"
FOLDER = "post-land"
EVENT = "post_land"
BUSY_PASSES = 3   # passes a landing waits on a busy test lock (each after gatejudge's backoff) before it is unattributed
CUT_RETRIES = 1   # reruns of a landing whose suite the wall cap or a stall ended (after the driver's own rerun) before it is reported as not run
ENV = "env"   # the driver's outcome when the checks' pinned env cannot be made: nothing ran, the range waits
DEAD_RETRIES = 2  # reruns of a landing whose driver died without a result (a reboot, a kill) before it is an error

FIXED_WHY = "fixed forward by the commits landed since the checked one: they pass at the current tip of the target"
REASON_CHARS = 400
# A forward revert task's title is "Revert <who>" + this tail; the release-ring health watch counts them.
REVERT_TITLE_TAIL = ": post-landing tests fail"
LOCAL_SPILL_WAIT_S = 120.0
LOCAL_SPILL_POLL_S = 10.0
LOCAL_SLOT_FACTOR = 2.0
# Its fix task is "Fix <who>" + the same tail; its spec names the failing tests on one line after this.
FAILING_TESTS = "Its failing tests, the only ones to rerun: "
BISECT_S = 900   # a bisect of one entry's commits stops here; past it the entry's whole range is reverted
_TASK_OF = re.compile(r"^Task: #(\d+)([^0-9]|$)", re.M)   # a commit's task: its "Task: #N" trailer
_SUBJECT_ID = re.compile(r"\(#(\d+)\)\s*$")             # ... or its subject's trailing "(#N)"


def driver_argv(job: Path) -> list[str]:
    """The driver process; tests put a stub here."""
    return [sys.executable, "-m", "ttp.postland", str(job)]


def _git(repo, *args) -> subprocess.CompletedProcess:
    """git in `repo` through gitmemo.run (its cap per verb); one past the cap reads as failed (rc 124)."""
    argv = ["git", "-C", str(repo), *args]
    try:
        return gitmemo.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "git timed out")


def _event(db, text: str, kind: str = "observation", queued: bool = True) -> None:
    from . import relaylag
    if kind == EVENT and (relay := relaylag.landing_words(db)):
        text = f"{text} ({relay})"
    db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
         (time.time(), "daemon", kind, None, "normal", text[:6000], "queued" if queued else "handled"))


def tend(p: Project, cfg: dict, now: float | None = None) -> str:
    """One daemon pass: settle a finished run, else start one for what landed since the last. Returns
    what it did ('' when nothing)."""
    from . import envfault, push
    now = time.time() if now is None else now
    d = cfg.get("delivery") or {}
    plc = push.check_list(d.get("post_land_checks"))
    db = p.db
    st = db.kv(KEY, {}) or {}
    job = st.get("job")
    if not plc and not job and not db.one("SELECT 1 FROM push_batches WHERE outcome='pushed' AND finalized IS NOT "
                                          f"NULL AND ended>?{_only(plc)}", (st.get("since") or 0,)):
        return ""
    if job:
        res = Path(job["path"]).with_suffix(".result.json")
        if res.exists():
            try:
                got = json.loads(res.read_text())
            except ValueError:
                got = {"outcome": "error", "why": f"{res} is not JSON"}
        elif pid_alive(job.get("pid")):
            return ""
        else:
            dead = int(st.get("dead") or 0) + 1
            if dead <= DEAD_RETRIES:   # its range was never checked: rerun it, newer landings joining, never skipping past it
                again = retry(p, _renew(p, st, job, plc, d), f"d{dead}")
                db.set_kv(KEY, {**st, "job": again, "dead": dead})
                return f"post-landing checks on {again['sha'][:10]}: the driver ended without a result, retried"
            got = {"outcome": "error", "why": f"the driver ended without a result {dead} times (a reboot, a kill "
                                              "or a crash)"}
        if got.get("outcome") == ENV:   # the range waits, unskipped, until the fault closes (envfault.recheck)
            db.set_kv(KEY, {**st, "job": None, "busy": 0, "dead": 0, "cut": 0, "env": got.get("fault")})
            return f"post-landing checks on {job['sha'][:10]}: not run: {got.get('why')}; they run once the env is made"
        busy = int(st.get("busy") or 0) + 1 if got.get("outcome") == "busy" else 0
        if busy and busy < BUSY_PASSES:   # the test lock admitted nothing: rerun it, newer landings joining
            again = retry(p, _renew(p, st, job, plc, d), busy)
            db.set_kv(KEY, {**st, "job": again, "busy": busy})
            return f"post-landing checks on {again['sha'][:10]}: busy, retried"
        cut = int(st.get("cut") or 0) + 1 if got.get("outcome") == "interrupted" else 0
        if cut and cut <= CUT_RETRIES:   # the suite never finished: rerun it (the load gate and spill hosts apply again)
            again = retry(p, _renew(p, st, job, plc, d), f"c{cut}")
            db.set_kv(KEY, {**st, "job": again, "cut": cut})
            return f"post-landing checks on {again['sha'][:10]}: cut short, rerun {cut} of {CUT_RETRIES}"
        if cut:
            got = {**got, "why": f"not run to the end in {cut + 1} runs of the landing: {got.get('why') or ''}"}
        elif st.get("cut") and got.get("outcome") == "pass":
            got = {**got, "rerun": True}   # a run cut short earlier passed on its rerun
        if busy:
            got = {"outcome": "unattributed", "why": f"the test lock or every spill host stayed busy for {busy} passes"}
        db.set_kv(KEY, {**st, "job": None, "busy": 0, "dead": 0, "cut": 0, "since": job["ended"],
                        "last": {**got, "sha": job["sha"]}})
        return apply(p, job, got)
    if st.get("env") and envfault.recheck(p, now, envfault.PROBE_S, [st["env"]]):
        return ""
    job = _range_job(p, st, plc, d, st.get("since") or 0, "since" not in st)
    if not job:
        return ""
    durable_write(Path(job["path"]), json.dumps(job))
    job["pid"] = spawn(p, Path(job["path"]))
    db.set_kv(KEY, {**st, "job": job, "since": st.get("since", 0), "env": None})
    return f"post-landing checks started on {job['sha'][:10]}"


def _only(plc: list) -> str:
    """The SQL filter of the landings to check: with no post-landing checks only express landings, whose full
    push checks run here."""
    from . import pushq
    return "" if plc else f" AND id LIKE '{pushq.EXPRESS_PREFIX}%'"


def _express_checks(p: Project, d: dict, plc: list) -> list:
    """An express landing ran only its smoke: its full push checks, then the post-landing checks."""
    from . import push
    return [c.config() for c in push.check_list(push.repo_checks(d, p.root, p)[0]) + plc]


def _range_job(p: Project, st: dict, plc: list, d: dict, since: float, first: bool) -> dict | None:
    """The job (not yet written or started) for the landings since `since`, None when there are none to check."""
    from . import pushq
    db = p.db
    batches = db.q(f"SELECT * FROM push_batches WHERE outcome='pushed' AND finalized IS NOT NULL AND ended>?{_only(plc)} "
                   "ORDER BY ended, started", (since,))
    own = own_landings(p, since) if plc else []
    if not batches and not own:
        return None
    if not plc:
        batches = batches[:1]    # express landings only: one at a time, its own range
    units = [("batch", b["pushed_sha"], b["ended"], b) for b in batches] + \
        [("own", r["sha"], r["ts"] or 0, r) for r in own]
    ended = max(u[2] for u in units)
    line = _line(p.root, units) if own else []
    if own:   # by position on the branch: a batch's ended is when it finished, not where it landed
        at = {c: i for i, c in enumerate(reversed(line))}
        units = sorted((u for u in units if u[1] in at), key=lambda u: at[u[1]])
        if not units:
            db.set_kv(KEY, {**st, "since": ended})   # none of them is on the branch any longer
            return None
    if plc and first:
        units = units[-1:]   # first run: this landing only, not the project's history
    points, prev = [], ""
    for kind, sha, _, b in units:
        if kind == "own":   # a task's own `ttp push`: one point, from the landing before it
            t = db.task(int(b["task"])) or {}
            points.append({"sha": sha, "base": prev or _before(p, line, sha), "row": None, "task": b["task"],
                           "branch": t.get("branch") or ""})
            prev = sha
            continue
        line_b = _git(p.root, "rev-list", "--reverse", "--first-parent",
                      f"{b['tip']}..{b['pushed_sha']}" if b["tip"] else b["pushed_sha"]).stdout.split()
        at_b = {c: i for i, c in enumerate(line_b)}
        rows = [r for r in db.q("SELECT id, task, branch, landed_sha FROM push_queue WHERE batch=? AND landed_sha "
                                "IS NOT NULL AND status IN ('pushed','landed')", (b["id"],)) if r["landed_sha"] in at_b]
        base = b["tip"] or ""
        for r in sorted(rows, key=lambda r: at_b[r["landed_sha"]]):
            points.append({"sha": r["landed_sha"], "base": base, "row": r["id"], "task": r["task"],
                           "branch": r["branch"]})
            base = r["landed_sha"]
        if b["pushed_sha"] != base:
            points.append({"sha": b["pushed_sha"], "base": base, "row": None})
        prev = b["pushed_sha"]
    kind, sha, _, last = units[-1]
    name = Path(last["marker"]).stem if kind == "own" else last["id"]
    folder = p.state / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    good = (units[0][3]["tip"] or "") if units[0][0] == "batch" else points[0]["base"]
    job = {"path": str(path), "batch": name, "sha": sha, "good": good,
           "points": points, "target": last["target"], "ended": ended, "repo": str(p.root)}
    if any(pushq.is_express(u[3]["id"]) for u in units if u[0] == "batch"):
        job["checks"] = _express_checks(p, d, plc)
    return job


LINE = 2000   # commits of the push branch's first-parent line read back from its newest landing


def own_landings(p: Project, since: float) -> list[dict]:
    """Landings tasks made themselves on the push branch with `ttp push` (task_landings, recorded from their
    detached push markers) since `since`, oldest first; [] when no push branch is set."""
    from . import push
    try:
        name = "/".join(push.target(p, p.root))
    except ValueError:
        return []
    return p.db.q("SELECT marker, task, sha, target, ts FROM task_landings WHERE ts>? AND target=? AND sha NOT IN "
                  "(SELECT pushed_sha FROM push_batches WHERE pushed_sha IS NOT NULL) AND sha NOT IN "
                  "(SELECT landed_sha FROM push_queue WHERE landed_sha IS NOT NULL) ORDER BY ts", (since, name))


def _line(repo, units: list) -> list[str]:
    """The push branch's first-parent line, newest first, from the newest of `units`' landed shas."""
    head = units[0][1]
    for u in units[1:]:
        if u[1] != head and _git(repo, "merge-base", "--is-ancestor", head, u[1]).returncode == 0:
            head = u[1]
    return _git(repo, "rev-list", "--first-parent", f"--max-count={LINE}", head).stdout.split()


def _before(p: Project, line: list[str], sha: str) -> str:
    """The landing before `sha` on the branch (`line`, newest first): the nearest older commit that a batch, a
    queued entry, a task's own push or the last post-land run landed or checked, else its parent."""
    db = p.db
    known = {r["s"] for r in db.q("SELECT sha s FROM task_landings UNION SELECT pushed_sha FROM push_batches "
                                  "UNION SELECT tip FROM push_batches UNION SELECT landed_sha FROM push_queue")}
    known.add(((db.kv(KEY, {}) or {}).get("last") or {}).get("sha"))
    older = line[line.index(sha) + 1:] if sha in line else []
    return next((c for c in older if c in known), older[0] if older else "")


def _renew(p: Project, st: dict, job: dict, plc: list, d: dict) -> dict:
    """`job` for a rerun: the landings since its range join it (the newest is the target; `good` and the
    points before stay, so a failure still blames one change), and an express job's frozen checks are read
    again from the settings."""
    new = _range_job(p, st, plc, d, job["ended"], False)
    if new:
        job = {**job, **{k: new[k] for k in ("batch", "sha", "target", "ended")}, "points": job["points"] + new["points"]}
    if "checks" in job or (new and "checks" in new):
        job["checks"] = _express_checks(p, d, plc)
    return job


def retry(p: Project, job: dict, attempt: int | str) -> dict:
    """The job again under its own attempt's file, so its result, log and
    driver never meet an earlier attempt's: the result the next pass reads is this attempt's own."""
    base = Path(job["path"])
    path = base.parent / f"{job.get('batch') or base.stem.split('.')[0]}.{attempt}.json"
    again = {k: v for k, v in job.items() if k != "pid"} | {"path": str(path)}
    durable_write(path, json.dumps(again))
    again["pid"] = spawn(p, path)
    return again


def spawn(p: Project, job: Path) -> int:
    from .project import nice_level, renice
    from .pushq import _child_env
    with open(job.with_suffix(".log"), "ab") as out:
        # own session: the post-land driver outlives this tick; tend() follows it by its pid and job file
        child = subprocess.Popen(driver_argv(job), cwd=str(p.root), env=_child_env(p, str(job.parent)),
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    renice(child.pid, nice_level(p.config().get("runner"))[0])
    return child.pid


def _owner(db, e: dict, gt) -> int | None:
    """The task a revert takes off: `gt`, the guilty commit's own task when a narrowed revert kept its change
    (a whole-range revert passes None and takes the entry's own), when it exists and is not the entry's (by id
    or branch), else the entry's. Its title and its commit message (_change_label) both name it."""
    t = db.task(gt) if gt and gt != e.get("task") else None
    return gt if t and not (e.get("branch") and t.get("branch") == e.get("branch")) else e.get("task")


def failing_tests(db, revert_title: str) -> list[str]:
    """The failing test ids the fix task of a forward revert (by the revert task's title) names (apply)."""
    fix = db.q("SELECT spec FROM tasks WHERE title=? ORDER BY id DESC LIMIT 1",
               ("Fix " + revert_title.removeprefix("Revert "),))
    spec = fix[0]["spec"] if fix else ""
    at = spec.find(FAILING_TESTS)
    return spec[at + len(FAILING_TESTS):].split("\n", 1)[0].split() if at >= 0 else []


def revert_failed(db, task: dict, how: str, why: str) -> str:
    """A forward revert (apply's "Revert ...: post-landing tests fail") whose own push checks failed, or whose
    rebase onto the target conflicted (`how` says which), will not land, so the fix task made with it, told
    to start once it lands, would wait for ever: release it to start now from the tip and fix forward, and
    return the sentence for the one event that says so ("" when `task` is no such revert)."""
    title = str(task["title"])
    if not (title.startswith("Revert ") and title.endswith(REVERT_TITLE_TAIL)):
        return ""
    fix = db.q("SELECT * FROM tasks WHERE title=? AND status='queued' ORDER BY id DESC LIMIT 1",
               ("Fix " + title.removeprefix("Revert "),))
    reason = why[-REASON_CHARS:]
    said = (f"the forward revert {how}: {reason}; it did not land, so the change is still on the push branch")
    if not fix or f"start_when:landed:#{task['id']}" not in str(fix[0]["labels"] or ""):
        return said + "; no fix task waits on it"
    f = fix[0]
    db.update_task(f["id"], labels=without_deferral(json.loads(f["labels"] or "[]")),
                   spec=f"{f['spec']}\n\nRevert #{task['id']} {how} and will not land ({reason}): start from "
                        f"the tip of the push branch and fix the change forward, passing its own tests and any "
                        f"the revert's checks named.")
    return said + f"; fix task #{f['id']} no longer waits for it and fixes forward from the tip"


def apply(p: Project, job: dict, got: dict) -> str:
    """Act on the driver's result: a guilty change's revert approved into the push queue and one fix task."""
    from . import pushq
    db, sha, out = p.db, job["sha"][:10], got.get("outcome")
    if out == "pass":
        return f"post-landing checks passed on {sha}" + ("; a run cut short passed on its rerun" if got.get("rerun") else "")
    ids = " ".join(got.get("ids") or [])
    owned = got.get("owned") or {}
    named = " ".join(f"{i} (deflake #{t})" for i, t in sorted(owned.items()))
    mine = f"; also failing, quarantined with an open deflake task (no revert, no fix task): {named}" if owned else ""
    if owned:
        from . import gatejudge
        gatejudge.seen_again(db, owned, job["sha"])
    if out == "owned":
        _event(db, f"Post-landing checks on {sha}: failed only quarantined tests with an open deflake task, each "
                   f"noted on its task (no revert, no fix task): {named}", kind=EVENT, queued=False)
        return "owned"
    if out == "flaky":
        owners = " ".join(f"#{t}" for t in got.get("deflake") or [])
        _event(db, f"Post-landing checks on {sha}: failed, then passed on a rerun (flaky, quarantined, not "
                   f"reverted): {ids}" + (f"; deflake task {owners}" if owners else "") + mine, kind=EVENT, queued=False)
        return "flaky"
    if out != "guilty":   # not this landing's (pre_existing, fixed) is only recorded; the rest is the coordinator's
        own = out in ("pre_existing", "fixed")
        label = "not run (interrupted)" if out == "interrupted" else out   # never read as a pass
        _event(db, f"Post-landing checks on {sha}: {label}: {got.get('why') or ''} {ids}".strip() + mine,
               kind=EVENT if own else "observation", queued=not own)
        return str(out)
    texts = []
    for c in got.get("culprits") or [got]:   # one revert and one fix task per change that broke tests
        e, ids = c["entry"], " ".join(c["ids"])
        who = f"#{e['task']} {e.get('branch') or '?'}" if e.get("task") else f"commit {e['sha'][:10]}"
        span = f"{str(e.get('base') or '')[:10]}..{e['sha'][:10]}"
        narrowed = bool(c.get("revert_head") and c.get("narrowed"))
        owner, only = _owner(db, e, c.get("guilty_task") if narrowed else None), ""   # whose landing it takes off
        if owner != e.get("task"):
            who = f"#{owner} {(db.task(owner) or {}).get('branch') or '?'}"
        if narrowed:
            rev = c["reverted"]
            only = (f"only {', '.join(s[:10] for s in rev)} (guilty commit {c['guilty'][:10]}"
                    + (f", task #{c['guilty_task']}" if c.get("guilty_task") else "") + f") of {span}; the rest stays")
            span = ", ".join(s[:10] for s in rev)
        tail = (f"{FAILING_TESTS}{ids}\nCommand: {got.get('cmd')}\n"
                + (f"Also failing, quarantined and their deflake task's, not this task's: {named}\n" if owned else "") +
                f"Output tail:\n{str(got.get('tail') or '')[-2000:]}")
        if c.get("revert_head"):   # the revert first; the fix starts once it has landed, on top of it
            with db.tx():
                tid = db.add_task(f"Revert {who}{REVERT_TITLE_TAIL}", kind="review", status="pushing",
                                  labels=[f"reverts:{owner}"] if owner else None,
                                  spec=(f"Forward revert of ..{c['guilty']} by the post-landing checks: {only}."
                                        if only else f"Forward revert of {span} by the post-landing checks.")
                                  + (f" Not narrower: {c['narrow_why']}" if c.get("narrow_why") else ""))
                pushq.approve(p, tid, None, {"entries": [{"branch": c["revert_branch"], "head": c["revert_head"]}],
                                             "target": job["target"]})
                if owner:   # no longer landed: landed:#<task> and the ledgers wait for its fix's landing
                    landed.drop(p, owner, list(dict.fromkeys([*landed.recorded(db, owner)[0],
                                                              *(c.get("reverted") if only else [e["sha"]])])),
                                f"forward revert #{tid} of {span} after post-landing tests failed", event=False)
            fix = db.add_task(f"Fix {who}{REVERT_TITLE_TAIL}", kind="code", labels=[
                f"start_when:landed:#{tid}", f"start_why:revert #{tid} lands", f"deferred_since:{time.time():.0f}",
                *([f"relands:{owner}"] if owner else [])],
                spec=(f"Post-landing checks (delivery.post_land_checks) failed after {who} landed as {e['sha'][:10]}. "
                      f"Revert #{tid} (commit {c['revert_head'][:10]}, branch {c['revert_branch']}) takes "
                      f"{only or span} off {job['target']}; this starts once it has landed. Re-apply only {span} on "
                      f"top of the revert with its fix. {tail}"))
            texts.append(f"Post-landing checks on {sha}: {who} fails {ids}; revert #{tid} ({c['revert_head'][:10]}) "
                         f"approved for {job['target']}; fix task #{fix} starts once it lands")
        else:
            fix = db.add_task(f"Fix {who}{REVERT_TITLE_TAIL}", kind="code", spec=(
                f"Post-landing checks (delivery.post_land_checks) failed after {who} landed as {e['sha'][:10]} "
                f"({span}). It is not reverted ({c.get('why')}): the change is still on {job['target']}; fix it "
                f"forward. {tail}"))
            texts.append(f"Post-landing checks on {sha}: {who} fails {ids}; fix task #{fix}; not reverted: {c.get('why')}")
    _event(db, "; ".join(texts) + mine)
    return "guilty"


def drive(p: Project, job: dict, say=print) -> dict:
    """Run the checks on job['sha'] and, on a new failure, find and revert its change (see the module)."""
    from . import checkspill, checkwall, cleantree, envfault, gatejudge, push, runnerenv, sharedchecks, worktree
    repo = Path(job["repo"])
    base = str(Path(job["path"]).parent)
    checks = push.check_list(job["checks"] if "checks" in job else
                             (p.config().get("delivery") or {}).get("post_land_checks"))
    lock = runnerenv.lock_of(p.config(), repo)   # the fault's when none resolves (push.env_wait's default)
    try:   # the project's lock as committed at the checked sha (an ignored one live from its root)
        lock = runnerenv.at_commit(p.config(), repo, job["sha"], base, p.root)
        env = push.check_env("target", job.get("good") or "", base, lock=lock, cfg=p.config())
    except runnerenv.Unavailable as e:   # never unpinned
        if job.get("good") and runnerenv.changed_by(repo, p.config(), job["good"], job["sha"]):
            return {"outcome": "error", "why": f"not run: the checks.python_lock these landings changed: {e}"}
        # the lock the env was built from, so the fault's recheck probes that env, not the root's working copy
        fault = runnerenv.fault(lock, e, "post-landing checks")
        envfault.record(p, fault)
        if envfault.recheck(p, sigs=[fault["sig"]]):   # the host's, still open: the landings wait for it (tend)
            return {"outcome": ENV, "fault": fault["sig"], "why": str(e)}
        return {"outcome": "error", "why": f"not run: {e}"}   # a fault that closes at once holds nothing

    busy = gatejudge.settings(p.config())
    held = push.check_limit_s, push.check_queue_s, push.pool_wait_s, push.check_cfg
    push.check_limit_s, push.check_queue_s, push.pool_wait_s = _limits(p)   # as push.run sets them: a run ends
    push.check_cfg = p.config()

    def run(at: str, cmd, sel: list[str] | None = None, here: bool = False) -> tuple[int | None, str]:
        """One run, again after gatejudge's bounded backoff while the test lock is busy or no spill host could
        run it (it ran nothing). A spill host that could not run it goes last on the next try, then off
        (checkspill.kept_off): another spill host, else the same one after the backoff, else here (_here_run),
        also once the backoff is spent, so a check the spill hosts could not run still runs. A spill host the
        same command timed out on (exit 124) stays off its later runs (run.cut): they go elsewhere or here. `here`:
        run it here, in a checks slot, never on a spill host (_judge's rerun of a run a spill host cut short)."""
        run.off, run.here, run.workers, run.again = run.cut.get(str(cmd), ""), here, 0, here
        got = gatejudge.rerun(lambda a, s: run_once(a, cmd, s), at, sel, busy["busy_tries"], busy["busy_wait_s"])
        if got[0] == gatejudge.BUSY and run.off and not sel:
            run.here = True
            got = run_once(at, cmd, sel)
        if got[0] == gatejudge.BUSY:
            raise Busy(f"`{cmd}` at {at[:10]}")
        return got

    def run_once(at: str, cmd, sel: list[str] | None = None) -> tuple[int | None, str]:
        tree = cleantree.Checkout(repo, at, base)
        try:
            worktree.prepare(p, tree.path)
            got: dict = {}
            sel_env = gatejudge.select_env(sel, env, str(tree.path)) if sel else {}
            claim, sent = (None, cmd) if sel or run.here or _records(p, cmd) else _spill(p, cmd, at, say, run.off)
            try:
                if claim is None and not sel:   # no spill host took it: here, in a checks slot
                    ran, rc = cmd, _here_run(p, cmd, at, tree.path, {**env, "PWD": str(tree.path)}, say, got,
                                             run.workers, run.off, spill=not run.again)
                    ran = got.pop("ran", ran)
                    reprobed = got.pop("claim_host", "")
                else:
                    reprobed = ""
                    run.workers = getattr(claim, "workers", 0) or run.workers
                    ran, rc = _run_spilled(p, claim, sent, cmd, tree.path,
                                           {**env, "PWD": str(tree.path), **sel_env}, say, got)
                if rc == gatejudge.BUSY and (host := push.remote_host(ran) or reprobed
                                              or getattr(claim, "host", "")):
                    run.off = checkspill.spill_off_add(run.off, host, True, cfg=p.config())
                if got.get("rc") == 124 and (host := push.remote_host(ran) or reprobed or getattr(claim, "host", "")):
                    run.cut[str(cmd)] = checkspill.spill_off_add(run.cut.get(str(cmd), ""), host, False)
                    run.off = checkspill.spill_off_add(run.off, host, False)
                run.hosts.append(push.remote_host(ran) or reprobed or "this host")
            finally:
                if claim is not None:   # the host's slot and machine lock free before any retry
                    claim.close()
            return (gatejudge.BUSY if rc == gatejudge.BUSY else got.get("rc")), got.get("text") or ""
        finally:
            tree.close()

    run.hosts, run.off, run.here, run.again, run.workers, run.cut = [], "", False, False, 0, {}   # where each run ran: _judge's report
    try:
        return _drive(p, job, checks, run)
    except Busy as ex:
        return {"outcome": "busy", "why": f"the test lock or every spill host stayed busy: {ex}"}
    finally:
        push.check_limit_s, push.check_queue_s, push.pool_wait_s, push.check_cfg = held


def _limits(p: Project) -> tuple[float | None, float, float | None]:
    """(run-time limit, grant wait, test-pool wait) in seconds of each post-landing check run (push._timed_wait):
    `delivery.push_checks_timeout_s` when set (0: none), else the checks wall cap (checkwall.cap), so a run that
    outlives what the project's runs take ends like a `ttp checks` run does. A timed-out run is cut short, not a
    failure: _judge reruns it once and then reports it interrupted, reverting nothing; tend reruns the landing
    CUT_RETRIES more times, then reports it as not run."""
    from . import checkwall, push
    d = p.config().get("delivery") or {}
    limit, pool = checkwall.cap(p)[0] or None, float(push.POOL_WAIT_S)
    try:   # push.run refuses a bad setting; the post-landing run keeps that one's default
        if d.get("push_checks_timeout_s") not in (None, ""):
            limit = push.check_limit_of(d["push_checks_timeout_s"], None)
    except ValueError:
        pass
    try:
        pool = push.pool_wait_of(d.get("push_pool_wait_s"))
    except ValueError:
        pass
    try:
        wait = push.push_wait(p, d)
    except ValueError:
        wait = push.default_wait(push.last_check_s(p))
    return limit, wait, pool


def _spill(p: Project, cmd, sha: str, say, off: str = "", held: bool = False) -> tuple:
    """(claim, check) for a check's first full run on the landed sha: sent to a spill host checkspill.spill_run
    picks (the project's own spill hosts, as the push batch's first full runs go), else (None, `cmd`) here. Every
    rerun of its failing tests runs here on `cmd` itself, never spilled (as the push batch's reruns). The spill
    hosts are a speed-up: an error trying them keeps it here; a host that cannot run it is retried with that host off, then run here in a
    checks slot (_here_run).
    `off`: the spill hosts that could not run it on an earlier try (checkspill.pick). `held`: the load guard
    holds it off this host (checkspill.spill_run)."""
    from . import checkspill
    try:
        claim, out = checkspill.spill_run(p, p.config(), [cmd], say, f"post-landing checks on {sha[:10]}", off=off,
                                           **({"held": True} if held else {}))
    except Exception as e:   # noqa: BLE001
        say(f"spill hosts not tried ({e}): the checks run here")
        return None, cmd
    return claim, (out[0] if claim is not None and out else cmd)


def _local_load_why() -> str:
    """Why the project host is too loaded to start checks, using the spill hosts' same load rule."""
    from . import checkcap, checkspill
    load = checkcap.sustained_load()
    return checkspill._near(checkcap.cores(), load, load)
def _start_load_why(cfg: dict | None = None) -> str:
    """_local_load_why, or why a new run would not start here now: its own workers would put the 1-minute
    load at the cores (testslots.start_hot)."""
    from . import testslots
    return testslots.start_hot(cfg) or _local_load_why()
def _load_why(p: Project, cmd) -> str:
    """_start_load_why, or checkspill.load_hold: why `cmd` waits for a spill host instead of starting here."""
    from . import checkspill
    return _start_load_why(p.config()) or checkspill.load_hold(cmd, p.config())
def _spill_while_loaded(p: Project, cmd, sha: str, say, off: str):
    """For a bounded time, retry spill instead of starting a local check on an overloaded host (its load too
    high to start one, or over delivery.checks_local_max_load)."""
    from . import checkspill
    why = _load_why(p, cmd)
    if not why:
        return None, cmd
    checkspill.LAST_BUSY.clear()   # no pick yet: an earlier run's busy hosts are not this run's
    if not checkspill.hosts(p.config()):
        say(f"{why}; no spill host is configured, falling back locally")
        return None, cmd
    held = bool(checkspill.load_hold(cmd, p.config()))
    if refused := checkspill.policy_why(p.config(), off, held):
        say(f"{why}; {refused}, falling back locally")
        return None, cmd
    deadline = time.monotonic() + LOCAL_SPILL_WAIT_S
    say(f"{why}; waiting up to {LOCAL_SPILL_WAIT_S:g} s to re-probe the spill hosts")
    while time.monotonic() < deadline:
        token = checkspill.PROBE_DEADLINE.set(deadline)
        try:
            claim, sent = _spill(p, cmd, sha, say, off, held)
        finally:
            checkspill.PROBE_DEADLINE.reset(token)
        if claim is not None:
            return claim, sent
        why = _load_why(p, cmd)
        if not why:
            return None, cmd
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(LOCAL_SPILL_POLL_S, left))
    say(f"no spill host became available; falling back locally: {why}")
    return None, cmd
def _slot_budget(p: Project, cmd) -> float:
    """The local slot budget: twice this command's measured median, or the usual run behind the wall cap."""
    from . import checklane, checkwall, cli
    median = checklane.median_s(p.state, cli._commands_hash([cmd]))
    return LOCAL_SLOT_FACTOR * median if median is not None else checkwall.DEFAULT_S / checkwall.FACTOR
def _slot_most(p: Project) -> int | None:
    """The most test slots a post-landing run takes here: its project's test-worker budget less one full run's
    fewest (checks.test_run_min), at least that, so a pre-landing smoke run starts beside it instead of waiting
    behind the full suite for its whole run. None with the pool off."""
    from . import testslots
    cfg = p.config()
    if not (s := testslots.sizes(cfg)):
        return None
    need = testslots.run_min(cfg, s[1])
    return max(need, testslots.project_max(cfg, s, project_name=p.name) - need)


def _run_spilled(p: Project, claim, sent, cmd, repo: Path, env: dict, say, got: dict):
    """(command that ran, rc) of `sent` on `claim`'s spill host, under that attempt's own wall (checkwall.spill_cap)
    instead of the project's, and a passing run's time kept for the next one's."""
    from . import checkwall, push
    host, limit, began = getattr(claim, "host", ""), push.check_limit_s, time.time()
    if spill_s := checkwall.spill_cap(p, host, cmd):
        push.check_limit_s = min(spill_s, limit) if limit else spill_s
    try:
        ran, rc = push._run_or_here(sent, repo, env, say, got, None, p, release=claim.close if claim is not None else None)
    finally:
        push.check_limit_s = limit
    if rc == 0 and (host := push.remote_host(ran) or host):
        checkwall.record_spill(p.state, cmd, host, time.time() - began)
    return ran, rc


def _records(p: Project, cmd) -> bool:
    """Whether this pytest check's full run records which tests call what (testcover): one plain pytest run
    that sets none of what loads the plugin (pushpass.resumable), local, when the map is old, on this host (as a
    spill host cannot hand the record back) unless the project keeps its checks off it, and not while the host is
    loaded."""
    from . import checkspill, push, pushpass
    return pushpass.resumable(cmd) and not push.remote_host(cmd) and not checkspill.never_here(p.config()) \
        and testcover.due(p.state) and not _local_load_why()


def _here_run(p: Project, cmd, sha: str, repo: Path, env: dict, say, got: dict, workers: int,
              off: str = "", spill: bool = True) -> int:
    """Run a spill-capable fallback here with a wall-clock slot budget under load; return BUSY to re-queue it.
    `spill` False (the rerun of a run a spill host cut short): never to a spill host again, here only."""
    from . import checkcap, checkspill, checkwall, gatejudge, push, testslots
    spillable = checkspill.check_spills(cmd, p.config())
    record = spill and _records(p, cmd)
    claim, sent = _spill_while_loaded(p, cmd, sha, say, off) if spillable and spill and not record else (None, cmd)
    if claim is not None:
        try:
            got["ran"], rc = _run_spilled(p, claim, sent, cmd, repo, env, say, got)
            got["claim_host"] = claim.host
            return rc
        finally:
            claim.close()
    if spillable and not record and (spill or not checkspill.local_fallback(p.config())) \
            and (held := checkspill.hold_here(cmd, p.config())):
        say(f"{held}; re-queued to wait for a spill host")
        return gatejudge.BUSY
    say(f"{'recording which tests call what' if record else 'no spill host could run ' + str(cmd)}: running it here in a checks slot")
    try:
        slot = push.check_slot(sha, say, proj=p, repo=repo, most=_slot_most(p))
    except checkcap.Unavailable as e:
        say(f"{e}: not run here")
        return gatejudge.BUSY
    with slot:
        started = time.monotonic()
        budget = _slot_budget(p, cmd) if spillable and spill and checkspill.hosts(p.config()) else None
        deadline = started + budget if budget is not None else None
        stopped = []
        def slot_stop() -> str:
            load_reason = _local_load_why()
            if not load_reason:
                return ""
            if checkcap.check_waits():   # post-landing checks are asynchronous: they rank behind every waiting check
                stopped.append(load_reason)
                return f"a check waits for a checks slot under host load: {load_reason}"
            if time.monotonic() < deadline:
                return ""
            stopped.append(load_reason)
            return f"its {budget:g} s local post-landing slot budget ended under host load: {load_reason}"
        grant = slot.env()
        n = str(grant.get(testslots.SLOTS_ENV) or "")
        n = min(workers, int(n)) if workers and n.isdigit() and int(n) > 0 else min(workers, os.cpu_count() or 1)
        checkspill.note_here(p.name, "no spill host could run it", str(cmd), check=str(cmd))
        run_env, cover = {**env, **grant, **checkspill.workers_env(n)}, None
        if record:
            cover = Path(tempfile.mkdtemp(prefix="ttp-cover-"))
            run_env |= testcover.env(cover, run_env)
        try:
            rc = push._run_one(cmd, repo, run_env, say, got, slot_stop=slot_stop if budget is not None else None)
        finally:
            if cover is not None:
                try:
                    testcover.merge(p.state, cover, sha)
                except Exception as e:   # noqa: BLE001 - a coverage note never changes the check's result
                    say(f"coverage map not updated ({e})")
                if testcover.due(p.state):   # cut short (limit, slot budget): the next landing runs without recording
                    testcover.note_tried(p.state)
                    say(f"no coverage map was recorded; recording is not tried again for {testcover.RETRY_S // 3600} h")
                shutil.rmtree(cover, ignore_errors=True)
            held = time.monotonic() - started
            if (record := getattr(slot, "record", None)) is not None:
                checkcap.record_held(p.state, record, held)
            checkspill.note_here(p.name, "", check=str(cmd))
        if rc == 0 and cover is None:   # a spill host's first cap when it has no run yet: the run's own time, not its slot wait
            checkwall.record_spill(p.state, cmd, "this host", held)
        if stopped:
            say(f"local post-landing checks released their slot (a check waiting, or the {budget:g} s slot budget "
                "passed) under host load; the run is re-queued to spill")
            return gatejudge.BUSY
        return rc

class Busy(Exception):
    """A run the test lock or the spill hosts admitted nowhere after its backoff: nothing ran, nothing is known."""


class Undecided(Exception):
    """A rerun at the sha in its message could not tell which tests fail there."""


def _drive(p: Project, job: dict, checks: list, run) -> dict:
    """_judge's result, with `owned` ({id: deflake task}) when quarantined tests with an open fix owner failed
    again: those are their owner's, never reverted nor a fix task's (outcome 'owned' when nothing else failed)."""
    owned: dict[str, int] = {}
    out = _judge(p, job, checks, run, owned)
    if owned:
        out = {**out, "owned": owned} | ({"outcome": "owned"} if out.get("outcome") == "pass" else {})
    return out


def _judge(p: Project, job: dict, checks: list, run, owned: dict) -> dict:
    from . import gatejudge, push, sharedchecks
    sha, points = job["sha"], job["points"]
    flaky: list[str] = []
    cut: list[str] = []   # runs cut short that passed on their rerun
    after: list[str] = []   # runs whose every test passed, failed after them by a session hook
    hosts = getattr(run, "hosts", [])

    def on() -> str:
        return f" on {hosts[-1]}" if hosts else ""

    for cmd in checks:
        rc, text = run(sha, cmd)
        if rc == 0:
            continue
        one_run = push.one_pytest_run(cmd)
        ids, complete = sharedchecks.failing_ids(text, one_run)
        if not ids and (done := sharedchecks.ran_clean(text, one_run)):   # a rerun would end the same: none is spent
            after.append(f"`{cmd}` ran every test{on()} ({done}) but exited {rc} after them: "
                         + " | ".join(sharedchecks.after_tests(text)))
            continue
        if not ids or not complete:   # cut short (a host fault, a kill, a crash): it says nothing of the change
            first = on()
            # once more, before anything is read into it; a spill host's timeout (exit 124) is not repeated on
            # another host under the same cap and hang: its rerun runs here, the spill hosts released
            rc2, text2 = run(sha, cmd, here=rc == checkwall.RC and bool(hosts) and hosts[-1] != "this host")
            if rc2 == 0:
                cut.append(f"`{cmd}` exited {rc}{first} without a complete list of failing tests, then passed on a "
                           f"rerun{on()}")
                continue
            ids, complete = sharedchecks.failing_ids(text2, one_run)
            if not ids or not complete:
                return {"outcome": "interrupted", "cmd": str(cmd), "tail": text2[-3000:],
                        "why": f"`{cmd}` exited {rc}{first}, then {rc2}{on()} on a rerun, each time without a "
                               "complete list of failing tests: the run was cut short (or could not collect its "
                               "tests), so no test is known to fail and nothing is reverted"}
            rc, text = rc2, text2
        again = _rerun_failed(run, cmd, sha, ids, "head")
        if again is None:
            return {"outcome": "undecided", "why": "the rerun could not tell", "ids": ids, "cmd": str(cmd)}
        flaky += [i for i in ids if i not in again]
        mine = gatejudge.owned(p.db, p.state, sorted(again), time.time())   # quarantined, their deflake task open
        owned.update(mine)
        again = set(again) - set(mine)
        if not again:
            continue
        ids = sorted(again)
        pre = _rerun_failed(run, cmd, job["good"], ids) if job.get("good") else None
        if pre is None or pre == set(ids):
            return {"outcome": "pre_existing" if pre else "undecided", "ids": ids, "cmd": str(cmd),
                    "why": "they fail before this landing too" if pre else
                    f"the rerun before this landing ({str(job.get('good'))[:10] or 'none'}) could not tell"}
        landed = sorted(set(ids) - pre)   # failing here, not before the range
        ids = _failing_at_tip(job, run, cmd, sha, landed)
        fixed = sorted(set(landed) - set(ids))   # the target's tip passes them: fixed since, nobody's to revert
        if not ids:
            return {"outcome": "fixed", "ids": fixed, "cmd": str(cmd), "why": FIXED_WHY}
        try:
            blame = _blame(points, ids, lambda at, sel: _rerun_failed(run, cmd, at, sel))
        except Undecided as ex:
            return {"outcome": "undecided", "why": f"the rerun at {str(ex)[:10]} could not tell", "ids": ids,
                    "cmd": str(cmd)}
        culprits = []
        for at, group in sorted(blame.items()):
            e = points[at]
            got = revert(p, Path(job["repo"]), job, e, cmd, group, run)
            if got.get("fixed_forward"):   # a landing during the bisect fixed them: nobody's to revert
                fixed = sorted({*fixed, *group})
                ids = [i for i in ids if i not in group]
            else:
                culprits.append({"entry": e, "ids": group} | got)
        if not culprits:
            return {"outcome": "fixed", "ids": fixed, "cmd": str(cmd), "why": FIXED_WHY}
        out = {"outcome": "guilty", "ids": ids, "fixed": fixed, "cmd": str(cmd), "culprits": culprits,
               "tail": text[-3000:]}
        return out
    if after:   # the change's tests pass; what failed the session is named, never reverted
        return {"outcome": "session_failed", "ids": flaky, "why": "; ".join(after) + "; no test fails and nothing "
                "is reverted"} | ({"rerun": cut} if cut else {})
    if flaky:
        from .budget import task_default_usd
        cfg, now = p.config(), time.time()
        seen = {"head": sha, "check": "post_land_checks", "host": gatejudge.host()}
        early = gatejudge.before_fix(p, flaky, sha)   # seen at a head without its deflake owner's landed fix
        flaky = [i for i in flaky if i not in early]
        new = gatejudge.quarantine(p.state, flaky, seen, now, gatejudge.settings(cfg)["days"])
        # a fix owner like the tests gate's flakes get: the deflake task of each module
        tasks = gatejudge.deflake(p.db, new, seen, now, task_default_usd(cfg, "standard"),
                                  gatejudge.settings(cfg)["join_min"]) if new else []
        return {"outcome": "flaky" if flaky else "pass", "ids": flaky, "deflake": tasks, "before_fix": early}
    return {"outcome": "pass"} | ({"rerun": cut} if cut else {})


def _rerun_failed(run, cmd, at: str, ids: list[str], where: str = "base") -> set[str] | None:
    """gatejudge.failed_of for a rerun of `ids` at `at`, reading one pytest run's last summary section only."""
    from . import gatejudge, push
    return gatejudge.failed_of(*run(at, cmd, ids), ids, where, push.one_pytest_run(cmd))


def _failing_at_tip(job: dict, run, cmd, sha: str, ids: list[str]) -> list[str]:
    """The `ids` that still fail at the target's current tip, fetched (all of them when the tip is `sha` or cannot be
    read or judged). The last tip run is kept on `job` with the ids it ran and which of them failed, so a later call
    at the same tip reruns only ids it has not seen."""
    from . import gatejudge, push
    remote, _, branch = str(job["target"]).partition("/")
    try:
        tip = push._fetch(Path(job["repo"]), remote, branch)
    except Exception:
        return ids
    if not tip or tip == sha:
        return ids
    seen = job.get("tip_run") or {}
    if seen.get("tip") != tip:
        seen = {"tip": tip, "ran": [], "failed": []}
    new = [i for i in ids if i not in seen["ran"]]
    if new:
        got = _rerun_failed(run, cmd, tip, new)
        seen["ran"] += new
        seen["failed"] += new if got is None else [i for i in new if i in got]
        job["tip_run"] = seen
    return [i for i in ids if i in seen["failed"]]


def _blame(points: list, ids: list[str], failed) -> dict[int, list[str]]:
    """{index of a point: the ids that first fail at it}: every id passes before the range and fails at its last
    point, and `failed(sha, ids)` is the subset failing at a sha (None: it could not tell, raises Undecided(sha)).
    The ids failing at the middle point go on in the first half, the rest in the second."""
    def split(lo: int, hi: int, ids: list[str]) -> dict[int, list[str]]:
        if hi - lo == 1:
            return {hi: ids}
        mid = (lo + hi) // 2
        bad = failed(points[mid]["sha"], ids)
        if bad is None:
            raise Undecided(points[mid]["sha"])
        out = split(lo, mid, [i for i in ids if i in bad]) if bad else {}
        for at, group in (split(mid, hi, [i for i in ids if i not in bad]) if len(bad) < len(ids) else {}).items():
            out[at] = out.get(at, []) + group
        return out
    return split(-1, len(points) - 1, ids)


def revert(p: Project, repo: Path, job: dict, e: dict, cmd, ids: list[str], run) -> dict:
    """The narrowest forward revert of the entry's change on the target's current tip that passes `ids`, as a local
    branch: its guilty commit alone when a bisect of the entry's commits (e['base']..e['sha'], bumps skipped, on `ids`
    alone, within BISECT_S) finds one, else that commit's task's commits, else the whole range, each wider try naming
    why the narrower one did not do. Adds `reverted` (its commits), `narrowed` (fewer than the range's), and
    `guilty` and `guilty_task` when known."""
    from . import gatejudge, push
    remote, _, branch = str(job["target"]).partition("/")
    try:
        tip = push._fetch(repo, remote, branch)
    except Exception as ex:
        return {"why": f"could not read {job['target']}: {ex}"}
    if not e.get("row") and not e.get("task"):   # a queue entry or a task's own push, never a batch's bump
        return {"why": "the first failing sha is the version bump, not an entry"}
    start = e.get("base") or ""
    if not start or start == e["sha"]:
        return {"why": f"no commits of its own to revert ({start[:10] or 'no base'}..{e['sha'][:10]})"}
    failed = lambda at, sel: _rerun_failed(run, cmd, at, sel)
    commits = _own_commits(repo, start, e["sha"])
    tries, why, found = [], [], {}
    if len(commits) > 1:
        guilty, note = _bisect(commits, ids, failed, time.monotonic() + BISECT_S)
        if guilty:
            task = _task_of(repo, guilty)
            found = {"guilty": guilty} | ({"guilty_task": task} if task else {})
            tries.append([guilty])
            mates = [c for c in commits if task and _task_of(repo, c) == task]
            if len(mates) > 1:
                tries.append(mates)
        else:
            why.append(note)
    tries.append(None)   # the whole range
    if not _failing_at_tip(job, run, cmd, job["sha"], ids):   # the bisect is long: a landing meanwhile may fix them
        return {"fixed_forward": True}
    for shas in tries:
        got = _revert_at(repo, job, e, tip, shas, ids, why, found, failed,
                         _change_label(p, _owner(p.db, e, found.get("guilty_task") if shas else None)))
        if "revert_head" in got:
            if not _failing_at_tip(job, run, cmd, job["sha"], ids):   # likewise while the revert was checked
                _git(repo, "branch", "-q", "-D", got["revert_branch"])
                return {"fixed_forward": True}
            return found | got | {"reverted": shas or commits or [e["sha"]], "narrowed": bool(shas)} \
                | ({"narrow_why": "; ".join(why)} if why else {})
        why.append(got["why"])
    return found | {"why": "; ".join(why)}


def _change_label(p: Project, owner: int | None) -> str:
    """How a revert's commit message names the change, by the task it takes off (_owner): "#<task> <title>",
    else "" (its sha)."""
    t = p.db.task(int(owner)) if owner else None
    return f"#{t['id']} {t['title']}" if t else ""


def _own_commits(repo: Path, start: str, sha: str) -> list[str]:
    """The non-merge commits of start..sha, oldest first, without a push's version bump ([] when git cannot tell)."""
    from .push import BUMP_TRAILER
    r = _git(repo, "log", "--reverse", "--no-merges", "--format=%H%x00%B%x01", f"{start}..{sha}")
    if r.returncode:
        return []
    rows = [c.strip().split("\0", 1) for c in r.stdout.split("\x01") if c.strip()]
    return [c[0] for c in rows if f"{BUMP_TRAILER}:" not in (c[1] if len(c) > 1 else "")]


def _task_of(repo: Path, sha: str) -> int | None:
    """The task a commit names: its subject's trailing "(#N)" or a "Task: #N" trailer; None when it names none."""
    r = _git(repo, "log", "-1", "--format=%B", sha)
    if r.returncode != 0:
        return None
    subject, _, rest = r.stdout.partition("\n")
    m = _SUBJECT_ID.search(subject) or _TASK_OF.search(rest)
    return int(m.group(1)) if m else None


def _bisect(commits: list[str], ids: list[str], failed, deadline: float) -> tuple[str, str]:
    """(the first of `commits` at which any of `ids` fails, "") given they pass before the first and fail at the
    last; ("", why) when a run could not tell or the bisect passed `deadline`."""
    lo, hi = -1, len(commits) - 1
    while hi - lo > 1:
        if time.monotonic() > deadline:
            return "", f"the bisect of {len(commits)} commits passed its {BISECT_S} s limit"
        mid = (lo + hi) // 2
        bad = failed(commits[mid], ids)
        if bad is None:
            return "", f"the rerun at {commits[mid][:10]} could not tell"
        lo, hi = (lo, mid) if bad else (mid, hi)
    return commits[hi], ""


def _revert_at(repo: Path, job: dict, e: dict, tip: str, shas: list[str] | None, ids: list[str],
               why: list[str], found: dict, failed, label: str = "") -> dict:
    """One try of revert(): `shas` (None: the entry's whole range) reverted on `tip`, committed, fetched as
    ttp/postland-revert-<sha>, then checked to pass `ids`. The commit message names the change by `label`
    ("#<task> <title>"), never its branch slug, and passes the local leak patterns: it becomes installed
    content in the batch changeset."""
    from . import cleantree
    start = e["base"]
    tree = cleantree.Checkout(repo, tip, str(Path(job["path"]).parent))
    try:
        g = lambda *a: _git(tree.path, "-c", "user.name=ttp", "-c", "user.email=ttp@localhost", *a)
        r = g("revert", "--no-edit", "--no-commit", *(reversed(shas) if shas else [f"{start}..{e['sha']}"]))
        what = (f"{', '.join(s[:10] for s in shas)} of {start[:10]}..{e['sha'][:10]}" if shas
                else f"{start[:10]}..{e['sha'][:10]}")
        if r.returncode != 0:
            return {"why": f"the revert of {what} does not apply on {tip[:10]}: {(r.stderr or r.stdout).strip()[:300]}"}
        if shas:   # git revert's own line per commit, so the landed and live checks see each one taken out
            gt = f" (task #{found['guilty_task']})" if found.get("guilty_task") else ""
            body = ("".join(f"This reverts commit {s}.\n" for s in shas) +
                    f"\nOnly {what}: the guilty commit {found['guilty'][:10]}{gt}"
                    + (" and its task's other commits" if len(shas) > 1 else "") + "; the rest stays")
        else:
            body = f"Reverts {start[:10]}..{e['sha'][:10]}"
        body += f"; failing: {' '.join(ids)}" + (f"\n\nNot narrower: {'; '.join(why)}" if why else "")
        r = g("commit", "-q", "-m", leakfile.scrub(f"Revert {label or e['sha'][:10]}: post-landing tests fail\n\n{body}"))
        head = _git(tree.path, "rev-parse", "HEAD").stdout.strip()
        name = f"ttp/postland-revert-{e['sha'][:10]}"
        if r.returncode or _git(repo, "fetch", "-q", str(tree.path), f"+HEAD:refs/heads/{name}").returncode:
            return {"why": f"the revert commit of {what} could not be made"}
    finally:
        tree.close()
    still = failed(head, ids)
    if still is None or still:
        return {"why": f"the revert {head[:10]} of {what} does not pass {' '.join(sorted(still or ids))}"}
    return {"revert_branch": name, "revert_head": head}


def main(argv: list[str]) -> int:
    job_path = Path(argv[0])
    job = json.loads(job_path.read_text())
    p = Project(Path(os.environ["TTP_PROJECT"]))
    try:
        got = drive(p, job)
    except Exception as ex:
        got = {"outcome": "error", "why": f"{type(ex).__name__}: {ex}"[:1000]}
    durable_write(job_path.with_suffix(".result.json"), json.dumps(got))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
