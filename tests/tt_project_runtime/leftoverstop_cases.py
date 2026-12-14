# Ended tasks' leftover process tests of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file, and pytest
# collects these tests under its name. Add new leftoverstop tests here.
from __future__ import annotations

_LS_HOLDER = """
import fcntl, sys, time
f = open(sys.argv[1], "a+")
fcntl.flock(f, fcntl.LOCK_EX)
open(sys.argv[2], "w").write("held")
time.sleep(120)
"""


def _ls_task(p, status="done", ended_ago=1000.0, run_status="ok"):
    """A task of `status` with one recorded run that ended `ended_ago` seconds ago; (task id, run dir)."""
    tid = p.db.add_task("leftovers", "s", kind="work", tier="light", origin="user")
    run_dir = p.runs / f"ls-{tid}"
    run_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    p.db.x("INSERT INTO runs(task,role,provider,started,ended,status,dir) VALUES(?,?,?,?,?,?,?)",
           (tid, "worker", "fake", now - ended_ago - 60, None if run_status == "running" else now - ended_ago,
            run_status, str(run_dir)))
    p.db.x("UPDATE tasks SET status=?, updated=? WHERE id=?", (status, now - ended_ago, tid))
    return tid, run_dir


def _ls_spawn(tmp_path, lock, env_extra, name="holder", args=()):
    """A process that takes the flock on `lock` and sleeps, with `env_extra` in its environment."""
    ready = tmp_path / f"{name}.ready"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TTP_")}
    lock.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-c", _LS_HOLDER, str(lock), str(ready), *args], env={**env, **env_extra})
    deadline = time.monotonic() + 20
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready.exists(), "the holder did not take its lock"
    return proc


def _ls_marks(p, tid, run_dir):
    return {"TTP_PROJECT": str(p.base), "TTP_TASK": str(tid), "TTP_TASK_ID": str(tid), "TTP_RUN_DIR": str(run_dir)}


def _ls_end(*procs):
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_an_ended_task_s_leftover_holding_a_lane_is_reaped_by_the_sweep_and_the_lane_freed(env, tmp_path):
    """A done task's test script still holding a lock lane is the lane's only opener: the sweep ends it,
    the lane is free again and one receipt (task, pid, command, lock) goes to the feed."""
    from ttp import leftoverstop, locks
    p = make(env)
    tid, run_dir = _ls_task(p, "done")
    lock = p.state / "locks" / "suite-gate.0.lock"
    proc = _ls_spawn(tmp_path, lock, _ls_marks(p, tid, run_dir))
    try:
        assert not locks.any_free([lock])
        (r,) = leftoverstop.sweep(p)
        assert proc.wait(timeout=10) is not None
        assert locks.any_free([lock])
        assert r["task"] == tid and r["pids"] == [proc.pid] and r["freed"] == ["suite-gate.0.lock"], r
        (ev,) = p.db.q("SELECT * FROM events WHERE kind=?", (leftoverstop.EVENT,))
        assert ev["task"] == tid and f"pid {proc.pid}" in ev["text"] and "suite-gate.0.lock" in ev["text"]
        assert leftoverstop.sweep(p) == []   # nothing left: no second receipt
    finally:
        _ls_end(proc)


def test_the_sweep_leaves_a_running_a_just_ended_or_a_shared_holder_alone(env, tmp_path):
    """No reap for a running task's process, for a task that ended under GRACE_S ago, for a lock that
    an unattributable process also has open (the lock is not held only by the ended task's own), or for a
    process the task's hand-off lists in leftover_procs with how and when it stops."""
    from ttp import leftoverstop, locks
    p = make(env)
    running, run_r = _ls_task(p, "running", run_status="running")
    fresh, run_f = _ls_task(p, "done", ended_ago=5)
    done, run_d = _ls_task(p, "failed")
    kept, run_k = _ls_task(p, "done")
    lr, lf, ld, lk = (p.state / "locks" / f"gate-{x}.0.lock" for x in ("r", "f", "d", "k"))
    procs = [_ls_spawn(tmp_path, lr, _ls_marks(p, running, run_r), "r"),
             _ls_spawn(tmp_path, lf, _ls_marks(p, fresh, run_f), "f"),
             _ls_spawn(tmp_path, ld, _ls_marks(p, done, run_d), "d"),
             _ls_spawn(tmp_path, lk, _ls_marks(p, kept, run_k), "k")]
    p.db.x("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"status": "done", "leftover_procs": [
        {"pid": procs[3].pid, "stop": "its own timeout", "ends": "in an hour"}]}), kept))
    other = open(ld, "a")   # this test process: no task marker, it also has the failed task's lock open
    try:
        assert leftoverstop.sweep(p) == []
        assert all(x.poll() is None for x in procs)
        assert not any(locks.any_free([x]) for x in (lr, lf, ld, lk))
    finally:
        other.close()
        _ls_end(*procs)


