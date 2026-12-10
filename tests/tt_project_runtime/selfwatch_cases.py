# Self-watch (selfwatch.py, Daemon.check_self_watch) of tests/test_tt_project_runtime.py, which runs this
# file in its own namespace (see _include_cases there): helpers, fixtures and imports come from that file.
# Add tests of the host and own-process-tree watch, its runaway stop and its status line here.
from __future__ import annotations


def _sw_proc(root, forks, procs, load="2.0", mem_kb=64 * 2**20):
    """A fake /proc: procs maps pid -> (ppid, pgid, ticks, env or None); None leaves environ unreadable
    (another user's process). The tree is rewritten whole, so a pid left out is gone."""
    import shutil as _sh
    if root.exists():
        _sh.rmtree(root)
    root.mkdir(parents=True)
    (root / "stat").write_text(f"cpu 1 2 3\nprocesses {forks}\n")
    (root / "loadavg").write_text(f"{load} 1.0 1.0 1/100 999\n")
    (root / "meminfo").write_text(f"MemTotal: {2 * mem_kb} kB\nMemAvailable: {mem_kb} kB\n")
    for pid, (ppid, pgid, ticks, env) in procs.items():
        d = root / str(pid)
        d.mkdir()
        (d / "stat").write_text(f"{pid} (x y) S {ppid} {pgid} 0 0 0 0 0 0 0 0 {ticks} 0 0 0 20 0 1 0 {pid + 7} 0 256\n")
        if env is not None:
            (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")


def _sw_blink(root, env, per_listing):
    """A sleep for Watch's pid burst: each call adds per_listing new processes of run env in group 500
    to the fake /proc (they are gone once _sw_proc rewrites it). Its .clock is the matching test clock
    (pass it as Watch's clock): it moves only by the sleeps, so a loaded host listing the fake /proc
    slowly never stretches the burst window and lowers the measured rate."""
    calls = []
    now = [0.0]

    def blink(_s):
        calls.append(1)
        now[0] += _s
        for i in range(per_listing):
            d = root / str(700000 + 1000 * len(calls) + i)
            d.mkdir()
            (d / "stat").write_text(f"{d.name} (x) S 500 500 0 0 0 0 0 0 0 0 1 0 0 0 20 0 1 0 9 0 256\n")
            (d / "environ").write_bytes(b"\0".join(f"{a}={b}".encode() for a, b in env.items()) + b"\0")
    blink.clock = lambda: now[0]
    return blink


def _sw_burst(root, env, per_listing):
    """Watch's sleep and clock for a fake pid burst (see _sw_blink)."""
    blink = _sw_blink(root, env, per_listing)
    return {"sleep": blink, "clock": blink.clock}


def _sw_world(tmp_path, n_own, n_other=None):
    """This project's run 7 (task 42) with n_own processes in its own group 500, one of its processes in
    group 950 beside another user's, another project's busy group 900 and the daemon (pid 100); the
    other project and the other user have n_other processes each (default n_own)."""
    n_other = n_own if n_other is None else n_other
    base = tmp_path / "proj" / "tt-project"
    other = tmp_path / "other" / "tt-project"
    base.mkdir(parents=True, exist_ok=True)
    other.mkdir(parents=True, exist_ok=True)
    mine = {"TTP_PROJECT": str(base), "TTP_RUN_ID": "7", "TTP_TASK_ID": "42"}
    procs = {100: (1, 100, 50, {"PATH": "/bin"}), 101: (100, 100, 5, {"PATH": "/bin"}),
             500: (1, 500, 10, mine), 950: (1, 950, 10, None), 951: (950, 950, 10, mine)}
    procs.update({1000 + i: (500, 500, 10, mine) for i in range(n_own)})
    procs.update({5000 + i: (1, 900, 10, {"TTP_PROJECT": str(other), "TTP_RUN_ID": "7"}) for i in range(n_other)})
    procs.update({8000 + i: (950, 950, 10, None) for i in range(n_other)})
    return base, procs


def test_selfwatch_stops_its_own_runaway_run_after_the_window_and_leaves_other_processes_alone(tmp_path):
    from ttp import selfwatch
    s = {**selfwatch.DEFAULTS, "procs": 0, "load_x": 0}
    root = tmp_path / "proc"
    base, procs = _sw_world(tmp_path, 3)
    _sw_proc(root, 1000, procs)
    mine = {"TTP_PROJECT": str(base), "TTP_RUN_ID": "7", "TTP_TASK_ID": "42"}
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, **_sw_burst(root, mine, 100))
    first = w.step(s, 0.0)
    assert first["sampled"] and first["runaway"] == [] and first["host"]["forks_s"] is None, "no rate before two samples"
    assert first["tree"]["procs"] == 2 + 5 and first["tree"]["runs"] == 1, first["tree"]   # daemon 2 + run 7 (500, 951 and 3)
    # Run 7 itself storms (2000 new processes of its own seen per second of the pid burst), while another
    # project's and another user's groups grow too.
    for t, n in ((30.0, 400), (60.0, 800), (90.0, 1200)):
        base, procs = _sw_world(tmp_path, n, n // 10)
        _sw_proc(root, 1000 + int(t) * 3400, procs, load="158")
        snap = w.step(s, t)
        assert snap["host"]["forks_s"] == 3400.0
        assert [b["run"] for b in snap["breach"]] == ["7"], snap["breach"]
        if t < 90:
            assert snap["runaway"] == [], "past the limit since 30 s: not before the window"
    r = snap["runaway"][0]
    assert r["run"] == "7" and r["task"] == "42" and r["spawn_s"] >= selfwatch.SPAWN_S and "processes/s" in r["why"]
    assert r["procs"] == 1202 and r["spawn_s"] == 2000.0, "its own counted rate, never the host's fork rate"
    sent = []
    done = selfwatch.stop(w, r, 0.0, kill=lambda t, sig, group: sent.append((t, sig, group)), sleep=lambda _s: None)
    import signal as _sig
    assert done["groups"] == [500] and done["pids"] == [951], done
    assert (500, _sig.SIGTERM, True) in sent and (500, _sig.SIGKILL, True) in sent, "TERM, then KILL what is left"
    signalled = {t for t, _s, _g in sent}
    assert signalled == {500, 951}, "never another project's (900), another user's (950, 8000+) or the daemon's (100)"
    assert w.step(s, 100.0)["runaway"] == [], "once per episode"
    line = selfwatch.line({**snap, "stopped": {"ts": 90.0, "run": "7", "task": "42", "why": r["why"]}}, 91.0)
    for part in ("self-watch: host load 158 on 64 cores", "3400 new processes/s", "64 GB memory", "own tree",
                 "past a limit: run 7", "stopped runaway run 7 (task #42)"):
        assert part in line, (part, line)


def test_selfwatch_never_acts_on_churn_it_cannot_attribute_or_on_a_burst_shorter_than_the_window(tmp_path):
    from ttp import selfwatch
    s = dict(selfwatch.DEFAULTS)
    root = tmp_path / "proc"
    base, procs = _sw_world(tmp_path, 3)
    _sw_proc(root, 0, procs)
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, sleep=lambda _s: None)
    w.step(s, 0.0)
    # Another project's group grows by thousands: the host churns, this project's tree does not.
    procs.update({20000 + i: (1, 900, 10, {"TTP_PROJECT": str(tmp_path / "other")}) for i in range(4000)})
    _sw_proc(root, 120000, procs, load="158")
    snap = w.step(s, 30.0)
    assert snap["churn"] == "unattributed" and not snap["breach"] and snap["runaway"] == []
    assert "unattributed churn: 4000 new processes/s" in selfwatch.line(snap, 30.0)
    # This project's run bursts past the process limit for less than the window, then drops back.
    s2 = {**s, "procs": 50}
    base, procs = _sw_world(tmp_path, 60)
    _sw_proc(root, 120000, procs)
    assert w.step(s2, 40.0)["breach"] and w.step(s2, 80.0)["runaway"] == [], "40 s past the limit: not yet"
    base, procs = _sw_world(tmp_path, 3)
    _sw_proc(root, 120000, procs)
    assert w.step(s2, 95.0)["breach"] == [] and "7" not in w.since, "the episode ends when the limit stops holding"
    assert selfwatch.Watch(base, proc=tmp_path / "no-proc").step(s, 0.0)["sampled"] is False, "no /proc (macOS): nothing"
    assert selfwatch.line({"sampled": False}) == ""


