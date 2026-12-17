# Landing check time tests (gatetime) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file. Add new
# gatetime tests here.
from __future__ import annotations


def test_gate_time_is_recorded_by_each_passing_push_check_and_measured_over_a_day_and_the_last_runs(env):
    from ttp import gatetime, push
    p = make(env)
    assert gatetime.status_line(p.state, p.config()) == ""
    push.record_check_s(p, 120)   # the push path's record of a passing push check run keeps its history
    now = time.time()
    for i, s in enumerate([900, 300, 240, 200, 180, 160, 150, 140, 130, 120]):   # all older than a day
        gatetime.record(p.state, s, now=now - 2 * 86400 + i)
    gatetime.record(p.state, 0)   # no sample
    st = gatetime.stats(p.state, now)
    assert st["day"] == {"n": 1, "median_s": 120.0, "p90_s": 120.0}
    assert st["last"]["n"] == 10 and st["last"]["median_s"] == 170.0 and st["last"]["p90_s"] == 300.0
    line = gatetime.status_line(p.state, p.config(), now)
    assert line.startswith("landing checks: 24 h median 2.0 min") and "over the" not in line
    from ttp import audit
    assert any(x.startswith("landing checks:") for x in audit.lines(p.db, now=now, p=p))


def test_gate_time_over_smoke_max_raises_one_coordinator_observation_a_day_naming_the_slowest_tests(env):
    from ttp import gatetime
    from ttp.daemon import Daemon
    p = make(env)
    now = time.time()
    for i in range(10):
        gatetime.record(p.state, 700 + i, now=now - 100 + i)
    logs = p.state / "pushes"
    logs.mkdir(exist_ok=True)
    (logs / "t1-a.log").write_text("== slowest durations ==\n95.10s call     tests/a.py::test_slow\n"
                                   "3.00s setup    tests/a.py::test_slow\nttp-suite:    40.00s tests/b.py::test_mid\n")
    assert "over the 5.0 min smoke limit" in gatetime.status_line(p.state, p.config(), now)
    d = Daemon(p.base)
    d.check_gate_time(every_s=0, now=now)
    d.check_gate_time(every_s=0, now=now + 60)   # once a day
    rows = p.db.q("SELECT kind, status, text FROM events WHERE fingerprint LIKE 'gate_slow:%'")
    assert len(rows) == 1 and rows[0]["status"] == "queued"
    text = rows[0]["text"]
    assert "tests/a.py::test_slow 95s, tests/b.py::test_mid 40s" in text and "delivery.post_land_checks" in text
    # one priority-1 test speed-up task, naming the slowest tests; never a second while it is open
    speed = p.db.q("SELECT id, priority, kind, spec, status FROM tasks WHERE labels LIKE '%\"test_speed\"%'")
    assert len(speed) == 1 and speed[0]["priority"] == 1 and speed[0]["kind"] == "code"
    assert f"task #{speed[0]['id']}" in text
    assert "urgent:" in speed[0]["spec"] and "tests/a.py::test_slow: 95s" in speed[0]["spec"]
    assert "already open" in gatetime.flag(p.db, p.state, {}, logs, now + 86400)
    assert len(p.db.q("SELECT id FROM tasks WHERE labels LIKE '%\"test_speed\"%'")) == 1
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (speed[0]["id"],))
    assert "Queued test speed-up task" in gatetime.flag(p.db, p.state, {}, logs, now + 4 * 86400)
    assert len(p.db.q("SELECT id FROM tasks WHERE labels LIKE '%\"test_speed\"%'")) == 2
    d.cfg = {**d.cfg, "checks": {**(d.cfg.get("checks") or {}), "smoke_max_s": 0}}   # 0: off
    assert gatetime.flag(p.db, p.state, d.cfg, logs, now + 2 * 86400) == ""
    # under the limit: nothing
    assert gatetime.flag(p.db, p.state, {"checks": {"smoke_max_s": 1000}}, logs, now + 2 * 86400) == ""
    # no --durations lines: it says how to get them
    (logs / "t1-a.log").write_text("5 passed\n")
    assert "--durations=30" in gatetime.flag(p.db, p.state, {}, logs, now + 3 * 86400)


def test_post_land_checks_and_smoke_max_s_are_known_settings_and_post_land_checks_are_validated(env):
    from ttp import project
    good = {"delivery": {"post_land_checks": ["pytest -q tests", {"run": "make long", "host": "local"}]},
            "checks": {"smoke_max_s": 300}}
    assert not [x for x in project.config_problems(good) if "post_land" in x or "smoke_max" in x]
    bad = project.config_problems({"delivery": {"post_land_checks": [{"host": "local"}]}})
    assert any(x.startswith("delivery.post_land_checks:") for x in bad)
    assert gatetime_default_is_five_minutes()


def test_smoke_max_s_is_an_account_key_the_project_value_overrides(env):
    from ttp import cli, gatetime
    cli.main(["config", "--account", "checks.smoke_max_s", "900"])
    assert gatetime.max_s({}) == 900, "unset in the project: the account's"
    assert gatetime.max_s({"checks": {"smoke_max_s": 120}}) == 120, "project first"
    assert gatetime.max_s({"checks": {"smoke_max_s": "x"}}) == 900, "malformed: the account's"


def gatetime_default_is_five_minutes() -> bool:
    from ttp import gatetime
    return gatetime.max_s({}) == 300 == gatetime.max_s({"checks": {"smoke_max_s": "x"}}) and gatetime.AIM_S == 240


def test_waits_line_gives_checks_wait_to_start_and_approved_to_landed_and_a_checks_run_records_its_wait(
        env, tmp_path, monkeypatch, capsys):
    from ttp import audit, cli, gatetime
    p = make(env)
    now = time.time()
    assert gatetime.waits_line(p.db, p.state, now) == ""
    for i, s in enumerate([0, 60, 600, 7200, 8100]):   # 0: started at once, still a sample
        gatetime.record_wait(p.state, s, now=now - 3600 + i)
    gatetime.record_wait(p.state, 99999, now=now - 2 * 86400)   # older than a day
    q = "INSERT INTO push_queue(task,branch,head,target,status,created,updated) VALUES(?,?,?,?,?,?,?)"
    for t, (created, st) in enumerate([(now - 7200, "landed"), (now - 3600, "pushed"), (now - 60, "approved")], 1):
        p.db.x(q, (t, f"b{t}", f"h{t}", "main", st, created, now - 10))
    line = gatetime.waits_line(p.db, p.state, now)
    assert line == ("waits (24 h): checks to start median 10 min, p90 2 h 15 min (5 runs); "
                    "approved to landed median 1 h 29 min, p90 1 h 59 min (2 changes)"), line
    assert any(x.startswith("waits (24 h): checks to start") and "approved" not in x
               for x in audit.lines(p.db, now=now, p=p))
    # A full `ttp checks` run keeps how long it waited from its arrival to its start.
    p2, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    before = len(gatetime._rows(p2.state, gatetime.WAIT_LOG))
    monkeypatch.setattr(cli, "_checks_arrived", lambda: time.time() - 120)
    cli.main(["checks", "--", "true"])
    rows = gatetime._rows(p2.state, gatetime.WAIT_LOG)
    assert len(rows) == before + 1 and 119 <= rows[-1][1] < 200, rows


def test_slow_landing_check_advice_never_moves_tests_to_post_land_checks_while_nothing_runs_them(env):
    # Until this release runs delivery.post_land_checks after landing, no advice (the gate_slow observation,
    # the `ttp status` line, the guide) tells a coordinator to move tests there: they would not run at all.
    from ttp import gatetime
    runs = getattr(gatetime, "POST_LAND_RUNS", False)
    p = make(env)
    now = time.time()
    for i in range(10):
        gatetime.record(p.state, 700 + i, now=now - 100 + i)
    line = gatetime.status_line(p.state, p.config(), now)
    text = gatetime.flag(p.db, p.state, p.config(), p.state / "no-logs", now)
    guide = (RUNTIME.parent / "docs" / "guide.md").read_text()
    smoke = guide[guide.index("- Smoke before landing:"):]
    smoke = smoke[:smoke.index("\n- ")]
    for said in (line, text, smoke):
        assert "post_land_checks" in said, said
        assert ("not run" in said or "nothing runs" in said) != runs, said
        assert runs or "which run after landing" not in said, said
    # The flag tells the truth: while it is off, no runtime module but the setting's own reads the list.
    readers = sorted(f.name for f in (RUNTIME / "ttp").glob("*.py")
                     if "post_land_checks" in f.read_text() and f.name not in ("project.py", "gatetime.py"))
    assert runs or not readers, readers


def test_ttp_checks_records_one_wait_per_arrival_and_keeps_its_arming_out_of_os_environ(env, tmp_path, monkeypatch):
    # A rerun keeping its arrival records no second wait; a later run with its own arrival records its own,
    # and the arming env reaches only the run's commands, never this process.
    from ttp import cli, gatetime
    monkeypatch.delenv(gatetime.ADMISSION_ENV, raising=False)   # armed when this test runs inside `ttp checks`
    p, repo, run, git = _checks_repo(env, tmp_path, monkeypatch)
    arrived = time.time() - 60
    monkeypatch.setattr(cli, "_checks_arrived", lambda: arrived)
    cli.main(["checks", "--", "true"])
    cli.main(["checks", "--fresh", "--", "true"])
    assert gatetime.ADMISSION_ENV not in os.environ
    assert len(gatetime._rows(p.state, gatetime.WAIT_LOG)) == 1
    monkeypatch.setattr(cli, "_checks_arrived", lambda: time.time() - 60)
    cli.main(["checks", "--fresh", "--", "true"])
    assert len(gatetime._rows(p.state, gatetime.WAIT_LOG)) == 2


# Post-landing checks (postland): after a landing, delivery.post_land_checks run on the pushed sha; a new failure
# is bisected over the landed entries, the guilty one reverted forward through the push queue, one fix task queued.
_PL_FAIL = "printf 'FAILED tests/t.py::test_x - boom\\n= 1 failed in 0.1s =\\n'; exit 1"
_PL_PASS = "echo '= 1 passed in 0.1s ='"


def _pl_land(env, tmp_path, monkeypatch, check, n=3, bad_at=None, rows_reversed=False):
    """A project whose push branch up/main got one batch of `n` entries (entry `bad_at` adds a file named bad)
    plus a version bump, recorded as pushed (`bad_at` may be {entry: file content}); post_land_checks = [check]; the driver runs inline. rows_reversed:
    the queue rows are added last entry first (a batch replays in priority order, not id order)."""
    import json as _json
    import subprocess as sp
    from ttp import postland
    p = make(env)
    g = lambda *a: sp.run(["git", "-C", str(p.root), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, text=True).stdout.strip()
    sp.run(["git", "init", "-q", "--bare", str(tmp_path / "up.git")], check=True)
    g("remote", "add", "up", str(tmp_path / "up.git"))
    tip, entries = g("rev-parse", "HEAD"), []
    for i in range(n):
        (p.root / f"pl{i}.txt").write_text(bad_at[i] if isinstance(bad_at, dict) and i in bad_at else
                                           "bad\n" if i == bad_at else "ok\n")
        g("add", f"pl{i}.txt"); g("commit", "-qm", f"entry {i}")
        entries.append(g("rev-parse", "HEAD"))
    (p.root / "PLVERSION").write_text("2\n"); g("add", "PLVERSION"); g("commit", "-qm", "bump")
    pushed = g("rev-parse", "HEAD")
    g("push", "-q", "up", "HEAD:refs/heads/main")
    now = time.time()
    p.db.x("INSERT INTO push_batches(id,marker,target,started,ended,outcome,pushed_sha,tip,finalized) "
           "VALUES(?,?,?,?,?,?,?,?,?)", ("b1", "m", "up/main", now - 60, now - 30, "pushed", pushed, tip, now - 30))
    for i, sha in (reversed if rows_reversed else list)(list(enumerate(entries))):
        t = p.db.add_task(f"change {i}", kind="review", status="done")
        p.db.x("INSERT INTO push_queue(task,branch,head,target,status,batch,created,updated,pushed_sha,landed_sha) "
               "VALUES(?,?,?,?,?,?,?,?,?,?)", (t, f"ch{i}", sha, "up/main", "landed", "b1", now, now, pushed, sha))
    p.set_config("delivery.post_land_checks", [check])

    def inline(p_, job):
        job.with_suffix(".result.json").write_text(_json.dumps(postland.drive(p_, _json.loads(job.read_text()))))
        return 0
    monkeypatch.setattr(postland, "spawn", inline)
    p._pl_tip = tip
    return p, g, pushed, entries


def test_post_land_checks_that_pass_record_the_pushed_sha_and_run_once_per_landing(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"grep -qs bad pl*.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\"")
    assert postland.tend(p, {}) == "", "no post_land_checks: nothing"
    assert postland.tend(p, p.config()).startswith(f"post-landing checks started on {pushed[:10]}")
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    st = p.db.kv(postland.KEY)
    assert st["last"] == {"outcome": "pass", "sha": pushed} and st["job"] is None
    assert postland.tend(p, p.config()) == "", "the same landing is not checked twice"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")


def test_post_land_checks_pin_the_lock_the_checked_landing_commits_not_the_roots_working_copy(env, tmp_path,
                                                                                               monkeypatch):
    """A tracked checks.python_lock pins the post-landing run as the checked landing commits it: an edit
    in the project root's working copy (another branch checked out, a pin in progress) never changes
    the env the landing is judged in."""
    from ttp import postland
    out = tmp_path / "lock-seen"
    check = "sh -c " + shlex.quote(
        f'cat "$TTP_CHECKS_PYTHON_LOCK" > {shlex.quote(str(out))}; echo "= 1 passed in 0.1s ="')
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, check)
    _fake_base(tmp_path, monkeypatch)
    p.set_config("checks.python_lock", "pl0.txt")
    (p.root / "pl0.txt").write_text("nosuchpkg==1\n")   # the working copy's: its env cannot be made
    assert postland.tend(p, p.config()).startswith(f"post-landing checks started on {pushed[:10]}")
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert out.read_text() == "ok\n", out.read_text()