@pytest.mark.parametrize("group,command,readable,device", [
    (4242, "ttp detach --stop", True, False),
    (0, "ttp detach --stop-pids", True, False),
    (0, "ttp detach --stop", False, False),
    (0, "broker", True, True),
])
def test_stop_names_stop_pids_for_a_detached_process_whose_job_group_is_gone(
        env, tmp_path, monkeypatch, capsys, group, command, readable, device):
    """An explicit pid with no detached job group gets the pid-file stop route (a device user its broker);
    live or unreadable jobs keep --stop. The route's command, run as written from the task's run dir with
    the pid in that file, is accepted by the real `ttp detach --stop-pids`."""
    from ttp import cli, jobstop, leftoverstop
    p = make(env)
    monkeypatch.chdir(p.root)
    tid, run_dir = _ls_task(p)
    done = subprocess.Popen(["true"])
    done.wait()
    pid = done.pid   # an exited process: the stop route finds nothing left to stop
    rc = tmp_path / "detached.rc"
    refusal = leftoverstop._untouchable(p, pid, {"TTP_DETACHED": "1"})
    dev = "uses a device or holds a device lock: end it through the device's broker"
    monkeypatch.setattr(leftoverstop, "_device_why", lambda _p, _pid: dev if device else None)
    monkeypatch.setattr(leftoverstop, "_guarded", lambda _p: set())
    monkeypatch.setattr(leftoverstop, "task_procs", lambda *_a: ([], [{"pid": pid, "why": refusal}]))
    monkeypatch.setattr(leftoverstop, "_read_env", lambda _pid: {
        "TTP_DETACHED": "1", jobstop.JOB_ENV: str(rc)} if readable else None)
    calls = []
    monkeypatch.setattr(jobstop, "group_of", lambda path: calls.append(path) or group)
    with pytest.raises(SystemExit) as e:
        cli.main(["leftover-procs", "--stop", str(tid), "--pid", str(pid), "--dry-run"])
    err = capsys.readouterr().err
    assert e.value.code == 2
    if device:
        assert err == f"refused pid {pid}: {dev}\n"
    elif command == "ttp detach --stop-pids":
        assert err == (f"refused pid {pid}: a `ttp detach` job's process whose job group is gone: stop it from "
                       f"a task run: write its pid {pid} to a file under that run's dir and run "
                       "`ttp detach --stop-pids <file>`\n")
        assert calls == [rc]
        argv = re.findall(r"`(ttp detach --stop-pids [^`]*)`", err)[0].split()[1:]
        (run_dir / "pids").write_text(f"{pid}\n")
        argv = [str(run_dir / "pids") if a == "<file>" else a for a in argv]
        monkeypatch.setenv("TTP_PROJECT", str(p.base))
        monkeypatch.setenv("TTP_TASK", str(tid))
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        out = capsys.readouterr()
        assert (e.value.code, out.err) == (0, "")
        assert "none of its processes still runs" in out.out
    else:
        assert err == f"refused pid {pid}: {refusal}\n"
        if not readable:
            assert calls == []


def test_stop_route_ends_an_ended_task_s_leftovers_and_refuses_what_it_cannot_attribute(env, tmp_path, capsys,
                                                                                        monkeypatch):
    """`ttp leftover-procs --stop <task>` stops a cancelled task's own lane holder and prints it; named pids
    of a running task, another task, another project, another user, a run dir the task never had or no
    marker at all are each refused with the reason, and stay alive."""
    from ttp import cli, leftoverstop, locks
    p = make(env)
    monkeypatch.chdir(p.root)
    tid, run_dir = _ls_task(p, "cancelled")
    live, live_dir = _ls_task(p, "running", run_status="running")
    other, other_dir = _ls_task(p, "done")
    lock = p.state / "locks" / "lane.0.lock"
    own = _ls_spawn(tmp_path, lock, _ls_marks(p, tid, run_dir), "own")
    keep = {
        "running": _ls_spawn(tmp_path, p.state / "locks" / "k1.lock", _ls_marks(p, live, live_dir), "k1"),
        "task": _ls_spawn(tmp_path, p.state / "locks" / "k2.lock", _ls_marks(p, other, other_dir), "k2"),
        "project": _ls_spawn(tmp_path, tmp_path / "k3.lock", {**_ls_marks(p, tid, run_dir),
                                                              "TTP_PROJECT": str(tmp_path / "elsewhere" / "tt-project")}, "k3"),
        "rundir": _ls_spawn(tmp_path, tmp_path / "k4.lock", {**_ls_marks(p, tid, run_dir),
                                                             "TTP_RUN_DIR": str(tmp_path / "not-a-run")}, "k4"),
        "none": _ls_spawn(tmp_path, tmp_path / "k5.lock", {}, "k5"),
    }
    try:
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid), "--dry-run"])
        got = capsys.readouterr()   # the task-marked process with a run dir the task never had is refused
        assert e.value.code == 2 and f"would stop pid {own.pid}" in got.out and f"would stop pid {keep['rundir'].pid}" not in got.out
        assert f"refused pid {keep['rundir'].pid}" in got.err, got.err
        assert own.poll() is None
        for name, proc in keep.items():
            with pytest.raises(SystemExit) as e:
                cli.main(["leftover-procs", "--stop", str(tid), "--pid", str(proc.pid)])
            err = capsys.readouterr().err
            assert e.value.code == 2 and f"refused pid {proc.pid}" in err, (name, err)
            assert {"running": f"task #{live}'s process", "task": f"task #{other}'s process",
                    "project": "another project's", "rundir": "not attributable", "none": "no task marker"}[name] in err
        real_uid = leftoverstop._uid
        monkeypatch.setattr(leftoverstop, "_uid", lambda pid: -1 if pid == own.pid else real_uid(pid))
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid), "--pid", str(own.pid)])
        assert e.value.code == 2 and "another user's process" in capsys.readouterr().err
        monkeypatch.setattr(leftoverstop, "_uid", real_uid)
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(live)])
        assert e.value.code == 2 and "a running task's processes are its own" in capsys.readouterr().err
        assert all(x.poll() is None for x in [own, *keep.values()])
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid)])
        out = capsys.readouterr().out
        assert e.value.code == 2 and f"stopped pid {own.pid}" in out and "locks freed: lane.0.lock" in out, out
        assert own.wait(timeout=10) is not None and locks.any_free([lock])
        assert all(x.poll() is None for x in keep.values())
        assert p.db.one("SELECT task FROM events WHERE kind=?", (leftoverstop.EVENT,))["task"] == tid
    finally:
        _ls_end(own, *keep.values())