def test_selfwatch_settings_read_config_then_env_and_zero_turns_a_limit_off(monkeypatch):
    from ttp import selfwatch
    monkeypatch.setenv("TTP_SELFWATCH_SPAWN_S", "250")
    monkeypatch.setenv("TTP_SELFWATCH_ACT", "off")
    s = selfwatch.settings({"selfwatch": {"procs": 0, "window_s": "bad"}})
    assert s["spawn_s"] == 250 and s["procs"] == 0 and s["act"] is False and s["window_s"] == selfwatch.WINDOW_S
    assert selfwatch._past({"spawn_s": 9e9, "procs": 9e9, "cpu": 0}, {"load1": 1, "cores": 1}, {**s, "spawn_s": 0}) == ""


def test_the_daemon_stops_its_own_runaway_marks_the_task_and_notifies_once(env, monkeypatch, tmp_path):
    from ttp import selfwatch
    from ttp.daemon import Daemon
    from ttp.web import state_payload
    p = make(env)
    monkeypatch.setenv("TTP_SELFWATCH_EVERY_S", "30")
    monkeypatch.setenv("TTP_SELFWATCH_PROCS", "10")
    monkeypatch.setenv("TTP_SELFWATCH_WINDOW_S", "0")
    monkeypatch.setenv("TTP_SELFWATCH_GRACE_S", "0")
    root = tmp_path / "proc"
    _, procs = _sw_world(tmp_path, 20)
    mine = {"TTP_PROJECT": str(p.base), "TTP_RUN_ID": "7", "TTP_TASK_ID": "42"}
    procs = {pid: (pp, pg, t, mine if e and e.get("TTP_TASK_ID") else e) for pid, (pp, pg, t, e) in procs.items()}
    _sw_proc(root, 0, procs)
    sent = []
    monkeypatch.setattr(os, "kill", lambda t, sig: sent.append(("pid", t, sig)))
    import fcntl
    import json as _json
    from ttp import selfaudit
    lockf = p.state / "locks" / "dev.0.lock"
    lockf.parent.mkdir(parents=True, exist_ok=True)
    lockf.write_text(_json.dumps({"run_id": "7", "task_id": "42", "project_root": str(p.base)}))
    held = open(lockf)
    fcntl.flock(held, fcntl.LOCK_EX)   # the run's lock, let go once its processes are signalled
    monkeypatch.setattr(os, "killpg", lambda t, sig: (sent.append(("group", t, sig)), held.close()))
    d = Daemon(p.base)
    d._selfwatch = selfwatch.Watch(p.base, proc=root, daemon_pid=100, cores=64)
    tag = f"# tt-project:{p.base}"
    d._selfaudit = selfaudit.Audit(p.base, "tt-project-x", crontab=lambda: [f"@reboot start {tag}"],
                                   units=lambda: [], host=lambda alias: None)
    d.check_self_watch()
    assert {t for _k, t, _s in sent} == {500, 951}, sent
    ev = p.db.q("SELECT * FROM events WHERE kind='selfwatch_runaway'")
    assert len(ev) == 1 and ev[0]["task"] == 42 and "22 processes (limit 10)" in ev[0]["text"], ev
    assert "1 of its 1 lock(s) released." in ev[0]["text"], ev
    out = [m["text"] for m in p.db.q("SELECT text FROM messages WHERE text LIKE 'Self-watch stopped%'")]
    assert len(out) == 1, out
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert len(p.db.q("SELECT * FROM events WHERE kind='selfwatch_runaway'")) == 1, "once per episode"
    snap = p.db.kv(selfwatch.KV)
    assert snap["stopped"]["run"] == "7" and "runaway" not in snap
    assert "stopped runaway run 7 (task #42)" in state_payload(p, p.db)["selfwatch"]
    assert "installed: 1 crontab entry, units none" in state_payload(p, p.db)["selfwatch"]


def test_selfwatch_never_puts_a_storm_it_does_not_see_its_run_make_on_that_run(tmp_path):
    """Review #7224: a host fork storm too short-lived to be seen (another user's, or thread churn) while
    a run of this project starts one process per sample: the host rate is not shared out to the run."""
    from ttp import selfwatch
    s = dict(selfwatch.DEFAULTS)
    root = tmp_path / "proc"
    base, procs = _sw_world(tmp_path, 0)
    _sw_proc(root, 0, procs)
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, sleep=lambda _s: None)
    w.step(s, 0.0)
    for k in range(1, 13):
        base, procs = _sw_world(tmp_path, k, 0)
        _sw_proc(root, k * 30000, procs)
        snap = w.step(s, k * 10.0)
        assert snap["host"]["forks_s"] == 3000.0
        assert not snap["breach"] and snap["runaway"] == [], (k, snap["breach"])
        assert snap["tree"]["spawn_s"] < 1 and snap["churn"] == "unattributed", snap
    line = selfwatch.line(snap, 120.0)
    assert "unattributed churn" in line and "past a limit" not in line, line


def test_selfwatch_stops_its_own_storm_of_short_lived_processes_at_the_default_limits(tmp_path):
    """Review #7226: run 7 makes all of the host's 1000 forks/s, each process living 2 s (2000 fresh ones
    of its own at every 30 s sample, 1000 seen in the 1 s pid burst): stopped after the window, its churn
    explained. Then a storm whose processes live too briefly to be at the sample is caught by the burst,
    and a pid first seen in a burst is not new again at the next sample."""
    from ttp import selfwatch
    s = dict(selfwatch.DEFAULTS)
    root = tmp_path / "proc"
    base, world = _sw_world(tmp_path, 0, 0)
    mine = {"TTP_PROJECT": str(base), "TTP_RUN_ID": "7", "TTP_TASK_ID": "42"}
    _sw_proc(root, 0, world)
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, **_sw_burst(root, mine, 50))
    w.step(s, 0.0)
    for k in range(1, 4):
        _sw_proc(root, k * 30000, {**world, **{100000 * k + i: (500, 500, 1, mine) for i in range(2000)}})
        snap = w.step(s, k * 30.0)
        assert snap["host"]["forks_s"] == 1000.0 and [b["run"] for b in snap["breach"]] == ["7"], snap
        assert snap["churn"] is None and "unattributed" not in selfwatch.line(snap, k * 30.0)
    assert [r["run"] for r in snap["runaway"]] == ["7"] and snap["runaway"][0]["spawn_s"] == 1000.0

    # Only 5 of its new processes are left at each sample; 50 more appear in each of the burst's listings.
    w2 = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, **_sw_burst(root, mine, 50))
    _sw_proc(root, 0, world)
    w2.step(s, 0.0)
    _sw_proc(root, 30000, {**world, **{900000 + i: (500, 500, 1, mine) for i in range(5)}})
    snap = w2.step(s, 30.0)
    assert snap["breach"] and snap["breach"][0]["run"] == "7" and snap["breach"][0]["spawn_s"] == 1000.0, snap
    # The 1000 burst pids are still alive at the next sample (no new forks, so no burst): none is new again.
    snap = w2.step(s, 40.0)
    assert snap["tree"]["spawn_s"] == 0 and not snap["breach"], snap["tree"]


