# Checks reaping part 2 tests of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file (and the
# detach case file's checks-run helpers). Superseded check sets, the coordinator's stop of a waiting
# task's checks, and no remote check on a host off the spill list. Fake hosts only: no ssh.
from __future__ import annotations

SUPERSEDED_STUB_SLEEP = ("sleep", "300")   # a stub checks group leader that never ends by itself


def _coord_run(p, name, why="checks run under an old set"):
    """A coordinator run (its run dir); with `why`, a `ttp audit why` recorded in it. Its id."""
    from ttp import coordfix
    d = p.runs / name
    d.mkdir(parents=True, exist_ok=True)
    p.db.x("INSERT INTO runs(task,role,provider,started,status,dir) VALUES(?,?,?,?,?,?)",
           (None, "coordinator", "fake", time.time(), "running", str(d)))
    if why:
        (d / coordfix.INTENT).write_text(json.dumps({"ts": time.time(), "why": why, "serves": "o1", "undo": "rerun"}))
    return p.db.one("SELECT id FROM runs WHERE dir=?", (str(d),))["id"]


def test_coordinator_stops_a_waiting_tasks_checks_only_with_an_audit_why(env, tmp_path):
    """A coordinator run with a recorded `ttp audit why` may stop the detached checks of a waiting task:
    they end, the task's checks.rc says dropped (it wakes and reruns them) and the event names the why.
    Without the why, from a worker run, or for a running task, the old refusal stands."""
    from ttp import jobstop
    p = make(env)
    tid = p.db.add_task("soak", "s", kind="work", tier="light", origin="user")
    p.db.update_task(tid, status="waiting")
    worker = _add_run(p, tid, "worker-run")
    bare = _coord_run(p, "coord-bare", why="")
    coord = _coord_run(p, "coord-why")
    d, _, proc = _json_checks_run(p, tid, "checks-wait")
    try:
        rc = d / "checks.rc"
        for run in (bare, worker):
            ok, why = jobstop.may_stop(p, rc, None, str(run))
            assert not ok and "refused" in why, why
        p.db.update_task(tid, status="running")
        assert not jobstop.may_stop(p, rc, None, str(coord))[0], "a running task's checks stay"
        p.db.update_task(tid, status="waiting")
        assert not jobstop.may_stop(p, d / "job.rc", None, str(coord))[0], "checks only, not other jobs"
        code, text, out = jobstop.stop_checks(p, d, None, str(coord))
        assert code == 0 and out and proc.wait(timeout=10), text
        assert "checks run under an old set" in text and "serves o1" in text, text
        assert rc.read_text() == "1\n" and "checks run under an old set" in (d / "checks.dropped").read_text()
        assert "run `ttp checks --detach` again" in (d / "checks.out").read_text()
    finally:
        _stop_checks_group(proc)


def test_checks_of_a_superseded_check_set_are_stopped_and_dropped(env, tmp_path):
    """An open task's detached checks that recorded another check set than delivery.push_checks now holds
    are ended and dropped (the task reruns them); those of the current set, of named commands (no set)
    and of an ended task are left to the other rules."""
    from ttp import jobstop, push
    p = make(env)
    p.set_config("delivery.push_checks", ["pytest -q tests/smoke"])
    current = push.checks_set_id(p.config().get("delivery") or {})
    old = push.checks_set_id({"push_checks": ["pytest -q tests"]})
    assert old != current and current == push.checks_set_id({"push_checks": ["pytest -q tests/smoke"]})
    tid = p.db.add_task("t", "s", kind="code", tier="light", origin="user")
    p.db.update_task(tid, status="waiting")
    runs = {}
    try:
        for name, mark in (("stale", old), ("fresh", current), ("named", None)):
            d, _, proc = _json_checks_run(p, tid, f"checks-{name}")
            info = json.loads((d / "checks.pid").read_text())
            if mark:
                (d / "checks.pid").write_text(json.dumps({**info, "checks_set": mark}))
            runs[name] = (d, proc)
        (out,) = jobstop.sweep_superseded_checks(p)
        d, proc = runs["stale"]
        assert out["task"] == tid and proc.wait(timeout=10) and "superseded check set" in out["text"]
        assert (d / "checks.rc").read_text() == "1\n" and "superseded" in (d / "checks.dropped").read_text()
        assert all(runs[n][1].poll() is None for n in ("fresh", "named"))
        assert jobstop.sweep_superseded_checks(p) == []
    finally:
        for _, proc in runs.values():
            _stop_checks_group(proc)


