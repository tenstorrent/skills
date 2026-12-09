# Cases for tests/test_tt_project_runtime.py: a daemon stalled in one tick step is restarted by its
# watchdog, and the restarted daemon never re-enters the same hang by reaping the same run again
# (see _include_cases there): helpers, fixtures and imports come from that file.
from __future__ import annotations


def _tickhang_watchdog(p, monkeypatch, pid=424242):
    """A live 'daemon' pid whose heartbeat stopped WATCHDOG_S + 100 s ago; restarts are recorded, not run."""
    from ttp import watchdog
    restarts = []
    monkeypatch.setattr(watchdog, "_is_daemon", lambda q: q == pid)
    monkeypatch.setattr(watchdog, "_alive", lambda q: q == pid)
    monkeypatch.setattr(watchdog, "save_dump", lambda p, q, now, mins, wait: p.state / "incidents" / "dump.log")
    monkeypatch.setattr(watchdog, "_restart", lambda p, q, grace: (restarts.append(q), (True, "restarted"))[1])
    (p.state / "daemon.pid").write_text(str(pid))
    hb = p.state / "heartbeat"
    hb.write_text(json.dumps({"pid": pid, "started": time.time() - 3600}))
    since = time.time() - watchdog.WATCHDOG_S - 100
    os.utime(hb, (since, since))
    return restarts, since


def test_a_daemon_stalled_in_a_named_step_is_restarted_at_twice_the_stale_threshold(env, monkeypatch):
    from ttp import daemon as dm
    from ttp import watchdog
    p = make(env)
    assert watchdog.WATCHDOG_S == 2 * dm.HEARTBEAT_STALE_S < watchdog.settings(p)["hang_s"]
    restarts, since = _tickhang_watchdog(p, monkeypatch)
    now = time.time()
    # No stall report, one from another pid, one from before the last progress, a torn file: hang_s holds.
    for stall in (None, {"pid": 7, "step": "reap_runs", "at": now}, {"pid": 424242, "step": "reap_runs",
                  "at": since - 5}, "{torn"):
        if stall is not None:
            (p.state / dm.STALL_FILE).write_text(stall if isinstance(stall, str) else json.dumps(stall))
        assert watchdog.check(p, now=now) == "stale"
        assert watchdog.check(p, now=now + watchdog.CONFIRM_S) == "stale", stall
        (p.state / "watchdog.json").unlink(missing_ok=True)
    assert not restarts
    # The daemon's own tick watch said it stalled in reap_runs after that progress: restarted now.
    (p.state / dm.STALL_FILE).write_text(json.dumps({"pid": 424242, "step": "reap_runs", "at": since + 300}))
    assert watchdog.check(p, now=now) == "stale"
    assert watchdog.check(p, now=now + watchdog.CONFIRM_S) == "restarted" and restarts == [424242]
    assert "stalled in tick step reap_runs" in (p.logs / "daemon.log").read_text()
    told = p.db.q("SELECT severity, text FROM messages WHERE ref='daemon-hang' AND kind='alert'")
    assert len(told) == 1 and told[0]["severity"] == "low" and "reap_runs" in told[0]["text"]
    assert "Box load" not in told[0]["text"]   # the stall report named none
    # A repeat within the window waits twice as long.
    assert watchdog.threshold(p, watchdog.settings(p), now, True) == 2 * watchdog.WATCHDOG_S


def test_a_stalled_tick_writes_the_stall_report_the_watchdog_reads(env):
    from ttp import daemon as dm
    from ttp import watchdog
    p = make(env)
    d = dm.Daemon(p.base)
    d.cfg = p.config()
    t = time.monotonic()
    d._tick_began, d._moved, d._step_name = t, t, "reap_runs"
    assert d.check_overrun(t + 10) is None and not (p.state / dm.STALL_FILE).exists()
    before = time.time()
    assert d.check_overrun(t + dm.TICK_STALL_S + 1)["stalled"]
    rec = json.loads((p.state / dm.STALL_FILE).read_text())
    assert rec["pid"] == os.getpid() and rec["step"] == "reap_runs" and rec["at"] >= before
    assert watchdog.stalled_step(p, os.getpid(), before - 1) == "reap_runs"
    assert watchdog.stalled_step(p, os.getpid(), rec["at"] + 1) is None   # it moved since


def _boxload_proc(root, pid, unit, start, ticks):
    d = root / str(pid)
    d.mkdir(exist_ok=True)
    (d / "stat").write_text(f"{pid} (x) S 1 1 1 0 0 0 0 0 0 0 {ticks} 0 0 0 20 0 1 0 {start} 0 0")
    (d / "cgroup").write_text(f"0::/system.slice/{unit}.service\n" if unit else "0::/user.slice\n")


def test_box_load_names_load_against_cores_and_the_top_project_by_cgroup(tmp_path):
    from ttp import boxload
    root = tmp_path / "proc"
    root.mkdir()
    (root / "loadavg").write_text("276.40 200.00 100.00 5/900 1234\n")
    (root / "stat").write_text("processes 10\n")
    (root / "meminfo").write_text("MemAvailable: 1048576 kB\n")
    hz = os.sysconf("SC_CLK_TCK")
    for pid, unit in ((10, "tt-project-busy"), (11, "tt-project-quiet"), (12, None)):
        _boxload_proc(root, pid, unit, 5, 0)

    def sleep(_):   # over the window: busy used 8 cores, quiet 1, the rest 3
        for pid, unit, cores in ((10, "tt-project-busy", 8), (11, "tt-project-quiet", 1), (12, None, 3)):
            _boxload_proc(root, pid, unit, 5, int(cores * 0.5 * hz))
    text = boxload.box_load_text(tmp_path, proc=root, cores=96, window=0.5, sleep=sleep)
    assert text.startswith("box load 276.4 on 96 cores (2.9x); most CPU: tt-project-busy 8 cores, "), text
    assert "processes outside tt-project 3 cores" in text and "quiet" not in text
    (root / "loadavg").unlink()
    assert boxload.box_load_text(tmp_path, proc=root, cores=96, sleep=lambda _: None) == ""


