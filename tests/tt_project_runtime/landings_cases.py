# The landing time breakdown (runtime/ttp/landings.py: `ttp landings`, the open tasks' blocking step, the daily
# review lines) and the ETA ledger with calibration (runtime/ttp/etaledger.py: `ttp eta --calibration`) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
from __future__ import annotations

import json


def _landed_code(p, now, created=-7200, runs=((-6600, -6000),), pushed=-1000, title="landed change"):
    """A done code task created at `now+created` whose runs are (start, end) offsets and whose commit was pushed at `now+pushed`."""
    tid = p.db.add_task(title, "s", kind="code", status="done")
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now + created, now + pushed, tid))
    for a, b in runs:
        p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?, 'worker', ?, ?, 'ok')",
               (tid, now + a, now + b))
    p.db.x("INSERT INTO push_queue(task,branch,head,target,status,created,updated,pushed_sha) VALUES(?,?,?,?,?,?,?,?)",
           (tid, "b", "h", "t", "pushed", now + pushed - 300, now + pushed, "abc1234"))
    return tid


def test_landings_split_the_wall_time_into_queue_run_and_gaps_that_add_up(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    tid = _landed_code(p, now, created=-7200, runs=((-6600, -6000), (-5000, -4400)), pushed=-1000)
    rows = landings.landed(p.db, now - 86400, now)
    assert [r["task"] for r in rows] == [tid]
    b = rows[0]
    assert b["total_s"] == pytest.approx(6200)
    assert b["queue_first_s"] == pytest.approx(600)          # created to the first run
    assert b["run_s"] == pytest.approx(1200) and b["runs"] == 2
    assert sum(b["causes"].values()) == pytest.approx(b["total_s"])   # every second has one cause
    assert b["causes"]["run"] == pytest.approx(1200)
    assert b["gap_s"] == pytest.approx(b["total_s"] - 1200 - 600)
    sm = landings.summary(rows)
    assert sm["count"] == 1 and sm["median_s"] == pytest.approx(6200) and sm["runs_per_task"]["mean"] == 2
    assert sm["slowest"][0]["task"] == tid
    assert "landed" in landings.text(sm, 1) or "1" in landings.text(sm, 1)


def test_landings_name_the_cause_of_a_gap_between_runs(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    tid = _landed_code(p, now, created=-7200, runs=((-7000, -6500), (-3000, -2500)), pushed=-1000)
    # Between the runs the task waited on a job it owns, said by its own event.
    p.db.x("INSERT INTO events(ts, source, kind, text, task, data) VALUES(?,?,?,?,?,?)",
           (now - 6400, "daemon", "task_waiting", "waiting", tid, '{"wait": "self", "why": "detached jobs"}'))
    p.db.x("INSERT INTO events(ts, source, kind, text, task, data) VALUES(?,?,?,?,?,?)",
           (now - 3100, "daemon", "task_queued", "queued", tid, "{}"))
    b = landings.landed(p.db, now - 86400, now)[0]
    assert sum(b["causes"].values()) == pytest.approx(b["total_s"])
    assert b["causes"].get("own job", 0) > 2000
    assert landings.dominant(b) == "own job"


def _waiting_event(p, now, tid, ago, **data):
    p.db.x("INSERT INTO events(ts, source, kind, text, task, data) VALUES(?,?,?,?,?,?)",
           (now - ago, "daemon", "task_waiting", "waiting", tid, json.dumps({"wait": "self", **data})))


def test_own_job_time_is_split_by_job_type_and_a_pooled_checks_wait_is_checks_time(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    tid = _landed_code(p, now, created=-9000, runs=((-8800, -8700), (-7000, -6900), (-5000, -4900),
                                                    (-3000, -2900), (-1500, -1400)), pushed=-1000)
    _waiting_event(p, now, tid, 8700, why="hand-off", **{"for": "the full required suite, detached", "probe": "ttp detach --check x.rc"})
    _waiting_event(p, now, tid, 6900, why="detached jobs", **{"for": "base proof of the new tests", "probe": "ttp detach --check y.rc"})
    _waiting_event(p, now, tid, 4900, why="detached jobs", **{"for": "claude plugin validate --strict", "probe": "ttp detach --check z.rc"})
    _waiting_event(p, now, tid, 2900, why="detached jobs", **{"for": "a bench sweep", "probe": "test $(date +%s) -ge 1"})
    _waiting_event(p, now, tid, 1400, why="hand-off", **{"for": "the full suite", "probe": "ttp checks --result /r/1"})
    b = landings.landed(p.db, now - 86400, now)[0]
    assert sum(b["causes"].values()) == pytest.approx(b["total_s"])
    assert set(b["own_job"]) == {"full suite", "targeted tests", "validate", "other"}
    assert sum(b["own_job"].values()) == pytest.approx(b["causes"]["own job"])
    assert b["own_job"]["full suite"] == pytest.approx(1700, abs=5)   # the wait on the pooled run counts as checks
    assert b["own_job"]["other"] > 0 and "targeted tests" in b["own_job"]   # `test` in a probe is no test run
    assert b["causes"]["checks run"] > 0
    assert landings.own_job_split([b]) == b["own_job"]
    assert landings.job_type({"for": "the full suite and plugin validate"}) == "full suite"
    assert landings.job_type({"for": "a bench", "probe": "ttp push --result /m"}) == "other"
    sm = landings.summary([b])
    line = next(x for x in landings.text(sm, 1).splitlines() if x.startswith("own job by job type: "))
    assert all(t in line for t in ("full suite", "targeted tests", "validate", "other"))


def test_landings_name_a_late_supersession_record_after_done_not_unknown(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    # Done after its one run; its change was found on the push branch under another commit only later.
    tid = p.db.add_task("already on the branch", "s", kind="code", status="done")
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 7200, now - 6400, tid))
    p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?, 'worker', ?, ?, 'ok')",
           (tid, now - 7000, now - 6500))
    p.db.x("INSERT INTO task_superseded(task, head, sha, ts) VALUES(?,?,?,?)", (tid, "h", "s", now - 1000))
    b = landings.landed(p.db, now - 86400, now)[0]
    assert b["landed"] == pytest.approx(now - 1000)
    assert b["causes"].get("late landing record") == pytest.approx(5500)
    assert "unknown" not in b["causes"]