def test_selfwatch_never_stops_a_run_with_long_lived_new_processes_beside_unseen_host_churn(tmp_path):
    """Review #7307: the host gains 3000 forks/s that are never visible (threads, sub-ms processes) while
    run 7 starts 25 long-lived processes per 10 s sample: no breach, no runaway, churn unattributed."""
    from ttp import selfwatch
    s = dict(selfwatch.DEFAULTS)
    root = tmp_path / "proc"
    base, world = _sw_world(tmp_path, 0, 0)
    mine = {"TTP_PROJECT": str(base), "TTP_RUN_ID": "7", "TTP_TASK_ID": "42"}
    _sw_proc(root, 0, world)
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, sleep=lambda _s: None)
    w.step(s, 0.0)
    for k in range(1, 10):
        own = {200000 + 100 * k + i: (500, 500, 1, mine) for i in range(25)}
        _sw_proc(root, k * 30000, {**world, **own})
        snap = w.step(s, k * 10.0)
        assert snap["host"]["forks_s"] == 3000.0 and snap["top"]["spawn_s"] == 2.5, snap["top"]
        assert not snap["breach"] and snap["runaway"] == [] and snap["churn"] == "unattributed", snap
    assert "unattributed churn: 2997.5 new processes/s" in selfwatch.line(snap, 90.0)


def _sa_probe(procs, cores=8, load="3.5", mem_kb=16 * 2**20, disk_kb=100 * 2**20):
    return (f"{cores}\n{load} 2.0 1.0 3/400 999\nprocesses {procs}\nMemAvailable: {mem_kb} kB\n"
            f"/dev/sda1 {disk_kb * 2} {disk_kb} {disk_kb} 50% /home\n")


def test_selfaudit_probes_held_machines_never_a_paused_one_and_skips_an_unreachable_one():
    from ttp import selfaudit
    asked, counter = [], {"a": 1000}
    def ssh(alias):
        asked.append(alias)
        if alias == "c":
            return None
        counter["a"] += 500
        return _sa_probe(counter["a"])
    a = selfaudit.Audit("/x/tt-project", "tt-project-x", crontab=lambda: [], units=lambda: [], host=ssh)
    a.probe(0.0, ["a", "b", "c"], held=lambda alias: alias == "b")
    a.wait()
    got = a.probe(10.0, ["a", "b", "c"], held=lambda alias: alias == "b")   # not due: last results
    assert asked == ["a", "c"], "a paused or held machine is never probed"
    assert got["b"] == {"skipped": "paused or held"} and got["c"] == {"skipped": "unreachable"}
    assert got["a"]["cores"] == 8 and got["a"]["load1"] == 3.5 and got["a"]["mem_avail_gb"] == 16.0
    assert got["a"]["disk_free_gb"] == 100.0 and got["a"]["forks_s"] is None, "one probe gives no rate yet"
    a.probe(selfaudit.PROBE_EVERY_S, ["a"], held=lambda alias: False)
    a.wait()
    got = a.probe(selfaudit.PROBE_EVERY_S + 1, ["a"], held=lambda alias: False)
    assert set(got) == {"a"}, "a machine no running task names any more leaves the line"
    assert got["a"]["forks_s"] and got["a"]["forks_s"] > 0, got
    line = selfaudit.line({"machines": {**got, "c": {"skipped": "unreachable"}}})
    assert line.startswith("held machines: a load 3.5 on 8 cores,") and "c unreachable" in line, line
    assert selfaudit.parse_probe("garbage") is None and selfaudit.line({}) == ""


def test_selfaudit_probes_the_daemons_own_host_here_without_ssh_and_every_other_alias_over_ssh(env, monkeypatch):
    import subprocess
    from ttp import machines, project, selfaudit
    monkeypatch.delenv("TTP_TEST_NO_SELFAUDIT_READ")
    monkeypatch.setattr(machines, "load", lambda: {"box": {"hostname": f"{project.hostname()}.example.org"},
                                                  "far": {"hostname": "far.example.org"}, "bare": {}})
    monkeypatch.setattr(machines, "local_names", lambda: {project.hostname(), f"{project.hostname()}.example.org"})
    ran = []
    def out(argv, timeout):
        ran.append(argv)
        ok = argv[0] == "sh"   # every ssh fails, as with no agent loaded
        return subprocess.CompletedProcess(argv, 0 if ok else 255, _sa_probe(1000) if ok else "", "")
    monkeypatch.setattr(selfaudit, "_out", out)
    a = selfaudit.Audit("/x/tt-project", "tt-project-x", crontab=lambda: [], units=lambda: [])
    a.probe(0.0, ["box", "far", "bare"], held=lambda alias: False)
    a.wait()
    got = a.probe(1.0, ["box", "far", "bare"], held=lambda alias: False)
    assert ran[0] == ["sh", "-c", selfaudit.PROBE_CMD], "the own host is probed here, never over ssh"
    assert [x[0] for x in ran[1:]] == ["ssh", "ssh"] and ran[1][-2:] == ["far", selfaudit.PROBE_CMD] \
        and ran[2][-2] == "bare", "a remote alias and one with no recorded host keep the ssh probe"
    assert got["box"]["cores"] == 8 and got["far"] == got["bare"] == {"skipped": "unreachable"}, got
    line = selfaudit.line({"machines": got})
    assert "box load 3.5 on 8 cores," in line and "box unreachable" not in line and "far unreachable" in line, line


def test_selfaudit_lists_its_own_installed_entries_and_flags_a_new_one_with_the_run_it_appeared_during():
    from ttp import selfaudit
    tag = "# tt-project:/x/tt-project"
    cron = [f"@reboot start {tag}", f"@reboot other # tt-project:/x/tt-project-two", "0 * * * * user-own"]
    units = ["tt-project-x.service", "tt-project-x-watchdog.timer", "tt-project-x-two.service"]
    a = selfaudit.Audit("/x/tt-project", "tt-project-x", crontab=lambda: list(cron), units=lambda: list(units),
                        host=lambda alias: None)
    got = a.entries(0.0, {"7"})
    assert got == {"crontab": 1, "units": ["tt-project-x-watchdog.timer", "tt-project-x.service"], "new": []}, \
        "the first read is the baseline; another project's tag or unit is not ours"
    cron.append("* * * * * runaway-loop")
    units.append("stray.timer")
    assert a.entries(30.0, {"7"})["new"] == [], "read at most every ENTRIES_EVERY_S"
    got = a.entries(selfaudit.ENTRIES_EVERY_S, {"7", "12"})
    assert [(n["kind"], n["entry"], n["runs"]) for n in got["new"]] == [
        ("crontab", "* * * * * runaway-loop", ["7", "12"]), ("unit", "stray.timer", ["7", "12"])], got
    a.entries(2 * selfaudit.ENTRIES_EVERY_S, set())   # run 12 was still running at the last read: nothing new
    cron.append("5 * * * * the-users-own")
    got = a.entries(3 * selfaudit.ENTRIES_EVERY_S, set())
    assert len(got["new"]) == 2, "an entry that appears while no run of ours runs is not flagged"
    line = selfaudit.line({"installed": got})
    assert "installed: 1 crontab entry, units tt-project-x-watchdog.timer, tt-project-x.service" in line, line
    assert "new crontab entry during run(s) 7, 12: * * * * * runaway-loop" in line, line


