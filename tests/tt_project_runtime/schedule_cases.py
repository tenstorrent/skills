# Schedules area: a schedule that starts whole periods late (the host or daemon down, a tick held up) is
# reported with its missed runs and likely cause, never silently resumed. Exec'd into
# test_tt_project_runtime.py: make and its imports are in scope.


def test_a_schedule_counts_whole_periods_missed_but_not_short_delays_sleep_or_a_first_run(env):
    from ttp import schedule as sched
    now = time.time()
    row = lambda late, every=1800, last=now - 86400: {"next_run": now - late, "every_s": every, "last_run": last}
    assert sched.missed(row(60), now) == 0                       # on time
    assert sched.missed(row(3 * 3600), now) == 6                 # 3 h late every 30 min
    assert sched.missed(row(50 * 60, every=300), now) == 0       # under GAP_MIN_S, though 10 periods
    assert sched.missed(row(3 * 3600, last=None), now) == 0      # never ran: nothing it recorded has a hole
    assert sched.missed(row(3 * 3600), now, [[now - 4 * 3600, now - 60]]) == 0   # the host slept through it
    assert sched.missed(row(3 * 3600), now, [[now - 3 * 3600, now - 2 * 3600]]) == 4


def _late_schedule(p, late_s, every="30m"):
    from ttp import schedule as sched
    sched.upsert(p.db, "watch", "command", every, payload={"command": "true", "timeout_s": 30})
    now = time.time()
    p.db.x("UPDATE schedules SET last_run=?, next_run=? WHERE name='watch'", (now - late_s - 1800, now - late_s))


def _gap_events(p):
    return p.db.q("SELECT severity, status, text FROM events WHERE source='daemon:schedule-gap'")


def test_an_abrupt_reboot_that_stopped_a_schedule_wakes_the_coordinator_once_with_the_cause(env):
    """The case behind this check: the host went down abruptly for ~40 h, the daemon came back at boot and
    the schedule simply resumed, so nothing but its own output's hole showed the missed runs."""
    from ttp.daemon import Daemon
    p = make(env)
    _late_schedule(p, 40 * 3600)
    d = Daemon(p.base)
    d.gates = {}
    now = time.time()
    d.boot_at, d._started = now - 120, now - 60
    p.db.set_kv("boot_prev", {"boot": d.boot, "prev_boot": "earlier-boot", "held": [], "shutdown": "abrupt",
                              "last_heartbeat": now - 40 * 3600 - 600})
    d.run_schedules()
    ev = _gap_events(p)
    assert len(ev) == 1 and ev[0]["status"] == "queued" and ev[0]["severity"] in ("normal", "high")
    assert "watch 80 (every 30m" in ev[0]["text"] and "host went down (abrupt" in ev[0]["text"]
    assert p.db.one("SELECT last_run FROM schedules WHERE name='watch'")["last_run"] >= now - 5   # it ran
    d.run_schedules()
    assert len(_gap_events(p)) == 1   # on time again: told once


def test_a_schedule_held_up_while_the_daemon_ran_wakes_the_coordinator(env):
    from ttp.daemon import Daemon
    p = make(env)
    _late_schedule(p, 3 * 3600)
    d = Daemon(p.base)
    d.gates = {}
    d._started = time.time() - 10 * 3600
    d.run_schedules()
    ev = _gap_events(p)
    assert len(ev) == 1 and ev[0]["status"] == "queued" and "daemon was running" in ev[0]["text"]


def test_a_clean_daemon_stop_is_a_record_that_wakes_nobody(env):
    from ttp.daemon import Daemon
    p = make(env)
    _late_schedule(p, 3 * 3600)
    d = Daemon(p.base)
    d.gates = {}
    now = time.time()
    d._started, d._last_stop = now - 60, {"boot": d.boot, "ts": now - 3 * 3600 - 300}
    d.run_schedules()
    ev = _gap_events(p)
    assert len(ev) == 1 and ev[0]["status"] == "record" and "daemon was stopped" in ev[0]["text"]


def test_a_schedule_missed_while_the_host_slept_is_no_gap(env):
    from ttp.daemon import Daemon
    p = make(env)
    _late_schedule(p, 3 * 3600)
    now = time.time()
    p.db.set_kv("host_sleeps", [[now - 4 * 3600, now - 30]])
    d = Daemon(p.base)
    d.gates = {}
    d._started = now - 10 * 3600
    d.run_schedules()
    assert not _gap_events(p)


def test_overlapping_sleep_and_pause_windows_are_taken_off_once(env):
    from ttp import schedule as sched
    now = time.time()
    row = {"next_run": now - 5 * 3600, "every_s": 1800, "last_run": now - 86400}
    both = [[now - 3 * 3600, now - 3600], [now - 2 * 3600, now - 1800]]   # 2.5 h off, not 3 h
    assert sched.missed(row, now, both) == 5


def test_a_project_pause_while_the_daemon_ran_is_no_gap(env):
    """Nothing runs while the project is paused (Daemon.tick returns before run_schedules), by design:
    after the resume every schedule is hours late, which is no held-up tick."""
    from ttp import projpause
    from ttp.daemon import Daemon
    p = make(env)
    _late_schedule(p, 3 * 3600)
    now = time.time()
    projpause.pause(p.db, "user", "maintenance", now=now - 3 * 3600 - 60)   # as db.set_paused does
    p.db.set_kv("paused", True)
    projpause.resume(p.db, "user", now=now - 30)
    p.db.set_kv("paused", False)
    d = Daemon(p.base)
    d.gates = {}
    d._started = now - 10 * 3600
    d.run_schedules()
    assert not _gap_events(p)
    assert p.db.one("SELECT last_run FROM schedules WHERE name='watch'")["last_run"] >= now - 5   # it ran


def test_a_schedule_disabled_then_re_enabled_is_no_gap(env):
    """Re-enabling (the web app, sched.set_enabled; or the schedules file, upsert) starts from the next
    slot from now, so the hours it was off are no missed runs."""
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    for how in ("web", "file"):
        _late_schedule(p, 3 * 3600)
        p.db.x("UPDATE schedules SET enabled=0 WHERE name='watch'")
        now = time.time()
        if how == "web":
            sched.set_enabled(p.db, "watch", True)
        else:
            sched.upsert(p.db, "watch", "command", "30m", payload={"command": "true", "timeout_s": 30})
        row = p.db.one("SELECT enabled, next_run FROM schedules WHERE name='watch'")
        assert row["enabled"] == 1 and now < row["next_run"] <= time.time() + 1800, how
        d = Daemon(p.base)
        d.gates = {}
        d._started = now - 10 * 3600
        d.run_schedules()
        assert not _gap_events(p), how
    sched.set_enabled(p.db, "watch", False)   # turning one off keeps its next run
    assert p.db.one("SELECT enabled FROM schedules WHERE name='watch'")["enabled"] == 0


def _gap_issue(p):
    return p.db.one("SELECT * FROM issues WHERE source='daemon:schedule-gap'")


def test_issues_close_ends_a_stale_schedule_gap_with_its_reason_and_a_new_sighting_reopens_it(env, capsys,
                                                                                               monkeypatch):
    """A schedule-gap issue that nothing closes by itself (say after a host move) is closed with
    `ttp issues close`, not a DB write: the reason and time go in its history and the activity feed,
    and the same condition seen again reopens it and wakes, so a close never hides a live one."""
    from ttp import alerts, cli
    from ttp.daemon import Daemon
    for k in ("TTP_RUN_DIR", "TTP_TASK", "TTP_PROJECT"):
        monkeypatch.delenv(k, raising=False)
    p = make(env)
    d = Daemon(p.base)
    text = "Schedules missed runs since 10:00: watch 6. Likely cause: the daemon was not running."
    d.observe("daemon:schedule-gap", text, "normal", whole=True, key="schedule-gap:1700000000")
    issue = _gap_issue(p)
    assert issue["status"] == "open" and issue["watch_key"] == "schedule-gap:1700000000"
    cli.main(["issues", "list", "--project", "demo"])
    assert f"#{issue['id']} " in capsys.readouterr().out
    cli.main(["issues", "close", "schedule-gap:1700000000", "--why", "host moved; the gap is known",
              "--project", "demo"])
    assert f"closed issue #{issue['id']}" in capsys.readouterr().out
    row = _gap_issue(p)
    assert row["status"] == "fixed" and row["closed"] and "host moved; the gap is known" in row["cleared_why"]
    [h] = json.loads(row["history"])
    assert h["action"] == "closed" and h["why"] == "host moved; the gap is known" and h["by"] and h["ts"]
    feed = [m for m in alerts.feed(p.db, time.time()) if f"issue #{issue['id']}" in m["text"]]
    assert feed and "host moved" in feed[0]["text"]
    cli.main(["issues", "list", "--project", "demo"])
    assert "no open issues" in capsys.readouterr().out
    cli.main(["issues", "close", str(issue["id"]), "--why", "again", "--project", "demo"])
    assert "already closed" in capsys.readouterr().out
    assert len(json.loads(_gap_issue(p)["history"])) == 1
    queued = len(p.db.q("SELECT id FROM events WHERE source='daemon:schedule-gap' AND status='queued'"))
    d.observe("daemon:schedule-gap", text, "normal", whole=True, key="schedule-gap:1700000000")
    assert _gap_issue(p)["status"] == "open" and _gap_issue(p)["closed"] is None
    assert [h["action"] for h in json.loads(_gap_issue(p)["history"])] == ["closed", "reopened"]
    assert len(p.db.q("SELECT id FROM events WHERE source='daemon:schedule-gap' AND status='queued'")) == queued + 1


def test_issues_close_refuses_an_unknown_issue_an_empty_why_and_another_projects_issue_in_a_run(env, capsys,
                                                                                                 monkeypatch):
    from ttp import cli
    from ttp.daemon import Daemon
    for k in ("TTP_RUN_DIR", "TTP_TASK", "TTP_PROJECT"):
        monkeypatch.delenv(k, raising=False)
    p = make(env)
    Daemon(p.base).observe("daemon:schedule-gap", "Schedules missed runs since 10:00: watch 6.", "normal",
                           whole=True, key="schedule-gap:1")
    iid = _gap_issue(p)["id"]
    for argv in (["issues", "close", "9999", "--why", "x"], ["issues", "close", "no-such-key", "--why", "x"],
                 ["issues", "close", str(iid), "--why", "  "], ["issues", "close", str(iid)]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv + ["--project", "demo"])
        assert e.value.code != 0, argv
    assert _gap_issue(p)["status"] == "open" and _gap_issue(p)["history"] is None
    assert not p.db.q("SELECT id FROM messages WHERE text LIKE 'Closed issue%'")
    monkeypatch.setenv("TTP_RUN_DIR", str(env["tmp"] / "run"))
    with pytest.raises(SystemExit):  # a run with no TTP_PROJECT cannot name a project either
        cli.main(["issues", "close", str(iid), "--why", "no project", "--project", "demo"])
    assert _gap_issue(p)["status"] == "open"
    monkeypatch.chdir(p.base)  # no --project: the resolved project is named, never 'None'
    with pytest.raises(SystemExit):
        cli.main(["issues", "close", str(iid), "--why", "no project"])
    err = capsys.readouterr().err
    assert "None" not in err and ("demo" in err or str(p.base) in err)
    monkeypatch.setenv("TTP_PROJECT", str(env["tmp"] / "another-project"))
    monkeypatch.setenv("TTP_TASK", "7")
    with pytest.raises(SystemExit):
        cli.main(["issues", "close", str(iid), "--why", "not mine", "--project", "demo"])
    assert _gap_issue(p)["status"] == "open"
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    cli.main(["issues", "close", f"#{iid}", "--why", "stale", "--project", "demo"])
    assert json.loads(_gap_issue(p)["history"])[0]["by"] == "task #7"


def test_an_issues_table_from_before_history_gains_the_column(env):
    import sqlite3
    from ttp.db import DB
    path = env["tmp"] / "old.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE issues (id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE, source TEXT, "
              "first_seen REAL, last_seen REAL, count INTEGER DEFAULT 1, title TEXT, severity TEXT DEFAULT 'normal', "
              "status TEXT DEFAULT 'open', task INTEGER, screen TEXT)")
    c.commit()
    c.close()
    db = DB(path)
    assert "history" in {r["name"] for r in db.q("PRAGMA table_info(issues)")}


def test_a_schedule_name_outside_the_safe_set_is_refused_everywhere_but_a_stored_one_keeps_working(env):
    """Schedule names show in the web app: letters, digits and . _ - only (1-64). upsert, the schedules
    file and schedule_set refuse others; a row stored before the check can still be changed."""
    from ttp import coordinator as coord
    from ttp import schedule as sched
    p = make(env)
    for bad in ("x');alert(1);//", 'a"b', "has space", "", "x" * 65, None):
        with pytest.raises(ValueError, match="not allowed"):
            sched.upsert(p.db, bad, "llm", "1d")
    sched.upsert(p.db, "nightly-build.v2_a", "llm", "1d")
    out = coord.apply(p, [{"type": "schedule_set", "name": "it's", "kind": "llm", "every": "1d", "spec": "go"}])
    assert len(out) == 1 and "schedule_set rejected" in out[0] and "not allowed" in out[0], out
    assert not p.db.one("SELECT name FROM schedules WHERE name=?", ("it's",))
    with pytest.raises(ValueError, match="entry 1: schedule name"):
        sched.parse_file(json.dumps([{"name": "a'b", "kind": "llm", "every": "1d"}]))
    # A legacy row: changed and switched off as before, in upsert and in the file.
    p.db.x("INSERT INTO schedules(name,kind,every_s,enabled,payload) VALUES('old name','llm',86400,1,'{}')")
    sched.upsert(p.db, "old name", "llm", "2d", enabled=False)
    assert p.db.one("SELECT every_s, enabled FROM schedules WHERE name='old name'") == {"every_s": 172800, "enabled": 0}
    assert sched.parse_file(json.dumps([{"name": "old name", "kind": "llm", "every": "1d"}]), {"old name"})


def _run_precheck_schedule(d):
    """run_schedules, then record a prechecked run still going after the tick's short wait."""
    d.run_schedules()
    for run in list(d._sched_runs.values()):
        run.done.wait(30)
    d.run_schedules()