def _commit_at(p, when: float, msg: str) -> str:
    """A commit in the project's repo whose committer date is `when`: the time a change reaches the
    push branch is read from it."""
    import os as _os
    import subprocess as _sp
    env = {**_os.environ, "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    _sp.run(["git", "-C", str(p.root), "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-q", "--allow-empty", "-m", msg], env=env, check=True)
    return _sp.run(["git", "-C", str(p.root), "rev-parse", "HEAD"],
                   capture_output=True, text=True).stdout.strip()


def test_landings_time_a_late_supersession_record_from_the_commit_that_landed(env):
    """A task recorded as superseded days after its work reached the push branch: its landing time is
    that commit's date, not the record's write time. A head that never reached the push branch dates
    nothing: the superseding commit's date or the record time stands."""
    import subprocess as _sp
    from ttp import landed, landings
    p = make(env)
    p.set_config("delivery.push_branch", _sp.run(["git", "-C", str(p.root), "rev-parse", "--abbrev-ref", "HEAD"],
                                                 capture_output=True, text=True).stdout.strip())
    now = time.time()
    tid = p.db.add_task("landed during a squash", "s", kind="code", status="done")
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 4 * 86400, now - 3.5 * 86400, tid))
    p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?, 'worker', ?, ?, 'ok')",
           (tid, now - 3.5 * 86400, now - 3.4 * 86400))
    head, squashing = _commit_at(p, now - 3 * 86400, "its change"), _commit_at(p, now - 1000, "the squash")
    p.db.x("INSERT INTO task_superseded(task, head, sha, ts) VALUES(?,?,?,?)",
           (tid, head, squashing, now - 1000))
    b = landings.landed(p.db, now - 8 * 86400, now, p=p)[0]
    assert b["landed"] == pytest.approx(now - 3 * 86400, abs=5)
    assert b["causes"].get("late landing record", 0) < 2 * 3600
    off, gone, old = (p.db.add_task(t, "s", kind="code", status="done") for t in
                      ("its head stayed on its own branch", "dropped after", "the work predates it"))
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?)", (now - 4 * 86400, off, gone))
    p.db.x("UPDATE tasks SET created=? WHERE id=?", (now - 950, old))
    _sp.run(["git", "-C", str(p.root), "checkout", "-q", "-b", "side"], check=True)
    side = _commit_at(p, now - 3 * 86400, "never on the push branch")
    for t, h in ((off, side), (gone, head), (old, head)):
        p.db.x("INSERT INTO task_superseded(task, head, sha, ts) VALUES(?,?,?,?)", (t, h, squashing, now - 900))
    p.db.x("INSERT INTO task_dropped(task, sha, ts, why) VALUES(?,?,?,'x')", (gone, squashing, now - 800))
    got = landed.landed_whens(p, [off, gone, old])
    assert got[off] == pytest.approx(now - 1000, abs=5)   # the squash commit, not the side head
    assert got[gone] is None                               # the drop verdict stands
    assert got[old] == pytest.approx(now - 950, abs=1)     # work older than the task: landed at creation