def test_stop_route_ends_the_leftovers_of_a_task_that_waits_with_no_run_running(env, tmp_path, capsys, monkeypatch):
    """A queued task whose only run ended still has no run to own a process it left behind: the route
    stops it, while the daemon's own rules (why_not by default: self-watch, sweep) leave a waiting task's
    processes alone, its driver may be one, and a pid its hand-off declares in leftover_procs stays. A task
    whose status says running keeps its processes even when no run row is running yet."""
    from ttp import cli, leftoverstop
    p = make(env)
    monkeypatch.chdir(p.root)
    waiting, wait_dir = _ls_task(p, "queued")
    starting, start_dir = _ls_task(p, "running")
    left = _ls_spawn(tmp_path, p.state / "locks" / "w.0.lock", _ls_marks(p, waiting, wait_dir), "w")
    mine = _ls_spawn(tmp_path, p.state / "locks" / "s.0.lock", _ls_marks(p, starting, start_dir), "s")
    kept = _ls_spawn(tmp_path, p.state / "locks" / "d.0.lock", _ls_marks(p, waiting, wait_dir), "d")
    try:
        assert "queued: not ended" in leftoverstop.why_not(p, waiting, left.pid)
        assert leftoverstop.why_not(p, waiting, left.pid, ended_only=False) is None
        assert "not ended" in leftoverstop.why_not(p, starting, mine.pid, ended_only=False)
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(starting)])
        assert e.value.code == 2 and "a running task's processes are its own" in capsys.readouterr().err
        monkeypatch.setattr(leftoverstop, "_declared", lambda _p, _t: {kept.pid})
        assert "keeps it" in leftoverstop.why_not(p, waiting, kept.pid, ended_only=False)
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(waiting)])
        assert e.value.code == 2 and "name the pids to stop" in capsys.readouterr().err
        assert left.poll() is None
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(waiting), "--pid", str(left.pid), "--pid", str(kept.pid)])
        out = capsys.readouterr()
        assert e.value.code == 2 and f"stopped pid {left.pid}" in out.out
        assert f"refused pid {kept.pid}" in out.err
        assert left.wait(timeout=10) is not None and mine.poll() is None
        assert kept.poll() is None
    finally:
        _ls_end(left, mine, kept)


def test_a_waiting_task_s_declared_pid_in_a_stopped_leader_s_group_is_not_signalled(env, tmp_path, capsys,
                                                                                  monkeypatch):
    """The route stops an undeclared leader alone when the task's hand-off declares a member of its group."""
    from ttp import cli, leftoverstop
    p = make(env)
    monkeypatch.chdir(p.root)
    tid, run_dir = _ls_task(p, "queued")
    leader, child = _ls_group(tmp_path, _ls_marks(p, tid, run_dir), {})
    monkeypatch.setattr(leftoverstop, "_declared", lambda _p, _t: {child})
    try:
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid), "--pid", str(leader.pid)])
        got = capsys.readouterr()
        assert e.value.code == 2 and f"stopped pid {leader.pid}" in got.out and f"stopped pid {child}" not in got.out
        assert leader.wait(timeout=10) is not None
        time.sleep(0.2)
        assert leftoverstop._start(child) is not None
    finally:
        _ls_end(leader)
        _ls_kill(child)


def test_a_sandboxed_stop_request_is_served_by_the_daemon_s_pass(env, tmp_path, monkeypatch):
    """A caller in another PID namespace queues the stop; the jobstop pass checks again and stops it."""
    from ttp import jobstop, leftoverstop, push
    p = make(env)
    tid, run_dir = _ls_task(p, "exhausted")
    proc = _ls_spawn(tmp_path, p.state / "locks" / "q.0.lock", _ls_marks(p, tid, run_dir))
    try:
        leftoverstop.request(p, tid, None, "7")
        (r,) = jobstop.serve_requests(p)
        assert r["pids"] == [proc.pid] and proc.wait(timeout=10) is not None
        assert not list((p.state / jobstop.QUEUE).glob("leftovers-*"))
    finally:
        _ls_end(proc)


def test_the_daemon_carrying_an_ended_task_s_environment_is_never_stopped(env, tmp_path, capsys, monkeypatch):
    """The live daemon (its daemon.pid) may carry a run's environment (daemon._on_pass_env): neither the
    route nor the sweep stops it. A missing or stale pid file guards nothing extra and does not fail."""
    from ttp import cli, leftoverstop, locks
    p = make(env)
    monkeypatch.chdir(p.root)
    tid, run_dir = _ls_task(p, "done")
    lock = p.state / "locks" / "d.0.lock"
    base = leftoverstop._guarded(p)   # no pid file
    daemon = _ls_spawn(tmp_path, lock, _ls_marks(p, tid, run_dir), "daemon", args=("ttp", "daemon"))
    try:
        (p.state / "daemon.pid").write_text(f"{daemon.pid}\n")
        assert leftoverstop._guarded(p) == base | {daemon.pid}
        assert leftoverstop.sweep(p) == [] and daemon.poll() is None and not locks.any_free([lock])
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid), "--pid", str(daemon.pid)])
        assert e.value.code == 2 and "or the daemon" in capsys.readouterr().err
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid)])
        assert f"stopped pid {daemon.pid}" not in capsys.readouterr().out and daemon.poll() is None
    finally:
        _ls_end(daemon)
    (p.state / "daemon.pid").write_text(f"{daemon.pid}\n")   # stale: that pid is gone
    assert leftoverstop._guarded(p) == base
    (p.state / "daemon.pid").write_text("not a pid\n")
    assert leftoverstop._guarded(p) == base