def _prechecked(p, precheck, **extra):
    """An llm schedule `summary`, due now, whose precheck is `precheck`."""
    from ttp import schedule as sched
    sched.upsert(p.db, "summary", "llm", "1d", payload={"spec": "sum up", "precheck": precheck, **extra})
    p.db.x("UPDATE schedules SET next_run=? WHERE name='summary'", (time.time() - 1,))


def _summary(p):
    s = p.db.one("SELECT last_status FROM schedules WHERE name='summary'")["last_status"]
    n = p.db.one("SELECT COUNT(*) n FROM tasks WHERE origin='schedule' AND labels=?", (json.dumps(["summary"]),))["n"]
    log = (p.logs / "daemon.log").read_text() if (p.logs / "daemon.log").exists() else ""
    return s, n, log


def test_an_llm_precheck_that_exits_0_skips_the_trigger_with_its_first_line(env):
    """The case behind it: a recurring llm schedule spent model runs on empty windows a script could judge."""
    from ttp.daemon import Daemon
    p = make(env)
    _prechecked(p, "echo; echo '  nothing new in the window  '; echo second line")
    d = Daemon(p.base)
    d.gates = {}
    _run_precheck_schedule(d)
    status, n, log = _summary(p)
    assert status == "skipped: precheck: nothing new in the window" and n == 0, (status, log)
    row = p.db.one("SELECT last_run, next_run FROM schedules WHERE name='summary'")
    assert row["last_run"] and row["next_run"] > time.time() + 86400 - 120   # a full period on, not owed
    _prechecked(p, "true")   # no output: still a skip, with a reason
    _run_precheck_schedule(d)
    assert _summary(p)[:2] == ("skipped: precheck: exit 0", 0)


@pytest.mark.parametrize("precheck,extra,logged", [
    ("echo busy; echo why >&2; exit 3", {}, "precheck exited rc=3 (why); the run goes ahead"),
    ("sleep 5", {"precheck_timeout_s": 1}, "precheck timed out after 1 s; the run goes ahead"),
])
def test_an_llm_precheck_that_fails_or_times_out_lets_the_run_go_ahead(env, precheck, extra, logged):
    from ttp.daemon import Daemon
    p = make(env)
    _prechecked(p, precheck, **extra)
    d = Daemon(p.base)
    d.gates = {}
    _run_precheck_schedule(d)
    status, n, log = _summary(p)
    assert status == "queued" and n == 1, status
    assert f"schedule summary: {logged}" in log, log


def test_an_llm_precheck_that_raises_lets_the_run_go_ahead(env, monkeypatch):
    from ttp import schedrun
    from ttp.daemon import Daemon
    p = make(env)
    _prechecked(p, "true")

    def boom(*a, **k):
        raise OSError("no shell")
    monkeypatch.setattr(schedrun, "run_group", boom)
    d = Daemon(p.base)
    d.gates = {}
    _run_precheck_schedule(d)
    status, n, log = _summary(p)
    assert status == "queued" and n == 1, status
    assert "schedule summary: precheck failed (OSError: no shell); the run goes ahead" in log, log
    from ttp import precheckbind
    task = p.db.one("SELECT id FROM tasks WHERE origin='schedule' ORDER BY id DESC LIMIT 1")
    assert p.db.kv(f"{precheckbind.KEY}{task['id']}", None) == precheckbind.unknown("precheck failed (OSError)")


def _bound_run(env, precheck):
    """A daily review queued through `precheck`: (daemon, schedule, payload, its task)."""
    from ttp import daemon
    p = make(env)
    dm = daemon.Daemon(p.base)
    s = {"name": "daily-review", "budget_usd_day": None, "last_run": None, "description": "review"}
    payload = {"precheck": precheck}
    p.db.x("DELETE FROM tasks WHERE origin='schedule'")
    assert dm._schedule_llm(s, payload) == "queued"
    return p, dm, s, payload, p.db.one("SELECT * FROM tasks WHERE origin='schedule'")


def _handed(p, task, tmp_path):
    """What the run of `task` is handed: (the $TTP_PRECHECK_JSON file's object, its env)."""
    from ttp import precheckbind
    run_dir = tmp_path / f"run-{task['id']}"
    run_dir.mkdir(exist_ok=True)
    env = precheckbind.hand_over(p.db, task["id"], run_dir)
    return json.loads(open(env[precheckbind.ENV]).read()) if env else None, env


def test_a_run_a_precheck_admits_keeps_its_snapshot_when_latest_moves_before_it_starts(env, tmp_path):
    """The case behind it: the precheck's output was dropped, so a run read whatever was newest when
    it started, not the snapshot that admitted it."""
    latest = tmp_path / "latest.json"
    a = {"snapshot": "/data/snap-A", "captured_at": "2030-01-01T00:00:00Z", "rows": 3}
    latest.write_text(json.dumps(a) + "\n")
    p, dm, s, payload, task = _bound_run(env, f"echo progress; cat {latest}; exit 1")
    latest.write_text(json.dumps({"snapshot": "/data/snap-B"}) + "\n")   # latest moves before the run starts
    assert dm._schedule_llm(s, payload) != "queued"   # a later precheck queues nothing and rebinds nothing
    got, run_env = _handed(p, task, tmp_path)
    assert got == a and list(run_env) == ["TTP_PRECHECK_JSON"], (got, run_env)
    spec = p.db.one("SELECT spec FROM tasks WHERE id=?", (task["id"],))["spec"]
    assert "/data/snap-A" in spec and "snap-B" not in spec, spec[-600:]


def test_a_delayed_feed_refresh_keeps_the_precheck_binding(env, tmp_path):
    from ttp import schedule as sched
    latest = tmp_path / "latest.json"
    latest.write_text(json.dumps({"snapshot": "/data/snap-A"}))
    p, dm, s, payload, task = _bound_run(env, f"cat {latest}; exit 1")
    latest.write_text(json.dumps({"snapshot": "/data/snap-B"}))
    p.db.x("UPDATE tasks SET created=created-? WHERE id=?", (sched.FEED_STALE_S + 60, task["id"]))
    spec = dm._fresh_feed(p.db.one("SELECT * FROM tasks WHERE id=?", (task["id"],)))["spec"]
    assert "[stats re-read at " in spec and "/data/snap-A" in spec and "snap-B" not in spec, spec[-600:]
    assert _handed(p, task, tmp_path)[0] == {"snapshot": "/data/snap-A"}


def test_a_precheck_without_usable_metadata_binds_unknown(env, tmp_path):
    from ttp import precheckbind
    p, dm, s, payload, task = _bound_run(env, "echo some reason; exit 1")
    assert _handed(p, task, tmp_path)[0] == {"binding": "unknown", "why": "last line is not JSON"}
    assert '"binding": "unknown"' in task["spec"]
    for out, why in [("", "no output"), ("[1, 2]", "last line is not a JSON object"),
                     ('{"snapshot": "rel/path"}', "snapshot is not an absolute path"),
                     (json.dumps({"x": "y" * precheckbind.MAX_BYTES}), "last line over 4096 bytes")]:
        assert precheckbind.parse(out) == precheckbind.unknown(why), out[:40]
    assert precheckbind.parse('{"note": "kept"}\n\n') == {"note": "kept"}   # no snapshot: kept as it is
    for at in ("2030-01-01T00:00:00Z", "2030-01-01", 1893456000, 1893456000.5):
        assert precheckbind.parse(json.dumps({"captured_at": at})) == {"captured_at": at}, at
    for at in ("yesterday", "", True, None, [1]):
        assert precheckbind.parse(json.dumps({"captured_at": at})) == precheckbind.unknown(
            "captured_at is not an ISO time or epoch"), at
    unknown_line = precheckbind.line(precheckbind.unknown("no output"))
    assert "no precheck evidence (no output)" in unknown_line and "use it" not in unknown_line, unknown_line
    assert _handed(p, {"id": 999999}, tmp_path) == (None, {}) and precheckbind.line(None) == ""


@pytest.mark.parametrize("precheck,why", [
    ("cat /no/such/latest.json; exit 2", "precheck exited 2"),
    ("echo '{\"snapshot\": \"/data/snap-new\"}'; exit 3", "precheck exited 3"),
    ("sleep 5", "precheck timed out"),
])
def test_a_failed_precheck_binds_unknown_never_the_old_latest(env, tmp_path, precheck, why):
    """An old latest exists, but this precheck did not report it: the run is not handed it instead."""
    (tmp_path / "latest.json").write_text(json.dumps({"snapshot": "/data/snap-old"}))
    from ttp import daemon
    p = make(env)
    dm = daemon.Daemon(p.base)
    s = {"name": "daily-review", "budget_usd_day": None, "last_run": None, "description": "review"}
    p.db.x("DELETE FROM tasks WHERE origin='schedule'")
    assert dm._schedule_llm(s, {"precheck": precheck, "precheck_timeout_s": 1}) == "queued"
    task = p.db.one("SELECT * FROM tasks WHERE origin='schedule'")
    assert _handed(p, task, tmp_path)[0] == {"binding": "unknown", "why": why}
    assert "snap-old" not in task["spec"]


def test_an_llm_precheck_is_not_run_when_an_earlier_gate_already_skipped(env, tmp_path):
    from types import SimpleNamespace
    from ttp.daemon import Daemon
    p = make(env)
    ran = tmp_path / "ran"
    d = Daemon(p.base)
    # The open-run gate.
    _prechecked(p, f"touch {ran}")
    tid = p.db.add_task("[summary] open", "x", origin="schedule")
    p.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps(["summary"]), tid))
    d.gates = {}
    _run_precheck_schedule(d)
    assert _summary(p)[0] == "skipped: previous run still open" and not ran.exists()
    p.db.update_task(tid, status="done")
    # The budget gate, then the schedule's daily budget.
    _prechecked(p, f"touch {ran}")
    d.gates = {d.cfg.get("core_provider", "claude"): SimpleNamespace(allow_optional=False, level="tight")}
    _run_precheck_schedule(d)
    assert _summary(p)[0] == "skipped: budget tight" and not ran.exists()
    d.gates = {}
    p.db.x("UPDATE schedules SET budget_usd_day=1, next_run=? WHERE name='summary'", (time.time() - 1,))
    p.db.x("INSERT INTO ledger(ts,source,usd) VALUES(?,?,?)", (time.time() - 60, "schedule:summary", 2.0))
    _run_precheck_schedule(d)
    assert _summary(p)[0] == "skipped: daily budget used" and not ran.exists()
    # The idle gate: nothing happened since its last run.
    p.db.x("UPDATE schedules SET budget_usd_day=NULL WHERE name='summary'")
    _prechecked(p, f"touch {ran}", skip_if_idle=True)
    p.db.x("UPDATE messages SET ts=?", (time.time() - 2 * 86400,))
    p.db.x("UPDATE runs SET started=?, ended=?", (time.time() - 2 * 86400, time.time() - 2 * 86400))
    p.db.x("UPDATE schedules SET last_run=? WHERE name='summary'", (time.time() - 86400,))
    _run_precheck_schedule(d)
    assert _summary(p)[0] == "skipped: nothing happened since the last run" and not ran.exists()


def test_a_precheck_is_set_and_cleared_by_schedule_set_and_shown_and_validated(env, capsys):
    from ttp import coordinator as coord
    from ttp import schedule as sched
    p = make(env)
    pay = lambda: json.loads(p.db.one("SELECT payload FROM schedules WHERE name='summary'")["payload"])
    assert coord.apply(p, [{"type": "schedule_set", "name": "summary", "kind": "llm", "spec": "sum up",
                            "precheck": " scripts/window-empty ", "precheck_timeout_s": 30}]) == []
    assert pay()["precheck"] == "scripts/window-empty" and pay()["precheck_timeout_s"] == 30
    assert coord.apply(p, [{"type": "schedule_set", "name": "summary", "tier": "light"}]) == []
    assert pay()["precheck"] == "scripts/window-empty"   # left out: kept
    from ttp import cli
    cli.main(["schedules", p.name])
    assert "precheck: scripts/window-empty" in capsys.readouterr().out
    assert coord.apply(p, [{"type": "schedule_set", "name": "summary", "precheck": None}]) == []
    assert "precheck" not in pay()
    for kind, payload, why in [("command", {"command": "true", "precheck": "true"}, "only an llm schedule"),
                               ("llm", {"precheck": 3}, "is a shell command"),
                               ("llm", {"precheck": "true", "precheck_timeout_s": 0}, "number of seconds")]:
        with pytest.raises(ValueError, match=why):
            sched.parse_file(json.dumps([{"name": "x", "kind": kind, "every": "1d", "payload": payload}]))


def test_turning_a_schedule_off_or_removing_it_ends_its_mutes_and_the_audit_skips_mutes_of_an_off_schedule(env):
    """A schedule turned off still held its observation mutes, and the daily audit listed them every day as
    overrides held long, though a schedule that does not run has nothing to mute."""
    from ttp import audit, schedule as sched, screen
    p = make(env)
    now = time.time()
    for name in ("watch", "probe", "gone", "live"):
        sched.upsert(p.db, name, "command", "30m", payload={"command": "true", "timeout_s": 30})
        screen.mute(p.db, f"watcher:{name}", "disk nearly full", 48, why="known")
    screen.mute(p.db, "watcher-error:watch", "timed out after", 48, why="known")
    screen.mute(p.db, "daemon:other", "something noisy", 48, why="known")
    active = lambda: {m["source"] for m in screen.mutes(p.db)}

    sched.set_enabled(p.db, "watch", False)   # the web app's switch
    assert "watcher:watch" not in active() and "watcher-error:watch" not in active()
    ended = p.db.q("SELECT status, text FROM events WHERE text LIKE 'mute ended:%watcher:watch%'")
    assert ended and all("schedule turned off" in e["text"] and e["status"] == "handled" for e in ended)
    sched.upsert(p.db, "probe", "command", "30m", enabled=False, payload={"command": "true"})   # schedule_set
    assert "watcher:probe" not in active()
    assert active() == {"watcher:gone", "watcher:live", "daemon:other"}, "other mutes are unchanged"

    sched.file_path(p).parent.mkdir(parents=True, exist_ok=True)
    sched.file_path(p).write_text(json.dumps([sched.entry(r) for r in p.db.q(
        "SELECT * FROM schedules WHERE name!='gone'")]))
    assert sched.sync_file(p, force=True) == (True, None)
    assert active() == {"watcher:live", "daemon:other"}
    assert p.db.q("SELECT 1 FROM events WHERE text LIKE 'mute ended:%watcher:gone%schedule removed%'")

    # A mute left on an off schedule (set before this change, or written directly) is no override held.
    mutes = p.db.kv(screen.MUTES_KEY)
    p.db.set_kv(screen.MUTES_KEY, [{**m, "since": now - 30 * 3600} for m in mutes]
                + [{**mutes[0], "source": "watcher:watch", "since": now - 30 * 3600}])
    held = audit.overrides(p, p.db, now, 12)
    assert any(h.startswith("mute of watcher:live") for h in held), "a running schedule's mute still counts"
    assert any(h.startswith("mute of daemon:other") for h in held)
    assert not any("watcher:watch" in h for h in held), "the off schedule's mute is skipped"
    p.db.x("DELETE FROM schedules WHERE name='live'")
    assert not any("watcher:live" in h for h in audit.overrides(p, p.db, now, 12)), "a gone schedule's too"