def test_post_land_checks_on_a_lock_the_landings_changed_that_cannot_be_used_report_it_and_hold_nothing(
        env, tmp_path, monkeypatch):
    """A checks.python_lock the checked landings changed into one whose env cannot be made is theirs, never
    the host's: the run reports why it did not happen and no env fault holds later landings' checks."""
    from ttp import envfault, postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS, bad_at={0: "nosuchpkg==1\n"})
    _fake_base(tmp_path, monkeypatch)
    p.set_config("checks.python_lock", "pl0.txt")
    assert postland.tend(p, p.config()).startswith(f"post-landing checks started on {pushed[:10]}")
    assert postland.tend(p, p.config()) == "error"
    st = p.db.kv(postland.KEY)
    assert "the checks.python_lock these landings changed" in st["last"]["why"] and not st.get("env"), st
    assert not envfault.open_faults(p)


def test_post_land_checks_on_a_lock_missing_everywhere_wait_for_it_and_then_check_the_same_landings(
        env, tmp_path, monkeypatch):
    """A checks.python_lock git-ignored and missing in the project root too: the run says why it did not
    happen and records the env fault, never runs on the unpinned ambient env and never skips the landings:
    they wait, unchecked, while the fault stays open, and are checked once the lock file is there."""
    from ttp import envfault, postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    runnerenv, _ = _fake_base(tmp_path, monkeypatch)
    lock = _ignored_live_lock(p, p.root, missing=True)
    assert postland.tend(p, p.config()).startswith(f"post-landing checks started on {pushed[:10]}")
    said = postland.tend(p, p.config())
    assert said.startswith(f"post-landing checks on {pushed[:10]}: not run: ") and "is ignored by git and missing at" in said
    st = p.db.kv(postland.KEY)
    assert st["job"] is None and st["env"] in envfault.open_faults(p) and not st.get("last"), st
    assert postland.tend(p, p.config(), now=time.time() + 120) == ""   # still missing: the range waits
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("pytest==8.4.2\n")
    runnerenv.ensure(lock)   # its env made, as the fault's probe starts it in the background
    assert postland.tend(p, p.config(), now=time.time() + 240).startswith(
        f"post-landing checks started on {pushed[:10]}")
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")


def test_post_land_failure_is_bisected_to_its_entry_reverted_through_the_push_queue_and_one_fix_task_queued(
        env, tmp_path, monkeypatch):
    import subprocess as sp
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch,
                                     f"sh -c \"grep -qs bad pl*.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\"", n=3, bad_at=0,
                                     rows_reversed=True)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    fix = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert len(fix) == 1 and fix[0]["kind"] == "code" and "ch0" in fix[0]["title"], fix
    assert "tests/t.py::test_x" in fix[0]["spec"] and "the only ones to rerun" in fix[0]["spec"]
    rev = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Revert #%'")
    assert len(rev) == 1 and rev[0]["status"] == "pushing", rev
    rows = p.db.q("SELECT * FROM push_queue WHERE task=?", (rev[0]["id"],))
    assert len(rows) == 1 and rows[0]["status"] == "approved" and rows[0]["target"] == "up/main"
    assert rows[0]["branch"] == f"ttp/postland-revert-{entries[0][:10]}"
    head = rows[0]["head"]
    assert g("rev-parse", f"{head}^") == pushed, "a forward revert on the tip, never a rewrite"
    assert g("diff", "--name-only", pushed, head) == "pl0.txt", "only the guilty entry is reverted"
    assert sp.run(["git", "-C", str(p.root), "cat-file", "-e", f"{head}:pl0.txt"]).returncode != 0
    assert f"start_when:landed:#{rev[0]['id']}" in fix[0]["labels"], "the fix starts once the revert has landed"
    assert fix[0]["id"] > rev[0]["id"] and f"{p._pl_tip[:10]}..{entries[0][:10]}" in fix[0]["spec"]
    assert head[:10] in fix[0]["spec"] and "on top of the revert" in fix[0]["spec"]
    assert p.db.q("SELECT id FROM events WHERE text LIKE '%fails tests/t.py::test_x; revert #%; fix task #% starts "
                  "once it lands' AND status='queued'")


def test_post_land_revert_commit_names_the_change_by_task_and_never_carries_a_local_leak_pattern(
        env, tmp_path, monkeypatch):
    """The revert's commit message becomes installed content in the batch changeset: it names the change
    `#<task> <title>`, not the branch slug, and a word the local pattern file lists is replaced."""
    from ttp import leakfile, postland
    pats = tmp_path / "pats.txt"
    pats.write_text("# local\nzorblax\\w*\n")
    monkeypatch.setenv(leakfile.ENV, str(pats))
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch,
                                     f"sh -c \"grep -qs bad pl*.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\"", n=3, bad_at=0)
    row = p.db.q("SELECT * FROM push_queue WHERE head=?", (entries[0],))[0]
    p.db.x("UPDATE push_queue SET branch='ttp/t1-zorblax-fix' WHERE id=?", (row["id"],))
    p.db.x("UPDATE tasks SET title='zorblaxer cleanup', branch='ttp/t1-zorblax-fix' WHERE id=?", (row["task"],))
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    head = p.db.q("SELECT head FROM push_queue WHERE task IN (SELECT id FROM tasks WHERE title LIKE 'Revert #%')")[0]["head"]
    msg = g("log", "-1", "--format=%B", head)
    assert msg.startswith(f"Revert #{row['task']} project cleanup: post-landing tests fail"), msg
    assert "zorblax" not in msg


def test_leakfile_scrub_replaces_each_listed_pattern_and_is_a_no_op_without_a_readable_file(tmp_path, monkeypatch):
    from ttp import leakfile
    monkeypatch.setenv(leakfile.ENV, str(tmp_path / "none.txt"))
    assert leakfile.scrub("keep zorblax") == "keep zorblax"
    pats = tmp_path / "pats.txt"
    pats.write_text("# note\n\nzorblax\\w*\n(broken\nQuuxHost\n")
    monkeypatch.setenv(leakfile.ENV, str(pats))
    assert leakfile.scrub("a zorblaxer on QuuxHost") == "a project on project"
    assert leakfile.scrub("a zorblax", word="x") == "a x" and leakfile.scrub("") == ""


def test_batch_changeset_and_version_bump_never_carry_a_local_leak_pattern(tmp_path, monkeypatch):
    """The changeset a push generates from commit subjects (the bump) and its file name pass the patterns."""
    import subprocess
    from ttp import leakfile, push
    pats = tmp_path / "pats.txt"
    pats.write_text("zorblax\\w*\n")
    monkeypatch.setenv(leakfile.ENV, str(pats))
    r = tmp_path / "r"
    r.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                  check=True, capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "main")
    (r / "plug").mkdir()
    (r / "plug" / "p.json").write_text('{"name": "pk", "version": "1.0.0"}\n')
    (r / ".changeset").mkdir()
    g("add", "-A"); g("commit", "-qm", "base")
    tip = g("rev-parse", "HEAD")
    g("checkout", "-q", "-b", "ttp/t7-zorblax-thing")
    (r / "plug" / "x.txt").write_text("1\n"); g("add", "-A")
    g("commit", "-qm", "Revert ttp/t7-zorblax-thing: post-landing tests fail")
    cfg = push.bump_of({"files": ["plug/p.json"], "changeset_dir": ".changeset"})
    assert push.bump(r, tip, cfg, lambda m: None) == 0
    files = [f for f in (r / ".changeset").iterdir()]
    assert len(files) == 1 and "zorblax" not in files[0].name
    assert "zorblax" not in files[0].read_text() and "zorblax" not in g("log", "-1", "--format=%B")


def test_failed_forward_revert_releases_its_fix_task_to_fix_forward_and_names_the_failing_test_once(
        env, tmp_path, monkeypatch):
    from ttp import postland, pushq
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch,
                                     f"sh -c \"grep -qs bad pl*.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\"", n=3, bad_at=0)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    rev = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Revert #%'")[0]
    fix = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")[0]
    assert f"start_when:landed:#{rev['id']}" in fix["labels"]
    said = postland.revert_failed(p.db, rev, "failed its push checks on tests/t.py::test_x", "boom")
    assert "tests/t.py::test_x" in said and "boom" in said and f"fix task #{fix['id']}" in said
    got = p.db.task(fix["id"])
    assert "start_when" not in got["labels"] and got["status"] == "queued"
    assert "fix the change forward" in got["spec"]
    assert postland.revert_failed(p.db, p.db.task(p.db.add_task("Ordinary", kind="review")), "failed", "x") == ""
    fix2 = p.db.add_task("Fix #9 ch9: post-landing tests fail", kind="code",
                         labels=["start_when:landed:#77", "start_after:2d"])
    rev2 = p.db.add_task("Revert #9 ch9: post-landing tests fail", kind="review", status="pushing")
    p.db.update_task(fix2, labels=[f"start_when:landed:#{rev2}"])
    row = {"status": "check_failed", "branch": "ttp/postland-revert-x", "head": "a" * 40,
           "detail": json.dumps({"cmd": "chk", "tail": "FAILED tests/t.py::test_y - bad\n= 1 failed in 0.1s ="})}
    pushq._settle_check_failed(p, p.db.task(rev2), {"id": "b9"}, {}, {}, "ok", "up/main", [row])
    (ev,) = p.db.q("SELECT * FROM events WHERE task=? AND kind='task_failed'", (rev2,))
    assert ev["status"] == "queued" and "tests/t.py::test_y" in ev["text"] and f"fix task #{fix2}" in ev["text"], ev
    assert f"start_when:landed:#{rev2}" not in p.db.task(fix2)["labels"]


def test_forward_revert_whose_rebase_conflicts_fails_at_once_and_releases_its_fix_task(env):
    """A forward revert that conflicts with the target fails in one event naming the conflict, with no conflict
    fix or rebase task, and its fix task starts from the tip; an ordinary review still gets its conflict fix."""
    from ttp import pushq
    p = make(env)
    rev = p.db.add_task("Revert #9 ch9: post-landing tests fail", kind="review", status="pushing")
    fix = p.db.add_task("Fix #9 ch9: post-landing tests fail", kind="code", labels=[f"start_when:landed:#{rev}"])
    plain = p.db.add_task("Review #8: ch8", kind="review", status="pushing")
    for tid in (rev, plain):
        row = {"status": "conflict", "branch": f"ch{tid}", "head": "a" * 40, "detail": json.dumps({"files": ["x.py"]})}
        pushq._settle_conflict(p, p.db.task(tid), {"id": "b9"}, {}, {}, "ok", "up/main", [row])
    (ev,) = p.db.q("SELECT * FROM events WHERE task=? AND kind='task_failed'", (rev,))
    assert ev["status"] == "queued" and "conflicted with up/main: on x.py" in ev["text"], ev["text"]
    assert f"fix task #{fix}" in ev["text"] and p.db.task(rev)["status"] == "failed"
    assert "start_when" not in p.db.task(fix)["labels"] and "conflicted with up/main" in p.db.task(fix)["spec"]
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Rebase%'")
    assert p.db.task(plain)["status"] != "failed"


def _pl_own(p, g, name, content, ts):
    """A task's own `ttp push` onto up/main: one commit adding `name`, pushed, recorded in task_landings."""
    (p.root / name).write_text(content); g("add", name); g("commit", "-qm", f"own {name}")
    sha = g("rev-parse", "HEAD")
    g("push", "-q", "up", "HEAD:refs/heads/main")
    t = p.db.add_task(f"own {name}", kind="code", status="done")
    p.db.x("UPDATE tasks SET branch=? WHERE id=?", (f"ttp/own-{name}", t))
    p.db.x("INSERT INTO task_landings(marker,task,sha,target,ts) VALUES(?,?,?,?,?)",
           (f"t{t}-own-{name}.json", t, sha, "up/main", ts))
    return t, sha


def test_post_land_checks_run_after_a_tasks_own_push_landing_and_only_once(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"grep -qs bad *.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\"")
    p.set_config("delivery.push_branch", "up/main")
    postland.tend(p, p.config()); postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "", "the batch is checked"
    t, own = _pl_own(p, g, "own.txt", "ok\n", time.time())
    assert postland.tend(p, p.config()) == f"post-landing checks started on {own[:10]}"
    job = p.db.kv(postland.KEY)["job"]
    assert [(e["sha"], e["base"], e["task"]) for e in job["points"]] == [(own, pushed, t)], job["points"]
    assert job["good"] == pushed
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {own[:10]}"
    assert postland.tend(p, p.config()) == "", "an own landing already checked is not checked again"


def test_post_land_orders_a_batch_and_an_own_push_by_branch_position_and_reverts_the_own_push(
        env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch,
                                     f"sh -c \"grep -qs bad *.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\"")
    p.set_config("delivery.push_branch", "up/main")
    p.db.set_kv(postland.KEY, {"since": 1})
    # the own push sits after the batch on the branch but its marker ended before the batch did
    t, own = _pl_own(p, g, "own.txt", "bad\n", time.time() - 100)
    assert postland.tend(p, p.config()) == f"post-landing checks started on {own[:10]}"
    job = p.db.kv(postland.KEY)["job"]
    assert [e["sha"] for e in job["points"]] == [*entries, pushed, own], "by position on the branch, not by time"
    assert job["points"][-1]["base"] == pushed and job["good"] == p._pl_tip
    assert postland.tend(p, p.config()) == "guilty"
    rev = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Revert #%'")
    assert len(rev) == 1, rev
    row = p.db.one("SELECT * FROM push_queue WHERE task=?", (rev[0]["id"],))
    assert g("rev-parse", f"{row['head']}^") == own and g("diff", "--name-only", own, row["head"]) == "own.txt"
    fix = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert len(fix) == 1 and f"{pushed[:10]}..{own[:10]}" in fix[0]["spec"], fix


def test_post_land_check_on_a_busy_test_lock_backs_off_and_still_checks_the_landing(env, tmp_path, monkeypatch):
    from ttp import postland
    n = tmp_path / "count"
    check = f"sh -c \"c=\\$(cat {n} 2>/dev/null || echo 0); echo x >> {n}; [ \\$c = 0 ] && exit 75; {_PL_PASS}\""
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, check)
    p.set_config("checks.judge_busy_wait_s", 0.05)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert len(n.read_text().split()) == 2, "the busy run is retried after the backoff"
    assert p.db.kv(postland.KEY)["last"] == {"outcome": "pass", "sha": pushed}
    assert not p.db.q("SELECT id FROM events WHERE kind='observation'"), "a busy lock raises nothing"


def _pl_stub(monkeypatch, plan):
    """spawn() stub: each call takes the next of `plan`: 'busy' writes a busy result for that attempt's own
    file; 'running' writes nothing and reports this (live) process as the driver. Returns the spawned paths."""
    import json as _json
    import os as _os
    from ttp import postland
    spawned = []

    def stub(p_, job):
        spawned.append(job)
        if plan.pop(0) == "busy":
            job.with_suffix(".result.json").write_text(_json.dumps({"outcome": "busy", "why": "lock"}))
        return _os.getpid()
    monkeypatch.setattr(postland, "spawn", stub)
    return spawned