def test_a_detached_checks_run_records_its_check_set_only_for_configured_checks(env):
    """checks.pid's checks_set: the configured checks' id; none for named commands or harness checks."""
    import argparse
    from ttp import cli, push
    p = make(env)
    p.set_config("delivery.push_checks", ["make smoke"])
    want = push.checks_set_id(p.config().get("delivery") or {})
    assert cli._checks_set(argparse.Namespace(cmd=[], purpose=None, release=True), str(p.base)) == {"checks_set": want}
    assert cli._checks_set(argparse.Namespace(cmd=["make t"], purpose=None), "/x") == {}
    assert cli._checks_set(argparse.Namespace(cmd=[], purpose="harness"), "/x") == {}


def test_a_task_checks_run_is_superseded_by_a_task_checks_edit_not_a_push_checks_edit(env, tmp_path):
    """With delivery.task_checks set, a candidate run records the task set's id (checks_task): editing
    push_checks leaves it running, editing task_checks stops it. A --release run keeps the push checks'
    id, so a push_checks edit stops it (#8330)."""
    import argparse
    from ttp import cli, jobstop
    p = make(env)
    p.set_config("delivery.push_checks", ["pytest -q tests"])
    p.set_config("delivery.task_checks", ["pytest -q tests/smoke"])
    task = cli._checks_set(argparse.Namespace(cmd=[], purpose=None), str(p.base), str(tmp_path))
    release = cli._checks_set(argparse.Namespace(cmd=[], purpose=None, release=True), str(p.base), str(tmp_path))
    assert task.get("checks_task") is True and "checks_task" not in release and task["checks_set"] != release["checks_set"]
    tid = p.db.add_task("t", "s", kind="code", tier="light", origin="user")
    p.db.update_task(tid, status="waiting")
    runs = {}
    try:
        for name, mark in (("task", task), ("release", release)):
            d, _, proc = _json_checks_run(p, tid, f"checks-{name}")
            (d / "checks.pid").write_text(json.dumps({**json.loads((d / "checks.pid").read_text()), **mark}))
            runs[name] = (d, proc)
        assert jobstop.sweep_superseded_checks(p) == []
        p.set_config("delivery.push_checks", ["pytest -q tests/other"])
        (out,) = jobstop.sweep_superseded_checks(p)
        assert runs["release"][1].wait(timeout=10) is not None and "push_checks" in out["text"]
        assert runs["task"][1].poll() is None, "a push_checks edit leaves a task-checks run alone"
        p.set_config("delivery.task_checks", ["pytest -q tests/smoke2"])
        (out,) = jobstop.sweep_superseded_checks(p)
        assert runs["task"][1].wait(timeout=10) is not None and "task_checks" in out["text"]
    finally:
        for _, proc in runs.values():
            _stop_checks_group(proc)


def test_a_check_set_edit_stops_only_the_runs_whose_own_repo_plan_it_changes(env, tmp_path):
    """With delivery.push_checks_by_repo set, a detached run records the id of its own repository's plan:
    an edit to another repository's entry leaves it running, an edit to the default plan stops only the
    runs that use the default, and an edit to its own entry (here its if_changed scope) stops it."""
    import argparse
    from ttp import cli, jobstop
    p = make(env)
    repos = {}
    for name in ("repo-a", "repo-b", "repo-c"):
        repos[name] = tmp_path / name
        subprocess.run(["git", "init", "-q", str(repos[name])], check=True)
    a, b = str(repos["repo-a"].resolve()), str(repos["repo-b"].resolve())
    p.set_config("delivery.push_checks", ["make default"])
    p.set_config("delivery.push_checks_by_repo", {a: ["make a"], b: ["make b"]})
    tid = p.db.add_task("t", "s", kind="code", tier="light", origin="user")
    p.db.update_task(tid, status="waiting")
    runs = {}
    try:
        for name, repo in repos.items():
            mark = cli._checks_set(argparse.Namespace(cmd=[], purpose=None, release=True), str(p.base), str(repo))
            d, _, proc = _json_checks_run(p, tid, f"checks-{name}")
            (d / "checks.pid").write_text(json.dumps({**json.loads((d / "checks.pid").read_text()), **mark,
                                                      "worktree": str(repo)}))
            runs[name] = (d, proc)
        assert jobstop.sweep_superseded_checks(p) == []
        alive = lambda: sorted(n for n, (_, proc) in runs.items() if proc.poll() is None)   # noqa: E731
        p.set_config("delivery.push_checks_by_repo", {a: ["make a"], b: ["make b2"]})
        (out,) = jobstop.sweep_superseded_checks(p)
        assert runs["repo-b"][1].wait(timeout=10) is not None and alive() == ["repo-a", "repo-c"], out
        p.set_config("delivery.push_checks", ["make default2"])
        (out,) = jobstop.sweep_superseded_checks(p)
        assert runs["repo-c"][1].wait(timeout=10) is not None and alive() == ["repo-a"], out
        p.set_config("delivery.push_checks_by_repo", {a: [{"run": "make a", "if_changed": "src/**"}], b: ["make b2"]})
        (out,) = jobstop.sweep_superseded_checks(p)
        assert runs["repo-a"][1].wait(timeout=10) is not None and alive() == [], out
    finally:
        for _, proc in runs.values():
            _stop_checks_group(proc)