def test_selfaudit_default_readers_never_read_the_real_crontab_units_or_hosts_under_the_suite(env):
    from ttp import selfaudit
    assert os.environ.get("TTP_TEST_NO_SELFAUDIT_READ") == "1"
    assert selfaudit.read_crontab() is None and selfaudit.read_units() is None and selfaudit.read_host("a") is None


def test_selfaudit_holdings_count_only_this_projects_held_locks_its_keeper_holds_and_live_jobs(env, monkeypatch, tmp_path):
    import fcntl
    import json as _json
    from ttp import locks, selfaudit
    p = make(env)
    d = tmp_path / "locks"
    d.mkdir()
    fds = []
    def slot(name, label, held):
        f = d / name
        f.write_text(_json.dumps(label))
        if held:
            fh = open(f)
            fcntl.flock(fh, fcntl.LOCK_EX)
            fds.append(fh)
    slot("dev.0.lock", {"run_id": "7", "task_id": "42", "project_root": str(p.base)}, True)
    slot("dev.1.lock", {"run_id": "8", "project_root": str(p.base)}, False)
    slot("box.0.lock", {"run_id": "7", "project_root": str(tmp_path / "other" / "tt-project")}, True)
    rd = tmp_path / "run7"
    rd.mkdir()
    (rd / "detached.json").write_text(_json.dumps([{"rc": str(rd / "a.rc")}, {"rc": str(rd / "done.rc")}]))
    monkeypatch.setattr(locks, "job_ended", lambda rc: "done" in str(rc))
    try:
        assert [x["lock"] for x in selfaudit.run_locks([d], p.base, "7")] == ["dev"]
        got = selfaudit.holdings([d], p.base, tmp_path / "holds", [rd])
        assert got == {"locks": ["dev"], "holds": 0, "jobs": 1}, got
        assert "holding 1 lock(s) (dev), 0 keeper hold(s), 1 detached job(s)" in selfaudit.line({"holding": got})
    finally:
        for fh in fds:
            fh.close()
    assert selfaudit.run_locks([d], p.base, "7") == [], "a lock its holder let go is not held"


def test_self_watch_counts_the_live_detached_jobs_of_tasks_handed_off_blocked_or_waiting(env, monkeypatch):
    """A task that handed off blocked or waiting while its own detached jobs run has no running run, yet its
    jobs are held: the self-watch counts them (jobstop.task_live_jobs), not only the running runs' jobs."""
    import time as _time
    from pathlib import Path
    from ttp import jobstop, selfaudit
    from ttp.daemon import Daemon
    p = make(env)
    now = _time.time()
    for tid, status in ((41, "blocked"), (42, "waiting"), (43, "done"), (44, "queued")):
        p.db.x("INSERT INTO tasks(id,title,spec,kind,status,priority,created,updated) VALUES(?,'t','s','work',?,3,0,0)",
               (tid, status))
        p.db.x("INSERT INTO runs(task,role,status,dir,started) VALUES(?,'worker','ok',?,?)",
               (tid, str(p.runs / str(tid)), now - 60))
    # Queued #44's run still runs (its hand-off not settled yet): holdings() counts its jobs already.
    p.db.x("INSERT INTO runs(task,role,status,dir,started) VALUES(44,'worker','running',?,?)", (str(p.runs / "x"), now))
    monkeypatch.setattr(jobstop, "task_live_jobs", lambda pp, task, now=None: [Path(f"{task}.rc")] * (task - 40))
    d = Daemon(p.base)
    d._selfaudit = selfaudit.Audit(p.base, "tt-project-x", crontab=lambda: [], units=lambda: [], host=lambda alias: None)
    assert d._self_audit(now, [])["holding"]["jobs"] == 3, "blocked #41's one job and waiting #42's two"

def _sw_leak_world(tmp_path):
    """A fake /proc with: pid 3000, a busy loop of ended task 8701 (parent init); 3100, a process of task 55
    that has a live run, and its child 3101 that names ended task 8701; 3200 of ended task 60 (a keeper holds
    it); 3300 of ended task 61 under the daemon (pid 100); 3400 of another project's ended task 8701; 3500 with
    no task; 3600 of ended task 62 whose detached job still runs."""
    base = tmp_path / "proj" / "tt-project"
    other = tmp_path / "other" / "tt-project"
    base.mkdir(parents=True, exist_ok=True)
    mine = lambda task, run: {"TTP_PROJECT": str(base), "TTP_RUN_ID": run, "TTP_TASK": task}
    procs = {100: (1, 100, 50, {"PATH": "/bin"}), 3000: (1, 3000, 9000, mine("8701", "18352")),
             3100: (1, 3100, 10, mine("55", "7")), 3101: (3100, 3100, 10, mine("8701", "7")),
             3200: (1, 3200, 10, mine("60", "8")), 3300: (100, 3300, 10, mine("61", "9")),
             3400: (1, 3400, 10, {"TTP_PROJECT": str(other), "TTP_RUN_ID": "1", "TTP_TASK": "8701"}),
             3500: (1, 3500, 10, {"TTP_PROJECT": str(base), "TTP_RUN_ID": "1"}),
             3600: (1, 3600, 10, mine("62", "10"))}
    return base, procs