def test_landings_read_the_carrier_links_once_for_all_candidates(env, monkeypatch):
    from ttp import landed, landings
    p = make(env)
    now = time.time()
    for i in range(5):
        _landed_code(p, now, title=f"landed change {i}")
    calls = []
    real = landed._links
    monkeypatch.setattr(landed, "_links", lambda db, after, **kw: calls.append(after) or real(db, after, **kw))
    assert len(landings.landed(p.db, now - 86400, now)) == 5
    assert len(calls) <= 2   # the candidates' landing times and the painted tasks' carriers, not one per task


def test_landings_open_task_shows_its_current_step_and_how_long(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    tid = p.db.add_task("waiting change", "s", kind="code", status="queued")
    p.db.x("UPDATE tasks SET created=? WHERE id=?", (now - 1800, tid))
    got = landings.blocking(p.db, None, now)
    assert got[tid]["step"] == "queue" and got[tid]["waited_s"] == pytest.approx(1800, abs=5)
    assert landings.blocking_words(got[tid]).startswith("in queue for ")
    p.db.update_task(tid, status="running")
    p.db.x("INSERT INTO runs(task, role, started, status) VALUES(?, 'worker', ?, 'running')", (tid, now - 300))
    got = landings.blocking(p.db, None, now)
    assert got[tid]["step"] == "run" and landings.blocking_words(got[tid]).startswith("running for ")


def test_landings_review_time_starts_when_the_review_s_fix_is_done_not_when_it_was_created(env):
    # A re-review is created with its fix and waits for it: that wait is the fix's time, not review time.
    from ttp import landings
    p = make(env)
    now = time.time()
    tid = _landed_code(p, now, created=-7200, runs=((-7000, -3600),), pushed=-600)
    rid = p.db.add_task(f"Review #{tid}: re-review", "s", kind="review", status="done", depends_on=[tid])
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 7100, now - 3000, rid))
    p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?, 'worker', ?, ?, 'ok')",
           (rid, now - 3500, now - 3200))
    ctx = landings.Ctx(p.db, [p.db.task(tid)], now, floor=now - 86400)
    review = [(a, b) for a, b, c in landings.intervals(ctx, p.db.task(tid), now) if c == "review"]
    assert review and min(a for a, _ in review) == pytest.approx(now - 3600)
    assert sum(b - a for a, b in review) == pytest.approx(400)


def _checks_wait_mark(p, tid, ts):
    p.db.x("INSERT INTO events(ts, source, kind, text, task, data) VALUES(?,?,?,?,?,?)",
           (ts, "daemon", "task_waiting", "waiting", tid, '{"wait": "self", "why": "checks"}'))


def test_landings_charge_checks_run_only_for_the_measured_check_not_the_wake_and_review_after_it(env):
    # A worker hands off waiting for its checks; the checks ran 100 s; the worker woke and the change was
    # reviewed much later. The marker's gap to the next run is review and wake latency, not checks.
    import json
    from ttp import landings
    p = make(env)
    now = time.time()
    tid = _landed_code(p, now, created=-7200, runs=((-7000, -6000),), pushed=-600)
    _checks_wait_mark(p, tid, now - 6000)
    (Path(p.db.path).parent / "checks-run-times.jsonl").write_text(
        json.dumps({"task": tid, "ts": now - 5800, "s": 100}) + "\n")
    rid = p.db.add_task(f"Review #{tid}: it", "s", kind="review", status="done", depends_on=[tid])
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 5800, now - 1500, rid))
    p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?, 'worker', ?, ?, 'ok')",
           (rid, now - 2000, now - 1500))
    b = landings.landed(p.db, now - 86400, now)[0]
    assert sum(b["causes"].values()) == pytest.approx(b["total_s"])
    assert b["causes"]["checks run"] == pytest.approx(200)      # the mark to the last measured run, not the 4000 s to the review
    assert b["causes"]["review"] >= 3500                         # the review outranks the unmeasured wait
    assert b["causes"].get("retry wait", 0) <= 300