def test_post_land_busy_retry_never_reads_an_earlier_attempts_result_and_ends_unattributed_once(
        env, tmp_path, monkeypatch):
    import json as _json
    from ttp import postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    plan = ["busy", "running"]
    spawned = _pl_stub(monkeypatch, plan)
    for _ in range(3):   # the first busy result reruns the landing (within a pass or two)
        postland.tend(p, p.config())
        if len(spawned) == 2:
            break
    assert len(spawned) == 2 and spawned[0] != spawned[1], "each attempt has its own job file"
    for _ in range(3):   # the new driver still runs: the earlier attempt's busy result is never read again
        assert postland.tend(p, p.config()) == ""
    assert p.db.kv(postland.KEY)["busy"] == 1 and len(spawned) == 2, "no second driver while one is alive"
    spawned[1].with_suffix(".result.json").write_text(_json.dumps({"outcome": "busy", "why": "lock"}))
    plan.append("busy")
    assert "busy, retried" in postland.tend(p, p.config()) and p.db.kv(postland.KEY)["busy"] == 2
    out = postland.tend(p, p.config())
    st = p.db.kv(postland.KEY)
    assert st["last"]["outcome"] == "unattributed" and st["job"] is None and st["busy"] == 0, (out, st)
    assert len(p.db.q("SELECT id FROM events WHERE text LIKE '%busy for 3 passes%'")) == 1
    assert postland.tend(p, p.config()) == "" and len(spawned) == 3, "applied once; the landing is settled"
    assert len(p.db.q("SELECT id FROM events WHERE text LIKE '%busy for 3 passes%'")) == 1



def test_post_land_driver_that_died_without_a_result_is_rerun_on_the_same_range_then_reported(
        env, tmp_path, monkeypatch):
    # A reboot or kill takes the driver before it writes a result: the same landing (sha, range, points) runs
    # again, up to DEAD_RETRIES times, and only then is it an error; `since` never moves past an unchecked range.
    import json as _json
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    spawned = []
    monkeypatch.setattr(postland, "spawn", lambda p_, job: spawned.append(job) or 999999999)   # never alive
    assert postland.tend(p, p.config()).startswith(f"post-landing checks started on {pushed[:10]}")
    first, since = _json.loads(spawned[0].read_text()), p.db.kv(postland.KEY).get("since")
    for n in range(1, postland.DEAD_RETRIES + 1):
        out = postland.tend(p, p.config())
        assert out == f"post-landing checks on {pushed[:10]}: the driver ended without a result, retried", out
        again = _json.loads(spawned[n].read_text())
        assert spawned[n] != spawned[n - 1] and (again["sha"], again["good"], again["points"]) == \
            (first["sha"], first["good"], first["points"])
        st = p.db.kv(postland.KEY)
        assert st["dead"] == n and st["job"] and st.get("since") == since
    postland.tend(p, p.config())
    st = p.db.kv(postland.KEY)
    assert st["last"]["outcome"] == "error" and "without a result" in st["last"]["why"] and st["job"] is None
    assert st["dead"] == 0 and len(spawned) == postland.DEAD_RETRIES + 1
    assert postland.tend(p, p.config()) == "", "reported once; the landing is settled"

def _pl_dead(monkeypatch):
    """spawn() stub whose driver is never alive; returns the spawned job paths."""
    from ttp import postland
    spawned = []
    monkeypatch.setattr(postland, "spawn", lambda p_, job: spawned.append(job) or 999999999)
    return spawned


def test_post_land_retry_of_an_express_range_reads_the_current_checks_not_the_frozen_list(env, tmp_path, monkeypatch):
    import json as _json
    from ttp import postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, "echo old-check")
    p.db.x("UPDATE push_queue SET batch='express-b1' WHERE batch='b1'")
    p.db.x("UPDATE push_batches SET id='express-b1' WHERE id='b1'")
    spawned = _pl_dead(monkeypatch)
    postland.tend(p, p.config())
    first = _json.loads(spawned[0].read_text())
    assert "old-check" in _json.dumps(first["checks"])
    p.set_config("delivery.post_land_checks", ["echo new-check"])
    assert "retried" in postland.tend(p, p.config())
    again = _json.loads(spawned[1].read_text())
    assert "new-check" in _json.dumps(again["checks"]) and "old-check" not in _json.dumps(again["checks"])
    assert (again["sha"], again["good"], again["points"]) == (first["sha"], first["good"], first["points"])


def test_post_land_retry_moves_to_the_newest_landing_and_keeps_good_and_the_points(env, tmp_path, monkeypatch):
    import json as _json
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    spawned = _pl_dead(monkeypatch)
    postland.tend(p, p.config())
    first = _json.loads(spawned[0].read_text())
    (p.root / "pl9.txt").write_text("ok\n"); g("add", "pl9.txt"); g("commit", "-qm", "newer")
    newer = g("rev-parse", "HEAD")
    g("push", "-q", "up", "HEAD:refs/heads/main")
    now = time.time()
    p.db.x("INSERT INTO push_batches(id,marker,target,started,ended,outcome,pushed_sha,tip,finalized) "
           "VALUES(?,?,?,?,?,?,?,?,?)", ("b2", "m", "up/main", now - 10, now - 5, "pushed", newer, pushed, now - 5))
    assert f"post-landing checks on {newer[:10]}" in postland.tend(p, p.config())
    again = _json.loads(spawned[1].read_text())
    assert again["sha"] == newer and again["batch"] == "b2" and again["good"] == first["good"]
    assert [x["sha"] for x in again["points"]] == [x["sha"] for x in first["points"]] + [newer]
    assert p.db.kv(postland.KEY)["job"]["sha"] == newer


def test_post_land_busy_retry_on_the_first_run_keeps_that_landings_range(env, tmp_path, monkeypatch):
    import json as _json
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    now, root = time.time(), g("rev-list", "--max-parents=0", "HEAD")
    for i, ago in enumerate((600, 300)):   # two earlier landings, before post_land_checks ran at all
        p.db.x("INSERT INTO push_batches(id,marker,target,started,ended,outcome,pushed_sha,tip,finalized) "
               "VALUES(?,?,?,?,?,?,?,?,?)", (f"b0{i}", "m", "up/main", now - ago - 10, now - ago, "pushed",
                                             p._pl_tip if i else root, root if i else "", now - ago))
    spawned = _pl_stub(monkeypatch, ["busy", "running"])
    postland.tend(p, p.config())
    first = _json.loads(spawned[0].read_text())
    assert first["good"] == p._pl_tip and first["sha"] == pushed
    for _ in range(2):
        postland.tend(p, p.config())
        if len(spawned) == 2:
            break
    again = _json.loads(spawned[1].read_text())
    assert again["good"] == p._pl_tip and again["sha"] == pushed, "the retry keeps only this landing's range"
    assert [x["sha"] for x in again["points"]] == [x["sha"] for x in first["points"]] == [*entries, pushed]


def test_post_land_failure_that_passes_on_rerun_is_flaky_quarantined_and_never_reverted(env, tmp_path, monkeypatch):
    from ttp import gatejudge, postland
    n = tmp_path / "count"
    check = f"sh -c \"c=\\$(cat {n} 2>/dev/null || echo 0); echo x >> {n}; [ \\$c = 0 ] && {{ {_PL_FAIL}; }}; {_PL_PASS}\""
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, check)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "flaky"
    assert p.db.kv(postland.KEY)["last"]["ids"] == ["tests/t.py::test_x"]
    assert "tests/t.py::test_x" in gatejudge.active(p.state, time.time())
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")
    assert not p.db.q("SELECT id FROM push_queue WHERE status='approved'")
    # A fix owner, as the tests gate's flakes get: the day's deflake task of its module lists it.
    (t,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Deflake %'")
    assert t["title"] == "Deflake tests/t.py: test_x" and t["kind"] == "code" and t["status"] == "queued"
    assert "- tests/t.py::test_x" in t["spec"] and pushed[:12] in t["spec"] and "post_land_checks" in t["spec"]
    assert p.db.kv(postland.KEY)["last"]["deflake"] == [t["id"]]
    assert p.db.q("SELECT id FROM events WHERE text LIKE ?", (f"%flaky%deflake task #{t['id']}",))
    assert gatejudge.file_orphans(p) == [], "already owned: the daemon's sweep files nothing more"


def test_post_land_run_cut_short_without_a_list_of_failing_tests_is_rerun_then_reported_interrupted(
        env, tmp_path, monkeypatch):
    """A full run that exits non-zero with no complete list of failing tests (a host fault, a kill, a crash
    before collection) says nothing about the change: it is rerun once, and a pass then is a pass. Cut short
    again, it is reported as interrupted, never as a test failure: no revert, no fix task."""
    from ttp import postland
    n = tmp_path / "count"
    once = f"sh -c \"c=\\$(cat {n} 2>/dev/null || echo 0); echo x >> {n}; [ \\$c = 0 ] && exit 2; {_PL_PASS}\""
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, once)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}; a run cut short passed on its rerun"
    assert len(n.read_text().split()) == 2, "rerun once, not more"
    assert p.db.kv(postland.KEY)["last"]["outcome"] == "pass"


def test_post_land_check_that_outlives_its_time_limit_is_ended_and_reported_interrupted_never_failed(
        env, tmp_path, monkeypatch):
    """The post-landing run has its own time limit (delivery.push_checks_timeout_s, else the checks wall cap):
    a check that runs past it is ended, rerun, and reported interrupted, with no revert and no fix task,
    instead of running on without a bound."""
    from ttp import postland, push
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, "sleep 30")
    p.set_config("delivery.push_checks_timeout_s", 1)
    monkeypatch.setattr(push, "CHECK_POLL_S", 0.2)
    started = time.time()
    postland.tend(p, p.config())
    assert "cut short, rerun" in postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "interrupted"
    assert time.time() - started < 20, "ended at its limit, not run to its end"
    assert "exited 124" in p.db.kv(postland.KEY)["last"]["why"]
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")
    assert push.check_limit_s is None, "the limit is the post-landing run's own, put back after it"


def test_post_land_time_limit_defaults_to_the_checks_wall_cap(env, monkeypatch):
    from ttp import checkwall, postland
    p = make(env)
    p.set_config("checks.wall_cap_s", 4321)
    assert postland._limits(p)[0] == 4321 and checkwall.cap(p)[0] == 4321
    p.set_config("delivery.push_checks_timeout_s", 99)
    assert postland._limits(p)[0] == 99
    p.set_config("delivery.push_checks_timeout_s", 0)
    assert postland._limits(p)[0] is None


def test_post_land_run_cut_short_in_every_run_is_reported_not_run_never_failed_nor_reverted(env, tmp_path, monkeypatch):
    from ttp import postland
    p2, g2, pushed2, _ = _pl_land(env, tmp_path, monkeypatch, "sh -c \"echo 'collecting ...'; exit 2\"")
    postland.tend(p2, p2.config())
    assert "cut short, rerun" in postland.tend(p2, p2.config())
    assert postland.tend(p2, p2.config()) == "interrupted"
    last = p2.db.kv(postland.KEY)["last"]
    assert last["outcome"] == "interrupted" and "exited 2 on this host, then 2 on this host on a rerun" in last["why"]
    (ev,) = p2.db.q("SELECT * FROM events WHERE text LIKE ?", (f"Post-landing checks on {pushed2[:10]}: not run (interrupted):%",))
    assert "cut short" in ev["text"] and "unattributed" not in ev["text"]
    assert not p2.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")
    assert not p2.db.q("SELECT id FROM push_queue WHERE status='approved'")


def test_post_land_run_whose_tests_all_pass_but_a_session_guard_fails_is_named_so_and_never_rerun(
        env, tmp_path, monkeypatch):
    """Every test passed, then a session hook (a conftest guard) exited 1: no rerun is spent (it would end
    the same), and the report names the host and the guard's own lines, never 'cut short', nor a revert."""
    from ttp import postland
    n = tmp_path / "count"
    check = (f"sh -c \"echo x >> {n}; echo '.... [100%]guard: tests wrote outside their temp folders:'; "
             f"echo '  tree/stray.log: created'; echo; echo '4 passed, 1 skipped in 0.10s'; exit 1\"")
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, check)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "session_failed"
    assert len(n.read_text().split()) == 1, "no rerun spent"
    (ev,) = p.db.q("SELECT * FROM events WHERE text LIKE ?", (f"Post-landing checks on {pushed[:10]}: session_failed:%",))
    assert "ran every test on this host (4 passed, 1 skipped in 0.10s) but exited 1" in ev["text"]
    assert "tests wrote outside their temp folders: | tree/stray.log: created" in ev["text"]
    assert "cut short" not in ev["text"] and ev["kind"] == "observation" and ev["status"] == "queued"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")


def _pl_abc(tmp_path):
    """A check of three tests: test_a fails while a pl file holds bad_a, test_b likewise (bad_b), test_c always."""
    script = tmp_path / "abc.sh"
    script.write_text(
        "n=1; echo 'FAILED tests/t.py::test_c - boom'\n"
        "grep -qs bad_a pl*.txt && { n=$((n+1)); echo 'FAILED tests/t.py::test_a - boom'; }\n"
        "grep -qs bad_b pl*.txt && { n=$((n+1)); echo 'FAILED tests/t.py::test_b - boom'; }\n"
        "echo \"= $n failed, $((3-n)) passed in 0.1s =\"; exit 1\n")
    return f"sh {script}"


def _pl_fix_at_tip(p, g, name):
    """A commit on up/main after the landing that removes `name`: what a fix landing later looks like."""
    g("rm", "-q", name); g("commit", "-qm", f"drop {name}")
    g("push", "-q", "up", "HEAD:refs/heads/main")