def test_a_schedule_gap_issue_closes_itself_once_every_schedule_it_names_ran_again_or_is_off(env):
    """A one-time gap is over once each schedule it named has run again (or was turned off or removed):
    the tick's sweep closes its issue with the reason, so none stays open for days until a hand close."""
    from ttp import schedule as sched
    from ttp.daemon import Daemon, SCHEDULE_GAP_CLEARED, SCHEDULE_GAP_KEY
    p = make(env)
    _late_schedule(p, 3 * 3600)
    sched.upsert(p.db, "other", "command", "30m", payload={"command": "true", "timeout_s": 30})
    sched.upsert(p.db, "gone", "command", "30m", payload={"command": "true", "timeout_s": 30})
    now = time.time()
    p.db.x("UPDATE schedules SET last_run=?, next_run=? WHERE name IN ('other','gone')", (now - 4 * 3600, now - 3 * 3600))
    d = Daemon(p.base)
    d.gates = {}
    d._started = now - 10 * 3600
    d._schedule_gaps([dict(r) for r in p.db.q("SELECT * FROM schedules")])
    issue = _gap_issue(p)
    assert issue["status"] == "open"
    assert p.db.kv(SCHEDULE_GAP_KEY)[issue["watch_key"]] == ["gone", "other", "watch"]
    assert d.sweep_schedule_gaps() == 0 and _gap_issue(p)["status"] == "open"   # none ran yet
    seen = float(issue["last_seen"])
    p.db.x("UPDATE schedules SET last_run=? WHERE name IN ('watch','gone')", (seen + 1,))
    assert d.sweep_schedule_gaps() == 0 and _gap_issue(p)["status"] == "open"   # 'other' has not run
    p.db.x("UPDATE schedules SET last_run=? WHERE name='gone'", (seen - 1,))
    p.db.x("UPDATE schedules SET last_run=? WHERE name='other'", (seen + 2,))
    assert d.sweep_schedule_gaps() == 0 and _gap_issue(p)["status"] == "open"   # 'gone' ran before it
    sched.set_enabled(p.db, "gone", False)   # the rest is off
    assert d.sweep_schedule_gaps() == 1
    row = _gap_issue(p)
    assert row["status"] == "fixed" and row["closed"] and row["cleared_why"].startswith(SCHEDULE_GAP_CLEARED)
    assert "off" in row["cleared_why"] and json.loads(row["history"])[-1]["action"] == "closed"
    assert not p.db.kv(SCHEDULE_GAP_KEY)   # its names go with it; a new gap records them again
    assert d.sweep_schedule_gaps() == 0


def test_a_schedule_gap_issue_closes_once_all_named_ran_in_the_tick_and_one_without_names_stays_open(env):
    from ttp.daemon import Daemon, SCHEDULE_GAP_CLEARED
    p = make(env)
    _late_schedule(p, 3 * 3600)
    d = Daemon(p.base)
    d.gates = {}
    d._started = time.time() - 10 * 3600
    d.run_schedules()   # observes the gap, then runs 'watch'
    assert p.db.one("SELECT last_run FROM schedules WHERE name='watch'")["last_run"] > _gap_issue(p)["last_seen"]
    d.observe("daemon:schedule-gap", "Schedules missed runs since 09:00: old 3.", "normal", whole=True,
              key="schedule-gap:1")   # from before names were recorded: left for a hand close
    d.tick()   # its issue sweep closes the gap that is over
    rows = {r["watch_key"]: r for r in p.db.q("SELECT * FROM issues WHERE source='daemon:schedule-gap'")}
    assert rows["schedule-gap:1"]["status"] == "open"
    gap = next(r for k, r in rows.items() if k != "schedule-gap:1")
    assert gap["status"] == "fixed" and gap["cleared_why"] == SCHEDULE_GAP_CLEARED


def _filler(p, budget_day=None, **payload):
    """An llm schedule `filler`, due now, with daily cap `budget_day`."""
    from ttp import schedule as sched
    sched.upsert(p.db, "filler", "llm", "1h", budget_usd_day=budget_day, description="filler work",
                 payload={"spec": "do filler work", **payload})
    _filler_due(p)


def _filler_due(p):
    p.db.x("UPDATE schedules SET next_run=? WHERE name='filler'", (time.time() - 1,))


def _budget_issues(p, status="open"):
    return p.db.q("SELECT watch_key, status FROM issues WHERE source='daemon:schedule-budget' AND status=?", (status,))


def _budget_wakes(p):
    return p.db.q("SELECT text FROM events WHERE source='daemon:schedule-budget' AND kind='observation'")


def test_an_own_daily_budget_skip_is_kept_and_raises_one_keyed_observation_until_the_schedule_runs(env):
    """The case behind it: a schedule with too low a daily cap was skipped about 13 times in 2 h with a
    green gate; each skip only overwrote last_status, so nobody noticed until the user looked by hand."""
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    d.gates = {}
    _filler(p, budget_day=1)
    p.db.x("INSERT INTO ledger(ts,source,usd) VALUES(?,?,?)", (time.time() - 60, "schedule:filler", 2.0))
    d.run_schedules()
    assert [x["reason"] for x in sched.skips(p.db, "filler")] == ["skipped: daily budget used"]
    assert _budget_issues(p) == [{"watch_key": "schedule-budget:filler", "status": "open"}]
    wakes = _budget_wakes(p)
    assert len(wakes) == 1 and "filler" in wakes[0]["text"] and "$2.00 of $1.00" in wakes[0]["text"], wakes
    # A second skip the same day: kept, but no second issue or wake, even once the first is closed by hand.
    _filler_due(p)
    d.run_schedules()
    p.db.x("UPDATE issues SET status='fixed' WHERE source='daemon:schedule-budget'")
    _filler_due(p)
    d.run_schedules()
    assert len(sched.skips(p.db, "filler")) == 3
    assert len(_budget_wakes(p)) == 1 and not _budget_issues(p)
    # Its spend back under the cap: it runs, and the open issue closes itself.
    p.db.x("UPDATE issues SET status='open' WHERE source='daemon:schedule-budget'")
    p.db.x("DELETE FROM ledger WHERE source='schedule:filler'")
    _filler_due(p)
    d.run_schedules()
    assert p.db.one("SELECT last_status FROM schedules WHERE name='filler'")["last_status"] == "queued"
    assert not _budget_issues(p) and len(_budget_issues(p, "fixed")) == 1
    assert len(sched.skips(p.db, "filler")) == 3, "a run never overwrites the skip history"


def _finished_runs(p, name, costs):
    for usd in costs:
        tid = p.db.add_task(f"[{name}] run", "x", origin="schedule")
        p.db.x("UPDATE tasks SET labels=?, status='done', spent_usd=? WHERE id=?", (json.dumps([name]), usd, tid))


def test_a_suggested_daily_cap_is_runs_a_day_times_the_median_run_cost_and_needs_three_runs(env):
    from ttp import audit, schedule as sched
    p = make(env)
    _filler(p, budget_day=1)
    row = lambda: p.db.one("SELECT * FROM schedules WHERE name='filler'")
    _finished_runs(p, "filler", [0.20, 0.0, 0.90])   # a run that cost nothing never counts
    assert sched.suggest_cap(p.db, row()) is None, "under 3 runs: no suggestion"
    _finished_runs(p, "other", [5.0, 5.0, 5.0])      # another schedule's runs are not its own
    _finished_runs(p, "filler", [0.10, 0.20])
    assert sched.suggest_cap(p.db, row()) == {"runs_day": 24, "median_usd": 0.2, "runs": 4, "usd": 6.0}
    _finished_runs(p, "filler", [0.20] * 10)          # only the last 10
    hint = sched.suggest_cap(p.db, row())
    assert hint == {"runs_day": 24, "median_usd": 0.2, "runs": 10, "usd": 6.0}, hint
    assert sched.cap_text(hint) == "suggested cap $6.00 = 24 runs/day x $0.20 median (10 runs) x 1.25"
    assert sched.below_suggestion(p.db) == ["filler cap $1.00/day, " + sched.cap_text(hint)]
    assert any(x.startswith("schedule caps under their suggestion: 1: filler cap $1.00/day")
               for x in audit.lines(p.db, p=p))
    sched.upsert(p.db, "filler", "llm", "1h", budget_usd_day=6, payload={"spec": "x"})
    assert sched.below_suggestion(p.db) == [] and not any("under their suggestion" in x for x in audit.lines(p.db, p=p))
    sched.upsert(p.db, "watch", "command", "1h", payload={"command": "true"})
    _finished_runs(p, "watch", [1.0] * 3)
    # A run that carries a later label (an urgent stamp) is still one of its runs, counted once.
    tid = p.db.add_task("[filler] urgent run", "x", origin="schedule")
    p.db.x("UPDATE tasks SET labels=?, status='done', spent_usd=? WHERE id=?",
           (json.dumps(["filler", "urgent_since:1700000000"]), 3.0, tid))
    bad = p.db.add_task("[filler] bad labels", "x", origin="schedule")
    p.db.x("UPDATE tasks SET labels='not json', status='done', spent_usd=1 WHERE id=?", (bad,))   # never raises
    assert sched.suggest_cap(p.db, row(), n=50)["runs"] == 15, "14 earlier paid runs and this one, once"
    assert sched.suggest_cap(p.db, p.db.one("SELECT * FROM schedules WHERE name='watch'")) is None, "llm only"


def test_ttp_schedules_shows_the_suggested_cap_next_to_the_daily_cap(env, capsys):
    from ttp import cli
    p = make(env)
    _filler(p, budget_day=1)
    _finished_runs(p, "filler", [0.20] * 5)
    capsys.readouterr()
    cli.main(["schedules", p.name])
    listed = capsys.readouterr().out
    cli.main(["schedules", p.name, "show", "filler"])
    shown = json.loads(capsys.readouterr().out)
    assert "cap $1.00/day (suggested cap $6.00 = 24 runs/day x $0.20 median (5 runs) x 1.25)" in listed, listed
    assert shown["budget_usd_day"] == 1 and shown["state"]["suggested_budget_usd_day"]["usd"] == 6.0, shown


def _cap_issues(p, status="open"):
    return p.db.q("SELECT watch_key FROM issues WHERE source='daemon:schedule-cap' AND status=?", (status,))


def _cap_wakes(p):
    return p.db.q("SELECT text FROM events WHERE source='daemon:schedule-cap' AND kind='observation'")


def test_a_schedule_past_80_percent_of_its_own_cap_is_observed_once_a_budget_day_only_on_a_green_gate(env):
    from types import SimpleNamespace
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    gate = lambda level, optional=True: {d.cfg.get("core_provider", "claude"):
                                         SimpleNamespace(allow_optional=optional, level=level)}
    sched.upsert(p.db, "filler", "llm", "1h", budget_usd_day=1, payload={"spec": "x"})
    spend = lambda usd: p.db.x("INSERT INTO ledger(ts,source,usd) VALUES(?,?,?)",
                               (time.time() - 60, "schedule:filler", usd))
    spend(0.70)
    d.gates = gate("green")
    d._schedule_cap_warn()
    assert not _cap_wakes(p), "under 80%"
    spend(0.15)
    for level, optional in (("yellow", True), ("yellow", False), ("orange", False), ("red", False)):
        d.gates = gate(level, optional)
        d._schedule_cap_warn()
    assert not _cap_wakes(p), "only while the gate is green"
    d.gates = gate("green")
    d._schedule_cap_warn()
    wakes = _cap_wakes(p)
    assert len(wakes) == 1 and "$0.85 of its own $1.00" in wakes[0]["text"], wakes
    assert _cap_issues(p) == [{"watch_key": "schedule-cap-80:filler"}]
    spend(0.10)
    d._schedule_cap_warn()
    p.db.x("UPDATE issues SET status='fixed' WHERE source='daemon:schedule-cap'")
    d._schedule_cap_warn()
    assert len(_cap_wakes(p)) == 1, "once a budget day, even once the first is closed by hand"
    # A new budget day: the open warning closes, and it may fire again.
    p.db.x("UPDATE issues SET status='open' WHERE source='daemon:schedule-cap'")
    warned = p.db.kv("schedule_cap_warned")
    p.db.set_kv("schedule_cap_warned", {"filler": {**warned["filler"], "at": time.time() - 86401}})
    d.gates = gate("yellow")
    d._schedule_cap_warn()
    assert not _cap_issues(p) and len(_cap_issues(p, "fixed")) == 1 and len(_cap_wakes(p)) == 1
    d.gates = gate("green")
    d._schedule_cap_warn()
    assert len(_cap_wakes(p)) == 2


def test_the_80_percent_warning_follows_a_fixed_budget_day(env):
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    d.gates = {}
    d.cfg.setdefault("budget", {})["day_start"] = "00:00"
    sched.upsert(p.db, "filler", "llm", "1h", budget_usd_day=1, payload={"spec": "x"})
    p.db.x("INSERT INTO ledger(ts,source,usd) VALUES(?,?,?)", (time.time() - 60, "schedule:filler", 0.9))
    d._schedule_cap_warn()
    d._schedule_cap_warn()
    assert len(_cap_wakes(p)) == 1
    p.db.set_kv("schedule_cap_warned", {"filler": {"day": 0.0, "at": time.time()}})   # raised on an earlier day
    d._schedule_cap_warn()
    assert len(_cap_wakes(p)) == 2