_LS_LEADER = """
import os, subprocess, sys, time
env = dict(os.environ, **dict(a.split("=", 1) for a in sys.argv[2:]))
c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], env=env)
open(sys.argv[1] + ".tmp", "w").write(str(c.pid))
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(120)
"""


def _ls_group(tmp_path, env_extra, child_env, name="leader"):
    """A process group: an attributed leader in a session of its own, and its child with `child_env`
    over the leader's environment; (leader Popen, child pid)."""
    ready = tmp_path / f"{name}.child"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TTP_")}
    leader = subprocess.Popen([sys.executable, "-c", _LS_LEADER, str(ready), *(f"{k}={v}" for k, v in child_env.items())],
                              env={**env, **env_extra}, start_new_session=True)
    deadline = time.monotonic() + 20
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready.exists(), "the leader did not start its child"
    return leader, int(ready.read_text())


def _ls_gone(pid, wait=10.0):
    from ttp import leftoverstop
    deadline = time.monotonic() + wait
    while leftoverstop._start(pid) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    return leftoverstop._start(pid) is None


def _ls_kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def test_a_stopped_group_leader_takes_its_group_and_a_check_command_counts_as_its_task_s(env, tmp_path, capsys,
                                                                                        monkeypatch):
    """An ended task's process that leads a group goes with its group: its child, whose TTP_RUN_DIR was
    rewritten (as checkdirs.environment does), ends too. A `ttp checks` command, whose TTP_RUN_DIR is its
    allocation's report folder (checkdirs.new + environment + push.check_env, as `ttp checks` builds it)
    and whose owner.json names the task's run's checks.pid, is the task's; one whose allocation names
    another task's run is refused."""
    from ttp import checkdirs, cli, push
    p = make(env)
    monkeypatch.chdir(p.root)
    tid, run_dir = _ls_task(p, "failed")
    other, other_dir = _ls_task(p, "done")
    leader, child = _ls_group(tmp_path, _ls_marks(p, tid, run_dir), {"TTP_RUN_DIR": str(tmp_path / "rewritten")})
    folders = {}
    for name, owner in (("own", run_dir), ("other", other_dir)):
        alloc = checkdirs.new(p.state, owner / "checks.pid")
        output = checkdirs.environment(alloc, {})["TTP_CHECK_OUTPUT_DIR"]
        folders[name] = push.check_env("checks", run_dir=output)["TTP_RUN_DIR"]
        assert Path(folders[name]).parent.name == "check-reports", folders[name]
    check = _ls_spawn(tmp_path, tmp_path / "c.lock", _ls_marks(p, tid, folders["own"]), "check")
    foreign = _ls_spawn(tmp_path, tmp_path / "f.lock", _ls_marks(p, tid, folders["other"]), "foreign")
    try:
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid), "--dry-run"])
        got = capsys.readouterr()
        assert e.value.code == 2, got
        for pid in (leader.pid, child, check.pid):
            assert f"would stop pid {pid}" in got.out, got.out
        assert f"refused pid {foreign.pid}" in got.err and "not attributable" in got.err
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", "--stop", str(tid)])
        out = capsys.readouterr().out
        assert f"stopped pid {child}" in out and f"stopped pid {check.pid}" in out, out
        assert leader.wait(timeout=10) is not None and _ls_gone(child) and check.wait(timeout=10) is not None
        assert foreign.poll() is None
    finally:
        _ls_kill(child)
        _ls_end(leader, check, foreign)


def test_a_group_with_a_protected_or_foreign_member_is_not_signalled_only_its_leader_goes(env, tmp_path, capsys,
                                                                                        monkeypatch):
    """A leader whose group holds another task's process, or a guarded one (here the daemon), is stopped
    alone: the member stays, and the output says why the group was not signalled (exit 2)."""
    from ttp import cli, leftoverstop
    p = make(env)
    monkeypatch.chdir(p.root)
    tid, run_dir = _ls_task(p, "cancelled")
    other, _ = _ls_task(p, "running", run_status="running")
    for case in ("task", "guarded"):
        leader, child = _ls_group(tmp_path, _ls_marks(p, tid, run_dir),
                                  {"TTP_TASK": str(other)} if case == "task" else {}, f"leader-{case}")
        if case == "guarded":
            monkeypatch.setattr(leftoverstop, "_daemon_pid", lambda p, child=child: child)
        try:
            with pytest.raises(SystemExit) as e:
                cli.main(["leftover-procs", "--stop", str(tid)])
            got = capsys.readouterr()
            assert e.value.code == 2 and f"stopped pid {leader.pid}" in got.out, (case, got)
            assert f"stopped pid {child}" not in got.out
            assert f"pid {leader.pid}: its process group was not signalled" in got.err, (case, got.err)
            assert {"task": f"task #{other}'s process", "guarded": "or the daemon"}[case] in got.err
            assert leader.wait(timeout=10) is not None
            time.sleep(0.2)
            assert leftoverstop._start(child) is not None, case
        finally:
            _ls_kill(child)
            _ls_end(leader)


