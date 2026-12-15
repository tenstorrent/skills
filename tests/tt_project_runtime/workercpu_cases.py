# The CPU ceiling of worker runs and their commands (workercpu.py), run by tests/test_tt_project_runtime.py
# in its own namespace (see _include_cases there): helpers, fixtures and imports come from that file.
# Fake systemd-run/systemctl and a fake cgroup tree only: nothing here touches the real systemd.
from __future__ import annotations


def _fake_scope(tmp_path, monkeypatch, show_rc=0, controllers="cpu memory pids"):
    """PATH with the fake systemctl and systemd-run of cpuquota_cases and a cgroup tree holding `controllers`."""
    from ttp import cpuquota, workercpu
    d, log = _quota_bin(tmp_path, show_rc)
    root = tmp_path / "cgroup"
    (root / "fake.service").mkdir(parents=True, exist_ok=True)
    (root / "fake.service" / "cgroup.controllers").write_text(controllers + "\n")
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(cpuquota, "CGROUP_ROOT", root)
    monkeypatch.delenv(cpuquota.GROUP_ENV, raising=False)
    monkeypatch.setattr(workercpu, "_probe", (0.0, None))
    monkeypatch.setattr(workercpu, "_slice_set", None)
    return log


def test_the_cpu_ceiling_setting_is_the_projects_own_else_the_rollout_default():
    from ttp import workercpu
    assert [workercpu.pct_of(v) for v in (False, 0, 1, 0.4, 37.9, 100)] == [0, 0, 1, 1, 37, 100]
    assert [workercpu.pct_of(v) for v in (True, "50", -1, 101, None)] == [None] * 5
    assert workercpu.problem(25) is None and workercpu.problem(False) is None
    assert "not a number 0-100" in workercpu.problem("half") and "no ceiling is used" in workercpu.problem(150)
    own = lambda v: {"runner": {"cpu_ceiling_pct": v}}   # noqa: E731
    assert workercpu.setting(own(30), "x") == 30 and workercpu.setting(own(0), "x") == 0
    assert workercpu.setting(own(False), "x") == 0 and workercpu.setting(own("junk"), "x") == 0
    assert workercpu.setting({}, "x") == 0 and workercpu.setting(None, "x") == 0, "off until a ring arms it"


def test_the_rollout_flag_arms_the_default_ceiling_and_a_project_value_still_wins(env, capsys):
    from ttp import cli, rollout, workercpu
    assert rollout.FLAGS[workercpu.FLAG]["key"] == "runner.cpu_ceiling_pct"
    for argv in (["ring", "canary", "0"], ["set", workercpu.FLAG, "0"]):
        with pytest.raises(SystemExit):
            cli.main(["rollout", *argv])
    assert workercpu.setting({}, "canary") == workercpu.DEFAULT_PCT, "armed: the default"
    assert workercpu.setting({"runner": {"cpu_ceiling_pct": 20}}, "canary") == 20
    assert workercpu.setting({"runner": {"cpu_ceiling_pct": 0}}, "canary") == 0, "its own 0 stays off"
    with pytest.raises(SystemExit):
        cli.main(["rollout", "ring", "later", "2"])
    assert workercpu.setting({}, "later") == 0, "a project in a later ring waits for it"