def test_landings_keep_a_marked_checks_span_with_no_measured_run_as_checks_run(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    tid = _landed_code(p, now, created=-7200, runs=((-7000, -6000), (-3000, -2500)), pushed=-600)
    _checks_wait_mark(p, tid, now - 6000)
    b = landings.landed(p.db, now - 86400, now)[0]
    assert b["causes"]["checks run"] == pytest.approx(3000)     # nothing measured: the mark still says what it waited on
    assert "_MARKED" not in str(b) and "marker" not in str(b["causes"])


def test_landings_audit_lines_name_the_dominant_cause_and_queue_one_fix_only(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    _landed_code(p, now, created=-7200, runs=((-7000, -6500),), pushed=-600, title="slow landing")
    out = landings.audit_lines(p.db, now)
    assert any(x.startswith("slowest landings, 24 h") for x in out)
    top = [x for x in out if x.startswith("top recurring landing delay")]
    assert top and "queue one fix task titled 'landing time: " in top[0]
    cause = top[0].split("landing delay, 7 d: ")[1].split(" ")[0:1]
    # Once a fix task for the cause is open, the line says so and asks for no duplicate.
    for c in landings.CAUSES:
        p.db.add_task(landings.FIX_TITLE + c, "s", kind="code")
    out = landings.audit_lines(p.db, now)
    assert not any("queue one fix task" in x for x in out)
    assert cause


def _landed_with_review(p, landed_at, review_wait_s):
    """A landed code task with a review that waits `review_wait_s` between the code run and its own run."""
    created = landed_at - (review_wait_s + 1000)
    tid = p.db.add_task("reviewed change", "s", kind="code", status="done")
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (created, landed_at, tid))
    p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?, 'worker', ?, ?, 'ok')",
           (tid, created + 100, created + 400))
    rid = p.db.add_task(f"Review #{tid}", "s", kind="review", status="done", depends_on=[tid])
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?",
           (created + 400, created + 700 + review_wait_s, rid))
    p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?, 'worker', ?, ?, 'ok')",
           (rid, created + 400 + review_wait_s, created + 700 + review_wait_s))
    p.db.x("INSERT INTO push_queue(task,branch,head,target,status,created,updated,pushed_sha) VALUES(?,?,?,?,?,?,?,?)",
           (tid, "b", "h", "t", "pushed", landed_at - 300, landed_at, "abc1234"))


def test_the_landing_delay_line_grades_every_landing_of_the_week_and_reports_the_delay_per_landing(env):
    # Intervals are recomputed from the records on every read, so each landing of the window is graded
    # by the rule in force now: a landing from days ago counts beside today's.
    from ttp import landings
    p = make(env)
    now = time.time()
    _landed_with_review(p, now - 3 * 86400, 6000)   # a 6300 s review wait, landed 3 days ago
    _landed_with_review(p, now - 3600, 600)          # a 900 s one, landed within 24 h
    out = landings.audit_lines(p.db, now)
    top = [x for x in out if x.startswith("top recurring landing delay")]
    assert top and "review 2.0 h" in top[0] and "of 2 landings" in top[0]
    assert "review delay: 24 h 15 min per landing (n=1), 7 d 1.0 h per landing (n=2)" in out