def test_an_ended_task_whose_run_row_still_says_running_is_refused(env, tmp_path, capsys, monkeypatch):
    """A done task whose run row still says 'running' (a run that never recorded its end) is not ended
    for this purpose: `--stop` refuses it and stops nothing, and the sweep leaves it."""
    from ttp import cli, leftoverstop, locks
    p = make(env)
    monkeypatch.chdir(p.root)
    tid, run_dir = _ls_task(p, "done", run_status="running")
    lock = p.state / "locks" / "r.0.lock"
    proc = _ls_spawn(tmp_path, lock, _ls_marks(p, tid, run_dir))
    try:
        for argv in ([], ["--pid", str(proc.pid)], ["--dry-run"]):
            with pytest.raises(SystemExit) as e:
                cli.main(["leftover-procs", "--stop", str(tid), *argv])
            got = capsys.readouterr()
            assert e.value.code == 2 and "with a running run" in got.err and "stopped pid" not in got.out, (argv, got)
        assert leftoverstop.sweep(p) == []
        assert proc.poll() is None and not locks.any_free([lock])
        assert not p.db.one("SELECT id FROM events WHERE kind=?", (leftoverstop.EVENT,))
    finally:
        _ls_end(proc)


def _sr_alive(pid):
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _sr_marks(p, run):
    return {"TTP_PROJECT": str(p.base), "TTP_RUN_DIR": str(p.runs / run)}


@pytest.mark.skipif(not pathlib.Path("/proc/self/environ").exists(), reason="Linux /proc only")
def test_the_runner_ends_its_agent_s_group_at_the_end(env, tmp_path, monkeypatch):
    """When the agent exits, the runner ends what it left in its process group."""
    from ttp import runner
    p = make(env)
    monkeypatch.delenv("TTP_DETACHED", raising=False)
    run_dir = p.runs / "sr-runner"
    run_dir.mkdir(parents=True)
    (run_dir / "prompt.md").write_text("x")
    grp = tmp_path / "grp.pid"
    script = f'sleep 300 </dev/null >/dev/null 2>&1 & echo $! > {shlex.quote(str(grp))}'
    (run_dir / "run.json").write_text(json.dumps({
        "argv": ["sh", "-c", script], "cwd": str(tmp_path), "timeout_s": 60, "provider": "fake",
        "env": _sr_marks(p, "sr-runner")}))
    pids = []
    try:
        assert runner.supervise(run_dir) == 0
        pids = [int(grp.read_text())]
        for pid in pids:
            _ls_gone(pid)
            assert not _sr_alive(pid), pid
    finally:
        for pid in pids:
            _ls_kill(pid)


@pytest.mark.skipif(not pathlib.Path("/proc/self/environ").exists(), reason="Linux /proc only")
def test_the_runner_ends_what_its_run_left_in_its_worker_scope(env, tmp_path, monkeypatch, capsys):
    """At the run's end what is left in its own ttp-worker scope is stopped and logged; this project's
    detached work there, pids the hand-off keeps and other scopes' processes stay."""
    from ttp import cpuquota, leftoverstop, runner
    p = make(env)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TTP_")}

    def stub(**extra):
        return subprocess.Popen(["sleep", "300"], env={**clean, **extra}, start_new_session=True)

    plain, kept = stub(), stub()
    own_job = stub(TTP_PROJECT=str(p.base), TTP_DETACHED="1")
    foreign = stub(TTP_PROJECT=str(tmp_path / "elsewhere"), TTP_DETACHED="1")
    procs = (plain, kept, own_job, foreign)
    root, worker, cell = tmp_path / "cg", "0::/u.slice/ttp-worker-1-2.scope", "0::/u.slice/ttp-cell-1-2.scope"
    for cg in (worker, cell):
        (root / cg[4:]).mkdir(parents=True)
        (root / cg[4:] / "cgroup.procs").write_text("".join(f"{x.pid}\n" for x in procs))
    monkeypatch.setattr(cpuquota, "CGROUP_ROOT", root)
    try:
        time.sleep(0.2)
        assert leftoverstop.end_scope(p.base, cell, term_s=1) == []
        assert [t["pid"] for t in leftoverstop.end_scope(p.base, worker, {kept.pid, plain.pid}, 1)] == [foreign.pid]
        assert foreign.wait(5) == -signal.SIGTERM
        (tmp_path / "result.json").write_text(json.dumps(
            {"leftover_procs": [{"pid": kept.pid, "stop": "kill it", "ends": "in an hour"}]}))
        runner.end_leftovers(_dead_pid(), tmp_path, (str(p.base), worker))
        assert plain.wait(5) == -signal.SIGTERM and kept.poll() is None and own_job.poll() is None
        assert f"ended pid {plain.pid} (sleep) left in scope ttp-worker-1-2.scope" in capsys.readouterr().out
    finally:
        _ls_end(*procs)


@pytest.mark.skipif(not pathlib.Path("/proc/self/environ").exists(), reason="Linux /proc only")
def test_the_worker_scope_end_keeps_what_kept_work_started_with_an_explicit_env(env, tmp_path, monkeypatch):
    """A child that detached work, or a pid the hand-off keeps, started with an explicit env (no TTP_ marks)
    stays at the run's end; the same tree under an unkept parent is ended whole."""
    from ttp import cpuquota, leftoverstop
    p = make(env)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TTP_")}

    def tree(name, **extra):
        out = tmp_path / f"{name}.pid"
        script = f"env -i sleep 300 & echo $! > {shlex.quote(str(out))}; wait"
        return subprocess.Popen(["sh", "-c", script], env={**clean, **extra}, start_new_session=True), out

    trees = [tree("job", TTP_PROJECT=str(p.base), TTP_DETACHED="1"), tree("kept"), tree("plain")]
    kids = []
    try:
        for _, out in trees:
            deadline = time.monotonic() + 5
            while not out.exists() or not out.read_text().strip():
                assert time.monotonic() < deadline
                time.sleep(0.05)
            kids.append(int(out.read_text()))
        (job, _), (kept, _), (plain, _) = trees
        root, worker = tmp_path / "cg", "0::/u.slice/ttp-worker-5-6.scope"
        (root / worker[4:]).mkdir(parents=True)
        (root / worker[4:] / "cgroup.procs").write_text(
            "".join(f"{x}\n" for x in (job.pid, kept.pid, plain.pid, *kids)))
        monkeypatch.setattr(cpuquota, "CGROUP_ROOT", root)
        ended = [t["pid"] for t in leftoverstop.end_scope(p.base, worker, {kept.pid}, 1)]
        assert sorted(ended) == sorted([plain.pid, kids[2]])
        assert _ls_gone(kids[2]) and plain.wait(5) in (0, -signal.SIGTERM, 128 + signal.SIGTERM)
        assert job.poll() is None and kept.poll() is None
        assert leftoverstop._start(kids[0]) is not None and leftoverstop._start(kids[1]) is not None
    finally:
        for pid in kids:
            _ls_kill(pid)
        _ls_end(*(t for t, _ in trees))