def test_post_land_blames_each_failing_test_on_the_change_that_broke_it_one_revert_and_fix_each(
        env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=4,
                                     bad_at={0: "bad_a\n", 2: "bad_b\n"})
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    last = p.db.kv(postland.KEY)["last"]
    assert last["ids"] == ["tests/t.py::test_a", "tests/t.py::test_b"], "test_c fails before the range: no one's"
    fixes = {f["title"]: f for f in p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")}
    assert len(fixes) == 2 and len(p.db.q("SELECT id FROM push_queue WHERE status='approved'")) == 2
    for i, test, other in ((0, "test_a", "test_b"), (2, "test_b", "test_a")):
        (fix,) = [f for f in fixes.values() if f"ch{i}" in f["title"]]
        assert f"the only ones to rerun: tests/t.py::{test}\n" in fix["spec"], fix["spec"]
        assert "test_c" not in fix["spec"].split("Command:")[0] and f"{other}\nCommand" not in fix["spec"]
        (rev,) = p.db.q("SELECT * FROM push_queue WHERE branch=?", (f"ttp/postland-revert-{entries[i][:10]}",))
        assert g("diff", "--name-only", pushed, rev["head"]) == f"pl{i}.txt", "each revert takes out only its change"
        assert f"failing: tests/t.py::{test}" in g("log", "-1", "--format=%B", rev["head"])


def test_post_land_second_of_two_changes_breaking_a_test_is_reverted_not_the_first(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=2, bad_at={1: "bad_a\n"})
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    (fix,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert "ch1" in fix["title"] and "ch0" not in fix["title"]
    (rev,) = p.db.q("SELECT * FROM push_queue WHERE status='approved'")
    assert g("diff", "--name-only", pushed, rev["head"]) == "pl1.txt"


def test_post_land_test_the_tip_already_passes_is_blamed_on_nobody_the_others_still_are(env, tmp_path, monkeypatch):
    """A test a later landing fixed is nobody's, however many changes came before it: the change that broke
    another test is reverted for that test only, and the fixed one is recorded without a revert or fix task."""
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=3,
                                     bad_at={0: "bad_a\n", 2: "bad_b\n"})
    _pl_fix_at_tip(p, g, "pl2.txt")
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    (fix,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert "ch0" in fix["title"] and "the only ones to rerun: tests/t.py::test_a\n" in fix["spec"], fix
    assert "test_b" not in fix["spec"].split("Command:")[0]
    (rev,) = p.db.q("SELECT * FROM push_queue WHERE status='approved'")
    assert g("diff", "--name-only", f"{rev['head']}^", rev["head"]) == "pl0.txt", "only the first change comes out"
    assert p.db.kv(postland.KEY)["last"]["ids"] == ["tests/t.py::test_a"]
    assert p.db.kv(postland.KEY)["last"]["fixed"] == ["tests/t.py::test_b"]


def test_post_land_failure_every_test_of_which_the_tip_passes_reverts_and_fixes_nothing(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=3, bad_at={2: "bad_b\n"})
    _pl_fix_at_tip(p, g, "pl2.txt")
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "fixed"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")
    assert not p.db.q("SELECT id FROM push_queue WHERE status='approved'")
    (ev,) = p.db.q("SELECT * FROM events WHERE text LIKE ?", (f"Post-landing checks on {pushed[:10]}: fixed:%",))
    assert "pass at the current tip" in ev["text"] and ev["status"] == "handled"


def _pl_land_during_blame(monkeypatch, postland, land):
    """The target's tip moves once the judge has blamed a change: what a landing during a long bisect looks like."""
    blame = postland._blame

    def moved(*a, **k):
        out = blame(*a, **k)
        land()
        return out
    monkeypatch.setattr(postland, "_blame", moved)


def test_post_land_failure_fixed_by_a_landing_during_the_bisect_reverts_and_fixes_nothing(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=3, bad_at={2: "bad_b\n"})
    _pl_land_during_blame(monkeypatch, postland, lambda: _pl_fix_at_tip(p, g, "pl2.txt"))
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "fixed"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")
    assert not p.db.q("SELECT id FROM push_queue WHERE status='approved'")
    assert not g("branch", "--list", "ttp/postland-revert-*")
    (ev,) = p.db.q("SELECT * FROM events WHERE text LIKE ?", (f"Post-landing checks on {pushed[:10]}: fixed:%",))
    assert "fixed forward by the commits landed since" in ev["text"] and ev["status"] == "handled"


def test_post_land_failure_still_there_when_the_tip_moved_during_the_bisect_reverts_as_before(
        env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=3, bad_at={2: "bad_b\n"})

    def unrelated():
        g("commit", "-q", "--allow-empty", "-m", "unrelated")
        g("push", "-q", "up", "HEAD:refs/heads/main")
    _pl_land_during_blame(monkeypatch, postland, unrelated)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    (fix,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert "ch2" in fix["title"]
    (rev,) = p.db.q("SELECT * FROM push_queue WHERE status='approved'")
    assert g("diff", "--name-only", f"{rev['head']}^", rev["head"]) == "pl2.txt"


def test_post_land_landing_during_the_bisect_that_fixes_only_one_of_two_culprits_reverts_the_other_only(
        env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=4,
                                     bad_at={0: "bad_a\n", 2: "bad_b\n"})
    _pl_land_during_blame(monkeypatch, postland, lambda: _pl_fix_at_tip(p, g, "pl2.txt"))
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    (fix,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert "ch0" in fix["title"] and "test_b" not in fix["spec"].split("Command:")[0]
    (rev,) = p.db.q("SELECT * FROM push_queue WHERE status='approved'")
    assert g("diff", "--name-only", f"{rev['head']}^", rev["head"]) == "pl0.txt"
    assert p.db.kv(postland.KEY)["last"]["fixed"] == ["tests/t.py::test_b"]


def test_post_land_failure_fixed_by_a_landing_while_the_revert_was_checked_drops_the_revert(
        env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, _pl_abc(tmp_path), n=3, bad_at={2: "bad_b\n"})
    built = postland._revert_at

    def moved(*a, **k):
        out = built(*a, **k)
        _pl_fix_at_tip(p, g, "pl2.txt")
        return out
    monkeypatch.setattr(postland, "_revert_at", moved)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "fixed"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")
    assert not p.db.q("SELECT id FROM push_queue WHERE status='approved'")
    assert not g("branch", "--list", "ttp/postland-revert-*")


_PL_X = "tests/t.py::test_x"
_PL_BAD = f"sh -c \"grep -qs bad pl*.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\""


def _pl_owner(p, ids=(_PL_X,)):
    """`ids` quarantined with their module's deflake task filed, as the tests gate leaves a flake; the task id."""
    from ttp import gatejudge
    now = time.time()
    gatejudge.quarantine(p.state, list(ids), {"head": "0" * 12, "check": "the tests gate"}, now)
    (tid,) = gatejudge.deflake(p.db, list(ids), {"head": "0" * 12}, now)
    return tid


def test_post_land_failure_only_of_quarantined_tests_with_an_open_owner_goes_on_its_spec_no_fix_no_revert(
        env, tmp_path, monkeypatch):
    from ttp import gatejudge, postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_BAD, n=3, bad_at=0)
    tid = _pl_owner(p)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "owned"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'"), "no duplicate fix"
    assert not p.db.q("SELECT id FROM push_queue WHERE status='approved'"), "nothing reverted"
    assert p.db.kv(postland.KEY)["last"]["owned"] == {_PL_X: tid}
    line = f"{gatejudge.SEEN_AGAIN} again at {pushed[:12]}: {_PL_X}"
    spec = p.db.task(tid)["spec"]
    assert spec.count(line) == 1, spec
    postland.apply(p, p.db.kv(postland.KEY)["last"] | {"target": "up/main"}, p.db.kv(postland.KEY)["last"])
    assert p.db.task(tid)["spec"].count(line) == 1, "one line per sha"
    # The day's deflake task gathering another flake keeps the post-landing sighting on its rewritten spec.
    gatejudge.deflake(p.db, ["tests/t.py::test_z"], {"head": "1" * 12}, time.time(), p)
    spec = p.db.task(tid)["spec"]
    assert "- tests/t.py::test_z" in spec and line in spec, spec
    assert p.db.q("SELECT id FROM events WHERE text LIKE ? AND status='handled'", (f"%only quarantined%#{tid}%",))


def test_post_land_mixed_failure_reverts_and_fixes_only_the_tests_not_quarantined(env, tmp_path, monkeypatch):
    from ttp import gatejudge, postland
    both = "printf 'FAILED tests/t.py::test_x - boom\\nFAILED tests/t.py::test_y - boom\\n= 2 failed in 0.1s =\\n'; exit 1"
    check = f"sh -c \"grep -qs bad pl*.txt && {{ {both}; }}; {_PL_FAIL}\""   # test_x fails everywhere
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch, check, n=3, bad_at=1)
    tid = _pl_owner(p)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    last = p.db.kv(postland.KEY)["last"]
    assert last["ids"] == ["tests/t.py::test_y"] and last["owned"] == {_PL_X: tid}
    (fix,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert "ch1" in fix["title"] and "the only ones to rerun: tests/t.py::test_y\n" in fix["spec"], fix["spec"]
    assert f"not this task's: {_PL_X} (deflake #{tid})" in fix["spec"]
    (rev,) = p.db.q("SELECT * FROM push_queue WHERE status='approved'")
    msg = g("log", "-1", "--format=%B", rev["head"])
    assert "failing: tests/t.py::test_y" in msg and "test_x" not in msg, msg
    assert g("diff", "--name-only", pushed, rev["head"]) == "pl1.txt"
    assert f"again at {pushed[:12]}: {_PL_X}" in p.db.task(tid)["spec"]
    assert _PL_X in gatejudge.active(p.state, time.time()), "still quarantined, never counted as passed"
    (drop,) = p.db.q("SELECT * FROM task_dropped")   # the reverted change no longer counts as landed
    assert fix["title"].startswith(f"Fix #{drop['task']} ") and drop["why"].startswith("forward revert #"), drop
    from ttp import landed
    assert fix["id"] in landed.carriers(p.db, drop["task"]), "its fix's landing re-lands the reverted change"


def test_post_land_failure_of_a_quarantined_test_whose_owner_finished_is_reverted_and_fixed(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_BAD, n=3, bad_at=0)
    tid = _pl_owner(p)
    p.db.update_task(tid, status="cancelled")
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty", "no open owner: any other failure's path"
    assert "owned" not in p.db.kv(postland.KEY)["last"]
    assert len(p.db.q("SELECT id FROM tasks WHERE title LIKE 'Fix #%'")) == 1
    assert len(p.db.q("SELECT id FROM push_queue WHERE status='approved'")) == 1
    assert "again at" not in p.db.task(tid)["spec"]


def test_flake_seen_at_a_head_before_its_landed_deflake_fix_is_not_quarantined_again(env, tmp_path, monkeypatch):
    from ttp import gatejudge, landed
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_BAD, n=3, bad_at=0)
    tid = _pl_owner(p)
    gatejudge.lift(p.state, [_PL_X], "its fix landed")
    p.db.update_task(tid, status="done")
    contains = {"v": False}
    monkeypatch.setattr(landed, "check", lambda *a, onto=None, **k: (0 if not onto or contains["v"] else 1, ""))
    monkeypatch.setattr(gatejudge, "_push_tip", lambda p_: (Path(p.root), "tip"))
    assert gatejudge.before_fix(p, [_PL_X, "tests/t.py::test_other"], "a" * 12) == [_PL_X], "head lacks the fix"
    contains["v"] = True
    assert gatejudge.before_fix(p, [_PL_X], "a" * 12) == [], "head has the fix: a real flake again"
    contains["v"] = False
    p.db.update_task(tid, status="queued")
    assert gatejudge.before_fix(p, [_PL_X], "a" * 12) == [], "owner not landed"


def test_post_land_first_full_run_spills_and_its_reruns_bisect_and_revert_run_here(env, tmp_path, monkeypatch):
    """The post-landing suite's first full run on the landed sha goes to a spill host (checkspill.spill_run, as
    the push batch's first runs do) and its claim is closed after it; every rerun of the failing tests (at the
    head, before the landing, the bisect and the revert's check) runs here on the check itself. The guilty entry
    is still pulled out end to end. A spill attempt that errors keeps the run here."""
    from ttp import checkspill, postland, push
    spilled, closed, asked = tmp_path / "spilled", [], []

    class Claim:
        host = "check-host-a"

        def close(self):
            closed.append(1)

    def fake_spill_run(p_, cfg, cmds, tell, what="", off="", why_here=""):
        asked.append(what)
        c = push.check_list([f"echo x >> {spilled}; {cmds[0]}"])[0]
        c.spilled, c.was = True, cmds[0]
        return Claim(), [c]

    monkeypatch.setattr(checkspill, "spill_run", fake_spill_run)
    p, g, pushed, entries = _pl_land(env, tmp_path, monkeypatch,
                                     f"sh -c \"grep -qs bad pl*.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\"", n=3, bad_at=1)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    assert spilled.read_text().count("x") == 1, "only the first full run spills"
    assert asked == [f"post-landing checks on {pushed[:10]}"] and closed == [1]
    rows = p.db.q("SELECT branch FROM push_queue WHERE status='approved'")
    assert [r["branch"] for r in rows] == [f"ttp/postland-revert-{entries[1][:10]}"]
    assert len(p.db.q("SELECT id FROM tasks WHERE title LIKE 'Fix #%'")) == 1

    def broken(*a, **k):
        raise OSError("no spill pool")

    monkeypatch.setattr(checkspill, "spill_run", broken)
    said = []
    got = postland._spill(p, push.check_list(["true"])[0], pushed, said.append)
    assert got[0] is None and str(got[1]) == "true" and "the checks run here" in said[0]


class _PlClaim:
    def __init__(self, host, closed, workers=0):
        self.host, self.closed, self.workers = host, closed, workers

    def close(self):
        self.closed.append(self.host)


def test_post_land_retry_after_a_spill_host_fault_keeps_that_host_off(env, tmp_path, monkeypatch):
    """A post-landing check a spill host could not run (its own fault: exit 75) is retried with that host
    passed as `off`, so another spill host runs it; it passes and nothing ran here."""
    from ttp import checkspill, postland, push
    local, closed, offs = tmp_path / "local", [], []

    def fake_spill_run(p_, cfg, cmds, tell, what="", off="", why_here=""):
        offs.append(off)
        if len(offs) == 1:
            return None, cmds
        host = "check-host-b" if "check-host-a" in off else "check-host-a"
        c = push.check_list(["exit 75" if host == "check-host-a" else f"sh -c \"{_PL_PASS}\""])[0]
        c.spilled, c.was = True, cmds[0]
        return _PlClaim(host, closed), [c]

    monkeypatch.setattr(checkspill, "spill_run", fake_spill_run)
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"echo x >> {local}\"")
    p.set_config("delivery.checks_spill_hosts", ["check-host-a", "check-host-b"])
    p.set_config("checks.judge_busy_wait_s", 0.05)
    from ttp import checkcap
    clock = [0.0]
    monkeypatch.setattr(checkcap, "cores", lambda: 8)
    monkeypatch.setattr(checkcap, "sustained_load", lambda: 80.0)
    monkeypatch.setattr(postland, "time", types.SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert offs[:2] == ["", ""] and offs[-1].startswith("check-host-a:fault."), offs
    assert closed == ["check-host-a", "check-host-b"] and not local.exists()


def test_post_land_suite_cut_short_on_a_spill_host_is_rerun_on_another_never_the_same_one(env, tmp_path, monkeypatch):
    """A post-landing suite that exits 124 (cut short) on spill host box-a is rerun elsewhere (box-b), never on
    box-a again, and passes there; nothing runs here."""
    from ttp import checkcap, checkspill, postland, push
    local, closed, offs = tmp_path / "local", [], []

    def fake_spill_run(p_, cfg, cmds, tell, what="", off="", why_here=""):
        offs.append(off)
        host = "box-b" if "box-a" in checkspill.kept_off(off, cfg) else "box-a"
        c = push.check_list(["exit 124" if host == "box-a" else f"sh -c \"{_PL_PASS}\""])[0]
        c.spilled, c.was = True, cmds[0]
        return _PlClaim(host, closed), [c]

    monkeypatch.setattr(checkspill, "spill_run", fake_spill_run)
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"echo x >> {local}\"")
    p.set_config("delivery.checks_spill_hosts", ["box-a", "box-b"])
    clock = [0.0]
    monkeypatch.setattr(checkcap, "cores", lambda: 8)
    monkeypatch.setattr(checkcap, "sustained_load", lambda: 80.0)
    monkeypatch.setattr(postland, "time", types.SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == (f"post-landing checks passed on {pushed[:10]}; a run cut short "
                                            "passed on its rerun")
    assert closed == ["box-a", "box-b"] and "box-a:fail" in offs[-1] and not local.exists(), (closed, offs)


def test_post_land_cut_short_on_a_spill_host_keeps_it_off_only_that_command(env, tmp_path, monkeypatch):
    """Command one exits 124 on box-a and reruns on box-b; command two still runs on box-a."""
    from ttp import checkcap, checkspill, postland, push
    local, closed, seen = tmp_path / "local", [], []

    def fake_spill_run(p_, cfg, cmds, tell, what="", off="", why_here=""):
        first = "first" in str(cmds[0])
        host = "box-b" if "box-a" in checkspill.kept_off(off, cfg) else "box-a"
        seen.append((first, host))
        c = push.check_list(["exit 124" if first and host == "box-a" else f"sh -c \"{_PL_PASS}\""])[0]
        c.spilled, c.was = True, cmds[0]
        return _PlClaim(host, closed), [c]

    monkeypatch.setattr(checkspill, "spill_run", fake_spill_run)
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"echo x >> {local}\"")
    p.set_config("delivery.post_land_checks", [f"sh -c \"{_PL_PASS}; : first\"", f"sh -c \"{_PL_PASS}; : second\""])
    p.set_config("delivery.checks_spill_hosts", ["box-a", "box-b"])
    clock = [0.0]
    monkeypatch.setattr(checkcap, "cores", lambda: 8)
    monkeypatch.setattr(checkcap, "sustained_load", lambda: 80.0)
    monkeypatch.setattr(postland, "time", types.SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    postland.tend(p, p.config())
    postland.tend(p, p.config())
    assert (True, "box-a") in seen and (True, "box-b") in seen and (False, "box-a") in seen, seen
    assert (False, "box-b") not in seen, seen


def test_post_land_check_its_only_spill_host_cannot_run_runs_here_in_a_checks_slot_on_the_spill_workers(
        env, tmp_path, monkeypatch):
    """With one spill host that cannot run the check, it is retried on that same host after the backoff, then
    run here through the checks slot pool (an ordinary turn, never one bare process) with the spill run's test
    workers (capped by the slot's grant): a post-landing suite never ends without running."""
    from ttp import checkspill, postland, push, testslots
    local, closed, offs, slots = tmp_path / "local", [], [], []

    def fake_spill_run(p_, cfg, cmds, tell, what="", off="", why_here=""):
        offs.append(off)
        if "check-host-a" in checkspill.kept_off(off, cfg):
            return None, cmds
        c = push.check_list(["exit 75"])[0]
        c.spilled, c.was = True, cmds[0]
        return _PlClaim("check-host-a", closed, workers=4), [c]

    class Slot:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            slots.append("freed")

        def env(self):
            return {testslots.SLOTS_ENV: "8", testslots.XDIST_ENV: "8"}

    def fake_check_slot(head, say, who="", priority="", proj=None, repo=None, most=None):
        slots.append((priority, proj.name))
        return Slot()

    monkeypatch.setattr(checkspill, "spill_run", fake_spill_run)
    monkeypatch.setattr(push, "check_slot", fake_check_slot)
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch,
                               f"sh -c \"echo ${testslots.XDIST_ENV} >> {local}; {_PL_PASS}\"")
    p.set_config("checks.judge_busy_wait_s", 0.05)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert closed == ["check-host-a", "check-host-a"], "the same host is retried once after the backoff"
    assert slots == [("", p.name), "freed"], "one ordinary turn in the checks slot pool"
    assert local.read_text().split() == ["4"], "here on the spill run's 4 workers"
    assert not p.db.q("SELECT id FROM events WHERE kind='observation'")


def test_post_land_check_that_runs_nowhere_still_runs_here_once_the_backoff_is_spent(env, tmp_path, monkeypatch):
    """With the reruns spent (checks.judge_busy_tries 0) while its only spill host still could take it, the
    check runs here once rather than ending unattributed."""
    from ttp import checkspill, postland, push
    local, closed = tmp_path / "local", []

    def fake_spill_run(p_, cfg, cmds, tell, what="", off="", why_here=""):
        c = push.check_list(["exit 75"])[0]
        c.spilled, c.was = True, cmds[0]
        return _PlClaim("check-host-a", closed), [c]

    class Slot:
        __enter__ = lambda self: self
        __exit__ = lambda self, *a: None
        env = lambda self: {}

    monkeypatch.setattr(checkspill, "spill_run", fake_spill_run)
    monkeypatch.setattr(push, "check_slot", lambda *a, **k: Slot())
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, f"sh -c \"echo x >> {local}; {_PL_PASS}\"")
    p.set_config("checks.judge_busy_wait_s", 0.05)
    p.set_config("checks.judge_busy_tries", 0)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert set(closed) == {"check-host-a"} and local.read_text().split() == ["x"]