def test_no_remote_check_starts_on_a_host_taken_off_the_spill_list(env, tmp_path, monkeypatch):
    """A spilled check carries its project (--spill); remotecheck refuses the host with an environment
    fault (75, so the run reruns elsewhere) once the project's list no longer has it. A pinned host
    (no spill) is not asked about the list."""
    from ttp import checkspill, push, remotecheck
    p = make(env)
    monkeypatch.setattr(checkspill, "account_hosts", lambda: [])
    p.set_config(f"delivery.{checkspill.KEY}", ["spill-a", "spill-b"])
    assert checkspill.off_list(str(p.base), "spill-b") == ""
    assert checkspill.off_list(str(tmp_path / "no-project"), "spill-z") == ""
    (spilled,) = push.spill_to(push.check_list(["make t"]), "spill-b", p.config())
    spilled.spill_project = str(p.base)
    argv = push.check_argv(spilled)
    assert argv[argv.index("--spill") + 1] == str(p.base)
    (pinned,) = push.with_host(push.check_list(["make t"]), "box1")
    assert "--spill" not in push.check_argv(pinned)
    p.set_config(f"delivery.{checkspill.KEY}", ["spill-a"])
    assert "no longer one of the project's spill hosts" in checkspill.off_list(str(p.base), "spill-b")
    monkeypatch.setattr(remotecheck, "_git", lambda *a: pytest.fail("checked out a commit for a host off the list"))
    assert remotecheck.main(["--host", "spill-b", "--spill", str(p.base), "--", "make t"]) == remotecheck.FAULT_RC


def _id_run(p, tid):
    """A run of task tid whose folder is named by its id (as `ttp checks --cancel <id>` resolves it) with
    live detached checks (a sleeping group leader, TTP_TASK tid)."""
    from ttp.runner import proc_start
    d = p.runs / "checks-narrow"
    d.mkdir(parents=True, exist_ok=True)
    p.db.x("INSERT INTO runs(task,role,provider,started,status,dir) VALUES(?,?,?,?,?,?)",
           (tid, "worker", "fake", time.time(), "running", str(d)))
    rid = p.db.one("SELECT id FROM runs WHERE dir=?", (str(d),))["id"]
    proc = subprocess.Popen([*SUPERSEDED_STUB_SLEEP], start_new_session=True,
                            env={**os.environ, "TTP_TASK": str(tid), "TTP_PROJECT": str(p.base)})
    (d / "checks.pid").write_text(json.dumps({"pid": proc.pid, "started": proc_start(proc.pid),
                                              "ts": time.time()}))
    out = p.runs / str(rid)
    d.rename(out)
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(out), rid))
    return out, proc


def test_the_live_coordinator_cancels_an_open_task_s_running_checks_after_an_audit_why(env, tmp_path):
    """`ttp checks --cancel` from the live coordinator, after `ttp audit why`, stops the checks of an
    open task (queued: its run bounced and left them running) that hold the test-worker budget: the
    refusal 'its task #<id> is queued' no longer turns the coordinator away."""
    from ttp import jobstop
    p = make(env)
    tid = p.db.add_task("narrow the search", "s", kind="code", tier="light", origin="user")
    p.db.update_task(tid, status="queued")   # its run bounced to a newer one: the task stays open
    d, proc = _id_run(p, tid)
    coord = _coord_run(p, "coord-live", why="the checks hold every test worker against the task's next run")
    try:
        env = {"TTP_TASK": "", "TTP_ROLE": "coordinator", "TTP_PROJECT": str(p.base),
               "TTP_RUN_ID": str(coord), "TTP_RUN_DIR": str(p.runs / "coord-live")}
        r = _ttp_run(p, "checks", "--cancel", d.name, "--why", "frees the test workers for the task's next run",
                     env=env)
        assert r.returncode == 0 and "stopped the detached checks" in r.stdout, (r.stdout, r.stderr)
        assert proc.wait(timeout=10) == -signal.SIGTERM, "the checks kept the test workers"
        ev = p.db.one("SELECT text FROM events WHERE kind=? AND task=?", (jobstop.EVENT, tid))
        assert ev and "stopped by the coordinator" in ev["text"], ev
        # without the audit intent the old refusal stands
        d2, proc2 = _id_run(p, tid)
        try:
            bare = _coord_run(p, "coord-bare", why="")
            r = _ttp_run(p, "checks", "--cancel", d2.name, "--why", "stale",
                         env={"TTP_PROJECT": str(p.base), "TTP_RUN_ID": str(bare)})
            assert r.returncode == 3 and "refused" in r.stderr and "is queued" in r.stderr, (r.stdout, r.stderr)
            assert proc2.poll() is None
        finally:
            _stop_checks_group(proc2)
    finally:
        _stop_checks_group(proc)