def test_the_tick_overrun_alert_names_box_load_and_where_the_tick_time_went(env, monkeypatch):
    from ttp import boxload
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    d.cfg = p.config()
    monkeypatch.setattr(boxload, "box_load_text", lambda base: "box load 276 on 96 cores (2.9x); most CPU: tt-project-x 80 cores")
    t = time.monotonic()
    d._tick_began, d._moved, d._step_name = t - dm.TICK_OVERRUN_S - 5, t, "route_machines"
    d._tick_steps = [("tend_pushes", 245.0), ("quick", 2.0), ("dispatch", 245.4), ("maybe_coordinate", 264.0)]
    assert d.check_overrun(t)["load"].startswith("box load 276 on 96 cores")
    d._tick_ended()
    [alert] = p.db.q("SELECT text FROM messages WHERE ref='tick-overrun' AND kind='alert'")
    assert "Box load 276 on 96 cores (2.9x); most CPU: tt-project-x 80 cores." in alert["text"], alert["text"]
    assert "Time went to: maybe_coordinate 264 s, dispatch 245 s, tend_pushes 245 s." in alert["text"]
    assert "quick" not in alert["text"]
    assert "It was in" not in alert["text"], "no tick thread was running"


def test_the_tick_overrun_alert_names_the_functions_the_tick_is_in(env):
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    d.cfg = p.config()
    release, idents = threading.Event(), []

    def tick():   # a tick stuck in a step: the step is outside the package, _run_step is inside
        idents.append(threading.get_ident())
        d._run_step(lambda: release.wait(30), "reap_runs")
    th = threading.Thread(target=tick)
    th.start()
    try:
        while not d._step_name:
            time.sleep(0.01)
        t = time.monotonic()
        d._tick_ident, d._tick_began, d._moved = idents[0], t - dm.TICK_OVERRUN_S - 5, t
        where = d.check_overrun(t)["where"]
        assert re.match(r"daemon\.py:\d+ in (?:_profiled < daemon\.py:\d+ in )?_run_step", where), where
        d._tick_ended()
        [alert] = p.db.q("SELECT text FROM messages WHERE ref='tick-overrun' AND kind='alert'")
        assert " It was in daemon.py:" in alert["text"] and "in _run_step" in alert["text"], alert["text"]
        assert dm._running_at(0) == ""
    finally:
        release.set()
        th.join(10)


def _subpackage_fn(name, body):
    """Function `name` compiled as if it sat in ttp/providers/, the runtime's subpackage."""
    import ttp.providers
    ns = {"time": time}
    exec(compile(f"def {name}(arg):\n    {body}\n", os.path.join(os.path.dirname(ttp.providers.__file__),
                                                               "stall_case.py"), "exec"), ns)
    return ns[name]


def test_a_tick_stuck_in_a_subpackage_names_its_frame_running_and_stopped(env, monkeypatch):
    """Frames in the runtime's subpackages (providers/) count as the runtime's: both where a running tick
    is and where a stopped step was name them, innermost first, by their path under the package."""
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    d.cfg = p.config()
    release, idents = threading.Event(), []
    wait_in_provider = _subpackage_fn("wait_in_provider", "arg.wait(30)")

    def tick():
        idents.append(threading.get_ident())
        d._run_step(lambda: wait_in_provider(release), "reap_runs")
    th = threading.Thread(target=tick)
    th.start()
    try:
        while not d._step_name:
            time.sleep(0.01)
        t = time.monotonic()
        d._tick_ident, d._tick_began, d._moved = idents[0], t - dm.TICK_OVERRUN_S - 5, t
        where = d.check_overrun(t)["where"]
        assert re.match(r"providers/stall_case\.py:2 in wait_in_provider < daemon\.py:\d+ in (?:_profiled < daemon\.py:\d+ in )?_run_step", where), where
    finally:
        release.set()
        th.join(10)
    monkeypatch.setattr(dm, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dm, "STEP_HARD_SLACK_S", 0.05)
    sleep_in_provider = _subpackage_fn("sleep_in_provider", "time.sleep(arg)")
    d2 = dm.Daemon(p.base)
    d2._run_step(lambda: sleep_in_provider(30), "slow_provider")
    held = next(iter(d2._step_stuck["slow_provider"]))
    assert held.startswith("code at providers/stall_case.py:2 in sleep_in_provider"), held


class _CutOff(BaseException):
    """What killing the daemon mid-step looks like to the code under it: nothing below catches it."""


def _coordinator_run(p, tmp_path, actions):
    run_dir = tmp_path / "coord-run"
    run_dir.mkdir()
    (run_dir / "output.jsonl").write_text(json.dumps({"actions": actions, "_cost": 0.25}))
    (run_dir / "exit.json").write_text(json.dumps({"rc": 0, "ended": time.time()}))
    return p.db.x("INSERT INTO runs(role,provider,started,status,dir,boot_id,note) VALUES(?,?,?,?,?,?,?)",
                  ("coordinator", "fake", time.time(), "running", str(run_dir), "x", "{}"))


