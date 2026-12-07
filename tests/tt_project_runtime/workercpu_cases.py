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
    assert argv[:5] == ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    assert "--unit=ttp-x-1.scope" in argv and argv[-3:] == ["--", "pytest", "-q"]
    assert "CPUQuota=1600%" in argv and f"CPUWeight={workercpu.WEIGHT}" in argv and workercpu.WEIGHT < 100
    assert label == "50% of 32 cores (CPUQuota=1600%, CPUWeight=20; all workers 85% of the cores)"
    assert "--slice=ttp-workers.slice" in argv and "set-property --runtime ttp-workers.slice CPUQuota=2720% CPUWeight=20" in log.read_text()
    assert workercpu.wrap(["a"], 1, "n")[0].count("CPUQuota=100%") == 1, "never below one core"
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
    for pct, ctl in ((40, "cpu memory pids"), (40, "memory pids"), (0, "cpu")):
        _fake_scope(tmp_path, monkeypatch, controllers=ctl)
        run_dir = tmp_path / f"run{pct}{len(ctl)}"
        run_dir.mkdir()
        (run_dir / "prompt.md").write_text("x")
        code = "import os; print('ceiling', os.environ.get('TTP_WORKER_CPU'))"
        (run_dir / "run.json").write_text(json.dumps({
            "argv": [sys.executable, "-c", code], "env": {"PATH": os.environ["PATH"]}, "cwd": str(tmp_path),
            "timeout_s": 30, "stall_s": 30, "provider": "fake", "cpu_ceiling_pct": pct, "nice": 5}))
        kept = []
        monkeypatch.setattr(workercpu, "keep_low", lambda child, nice: kept.append(nice))
        runner.supervise(run_dir)
        ex = json.loads((run_dir / "exit.json").read_text())
        assert ex["rc"] == 0, "the run itself never fails for the ceiling"
        label = (run_dir / "cpu-ceiling.txt").read_text() if pct else ""
        out = (run_dir / "output.jsonl").read_text()
        if not pct:
            assert not (run_dir / "cpu-ceiling.txt").exists() and "ceiling None" in out and kept == [], "off: no line"
        elif "cpu memory" in ctl:
            assert "CPUQuota=" in label and "ceiling 40" in out and kept == []
        else:
            assert label.startswith("no CPU ceiling") and "ceiling None" in out
            assert kept == [workercpu.LOW_NICE], "no scope: the run and its sessions at the lowest priority"
    assert "CPUWeight=20" in log.with_suffix(".log.run").read_text()


def test_a_runs_cpu_line_shows_in_the_run_view_and_in_status(env, tmp_path):
    from ttp import runwatch
    text = runwatch.text({"runs": {"1": {"run": 1, "task": 5, "role": "worker", "provider": "fake",
                                         "cpu": "50% of 8 cores (CPUQuota=400%, CPUWeight=20)"}}})
    assert "  cpu: 50% of 8 cores (CPUQuota=400%, CPUWeight=20)" in text


def test_checks_and_detached_jobs_get_the_projects_ceiling_unless_a_ceilinged_run_holds_it(env, tmp_path, monkeypatch):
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
    assert workercpu.for_command(argv, {}, "check") == argv, "no project in the environment: untouched"
    assert workercpu.for_command(argv, {"TTP_PROJECT": "x", workercpu.ENV: "25"}, "check") == argv
    env = {"TTP_PROJECT": "x"}
    got = workercpu.for_command(argv, env, "job")
    assert got[:3] == ["systemd-run", "--user", "--scope"] and "CPUQuota=200%" in got and got[-2:] == argv
    assert env[workercpu.ENV] == "25", "the job's own checks and jobs stay in its scope"
    assert any(a.startswith("--unit=ttp-job-") for a in got)
    monkeypatch.setattr(Fake, "raw_config", lambda self: 1 / 0)
    assert workercpu.for_command(argv, {"TTP_PROJECT": "x"}, "job") == argv, "an unreadable config leaves the command as it is"


def test_the_daemon_gives_workers_and_reviewers_a_ceiling_but_never_the_coordinator():
    import inspect
    from ttp import daemon
    src = inspect.getsource(daemon.Daemon)
    assert '"cpu_ceiling_pct": workercpu.setting(self.p.raw_config(), self.p.name)} if role != "coordinator" else {}' in src


def _fake_autogroups(monkeypatch, tree, nice=None):
    """workercpu._tree returns `tree` (pid -> (parent, session)); autogroup reads and writes go to `nice`."""
    from ttp import occupancy, workercpu
    nice = {} if nice is None else nice
    monkeypatch.setattr(workercpu, "_tree", lambda: dict(tree))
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


def test_the_real_process_table_reads_parents_and_sessions():
    from ttp import workercpu
    got = workercpu._tree()
    if sys.platform.startswith("linux"):
        assert got[os.getpid()] == (os.getppid(), os.getsid(0))
    else:
        assert got == {}


def test_a_check_or_job_session_no_scope_holds_goes_to_the_lowest_priority(env, tmp_path, monkeypatch):
    from ttp import project, workercpu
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
    workercpu.after_spawn(9, ["systemd-run", "make"], {"TTP_PROJECT": "x"})
    assert nice == {7: workercpu.LOW_NICE}, "only a project's command that no scope holds"
    monkeypatch.setattr(workercpu, "lower", lambda pid: 1 / 0)
    workercpu.after_spawn(7, ["make"], {"TTP_PROJECT": "x"})   # never raises


def test_a_scoped_runs_cgroup_is_its_scope_so_its_detached_jobs_start_in_place_and_the_daemon_drops_the_mark():
    from ttp import detach, workercpu
    cg = "0::/user.slice/user-1.slice/user@1.service/app.slice/tt-project-x.service"
    assert workercpu.scope_cgroup(cg, "ttp-worker-1", True) == \
        "0::/user.slice/user-1.slice/user@1.service/ttp.slice/ttp-workers.slice/ttp-worker-1.scope"
    assert workercpu.scope_cgroup(cg, "n", False) == "0::/user.slice/user-1.slice/user@1.service/app.slice/n.scope"
    assert workercpu.scope_cgroup("0::/system.slice/x.service", "n", True) is None
    assert workercpu.scope_cgroup(None, "n", True) is None
    assert workercpu.ENV in detach._SKIP_ENV, "a job the daemon starts from a run's saved env gets its own scope"