def test_post_land_limits_keep_the_default_grant_wait_on_a_malformed_push_wait_setting(env):
    """A malformed delivery.push_wait_s (push.run refuses it) never crashes the post-landing driver: its grant
    wait keeps the default."""
    from ttp import postland, push
    p = make(env)
    p.set_config("delivery.push_wait_s", "soon")
    assert postland._limits(p)[1] == push.default_wait(push.last_check_s(p))


def test_post_land_limits_read_each_setting_on_its_own(env):
    """A malformed push_checks_timeout_s keeps only the time limit's default: a valid push_pool_wait_s still
    applies, and the other way round."""
    from ttp import checkwall, postland, push
    p = make(env)
    p.set_config("delivery.push_checks_timeout_s", "soon")
    p.set_config("delivery.push_pool_wait_s", 77)
    limit, _wait, pool = postland._limits(p)
    assert limit == (checkwall.cap(p)[0] or None) and pool == 77
    p.set_config("delivery.push_checks_timeout_s", 99)
    p.set_config("delivery.push_pool_wait_s", "later")
    limit, _wait, pool = postland._limits(p)
    assert limit == 99 and pool == float(push.POOL_WAIT_S)


def test_post_land_drive_imports_only_what_it_uses():
    """postland.drive no longer imports checkcap (its spill retry left that path)."""
    import ast
    import inspect
    from ttp import postland
    names = {a.name for n in ast.walk(ast.parse(inspect.getsource(postland.drive)))
             if isinstance(n, ast.ImportFrom) for a in n.names}
    assert "checkcap" not in names and "push" in names


def test_push_checks_running_only_a_marked_subset_with_no_post_land_checks_raise_one_observation_a_day(env):
    """Push checks that run a pytest `-m`/`-k` subset while delivery.post_land_checks is empty leave the rest of
    the suite unrun: one model-free observation a day names the fix (the full suite as post_land_checks, as an
    exact command); none once post_land_checks is set, for an unmarked run, or with checks.subset_flag false."""
    from ttp import gatetime
    from ttp.daemon import Daemon
    p = make(env)
    now = time.time()
    smoke = {"run": "python3 -m pytest -q -m smoke tests/a.py tests/b.py", "if_exists": "tests/smoke.txt"}
    cfg = {"delivery": {"push_checks": [smoke, "tool validate --strict"]}}
    text = gatetime.subset_flag(p.db, cfg, now, p.name)
    assert "delivery.post_land_checks is empty" in text
    assert (f"`ttp config {p.name} delivery.post_land_checks "
            "'[{\"run\": \"python3 -m pytest -q tests/a.py tests/b.py\"}]'`") in text
    assert gatetime.subset_flag(p.db, cfg, now + 60, p.name) == "", "once a day"
    assert gatetime.subset_flag(p.db, cfg, now + 86400, p.name)
    assert len(p.db.q("SELECT id FROM events WHERE kind='observation' AND fingerprint LIKE 'checks_subset:%'")) == 2
    later = now + 3 * 86400
    k = {"delivery": {"push_checks": ["pytest -k 'fast or quick' tests"]}}
    assert "pytest tests" in gatetime.subset_flag(p.db, k, later, p.name)
    for quiet in ({"delivery": {**cfg["delivery"], "post_land_checks": ["python3 -m pytest -q tests"]}},
                  {"delivery": {"push_checks": ["python3 -m pytest -q --maxfail=1 tests"]}},
                  {**cfg, "checks": {"subset_flag": False}}):
        assert gatetime.subset_flag(p.db, quiet, later + 86400, p.name) == "", quiet
    d = Daemon(p.base)
    d.cfg = {**d.cfg, **cfg}
    d.check_gate_time(now=later + 2 * 86400)
    assert p.db.one("SELECT id FROM events WHERE kind='observation' AND fingerprint=?",
                    (f"checks_subset:{time.strftime('%Y-%m-%d', time.gmtime(later + 2 * 86400))}",))


def test_checks_to_start_counts_the_host_slot_wait_the_queue_wait_marks_count(env):
    """#8438: 'checks to start' read 0 min over 321 runs while 209 checks queue-wait marks passed 30 min.
    With slot waits logged (checkcap's WAITS_LOG: arrival to grant, the span queuewait counts) the metric
    takes them, ordinary ("queue") slots only; a push batch's slot and the older WAIT_LOG samples do not."""
    from ttp import checkcap, gatetime
    p = make(env)
    now = time.time()
    gatetime.record_wait(p.state, 1.5, now=now - 60)
    rows = [("queue", 0), ("queue", 40 * 60), ("queue", 50 * 60), ("push", 0), ("push", 0)]
    (p.state / checkcap.WAITS_LOG).write_text("".join(
        json.dumps({"project": p.name, "slot": slot, "queued_at": now - 7200 - s, "granted_at": now - 7200}) + "\n"
        for slot, s in rows))
    line = gatetime.waits_line(p.db, p.state, now, landed=False)
    assert line == "waits (24 h): checks to start median 40 min, p90 50 min (3 runs)", line


def test_checks_to_start_line_splits_the_wait_time_by_cause(env):
    """The stats line says where the wait went: own lane, host test pool or host checks slots, from the
    lane_s and pool_s each slot record books; records without them add no split."""
    from ttp import checkcap, gatetime
    p = make(env)
    now = time.time()
    recs = [{"wait": 600, "lane_s": 300, "pool_s": 100}, {"wait": 400, "lane_s": 0, "pool_s": 0}]
    (p.state / checkcap.WAITS_LOG).write_text("".join(json.dumps(
        {"project": p.name, "slot": "queue", "queued_at": now - 7200 - r["wait"], "granted_at": now - 7200,
         "lane_s": r["lane_s"], "pool_s": r["pool_s"]}) + "\n" for r in recs))
    line = gatetime.waits_line(p.db, p.state, now, landed=False)
    assert line == ("waits (24 h): checks to start median 8 min, p90 10 min (2 runs; wait time by cause: "
                    "own lane 20%, test pool 10%, host slots 70%)"), line


def test_a_push_check_slow_only_from_waiting_queues_no_speed_up_task(env, tmp_path):
    """Upstream note f04d7469ee4f9032: a speed-up task was queued for a check that waited 600 s on a lock and
    tested for 206 s. The waits the harness records inside a run (`ttp lock` in its run dir, a slot taken
    mid-run) come off its time before the smoke limit is judged; a run slow from its tests is still flagged."""
    from ttp import gatetime, locks, push
    p = make(env)
    now = time.time()
    run = tmp_path / "checks-run"
    run.mkdir()
    locks.record_wait(run, "lock:suite", now - 900, now - 300)   # 600 s waiting for a lock
    locks.record_wait(run, "lock:other", now - 800, now - 700)   # overlaps it: counted once
    locks.record_wait(run, "lock:before", now - 2000, now - 1900)   # before the run: not its wait
    assert abs(gatetime.lock_waits(run, now - 1000, now) - 600) < 1
    assert gatetime.lock_waits(None, now - 1000) == 0 and gatetime.lock_waits(tmp_path / "none", now - 1000) == 0
    for i in range(10):
        gatetime.record(p.state, 810 + i, now=now - 100 + i, wait_s=600)
    assert gatetime.stats(p.state, now)["last"]["median_s"] < 300
    assert gatetime.flag(p.db, p.state, {}, None, now) == ""
    assert not p.db.q("SELECT id FROM tasks WHERE labels LIKE '%\"test_speed\"%'")
    for i in range(10):
        push.record_check_s(p, 700 + i, wait_s=30)   # slow from its tests: flagged
    assert "Queued test speed-up task" in gatetime.flag(p.db, p.state, {}, None, time.time())


_PL_BAD = f"sh -c \"grep -qs bad pl*.txt && {{ {_PL_FAIL}; }}; {_PL_PASS}\""