def test_a_ceiling_scope_carries_a_quota_and_a_low_weight_or_the_command_runs_as_it_was(env, tmp_path, monkeypatch):
    from ttp import cpuquota, workercpu
    monkeypatch.setattr(workercpu, "_cpus", lambda: 32)
    log = _fake_scope(tmp_path, monkeypatch)
    argv, label = workercpu.wrap(["pytest", "-q"], 50, "ttp-x-1")
    opts = workercpu.scoped(argv)
    assert opts[:4] == ["--user", "--scope", "--quiet", "--collect"] and workercpu.scoped(["pytest"]) is None
    assert "--unit=ttp-x-1.scope" in opts and argv[-2:] == ["pytest", "-q"]
    assert "CPUQuota=1600%" in opts and f"CPUWeight={workercpu.WEIGHT}" in opts and workercpu.WEIGHT < 100
    assert label == "50% of 32 cores (CPUQuota=1600%, CPUWeight=20; all workers 85% of the cores)"
    assert "--slice=ttpworkers.slice" in opts and "set-property --runtime ttpworkers.slice CPUQuota=2720% CPUWeight=20" in log.read_text()
    assert workercpu.scoped(workercpu.wrap(["a"], 1, "n")[0]).count("CPUQuota=100%") == 1, "never below one core"
    # no ceiling: off, already in a check quota group, no cpu controller, no systemd --user manager
    assert workercpu.wrap(["a"], 0, "n") == (["a"], "no CPU ceiling (runner.cpu_ceiling_pct is off)")
    monkeypatch.setenv(cpuquota.GROUP_ENV, "g")
    assert workercpu.wrap(["a"], 50, "n")[0] == ["a"]
    monkeypatch.delenv(cpuquota.GROUP_ENV)
    for kw, why in (({"controllers": "memory pids"}, "cpu controller is not delegated"), ({"show_rc": 1}, "no systemd --user manager")):
        _fake_scope(tmp_path, monkeypatch, **kw)
        argv, label = workercpu.wrap(["a"], 50, "n")
        assert argv == ["a"] and label.startswith("no CPU ceiling (") and why in label and label.endswith("lowest CPU priority (nice 19)")
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    monkeypatch.setattr(workercpu, "_probe", (0.0, None))
    assert workercpu.wrap(["a"], 50, "n")[0] == ["a"], "macOS and bare hosts: as before, never an error"


def test_a_worker_run_goes_in_a_ceiling_scope_records_it_and_never_fails_for_the_lack_of_one(env, tmp_path, monkeypatch):
    from ttp import runner, workercpu
    log = _fake_scope(tmp_path, monkeypatch)
    for pct, ctl, fails in ((40, "cpu memory pids", False), (40, "memory pids", False), (40, "cpu", True), (0, "cpu", False)):
        _fake_scope(tmp_path, monkeypatch, controllers=ctl)
        if fails:
            _failing_systemd_run(tmp_path, monkeypatch)
        run_dir = tmp_path / f"run{pct}{len(ctl)}"
        run_dir.mkdir()
        (run_dir / "prompt.md").write_text("x")
        code = ("import os; print('ceiling', os.environ.get('TTP_WORKER_CPU'), os.environ.get('TTP_CPU_LABEL'), "
                "os.environ.get('TTP_CGROUP') == open('/proc/self/cgroup').read().strip())")
        (run_dir / "run.json").write_text(json.dumps({
            "argv": [sys.executable, "-c", code], "env": {"PATH": os.environ["PATH"]}, "cwd": str(tmp_path),
            "timeout_s": 30, "stall_s": 30, "provider": "fake", "cpu_ceiling_pct": pct, "nice": 5}))
        kept = []
        monkeypatch.setattr(workercpu, "keep_low", lambda child, nice, label=None: kept.append((nice, label)))
        runner.supervise(run_dir)
        ex = json.loads((run_dir / "exit.json").read_text())
        assert ex["rc"] == 0, "the run itself never fails for the ceiling"
        label = (run_dir / workercpu.LABEL_FILE).read_text() if pct else ""
        out = (run_dir / "output.jsonl").read_text()
        if not pct:
            assert not (run_dir / workercpu.LABEL_FILE).exists() and "ceiling None" in out and kept == [], "off: no line"
        elif "cpu memory" in ctl:
            assert "CPUQuota=" in label and "ceiling 40 None" in out
            assert kept == [(workercpu.LOW_NICE, run_dir / workercpu.LABEL_FILE)], "its sessions, should the scope not start"
        elif fails:
            assert label.startswith("no CPU ceiling (a systemd-run scope did not start (systemd-run exited 1))")
            assert "ceiling None None" in out, "a scope that did not start: the run is not marked as ceilinged"
        else:
            assert label.startswith("no CPU ceiling") and "ceiling None None" in out
            assert kept == [(workercpu.LOW_NICE, None)], "no scope: the run and its sessions at the lowest priority"
    assert "CPUWeight=20" in log.with_suffix(".log.run").read_text()