def test_a_landed_fix_covers_the_stage_only_while_no_landing_after_it_shows_the_delay(env):
    # The flag reads the rows landed after the stage's most recent landed fix: a fix covers the
    # rows before it, an open task stops a second one, and a delay after the fix asks again.
    from ttp import landings
    p = make(env)
    now = time.time()
    _landed_with_review(p, now - 5 * 86400, 6000)   # a long review wait, landed before the fix
    rid = p.db.add_task(landings.FIX_TITLE + "review", "s", kind="code", status="done")
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 8 * 86400, now - 4 * 86400, rid))
    top = [x for x in landings.audit_lines(p.db, now) if x.startswith("top recurring landing delay")]
    assert top and "no fix task needed" in top[0] and "queue one fix task" not in top[0]
    _landed_with_review(p, now - 1800, 6000)         # the delay shows again after the fix
    top = [x for x in landings.audit_lines(p.db, now) if x.startswith("top recurring landing delay")]
    assert "queue one fix task" in top[0]
    p.db.x("UPDATE tasks SET status='open' WHERE id=?", (rid,))   # open: no second task is queued
    top = [x for x in landings.audit_lines(p.db, now) if x.startswith("top recurring landing delay")]
    assert "a task for it is open" in top[0] and "queue one fix task" not in top[0]
    p.db.x("UPDATE tasks SET status='failed' WHERE id=?", (rid,))  # a fix that failed fixed nothing
    top = [x for x in landings.audit_lines(p.db, now) if x.startswith("top recurring landing delay")]
    assert "queue one fix task" in top[0]
    # the daily review's own task quotes the line in its spec: it covers nothing
    sid = p.db.add_task("daily review", "queue one fix task titled 'landing time: review', at most one",
                        kind="work", status="done", origin="schedule")
    top = [x for x in landings.audit_lines(p.db, now) if x.startswith("top recurring landing delay")]
    assert "queue one fix task" in top[0]
    # a task names its stage in its spec too
    fid = p.db.add_task("ETA calibration", "this task also covers the 'landing time: review' follow-up",
                        kind="code", status="done")
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 9 * 86400, now - 900, fid))
    top = [x for x in landings.audit_lines(p.db, now) if x.startswith("top recurring landing delay")]
    assert "queue one fix task" not in top[0]
    # what counts is when a done fix finished, not when it was created
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 9 * 86400, now - 3 * 86400, fid))
    top = [x for x in landings.audit_lines(p.db, now) if x.startswith("top recurring landing delay")]
    assert "queue one fix task" in top[0]


def test_a_never_fixed_delay_asks_for_a_fix_even_on_a_quiet_day(env):
    # A delay no fix ever landed for asks for a fix task on its 7 d record; the day's landings do
    # not decide it (a clean or empty 24 h is not evidence the delay stopped).
    from ttp import landings
    p = make(env)
    now = time.time()
    _landed_with_review(p, now - 3 * 86400, 6000)   # a long review wait, landed 3 days ago
    _landed_code(p, now, created=-1000, runs=((-1000, -400),), pushed=-300, title="clean")   # within 24 h, no review
    out = landings.audit_lines(p.db, now)
    top = [x for x in out if x.startswith("top recurring landing delay")]
    assert top and "review" in top[0] and "queue one fix task" in top[0] and "no fix task needed" not in top[0]
    assert "review delay: 24 h 0 s per landing (n=1), 7 d 52 min per landing (n=2)" in out
    q = make(env)                                    # nothing landed in 24 h: the record still asks
    _landed_with_review(q, now - 3 * 86400, 6000)
    top = [x for x in landings.audit_lines(q.db, now) if x.startswith("top recurring landing delay")]
    assert "queue one fix task" in top[0]


def test_landings_push_batch_deaths_are_counted_by_cause(env):
    from ttp import landings
    p = make(env)
    now = time.time()
    for text in ("daemon restarted after a reboot", "worker was killed", "host reboot", "ended before writing an outcome (a reboot, a kill or a crash)"):
        p.db.x("INSERT INTO events(ts, source, kind, text) VALUES(?,?,?,?)", (now - 100, "push", "push_batch_died", text))
    got = landings.push_batch_deaths(p.db, now - 86400)
    assert got["count"] == 4 and got["causes"] == {"reboot": 2, "kill": 1, "no outcome written": 1}
    assert landings.push_batch_deaths(p.db, now)["count"] == 0


def test_eta_ledger_records_once_settles_on_landing_and_calibrates(env):
    from ttp import etaledger
    p = make(env)
    now = time.time()
    tid = _landed_code(p, now, created=-7200, runs=((-7000, -6500),), pushed=-600)
    e = {"end": now - 7000 + 1000, "path": [tid]}
    assert etaledger.record(p.db, p, [(f"t{tid}", "code", e)], now - 7000) == 1
    assert etaledger.record(p.db, p, [(f"t{tid}", "code", e)], now - 6990) == 0      # repeated within the hour
    assert etaledger.settle(p.db, now) == 1
    assert etaledger.settle(p.db, now) == 0                                          # once
    cal = etaledger.calibration(p.db, now, {})
    assert cal["count"] == 1 and cal["median_ratio"] == pytest.approx(6400 / 1000, rel=0.05)
    assert cal["share_by_conservative"] == 0
    assert "1 delivered" in etaledger.line(cal) and "target 80%" in etaledger.line(cal)
    assert "no delivered ETA yet" in etaledger.line(etaledger.calibration(p.db, now, {}, days=0.0001))