def _pl_rows(env, tmp_path, monkeypatch, rows, check=_PL_BAD, lead=None):
    """Like _pl_land, but each queue row lands several commits: `rows` lists rows, each a list of (file, content,
    task key) commits whose subject ends "(#<id>)" of that key's code task (made here, branch ttp/t<id>-<key>);
    a 4th element overrides the commit message (a string, or a callable given `tasks`). A row's own task is a
    review on branch ch<i>, or on its `lead` key's code branch. Returns
    (p, g, pushed, {key: task id}, [[commit sha, ...] per row])."""
    import json as _json
    import subprocess as sp
    from ttp import postland
    p = make(env)
    g = lambda *a: sp.run(["git", "-C", str(p.root), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, text=True).stdout.strip()
    sp.run(["git", "init", "-q", "--bare", str(tmp_path / "up.git")], check=True)
    g("remote", "add", "up", str(tmp_path / "up.git"))
    tip, tasks, shas = g("rev-parse", "HEAD"), {}, []
    for row in rows:
        shas.append([])
        for spec in row:
            name, text, key = spec[0], spec[1], spec[2]
            if key not in tasks:
                tasks[key] = p.db.add_task(f"code {key}", kind="code", status="done")
                p.db.x("UPDATE tasks SET branch=? WHERE id=?", (f"ttp/t{tasks[key]}-{key}", tasks[key]))
            (p.root / name).write_text(text); g("add", name)
            msg = spec[3] if len(spec) > 3 else f"{key} {name} (#{tasks[key]})"
            g("commit", "-qm", msg(tasks) if callable(msg) else msg)
            shas[-1].append(g("rev-parse", "HEAD"))
    (p.root / "PLVERSION").write_text("2\n"); g("add", "PLVERSION")
    g("commit", "-qm", "bump", "-m", "Ttp-Version-Bump: 2")
    pushed = g("rev-parse", "HEAD")
    g("push", "-q", "up", "HEAD:refs/heads/main")
    now = time.time()
    p.db.x("INSERT INTO push_batches(id,marker,target,started,ended,outcome,pushed_sha,tip,finalized) "
           "VALUES(?,?,?,?,?,?,?,?,?)", ("b1", "m", "up/main", now - 60, now - 30, "pushed", pushed, tip, now - 30))
    for i, row in enumerate(shas):
        branch = f"ttp/t{tasks[lead]}-{lead}" if lead else f"ch{i}"
        t = p.db.add_task(f"change {i}", kind="review", status="done")
        p.db.x("INSERT INTO push_queue(task,branch,head,target,status,batch,created,updated,pushed_sha,landed_sha) "
               "VALUES(?,?,?,?,?,?,?,?,?,?)", (t, branch, row[-1], "up/main", "landed", "b1", now, now, pushed, row[-1]))
    p.set_config("delivery.post_land_checks", [check])

    def inline(p_, job):
        job.with_suffix(".result.json").write_text(_json.dumps(postland.drive(p_, _json.loads(job.read_text()))))
        return 0
    monkeypatch.setattr(postland, "spawn", inline)
    return p, g, pushed, tasks, shas


def _pl_revert(p, g):
    """(the revert task, its push queue head, its commit message, the fix task) of one forward revert."""
    (rev,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Revert #%'")
    (row,) = p.db.q("SELECT * FROM push_queue WHERE task=?", (rev["id"],))
    (fix,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    return rev, row["head"], g("log", "-1", "--format=%B", row["head"]), fix


def test_post_land_bisects_inside_the_guilty_entry_and_reverts_only_the_commit_that_broke_the_test(
        env, tmp_path, monkeypatch):
    """Three tasks, five commits, the third breaks: only it is reverted; the other commits of its entry stay."""
    from ttp import landed, postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_a1.txt", "ok\n", "a"), ("pl_a2.txt", "ok\n", "a")],
        [("pl_b1.txt", "bad\n", "b"), ("pl_c1.txt", "ok\n", "c")],
        [("pl_c2.txt", "ok\n", "c")]])
    bad, other = shas[1]
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    rev, head, body, fix = _pl_revert(p, g)
    assert g("diff", "--name-only", pushed, head) == "pl_b1.txt", "only the guilty commit comes out"
    assert g("rev-parse", f"{head}^") == pushed and f"This reverts commit {bad}." in body and other not in body
    assert "failing: tests/t.py::test_x" in body
    assert landed.reverted_by(p.root, bad, head) and not landed.reverted_by(p.root, other, head)
    assert f"#{tasks['b']} ttp/t{tasks['b']}-b" in rev["title"] and f"#{tasks['b']}" in fix["title"]
    assert f"Forward revert of ..{bad} by " in rev["spec"], "rollout_health reads the guilty commit's own files"
    assert f"Re-apply only {bad[:10]} on top" in fix["spec"] and f"task #{tasks['b']}" in fix["spec"]
    assert f"{postland.FAILING_TESTS}tests/t.py::test_x\n" in fix["spec"], "the fix reruns only the failing test"
    assert f"relands:{tasks['b']}" in fix["labels"]
    assert landed.dropped(p.db, tasks["b"]) and not landed.dropped(p.db, tasks["c"])


def test_post_land_reverts_only_the_entry_tasks_own_commit_not_another_tasks_commit_in_its_range(
        env, tmp_path, monkeypatch):
    """The real shape: an entry's range holds another task's earlier commit (the batch tip was its base); the
    entry's own breaking commit goes, the other task's commit stays."""
    from ttp import postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_fallback.txt", "ok\n", "fallback"), ("pl_forms.txt", "bad\n", "forms")]], lead="forms")
    kept, bad = shas[0]
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    rev, head, body, fix = _pl_revert(p, g)
    assert g("diff", "--name-only", pushed, head) == "pl_forms.txt"
    assert f"This reverts commit {bad}." in body and kept not in body
    assert f"ttp/t{tasks['forms']}-forms" in rev["title"] and "fallback" not in rev["title"] + fix["title"]


def test_post_land_guilty_commit_whose_revert_conflicts_widens_to_its_tasks_commits_only(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_a1.txt", "ok\n", "a")],
        [("pl_b1.txt", "bad\n", "b"), ("pl_b1.txt", "bad again\n", "b"), ("pl_c1.txt", "ok\n", "c")]])
    first, second, other = shas[1]
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    rev, head, body, fix = _pl_revert(p, g)
    assert g("diff", "--name-only", pushed, head) == "pl_b1.txt", "its task's commits come out, the other's stays"
    assert f"This reverts commit {first}." in body and f"This reverts commit {second}." in body and other not in body
    assert "Not narrower: the revert of " in body and "does not apply" in body
    assert "Not narrower: the revert of " in rev["spec"]
    assert f"Re-apply only {first[:10]}, {second[:10]} on top" in fix["spec"]


def test_post_land_bisect_past_its_time_limit_reverts_the_whole_entry_saying_why(env, tmp_path, monkeypatch):
    from ttp import postland
    monkeypatch.setattr(postland, "BISECT_S", -1)
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_a1.txt", "ok\n", "a")],
        [("pl_b1.txt", "bad\n", "b"), ("pl_c1.txt", "ok\n", "c")]])
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    rev, head, body, fix = _pl_revert(p, g)
    assert g("diff", "--name-only", pushed, head).split() == ["pl_b1.txt", "pl_c1.txt"]
    assert f"Reverts {shas[0][0][:10]}..{shas[1][1][:10]}" in body and "the bisect of 2 commits passed its" in body
    assert f"Forward revert of {shas[0][0][:10]}..{shas[1][1][:10]} by " in rev["spec"] and "passed its" in rev["spec"]


def test_narrowed_revert_commit_names_the_same_task_as_its_revert_task(env, tmp_path, monkeypatch):
    """The guilty commit belongs to another task than its entry's: the revert's commit message and the revert
    task's title both name that task."""
    from ttp import postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_a1.txt", "ok\n", "a")],
        [("pl_b1.txt", "bad\n", "b"), ("pl_c1.txt", "ok\n", "c")]])
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    rev, head, body, fix = _pl_revert(p, g)
    entry = p.db.one("SELECT task FROM push_queue WHERE head=?", (shas[1][-1],))["task"]
    assert entry != tasks["b"] and f"#{tasks['b']} " in rev["title"]
    assert body.startswith(f"Revert #{tasks['b']} {p.db.task(tasks['b'])['title']}: "), body


def test_post_land_whole_range_revert_blames_the_entry_s_task_not_the_guilty_commit_s(env, tmp_path, monkeypatch):
    """A guilty commit naming another task, whose narrowed reverts cannot pass the tests: the entry's whole
    range is reverted and the entry's task (never the guilty commit's) is dropped and re-landed."""
    import json as _json
    from ttp import landed, postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_y1.txt", "bad\n", "y"), ("pl_y2.txt", "bad\n", "y"), ("pl_z.txt", "bad\n", "z")]])
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    x = p.db.one("SELECT id FROM tasks WHERE title='change 0'")["id"]
    (fix,) = p.db.q("SELECT * FROM tasks WHERE title LIKE 'Fix #%'")
    assert f"relands:{x}" in _json.loads(fix["labels"]), "the entry's task is re-landed by the fix"
    assert landed.dropped(p.db, x), "the entry's task no longer reads as landed"
    assert not landed.dropped(p.db, tasks["y"]), "the guilty commit's task keeps its landing"


def test_post_land_ignores_a_guilty_commit_s_task_reference_that_names_no_task(env, tmp_path, monkeypatch):
    """A guilty commit whose subject's "(#N)" names a task that does not exist: the entry's task owns the
    revert, never the phantom id."""
    from ttp import landed, postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_a.txt", "bad\n", "a", "a pl_a.txt (#999999)"), ("pl_b.txt", "ok\n", "b")]])
    assert postland._task_of(p.root, shas[0][0]) == 999999, "the subject still names its phantom task"
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    x = p.db.one("SELECT id FROM tasks WHERE title='change 0'")["id"]
    assert landed.dropped(p.db, x), "the entry's task is dropped"
    assert not p.db.q("SELECT * FROM task_dropped WHERE task NOT IN (SELECT id FROM tasks)"), \
        "no phantom task is dropped"


def test_post_land_ignores_a_task_reference_that_only_a_body_line_names(env, tmp_path, monkeypatch):
    """A "(#N)" that only ends a body line names no task: the entry's task owns the revert, never the task
    the body happens to mention."""
    from ttp import landed, postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_y.txt", "ok\n", "y")],
        [("pl_a.txt", "bad\n", "a", lambda t: f"a pl_a.txt\n\nfollow-up of an earlier change (#{t['y']})"),
         ("pl_b.txt", "ok\n", "b")]])
    assert postland._task_of(p.root, shas[1][0]) is None, "a body line names no task"
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "guilty"
    x = p.db.one("SELECT id FROM tasks WHERE title='change 1'")["id"]
    assert landed.dropped(p.db, x), "the entry's task is dropped"
    assert not landed.dropped(p.db, tasks["y"]), "the mentioned task keeps its landing"