def test_a_reap_cut_off_in_a_slow_step_is_retried_once_lean_and_applied_once(env, tmp_path, monkeypatch):
    from ttp import coordinator as coord
    from ttp import daemon as dm
    p = make(env)
    rid = _coordinator_run(p, tmp_path, [{"type": "task_add", "title": "label the numbers", "spec": "s",
                                          "kind": "work", "tier": "light"}])
    real, seen = coord.apply, []

    def apply(*a, **kw):
        seen.append(kw.get("lean"))
        if not kw.get("lean"):
            raise _CutOff()   # the slow optional step: the watchdog kills the daemon in it
        return real(*a, **kw)
    monkeypatch.setattr(coord, "apply", apply)
    with pytest.raises(_CutOff):
        dm.Daemon(p.base).reap_runs()
    run = p.db.one("SELECT status, cost_usd FROM runs WHERE id=?", (rid,))
    assert run["status"] == "running" and not run["cost_usd"], "a cut-off reap committed part of the run's end"
    assert p.db.kv(dm.REAP_KEY)[str(rid)]["lean"] is False
    # The restarted daemon reaps it once more, lean: the turn is applied once and booked once.
    dm.Daemon(p.base).reap_runs()
    assert seen == [False, True]
    run = p.db.one("SELECT status, cost_usd FROM runs WHERE id=?", (rid,))
    assert run["status"] == "ok" and run["cost_usd"] == 0.25
    assert len(p.db.q("SELECT id FROM tasks WHERE title='label the numbers'")) == 1
    assert not p.db.kv(dm.REAP_KEY)
    assert p.db.one("SELECT id FROM messages WHERE ref=?", (f"reap-lean:{rid}",))
    assert "never finished" in (p.logs / "daemon.log").read_text()


def test_a_lean_reap_of_a_coordinator_without_tool_hooks_still_runs_the_whole_wake_guard(env, tmp_path):
    """An earlier daemon cut off before the wake guard: the lean retry still puts back a charter the
    wake changed outside ttp's writers and records it; only the coordwrites report is skipped."""
    from ttp import coordtools
    from ttp import daemon as dm
    p = make(env)
    rid = _coordinator_run(p, tmp_path, [])
    before = p.charter_path.read_text()
    coordtools.wake_snapshot(tmp_path / "coord-run", coordtools.protected_paths(p))
    p.charter_path.write_text(before + "\n- loosened\n")
    p.db.set_kv(dm.REAP_KEY, {str(rid): {"pid": 1, "started": 0, "lean": False, "at": time.time()}})
    dm.Daemon(p.base).reap_runs()
    assert p.db.one("SELECT id FROM messages WHERE ref=?", (f"reap-lean:{rid}",)), "reaped lean"
    assert p.charter_path.read_text() == before
    assert p.db.q("SELECT id FROM events WHERE kind='coord_protected_write'")


def test_a_lean_reap_cut_off_too_quarantines_the_run_instead_of_looping(env, tmp_path, monkeypatch):
    from ttp import coordinator as coord
    from ttp import daemon as dm
    p = make(env)
    rid = _coordinator_run(p, tmp_path, [{"type": "memory_add", "text": "x", "memory_kind": "preference"}])
    calls = []
    monkeypatch.setattr(coord, "apply", lambda *a, **kw: (calls.append(kw.get("lean")), (_ for _ in ()).throw(_CutOff()))[1])
    for _ in range(2):
        with pytest.raises(_CutOff):
            dm.Daemon(p.base).reap_runs()
    assert calls == [False, True]
    dm.Daemon(p.base).reap_runs()   # the third daemon never enters the step again
    assert calls == [False, True]
    run = p.db.one("SELECT status FROM runs WHERE id=?", (rid,))
    assert run["status"] == "failed" and not p.db.kv(dm.REAP_KEY)
    assert p.db.one("SELECT id FROM messages WHERE ref=?", (f"reap-quarantine:{rid}",))
    assert "quarantined" in (p.logs / "daemon.log").read_text()


def test_a_lean_reap_that_raises_is_quarantined_at_once_and_a_full_one_keeps_its_three_tries(env, tmp_path, monkeypatch):
    from ttp import coordinator as coord
    from ttp import daemon as dm
    p = make(env)
    rid = _coordinator_run(p, tmp_path, [{"type": "memory_add", "text": "x", "memory_kind": "preference"}])
    calls, cut = [], [True]

    def apply(*a, **kw):
        calls.append(kw.get("lean"))
        if cut:   # only the first reap is cut off
            cut.clear()
            raise _CutOff()
        raise RuntimeError("bad action")
    monkeypatch.setattr(coord, "apply", apply)
    with pytest.raises(_CutOff):
        dm.Daemon(p.base).reap_runs()
    d = dm.Daemon(p.base)
    d.reap_runs()
    assert calls == [False, True]
    assert p.db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "failed"
    assert p.db.one("SELECT id FROM messages WHERE ref=?", (f"reap-quarantine:{rid}",))
    # A full reap that raises (no cut-off before it) is no hang: it keeps the old three tries.
    rid2 = p.db.x("INSERT INTO runs(role,provider,started,status,dir,boot_id,note) VALUES(?,?,?,?,?,?,?)",
                  ("coordinator", "fake", time.time(), "running", p.db.one("SELECT dir FROM runs WHERE id=?",
                                                                           (rid,))["dir"], "x", "{}"))
    calls.clear()
    d.reap_runs()
    d.reap_runs()
    assert calls == [False, False] and p.db.one("SELECT status FROM runs WHERE id=?", (rid2,))["status"] == "running"
    assert not p.db.kv(dm.REAP_KEY)
    d.reap_runs()
    assert p.db.one("SELECT status FROM runs WHERE id=?", (rid2,))["status"] == "failed"