def test_eta_ledger_is_append_only_and_off_switch_records_nothing(env):
    from ttp import etaledger
    p = make(env)
    now = time.time()
    e = {"end": now + 3600, "path": []}
    assert etaledger.record(p.db, p, [("t1", "code", e)], now) == 1
    before = etaledger._path(p.db).read_text()
    etaledger.record(p.db, p, [("t2", "code", e)], now)
    assert etaledger._path(p.db).read_text().startswith(before)
    assert etaledger.record(p.db, {"eta": {"ledger": False}}, [("t3", "code", e)], now) == 0


def test_eta_ledger_backfills_promises_from_obligation_records_once(env):
    from ttp import etaledger
    p = make(env)
    now = time.time()
    from ttp import obligations
    p.db.set_kv(obligations.KV, {"next": 2, "runs": {}, "items": {"o1": {
        "id": "o1", "text": "deliver", "created": now - 7200, "owners": {},
        "promise": {"due": now - 3600, "set_at": now - 7200}, "receipt": {"at": now - 4000}}}})
    assert etaledger.backfill(p.db, now) == 2
    assert etaledger.backfill(p.db, now) == 0
    pr = etaledger.pairs(etaledger.read(p.db), now - 86400 * 2)
    assert pr and pr[0]["actual"] == pytest.approx(3200) and pr[0]["promised"] == pytest.approx(3600)


def test_eta_calibration_keeps_default_dues_out_of_the_quoted_ratio_and_the_headline_on_a_line_of_their_own(env):
    # A due nobody named (the default due of an untimed order) is no quoted ETA: it is counted apart.
    from ttp import etaledger, obligations
    p = make(env)
    now = time.time()
    p.db.set_kv(obligations.KV, {"next": 3, "runs": {}, "items": {
        "o1": {"id": "o1", "text": "named due", "created": now - 7200, "owners": {},
               "promise": {"due": now - 3600, "set_at": now - 7200, "timed": True}, "receipt": {"at": now - 4000}},
        "o2": {"id": "o2", "text": "default due", "created": now - 7200, "owners": {},
               "promise": {"due": now - 3600, "set_at": now - 7200, "timed": False}, "receipt": {"at": now - 7000}}}})
    assert etaledger.backfill(p.db, now) == 4
    cal = etaledger.calibration(p.db, now, {})
    assert cal["count"] == 1 and cal["count_quoted"] == 1
    assert cal["median_ratio"] == pytest.approx(3200 / 3600) == cal["median_ratio_quoted"]
    assert cal["count_default"] == 1 and cal["median_ratio_default"] == pytest.approx(200 / 3600)
    ln = etaledger.line(cal).splitlines()
    assert "quoted dues 0.89 (n=1)" in ln[0] and "0.06" not in ln[0]
    assert ln[1] == "ETA default dues (no time named; not in the ratio above): 0.06 (n=1)"


def test_eta_factor_is_bounded_needs_samples_and_has_an_off_switch(env):
    from ttp import eta, etaledger
    p = make(env)
    now = time.time()
    rows = []
    for i in range(11):   # eleven code deliveries that took 10x the raw ETA
        rows.append({"ts": now - 5000 - i, "ref": f"t{100 + i}", "kind": "code", "src": "state", "likely": now - 5000 - i + 100,
                     "shown": now - 5000 - i + 100, "conservative": now - 5000 - i + 200})
        rows.append({"ts": now - 10, "ref": f"t{100 + i}", "delivered": now - 5000 - i + 1000})
    etaledger._append(p.db, rows)
    f = etaledger.factors(p.db, p, now)
    assert f["factors"]["code"] == 6.0                    # clamped to the upper bound
    p.db.set_kv("eta_factors", f)
    e = {"end": now + 1000, "path": []}
    got = etaledger.shown(p.db, e, now, "code")
    assert got["end"] == pytest.approx(now + 6000) and got["raw_end"] == e["end"] and got["factor"] == 6.0
    assert got["conservative"] > got["end"]
    # A long outside-work leg whose p90 walk ends before the x6 likely time: neither conservative time
    # is earlier than the likely one, in `ttp eta`, its --json, STATE's line or the ledger row.
    leg = {"end": now + 10.4 * 3600, "p90_end": now + 18.8 * 3600, "why": None, "overrun": False,
           "path": [7], "legs": [("outside work", 10.35 * 3600)]}
    got = etaledger.shown(p.db, leg, now, "code")
    assert got["end"] == pytest.approx(now + 62.4 * 3600) and got["raw_p90_end"] == leg["p90_end"]
    assert got["conservative"] >= got["end"] and got["p90_end"] >= got["end"]
    assert "conservative" in eta.field(got, p, now) and "corrected x6" in eta.text(got, p, now)
    etaledger.record(p.db, p, [("t7", "code", got), ("t8", "code", {**got, "conservative": now})], now, src="cli")
    rows = [r for r in etaledger.read(p.db) if r.get("ref") in ("t7", "t8")]
    assert len(rows) == 2 and all(r["conservative"] >= r["shown"] for r in rows), rows
    assert etaledger.shown(p.db, e, now, "work")["end"] == e["end"]                  # no samples: untouched
    off = etaledger.factors(p.db, {"eta": {"correction": False}}, now)
    p.db.set_kv("eta_factors", off)
    assert etaledger.factor(p.db, "code") == 1.0 and eta.corrected(p.db, e, now)["end"] == e["end"]
    few = etaledger.factors(p.db, {"eta": {"min_samples": 50}}, now)
    assert few["factors"] == {}