def test_selfwatch_leftovers_end_only_a_processes_of_an_ended_task_after_the_grace_never_a_live_or_held_one(tmp_path):
    from ttp import selfwatch
    root = tmp_path / "proc"
    base, procs = _sw_leak_world(tmp_path)
    _sw_proc(root, 1, procs)
    (root / "uptime").write_text("40000.5 1000.0\n")
    (root / "3000" / "cmdline").write_bytes(b"python3\0-c\0while 1: pass\0")
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=4)
    w.step(selfwatch.settings(None), 0.0)
    cand = selfwatch.leftovers(w.procs, 100)
    assert sorted(cand) == [3000, 3100, 3101, 3200, 3600], "no daemon child, no other project, no task-less process"
    leaks = selfwatch.Leaks(root)
    live, keep = {"55"}, {"60", "62"}
    waiting, due = leaks.step(cand, w.procs, live, keep, 1000.0, 600.0)
    assert [c["pid"] for c in waiting] == [3000] and due == [], "3101 sits under a live run's process"
    waiting, due = leaks.step(cand, w.procs, live, keep, 1599.0, 600.0)
    assert due == [], "not before the grace"
    waiting, due = leaks.step(cand, w.procs, live, keep, 1600.0, 600.0)
    assert [c["pid"] for c in due] == [3000] and waiting == []
    sent, shown = [], []

    def kill(pid, sig):
        sent.append((pid, sig))   # TERM is ignored by the busy loop: KILL is needed

    got = selfwatch.end_leaks(root, due, 5.0, kill=kill, sleep=shown.append)
    assert sent == [(3000, signal.SIGTERM), (3000, signal.SIGKILL)] and shown == [5.0], sent
    r = got[0]
    assert (r["pid"], r["task"], r["run"], r["args"], r["cpu_s"], r["killed"]) == \
        (3000, "8701", "18352", "python3 -c while 1: pass", 90.0, True), r
    assert r["age_s"] == round(40000.5 - (3000 + 7) / selfwatch.TICK)
    assert "pid 3000 of task #8701 (run 18352), 90 s of CPU, running 11.1 h: python3 -c while 1: pass" in selfwatch.leak_text(r)
    # A process that ended on TERM gets no KILL, and one whose pid was reused (new start time) is not signalled.
    sent.clear()
    _sw_proc(root, 1, {pid: v for pid, v in procs.items() if pid != 3000})
    assert selfwatch.end_leaks(root, due, 5.0, kill=kill, sleep=shown.append) == [] and sent == []
    _sw_proc(root, 1, {**procs, 3000: (1, 3000, 9000, procs[3000][3])})
    (root / "3000" / "stat").write_text(f"3000 (x) S 1 3000 0 0 0 0 0 0 0 0 5 0 0 0 20 0 1 0 99999 0 256\n")
    assert selfwatch.end_leaks(root, due, 5.0, kill=kill, sleep=shown.append) == [] and sent == []
    # A task that comes alive again drops its clock.
    leaks.step(cand, w.procs, {"55", "8701"}, keep, 1700.0, 600.0)
    assert leaks.first == {}


def test_selfwatch_another_projects_process_with_the_same_task_id_is_never_a_leftover_of_ours(tmp_path):
    """Two projects share task ids. Another project's driver whose relative TTP_RUN_DIR would resolve inside
    this project, and a child under it (even one with no project of its own), are that project's: never a
    leftover of ours. A real leftover of ours with the same task id still is."""
    from ttp import procowner, selfwatch
    root = tmp_path / "proc"
    base = tmp_path / "proj" / "tt-project"
    other = tmp_path / "other" / "tt-project"
    base.mkdir(parents=True)
    rel = {"TTP_TASK": "6183", "TTP_RUN_ID": "5", "TTP_RUN_DIR": "tt-project/state/runs/5"}
    procs = {100: (1, 100, 50, {"PATH": "/bin"}),
             4000: (1, 4000, 10, {"TTP_PROJECT": str(other), **rel}),
             4001: (4000, 4000, 10, {"TTP_PROJECT": str(other), **rel}),
             4002: (4001, 4000, 10, {"TTP_TASK": "6183", "TTP_RUN_DIR": str(base / "state" / "runs" / "5")}),
             4100: (1, 4100, 10, {"TTP_PROJECT": str(base), **rel})}
    _sw_proc(root, 1, procs)
    cwd = os.getcwd()
    os.chdir(base.parent)   # where the relative run folder would land inside this project
    try:
        assert not procowner.owns_env(base, procs[4000][3])
        assert not procowner.owns_env(base, {"TTP_TASK": "1", "TTP_RUN_DIR": "tt-project/state/runs/5"})
        assert procowner.owns_env(base, {"TTP_RUN_DIR": str(base / "state" / "runs" / "5")})
        w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=4)
        w.step(selfwatch.settings(None), 0.0)
    finally:
        os.chdir(cwd)
    assert sorted(selfwatch.leftovers(w.procs, 100)) == [4100]
    waiting, due = selfwatch.Leaks(root).step(selfwatch.leftovers(w.procs, 100), w.procs, set(), set(), 0.0, 0.0)
    assert [c["pid"] for c in waiting + due] == [4100]


def test_the_daemon_ends_a_leftover_of_a_done_task_once_audits_it_and_spares_live_and_detached_ones(env, monkeypatch, tmp_path):
    import json as _json
    from ttp import leftoverstop, locks, selfaudit, selfwatch
    from ttp.daemon import Daemon
    from ttp.web import state_payload
    p = make(env)
    monkeypatch.setenv("TTP_SELFWATCH_EVERY_S", "30")
    monkeypatch.setenv("TTP_SELFWATCH_LEAK_GRACE_S", "600")
    monkeypatch.setenv("TTP_SELFWATCH_LEAK_TERM_S", "0")
    root = tmp_path / "proc"
    mine = lambda task, run, rd=None: {"TTP_PROJECT": str(p.base), "TTP_RUN_ID": run, "TTP_TASK": task,
                                       "TTP_RUN_DIR": rd or str(tmp_path / ("run-" + run))}
    done_id = p.db.x("INSERT INTO tasks(title,spec,kind,status,priority,created,updated) VALUES('d','s','code','done',3,0,0)")
    p.db.x("INSERT INTO runs(task,role,status,dir,started) VALUES(?,?,?,?,0)", (done_id, "worker", "done", str(tmp_path / "run-18352")))
    live_id = p.db.x("INSERT INTO tasks(title,spec,kind,status,priority,created,updated) VALUES('l','s','code','running',3,0,0)")
    job_id = p.db.x("INSERT INTO tasks(title,spec,kind,status,priority,created,updated) VALUES('j','s','code','done',3,0,0)")
    rd = tmp_path / "run-job"
    rd.mkdir()
    (rd / "detached.json").write_text(_json.dumps([{"rc": str(rd / "a.rc")}]))
    p.db.x("INSERT INTO runs(task,role,status,dir,started) VALUES(?,?,?,?,0)", (job_id, "worker", "done", str(rd)))
    p.db.x("INSERT INTO runs(task,role,status,dir,started) VALUES(?,?,?,?,0)", (live_id, "worker", "running", str(tmp_path / "run-live")))
    procs = {100: (1, 100, 50, {"PATH": "/bin"}), 3000: (1, 3000, 9000, mine(str(done_id), "18352")),
             3100: (1, 3100, 10, mine(str(live_id), "7")), 3600: (1, 3600, 10, mine(str(job_id), "10"))}
    _sw_proc(root, 0, procs)
    (root / "3000" / "cmdline").write_bytes(b"python3\0-c\0while 1: pass\0")
    sent = []
    monkeypatch.setattr(os, "kill", lambda t, sig: sent.append((t, sig)))
    monkeypatch.setattr(locks, "job_ended", lambda rc: False)
    _proc_at(monkeypatch, root)
    d = Daemon(p.base)
    d._selfwatch = selfwatch.Watch(p.base, proc=root, daemon_pid=100, cores=64)
    d._selfaudit = selfaudit.Audit(p.base, "tt-project-x", crontab=lambda: [], units=lambda: [], host=lambda alias: None)
    d._selfleaks = selfwatch.Leaks(root)
    d.check_self_watch()
    snap = p.db.kv(selfwatch.KV)
    assert [x["pid"] for x in snap["leaks"]] == [3000] and not sent, "first seen: only waiting, in the status line"
    assert "1 leftover process(es) of ended tasks" in state_payload(p, p.db)["selfwatch"]
    d._selfleaks.first = {k: 0.0 for k in d._selfleaks.first}   # it has been there for the whole grace
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert sent == [(3000, signal.SIGTERM), (3000, signal.SIGKILL)], sent
    ev = p.db.q("SELECT * FROM events WHERE kind='selfwatch_leak'")
    assert len(ev) == 1 and ev[0]["task"] == done_id and "pid 3000" in ev[0]["text"] and "while 1: pass" in ev[0]["text"], ev
    snap = p.db.kv(selfwatch.KV)
    assert snap["leaks"] == [] and [e["pid"] for e in snap["leaks_ended"]] == [3000]
    assert "ended leftover pid 3000" in state_payload(p, p.db)["selfwatch"]