def test_expected_schedule_skips_are_kept_but_never_raised(env, tmp_path):
    """A gate held by the budget, a debounce, an open run and a precheck exit 0 are planned skips."""
    from types import SimpleNamespace
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    d.gates = {d.cfg.get("core_provider", "claude"): SimpleNamespace(allow_optional=False, level="yellow")}
    _filler(p, budget_day=1)
    p.db.x("INSERT INTO ledger(ts,source,usd) VALUES(?,?,?)", (time.time() - 60, "schedule:filler", 2.0))
    d.run_schedules()   # the gate holds it before its own cap is read
    d.gates = {}
    p.db.x("DELETE FROM ledger")
    tid = p.db.add_task("[filler] open", "x", origin="schedule")
    p.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps(["filler"]), tid))
    _filler_due(p)
    d.run_schedules()   # its previous run still open
    p.db.update_task(tid, status="done")
    _prechecked(p, "echo window empty")
    _run_precheck_schedule(d)
    assert [x["reason"] for x in sched.skips(p.db, "filler")] == ["skipped: previous run still open",
                                                                  "skipped: budget yellow"]
    assert [x["reason"] for x in sched.skips(p.db, "summary")] == ["skipped: precheck: window empty"]
    assert not _budget_wakes(p) and not p.db.q("SELECT id FROM issues WHERE source='daemon:schedule-budget'")
    # A debounce: the last run done on unchanged evidence.
    sched.upsert(p.db, "filler", "llm", "1h", payload={"spec": "do filler work", "debounce_h": 6})
    _filler_due(p)
    d.run_schedules()
    run = p.db.one("SELECT id FROM tasks WHERE labels=? AND status='queued'", (json.dumps(["filler"]),))["id"]
    p.db.update_task(run, status="done")
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)",
           (run, "worker", "done", time.time() - 120, time.time() - 60))
    _filler_due(p)
    d.run_schedules()
    assert sched.skips(p.db, "filler", 1)[0]["reason"].startswith("skipped: last run done"), sched.skips(p.db, "filler")
    assert not _budget_wakes(p)


def test_a_schedule_runs_budget_is_its_tier_default_or_its_own_and_never_more_than_the_day_has_left(env):
    """Each run's budget was the whole daily cap, so raising the cap also raised every single run's cap."""
    from ttp import coordinator as coord
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    d.gates = {}
    defaults = p.config()["budget"]["task_default_usd"]

    def queued(budget_day, spent=0.0, **payload):
        p.db.x("DELETE FROM tasks")
        p.db.x("DELETE FROM ledger")
        if spent:
            p.db.x("INSERT INTO ledger(ts,source,usd) VALUES(?,?,?)", (time.time() - 60, "schedule:filler", spent))
        _filler(p, budget_day=budget_day, **payload)
        d.run_schedules()
        return p.db.one("SELECT budget_usd FROM tasks WHERE labels=?", (json.dumps(["filler"]),))["budget_usd"]

    assert queued(100) == defaults["standard"]                      # not the daily cap
    assert queued(None, tier="light") == defaults["light"]
    assert queued(100, budget_usd_run=3) == 3.0
    assert queued(5, spent=4.0) == pytest.approx(1.0)               # what is left of the day
    assert queued(5, spent=4.5, budget_usd_run=3) == pytest.approx(0.5)
    # schedule_set sets and clears it; the file and the action reject a bad one.
    assert coord.apply(p, [{"type": "schedule_set", "name": "filler", "budget_usd_run": 2.5}]) == []
    pay = lambda: json.loads(p.db.one("SELECT payload FROM schedules WHERE name='filler'")["payload"])
    assert pay()["budget_usd_run"] == 2.5
    assert coord.apply(p, [{"type": "schedule_set", "name": "filler", "tier": "deep"}]) == []
    assert pay()["budget_usd_run"] == 2.5   # left out: kept
    assert coord.apply(p, [{"type": "schedule_set", "name": "filler", "budget_usd_run": None,
                            "clear_fields": ["budget_usd_run"]}]) == []
    assert "budget_usd_run" not in pay()
    out = coord.apply(p, [{"type": "schedule_set", "name": "filler", "budget_usd_run": -1}])
    assert len(out) == 1 and "budget_usd_run" in out[0], out
    for kind, payload, why in [("llm", {"budget_usd_run": 0}, "positive number"),
                               ("command", {"command": "true", "budget_usd_run": 1}, "only an llm schedule")]:
        with pytest.raises(ValueError, match=why):
            sched.parse_file(json.dumps([{"name": "x", "kind": kind, "every": "1d", "payload": payload}]))
    assert sched.parse_file(json.dumps([{"name": "x", "kind": "llm", "every": "1d",
                                         "payload": {"budget_usd_run": 1.5}}]))


def test_the_skip_history_survives_a_daemon_restart_is_capped_and_shown(env, capsys):
    from ttp import cli
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    _filler(p, budget_day=1)
    for i in range(sched.SKIP_KEEP + 5):
        sched.record_skip(p.db, "filler", f"skipped: precheck: empty {i}", time.time() - 3600 + i)
    sched.record_skip(p.db, "other", "skipped: budget red")
    p.db.conn.close()
    p = type(p)(p.base)   # a new process: a fresh connection to the same database
    d = Daemon(p.base)
    d.gates = {}
    kept = sched.skips(p.db, "filler", 100)
    assert len(kept) == sched.SKIP_KEEP and kept[0]["reason"] == f"skipped: precheck: empty {sched.SKIP_KEEP + 4}"
    assert [x["reason"] for x in sched.skips(p.db, "other")] == ["skipped: budget red"]
    cli.main(["schedules", p.name, "show", "filler"])
    shown = json.loads(capsys.readouterr().out)["state"]["recent_skips"]
    assert len(shown) == 10 and shown[0]["reason"].endswith(f"empty {sched.SKIP_KEEP + 4}")
    cli.main(["schedules", p.name])
    assert f"({sched.SKIP_KEEP} skip(s) in 24 h)" in capsys.readouterr().out
    for ago, usd, src in ((3600, 0.5, "schedule:filler"), (86400, 0.25, "schedule:filler"),
                          (9 * 86400, 9.0, "schedule:filler"), (3600, 7.0, "schedule:other"), (3600, 1.0, "task:3")):
        p.db.x("INSERT INTO ledger(ts,provider,source,usd) VALUES(?,?,?,?)", (time.time() - ago, "claude", src, usd))
    rows = {r["name"]: r for r in sched.with_costs(p.db)}
    row = rows["filler"]
    assert row["skips_24h"] == sched.SKIP_KEEP and len(row["skips"]) == 5
    assert [x["reason"] for x in row["skips"]] == [x["reason"] for x in sched.skips(p.db, "filler", 5)]
    assert row["cost_7d"] == 0.75, "only its own spend of the last 7 days"


def test_schedule_skip_records_leave_the_quiet_gate_settling_all_held_idle_wakes(env):
    """A skip-history row is a record: it never changes the quiet gate's 'nothing new arrived'
    fingerprint, so an all-held idle wake after a precheck or debounce skip is still settled quiet,
    even when coordinator.quiet_held_kinds names other kinds."""
    from ttp import quietgate, schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    p.db.x("UPDATE messages SET handled=1 WHERE direction='in'")
    t = p.db.add_task("tuning", "s", origin="user")
    p.db.update_task(t, labels=["start_after:" + str(time.time() + 86400)])
    _prechecked(p, "echo window empty")
    d = Daemon(p.base)
    assert sched.SKIP_KIND in quietgate.RECORD_KINDS
    for cfg in ({}, {"coordinator": {"quiet_held_kinds": ["other"]}}):
        fp = quietgate.fingerprint(p.db, cfg, "wake")
        sched.record_skip(p.db, "filler", "skipped: last run done on unchanged evidence")
        assert quietgate.fingerprint(p.db, cfg, "wake") == fp
    cfg, now = {}, time.time()
    fp = quietgate.fingerprint(p.db, cfg, "wake")
    quietgate.left(p.db, fp, 1, now - 60)
    _run_precheck_schedule(d)
    assert [x["reason"] for x in sched.skips(p.db, "summary")] == ["skipped: precheck: window empty"]
    fp2 = quietgate.fingerprint(p.db, cfg, "wake")
    assert fp2 == fp and quietgate.all_held(p.db, cfg, now)
    assert quietgate.quiet(p.db, cfg, [], [], lambda: [], "idle", fp2, now)


def test_schedule_set_refuses_a_timeout_above_its_cap_and_names_the_cap_and_the_value(env):
    """The case behind it: a command schedule set with timeout_s 400 was cut at the daemon's 240 s watcher cap
    with no word of it, so its author believed it had 400 s."""
    from ttp import coordinator as coord
    from ttp import daemon as dm
    from ttp import heal
    from ttp import schedule as sched
    p = make(env)
    row = lambda name: p.db.one("SELECT payload FROM schedules WHERE name=?", (name,))
    base = {"type": "schedule_set", "name": "slow", "kind": "command", "every": "30m", "command": "true"}
    for extra, said in [({"timeout_s": 400}, f"`timeout_s` 400 is above its cap of {dm.WATCHER_MAX_S} s"),
                        ({"timeout_s": "400"}, "`timeout_s` 400 is above its cap"),   # the daemon reads text too
                        ({"timeout_s": 240.5}, "`timeout_s` 240.5 is above its cap"),
                        ({"heal": {"check": "true", "timeout_s": 400}}, "`heal.timeout_s` 400 is above its cap of 240 s"),
                        ({"heal": {"check": "true", "fix": "true", "fix_detached": True, "fix_timeout_s": 20000}},
                         f"`heal.fix_timeout_s` 20000 is above its cap of {heal.FIX_MAX_TIMEOUT_S} s"),
                        ({"kind": "llm", "spec": "sum up", "precheck": "true", "precheck_timeout_s": 600},
                         "`precheck_timeout_s` 600 is above its cap of 240 s")]:
        out = coord.apply(p, [{**base, **extra}])
        assert len(out) == 1 and "schedule_set 'slow' rejected" in out[0] and said in out[0], out
        assert row("slow") is None
    # At the cap it is set as before, and a later change that leaves timeout_s out keeps it.
    assert coord.apply(p, [{**base, "timeout_s": dm.WATCHER_MAX_S}]) == []
    assert json.loads(row("slow")["payload"])["timeout_s"] == dm.WATCHER_MAX_S
    # A stored over-cap value never blocks another change (switching it off, a new command).
    sched.upsert(p.db, "old", "command", "30m", payload={"command": "true", "timeout_s": 400})
    assert coord.apply(p, [{"type": "schedule_set", "name": "old", "enabled": False}]) == []
    assert coord.apply(p, [{"type": "schedule_set", "name": "old", "command": "date"}]) == []
    assert json.loads(row("old")["payload"]) == {"command": "date", "timeout_s": 400}


def _timed_out_runs(p, monkeypatch, name, payload, runs=2):
    """Store command schedule `name` with `payload`, run it `runs` times through the daemon with every
    command timing out; returns (the timeouts it ran with, its last status, daemon.log)."""
    from ttp import daemon as dm
    from ttp import schedule as sched
    seen = []

    def run_group(cmd, **kw):
        seen.append(kw["timeout"])
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(dm.schedrun, "run_group", run_group)
    sched.upsert(p.db, name, "command", "30m", payload=payload)
    d = dm.Daemon(p.base)
    d.gates = {}
    for _ in range(runs):
        p.db.x("UPDATE schedules SET next_run=? WHERE name=?", (time.time() - 1, name))
        _run_precheck_schedule(d)
    status = p.db.one("SELECT last_status FROM schedules WHERE name=?", (name,))["last_status"]
    log = (p.logs / "daemon.log").read_text() if (p.logs / "daemon.log").exists() else ""
    return seen, status, log


def test_a_stored_over_cap_schedule_runs_at_the_cap_warns_once_and_its_timeout_names_both(env, monkeypatch, capsys):
    from ttp import cli
    from ttp import daemon as dm
    p = make(env)
    seen, status, log = _timed_out_runs(p, monkeypatch, "slow", {"command": "sleep 999", "timeout_s": 400})
    assert seen == [dm.WATCHER_MAX_S] * 2
    assert status == f"error: timed out after {dm.WATCHER_MAX_S} s (cap; asked 400)", status
    warn = f"schedule slow: `timeout_s` 400 is above its cap of {dm.WATCHER_MAX_S} s; it runs at the cap"
    assert log.count(warn) == 1, log   # once per schedule, not per run
    err = p.db.q("SELECT text FROM events WHERE source='watcher-error:slow'")
    assert any(f"timed out after {dm.WATCHER_MAX_S} s (cap; asked 400): sleep 999" in e["text"] for e in err), err
    capsys.readouterr()
    cli.main(["schedules", p.name])
    assert "timeout 400s (runs at the cap: `timeout_s` 400 is above its cap of 240 s)" in capsys.readouterr().out
    # Back at the cap the warning's record goes, so a later over-cap value warns again.
    d = dm.Daemon(p.base)
    d._warn_over_cap({"name": "slow", "kind": "command"}, {"command": "x", "timeout_s": 200})
    assert "slow" not in (p.db.kv(d.CAP_WARNED_KEY) or {})
    d._warn_over_cap({"name": "slow", "kind": "command"}, {"command": "x", "timeout_s": 500})
    assert "`timeout_s` 500 is above" in (p.logs / "daemon.log").read_text()