def test_the_coordinator_s_cancel_stops_a_run_s_compare_sides_too(env, tmp_path):
    """`ttp checks --cancel <run>` stops a run's own detached checks and the base-vs-head compare sides
    under its compare/ tree (parked or running: the run's end left them no reader), and a side folder
    names its checks directly. Without the coordinator's recorded why, an open task's sides stay."""
    from ttp import jobstop
    from ttp.runner import proc_start
    p = make(env)
    tid = p.db.add_task("spill", "s", kind="code", tier="light", origin="user")
    p.db.update_task(tid, status="queued")   # the run bounced: the task stays open
    d = p.runs / "checks-side"
    d.mkdir(parents=True)
    p.db.x("INSERT INTO runs(task,role,provider,started,status,dir) VALUES(?,?,?,?,?,?)",
           (tid, "worker", "fake", time.time(), "ok", str(d)))
    rid = p.db.one("SELECT id FROM runs WHERE dir=?", (str(d),))["id"]
    # `ttp checks --cancel <run id>` resolves the folder named by its id
    d = d.rename(p.runs / str(rid))
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(d), rid))
    (d / "compare" / "tmp1").mkdir(parents=True)
    (d / "compare" / "tmp1" / "owner.pid").write_text("1000000000")
    procs = {}
    for name, waits in (("0-base", True), ("1-base", True)):
        side = d / "compare" / "tmp1" / name
        side.mkdir()
        proc = subprocess.Popen([*SUPERSEDED_STUB_SLEEP], start_new_session=True,
                                env={**os.environ, "TTP_TASK": str(tid), "TTP_PROJECT": str(p.base)})
        (side / "checks.pid").write_text(json.dumps({"pid": proc.pid, "started": proc_start(proc.pid),
                                                      "ts": time.time()}))
        if waits:
            (side / "checks-slot.wait").write_text(json.dumps({"pid": proc.pid}))
        procs[name] = (side, proc)
    (d / "checks.pid").write_text(json.dumps({"pid": (own := subprocess.Popen(
        [*SUPERSEDED_STUB_SLEEP], start_new_session=True,
        env={**os.environ, "TTP_TASK": str(tid), "TTP_PROJECT": str(p.base)})).pid,
        "started": proc_start(own.pid), "ts": time.time()}))
    coord = _coord_run(p, "coord-side", why="the sides hold the checks queue against their task's next run")
    try:
        # without the coordinator's recorded why the old refusal stands
        r = _ttp_run(p, "checks", "--cancel", str(rid), "--why", "stale", env={"TTP_PROJECT": str(p.base)})
        assert r.returncode == 3 and "is queued" in r.stderr, (r.stdout, r.stderr)
        assert own.poll() is None and procs["0-base"][1].poll() is None
        env = {"TTP_TASK": "", "TTP_ROLE": "coordinator", "TTP_PROJECT": str(p.base),
               "TTP_RUN_ID": str(coord), "TTP_RUN_DIR": str(p.runs / "coord-side")}
        r = _ttp_run(p, "checks", "--cancel", str(rid), "--why", "frees the sides' test workers",
                     env=env, timeout=60)
        assert r.returncode == 0 and "stopped the detached checks" in r.stdout, (r.stdout, r.stderr)
        assert own.wait(timeout=10) == -signal.SIGTERM, "the run's own checks were kept"
        for name in ("0-base", "1-base"):
            assert procs[name][1].wait(timeout=10) == -signal.SIGTERM, f"the {name} side was kept"
            drop = (procs[name][0] / "checks.dropped").read_text()
            assert '"status": "dropped"' in drop and "frees the sides" in drop, (name, drop)
        # a side folder names its checks directly: the last hold-out route works
        side, proc = procs["1-base"]
        side2 = d / "compare" / "tmp1" / "2-head"
        side2.mkdir()
        procs["2-head"] = (side2, proc2 := subprocess.Popen(
            [*SUPERSEDED_STUB_SLEEP], start_new_session=True,
            env={**os.environ, "TTP_TASK": str(tid), "TTP_PROJECT": str(p.base)}))
        (side2 / "checks.pid").write_text(json.dumps({"pid": proc2.pid, "started": proc_start(proc2.pid),
                                                      "ts": time.time()}))
        r = _ttp_run(p, "checks", "--cancel", str(side2), "--why", "no reader is left", env=env)
        assert r.returncode == 0 and proc2.wait(timeout=10) == -signal.SIGTERM, (r.stdout, r.stderr)
    finally:
        for _, proc in {**procs, "own": ("", own)}.values():
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