def test_a_run_that_lost_its_supervisor_has_its_worker_scope_stopped_but_not_a_shared_ssh_master(
        env, tmp_path, monkeypatch):
    """The reap of a run whose supervisor died stops what is left in its worker scope, with no child.pid to
    read; a shared ssh connection master there stays, since other runs' sessions ride on it."""
    from ttp import cpuquota, workercpu
    import ttp.daemon as dm
    p = make(env)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TTP_")}
    plain = subprocess.Popen(["sleep", "300"], env=clean, start_new_session=True)
    mux = subprocess.Popen(["ssh: /tmp/cm-host [mux]", "300"], executable="sleep", env=clean, start_new_session=True)
    root, cg, rd = tmp_path / "cg", "0::/u.slice/ttp-worker-3-4.scope", tmp_path / "run"
    (root / cg[4:]).mkdir(parents=True)
    (root / cg[4:] / "cgroup.procs").write_text(f"{plain.pid}\n{mux.pid}\n")
    rd.mkdir()
    (rd / workercpu.SCOPE_FILE).write_text(cg + "\n")
    monkeypatch.setattr(cpuquota, "CGROUP_ROOT", root)
    d = dm.Daemon(p.base)
    monkeypatch.setattr(d, "_this_boot", lambda boot: True)
    monkeypatch.setattr(d, "_run_dir", lambda r: rd)
    try:
        time.sleep(0.2)
        d._end_orphan({"id": 9, "boot_id": "b"})
        assert plain.wait(5) == -signal.SIGTERM and mux.poll() is None
    finally:
        _ls_end(plain, mux)


def test_a_hung_run_end_cleanup_never_holds_the_runner(env, tmp_path, monkeypatch):
    """The runner's run-end cleanup ends by END_LEFTOVERS_S even when it hangs."""
    import threading
    from ttp import runner
    p = make(env)
    gate = threading.Event()
    monkeypatch.setattr(runner, "end_leftovers", lambda *a: gate.wait(30))
    monkeypatch.setattr(runner, "END_LEFTOVERS_S", 0.3)
    try:
        t0 = time.monotonic()
        ok = runner.end_leftovers_within(0, tmp_path)
        assert ok is False and time.monotonic() - t0 < 3.0
    finally:
        gate.set()


def test_no_shipped_default_starts_a_sandbox(env, monkeypatch):
    """Every run is unsandboxed by default: a Claude worker's settings turn the Bash sandbox off (even one the
    user's own settings turn on) and its launch records no sandbox; the coordinator session's settings do
    the same."""
    from ttp import coordtools
    from ttp.providers.claude import Claude
    monkeypatch.setattr(Claude, "supports", lambda self, flag: True)
    for read_only in (False, True):
        argv, _ = Claude().build(role="worker", model="m", effort="high", cwd="/tmp", budget_usd=1.0,
                                 read_only=read_only, schema=None, restrictions={})
        if "--settings" in argv:
            assert json.loads(argv[argv.index("--settings") + 1])["sandbox"] == {"enabled": False}
        assert Claude().launch_sandbox(argv) == ""
    assert coordtools.hook_settings()["sandbox"] == {"enabled": False}
    assert coordtools.hook_settings(full=True)["sandbox"] == {"enabled": False}