def test_a_runs_cpu_line_shows_in_the_run_view_and_in_status(env, tmp_path):
    from ttp import runwatch
    text = runwatch.text({"runs": {"1": {"run": 1, "task": 5, "role": "worker", "provider": "fake",
                                         "cpu": "50% of 8 cores (CPUQuota=400%, CPUWeight=20)"}}})
    assert "  cpu: 50% of 8 cores (CPUQuota=400%, CPUWeight=20)" in text


def test_detached_jobs_get_the_projects_ceiling_unless_a_ceilinged_run_holds_it(env, tmp_path, monkeypatch):
    from ttp import project, workercpu
    _fake_scope(tmp_path, monkeypatch)
    monkeypatch.setattr(workercpu, "_cpus", lambda: 8)

    class Fake:
        def __init__(self, name):
            self.name = name

        def raw_config(self):
            return {"runner": {"cpu_ceiling_pct": 25}}
    monkeypatch.setattr(project, "Project", Fake)
    argv = ["make", "test"]
    assert workercpu.for_command(argv, {}) == argv, "no project in the environment: untouched"
    assert workercpu.for_command(argv, {"TTP_PROJECT": "x", workercpu.ENV: "25"}) == argv
    env = {"TTP_PROJECT": "x"}
    got = workercpu.for_command(argv, env)
    assert workercpu.scoped(got)[:2] == ["--user", "--scope"] and "CPUQuota=200%" in workercpu.scoped(got) and got[-2:] == argv
    assert env[workercpu.ENV] == "25", "the job's own checks and jobs stay in its scope"
    assert any(a.startswith("--unit=ttp-job-") for a in workercpu.scoped(got))
    monkeypatch.setattr(Fake, "raw_config", lambda self: 1 / 0)
    env = {"TTP_PROJECT": "x", "TTP_CGROUP": "0::/user.slice/user-1.slice/user@1.service/app.slice/run.scope"}
    assert workercpu.for_command(argv, env) == argv, "an unreadable config leaves the command as it is"
    assert env == {"TTP_PROJECT": "x", "TTP_CGROUP": "0::/user.slice/user-1.slice/user@1.service/app.slice/run.scope"}


def test_a_detached_job_in_its_own_ceiling_scope_is_not_boxed_inside_it(env, tmp_path, monkeypatch):
    """A job for_command puts in a scope of its own runs there, not in its run's cgroup: TTP_CGROUP names
    that scope, so push._boxed() inside it is false and its own detached jobs and pushes start in place."""
    from ttp import project, push, workercpu
    _fake_scope(tmp_path, monkeypatch)
    monkeypatch.setattr(project, "Project", lambda name: type("P", (), {"name": name, "raw_config": lambda self: {
        "runner": {"cpu_ceiling_pct": 25}}})())
    run_cg = "0::/user.slice/user-1.slice/user@1.service/app.slice/tt-project-x.service"
    job_env = {"TTP_PROJECT": "x", "TTP_CGROUP": run_cg}
    opts = workercpu.scoped(workercpu.for_command(["make"], job_env))
    unit = next(a[len("--unit="):-len(".scope")] for a in opts if a.startswith("--unit="))
    inside = workercpu.scope_cgroup(run_cg, unit, f"--slice={workercpu.SLICE}" in opts)
    assert job_env["TTP_CGROUP"] == inside and inside.endswith(f"/{unit}.scope")
    monkeypatch.setattr(push, "cgroup", lambda: inside)
    monkeypatch.delenv("TTP_PIDNS", raising=False)
    monkeypatch.setenv("TTP_CGROUP", job_env["TTP_CGROUP"])
    assert not push._boxed(), "inside its own scope the job is not boxed"
    monkeypatch.setenv("TTP_CGROUP", run_cg)
    assert push._boxed(), "the run's cgroup left in TTP_CGROUP would read as boxed"