def test_a_lean_apply_skips_the_restriction_checks_and_notes_it(env):
    """The same narrowing that queues a restriction_tools task applied lean: the charter changes the
    same, no tool scan runs, and the next digest's notes say the checks were skipped."""
    from ttp import coordinator as coord
    p, tasks = _soak_guard(env)
    mids, src = _turn_said(p, "the soak test may run on a shared rack at night")
    act = {"type": "charter_update", "section": "Restrictions", "quote": _GUARD_SOAK + " (user msg #7)",
           "text": "Run the soak test on a shared rack only at night.", "source": src}
    assert coord.apply(p, [act], turn=1, user_turn=True, messages=mids, lean=True) == []
    assert "only at night" in p.charter_path.read_text()
    assert tasks() == [] and not p.db.q("SELECT id FROM events WHERE kind='restriction_tools'")
    assert any("restriction checks skipped" in n for n in p.db.kv(coord.NOTES_KEY, []))


def test_reap_runs_stops_at_its_step_budget_and_the_rest_are_reaped_once_on_later_ticks(env, tmp_path, monkeypatch):
    """Several runs ending together, each end slow, once held reap_runs (and every worker start) for 9 min:
    past STEP_BUDGET_S it stops, the rest stay running on record with their exit.json on disk, and later
    ticks, or a restarted daemon, reap each of them exactly once."""
    from ttp import daemon as dm
    p = make(env)
    rids = []
    for n in range(4):
        run_dir = tmp_path / f"coord-run-{n}"
        run_dir.mkdir()
        (run_dir / "output.jsonl").write_text(json.dumps({"actions": [
            {"type": "task_add", "title": f"slow end {n}", "spec": "s", "kind": "work", "tier": "light"}],
            "_cost": 0.1}))
        (run_dir / "exit.json").write_text(json.dumps({"rc": 0, "ended": time.time()}))
        rids.append(p.db.x("INSERT INTO runs(role,provider,started,status,dir,boot_id,note) VALUES(?,?,?,?,?,?,?)",
                           ("coordinator", "fake", time.time(), "running", str(run_dir), "x", "{}")))
    real, ends = dm.Daemon.finish_run, []

    def slow_finish(self, r, exit_info):
        time.sleep(0.3)   # one run's end work on a loaded host
        ends.append(r["id"])
        return real(self, r, exit_info)
    monkeypatch.setattr(dm.Daemon, "finish_run", slow_finish)
    monkeypatch.setattr(dm, "STEP_BUDGET_S", 0.2)

    def running():
        return [r["id"] for r in p.db.q("SELECT id FROM runs WHERE status='running' ORDER BY id")]
    d = dm.Daemon(p.base)
    t0 = time.monotonic()
    d._run_step(d.reap_runs)
    assert time.monotonic() - t0 < 0.9, "the step ran past its budget by more than one run's end"
    assert ends == rids[:1] and running() == rids[1:]
    d._run_step(d.reap_runs)
    assert ends == rids[:2] and running() == rids[2:], "the next tick resumes after the last one reaped"
    d = dm.Daemon(p.base)   # a restart in between loses none of the deferred ends
    for _ in range(3):
        d._run_step(d.reap_runs)
    assert ends == rids and not running()
    assert all(p.db.one("SELECT status FROM runs WHERE id=?", (i,))["status"] == "ok" for i in rids)
    for n in range(4):
        assert len(p.db.q("SELECT id FROM tasks WHERE title=?", (f"slow end {n}",))) == 1, "applied once"


def test_a_finish_warm_up_with_hung_git_ends_at_its_budget_and_the_run_is_still_reaped(env, monkeypatch):
    """A failed review's area once read git for minutes in _prefetch_git, inside reap_runs: all its git
    together now ends within gitmemo.PREFETCH_GIT_S, every spawn has a timeout, and the hand-off is
    still judged and recorded."""
    import subprocess
    from ttp import daemon as dm
    from ttp import gitmemo, reviewcap
    p = make(env)
    tid = p.db.add_task("review the change", "spec", kind="review", tier="standard", origin="coordinator")
    real_spawn, spawned = gitmemo._spawn, []

    def hung_spawn(argv, t, kw):
        if not any("hung-ref" in str(a) for a in argv):
            return real_spawn(argv, t, kw)
        spawned.append(t)
        assert t is not None, "a git spawn with no timeout"
        time.sleep(min(t, 0.2))
        raise subprocess.TimeoutExpired(argv, t)

    def slow_area(p_, cfg, review, now=None):   # one git read per failed review in its window, each hung
        for n in range(50):   # each a different read: the memo keeps a timed-out answer
            try:
                gitmemo.run(["git", "-C", str(p_.root), "rev-parse", f"hung-ref-{n}"], capture_output=True, read=True)
            except subprocess.TimeoutExpired:
                pass
        return None
    monkeypatch.setattr(gitmemo, "_spawn", hung_spawn)
    monkeypatch.setattr(reviewcap, "area", slow_area)
    monkeypatch.setattr(gitmemo, "PREFETCH_GIT_S", 0.5, raising=False)
    d = dm.Daemon(p.base)
    t0 = time.monotonic()
    d._run_step(lambda: d._prefetch_git(p.db.task(tid), {"status": "failed", "summary": "changes needed"}),
                "reap_runs")
    assert time.monotonic() - t0 < 3, "the warm-up ran past its budget"
    assert len(spawned) <= 5 and max(spawned) <= 0.5 + 0.01, spawned   # past the deadline: no new spawn
    assert "reading git before finishing stopped at its" in (p.logs / "daemon.log").read_text()
    assert tid in d._git_memo, "the finish still gets its warm-up's memo"