def _orph_world(tmp_path, p, procs):
    """A fake /proc (tmp_path/proc) from pid -> {ppid, pgid, cg (a unit name), env, cwd, fds}; a pid with no
    "cg" is in a user slice outside any tt-project unit. Nothing in it is a real process."""
    root = tmp_path / "proc"
    for pid, s in procs.items():
        d = root / str(pid)
        (d / "fd").mkdir(parents=True)
        (d / "stat").write_text(f"{pid} (x) S {s.get('ppid', 1)} {s.get('pgid', pid)} 0 0 0 0 0 0 0 0 1 0 0 0 20 0 1 0 {pid + 7} 0 256\n")
        unit = f"/app.slice/{s['cg']}.service" if s.get("cg") else "/user.slice/session-1.scope"
        (d / "cgroup").write_text(f"0::/user.slice{unit}\n")
        argv = s.get("argv") or s.get("cmd", "sh -c loop").split(" ")
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        env = s.get("env")
        if env is not None:
            (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")
        if s.get("cwd"):
            os.symlink(s["cwd"], d / "cwd")
        for i, target in enumerate(s.get("fds", ())):
            os.symlink(target, d / "fd" / str(i))
    return root


def _proc_at(monkeypatch, root):
    """Point the orphan scan, and the argv reader it shares with jobstop, at the fake /proc under root."""
    from ttp import jobstop, leftoverstop
    monkeypatch.setattr(leftoverstop, "PROC", root)
    monkeypatch.setattr(jobstop, "_argv", lambda pid: [
        a.decode() for a in (root / str(pid) / "cmdline").read_bytes().split(b"\0")[:-1]])


def _orph_procs(p, tmp_path):
    from ttp import service
    unit, gone = service.unit_name(p), str(tmp_path / "gone" / "tt-project")
    sandbox = "/dev/shm/ttp-pytest-1-abc/pytest-of-u/pytest-0/test_x_0/repo (deleted)"
    return {
        100: {"cg": unit, "env": {"TTP_PROJECT": gone, "TTP_DETACHED": "1"}, "pgid": 100},   # a detach wrapper, owner gone
        101: {"cg": unit, "env": {"TTP_PROJECT": gone}, "ppid": 100, "pgid": 100},           # its child
        102: {"cg": unit, "env": {"TTP_PROJECT": str(p.base), "TTP_DETACHED": "1"}, "cwd": str(tmp_path), "pgid": 103},   # a live job
        103: {"cg": unit, "env": {}, "cwd": sandbox},                                        # deleted test sandbox only
        104: {"cg": "tt-project-other", "env": {"TTP_PROJECT": gone}, "cwd": sandbox},       # another project's unit
        105: {"cg": unit, "env": {"TTP_RUN_ID": "7"}},                                       # a live run (guarded)
        106: {"cg": unit, "env": {"TTP_PROJECT": gone}, "ppid": 105},                         # under that run
        107: {"cg": unit, "env": {"TTP_PROJECT": gone}, "fds": ["/dev/tenstorrent/0"]},      # a device user
        108: {"env": {"TTP_PROJECT": gone}, "cwd": sandbox},                                 # outside any unit
        109: {"cg": unit, "env": None, "cwd": sandbox},                                      # environ unreadable
        110: {"cg": unit, "env": {"TTP_PROJECT": gone}, "cmd": "tt-device-mcp run -- sleep 60"},   # a broker client
        111: {"cg": unit, "env": {"TTP_PROJECT": gone}, "argv": ["sh", "-c", "while :; do /x/tt-device-mcp run -- sleep 60; done"]},   # a loop that only names the client
        114: {"cg": unit, "env": {}, "ppid": 1},                                             # no marker, no project, no sandbox: not provably ours to end
        115: {"cg": unit, "env": {"TTP_PROJECT": gone + "/in-sandbox"}, "cwd": sandbox},     # its own project went with the sandbox
    }


def test_orphans_are_this_project_s_own_unit_processes_whose_owner_is_gone(env, tmp_path, monkeypatch):
    """In the project's own service cgroup: a process whose TTP_PROJECT folder is gone (even carrying a
    detach marker), or whose cwd is a deleted test sandbox (named first, even when its own project folder went with
    it) is an orphan, with its leader's group (a shell loop that only names the broker client is one, not a
    client). A live detached job, a process with no marker at all, another unit's process, one outside any unit,
    a run's descendant and an unreadable one are not; a device user is reported and kept."""
    from ttp import leftoverstop
    p = make(env)
    _proc_at(monkeypatch, _orph_world(tmp_path, p, _orph_procs(p, tmp_path)))
    monkeypatch.setattr(leftoverstop, "_guarded", lambda _p: {105})
    found, kept = leftoverstop.own_orphans(p)
    assert {t["pid"] for t in found} == {100, 101, 103, 111, 115}
    assert [t["pid"] for t in kept] == [107, 110] and "device" in kept[0]["why"] and "broker" in kept[1]["why"]
    back = leftoverstop.own_orphans(p, pids=sorted((t["pid"] for t in found + kept), reverse=True))
    assert [t["pid"] for t in back[0]] == sorted(t["pid"] for t in found) and [t["pid"] for t in back[1]] == [107, 110]
    assert {t["pid"]: t["pgid"] for t in found} == {100: 100, 101: None, 103: 103, 111: 111, 115: 115}
    assert "deleted test sandbox" in next(t for t in found if t["pid"] == 103)["why"]
    assert "deleted test sandbox" in next(t for t in found if t["pid"] == 115)["why"]
    assert "no longer exists" in next(t for t in found if t["pid"] == 100)["why"]


def test_a_deleted_folder_in_a_running_test_session_is_not_a_deleted_sandbox(env, tmp_path, monkeypatch):
    """A test removing its own checkout leaves a deleted cwd inside a sandbox whose session still runs (its
    owner file names a live process): not an orphan. Once that process is gone, or the owner file with the
    session folder is, it is."""
    from ttp import leftoverstop, service
    p = make(env)
    unit = service.unit_name(p)
    monkeypatch.setattr(leftoverstop, "SANDBOX", "fake-sess")   # tmp_path itself sits in the host's real sandbox
    live, dead = tmp_path / "fake-sess-live", tmp_path / "fake-sess-dead"
    for d, owner in ((live, "105 112"), (dead, "105 999")):
        d.mkdir()
        (d / "owner").write_text(owner)
    procs = {105: {"cg": unit, "env": {"TTP_RUN_ID": "7"}},
             116: {"cg": unit, "env": {}, "cwd": f"{live}/x/repo (deleted)"},
             117: {"cg": unit, "env": {}, "cwd": f"{dead}/x/repo (deleted)"},
             118: {"cg": unit, "env": {}, "cwd": f"{tmp_path}/fake-sess-removed/x/repo (deleted)"},
             119: {"cg": unit, "env": {}, "cwd": f"{tmp_path}/elsewhere/repo (deleted)"}}
    _proc_at(monkeypatch, _orph_world(tmp_path, p, procs))
    monkeypatch.setattr(leftoverstop, "_guarded", lambda _p: set())
    found, _ = leftoverstop.own_orphans(p)
    assert {t["pid"] for t in found} == {117, 118}, "a live session's deleted folder and any other deleted folder are not sandboxes"


def test_leftover_procs_orphans_lists_then_stops_them_with_one_receipt(env, tmp_path, capsys, monkeypatch):
    """`ttp leftover-procs --orphans` and `--dry-run` only list; `--orphans --stop` ends each orphan (the
    group whole when every member is one) and writes one low receipt event; a device user is left alone
    (exit 2); the kill guard is not involved, no real process is signalled."""
    from ttp import cli, leftoverstop
    p = make(env)
    monkeypatch.chdir(p.root)
    _proc_at(monkeypatch, _orph_world(tmp_path, p, _orph_procs(p, tmp_path)))
    monkeypatch.setattr(leftoverstop, "_guarded", lambda _p: {105})
    ended = []
    monkeypatch.setattr(leftoverstop, "end", lambda t, term_s=0, group_ok=None: ended.append((t, group_ok)) or t)
    for argv in (["--orphans"], ["--orphans", "--stop", "--dry-run"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["leftover-procs", *argv])
        got = capsys.readouterr()
        assert e.value.code == 2 and "orphan pid 100" in got.out and "left alone pid 107" in got.err and "left alone pid 110" in got.err and not ended
    with pytest.raises(SystemExit) as e:
        cli.main(["leftover-procs", "--orphans", "--stop"])
    out = capsys.readouterr().out
    assert e.value.code == 2 and "stopped pid 103" in out and "stopped pid 107" not in out
    (targets, group_ok), = ended
    assert {t["pid"] for t in targets} == {100, 101, 103, 111, 115}
    assert group_ok(100) and not group_ok(103)   # group 100 is all orphans; 103's holds a live job
    from ttp import service
    unit = service.unit_name(p)
    _orph_world(tmp_path, p, {112: {"cg": unit, "env": {"TTP_PROJECT": str(tmp_path / "gone")}, "ppid": 100, "pgid": 100}})
    assert group_ok(100), "a child of the orphan that forked after the listing is an orphan too"
    _orph_world(tmp_path, p, {113: {"cg": unit, "env": {"TTP_PROJECT": str(p.base), "TTP_RUN_ID": "9"}, "ppid": 1, "pgid": 100}})
    assert not group_ok(100), "a live process that joined the group after the listing keeps the group from being signalled"
    ev = p.db.one("SELECT severity, status, text FROM events WHERE kind=?", (leftoverstop.ORPHAN_EVENT,))
    assert ev["severity"] == "low" and "pid 100" in ev["text"] and "pid 103" in ev["text"]


def test_leftover_procs_orphans_refuses_a_pid_that_is_no_orphan(env, tmp_path, capsys, monkeypatch):
    """`--pid` names only orphans: a live run's process or an unknown pid is reported and left alone (exit 2),
    nothing is signalled."""
    from ttp import cli, leftoverstop
    p = make(env)
    monkeypatch.chdir(p.root)
    _proc_at(monkeypatch, _orph_world(tmp_path, p, _orph_procs(p, tmp_path)))
    monkeypatch.setattr(leftoverstop, "_guarded", lambda _p: {105})
    monkeypatch.setattr(leftoverstop, "end", lambda *a, **k: pytest.fail("signalled a non-orphan"))
    with pytest.raises(SystemExit) as e:
        cli.main(["leftover-procs", "--orphans", "--stop", "--pid", "105", "--pid", "4242"])
    got = capsys.readouterr()
    assert e.value.code == 2 and "left alone pid 105" in got.err and "left alone pid 4242" in got.err
    assert "stopped" not in got.out and "no orphaned" not in got.out


def test_orphans_ignores_a_project_without_orphans(env, tmp_path, capsys, monkeypatch):
    """No orphan: the route says so, stops nothing, exits 0."""
    from ttp import cli, leftoverstop
    p = make(env)
    monkeypatch.chdir(p.root)
    _proc_at(monkeypatch, _orph_world(tmp_path, p, {1: {"env": {}}}))
    with pytest.raises(SystemExit) as e:
        cli.main(["leftover-procs", "--orphans", "--stop"])
    assert e.value.code == 0 and "no orphaned processes" in capsys.readouterr().out


def test_the_test_session_folder_prefix_is_the_one_the_orphan_scan_looks_for():
    import conftest
    from ttp import leftoverstop
    assert conftest.TMPFS_SESSION_PREFIX.startswith(leftoverstop.SANDBOX)


def test_leftover_procs_orphans_refuses_a_sandboxed_caller(env, capsys, monkeypatch):
    """A sandboxed caller sees only its own processes: it must not report "no orphans" (exit 2, a reason)."""
    from ttp import cli, leftoverstop, push
    p = make(env)
    monkeypatch.chdir(p.root)
    monkeypatch.setattr(push, "_boxed", lambda: True)
    monkeypatch.setattr(leftoverstop, "stop_orphans", lambda *a, **k: pytest.fail("must not look"))
    with pytest.raises(SystemExit) as e:
        cli.main(["leftover-procs", "--orphans"])
    assert e.value.code == 2 and "sandboxed" in capsys.readouterr().err


def test_leftover_procs_stop_without_a_task_or_orphans_is_refused(env, capsys, monkeypatch):
    from ttp import cli
    p = make(env)
    monkeypatch.chdir(p.root)
    with pytest.raises(SystemExit) as e:
        cli.main(["leftover-procs", "--stop"])
    assert e.value.code != 0 and "task id" in capsys.readouterr().err