def test_eta_factor_follows_a_measured_miss_up_to_the_clamp(env):
    """Code deliveries that take 5x the raw estimate get a x5 correction, not one capped below it."""
    from ttp import etaledger
    p = make(env)
    now = time.time()
    rows = []
    for i in range(11):
        rows.append({"ts": now - 5000 - i, "ref": f"t{300 + i}", "kind": "code", "src": "state", "likely": now - 5000 - i + 100,
                     "shown": now - 5000 - i + 100, "conservative": now - 5000 - i + 200})
        rows.append({"ts": now - 10, "ref": f"t{300 + i}", "delivered": now - 5000 - i + 500})
    etaledger._append(p.db, rows)
    assert etaledger.factors(p.db, p, now)["factors"]["code"] == 5.0


def test_eta_factor_is_per_kind_holds_under_its_own_correction_and_needs_ten(env):
    """Per kind, from 10 deliveries in the last 7 days: a kind whose ETAs already carry a 0.7 factor and land
    on the promised time keeps 0.7 (measured against the raw estimate, so a right factor does not undo
    itself); a kind with 9 deliveries gets none, and an older delivery is out of the window."""
    from ttp import etaledger
    p = make(env)
    now = time.time()
    rows = []
    for i in range(10):   # raw 1000 s, promised 700 s (x0.7 in use), delivered at 700 s
        ts = now - 5000 - i
        rows += [{"ts": ts, "ref": f"c{i}", "kind": "code", "src": "state", "likely": ts + 1000, "shown": ts + 700,
                  "conservative": ts + 1400}, {"ts": now - 10, "ref": f"c{i}", "delivered": ts + 700}]
    for i in range(9):    # review: 3x late, but only 9 deliveries
        ts = now - 5000 - i
        rows += [{"ts": ts, "ref": f"r{i}", "kind": "review", "src": "state", "likely": ts + 100, "shown": ts + 100,
                  "conservative": ts + 200}, {"ts": now - 10, "ref": f"r{i}", "delivered": ts + 300}]
    old = now - 8 * 86400   # a tenth review delivery, 8 days old
    rows += [{"ts": old, "ref": "r9", "kind": "review", "src": "state", "likely": old + 100, "shown": old + 100,
              "conservative": old + 200}, {"ts": old + 300, "ref": "r9", "delivered": old + 300}]
    etaledger._append(p.db, rows)
    f = etaledger.factors(p.db, p, now)
    assert f["factors"] == {"code": 0.7}
    p.db.set_kv("eta_factors", f)
    assert etaledger.factor(p.db, "code") == 0.7 and etaledger.factor(p.db, "review") == 1.0


def test_eta_cli_calibration_and_landings_commands_run(env, capsys):
    from ttp import cli
    p = make(env)
    now = time.time()
    _landed_code(p, now)
    for argv in (["eta", p.name, "--calibration"], ["landings", p.name, "--days", "7", "--json"],
                 ["landings", p.name, "--top", "3"]):
        cli.main(argv)
    out = capsys.readouterr().out
    assert "ETA calibration" in out and '"count"' in out