def test_the_over_cap_and_80_percent_warnings_keep_their_own_state_and_never_raise_on_each_other(env):
    """Both warnings once shared one kv key: the over-cap text (a string) then raised AttributeError in
    _schedule_cap_warn every tick. They now keep separate keys, so neither reads the other's entries."""
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    assert d.CAP_WARNED_KEY != dm.SCHEDULE_CAP_KEY
    d._warn_over_cap({"name": "slow", "kind": "command"}, {"command": "x", "timeout_s": 500})
    d._schedule_cap_warn()
    assert "`timeout_s` 500" in p.db.kv(d.CAP_WARNED_KEY)["slow"]
    assert not p.db.kv(dm.SCHEDULE_CAP_KEY) and not p.db.q("SELECT id FROM issues WHERE source=?",
                                                          (dm.KV_SHAPE_SOURCE,))


def test_schedule_cap_state_readers_treat_a_non_object_or_a_bad_entry_as_empty_and_observe_it_once(env):
    """A str, list, int or null at either warning's kv key, or as one schedule's entry, reads as empty
    (that entry dropped) and is rewritten as an object; each distinct bad value is logged and observed
    once (low: an issue record that wakes nobody, keyed by the kv key), never every tick, and never raises."""
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    over = lambda: d._warn_over_cap({"name": "slow", "kind": "command"}, {"command": "x", "timeout_s": 500})
    readers = ((dm.SCHEDULE_CAP_KEY, d._schedule_cap_warn, "dict"), (d.CAP_WARNED_KEY, over, "str"))
    log_file = p.logs / "daemon.log"
    shapes = lambda: [ln for ln in (log_file.read_text() if log_file.exists() else "").splitlines() if "Daemon state" in ln]
    seen = lambda: p.db.one("SELECT COALESCE(SUM(count), 0) n FROM issues WHERE source=?", (dm.KV_SHAPE_SOURCE,))["n"]
    for key, read, entry in readers:
        bad_entry = 7 if entry == "str" else "`timeout_s` 500 is above its cap"
        for value in ("a string", ["a", "list"], 5, None, {"other": bad_entry}):
            p.db.x("INSERT INTO kv(key,value,ts) VALUES(?,?,0) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, json.dumps(value)))
            before, issues = len(shapes()), seen()
            read()
            stored = p.db.kv(key)
            assert isinstance(stored or {}, dict) and "other" not in (stored or {}), (key, value, stored)
            if value is None:
                assert len(shapes()) == before, "null is no value: nothing to report"
                continue
            assert len(shapes()) == before + 1 and key in shapes()[-1] and seen() == issues + 1, (key, value)
            assert ("not an object" if not isinstance(value, dict) else f"not {entry}") in shapes()[-1]
            p.db.x("UPDATE kv SET value=? WHERE key=?", (json.dumps(value), key))   # the same bad value again
            read()
            assert len(shapes()) == before + 1 and seen() == issues + 1, "a distinct bad value is observed once"
    assert not p.db.q("SELECT id FROM events WHERE source=?", (dm.KV_SHAPE_SOURCE,)), "low: a record, no wake"
    log_text = log_file.read_text()
    assert "Traceback" not in log_text and log_text.count("Daemon state schedule_cap_warned holds \"a string\"") == 1


def test_schedule_cap_state_writers_refuse_a_value_that_is_not_an_object_and_name_the_key(env):
    from ttp import daemon as dm
    p = make(env)
    for key in (dm.SCHEDULE_CAP_KEY, dm.OVER_CAP_KEY):
        for value in ("x", ["x"], 3, True):
            with pytest.raises(ValueError, match=key):
                p.db.set_kv(key, value)
        p.db.set_kv(key, {"a": {"day": None, "at": 1}})
        p.db.set_kv(key, None)
    p.db.set_kv("some_other_key", "a string is fine elsewhere")


def test_a_schedule_at_or_under_the_cap_times_out_as_before_with_no_warning(env, monkeypatch):
    from ttp import daemon as dm
    p = make(env)
    seen, status, log = _timed_out_runs(p, monkeypatch, "quick", {"command": "sleep 999", "timeout_s": dm.WATCHER_MAX_S})
    assert seen == [dm.WATCHER_MAX_S] * 2 and status == f"error: timed out after {dm.WATCHER_MAX_S} s", status
    assert "cap" not in log and not p.db.kv(dm.Daemon.CAP_WARNED_KEY)
    err = p.db.q("SELECT text FROM events WHERE source='watcher-error:quick'")
    assert err and all(e["text"] == "watcher command timed out: sleep 999" for e in err), err


def test_an_over_cap_precheck_and_heal_timeout_name_the_cap_and_the_value_asked(env, monkeypatch):
    from ttp import daemon as dm
    from ttp import heal
    p = make(env)

    def run_group(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(dm.schedrun, "run_group", run_group)
    _prechecked(p, "sleep 999", precheck_timeout_s=400)
    d = dm.Daemon(p.base)
    d.gates = {}
    _run_precheck_schedule(d)
    log = _summary(p)[2]
    assert "schedule summary: precheck timed out after 240 s (cap; asked 400); the run goes ahead" in log, log
    assert log.count("schedule summary: `precheck_timeout_s` 400 is above its cap of 240 s") == 1
    # A heal block: loaded at the cap, and its timed-out check or fix says so; at the cap, as before.
    spec = heal.validate({"check": "sleep 999", "fix": "true", "timeout_s": 400})
    assert spec["timeout_s"] == heal.MAX_TIMEOUT_S
    monkeypatch.setattr(heal, "_shell", lambda cmd, cwd, t, env=None: (124, f"timed out after {t:.0f} s"))
    assert heal.run_fix(spec, str(p.root), {}) == (124, "timed out after 240 s (cap; asked 400)")
    assert heal.check(spec, {}, str(p.root))[1].startswith("timed out after 240 s (cap; asked 400)")
    under = heal.validate({"check": "sleep 999", "fix": "true", "timeout_s": 240})
    assert "timeout_asked_s" not in under and heal.run_fix(under, str(p.root), {}) == (124, "timed out after 240 s")
    fix = heal.validate({"check": "true", "fix": "true", "fix_detached": True, "fix_timeout_s": 20000})
    assert fix["fix_timeout_s"] == heal.FIX_MAX_TIMEOUT_S and fix["fix_timeout_asked_s"] == 20000


def test_schedule_and_heal_commands_read_eof_not_the_daemons_open_stdin_pipe(tmp_path):
    """The daemon's stdin an open pipe nobody writes to or closes: a command schedule (or precheck) and a
    heal check that read stdin get EOF at once instead of blocking until their timeout."""
    from ttp import heal, schedrun
    rd, wr = os.pipe()
    saved = os.dup(0)
    os.dup2(rd, 0)
    try:
        t0 = time.monotonic()
        out = schedrun.run_group("cat; echo done", cwd=str(tmp_path), timeout=10, env=None)
        assert out.returncode == 0 and out.stdout == "done\n" and time.monotonic() - t0 < 5, out
        t0 = time.monotonic()
        assert heal._exec("cat; echo done", str(tmp_path), 10) == (0, "done") and time.monotonic() - t0 < 5
    finally:
        os.dup2(saved, 0)
        for fd in (saved, rd, wr):
            os.close(fd)


def test_a_command_schedules_last_runs_printed_lines_are_kept_bounded_and_shown(env, capsys, monkeypatch):
    from ttp import cli, schedrun
    from ttp import daemon as dm
    from ttp import schedule as sched
    p = make(env)
    sched.upsert(p.db, "blip", "command", "30m",
                 payload={"command": "echo run $(cat n 2>/dev/null); echo oops >&2", "timeout_s": 30})
    d = dm.Daemon(p.base)
    d.gates = {}
    monkeypatch.setattr(schedrun, "RUNS_KEPT", 3)
    for n in range(5):
        (p.root / "n").write_text(str(n))
        p.db.x("UPDATE schedules SET next_run=? WHERE name='blip'", (time.time() - 1,))
        _run_precheck_schedule(d)
    runs = schedrun.recent_runs(p.state, "blip")
    assert [r["out"] for r in runs] == ["run 2\n", "run 3\n", "run 4\n"] and runs[-1]["err"] == "oops\n"
    capsys.readouterr()
    cli.main(["schedules", p.name, "show", "blip"])
    shown = json.loads(capsys.readouterr().out)["state"]["recent_runs"]
    assert [r["out"] for r in shown] == [["run 2"], ["run 3"], ["run 4"]] and shown[-1]["rc"] == 0
    # A run's output is cut to its tail; a precheck (no schedule in its env) keeps nothing.
    schedrun.keep_run({"TTP_PROJECT": str(p.base), "TTP_SCHEDULE": "blip"}, 0, "x" * 9000 + "end", "")
    assert schedrun.recent_runs(p.state, "blip")[-1]["out"].endswith("end")
    assert len(schedrun.recent_runs(p.state, "blip")[-1]["out"]) == schedrun.RUN_OUT_CHARS
    schedrun.keep_run({"TTP_PROJECT": str(p.base)}, 0, "pre", "")
    assert len(schedrun.recent_runs(p.state, "blip")) == 3 and not schedrun.recent_runs(p.state, "other")


def _run_now(p, args, serve=True, monkeypatch=None):
    """`ttp schedules <p> run ...` in a thread, the daemon's schedule step serving it (or not) meanwhile:
    (exit code, stdout, stderr)."""
    import contextlib
    import io
    import threading
    from ttp import cli
    from ttp.daemon import Daemon
    out, err, code = io.StringIO(), io.StringIO(), []

    def call():
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["schedules", p.name, "run", *args])
                code.append(0)
            except SystemExit as e:
                code.append(e.code)
    t = threading.Thread(target=call)
    t.start()
    d = Daemon(p.base)
    d.gates = {}
    end = time.time() + 30
    while t.is_alive() and time.time() < end:
        if serve:
            d.run_schedules()
        time.sleep(0.1)
    t.join(5)
    return code[0], out.getvalue(), err.getvalue()


def test_ttp_schedules_run_runs_a_command_schedule_in_the_daemon_as_a_timed_run(env, tmp_path, monkeypatch):
    """The daemon runs it with the usual runner: its observation lines come back on stdout, its exit
    code is the command's, last_run is recorded and the observations are filed as from a timed run."""
    from ttp import schedule as sched
    p = make(env)
    mark = tmp_path / "ran"
    sched.upsert(p.db, "probe", "command", "1d", payload={
        "command": f"echo $$ > {mark}; printf 'disk low on scratch\\nfan stalled on tray 2\\n'; exit 1",
        "timeout_s": 30})
    p.db.x("UPDATE schedules SET next_run=? WHERE name='probe'", (time.time() + 86400,))   # not due
    monkeypatch.setenv("TTP_TASK", "4242")
    code, out, err = _run_now(p, ["probe"])
    assert code == 1 and out.splitlines() == ["disk low on scratch", "fan stalled on tray 2"], (out, err)
    assert err.strip().splitlines()[-1] == "exit 1", err
    assert int(mark.read_text()) != os.getpid()   # run by the daemon's runner, never in this process
    row = p.db.one("SELECT last_run, last_status, next_run FROM schedules WHERE name='probe'")
    assert row["last_run"] and row["last_status"].startswith("ok (1 observation"), dict(row)
    assert row["next_run"] > time.time() + 86000   # timed again from this run
    assert p.db.q("SELECT id FROM issues WHERE source='watcher:probe'") or \
        p.db.q("SELECT id FROM events WHERE source='watcher:probe'")
    assert not list((p.state / "schedule-now").iterdir())   # its request files are gone


def test_ttp_schedules_run_refuses_unknown_and_llm_schedules_with_one_line_and_runs_nothing(env):
    from ttp import schedule as sched
    p = make(env)
    sched.upsert(p.db, "think", "llm", "1d", payload={"prompt": "look around"})
    for name, why in (("nope", "no schedule 'nope'"), ("think", "is a llm schedule; only command schedules")):
        code, out, err = _run_now(p, [name], serve=False)
        assert code == 2 and out == "" and len(err.strip().splitlines()) == 1 and why in err, (name, out, err)
    assert not (p.state / "schedule-now").exists() or not list((p.state / "schedule-now").iterdir())
    code, out, err = _run_now(p, [], serve=False)
    assert code and "usage: ttp schedules <name> run <schedule>" in err


def test_a_builtin_watcher_schedules_fix_task_names_a_route_the_cli_supports(env):
    """A built-in watcher schedule has no command a worker could run by hand: `ttp schedules run` refuses
    a watcher schedule. Its fix task's spec must name the route that exists instead: wait a bounded time
    for the schedule's next automatic run and read the receipt the daemon records."""
    import contextlib
    import io
    import json as _json
    from ttp import cli, daemon as dm, schedule as sched
    p = make(env)
    err = "error: blind: none of 3 PRs read (the calls could not run)"
    specs = {}
    for name, payload, enabled in (("pr-watch", {"builtin": "prs"}, True),
                                    ("log-watch", {}, True),      # no builtin key: the name is the builtin
                                    ("off-watch", {"builtin": "prs"}, False)):
        sched.upsert(p.db, name, "watcher", "5m", enabled=enabled, payload=payload)
        p.db.x("UPDATE schedules SET last_run=?, last_status=? WHERE name=?", (time.time() - 60, err, name))
        # the second failed run in a row, through the daemon's run-recording entry point
        dm.Daemon(p.base)._schedule_ran(dict(p.db.one("SELECT * FROM schedules WHERE name=?", (name,))), err, None)
        specs[name] = p.db.one("SELECT spec FROM tasks WHERE labels LIKE ?", (f"%schedule_fix:{name}%",))["spec"]
    spec = specs["pr-watch"]
    assert "Run the command once by hand" not in spec and "Its command:" not in spec, spec
    assert "Its builtin: prs" in spec, spec
    assert "wait for its next automatic run" in spec and "300 s period" in spec, spec
    assert f"ttp schedules {p.name} show pr-watch" in spec and "state.last_status" in spec, spec
    assert "Its builtin: log-watch" in specs["log-watch"], specs["log-watch"]   # the runner's own pick
    off = specs["off-watch"]
    assert "re-enable it first" in off and "is switched off" in off, off
    # the run it used to ask for is the one the CLI refuses; the route it names now works, read-only
    code, out, e = _run_now(p, ["pr-watch"], serve=False)
    assert code == 2 and "is a watcher schedule; only command schedules run now" in e, (code, out, e)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli.main(["schedules", p.name, "show", "pr-watch"])
    state = _json.loads(buf.getvalue())["state"]
    assert state["last_status"] == err and state["last_run"], buf.getvalue()


def test_an_llm_schedules_fix_task_names_the_route_the_cli_supports(env):
    """An llm schedule has no command either: `ttp schedules run` refuses it, so its fix task's spec names
    the wait for its next automatic run and the receipt `ttp schedules show` reads, never a hand run."""
    from ttp import daemon as dm, schedule as sched
    p = make(env)
    err = "error: the prompt run failed"
    sched.upsert(p.db, "digest", "llm", "1h", payload={"prompt": "digest.md", "spec": "Summarise the day."})
    p.db.x("UPDATE schedules SET last_run=?, last_status=? WHERE name=?", (time.time() - 60, err, "digest"))
    dm.Daemon(p.base)._schedule_ran(dict(p.db.one("SELECT * FROM schedules WHERE name=?", ("digest",))), err, None)
    spec = p.db.one("SELECT spec FROM tasks WHERE labels LIKE ?", ("%schedule_fix:digest%",))["spec"]
    assert "Run the command once by hand" not in spec and "Its command:" not in spec, spec
    assert "Its prompt: harness/prompts/digest.md + Summarise the day." in spec, spec
    assert "wait for its next automatic run" in spec and "3600 s period" in spec, spec
    assert f"ttp schedules {p.name} show digest" in spec and "state.last_status" in spec, spec
    sched.upsert(p.db, "job", "command", "1h", payload={"command": "true"})
    p.db.x("UPDATE schedules SET last_run=?, last_status=? WHERE name=?", (time.time() - 60, err, "job"))
    dm.Daemon(p.base)._schedule_ran(dict(p.db.one("SELECT * FROM schedules WHERE name=?", ("job",))), err, None)
    assert "Run the command once by hand" in p.db.one(
        "SELECT spec FROM tasks WHERE labels LIKE ?", ("%schedule_fix:job%",))["spec"]


def test_a_forged_run_now_request_runs_only_a_command_schedule_from_the_config(env, tmp_path):
    """The daemon checks the request itself: a name not in the config or an llm schedule is answered with
    the refusal; a command in the request is never read."""
    from ttp import schednow
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    sched.upsert(p.db, "think", "llm", "1d", payload={"prompt": "look around"})
    evil = tmp_path / "evil"
    d = schednow.folder(p)
    d.mkdir(parents=True)
    ids = {}
    for name in ("nope", "think", "../x"):
        rid = ids[name] = f"1-{len(ids)}"
        (d / f"{rid}.json").write_text(json.dumps({"schedule": name, "command": f"touch {evil}"}))
        (d / f"{rid}.run").write_text("{}")   # what a claim leaves; pending() renames over it
    dm = Daemon(p.base)
    dm.gates = {}
    dm.run_schedules()
    for name, rid in ids.items():
        res = json.loads((d / f"{rid}.out").read_text())
        assert res["status"].startswith("refused: ") and res["rc"] is None, (name, res)
    assert not evil.exists() and not dm._sched_runs
    assert p.db.one("SELECT last_run FROM schedules WHERE name='think'")["last_run"] is None


def test_ttp_schedules_run_from_a_sandbox_queues_for_the_daemon_and_says_so_when_none_serves(env, tmp_path,
                                                                                              monkeypatch):
    """The caller only queues a request; with no daemon taking it, it is withdrawn after the pickup wait
    and the command never ran."""
    from ttp import schednow
    from ttp import schedule as sched
    p = make(env)
    mark = tmp_path / "ran"
    sched.upsert(p.db, "probe", "command", "1h", payload={"command": f"touch {mark}", "timeout_s": 30})
    monkeypatch.setattr(schednow, "PICKUP_S", 0.5)
    code, out, err = _run_now(p, ["probe"], serve=False)
    assert code == 75 and out == "" and "did not take the request" in err, err
    assert not mark.exists() and not list(schednow.folder(p).iterdir())


def test_a_run_now_request_joins_a_run_already_going_and_never_starts_a_second(env, tmp_path):
    from ttp import schednow
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    count = tmp_path / "count"
    sched.upsert(p.db, "slow", "command", "1h", payload={"command": f"echo x >> {count}; sleep 4; echo done",
                                                          "timeout_s": 30})
    d = Daemon(p.base)
    d.gates = {}
    d.run_schedules()   # due now (never ran): started
    assert "slow" in d._sched_runs
    rid = schednow.request(p, "slow", None)
    end = time.time() + 20
    while not (schednow.folder(p) / f"{rid}.out").exists() and time.time() < end:
        d.run_schedules()
        time.sleep(0.1)
    res = schednow.wait(p, rid, pickup_s=1, slack_s=1)
    assert res == {"rc": 0, "stdout": "done", "status": res["status"]} and res["status"].startswith("ok"), res
    assert count.read_text() == "x\n"


def test_a_new_or_re_enabled_command_schedule_that_never_ran_runs_at_the_next_pass(env):
    """Not a whole `every` (or a distant `at`) later; an llm schedule, or one that ran before, keeps its slot."""
    from ttp import schedule as sched
    p = make(env)
    now = time.time()
    sched.upsert(p.db, "cmd", "command", "1d", payload={"command": "true"})
    sched.upsert(p.db, "cmdat", "command", "1d", at="03:00", payload={"command": "true"})
    sched.upsert(p.db, "think", "llm", "1d", payload={"prompt": "x"})
    nxt = {r["name"]: r["next_run"] for r in p.db.q("SELECT name, next_run FROM schedules")}
    assert nxt["cmd"] <= time.time() and nxt["cmdat"] <= time.time() and nxt["think"] > now + 86000, nxt
    assert {r["name"] for r in sched.due(p.db)} >= {"cmd", "cmdat"}
    for how in ("web", "file"):
        p.db.x("UPDATE schedules SET enabled=0, last_run=NULL, next_run=? WHERE name='cmd'", (now + 86400,))
        if how == "web":
            sched.set_enabled(p.db, "cmd", True)
        else:
            sched.upsert(p.db, "cmd", "command", "1d", payload={"command": "true"})
        assert p.db.one("SELECT next_run FROM schedules WHERE name='cmd'")["next_run"] <= time.time(), how
    p.db.x("UPDATE schedules SET enabled=0, last_run=?, next_run=? WHERE name='cmd'", (now - 3600, now + 86400))
    sched.set_enabled(p.db, "cmd", True)   # it ran before: its slot stays
    assert p.db.one("SELECT next_run FROM schedules WHERE name='cmd'")["next_run"] == now + 86400


def test_a_command_schedule_status_counts_error_lines_apart_and_a_run_of_only_errors_is_a_failed_check(env, capsys):
    """A line with "error": true means the check could not run: a run of only such lines reads 'error'
    and shows as failing (list, ttp status, web app); a mixed run counts them; plain runs are unchanged.
    Exit 0 and 1 stay normal runs."""
    from ttp import cli, coordinator as coord, daemon as dm, schedule as sched
    p = make(env)
    out = p.root / "out.txt"
    assert coord.apply(p, [{"type": "schedule_set", "name": "acct", "kind": "command", "every": "1h",
                            "command": f"cat {shlex.quote(str(out))}; exit 1"}]) == []
    d = dm.Daemon(p.base)
    line = lambda text, **kw: json.dumps({"text": text, "severity": "normal", **kw}) + "\n"

    def run(printed):
        out.write_text(printed)
        p.db.x("UPDATE schedules SET next_run=? WHERE name='acct'", (time.time() - 1,))
        d.run_schedules()
        return p.db.one("SELECT last_status FROM schedules WHERE name='acct'")["last_status"]

    assert run(line("pr state: gh is not logged in", error=True)) == "error (1 lines: check could not run)"
    assert [r["name"] for r in sched.broken(p.db)] == ["acct"]
    assert "acct (error (1 lines" in sched.broken_line(p.db)
    cli.main(["schedules", p.name])
    assert "error (1 lines: check could not run)" in capsys.readouterr().out
    assert run(line("a", error=True) + line("b", error=True)) == "error (2 lines: check could not run)"
    assert run(line("ledger: entry missing") + line("ledger: cannot read", error=True)) \
        == "ok (1 observations, 1 errors)"
    assert sched.broken(p.db) == []
    # A string "true" is no error flag: a report, as before.
    assert run(line("ledger: entry missing") + line("x", error="true")) == "ok (2 observations)"
    assert run("") == "ok (0 observations)"
    # Without the command failing, an error-only run at exit 0 reads the same.
    p.db.x("UPDATE schedules SET payload=? WHERE name='acct'",
           (json.dumps({"command": f"cat {shlex.quote(str(out))}"}),))
    assert run(line("cannot reach the api", error=True)) == "error (1 lines: check could not run)"


def test_a_command_watcher_that_crashes_at_a_normal_exit_code_is_a_failed_run_that_leaves_its_issues(
        env, tmp_path, capsys):
    """A watcher that crashes prints nothing on stdout: exit 1 with stderr, or a Python traceback at exit 0,
    is a failed run ('error: watcher command failed rc=N: <stderr tail>', shown by `ttp schedules`), never
    'ok (0 observations)': its open reports, receipts and mutes stay as they are. A quiet exit 1 and chatter on
    stderr at exit 0 are still clean runs."""
    from ttp import cli, schedule as sched
    r = _receipt_rig(env, tmp_path, name="acct")
    tick, db, src, err, out = r["tick"], r["db"], r["src"], r["err"], r["out"]
    state = lambda: {x["title"]: x["status"] for x in db().q("SELECT title, status FROM issues WHERE source=?", (src,))}
    assert tick(_line("ledger: entry missing")) == ("ok (1 observations)", 1)
    crash = "python3 -c 'import no_such_module_here'"
    for cmd, rc in ((crash, 1), (f"{crash}; true", 0), ("echo the-real-cause >&2; exit 1", 1)):
        status, woke = tick(command=cmd)
        assert status.startswith(f"error: watcher command failed rc={rc}: "), (cmd, status)
        assert state() == {"ledger: entry missing": "open"}, (cmd, state())
    assert "the-real-cause" in status and "ModuleNotFoundError" in db().one(
        "SELECT text FROM events WHERE source=? ORDER BY id LIMIT 1", (err,))["text"]
    assert [x["name"] for x in sched.broken(db())] == ["acct"]
    cli.main(["schedules", r["p"].name])
    assert "watcher command failed rc=1: the-real-cause" in capsys.readouterr().out
    # Clean runs: chatter on stderr at exit 0, then a quiet exit 1, which closes its reports as before.
    assert tick(command="echo warming up >&2; true")[0] == "ok (0 observations)"
    assert tick("")[0] == "ok (0 observations)" and state() == {"ledger: entry missing": "fixed"}


def test_a_daily_review_starting_late_re_reads_its_coordinator_stats_at_start(env):
    """The daily review's stats were the state when it was queued: one that waited a day reported a
    day-old 'coordinator turns' line (none of the session wakes since) as today's. A run starting
    sched.FEED_STALE_S or more after it was queued re-reads them; a coordinator's later note stays."""
    from ttp import daemon, schedule as sched
    p = make(env)
    dm = daemon.Daemon(p.base)
    s = {"name": "daily-review", "budget_usd_day": None, "last_run": None, "description": "review"}
    p.db.x("DELETE FROM tasks WHERE origin='schedule'")
    assert dm._schedule_llm(s, {}) == "queued"
    task = p.db.one("SELECT * FROM tasks WHERE origin='schedule'")
    audit = "Self-efficiency audit (last 24 h):\n- nothing to grade"
    assert audit in task["spec"] and "[stats read at " in task["spec"], task["spec"][-600:]
    p.db.update_task(task["id"], spec=task["spec"] + "\n\nCoordinator note: also check the push queue.")
    assert audit in dm._fresh_feed(p.db.one("SELECT * FROM tasks WHERE id=?", (task["id"],)))["spec"]   # not stale yet
    p.db.x("INSERT INTO runs(role,status,started,cost_usd,session_id) VALUES('coordinator','ok',?,2.5,'sess-1')",
           (time.time(),))                                   # a persistent-session wake after the enqueue
    p.db.x("UPDATE tasks SET created=created-? WHERE id=?", (sched.FEED_STALE_S + 60, task["id"]))
    got = dm._fresh_feed(p.db.one("SELECT * FROM tasks WHERE id=?", (task["id"],)))
    stored = p.db.one("SELECT spec FROM tasks WHERE id=?", (task["id"],))["spec"]
    assert got["spec"] == stored
    assert "coordinator turns: 1, $2.50" in stored and audit not in stored, stored[-900:]
    assert "[stats re-read at " in stored and "[stats read at " not in stored
    assert stored.endswith("Coordinator note: also check the push queue."), stored[-200:]
    assert sched.refresh_feed("no stats here", "x", time.time(), time.time(), None) is None


def test_a_command_watcher_side_error_alone_is_not_a_failed_run(env):
    """A line with "error": "side" (only a side check failed; the main check ran) is reported under the
    watcher's error source but never makes the run fail, so two such runs queue no fix task.
    "error": true alone, with or without side errors, and an exit outside (0, 1) still fail it."""
    from ttp import coordinator as coord, daemon as dm, schedule as sched
    p = make(env)
    out = p.root / "out.txt"
    assert coord.apply(p, [{"type": "schedule_set", "name": "acct", "kind": "command", "every": "1h",
                            "command": f"cat {shlex.quote(str(out))}"}]) == []
    d = dm.Daemon(p.base)
    line = lambda text, **kw: json.dumps({"text": text, "severity": "low", **kw}) + "\n"

    def run(printed, rc=0):
        out.write_text(printed)
        p.db.x("UPDATE schedules SET payload=?, next_run=? WHERE name='acct'",
               (json.dumps({"command": f"cat {shlex.quote(str(out))}; exit {rc}"}), time.time() - 1))
        d.run_schedules()
        return p.db.one("SELECT last_status FROM schedules WHERE name='acct'")["last_status"]

    side = line("acct: side lookup skipped: ssh timed out after 20s", error="side")
    assert run(side) == "ok (0 observations, 1 side errors)"
    assert run(side) == "ok (0 observations, 1 side errors)"
    assert sched.broken(p.db) == []
    assert p.db.q("SELECT id FROM tasks WHERE title LIKE '%acct%'") == []
    err = p.db.q("SELECT title FROM issues WHERE source='watcher-error:acct'")
    assert err and all("side lookup skipped" in e["title"] for e in err), err   # reported, as an error line
    assert run(line("ledger: entry missing") + side) == "ok (1 observations, 1 side errors)"
    # A real error still fails the run, also beside a side error, and so does a failed exit code.
    assert run(line("cannot reach the api", error=True)) == "error (1 lines: check could not run)"
    assert run(line("cannot reach the api", error=True) + side) == "error (2 lines: check could not run)"
    assert run(line("ledger: entry missing") + line("x", error=True) + side) \
        == "ok (1 observations, 1 errors, 1 side errors)"
    assert sched.failing(run(side, rc=3))


def test_a_slow_llm_schedule_runs_off_the_tick_and_one_that_keeps_timing_out_is_one_keyed_observation(env, monkeypatch):
    """The case behind it: a plain llm schedule's run (its de-slop scan) ran on the tick, so run_schedules
    hit its step budget every tick and named no schedule. Every schedule now runs off the tick under its own
    timeout: the step returns after its short wait, a quick schedule beside the slow one still runs, the
    step names the schedule it starts, and each timeout of the slow one is the same keyed observation."""
    import threading
    from ttp import daemon as dmod, schedule as sched
    p = make(env)
    sched.upsert(p.db, "slow-plan", "llm", "1d", payload={"spec": "plan it", "deslop": True})
    sched.upsert(p.db, "quick", "command", "1d", payload={"command": "true", "timeout_s": 30})
    release = threading.Event()
    real = dmod.Daemon._schedule_llm

    def slow_llm(self, s, payload):
        if s["name"] == "slow-plan":
            release.wait(60)
            return "skipped: released"
        return real(self, s, payload)
    monkeypatch.setattr(dmod.Daemon, "_schedule_llm", slow_llm)
    real_timeout = dmod.Daemon._schedule_timeout
    monkeypatch.setattr(dmod.Daemon, "_schedule_timeout",
                        lambda self, s, payload: 0.3 if s["name"] == "slow-plan" else real_timeout(self, s, payload))
    d = dmod.Daemon(p.base)
    d.gates = {}
    seen, held = [], []
    monkeypatch.setattr(d, "observe", lambda source, text, *a, **k: seen.append((text, k.get("key"))))
    real_over = d._step_over
    monkeypatch.setattr(d, "_step_over", lambda holder, task=None: held.append(holder) or real_over(holder, task))

    def due():
        p.db.x("UPDATE schedules SET next_run=? WHERE name IN ('slow-plan','quick')", (time.time() - 1,))
    try:
        for n in (1, 2):
            due()
            t = time.monotonic()
            d.run_schedules()
            assert time.monotonic() - t < dmod.SCHEDULE_WAIT_S + 5, "the slow schedule held the step"
            assert "slow-plan" in d._sched_runs
            assert p.db.one("SELECT last_status FROM schedules WHERE name='quick'")["last_status"] is not None
            time.sleep(0.4)
            d.run_schedules()   # past its timeout: recorded failed, observed under its key
            timeouts = [k for text, k in seen if "slow-plan timed out" in text]
            assert timeouts == ["schedule-timeout:slow-plan"] * n, seen
            assert p.db.one("SELECT last_status FROM schedules WHERE name='slow-plan'")["last_status"].startswith(
                "error: timed out")
            release.set()
            d._sched_runs["slow-plan"].done.wait(30)
            d.run_schedules()   # its thread ended: dropped, so it can run again
            assert "slow-plan" not in d._sched_runs
            release.clear()
    finally:
        release.set()
    assert any(h.startswith("schedule slow-plan (llm: de-slop scan)") for h in held), held
    assert any(h.startswith("schedule quick (command: true)") for h in held), held


# A schedule turned off stops the jobs its runs left running (schedjobs). The case behind it: a schedule
# was off, but runners it had started a day earlier kept running and loading a shared server, and no
# task owned them to stop them.
def _schedule_job(p, tmp_path, argv, cwd=None, **env):
    """A detached process of this project (its own session, working in `cwd`, default the project root)
    running `argv`, whose first word (ttp) is a script named ttp that sleeps; TTP_* task variables cleared
    unless given in `env` (an empty value drops the variable)."""
    fake = tmp_path / "bin" / "ttp"
    if not fake.exists():
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(120)\n")
        fake.chmod(0o755)
    e = {k: v for k, v in os.environ.items() if k not in ("TTP_TASK", "TTP_TASK_ID", "TTP_RUN_ID", "TTP_SCHEDULE")}
    e.update({"TTP_PROJECT": str(p.base), **env})
    e = {k: v for k, v in e.items() if v != ""}
    proc = subprocess.Popen([str(fake), *argv[1:]], env=e, start_new_session=True, cwd=str(cwd or p.root),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert _until_true(lambda: str(fake).encode() in Path(f"/proc/{proc.pid}/cmdline").read_bytes())
    return proc


def _job_ended(proc, timeout=20):
    try:
        proc.wait(timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc")
def test_turning_a_schedule_off_stops_the_detached_jobs_its_runs_left_and_nothing_else(env, tmp_path, monkeypatch):
    from ttp import detach, jobstop, schedjobs, schedule as sched
    from ttp.daemon import Daemon
    monkeypatch.setattr(jobstop, "PIDS_TERM_S", 2.0)
    p = make(env)
    cmd = "ttp model-bench terminalbench --detach"
    sched.upsert(p.db, "bench", "command", "1h", payload={"command": cmd})
    sched.upsert(p.db, "other", "command", "1h", payload={"command": "ttp other check"})
    argv = ["ttp", "model-bench", "terminalbench", "--runner", "m"]
    mine = _schedule_job(p, tmp_path, argv, TTP_SCHEDULE="bench")
    other = _schedule_job(p, tmp_path, argv, TTP_SCHEDULE="other")
    elsewhere = _schedule_job(p, tmp_path, argv, TTP_SCHEDULE="bench", TTP_PROJECT=str(tmp_path / "another"))
    run_dir = p.runs / "7"
    run_dir.mkdir(parents=True)
    r = _ttp_run(p, "detach", "drv", "--", *_until(tmp_path / "never"),
                 env={"TTP_RUN_DIR": str(run_dir), "TTP_SCHEDULE": "bench", "TTP_TASK": "", "TTP_TASK_ID": "",
                      "TTP_RUN_ID": "", "TTP_HOME": str(env["home"])})
    assert r.returncode == 0, r.stderr
    rc = (run_dir / "drv.rc").resolve()
    assert _until_true(lambda: jobstop.running(rc))
    assert _record(rc).get("schedule") == "bench"   # the registry names the schedule that started it
    try:
        d = Daemon(p.base)
        d.gates = {}
        d._stop_off_schedule_jobs()   # all on: nothing stopped
        assert mine.poll() is None and jobstop.running(rc)
        sched.set_enabled(p.db, "bench", False)
        cwd = p.state / "post-land" / "tree"   # a suite run from a checkout inside the state (post-land)
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        d._stop_off_schedule_jobs()   # the tick after it is turned off
        assert _job_ended(mine) and _until_true(lambda: not jobstop.running(rc))
        assert not list(cwd.iterdir()) and "SIGTERM" in (p.logs / "schedule-bench.log").read_text()
        assert other.poll() is None and elsewhere.poll() is None   # an enabled schedule's, another project's
        ev = [json.loads(e["data"]) for e in p.db.q("SELECT data FROM events WHERE kind=?", (jobstop.EVENT,))]
        assert {e.get("schedule") for e in ev} == {"bench"} and len(ev) == 2, ev
        sig = [json.loads(x) for x in (p.state / detach.SIGNALS).read_text().splitlines()]
        assert {s["reason"] for s in sig} == {schedjobs.REASON} and {s["by"] for s in sig} >= {schedjobs.BY}
        d._stop_off_schedule_jobs()   # nothing left: no second event
        assert len(p.db.q("SELECT id FROM events WHERE kind=?", (jobstop.EVENT,))) == 2
    finally:
        for x in (mine, other, elsewhere):
            x.kill()
            x.wait()
        (tmp_path / "never").touch()


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc")
def test_a_schedule_already_off_has_jobs_started_before_the_marker_stopped_on_the_next_tick(env, tmp_path, monkeypatch):
    from ttp import jobstop, schedjobs, schedule as sched
    from ttp.daemon import Daemon
    monkeypatch.setattr(jobstop, "PIDS_TERM_S", 2.0)
    p = make(env)
    sched.upsert(p.db, "bench", "command", "1h", enabled=False,
                 payload={"command": "ttp model-bench terminalbench --detach"})
    assert schedjobs.command_words("ttp model-bench terminalbench --detach && echo ok") == ["model-bench", "terminalbench"]
    runner = ["ttp", "model-bench", "terminalbench", "--runner", "m"]
    old = _schedule_job(p, tmp_path, runner)   # no TTP_SCHEDULE: started before the upgrade
    locked = _schedule_job(p, tmp_path, ["ttp", "lock", "chat", "--", "python3", "-m", "ttp", "model-bench",
                                         "terminalbench", "--reference", "--runner", "m"])
    tasks = _schedule_job(p, tmp_path, runner, TTP_TASK="5")   # a task's run: follows its task
    unrelated = _schedule_job(p, tmp_path, ["ttp", "model-bench", "status"])
    outside = _schedule_job(p, tmp_path, runner, cwd=tmp_path)   # not under the project's root: not proven ours
    try:
        d = Daemon(p.base)
        d.gates = {}
        d.run_schedules()
        assert _job_ended(old) and _job_ended(locked)
        assert tasks.poll() is None and unrelated.poll() is None and outside.poll() is None
        texts = [e["text"] for e in p.db.q("SELECT text FROM events WHERE kind=?", (jobstop.EVENT,))]
        assert len(texts) == 2 and all("schedule bench" in t and "started before" in t for t in texts), texts
    finally:
        for x in (old, locked, tasks, unrelated, outside):
            x.kill()
            x.wait()


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc")
def test_bench_hold_stops_this_projects_runner_groups_recorded_or_older_and_detach_stop_finds_recorded_ones(
        env, tmp_path, monkeypatch):
    from ttp import detach, jobstop, schedjobs, tbcycle
    from ttp.daemon import Daemon
    monkeypatch.setattr(jobstop, "PIDS_TERM_S", 2.0)
    p = make(env)
    p.set_config("model_bench.terminalbench", {"on": True})
    runner = ["ttp", "model-bench", "terminalbench", "--runner", "m"]
    recorded = _schedule_job(p, tmp_path, runner, TTP_PROJECT="")   # its environment names no project
    schedjobs.record(p, recorded.pid, tbcycle.RUNNER, "terminalbench")
    old = _schedule_job(p, tmp_path, runner)   # started by an older launcher: no record, no trial_stop
    outside = _schedule_job(p, tmp_path, runner, cwd=tmp_path)
    ref = _schedule_job(p, tmp_path, ["ttp", "model-bench", "terminalbench", "--reference", "--runner", "m"])
    foreign = _schedule_job(p, tmp_path, runner, TTP_PROJECT=str(tmp_path / "another"))
    later = None
    try:
        d = Daemon(p.base)
        d.gates = {}
        d._stop_off_schedule_jobs()   # the bench runs: nothing stopped
        assert all(x.poll() is None for x in (recorded, old, outside, ref, foreign))
        p.set_config("model_bench.hold", True)
        d._stop_off_schedule_jobs()   # held: the tick stops this project's runners at once
        assert _job_ended(recorded) and _job_ended(old)
        assert all(x.poll() is None for x in (outside, ref, foreign))
        sig = [json.loads(x) for x in (p.state / detach.SIGNALS).read_text().splitlines()]
        assert {s["reason"] for s in sig} == {tbcycle.STOP_REASON}
        texts = [e["text"] for e in p.db.q("SELECT text FROM events WHERE kind=?", (jobstop.EVENT,))]
        assert len(texts) == 2 and all("model_bench.hold is on" in t for t in texts), texts
        later = _schedule_job(p, tmp_path, runner, TTP_PROJECT="")
        schedjobs.record(p, later.pid, tbcycle.RUNNER, "terminalbench")
        assert set(schedjobs.recorded(p)) == {later.pid}   # gone entries dropped on write
        r = _ttp_run(p, "detach", "--stop", "terminalbench", env={"TTP_PROJECT": str(p.base)})
        assert r.returncode == 0, r.stderr
        assert _job_ended(later) and "recorded terminalbench runner" in r.stdout, r.stdout
    finally:
        for x in (recorded, old, outside, ref, foreign, later):
            if x:
                x.kill()
                x.wait()


def test_an_llm_schedules_slow_plan_step_finishes_and_one_past_its_cap_retries_later_with_a_backoff(env, monkeypatch):
    """The case behind it: off the tick, an llm schedule's timeout was its precheck's plus two graces (about
    180 s), so the daily review's 361 s feed was recorded failed and its result dropped. Its timeout now
    covers its plan step (SCHEDULE_LLM_PLAN_S): a slow plan step finishes and records. One past even that is
    recorded failed and runs again after SCHEDULE_LLM_RETRY_S (never the next tick, never past its period);
    a task it queued late is recorded, and a run that ends resets the backoff."""
    import threading
    from ttp import daemon as dmod, schedule as sched
    p = make(env)
    sched.upsert(p.db, "review", "llm", "1d", payload={"spec": "review it"})
    d = dmod.Daemon(p.base)
    d.gates = {}
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    row = p.db.one("SELECT * FROM schedules WHERE name='review'")
    assert d._schedule_timeout(row, {}) >= 361 + 120   # the daily review's measured plan step, past its precheck
    monkeypatch.setattr(dmod, "_watcher_timeout", lambda payload: 0)
    monkeypatch.setattr(dmod, "SCHEDULE_GRACE_S", 0)
    step, release = {"s": 0.0}, threading.Event()

    def plan(self, s, payload):
        if step["s"]:
            time.sleep(step["s"])
        else:
            release.wait(30)
        return "queued"
    monkeypatch.setattr(dmod.Daemon, "_schedule_llm", plan)

    def status():
        return p.db.one("SELECT last_status, next_run FROM schedules WHERE name='review'")

    def tick_until_done():
        for _ in range(100):
            d.run_schedules()
            if "review" not in d._sched_runs:
                return
            time.sleep(0.05)
        raise AssertionError("the run never ended")

    monkeypatch.setattr(dmod, "SCHEDULE_LLM_PLAN_S", 1.5)
    step["s"] = 0.5   # slow, inside its cap: it finishes and records
    p.db.x("UPDATE schedules SET next_run=? WHERE name='review'", (time.time() - 1,))
    tick_until_done()
    assert status()["last_status"] == "queued"

    monkeypatch.setattr(dmod, "SCHEDULE_LLM_PLAN_S", 0.2)
    step["s"] = 0.0   # past its cap: held until released
    for n, wait in ((1, 600), (2, 1800)):
        p.db.x("UPDATE schedules SET next_run=? WHERE name='review'", (time.time() - 1,))
        d.run_schedules()
        time.sleep(0.4)
        before = time.time()
        d.run_schedules()
        got = status()
        assert got["last_status"].startswith("error: timed out"), got["last_status"]
        assert before - 5 <= float(got["next_run"]) - wait <= time.time() + 5, (n, got["next_run"] - before)
        assert p.db.kv(dmod.SCHEDULE_LLM_RETRY_KEY) == {"review": n}
        release.set()
        d._sched_runs["review"].done.wait(30)
        d.run_schedules()   # its late result queued a task: recorded, not dropped
        assert "review" not in d._sched_runs
        assert status()["last_status"] == "queued (after its timeout)"
        release.clear()
        d.run_schedules()   # not due: nothing starts on the next tick
        assert "review" not in d._sched_runs
        p.db.set_kv(dmod.SCHEDULE_LLM_RETRY_KEY, {"review": n})   # the late record reset it; the test keeps the streak
    p.db.x("UPDATE schedules SET every_s=? WHERE name='review'", (900,))
    p.db.x("UPDATE schedules SET next_run=? WHERE name='review'", (time.time() - 1,))
    d.run_schedules()
    time.sleep(0.4)
    before = time.time()
    d.run_schedules()
    assert float(status()["next_run"]) <= before + 900 + 5   # never past its own period
    release.set()
    d._sched_runs["review"].done.wait(30)
    d.run_schedules()
    assert p.db.kv(dmod.SCHEDULE_LLM_RETRY_KEY) == {}   # a run that ended resets the backoff


def _window_daemon(p, monkeypatch, barrier=None):
    """Daemons on their own connections (as schedule runs have) for llm schedule `nightly`; `barrier` holds
    each one after its open-run check, so both reach the enqueue together."""
    import copy
    from ttp import daemon as dmod, schedule as sched
    sched.upsert(p.db, "nightly", "llm", "1d", at="04:30", payload={"skip_if_idle": False})
    base = dmod.Daemon(p.base)
    if barrier is not None:
        monkeypatch.setattr(dmod.Daemon, "_schedule_precheck", lambda self, s, payload: (barrier.wait(10) and "", None))

    def host():
        h = copy.copy(base)
        h.p = copy.copy(p)
        h.p._db = None
        return h
    return host, lambda: p.db.one("SELECT * FROM schedules WHERE name='nightly'")


def _window_tasks(p):
    return p.db.q("SELECT id, status FROM tasks WHERE origin='schedule' ORDER BY id")


def test_two_concurrent_admits_of_one_schedule_window_queue_one_run(env, monkeypatch):
    import threading
    p = make(env)
    host, row = _window_daemon(p, monkeypatch, threading.Barrier(2))
    got, s = [], row()
    threads = [threading.Thread(target=lambda: got.append(host()._schedule_llm(s, {"skip_if_idle": False})))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(got) == ["queued", "skipped: previous run still open"], got
    assert len(_window_tasks(p)) == 1


def test_a_completed_window_is_not_run_again_and_a_failed_one_is_retried_and_the_next_window_admits(env, monkeypatch):
    from ttp import schedule as sched
    p = make(env)
    host, row = _window_daemon(p, monkeypatch)
    llm = lambda force=False: host()._schedule_llm(row(), {"skip_if_idle": False}, force=force)
    assert llm() == "queued"
    [first] = _window_tasks(p)
    p.db.update_task(first["id"], status="done", result=json.dumps({"summary": "reviewed"}))
    assert llm(force=True) == "skipped: this period already ran"   # the catch-up finds the window done
    assert len(_window_tasks(p)) == 1
    p.db.update_task(first["id"], status="done", result="{}")       # no receipt: incomplete, so retried
    assert llm(force=True) == "queued"
    second = _window_tasks(p)[-1]
    p.db.update_task(second["id"], status="failed")                  # a failed run releases the window
    assert llm() == "queued"
    third = _window_tasks(p)[-1]
    p.db.update_task(third["id"], status="done", result=json.dumps({"summary": "ok"}))
    assert llm() == "skipped: this period already ran"
    start = p.db.kv(sched.WINDOW_KEY + "nightly")["start"]          # the next window admits
    p.db.set_kv(sched.WINDOW_KEY + "nightly", {"start": start - 86400, "task": third["id"]})
    assert llm() == "queued"
    assert len(_window_tasks(p)) == 4


@pytest.mark.parametrize("labels", [["filler"], ["filler", "urgent_since:1700000000"]])
@pytest.mark.parametrize("age_h, held", [(0.5, True), (2.0, False)])
def test_an_open_run_holds_its_schedule_only_for_one_period(env, age_h, held, labels):
    """A run stuck open (waiting, never closed) held its llm schedule forever; now it holds the next
    trigger for the schedule's own period only, then the trigger admits and the release is logged.
    A label added to the run later (an urgent stamp) leaves it the schedule's run."""
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    d.gates = {}
    _filler(p, skip_if_idle=False)   # every 1 h
    tid = p.db.add_task("[filler] open", "x", origin="schedule")
    p.db.x("UPDATE tasks SET labels=?, status='waiting', created=? WHERE id=?",
           (json.dumps(labels), time.time() - age_h * 3600, tid))
    d.run_schedules()
    status = p.db.one("SELECT last_status FROM schedules WHERE name='filler'")["last_status"]
    n = p.db.one(f"SELECT COUNT(*) n FROM tasks WHERE {sched.RUN_SQL}", ("filler",))["n"]
    log = (p.logs / "daemon.log").read_text() if (p.logs / "daemon.log").exists() else ""
    if held:
        assert status == "skipped: previous run still open" and n == 1, status
    else:
        assert status == "queued" and n == 2, status
        assert f"run #{tid} still open 2.0 h, past its 1.0 h hold" in log, log


def test_a_sub_day_schedule_with_at_keeps_its_slots_after_a_late_or_skipped_trigger(env):
    from ttp import schedule as sched
    la = "America/Los_Angeles"
    at = lambda *a: _utc(2026, 12, *a)   # 2026-12 is PST: 08:00 UTC is 00:00 local
    # hourly at :30: a skip at 22:51 (local) is next due at the next :30, not an hour after the skip
    assert sched.next_run(3600, "23:30", at(4, 6, 51), la) == at(4, 7, 30)
    assert sched.next_run(3600, "23:30", at(4, 7, 30), la) == at(4, 8, 30), "strictly after"
    assert sched.next_run(3600, "23:30", at(4, 12, 5), la) == at(4, 12, 30), "slots reach back before the at hour"
    # every 15 min at 00:05: :05, :20, :35, :50
    assert [sched.next_run(900, "00:05", at(4, 8, m), la) for m in (0, 5, 6, 21, 40, 59)] == [
        at(4, 8, 5), at(4, 8, 20), at(4, 8, 20), at(4, 8, 35), at(4, 8, 50), at(4, 9, 5)]
    # the slot a run is in: its start is the latest slot at or before now
    row = {"every_s": 3600, "at": "23:30", "tz": la}
    assert sched.window_start(row, at(4, 7, 45)) == at(4, 7, 30)
    assert sched.window_start(row, at(4, 7, 30)) == at(4, 7, 30)
    assert sched.window_start({"every_s": 900, "at": "00:05"}, at(4, 8, 36), la) == at(4, 8, 35)


def test_a_schedule_without_at_and_a_daily_one_are_unchanged(env):
    from ttp import schedule as sched
    la = "America/Los_Angeles"
    now = _utc(2026, 12, 4, 6, 51)
    assert sched.next_run(3600, None, now, la) == now + 3600
    assert sched.window_start({"every_s": 3600}, now) == now - now % 3600
    assert sched.next_run(86400, "09:00", now, la) == _utc(2026, 12, 4, 17, 0)
    assert sched.next_run(2 * 86400, "09:00", _utc(2026, 12, 4, 18, 0), la) == _utc(2026, 12, 6, 17, 0)
    assert sched.window_start({"every_s": 86400, "at": "09:00", "tz": la}, _utc(2026, 12, 4, 18, 0)) == _utc(2026, 12, 4, 17, 0)


def test_an_at_that_a_schedule_cannot_use_says_so_in_its_line(env):
    from ttp import schedule as sched
    la = "America/Los_Angeles"
    ok = {"at": "09:00", "every_s": 3600, "next_run": _utc(2026, 12, 4, 17, 0)}
    assert sched.at_text(ok, la) == "at 09:00 PST"
    assert sched.at_text({**ok, "every_s": 0}, la) == "at 09:00 PST (ignored: no interval)"
    assert sched.at_text({"every_s": 0}, la) == ""


def test_a_sub_day_interval_that_does_not_divide_a_day_keeps_its_gap_across_the_day_change(env):
    from ttp import schedule as sched
    every = 7 * 3600
    t, runs = _utc(2026, 12, 4, 0, 0), []
    for _ in range(6):
        t = sched.next_run(every, "00:00", t, "UTC")
        runs.append(t)
    assert [b - a for a, b in zip(runs, runs[1:])] == [every] * 5, runs
    row = {"every_s": every, "at": "00:00", "tz": "UTC"}
    now = _utc(2026, 12, 5, 2, 0)
    assert sched.window_start(row, now) == now - now % every
    line = sched.at_text({**row, "next_run": now}, "UTC")
    assert line == "at 00:00 UTC (ignored: interval does not divide a day)", line


def test_a_timed_out_command_schedules_fix_task_says_how_long_its_runs_took(env):
    """Each kept run records how long it ran. The fix task of a command schedule that timed out says how
    long its last run ran before the kill and how long its kept runs took, so a grown input shows at once,
    and asks for one timed rerun by hand with a longer limit; a failure that is no timeout keeps its text."""
    import subprocess
    from ttp import daemon as dm
    from ttp import schedrun
    p = make(env)
    run_env = {**os.environ, "TTP_PROJECT": str(p.base), "TTP_SCHEDULE": "drain"}
    schedrun.run_group("true", cwd=str(p.root), timeout=10, env=run_env)
    with pytest.raises(subprocess.TimeoutExpired):
        schedrun.run_group("cd . && sleep 30", cwd=str(p.root), timeout=1, env=run_env)
    quick, killed = schedrun.recent_runs(p.state, "drain")
    assert quick["rc"] == 0 and quick["s"] < 5 and killed["rc"] == "timed out after 1 s" and 1 <= killed["s"] < 10
    d = dm.Daemon(p.base)
    s = {"name": "drain", "kind": "command", "every_s": 600, "payload": '{"command": "cd . && sleep 30", "timeout_s": 1}',
         "last_status": "error: timed out after 1 s"}
    d._schedule_broken(s, "error: timed out after 1 s")
    spec = p.db.one("SELECT spec FROM tasks WHERE labels LIKE '%schedule_fix:drain%'")["spec"]
    assert "its last run was killed after 1 s, its limit." in spec
    assert f"Its kept runs took, oldest first: {quick['s']:g} s, {killed['s']:g} s (killed)." in spec
    assert "(`time timeout 3 sh -c 'cd . && sleep 30'`)" in spec and "how long it took or that it never ended" in spec
    d._schedule_broken({**s, "name": "other", "last_status": "error: exit 1"}, "error: exit 1")
    other = p.db.one("SELECT spec FROM tasks WHERE labels LIKE '%schedule_fix:other%'")["spec"]
    assert "Last errors: error: exit 1 | error: exit 1\n\nFind out why" in other and "timed out" not in other


def test_schedules_run_says_it_waits_for_the_daemon_before_the_wait(env, monkeypatch, capsys):
    """`ttp schedules <p> run <name>` printed nothing while the daemon had not yet taken the request."""
    from ttp import cli, schednow
    from ttp import schedule as sched
    p = make(env)
    sched.upsert(p.db, "chk", "command", "1h", payload={"command": "true"})
    seen = []
    monkeypatch.setattr(schednow, "request", lambda *a: "r1")
    monkeypatch.setattr(schednow, "wait", lambda *a, **k: seen.append(capsys.readouterr().err)
                        or {"rc": 0, "stdout": "fine", "status": "ok"})
    assert cli._schedule_run(p, "chk") == 0
    assert "asked the daemon to run chk" in seen[0], seen


def test_schedule_alert_says_a_blocked_fix_task_is_open_not_ended(env):
    """A still-failing schedule whose fix task is blocked says it is open and blocked; a finished one ended."""
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    s = {"name": "drain", "kind": "command", "every_s": 600, "enabled": 1, "payload": '{"command": "false"}',
         "last_status": "error: exit 1"}
    d._schedule_broken(s, "error: exit 1")
    tid = p.db.one("SELECT id FROM tasks WHERE labels LIKE '%schedule_fix:drain%'")["id"]
    p.db.update_task(tid, status="blocked", blocked_reason="needs a credential")
    d._schedule_broken(s, "error: exit 1")
    msg = p.db.one("SELECT text FROM alerts WHERE key='schedule:drain' AND cleared IS NULL")["text"]
    assert f"its fix task #{tid} is open and blocked" in msg and "ended" not in msg, msg
    p.db.x("UPDATE alerts SET cleared=1 WHERE key='schedule:drain'")
    p.db.update_task(tid, status="failed")
    d._schedule_broken(s, "error: exit 1")
    assert f"its fix task #{tid} ended failed" in p.db.one(
        "SELECT text FROM alerts WHERE key='schedule:drain' AND cleared IS NULL")["text"]