def test_finish_rounds_learning_hung_git_end_at_their_wall_and_the_last_round_still_applies(env, monkeypatch):
    """Each miss a finish round learned outside the lock once had TICK_GIT_S of its own, past the
    rounds' FINISH_WALL_S: one run's end could hold reap_runs for minutes. The reads it learns now end
    by the wall, every spawn has a timeout, and the final round (which never aborts) still applies."""
    import subprocess
    from ttp import daemon as dm
    from ttp import gitmemo
    p = make(env)
    tid = p.db.add_task("finish behind slow git", "spec", kind="code", tier="standard", origin="coordinator")
    real_spawn, spawned = gitmemo._spawn, []

    def hung_spawn(argv, t, kw):
        if not any("hung-ref" in str(a) for a in argv):
            return real_spawn(argv, t, kw)
        spawned.append(t)
        assert t is not None, "a git spawn with no timeout"
        time.sleep(min(t, 2.0))
        raise subprocess.TimeoutExpired(argv, t)
    monkeypatch.setattr(gitmemo, "_spawn", hung_spawn)
    monkeypatch.setattr(gitmemo, "FINISH_WALL_S", 0.5)
    d = dm.Daemon(p.base)
    t0, finals = time.monotonic(), []
    for n, rnd in enumerate(d._finish_rounds(tid)):
        with rnd:
            if not rnd.final:   # every abortable round misses a read, as a cold memo under load does
                raise gitmemo.GitMiss(["git", "-C", str(p.root), "rev-parse", f"hung-ref-{n}"], {"capture_output": True},
                                      None, True, "test miss", True)
            finals.append(n)
            d.p.db.conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    assert time.monotonic() - t0 < 1.5, "the finish ran past its wall"
    assert spawned and max(spawned) <= 0.5 + 0.01, spawned
    assert len(finals) == 1 and d.p.db.task(tid)["status"] == "done", "the last round did not apply"


def _titles(p, *titles):
    return [len(p.db.q("SELECT id FROM tasks WHERE title=?", (t,))) for t in titles]


def _adds(*titles):
    return [{"type": "task_add", "title": t, "spec": "s", "kind": "work", "tier": "light"} for t in titles]


def test_a_coordinator_reap_past_the_step_budget_is_never_cut_off_and_applies_every_action_once(env, tmp_path,
                                                                                               monkeypatch):
    from ttp import coordinator as coord
    from ttp import daemon as dm
    p = make(env)
    rid = _coordinator_run(p, tmp_path, _adds("first", "second", "third"))
    monkeypatch.setattr(dm, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dm, "STEP_HARD_SLACK_S", 0.05)
    real, slow = coord.apply, []

    def apply(*a, **kw):
        inner = kw["on_action"]

        def on(i):
            inner(i)
            if i is not None:
                slow.append(i)
                time.sleep(0.2)   # each action alone runs past the budget and its slack
        return real(*a, **{**kw, "on_action": on})
    monkeypatch.setattr(coord, "apply", apply)
    d = dm.Daemon(p.base)
    d._run_step(d.reap_runs)
    assert p.db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "ok"
    assert slow == [0, 1, 2] and _titles(p, "first", "second", "third") == [1, 1, 1]
    assert json.loads((tmp_path / "coord-run" / dm.COORD_JOURNAL).read_text())["on"] is None
    d._run_step(d.reap_runs)   # nothing is applied twice
    assert _titles(p, "first", "second", "third") == [1, 1, 1]


def test_a_coordinator_reap_cut_off_twice_on_one_action_skips_only_it_and_is_never_quarantined(env, tmp_path,
                                                                                              monkeypatch):
    from ttp import coordinator as coord
    from ttp import daemon as dm
    p = make(env)
    rid = _coordinator_run(p, tmp_path, _adds("before", "hangs", "after"))
    real, seen = coord.apply, []

    def apply(*a, **kw):
        inner = kw["on_action"]

        def on(i):
            inner(i)
            seen.append(i)
            if i == 1:
                raise _CutOff()   # the daemon is killed while applying action 1
        return real(*a, **{**kw, "on_action": on})
    monkeypatch.setattr(coord, "apply", apply)
    for _ in range(2):
        with pytest.raises(_CutOff):
            dm.Daemon(p.base).reap_runs()
        assert p.db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "running"
        assert _titles(p, "before", "hangs", "after") == [0, 0, 0], "a cut-off reap committed part of the turn"
    dm.Daemon(p.base).reap_runs()   # a lean retry cut off too: retried, not quarantined
    assert p.db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "ok"
    assert _titles(p, "before", "hangs", "after") == [1, 0, 1] and seen == [0, 1, 0, 1, 0, 2, None]
    assert not p.db.one("SELECT id FROM messages WHERE ref=?", (f"reap-quarantine:{rid}",))
    assert json.loads((tmp_path / "coord-run" / dm.COORD_JOURNAL).read_text())["cuts"] == {"1": 2}
    assert any("cut off twice" in x for x in p.db.kv(coord.REJECTED_KEY, [])), "refused back to the coordinator"


def test_a_coordinator_run_that_answered_is_never_runaway_waste_when_its_reap_fails(env, tmp_path, monkeypatch):
    from ttp import budget as bud
    from ttp import coordinator as coord
    from ttp import daemon as dm
    p = make(env)
    rid = _coordinator_run(p, tmp_path, _adds("x"))
    p.db.x("UPDATE runs SET cost_usd=10.69 WHERE id=?", (rid,))
    monkeypatch.setattr(coord, "apply", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("bad state")))
    d = dm.Daemon(p.base)
    for _ in range(3):
        d.reap_runs()
    run = p.db.one("SELECT * FROM runs WHERE id=?", (rid,))
    assert run["status"] == "failed" and not bud.wasted(run)
    [ev] = p.db.q("SELECT * FROM events WHERE kind='coordinator_reap_failed'")
    assert ev["status"] == "handled" and str(rid) in ev["text"]
    # One that did not answer (rc 1) still counts.
    (tmp_path / "coord-run" / "exit.json").write_text(json.dumps({"rc": 1, "ended": time.time()}))
    rid2 = p.db.x("INSERT INTO runs(role,provider,started,status,dir,boot_id,note,cost_usd) VALUES(?,?,?,?,?,?,?,?)",
                  ("coordinator", "fake", time.time(), "running", str(tmp_path / "coord-run"), "x", "{}", 3.0))
    d._abandon_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid2,)))
    assert bud.wasted(p.db.one("SELECT * FROM runs WHERE id=?", (rid2,)))
    assert len(p.db.q("SELECT id FROM events WHERE kind='coordinator_reap_failed'")) == 1