def _sw_leak_daemon_world(env, monkeypatch, tmp_path, build):
    """A daemon with a fake /proc whose pid 3000 is a leftover of a done task. build(p, tmp_path, done_id) ->
    (env of pid 3000, extra setup). Returns (daemon, sent signals, db handle p, the fake /proc root); the
    leftover has already sat the whole grace."""
    from ttp import leftoverstop, locks, selfaudit, selfwatch
    from ttp.daemon import Daemon
    p = make(env)
    monkeypatch.setenv("TTP_SELFWATCH_EVERY_S", "30")
    monkeypatch.setenv("TTP_SELFWATCH_LEAK_GRACE_S", "600")
    monkeypatch.setenv("TTP_SELFWATCH_LEAK_TERM_S", "0")
    root = tmp_path / "proc"
    done_id = p.db.x("INSERT INTO tasks(title,spec,kind,status,priority,created,updated) VALUES('d','s','code','done',3,0,0)")
    penv = {"TTP_PROJECT": str(p.base), "TTP_RUN_ID": "1", "TTP_TASK": str(done_id)} | build(p, tmp_path, done_id)
    _sw_proc(root, 0, {100: (1, 100, 50, {"PATH": "/bin"}), 3000: (1, 3000, 9000, penv)})
    sent = []
    monkeypatch.setattr(os, "kill", lambda t, sig: sent.append((t, sig)))
    monkeypatch.setattr(locks, "job_ended", lambda rc: False)
    _proc_at(monkeypatch, root)
    d = Daemon(p.base)
    d._selfwatch = selfwatch.Watch(p.base, proc=root, daemon_pid=100, cores=64)
    d._selfaudit = selfaudit.Audit(p.base, "tt-project-x", crontab=lambda: [], units=lambda: [], host=lambda alias: None)
    d._selfleaks = selfwatch.Leaks(root)
    return d, sent, p, root


def _sw_leak_age(d, p):
    from ttp import selfwatch
    d.check_self_watch()
    d._selfleaks.first = {k: 0.0 for k in d._selfleaks.first}
    d._selfwatch_at = 0.0
    d.check_self_watch()
    return p.db.kv(selfwatch.KV)


def test_the_daemon_never_ends_a_leftover_whose_own_precheck_folder_has_live_checks_waiting_for_a_slot(env, monkeypatch, tmp_path):
    import json as _json
    from ttp import cli
    def build(p, tmp, done_id):
        pre = p.state / "prechecks" / f"t{done_id}-abcdef012345"
        pre.mkdir(parents=True)
        (pre / "checks.pid").write_text(_json.dumps({"pid": 4242, "started": "s"}))
        return {"TTP_RUN_DIR": str(pre)}
    d, sent, p, _ = _sw_leak_daemon_world(env, monkeypatch, tmp_path, build)
    monkeypatch.setattr(cli, "_checks_alive", lambda info: info.get("pid") == 4242)
    snap = _sw_leak_age(d, p)
    assert sent == [] and snap["leaks"] == [], (sent, snap)
    monkeypatch.setattr(cli, "_checks_alive", lambda info: False)   # the checks are gone: now it is no live run
    d._selfwatch_at = 0.0
    snap = _sw_leak_age(d, p)
    assert sent == [], "its run dir is no recorded run of the task: left alone with its reason"
    assert [x["pid"] for x in snap["leaks_refused"]] == [3000] and "not attributable" in snap["leaks_refused"][0]["why"]


def _recorded_run(p, tmp, done_id):
    rd = tmp / "run-done"
    p.db.x("INSERT INTO runs(task,role,status,dir,started) VALUES(?,?,?,?,0)", (done_id, "worker", "done", str(rd)))
    return str(rd)


def test_the_daemon_never_ends_a_leftover_holding_a_device_open(env, monkeypatch, tmp_path):
    from ttp import leftoverstop
    dev = tmp_path / "dev"
    dev.mkdir()
    (dev / "tenstorrent0").write_text("")
    monkeypatch.setattr(leftoverstop, "DEVICE_PREFIX", str(dev / "tenstorrent"))
    held = open(dev / "tenstorrent0")
    try:
        d, sent, p, root = _sw_leak_daemon_world(
            env, monkeypatch, tmp_path, lambda p, t, i: {"TTP_RUN_DIR": _recorded_run(p, t, i)})
        (root / "3000" / "fd").mkdir()
        os.symlink(str(dev / "tenstorrent0"), root / "3000" / "fd" / "5")
        snap = _sw_leak_age(d, p)
    finally:
        held.close()
    assert sent == [] and [x["pid"] for x in snap["leaks_refused"]] == [3000], (sent, snap)
    assert "device" in snap["leaks_refused"][0]["why"] and snap["leaks"] == []


def test_the_daemon_never_ends_a_detached_job_leftover(env, monkeypatch, tmp_path):
    d, sent, p, _ = _sw_leak_daemon_world(
        env, monkeypatch, tmp_path, lambda p, t, i: {"TTP_RUN_DIR": _recorded_run(p, t, i), "TTP_DETACHED": "1"})
    snap = _sw_leak_age(d, p)
    assert sent == [] and "ttp detach" in snap["leaks_refused"][0]["why"], (sent, snap)


def test_the_daemon_never_ends_a_leftover_whose_run_dir_is_not_a_recorded_run_of_its_task(env, monkeypatch, tmp_path):
    d, sent, p, _ = _sw_leak_daemon_world(
        env, monkeypatch, tmp_path, lambda p, t, i: {"TTP_RUN_DIR": str(t / "elsewhere")})
    snap = _sw_leak_age(d, p)
    assert sent == [] and "none of task" in snap["leaks_refused"][0]["why"], (sent, snap)


def _broker_world(env, monkeypatch, tmp_path):
    """A daemon, a run 7 of task 42 with one live detached job (stop calls recorded), and a fake broker log dir.
    Returns (daemon, db handle, log writer(job id, status, runtime, workspace), recorded stops)."""
    import time as _time
    from ttp import jobstop, selfaudit, selfwatch
    from ttp.daemon import Daemon
    p = make(env)
    logs = tmp_path / "broker"
    logs.mkdir()
    for other in ("stats", "server.log.9.gz"):   # the real folder holds these, which sort before the dated job logs
        (logs / other).write_text("x")
        os.utime(logs / other, (_time.time() - 9 * 86400,) * 2)
    monkeypatch.setenv("TTP_SELFWATCH_EVERY_S", "30")
    monkeypatch.setenv("TTP_SELFWATCH_BROKER_LOGS", str(logs))
    p.db.x("INSERT INTO tasks(id,title,spec,kind,status,priority,created,updated) VALUES(42,'t','s','code','running',3,0,0)")
    p.db.x("INSERT INTO runs(id,task,role,status,dir,started) VALUES(7,42,'worker','running',?,0)", (str(p.runs / "7"),))
    stops = []
    monkeypatch.setattr(jobstop, "task_live_jobs", lambda pp, task, now=None: [tmp_path / "a.rc"])
    monkeypatch.setattr(jobstop, "end", lambda pp, rc, why, task=None, reason="", fields=None:
                        stops.append((rc.name, task, reason, why)) or {"rc": str(rc)})
    d = Daemon(p.base)
    root = tmp_path / "proc"
    _sw_proc(root, 0, {100: (1, 100, 50, {"PATH": "/bin"})})
    d._selfwatch = selfwatch.Watch(p.base, proc=root, daemon_pid=100, cores=64)
    d._selfaudit = selfaudit.Audit(p.base, "tt-project-x", crontab=lambda: [], units=lambda: [], host=lambda alias: None)

    def log(job, status="failed", runtime="0.4s", ws=None):
        ws = ws or str(p.runs / "7" / "w")
        (logs / f"2026-12-05_16{job % 100:02d}00_{job}.log").write_text(
            f"JOB ID: {job}\nOWNER: someone\nWORKSPACE: {ws}\nCOMMAND: bash rowjob.sh\nQUEUED: x\n"
            f"FINISHED: y\nSTATUS: {status}\nEXIT CODE: {1 if status == 'failed' else 0}\nRUNTIME: {runtime}\n")
    return d, p, log, stops