def test_post_land_failure_that_fails_before_the_landing_too_is_pre_existing_never_reverted(
        env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, tasks, shas = _pl_rows(env, tmp_path, monkeypatch, [
        [("pl_a1.txt", "ok\n", "a"), ("pl_b1.txt", "ok\n", "b")]], check=f"sh -c \"{_PL_FAIL}\"")
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == "pre_existing"
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Revert%' OR title LIKE 'Fix%'")
@pytest.mark.parametrize(("initial_load", "later_load"), [(80.0, 0.0), (0.0, 80.0)])
def test_post_land_drive_budget_releases_slot_and_retries_spill(env, tmp_path, monkeypatch,
                                                                initial_load, later_load):
    from ttp import checkcap, checkspill, checkwall, cli, postland, push
    cmd = push.check_list([_PL_PASS])[0]
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    p.set_config("delivery.checks_spill_hosts", ["check-host-a"])
    p.set_config("checks.judge_busy_wait_s", 0.05)
    p.set_config("checks.spill_load_near", 0)   # the spill load threshold is account-wide
    checkwall.record_run(p.state, 50.0, True, cli._commands_hash([cmd]))
    clock, freed, closed, load = [0.0], [], [], [initial_load]
    granted = time.time()
    monkeypatch.setattr(checkcap, "cores", lambda: 8)
    monkeypatch.setattr(checkcap, "sustained_load", lambda: load[0])
    monkeypatch.setattr(postland, "time", types.SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    def spill_run(p_, cfg, cmds, tell, what="", off="", why_here=""):
        if not freed:
            return None, cmds
        c = push.check_list([f"sh -c \"{_PL_PASS}\""])[0]
        c.spilled, c.was = True, cmds[0]
        return _PlClaim("check-host-a", closed), [c]
    class Slot:
        record = None
        def __enter__(self): return self
        def __exit__(self, *args): freed.append(True)
        def env(self): return {}
    def check_slot(*args, **kwargs):
        checkcap.record_wait(p.state, p.name, None, granted - 0.2, granted - 0.2)
        slot = Slot()
        slot.record = checkcap.record_wait(p.state, p.name, None, granted, granted)
        return slot
    def run_one(command, repo, env, say, seen, slot_stop=None):
        if slot_stop is None:
            seen.update(rc=0, text=_PL_PASS)
            return 0
        load[0], clock[0] = later_load, clock[0] + 100.0
        stop = slot_stop()
        assert ("slot budget" in stop) if later_load else not stop
        checkcap.record_held(p.state, {"grant_id": "missing"}, 1)
        os.replace(p.state / checkcap.WAITS_LOG, p.state / checkcap.WAITS_OLD)
        checkcap.record_wait(p.state, p.name, None, granted - 0.1, granted - 0.1)
        if not later_load:
            seen.update(rc=0, text=_PL_PASS)
            return 0
        return checkwall.RC
    monkeypatch.setattr(checkspill, "spill_run", spill_run)
    monkeypatch.setattr(push, "check_slot", check_slot)
    monkeypatch.setattr(push, "_run_one", run_one)
    postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}"
    assert freed == [True] and closed == (["check-host-a"] if later_load else [])
    rows = checkcap.wait_records(p.state)
    assert len(rows) == 3 and "held_s" not in rows[0] and "held_s" not in rows[2], rows
    assert rows[1]["held_s"] == 100.0, rows
def test_post_land_loaded_fallback_uses_a_claim_won_after_its_deadline(env, monkeypatch):
    from ttp import postland, push
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", ["check-host-a"])
    cmd, clock, closed, got, seen = push.check_list(["true"])[0], [0.0], [], {}, {}
    monkeypatch.setattr(postland, "_local_load_why", lambda: "loaded")
    monkeypatch.setattr(postland, "LOCAL_SPILL_WAIT_S", 1.0)
    monkeypatch.setattr(postland, "time", types.SimpleNamespace(
        time=time.time, monotonic=lambda: clock[0], sleep=time.sleep))
    def late_claim(*args):
        clock[0] = 2.0
        cmd.spilled = True
        return _PlClaim("check-host-a", closed), cmd
    def run_or_here(sent, *args, **kwargs):
        seen.update(sent=sent, closed=list(closed))
        return sent, 0
    monkeypatch.setattr(postland, "_spill", late_claim)
    monkeypatch.setattr(push, "_run_or_here", run_or_here)
    def no_local_slot(*args, **kwargs):
        pytest.fail("the late claim was discarded")
    monkeypatch.setattr(push, "check_slot", no_local_slot)
    rc = postland._here_run(p, cmd, "a" * 40, p.root, {}, lambda line: None, got, 1)
    assert rc == 0 and seen["sent"] is cmd and seen["sent"].spilled
    assert seen["closed"] == [], "the claim stays open while the remote command uses it"
    assert closed == ["check-host-a"] and got["claim_host"] == "check-host-a"


@pytest.mark.parametrize(("spill_first", "off", "reason"), [
    (False, "", "spill first is off"), (True, "1", "kept off every spill host")])
def test_post_land_loaded_fallback_honors_spill_refusals_without_waiting(env, monkeypatch, spill_first,
                                                                         off, reason):
    from ttp import postland
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", ["check-host-a"])
    p.set_config("delivery.checks_spill_first", spill_first)
    said = []
    monkeypatch.setattr(postland, "_local_load_why", lambda: "loaded")
    monkeypatch.setattr(postland, "_spill", lambda *args: pytest.fail("a refused spill was retried"))
    monkeypatch.setattr(postland, "time", types.SimpleNamespace(
        time=time.time, monotonic=time.monotonic,
        sleep=lambda seconds: pytest.fail("a refused spill waited")))
    claim, sent = postland._spill_while_loaded(p, "cmd", "a" * 40, said.append, off)
    assert claim is None and sent == "cmd"
    assert any(reason in line and "falling back locally" in line for line in said), said


@pytest.mark.parametrize(("spec", "hosts", "budget"), [
    ({"run": "true", "host": "local"}, ["check-host-a"], False), ("true", [], False)])
def test_post_land_spill_eligibility_controls_reprobe_and_budget(env, monkeypatch, spec, hosts, budget):
    from ttp import postland, push
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", hosts)
    cmd, said, seen = push.check_list([spec])[0], [], {}
    monkeypatch.setattr(postland, "_spill", lambda *args: pytest.fail("a local-only check was re-probed"))
    monkeypatch.setattr(postland, "_local_load_why", lambda: "loaded")
    class Slot:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def env(self): return {}
    def run_one(*args, **kwargs):
        seen.update(kwargs)
        return 0
    monkeypatch.setattr(push, "check_slot", lambda *args, **kwargs: Slot())
    monkeypatch.setattr(push, "_run_one", run_one)
    assert postland._here_run(p, cmd, "a" * 40, p.root, {}, said.append, {}, 1) == 0
    assert (seen["slot_stop"] is not None) is budget
    if not hosts:
        assert any("no spill host is configured" in line for line in said), said


def test_post_land_completed_local_run_records_its_real_grant_after_log_rotation(env, tmp_path, monkeypatch):
    from ttp import checkcap, postland, push
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    monkeypatch.setattr(postland, "_local_load_why", lambda: "")
    run_one = push._run_one
    def rotate_and_run(*args, **kwargs):
        assert kwargs["slot_stop"] is None
        os.replace(p.state / checkcap.WAITS_LOG, p.state / checkcap.WAITS_OLD)
        return run_one(*args, **kwargs)
    monkeypatch.setattr(push, "_run_one", rotate_and_run)
    cmd = push.check_list([_PL_PASS])[0]
    assert postland._here_run(p, cmd, pushed, p.root, dict(os.environ), lambda line: None, {}, 1) == 0
    held = [row for row in checkcap.wait_records(p.state) if "held_s" in row]
    assert len(held) == 1 and held[0]["held_s"] >= 0 and held[0]["grant_id"], held


def test_a_failed_forward_revert_names_only_the_last_summary_sections_tests_for_a_one_pytest_check(env):
    """The failing tests a failed revert's event names come from pytest's last summary section when its check starts
    pytest once, never from a FAILED line a failing test printed into its own captured output."""
    from ttp import pushq, sharedchecks
    p = make(env)
    inner = "FAILED tests/t.py::test_inner - x\n= short test summary info =\n= 1 failed in 0.1s =\n"
    tail = ("_" * 8 + " test_z " + "_" * 8 + "\n" + inner + "= short test summary info =\n"
            "FAILED tests/t.py::test_y - bad\n= 1 failed in 0.1s =\n")
    seen = {}
    for cmd in ("python3 -m pytest -q tests", "python3 -m pytest -q a && python3 -m pytest -q b"):
        fix = p.db.add_task(f"Fix #9 ch9{len(seen)}: post-landing tests fail", kind="code",
                            labels=["start_when:landed:#77", "start_after:2d"])
        rev = p.db.add_task(f"Revert #9 ch9{len(seen)}: post-landing tests fail", kind="review", status="pushing")
        p.db.update_task(fix, labels=[f"start_when:landed:#{rev}"])
        row = {"status": "check_failed", "branch": "ttp/postland-revert-x", "head": "a" * 40,
               "detail": json.dumps({"cmd": cmd, "tail": tail})}
        pushq._settle_check_failed(p, p.db.task(rev), {"id": "b9"}, {}, {}, "ok", "up/main", [row])
        seen[cmd] = json.loads(p.db.task(rev)["result"])[sharedchecks.FAILING_KEY]
    one, two = seen.values()
    assert one == ["tests/t.py::test_y"], one
    assert "tests/t.py::test_inner" in two, "a check that starts pytest twice is read whole"


def test_spill_cap_is_a_multiple_of_that_commands_measured_passing_runs_within_the_floor_and_the_project_cap(env):
    """checkwall.spill_cap: FACTOR x the longest recent run of that command on the host (its runs on the other
    spill hosts before MIN_RUNS of its), never under SPILL_FLOOR_S nor over the project cap, None with none known.
    Another command's runs (a smoke run) say nothing of a full suite."""
    from ttp import checkwall
    p = make(env)
    assert checkwall.spill_cap(p, "h1", "suite") is None and checkwall.spill_cap(p, "", "suite") is None
    for _ in range(3):
        checkwall.record_spill(p.state, "suite", "h1", 400)
    checkwall.record_spill(p.state, "smoke", "h1", 30)
    assert checkwall.spill_cap(p, "h1", "suite") == 400 * checkwall.FACTOR
    assert checkwall.spill_cap(p, "h2", "suite") == 400 * checkwall.FACTOR, "an unmeasured host takes the others'"
    assert checkwall.spill_cap(p, "h1", "smoke") == checkwall.SPILL_FLOOR_S
    assert checkwall.spill_cap(p, "h1", "other") is None, "no run of that command is known: the project cap holds"
    checkwall.record_spill(p.state, "huge", "h1", 90000)
    assert checkwall.spill_cap(p, "h1", "huge") == checkwall.cap(p)[0]


def test_a_spill_attempt_runs_under_its_hosts_measured_cap_and_a_timeout_reruns_here_with_the_host_released(
        env, tmp_path, monkeypatch):
    """A post-landing run on a spill host is capped by that host's measured run time (not the project's cap of
    hours); a timeout (exit 124) there is not repeated on another spill host: the claim (slot and machine lock)
    closes first and the rerun runs here."""
    import types as _types
    from ttp import checkwall, postland, push
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    for _ in range(3):
        checkwall.record_spill(p.state, push.check_list([_PL_PASS])[0], "spill-h", 200)
    events = []
    claim = _types.SimpleNamespace(host="spill-h", workers=0, close=lambda: events.append("close"))
    monkeypatch.setattr(postland, "_spill", lambda p_, cmd, at, say, off="": (claim, cmd))
    def spilled(sent, path, env_, say, got, _x, p_, release=None):
        events.append(f"spill limit {push.check_limit_s:g}")
        got.update(rc=124, text="")
        return _types.SimpleNamespace(spill_host="spill-h"), 124
    def here(p_, cmd, at, path, env_, say, got, workers, off="", spill=True):
        events.append(f"here spill={spill}")
        got.update(rc=0, text=_PL_PASS)
        return 0
    monkeypatch.setattr(push, "_run_or_here", spilled)
    monkeypatch.setattr(postland, "_here_run", here)
    assert postland.tend(p, p.config()).startswith("post-landing checks started")
    assert postland.tend(p, p.config()).startswith(f"post-landing checks passed on {pushed[:10]}")
    assert events == [f"spill limit {checkwall.FACTOR * 200:g}", "close", "here spill=False"], events


def test_a_loaded_host_spill_inside_the_local_fallback_is_capped_and_a_rerun_after_a_timeout_never_spills(
        env, tmp_path, monkeypatch):
    """postland._here_run: a spill it makes while this host is loaded (_spill_while_loaded) runs under the same
    per-host cap and is measured; with `spill` False (the rerun of a spill timeout) it never asks a spill host."""
    import types as _types
    from ttp import checkcap, checkspill, checkwall, gatejudge, postland, push
    p = make(env)
    cmd = push.check_list([_PL_PASS])[0]
    for _ in range(3):
        checkwall.record_spill(p.state, cmd, "spill-h", 200)
    monkeypatch.setattr(checkspill, "check_spills", lambda *a, **k: True)
    seen, asked = [], []
    claim = _types.SimpleNamespace(host="spill-h", close=lambda: seen.append("close"))

    def spilled(sent, path, env_, say, got, _x, p_, release=None):
        seen.append(push.check_limit_s)
        return "ran", 0

    def loaded(p_, cmd_, sha, say, off):
        asked.append(1)
        return claim, cmd_
    monkeypatch.setattr(postland, "_spill_while_loaded", loaded)
    monkeypatch.setattr(push, "_run_or_here", spilled)
    monkeypatch.setattr(push, "check_slot", lambda *a, **k: (_ for _ in ()).throw(checkcap.Unavailable("none")))
    assert postland._here_run(p, cmd, "a" * 40, tmp_path, {}, lambda _l: None, {}, 1) == 0
    assert seen == [checkwall.FACTOR * 200, "close"], "capped like any spill attempt, the host released"
    assert push.check_limit_s != checkwall.FACTOR * 200, "the project's limit is restored"
    assert postland._here_run(p, cmd, "a" * 40, tmp_path, {}, lambda _l: None, {}, 1, spill=False) == gatejudge.BUSY
    assert asked == [1], "no spill host is asked again once one cut the run short"


def test_a_run_passing_here_is_a_sample_of_its_own_time_not_its_slot_wait(env, tmp_path, monkeypatch):
    """postland._here_run keeps the held time of a passing local run for the spill hosts' next cap, never the time
    it waited for its checks slot."""
    import types as _types
    from ttp import checkwall, postland, push
    p = make(env)
    cmd = push.check_list([_PL_PASS])[0]
    clock = [0.0]
    monkeypatch.setattr(postland, "time", _types.SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    class Slot:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def env(self):
            return {}
    def slot(*a, **k):
        clock[0] += 3000   # the wait for the slot
        return Slot()
    def run_one(*a, **k):
        clock[0] += 20
        return 0
    monkeypatch.setattr(push, "check_slot", slot)
    monkeypatch.setattr(push, "_run_one", run_one)
    assert postland._here_run(p, cmd, "a" * 40, tmp_path, {}, lambda _l: None, {}, 1, spill=False) == 0
    rows = [json.loads(x) for x in (p.state / checkwall.SPILL_LOG).read_text().splitlines()]
    assert [(r["host"], r["s"]) for r in rows] == [("this host", 20.0)]


def test_a_busy_spill_host_s_claim_is_released_before_the_next_host_is_tried(tmp_path, monkeypatch):
    """push._run_or_here: a spill host that declined the run (busy) is released through `release` before the next
    host is claimed, so its slot and machine lock are never held while nothing of ours runs there."""
    import types as _types
    from ttp import push
    cmd = push.check_list(["exit 75"])[0]
    cmd.spilled, cmd.was, cmd.spill_host, cmd.wrap_busy = True, push.check_list(["true"])[0], "spill-a", "busy"
    events = []
    monkeypatch.setattr(push, "_run_one", lambda c, *a: push.BUSY if c is cmd else events.append("next host runs") or 0)
    def respill(was, off, say, why, proj, held=False):
        events.append("claim next")
        return _types.SimpleNamespace(host="spill-b", close=lambda: events.append("close next")), "moved"
    monkeypatch.setattr(push, "_respill", respill)
    got = push._run_or_here(cmd, tmp_path, {}, lambda _l: None, {}, None, None, release=lambda: events.append("release first"))
    assert got == ("moved", 0)
    assert events == ["release first", "claim next", "next host runs", "close next"], events


def _budget_env(monkeypatch, workers=8):
    """A pool of 32 with runs of at most 8 and the project's test-worker budget bounded to `workers` by its
    per-project worker ceiling although its slot budget reads 32 (testslots.project_max)."""
    from ttp import testslots
    for k in ("PROJECT_SLOTS", "PROJECT_MAX", "RUN_MIN"):
        monkeypatch.delenv(f"TTP_TEST_{k}", raising=False)
    monkeypatch.setenv("TTP_TEST_POOL", "32")
    monkeypatch.setenv("TTP_TEST_RUN_MAX", "8")
    monkeypatch.setenv("TTP_TEST_PROJECT_WORKERS", str(workers))
    monkeypatch.setattr(testslots, "load_fit", lambda *a, **k: None)
    monkeypatch.setattr(testslots, "live_room", lambda *a, **k: None)
    return {"checks": {"test_project_slots": 32}}


def test_a_post_landing_run_leaves_its_projects_test_budget_room_for_a_smoke_run(env, monkeypatch):
    """postland._slot_most: the project's test-worker budget less one full run's fewest (at least that), so the
    full suite of a landing never holds every test slot while pre-landing smoke runs wait behind it."""
    from ttp import postland, testslots
    cfg = _budget_env(monkeypatch)
    p = make(env)
    monkeypatch.setattr(p, "config", lambda: cfg)
    assert testslots.project_max(cfg, testslots.sizes(cfg), project_name=p.name) == 8
    assert postland._slot_most(p) == 4, "8 of budget, a smoke run needs 4"
    monkeypatch.setenv("TTP_TEST_PROJECT_WORKERS", "32")
    monkeypatch.setenv("TTP_TEST_POOL", "64")
    assert postland._slot_most(p) == 28
    monkeypatch.setenv("TTP_TEST_PROJECT_WORKERS", "6")
    assert postland._slot_most(p) == 4, "never below a full run's fewest"
    monkeypatch.setenv("TTP_TEST_POOL", "0")
    assert postland._slot_most(p) is None, "the pool off: no limit"


def test_a_post_landing_run_takes_its_slots_with_the_budget_left_for_a_smoke_run(env, monkeypatch, tmp_path):
    """The post-landing run's slots (check_slot most=_slot_most) hold 4 of the 8, so a full smoke run of its
    project is granted its 4 beside it at once; without that, the first run held all 8 and the smoke waited."""
    from ttp import postland, push, testslots
    cfg = _budget_env(monkeypatch)
    p = make(env)
    monkeypatch.setattr(p, "config", lambda: cfg)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.setattr(testslots, "POLL_S", 0.05)
    held = []
    try:
        for most in (postland._slot_most(p), None):
            first = testslots.acquire("post-landing", cfg=cfg, project_name=p.name, full=True, most=most, wait_s=2)
            smoke = testslots.acquire("smoke", cfg=cfg, project_name=p.name, full=True, wait_s=1)
            held += [first, smoke]
            assert first.k == (4 if most else 8)
            assert (smoke is not None and smoke.k == 4) == bool(most), (most, smoke)
            for g in (smoke, first):
                g is not None and g.close()
            held.clear()
    finally:
        for g in held:
            g is not None and g.close()
    from ttp import checkcap, checkspill, gatejudge
    seen = {}

    def slot(sha, say, **kw):
        seen.update(kw)
        raise checkcap.Unavailable("no slot")
    monkeypatch.setattr(push, "check_slot", slot)
    monkeypatch.setattr(checkspill, "check_spills", lambda *a, **k: False)
    assert postland._here_run(p, "true", "abc", tmp_path, {}, lambda _l: None, {}, 0) == gatejudge.BUSY
    assert seen.get("most") == 4, "the post-landing run asks for its slots with the smoke run's share left"


def test_a_project_budget_wait_names_the_setting_that_binds_it(env, monkeypatch):
    """testslots.pool_gate's reason names checks.test_project_workers when the per-project worker ceiling holds
    the budget at 8 while checks.test_project_slots reads 32 (a raise of that one changes nothing)."""
    from ttp import testslots
    cfg = _budget_env(monkeypatch)
    monkeypatch.setattr(testslots, "load_held", lambda *a, **k: "")
    first = testslots.acquire("post-landing", cfg=cfg, project_name="proj", full=True, wait_s=2)
    try:
        assert first.k == 8
        why = testslots.pool_gate(cfg, "proj", full=True)
        assert "0 of 8 free" in why and "limits checks.test_project_workers, checks.test_run_min" in why, why
    finally:
        first.close()


def _pl_local_run(env, monkeypatch, load, waiter):
    """Run postland._here_run with a real checks slot (the cap is one) and a stubbed check. `waiter`: "queue" queues
    a real checkcap.acquire waiter while it runs, "parked" a ticket parked outside the queue, "" none. Returns
    slot_stop's answer and _here_run's rc."""
    import threading
    from ttp import checkcap, checkspill, locks, postland, push
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", ["check-host-a"])
    monkeypatch.setenv("TTP_CHECKS_HOST_MAX", "1")
    monkeypatch.setattr(checkcap, "cores", lambda: 8)
    monkeypatch.setattr(checkcap, "sustained_load", lambda: load)
    monkeypatch.setattr(postland, "_spill_while_loaded", lambda p_, cmd, sha, say, off: (None, cmd))
    monkeypatch.setattr(checkspill, "hold_here", lambda cmd, cfg: "")
    out, got = {}, []
    t = threading.Thread(target=lambda: got.append(checkcap.acquire("task check", project_name="other",
                                                                    priority=3, max_wait_s=30)))

    def run_one(command, repo, env_, say, seen, slot_stop=None):
        if waiter == "queue":
            t.start()
            assert _wait_for(lambda: locks.queued(checkcap.slot_dir(), checkcap.RESOURCE))
        elif waiter == "parked":
            out["ticket"] = locks.enqueue(checkcap.slot_dir(), checkcap.PARKED, "parked run", time.time(), group="pa")
        out["stop"] = slot_stop()
        return 0
    monkeypatch.setattr(push, "_run_one", run_one)
    cmd = push.check_list(["true"])[0]
    try:
        rc = postland._here_run(p, cmd, "a" * 40, p.root, {}, lambda m: None, {}, 1)
    finally:
        if "ticket" in out:
            locks.dequeue(out["ticket"])
        if waiter == "queue":
            t.join(30)   # it takes the slot the post-landing check gave up (or gets it when the run ends)
            for slot in got:
                slot.close()
    return out["stop"], rc


@pytest.mark.parametrize("waiter", ["queue", "parked"])
def test_post_land_local_check_yields_its_slot_to_a_real_waiting_check_under_load(env, monkeypatch, waiter):
    from ttp import gatejudge
    stop, rc = _pl_local_run(env, monkeypatch, load=80.0, waiter=waiter)
    assert "a check waits for a checks slot" in stop and rc == gatejudge.BUSY, (stop, rc)


@pytest.mark.parametrize(("load", "waiter"), [(80.0, ""), (0.0, "queue"), (0.0, "parked")])
def test_post_land_local_check_keeps_its_slot_when_nothing_waits_or_the_host_is_not_loaded(
        env, monkeypatch, load, waiter):
    stop, rc = _pl_local_run(env, monkeypatch, load=load, waiter=waiter)
    assert stop == "" and rc == 0, (stop, rc)


def test_a_full_local_post_land_pytest_records_which_tests_call_what_when_the_map_is_old(env, monkeypatch):
    import json
    from ttp import postland, push, testcover
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", [])
    (p.root / "tests").mkdir(exist_ok=True)
    (p.root / "tests/test_x.py").write_text("def test_x():\n    pass\n")
    monkeypatch.setattr(postland, "_local_load_why", lambda: "")
    class Slot:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def env(self): return {}
    monkeypatch.setattr(push, "check_slot", lambda *args, **kwargs: Slot())
    seen = []
    def run_one(cmd, repo, run_env, *args, **kwargs):
        seen.append(run_env)
        if "TTP_PYTEST_COVER" in run_env:
            (pathlib.Path(run_env["TTP_PYTEST_COVER"]) / "1.json").write_text(json.dumps({"tests/test_x.py::test_x": ["a.py:f"]}))
        return 0
    monkeypatch.setattr(push, "_run_one", run_one)
    cmd = push.check_list(["python3 -m pytest -q -m tt_smoke -n 4 tests/test_x.py"])[0]
    assert postland._records(p, cmd)   # a marked or parallel run too: it records the tests it runs
    assert postland._here_run(p, cmd, "a" * 40, p.root, {}, lambda _l: None, {}, 1) == 0
    assert "-p ttp_pytest_cover" in seen[0]["PYTEST_ADDOPTS"], seen
    assert not pathlib.Path(seen[0]["TTP_PYTEST_COVER"]).exists()   # its folder is cleaned up
    assert testcover.load(p.state) == {"a.py:f": ["tests/test_x.py::test_x"]}
    # A fresh map, or a check that is not a pytest run, records nothing.
    assert not postland._records(p, cmd)
    assert postland._here_run(p, cmd, "a" * 40, p.root, {}, lambda _l: None, {}, 1) == 0
    other = push.check_list(["true"])[0]
    os.utime(p.state / testcover.FILE, (1, 1))
    assert postland._here_run(p, other, "a" * 40, p.root, {}, lambda _l: None, {}, 1) == 0
    assert len(seen) == 3 and all("TTP_PYTEST_COVER" not in e for e in seen[1:]), seen
    assert postland._records(p, cmd) and not postland._records(p, other)
    own = push.check_list(["PYTHONPATH=src python3 -m pytest -q tests/test_x.py"])[0]
    assert not postland._records(p, own)   # a check that sets what loads the plugin never gets it
    assert not postland._records(p, push.check_list([{"run": "python3 -m pytest -q", "host": "spill-a"}])[0])
    p.set_config("delivery.checks_local_fallback", False)
    assert not postland._records(p, cmd)   # a project that keeps its checks off this host keeps the full run off it
    p.set_config("delivery.checks_local_fallback", True)
    monkeypatch.setattr(postland, "_local_load_why", lambda: "loaded")
    assert not postland._records(p, cmd)   # a loaded host leaves the run to the spill hosts


def test_a_recording_run_cut_by_its_limit_is_not_tried_again_at_the_next_landing(env, monkeypatch):
    """A recording full run that hit its wall limit left no map: every landing repeated that slow run for hours.
    The next landing runs plain, and recording comes back once the back-off passes."""
    from ttp import postland, push, testcover
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", [])
    monkeypatch.setattr(postland, "_local_load_why", lambda: "")
    class Slot:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def env(self): return {}
    monkeypatch.setattr(push, "check_slot", lambda *args, **kwargs: Slot())
    seen = []
    monkeypatch.setattr(push, "_run_one", lambda cmd, repo, run_env, *a, **k: seen.append(run_env) or 124)
    cmd = push.check_list(["python3 -m pytest -q tests/test_x.py"])[0]
    assert postland._records(p, cmd)
    assert postland._here_run(p, cmd, "a" * 40, p.root, {}, lambda _l: None, {}, 1) == 124
    assert "TTP_PYTEST_COVER" in seen[0]
    assert not postland._records(p, cmd)
    assert postland._here_run(p, cmd, "a" * 40, p.root, {}, lambda _l: None, {}, 1) == 124
    assert "TTP_PYTEST_COVER" not in seen[1], seen
    old = time.time() - testcover.RETRY_S - 60
    os.utime(p.state / testcover.TRIED, (old, old))
    assert postland._records(p, cmd)


def test_a_recording_post_land_run_still_yields_its_slot_to_a_waiting_check_when_spill_hosts_are_set(env, monkeypatch):
    from ttp import postland, push
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", ["spill-a"])
    monkeypatch.setattr(postland, "_local_load_why", lambda: "")
    class Slot:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def env(self): return {}
    monkeypatch.setattr(push, "check_slot", lambda *args, **kwargs: Slot())
    monkeypatch.setattr(postland, "_spill_while_loaded", lambda *a, **k: pytest.fail("a recording run stays here"))
    seen = []
    monkeypatch.setattr(push, "_run_one", lambda cmd, repo, run_env, say, got, slot_stop=None: seen.append(slot_stop) or 0)
    cmd = push.check_list(["python3 -m pytest -q tests/test_x.py"])[0]
    assert postland._records(p, cmd)
    assert postland._here_run(p, cmd, "a" * 40, p.root, {}, lambda _l: None, {}, 1) == 0
    assert seen and callable(seen[0]), seen


def test_post_land_drive_runs_a_pytest_check_here_not_on_a_spill_host_while_the_cover_map_is_old(env, tmp_path, monkeypatch):
    from ttp import postland, testcover
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, "python3 -m pytest --version")
    monkeypatch.setattr(postland, "_local_load_why", lambda: "")
    asked = []
    monkeypatch.setattr(postland, "_spill", lambda *a, **k: asked.append(a) or (None, a[1]))
    monkeypatch.setattr(postland, "_spill_while_loaded", lambda *a, **k: asked.append(a) or (None, a[1]))
    postland.tend(p, p.config())
    assert not asked, asked   # the map is missing: this host runs it and records


def test_a_failing_cover_map_write_does_not_change_the_post_land_check_result(env, monkeypatch):
    from ttp import postland, push, testcover
    p = make(env)
    p.set_config("delivery.checks_spill_hosts", [])
    monkeypatch.setattr(postland, "_local_load_why", lambda: "")
    class Slot:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def env(self): return {}
    monkeypatch.setattr(push, "check_slot", lambda *args, **kwargs: Slot())
    monkeypatch.setattr(push, "_run_one", lambda *args, **kwargs: 0)
    monkeypatch.setattr(testcover, "merge", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    said, cmd = [], push.check_list(["python3 -m pytest -q tests/test_x.py"])[0]
    assert postland._here_run(p, cmd, "a" * 40, p.root, {}, said.append, {}, 1) == 0
    assert any("coverage map not updated (disk full)" in line for line in said), said


def _pl_cut_plan(monkeypatch, plan):
    """spawn() stub: each call writes the next result of `plan` for that attempt's own file."""
    import json as _json
    from ttp import postland
    spawned = []

    def stub(p_, job):
        spawned.append(job)
        job.with_suffix(".result.json").write_text(_json.dumps(plan.pop(0)))
        return 0
    monkeypatch.setattr(postland, "spawn", stub)
    return spawned


def test_post_land_suite_cut_short_is_rerun_once_then_reported_as_not_run(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    cut = {"outcome": "interrupted", "why": "cut at the wall cap"}
    spawned = _pl_cut_plan(monkeypatch, [cut, cut])
    postland.tend(p, p.config())
    assert "cut short, rerun" in postland.tend(p, p.config()) and len(spawned) == 2, spawned
    assert not p.db.q("SELECT id FROM events WHERE text LIKE '%Post-landing checks%'"), "no verdict while it reruns"
    assert postland.tend(p, p.config()) == "interrupted"
    st = p.db.kv(postland.KEY)
    assert st["last"]["outcome"] == "interrupted" and st["job"] is None and st["cut"] == 0, st
    text = p.db.q("SELECT text FROM events WHERE text LIKE '%Post-landing checks%'")[0]["text"]
    assert "not run" in text and "passed" not in text, text


def test_post_land_suite_cut_short_then_passing_on_its_rerun_is_a_pass(env, tmp_path, monkeypatch):
    from ttp import postland
    p, g, pushed, _ = _pl_land(env, tmp_path, monkeypatch, _PL_PASS)
    _pl_cut_plan(monkeypatch, [{"outcome": "interrupted", "why": "cut"}, {"outcome": "pass"}])
    postland.tend(p, p.config())
    assert "cut short, rerun" in postland.tend(p, p.config())
    assert postland.tend(p, p.config()) == f"post-landing checks passed on {pushed[:10]}; a run cut short passed on its rerun"
    assert p.db.kv(postland.KEY)["cut"] == 0