def test_watchdog_step_budget_s_is_a_known_config_key():
    from ttp import project
    assert project.unknown_key_hint("watchdog.step_budget_s") is None
    assert project.unknown_key_hint("watchdog.step_budget") is not None


def test_a_step_stopped_on_the_same_item_three_times_in_a_row_raises_one_stuck_event(env, monkeypatch):
    p = make(env)
    from ttp import daemon as dmod
    d = dmod.Daemon(p.base)
    monkeypatch.setattr(dmod, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_HARD_SLACK_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_LONG_PASS_AFTER", 99)   # the long pass has its own test

    def on(item):
        def step():
            d._step_over(item, 7)
            time.sleep(30)
        return step

    def stuck():
        return p.db.q("SELECT * FROM events WHERE kind='tick_step_stuck'")
    for item in ("run 1's end", "run 1's end", "run 2's end", "run 2's end"):
        d._run_step(on(item), "rows")
    assert not stuck(), "two in a row, then another item: not stuck"
    d._run_step(on("run 2's end"), "rows")
    [ev] = stuck()
    assert "run 2's end" in ev["text"] and "rows" in ev["text"] and ev["status"] == "handled" and ev["task"] == 7
    d._run_step(on("run 2's end"), "rows")
    assert len(stuck()) == 1, "raised once per run of stops"
    d._run_step(lambda: None, "rows")   # a step that finishes resets it
    for _ in range(3):
        d._run_step(on("run 2's end"), "rows")
    assert len(stuck()) == 2


def test_an_item_stopped_at_the_step_budget_twice_in_a_row_gets_one_long_pass(env, monkeypatch):
    """Run 247: reaping one run's end took longer than the step budget, so the step was stopped on it and
    started over every tick for 40 minutes. The second stop in a row on one item buys one long pass."""
    p = make(env)
    from ttp import daemon as dmod
    d = dmod.Daemon(p.base)
    monkeypatch.setattr(dmod, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_HARD_SLACK_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_LONG_PASS_S", 3.0)
    done = []

    def slow(item, secs=0.6):
        def step():
            d._step_over(item, 7)
            time.sleep(secs)
            done.append(item)
        return step
    d._run_step(slow("run 1's end"), "reap")
    d._run_step(slow("run 1's end"), "reap")
    assert not done and d._step_stuck["reap"] == {"run 1's end": 2}
    d._run_step(slow("run 1's end"), "reap")
    assert done == ["run 1's end"], "the long pass let the item finish"
    assert "reap" not in d._step_stuck and "reap" not in d._step_long and d._step_allow is None
    # One long pass per run of stops: an item that outlasts it too is stopped again at the plain budget.
    for _ in range(3):
        d._run_step(slow("run 2's end", 30), "reap")
    t = time.monotonic()
    d._run_step(slow("run 2's end", 30), "reap")
    assert time.monotonic() - t < 1.5 and d._step_stuck["reap"] == {"run 2's end": 4}
    # The configured budget applies when it is longer than the long pass.
    p.set_config("watchdog.step_budget_s", 3600)
    d.cfg = p.config()
    d._step_stuck["reap"], d._step_long = {"run 3's end": 2}, {}
    assert d._step_allowance("reap") == 3600


def test_two_items_that_alternate_at_the_step_budget_get_the_long_pass_and_both_finish(env, monkeypatch):
    """The resume cursor moves past the stopped item, so two slow items stop in turn (1, 2, 1, ...): their
    stops count per item, not in a row, and both finish in the long pass."""
    p = make(env)
    from ttp import daemon as dmod
    d = dmod.Daemon(p.base)
    monkeypatch.setattr(dmod, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_HARD_SLACK_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_LONG_PASS_S", 3.0)
    done = []

    def step():
        for r in d._resume_order("reap", [{"id": 1}, {"id": 2}]):
            d._step_over(f"run {r['id']}'s end", 7)
            time.sleep(0.6)
            done.append(r["id"])
    for _ in range(3):
        d._run_step(step, "reap")
    assert not done and d._step_stuck["reap"] == {"run 1's end": 2, "run 2's end": 1}
    d._run_step(step, "reap")
    assert sorted(done) == [1, 2], "the long pass let both ends finish"
    assert "reap" not in d._step_stuck and "reap" not in d._step_long


def test_a_step_that_stops_politely_at_its_budget_keeps_its_per_item_stops(env):
    p = make(env)
    from ttp import daemon as dmod
    d = dmod.Daemon(p.base)
    d._step_stuck["reap"] = {"run 1's end": 1}
    d._run_step(lambda: d._step_cursor.__setitem__("reap", 5), "reap")
    assert d._step_stuck["reap"] == {"run 1's end": 1}, "not finished: the cursor says where it resumes"
    d._step_cursor.pop("reap")
    d._run_step(lambda: None, "reap")
    assert "reap" not in d._step_stuck


def test_a_coordinator_turn_whose_run_dir_is_missing_writes_no_apply_journal(env, tmp_path, monkeypatch):
    from ttp import daemon as dm
    from types import SimpleNamespace
    p = make(env)
    monkeypatch.chdir(tmp_path)
    turn = SimpleNamespace(structured={"actions": _adds("only"), "summary": ""}, error="", final_text="")
    dm.Daemon(p.base)._finish_coordinator({"dir": "gone"}, turn, "ok", {})
    assert _titles(p, "only") == [1]
    assert not (tmp_path / "gone").exists(), "the reap created a run dir to journal into"


def test_a_finish_round_rolled_back_by_a_git_miss_is_never_counted_as_a_cut_off_action(env, tmp_path, monkeypatch):
    from ttp import coordinator as coord
    from ttp import daemon as dm
    from ttp import gitmemo
    p = make(env)
    rid = _coordinator_run(p, tmp_path, _adds("before", "misses", "after"))
    real, misses = coord.apply, []

    def apply(*a, **kw):
        inner = kw["on_action"]

        def on(i):
            inner(i)
            if i == 1 and len(misses) < 2:   # a cold git cache in action 1, twice in one live reap
                misses.append(i)
                raise gitmemo.GitMiss(["git", "-C", str(p.base), "rev-parse", "HEAD"], {"capture_output": True},
                                      None, True, "miss", True)
        return real(*a, **{**kw, "on_action": on})
    monkeypatch.setattr(coord, "apply", apply)
    dm.Daemon(p.base).reap_runs()
    assert misses == [1, 1]
    assert p.db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "ok"
    assert _titles(p, "before", "misses", "after") == [1, 1, 1], "a rolled-back round lost an action"
    assert not any("cut off twice" in x for x in p.db.kv(coord.REJECTED_KEY, []))
    assert not json.loads((tmp_path / "coord-run" / dm.COORD_JOURNAL).read_text()).get("cuts")


def test_a_step_stopped_at_its_budget_naming_no_item_names_the_code_line_it_was_on(env, monkeypatch):
    """The case behind it: run_schedules hit its budget every tick in pure Python and the slow event said
    only 'it names no item it works on'. A stop with no item and no child command names the innermost
    line of the runtime it was stopped on, in the slow event and the stuck record."""
    p = make(env)
    from ttp import daemon as dmod, deslop, slop
    d = dmod.Daemon(p.base)
    monkeypatch.setattr(dmod, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_HARD_SLACK_S", 0.05)
    monkeypatch.setattr(slop, "scan_files", lambda *a, **k: time.sleep(30))
    d._run_step(lambda: deslop.plan(p, {"deslop": {"enabled": True}}), "slow_plan")
    [ev] = p.db.q("SELECT * FROM events WHERE kind='tick_step_slow'")
    assert "stopped at its budget in code at deslop.py:" in ev["text"] and "in plan" in ev["text"], ev["text"]
    assert next(iter(d._step_stuck["slow_plan"])).startswith("code at deslop.py:")


def test_a_step_stopped_at_its_budget_names_the_callers_of_the_line_it_was_on(env, monkeypatch):
    """The innermost line alone did not say which caller kept reaching it: the stop names the runtime's
    frames innermost first, up to STOP_FRAMES, out to the step itself."""
    p = make(env)
    from ttp import daemon as dmod, deslop, slop
    d = dmod.Daemon(p.base)
    monkeypatch.setattr(dmod, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_HARD_SLACK_S", 0.05)
    monkeypatch.setattr(slop, "scan_files", lambda *a, **k: time.sleep(30))
    d._run_step(lambda: deslop.plan(p, {"deslop": {"enabled": True}}), "slow_plan")
    [ev] = p.db.q("SELECT * FROM events WHERE kind='tick_step_slow'")
    held = ev["text"].split("stopped at its budget in ", 1)[1]
    assert held.startswith("code at deslop.py:") and " < daemon.py:" in held and "in _run_step" in held, held
    assert held.index("in plan") < held.index("in _run_step")


def test_a_step_stopped_inside_a_db_query_names_its_sql_and_never_its_arguments(env, monkeypatch):
    """A stop inside DB.q/one/x named only db.py: it names the query's SQL text, cut to STOP_SQL_CHARS,
    and never the values bound to it. Stops on the same line through other SQL or callers still count as
    the same item for the stuck record (its innermost frame)."""
    p = make(env)
    from ttp import daemon as dmod
    d = dmod.Daemon(p.base)
    monkeypatch.setattr(dmod, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_HARD_SLACK_S", 0.05)

    class Slow:
        def execute(self, sql, args):
            time.sleep(30)

    def step(sql=("SELECT id FROM tasks\n   WHERE title=? AND spec LIKE ?" + " " * 400 + "-- tail")):
        real, p.db.conn = p.db.conn, Slow()
        try:
            p.db.q(sql, ("arg-value-1", "arg-2"))
        finally:
            p.db.conn = real
    d._run_step(step, "slow_query")
    [ev] = p.db.q("SELECT * FROM events WHERE kind='tick_step_slow'")
    held = ev["text"].split("stopped at its budget in ", 1)[1]
    assert held.startswith("code at db.py:") and "in q <" in held, held
    assert "SQL: SELECT id FROM tasks WHERE title=? AND spec LIKE ?" in held, held
    assert "arg-value-1" not in ev["text"] and "arg-2" not in ev["text"]
    assert len(held.split("SQL: ", 1)[1].split(" -- tail")[0]) <= dmod.STOP_SQL_CHARS
    d._run_step(lambda: step("SELECT title FROM tasks WHERE id=?"), "slow_query")
    assert d._step_stuck["slow_query"] == {held.split(" < ")[0]: 2}, d._step_stuck


def test_a_step_stop_python_swallowed_in_a_weakref_callback_fires_again_outside_it():
    """The case behind it: under load the stop landed in a garbage-collector weakref callback, which
    swallows exceptions, and the step ran on for 30 s past its budget."""
    import weakref
    from ttp import stepclock

    class Obj:
        pass
    hook, stopped = sys.unraisablehook, []
    stepclock.begin("gc_step", 600, 600)
    stepclock._arm(600)   # begin() arms only on the main thread; a worker thread's test arms the same way
    try:
        o = Obj()
        r = weakref.ref(o, lambda _: stepclock._on_alarm(signal.SIGALRM, None))   # the stop, in the callback
        del o
        time.sleep(30)
    except stepclock.StepBudgetSpent:
        stopped.append(r)
    finally:
        stepclock.end()
    assert stopped and sys.unraisablehook is hook


def test_a_cut_landing_while_a_step_begins_still_stops_it_within_the_grace(monkeypatch):
    """A cut from another thread between begin() setting the step and arming its timer: the timer still ends
    at the cut's grace, never at the step's whole budget."""
    import threading
    from ttp import stepclock
    timers, arm, cut, racer = [], stepclock._arm, [], []
    monkeypatch.setattr(signal, "setitimer", lambda which, t, *a: timers.append(t))
    monkeypatch.setattr(signal, "getitimer", lambda which: (0.0, 0.0))

    def racing_arm(t):
        th = threading.Thread(target=lambda: cut.append(stepclock.cut_step("racy", 3)))
        racer.append(th)
        th.start()
        th.join(0.2)   # a cut free to run lands here, before the arm
        arm(t)
    monkeypatch.setattr(stepclock, "_arm", racing_arm)
    stepclock.begin("racy", 600, 600)
    try:
        racer[0].join(5)
        assert cut == [True] and timers[-1] <= 3, timers
    finally:
        stepclock.end()


def test_a_step_stopped_at_its_budget_naming_no_item_never_charges_its_whole_time_to_that_line(env, monkeypatch):
    """A step stopped at its budget that named no item has no start time for the line the stop landed on:
    the slow event and the incident name that line as where the stop landed, with no time, never the
    step's whole time."""
    p = make(env)
    from ttp import daemon as dmod, deslop, slop
    d = dmod.Daemon(p.base)
    monkeypatch.setattr(dmod, "STEP_BUDGET_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_HARD_SLACK_S", 0.05)
    monkeypatch.setattr(dmod, "STEP_INCIDENT_N", 1)
    monkeypatch.setattr(slop, "scan_files", lambda *a, **k: time.sleep(30))
    d._run_step(lambda: deslop.plan(p, {"deslop": {"enabled": True}}), "slow_plan")
    [ev] = p.db.q("SELECT * FROM events WHERE kind='tick_step_slow'")
    assert "held longest" not in ev["text"], ev["text"]
    assert "it names no item it works on; stopped at its budget in code at deslop.py:" in ev["text"], ev["text"]
    [inc] = p.db.q("SELECT * FROM events WHERE kind='tick_step_incident'")
    slowest = inc["text"].split("slowest call: ", 1)[1]
    assert slowest.startswith("it names no item it works on; last stopped at its budget in code at deslop.py:"), slowest
    assert " s)" not in slowest.split(". It resumes")[0], slowest


def test_db_kv_many_reads_present_keys_in_one_query_leaving_missing_ones_out_and_quarantining_corrupt_ones(env):
    p = make(env)
    p.db.set_kv("a", {"v": 1})
    p.db.set_kv("b", [2])
    p.db.x("INSERT OR REPLACE INTO kv(key,value,ts) VALUES('bad','{not json',?)", (time.time(),))
    got = p.db.kv_many(("a", "b", "bad", "missing"))
    assert got == {"a": {"v": 1}, "b": [2]}, got
    assert p.db.one("SELECT 1 FROM kv WHERE key='bad'") is None
    assert p.db.one("SELECT 1 FROM kv WHERE key LIKE 'corrupt:bad:%'")
    assert p.db.kv_many(()) == {}


def test_a_restart_alert_never_names_box_load_from_a_stored_stall_record(env, monkeypatch):
    from ttp import daemon as dm
    from ttp import watchdog
    p = make(env)
    _, since = _tickhang_watchdog(p, monkeypatch)
    (p.state / dm.STALL_FILE).write_text(json.dumps({"pid": 424242, "step": "reap_runs", "at": since + 300,
                                                     "load": "box load 276.0 on 96 cores (2.9x)"}))
    now = time.time()
    watchdog.check(p, now=now)
    assert watchdog.check(p, now=now + watchdog.CONFIRM_S) == "restarted"
    [told] = p.db.q("SELECT text FROM messages WHERE ref='daemon-hang' AND kind='alert'")
    assert "reap_runs" in told["text"] and "box load" not in told["text"].lower(), told["text"]


def test_a_step_the_profile_setting_names_adds_each_pass_to_its_stats_file_and_others_run_plain(env):
    import pstats
    from ttp import daemon as dm
    p = make(env)
    p.set_config("profile.steps", ["hot_step"])
    d = dm.Daemon(p.base)

    def hot_step():
        return sum(range(10))
    assert d._run_step(hot_step, "hot_step") == 45 and d._run_step(hot_step, "hot_step") == 45
    assert d._run_step(lambda: 7, "cold_step") == 7
    out = p.state / "profiles"
    assert sorted(f.name for f in out.iterdir()) == ["hot_step.prof"]
    calls = [v[0] for k, v in pstats.Stats(str(out / "hot_step.prof")).stats.items() if k[2] == "hot_step"]
    assert calls == [2]
    d.cfg["profile"] = {"steps": "hot_step_and_more"}                   # not a list: nothing is profiled
    assert d._run_step(hot_step, "hot_step") == 45
    calls = [v[0] for k, v in pstats.Stats(str(out / "hot_step.prof")).stats.items() if k[2] == "hot_step"]
    assert calls == [2]