def test_the_daemon_stops_a_task_whose_broker_jobs_keep_failing_in_seconds_with_one_stop_and_one_event(env, monkeypatch, tmp_path):
    d, p, log, stops = _broker_world(env, monkeypatch, tmp_path)
    for job in range(900, 908):   # eight failed in under a second inside the window
        log(job)
    d.check_self_watch()
    assert len(stops) == 1 and stops[0][1:3] == (42, "selfwatch.broker_loop"), stops
    ev = p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")
    assert len(ev) == 1 and ev[0]["task"] == 42, ev
    assert "run 7" in ev[0]["text"] and "8 in the last 10 min" in ev[0]["text"] and "907" in ev[0]["text"], ev[0]["text"]
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert len(stops) == 1 and len(p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")) == 1, "once per burst"
    for job in range(910, 913):   # three new failures after the stop are below the threshold
        log(job)
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert len(stops) == 1, stops
    for job in range(913, 916):   # five new ones since the stop: a new burst
        log(job)
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert len(stops) == 2 and len(p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")) == 2


def test_a_broker_loop_with_no_live_detached_job_is_a_high_event_said_once_a_window_and_counts_again_after_it(env, monkeypatch, tmp_path):
    from ttp import brokerloop, jobstop
    d, p, log, stops = _broker_world(env, monkeypatch, tmp_path)
    monkeypatch.setattr(jobstop, "task_live_jobs", lambda pp, task, now=None: [])
    for job in range(900, 906):
        log(job)
    d.check_self_watch()
    ev = p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")
    assert stops == [] and len(ev) == 1 and ev[0]["severity"] == "high" and "no live detached job" in ev[0]["text"], ev
    for job in range(910, 920):   # more failures inside the window: not said again
        log(job)
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert len(p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")) == 1
    seen = p.db.kv(brokerloop.KV)
    seen["7"][1] -= 700   # the window has passed (the broker's ids may have restarted)
    p.db.set_kv(brokerloop.KV, seen)
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert len(p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")) == 2


def test_the_daemon_leaves_few_failures_a_healthy_long_job_and_another_projects_jobs_alone(env, monkeypatch, tmp_path):
    d, p, log, stops = _broker_world(env, monkeypatch, tmp_path)
    for job in (800, 801, 802):   # three fast failures
        log(job)
    for job in range(810, 820):   # long healthy jobs, and a failed one that ran long
        log(job, status="success", runtime="900.0s")
    log(820, runtime="240.0s")
    for job in range(830, 840):   # ten fast failures in a folder that is not this project's run
        log(job, ws=str(tmp_path / "other-project" / "runs" / "7" / "w"))
    for job in range(840, 850):   # and in a run folder this project has no run row for
        log(job, ws=str(p.runs / "99" / "w"))
    d.check_self_watch()
    assert stops == [] and not p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")


def test_the_daemon_only_reports_a_broker_loop_when_selfwatch_act_is_off_and_ignores_old_logs(env, monkeypatch, tmp_path):
    d, p, log, stops = _broker_world(env, monkeypatch, tmp_path)
    for job in range(900, 908):
        log(job)
    monkeypatch.setenv("TTP_SELFWATCH_ACT", "off")
    d.check_self_watch()
    assert stops == [] and not p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")
    monkeypatch.setenv("TTP_SELFWATCH_ACT", "on")
    for f in (tmp_path / "broker").iterdir():   # an hour old: outside the 10-minute window
        os.utime(f, (time.time() - 3600,) * 2)
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert stops == []
    monkeypatch.setenv("TTP_SELFWATCH_BROKER_FAST_N", "0")   # off
    for f in (tmp_path / "broker").iterdir():
        os.utime(f)
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert stops == []


def test_the_daemon_stops_a_detached_driver_whose_broker_jobs_run_from_a_folder_outside_the_runs_folder(env, monkeypatch, tmp_path):
    import json
    from ttp import jobstop
    d, p, log, stops = _broker_world(env, monkeypatch, tmp_path)
    ws = tmp_path / "checkout" / "tools"
    for job in range(900, 908):   # failed after a few seconds of setup each, in the driver's own checkout
        log(job, runtime="6.5s", ws=str(ws))
    d.check_self_watch()
    assert stops == [], "no live detached job of this project runs a file there"
    p.db.x("UPDATE runs SET started=? WHERE id=7", (time.time() - 3600,))
    (p.runs / "7").mkdir(parents=True, exist_ok=True)
    (p.runs / "7" / "detached.json").write_text(json.dumps([
        {"argv": ["bash", str(ws / "fullrun.sh")], "status": "running", "rc": str(tmp_path / "a.rc"), "task": 42}]))
    monkeypatch.setattr(jobstop, "running", lambda rc: True)
    p.db.x("INSERT INTO runs(id,task,role,status,dir,started) VALUES(8,42,'worker','done',?,?)",
           (str(p.runs / "8"), time.time()))
    (p.runs / "8").mkdir()
    (p.runs / "8" / "detached.json").write_text((p.runs / "7" / "detached.json").read_text())
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert stops == [], "two runs drive from that folder: whose jobs these are is unknown"
    (p.runs / "8" / "detached.json").unlink()
    d._selfwatch_at = 0.0
    d.check_self_watch()
    assert len(stops) == 1 and stops[0][1:3] == (42, "selfwatch.broker_loop"), stops
    ev = p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")
    assert len(ev) == 1 and "run 7" in ev[0]["text"] and "907" in ev[0]["text"], ev
    from ttp import brokerloop
    assert not brokerloop.names_workspace({"argv": ["bash", "/home/x.sh"]}, "/home"), "too shallow to tell"


def test_the_daemon_stops_a_task_whose_broker_jobs_keep_completing_in_a_second_with_no_work(env, monkeypatch, tmp_path):
    d, p, log, stops = _broker_world(env, monkeypatch, tmp_path)
    for job in range(900, 908):   # rc 0, but each ended in a second: nothing ran
        log(job, status="completed", runtime="1.0s")
    for job in range(910, 920):   # completed jobs that did work are not counted
        log(job, status="completed", runtime="120.0s")
    d.check_self_watch()
    assert len(stops) == 1 and stops[0][1:3] == (42, "selfwatch.broker_loop"), stops
    ev = p.db.q("SELECT * FROM events WHERE kind='selfwatch_brokerloop'")
    assert len(ev) == 1 and "8 in the last 10 min" in ev[0]["text"] and "do no work" in ev[0]["text"], ev[0]["text"]


def test_a_missing_broker_log_folder_lists_no_failures(tmp_path):
    from ttp import brokerloop
    assert brokerloop.fast_failures(tmp_path / "none", tmp_path, time.time(), 600, 5) == {}


def test_selfwatch_names_the_top_forking_parent_and_its_cgroup_in_the_unattributed_churn_line(tmp_path):
    from ttp import selfwatch
    s = dict(selfwatch.DEFAULTS)
    root = tmp_path / "proc"
    base, procs = _sw_world(tmp_path, 3)
    _sw_proc(root, 0, procs)
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, sleep=lambda _s: None)
    w.step(s, 0.0)
    other = {"TTP_PROJECT": str(tmp_path / "other")}
    procs[20] = (1, 20, 10, other)
    procs.update({20000 + i: (20, 900, 10, other) for i in range(4000)})
    procs.update({30000 + i: (21, 901, 10, other) for i in range(40)})
    procs[21] = (1, 21, 10, other)
    _sw_proc(root, 120000, procs, load="158")
    (root / "20" / "cgroup").write_text("0::/user.slice/app.slice/tt-project-demo.service\n")
    (root / "20" / "cmdline").write_bytes(b"sh\0-c\0while :; do x; done\0")
    snap = w.step(s, 30.0)
    assert snap["parent"]["pid"] == 20 and snap["parent"]["cgroup"] == "tt-project-demo"
    assert snap["parent"]["spawn_s"] >= 130 and "while :; do x; done" in snap["parent"]["cmd"]
    text = selfwatch.line(snap, 30.0)
    assert "top forking parent pid 20" in text and "tt-project-demo cgroup" in text
    assert w.step(s, 60.0)["parent"] is None, "no storm in the next sample: no parent named"


def test_the_daemon_stops_orphans_in_a_deleted_sandbox_at_once_and_forking_ones_after_two_samples(env, monkeypatch, tmp_path):
    import shutil
    from ttp import leftoverstop, selfwatch
    from ttp.daemon import Daemon
    p = make(env)
    root = _orph_world(tmp_path, p, _orph_procs(p, tmp_path))
    ended = []

    def fake_end(targets, term_s=0, group_ok=None):
        for t in targets:
            ended.append(t["pid"])
            shutil.rmtree(root / str(t["pid"]))
        return targets
    _proc_at(monkeypatch, root)
    monkeypatch.setattr(leftoverstop, "_guarded", lambda _p: {105})
    monkeypatch.setattr(leftoverstop, "end", fake_end)
    d = Daemon(p.base)
    s = dict(selfwatch.DEFAULTS)
    fast = lambda pid, rate=60.0: {"forkers": [{"pid": 999, "spawn_s": 500.0}, {"pid": pid, "spawn_s": rate}]}
    got = d._self_orphans(fast(100), {**s, "act": False}, 1000.0)
    assert ended == [] and {x["pid"] for x in got["orphans"]} == {100, 101, 103, 111, 115}, "act off: reported only"
    assert [x["pid"] for x in got["orphans_kept"]] == [107, 110], "a device user and a broker client are reported, never stopped"
    got = d._self_orphans({}, s, 1010.0)
    assert ended == [103, 115] and {x["pid"] for x in got["orphans"]} == {100, 101, 111}, "the sandbox ones go at once, even when their own project folder went with the sandbox"
    for snap in (fast(100), fast(100, 5.0), fast(100)):
        d._self_orphans(snap, s, 1020.0)
        assert ended == [103, 115], "one fast sample, or fast samples with a slow one between: not yet"
    got = d._self_orphans(fast(100), s, 1030.0)
    assert ended == [103, 115, 100] and [e["pid"] for e in got["orphans_ended"]] == [100]
    assert set(ended) <= {100, 103, 115}, "never a live job, a guarded run's child, another unit or a process outside any"
    evs = p.db.q("SELECT severity, text FROM events WHERE kind=?", (leftoverstop.ORPHAN_EVENT,))
    assert len(evs) == 2 and {e["severity"] for e in evs} == {"low"} and "daemon self-watch" in evs[0]["text"]
    line = selfwatch.line({"sampled": True, "host": {"cores": 4}, "tree": {"procs": 0, "runs": 0, "spawn_s": 0, "cpu": 0, "rss_gb": 0},
                           "orphans": got["orphans"], "orphans_kept": got["orphans_kept"], "orphans_ended": got["orphans_ended"]}, 1031.0)
    assert "orphaned process(es)" in line and "orphans left alone: pid 107" in line and "ended orphaned pid 100" in line


def test_selfwatch_lists_the_top_forkers_below_the_storm_rate_only_while_hunting_orphans(tmp_path):
    from ttp import selfwatch
    s = dict(selfwatch.DEFAULTS)
    root = tmp_path / "proc"
    base, procs = _sw_world(tmp_path, 3)
    _sw_proc(root, 0, procs)
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, sleep=lambda _s: None)
    w.step(s, 0.0)
    other = {"TTP_PROJECT": str(tmp_path / "other")}
    procs[20] = (1, 20, 10, other)
    procs.update({20000 + i: (20, 900, 10, other) for i in range(3000)})
    _sw_proc(root, 3000, procs)
    snap = w.step(s, 30.0)
    assert snap["parent"] is None and snap["forkers"] == [], "100 forks/s is under the storm rate: no burst"
    w.hunt = True
    _sw_proc(root, 6000, procs)
    snap = w.step(s, 60.0)
    procs.update({40000 + i: (20, 900, 10, other) for i in range(3000)})
    _sw_proc(root, 9000, procs)
    snap = w.step(s, 90.0)
    assert snap["forkers"] and snap["forkers"][0]["pid"] == 20 and snap["forkers"][0]["spawn_s"] >= s["orphan_spawn_s"]
    assert snap["churn"] is None, "still no unattributed-churn warning below the storm rate"
def test_selfwatch_lists_every_fast_forker_not_only_the_five_fastest(tmp_path):
    """A slower orphan still shows when more than five other parents fork faster: the daemon's two-sample
    trigger reads this list."""
    from ttp import selfwatch
    s = dict(selfwatch.DEFAULTS)
    root = tmp_path / "proc"
    base, procs = _sw_world(tmp_path, 3)
    _sw_proc(root, 0, procs)
    w = selfwatch.Watch(base, proc=root, daemon_pid=100, cores=64, sleep=lambda _s: None)
    w.step(s, 0.0)
    w.hunt = True
    other = {"TTP_PROJECT": str(tmp_path / "other")}
    for pp in range(21, 27):
        procs[pp] = (1, pp, 10, other)
        procs.update({pp * 100000 + i: (pp, 900, 10, other) for i in range(6000)})
    procs[20] = (1, 20, 10, other)
    procs.update({20000 + i: (20, 900, 10, other) for i in range(1500)})
    _sw_proc(root, 9000, procs)
    snap = w.step(s, 30.0)
    rates = {f["pid"]: f["spawn_s"] for f in snap["forkers"]}
    assert set(rates) >= set(range(20, 27)) and rates[20] < min(rates[pp] for pp in range(21, 27))