def test_check_commands_run_outside_the_worker_ceiling_while_worker_runs_stay_in_it(env, tmp_path, monkeypatch):
    """A check the daemon starts never sits in a ceiling scope (a low weight there starves the checks that land
    the work): it runs at checks.nice, or in its CPU-quota group once checks.cpu_quota is set."""
    from ttp import project, testslots, workercpu
    _fake_scope(tmp_path, monkeypatch)
    monkeypatch.setattr(workercpu, "_cpus", lambda: 8)
    monkeypatch.setattr(project.Project, "raw_config", lambda self: {"runner": {"cpu_ceiling_pct": 25}})
    monkeypatch.setenv("TTP_PROJECT", str(make(env).root))
    monkeypatch.delenv(workercpu.ENV, raising=False)
    monkeypatch.setattr(testslots.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(testslots, "_cfg", lambda: None)
    assert workercpu._pct(os.environ) == 25, "the project has a ceiling"
    assert testslots.low_priority(["pytest"]) == ["nice", "-n", "19", "ionice", "-c3", "pytest"], "no scope"
    project.set_account_setting("checks.cpu_quota", 8)
    argv = testslots.low_priority(["pytest"])
    assert argv[:2] == [sys.executable, "-I"] and argv[-7:] == ["--", "nice", "-n", "19", "ionice", "-c3", "pytest"]
    assert workercpu.scoped(argv) is None, "the check quota group, not a ceiling scope"
    worker = workercpu.scoped(workercpu.wrap(["claude"], 25, workercpu.unit_name("worker"))[0])
    assert "CPUQuota=200%" in worker and f"CPUWeight={workercpu.WEIGHT}" in worker, "a worker run keeps its ceiling"


def test_the_daemon_gives_workers_and_reviewers_a_ceiling_but_never_the_coordinator(env):
    from ttp.daemon import Daemon
    p = make(env)
    p.set_config("runner.cpu_ceiling_pct", 30)
    d = Daemon(p.base)

    def spec(role, cwd=None, **kw):
        task = None
        if role != "coordinator":
            task = p.db.task(p.db.add_task(f"t {role}", "s", kind="review" if role == "reviewer" else "code",
                                           tier="standard", origin="user"))
        rid = d.start_run(role, "go", "fake", "standard", cwd or str(p.root), task=task, **kw)
        (p.runs / str(rid) / "STOP").touch()
        return json.loads((p.runs / str(rid) / "run.json").read_text())

    assert spec("worker")["cpu_ceiling_pct"] == spec("reviewer")["cpu_ceiling_pct"] == 30
    assert "cpu_ceiling_pct" not in spec("coordinator", str(p.base), read_only=True)


def _failing_systemd_run(tmp_path, monkeypatch):
    """The fake scope of _fake_scope, but systemd-run fails before it runs the command, as when the
    manager refuses the unit at run time."""
    import stat
    _fake_scope(tmp_path, monkeypatch)
    run = tmp_path / "fakebin" / "systemd-run"
    run.write_text('#!/bin/sh\necho "Failed to start transient scope unit: refused" >&2\nexit 1\n')
    run.chmod(stat.S_IRWXU)
    monkeypatch.setenv("TTP_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)


def test_a_scope_that_fails_at_run_time_runs_the_command_at_the_lowest_priority_and_says_why_once(env, tmp_path, monkeypatch):
    from ttp import workercpu
    _fake_scope(tmp_path, monkeypatch)
    code = "import os, sys; print('ran at', os.nice(0)); sys.exit(3)"
    argv = workercpu.wrap([sys.executable, "-c", code], 50, "ttp-x-2")[0]
    r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    assert (r.returncode, r.stderr) == (3, "") and "ran at" in r.stdout, "a scope that starts: the command's own code"
    assert not list(Path(tempfile.gettempdir()).glob("ttp-x-2.*")), "no mark left behind"
    _failing_systemd_run(tmp_path, monkeypatch)
    for i in range(2):
        r = subprocess.run(workercpu.wrap([sys.executable, "-c", code], 50, f"ttp-x-3{i}")[0], capture_output=True,
                           text=True, timeout=30)
        assert r.returncode == 3 and r.stdout == f"ran at {max(os.nice(0), workercpu.LOW_NICE)}\n", "it still runs, niced"
        said = "ttp: a systemd-run scope did not start (systemd-run exited 1): the command runs without one"
        assert (said in r.stderr) == (i == 0), "the reason once, not on every run"
    assert not list(Path(tempfile.gettempdir()).glob("ttp-x-3*")), "no mark left behind"


def test_a_check_quota_scope_that_fails_at_run_time_still_runs_the_check(env, tmp_path, monkeypatch, capfd):
    from ttp import cpuquota
    _failing_systemd_run(tmp_path, monkeypatch)
    out = tmp_path / "ran"
    monkeypatch.setattr(cpuquota, "_exec", lambda argv: subprocess.run(argv).returncode)   # not in place of pytest
    rc = _main_in_process(cpuquota, {"idle": 2.0, "busy": 2.0, "probe": "", "every": 30.0, "cgroup": ""},
                          ["sh", "-c", f'echo ran > {out}; exit 4'])
    assert rc == 4 and out.read_text() == "ran\n", "the check ran, with its own exit code"
    assert "no CPU-quota group (a systemd-run scope did not start (systemd-run exited 1))" in capfd.readouterr().err
    (tmp_path / "fakebin" / "systemd-run").write_text("#!/bin/sh\nkill -TERM $$\n")
    out.unlink()
    rc = _main_in_process(cpuquota, {"idle": 2.0, "busy": 2.0, "probe": "", "every": 30.0, "cgroup": ""},
                          ["sh", "-c", f"echo ran > {out}"])
    assert rc == 143 and not out.exists(), "a systemd-run the run's stop ended: the check never runs after it"


def test_a_scope_systemd_run_ended_by_a_signal_runs_nothing_after_it(env, tmp_path, monkeypatch):
    from ttp import workercpu
    _failing_systemd_run(tmp_path, monkeypatch)
    (tmp_path / "fakebin" / "systemd-run").write_text("#!/bin/sh\nkill -TERM $$\n")
    out = tmp_path / "ran"
    r = subprocess.run(workercpu.wrap(["sh", "-c", f"echo ran > {out}"], 50, "ttp-x-5")[0], capture_output=True,
                       text=True, timeout=30)
    assert r.returncode == 143 and not out.exists() and "did not start" not in r.stderr


def test_a_scoped_runs_sessions_are_lowered_only_once_its_scope_did_not_start(tmp_path, monkeypatch):
    from ttp import workercpu
    label = tmp_path / workercpu.LABEL_FILE
    label.write_text("40% of 8 cores (CPUQuota=400%, CPUWeight=20)\n")
    swept, polls = [], iter([None, None, None, 0])

    class Child:
        pid = 7

        def poll(self):
            return next(polls)

    def sleep(_):   # after the first look, SCOPE_SH says its scope did not start
        label.write_text("no CPU ceiling (a systemd-run scope did not start (systemd-run exited 1))\n")
    monkeypatch.setattr(workercpu, "lower_tree", lambda pid, nice, done: swept.append((pid, nice)))
    monkeypatch.setattr(workercpu.time, "sleep", sleep)
    workercpu.keep_low(Child(), 19, label)
    assert swept == [(7, 19), (7, 19)], "the first look finds the scope holding it: nothing lowered"


def _fake_autogroups(monkeypatch, tree, nice=None):
    """The process table holds `tree` (pid -> (parent, session)); autogroup reads and writes go to `nice`."""
    from ttp import jobstop, occupancy
    nice = {} if nice is None else nice
    monkeypatch.setattr(jobstop, "_proc_table", lambda: {pid: (pp, sid, sid) for pid, (pp, sid) in tree.items()})
    monkeypatch.setattr(occupancy, "_autogroup_get", lambda pid: nice.get(pid, 0))
    monkeypatch.setattr(occupancy, "_autogroup_set", lambda pid, n: nice.__setitem__(pid, n) or "")
    return nice


def test_without_a_scope_every_session_a_run_starts_goes_to_its_nice_and_no_other_session(monkeypatch):
    from ttp import workercpu
    tree = {100: (1, 100), 101: (100, 100), 102: (101, 102), 103: (102, 102), 104: (100, 104),
            200: (1, 200), 201: (200, 201), 9: (1, 9)}   # 100 the agent; 200 another project's daemon
    nice = _fake_autogroups(monkeypatch, tree, {104: 19})
    done: set = set()
    assert workercpu.lower_tree(100, 10, done) == 3
    assert nice == {100: 10, 102: 10, 104: 19}, "the agent's and its commands' sessions; never raised, never another's"
    assert workercpu.lower_tree(100, 10, done) == 0 and done == {100, 102, 104}, "each session once"


def test_a_job_session_no_scope_holds_goes_to_the_lowest_priority_and_a_check_to_its_checks_nice(env, tmp_path, monkeypatch):
    from ttp import project, testslots, workercpu
    nice = _fake_autogroups(monkeypatch, {})

    class Fake:
        def __init__(self, name):
            self.name = name

        def raw_config(self):
            return {"runner": {"cpu_ceiling_pct": 25}}
    monkeypatch.setattr(project, "Project", Fake)
    _fake_scope(tmp_path, monkeypatch, controllers="memory pids")
    workercpu.after_spawn(7, ["make"], {"TTP_PROJECT": "x"})
    workercpu.after_spawn(8, ["make"], {})
    scoped = ["sh", "-c", workercpu.SCOPE_SH, workercpu.NAME, "m", "f", "19", "--user --scope", "make"]
    workercpu.after_spawn(9, scoped, {"TTP_PROJECT": "x"})
    assert nice == {7: workercpu.LOW_NICE}, "only a project's command that no scope holds"
    monkeypatch.setattr(testslots, "_cfg", lambda: {"checks": {"nice": 6}})
    workercpu.after_spawn(10, ["nice", "-n", "6", "make"], {"TTP_PROJECT": "x"}, "check")
    monkeypatch.setattr(testslots, "_cfg", lambda: {"checks": {"nice": False}})
    workercpu.after_spawn(11, ["make"], {"TTP_PROJECT": "x"}, "check")
    assert nice == {7: workercpu.LOW_NICE, 10: 6}, "a check keeps its checks.nice; none when checks.nice is false"
    monkeypatch.setattr(workercpu, "lower", lambda pid, nice=0: 1 / 0)
    workercpu.after_spawn(7, ["make"], {"TTP_PROJECT": "x"})   # never raises


def test_a_scoped_runs_cgroup_is_its_scope_so_its_detached_jobs_start_in_place_and_the_daemon_drops_the_mark():
    from ttp import detach, workercpu
    cg = "0::/user.slice/user-1.slice/user@1.service/app.slice/tt-project-x.service"
    assert workercpu.scope_cgroup(cg, "ttp-worker-1", True) == \
        "0::/user.slice/user-1.slice/user@1.service/ttpworkers.slice/ttp-worker-1.scope"
    assert workercpu.scope_cgroup(cg, "n", False) == "0::/user.slice/user-1.slice/user@1.service/app.slice/n.scope"
    assert workercpu.scope_cgroup("0::/system.slice/x.service", "n", True) is None
    assert workercpu.scope_cgroup(None, "n", True) is None
    assert workercpu.ENV in detach._SKIP_ENV, "a job the daemon starts from a run's saved env gets its own scope"


def test_ttp_config_sets_the_cpu_ceiling_as_a_whole_share_0_to_100(env, capsys):
    from ttp import cli
    p = make(env)
    for val in ("50", "0"):
        cli.main(["config", "demo", "runner.cpu_ceiling_pct", val])
        assert p.raw_config()["runner"]["cpu_ceiling_pct"] == int(val)
    for val in ("101", "-1", '"half"'):
        with pytest.raises(SystemExit):
            cli.main(["config", "demo", "runner.cpu_ceiling_pct", val])
        assert "is not a number 0-100" in capsys.readouterr().err
        assert p.raw_config()["runner"]["cpu_ceiling_pct"] == 0


def _cell_run(tmp_path, name, code, **spec):
    run_dir = tmp_path / name
    run_dir.mkdir()
    (run_dir / "prompt.md").write_text("x")
    (run_dir / "run.json").write_text(json.dumps({
        "argv": [sys.executable, "-c", code], "env": {"PATH": os.environ["PATH"]}, "cwd": str(tmp_path),
        "timeout_s": 30, "stall_s": 30, "provider": "fake", "nice": 0, **spec}))
    return run_dir


_NPROC = "import resource; print('nproc', *resource.getrlimit(resource.RLIMIT_NPROC))"   # a _cell_run cell's code


def _nproc(run):
    """The (soft, hard) RLIMIT_NPROC a cell running _NPROC printed."""
    import re
    return tuple(int(x) for x in re.search(r"nproc (-?\d+) (-?\d+)", (run / "output.jsonl").read_text()).groups())


def test_a_bench_cell_runs_in_a_process_cap_scope_else_under_rlimit_nproc_and_as_before_without_one(env, tmp_path, monkeypatch, capsys):
    import resource
    from ttp import runner
    limits = resource.getrlimit(resource.RLIMIT_NPROC)
    log = _fake_scope(tmp_path, monkeypatch).with_suffix(".log.run")
    runner.supervise(run := _cell_run(tmp_path, "scope", _NPROC, tasks_max=64))
    assert json.loads((run / "exit.json").read_text())["rc"] == 0
    assert "TasksMax=64" in log.read_text() and "--unit=ttp-cell-" in log.read_text()
    assert _nproc(run) == limits, "in a scope: the scope caps it, not the user's limit"
    log.unlink()
    _fake_scope(tmp_path, monkeypatch, controllers="cpu memory")   # no pids controller: no scope can cap it
    runner.supervise(run := _cell_run(tmp_path, "rlimit", _NPROC, tasks_max=64))
    assert json.loads((run / "exit.json").read_text())["rc"] == 0 and not log.exists()
    assert "RLIMIT_NPROC instead" in capsys.readouterr().out
    soft, hard = _nproc(run)
    assert soft == hard and ((soft, hard) != limits or limits[0] == limits[1]), "the user's limit, lowered to the cap"
    _fake_scope(tmp_path, monkeypatch)
    runner.supervise(run := _cell_run(tmp_path, "plain", _NPROC))
    assert _nproc(run) == limits and not log.exists(), "not a bench cell: as before"


@pytest.mark.skipif(not Path("/proc/self").exists(), reason="Linux /proc only")
def test_a_cells_agent_keeps_a_task_cap_when_systemd_run_fails_at_run_time(env, tmp_path, monkeypatch):
    import resource
    from ttp import leftoverstop, runner
    _fake_scope(tmp_path, monkeypatch)
    (tmp_path / "fakebin" / "systemd-run").write_text("#!/bin/sh\nexit 1\n")   # the scope never starts
    # The user's live tasks on the host move with its load, and the cap counts them twice: count this test's own.
    monkeypatch.setattr(leftoverstop, "_uid_pids", lambda: [os.getpid()])
    limits = resource.getrlimit(resource.RLIMIT_NPROC)
    runner.supervise(run := _cell_run(tmp_path, "failed", _NPROC, tasks_max=64))
    assert json.loads((run / "exit.json").read_text())["rc"] == 0
    soft, hard = _nproc(run)
    cap = runner._nproc_cap(64)
    assert abs(soft - cap) <= 400 and (soft < limits[0] or limits[0] == resource.RLIM_INFINITY), \
        "unscoped, but capped at _nproc_cap: the user's live tasks, the cell's 64 and the headroom"
    assert hard == soft, "the hard limit too: the cell's commands cannot lift the cap"
    (prlimit := tmp_path / "fakebin" / "prlimit").write_text("#!/bin/sh\nexit 1\n")   # no cap to be had: it says so
    prlimit.chmod(0o755)
    runner.supervise(run := _cell_run(tmp_path, "uncapped", _NPROC, tasks_max=64))
    assert _nproc(run) == limits and "without a task cap" in (run / "stderr.log").read_text()


@pytest.mark.skipif(os.name != "posix" or not Path("/proc/self").exists() or os.geteuid() == 0,
                    reason="RLIMIT_NPROC binds non-root Linux users")
def test_a_cells_agent_under_rlimit_nproc_still_forks_after_the_users_other_work_grows(env, tmp_path, monkeypatch):
    # RLIMIT_NPROC counts all the user's tasks on the host: other work that starts once the cell's cap is
    # set (a check suite, a device job's threads) must not make the cell's own forks fail.
    import threading
    from ttp import runner
    _fake_scope(tmp_path, monkeypatch, controllers="cpu memory")   # no pids controller: RLIMIT_NPROC instead
    ready, go = tmp_path / "ready", tmp_path / "go"
    code = (f"import os, subprocess, sys, time\nopen({str(ready)!r}, 'w').close()\nend = time.time() + 60\n"
            f"while not os.path.exists({str(go)!r}) and time.time() < end:\n    time.sleep(0.05)\n"
            "try:\n    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n    print('forked')\n"
            "except OSError as e:\n    print('fork failed', e)\n")
    run = _cell_run(tmp_path, "grow", code, tasks_max=64)
    cell = threading.Thread(target=runner.supervise, args=(run,))
    cell.start()
    hold, others = threading.Event(), []
    try:
        end = time.time() + 60
        while not ready.exists() and cell.is_alive() and time.time() < end:   # the cap is set once the cell runs
            time.sleep(0.05)
        assert ready.exists(), (run / "stderr.log").read_text() if (run / "stderr.log").exists() else "no cell"
        for _ in range(200):   # the user's other work grows by more than the cell's own cap of 64
            others.append(threading.Thread(target=hold.wait, daemon=True))
            others[-1].start()
        go.touch()
        cell.join(90)
    finally:
        go.touch()
        hold.set()
        for t in others:
            t.join()
        cell.join(90)
    assert json.loads((run / "exit.json").read_text())["rc"] == 0
    assert "forked" in (run / "output.jsonl").read_text(), (run / "output.jsonl").read_text()


def test_the_rlimit_nproc_fallback_leaves_the_live_count_as_headroom_when_it_is_more(monkeypatch):
    import resource
    from ttp import leftoverstop, runner
    if not os.path.isdir("/proc"):
        pytest.skip("Linux /proc only")
    listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda p: ["1", "2"] if str(p).endswith("/task") else listdir(p))
    _, hard = resource.getrlimit(resource.RLIMIT_NPROC)
    capped = (lambda c: c) if hard == resource.RLIM_INFINITY else (lambda c: min(hard, c))
    monkeypatch.setattr(leftoverstop, "_uid_pids", lambda: list(range(10)))   # 20 live tasks
    assert runner._nproc_cap(64) == capped(20 + 64 + runner.NPROC_HEADROOM)
    monkeypatch.setattr(leftoverstop, "_uid_pids", lambda: list(range(3000)))   # 6000 live tasks
    assert runner._nproc_cap(64) == capped(6000 + 64 + 6000), "the live count, being more than NPROC_HEADROOM"
    assert runner._nproc_cap(64, headroom=0) == capped(6000 + 64)


@pytest.mark.skipif(os.name != "posix" or not Path("/proc/self").exists() or os.geteuid() == 0,
                    reason="RLIMIT_NPROC binds non-root Linux users")
def test_a_fork_loop_under_the_cells_process_limit_stops_at_the_cap(tmp_path):
    from ttp import runner
    loop = ("import os, signal, sys, time\nkids = []\nfor _ in range(1500):\n    try:\n        pid = os.fork()\n"
            "    except OSError:\n        break\n    if pid == 0:\n        time.sleep(60)\n        os._exit(0)\n"
            "    kids.append(pid)\nfor k in kids:\n    os.kill(k, signal.SIGKILL)\n    os.waitpid(k, 0)\nprint(len(kids))\n")
    r = subprocess.run([sys.executable, "-c", loop], capture_output=True, text=True, timeout=120,
                       preexec_fn=runner._nproc_preexec(None, 200, headroom=0))
    assert r.returncode == 0, r.stderr
    assert 0 < int(r.stdout) < 1500, "the loop met the limit long before its own end"
