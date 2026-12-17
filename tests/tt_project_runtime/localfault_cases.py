# Local fault tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects
# these tests under its name. Add new localfault.py tests here.
from __future__ import annotations


def _lf_handoff(p, tid, status="failed", marker=None, used=(), run_note=None, usage=None, **res):
    """A hand-off of `status` through the daemon's hand-off path, its run dir holding `marker` (a file
    name, or (name, text)) and an onhost record of the resources in `used`. `run_note`: the run's stored
    note (a runs row), saved before the run ends as the daemon's other saves are."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage
    p.db.update_task(tid, status="running")
    run_dir = p.base / f"lf-run-{tid}-{time.time_ns()}"
    run_dir.mkdir()
    for m in [marker] if isinstance(marker, (str, tuple)) else marker or []:
        name, text = m if isinstance(m, tuple) else (m, "{}\n")
        (run_dir / name).write_text(text)
    if used:
        from ttp import onhost
        onhost.record(run_dir, list(used))
    (run_dir / "result.json").write_text(json.dumps({"status": status, "summary": "could not go on", **res}))
    row = {"task": tid, "note": "{}"}
    if run_note is not None:   # the row the daemon read at the start holds no note; the saves since are in the db
        row["id"] = p.db.x("INSERT INTO runs(task, role, started, status, note) VALUES(?, 'worker', ?, 'running', ?)",
                           (tid, time.time(), json.dumps(run_note)))
    Daemon(p.base)._finish_worker(row, usage or RunUsage(cost_usd=0.1), "ok", run_dir)
    if run_note is not None:
        p.last_run_note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (row["id"],))["note"])
    return p.db.q("SELECT * FROM events WHERE task=? AND kind LIKE 'task_%' ORDER BY id", (tid,))[-1]   # a wait past its limit ends blocked


def test_local_faults_on_a_resource_the_run_never_used_are_counted_apart_and_raise_no_trouble(env):
    """A guard refusal, a credential alert or a check bootstrap fault fails a run on its own host: on a
    resource it never held, such a hand-off is counted apart (local), raises no resource_trouble event and
    gives no migrate advice. Guards stay enforced: only the count moves."""
    p = make(env)
    from ttp import localfault, machines as mm
    from ttp.daemon import Daemon
    from ttp.envfault import MARKER as ENV
    from ttp.hook import REFUSALS_FILE
    from ttp.workerloss import MARKER as LOSS
    mm.add("box-a", tags="cpu")
    mm.add("box-b", tags="cpu")
    tid = p.db.add_task("soak", "s", kind="work", tier="light", origin="user", labels=["resource:box-a"])
    refusal = (REFUSALS_FILE, json.dumps({"ts": 1, "kind": "provenance", "command": "edit"}) + "\n")
    cases = [("guard", {"marker": refusal}), ("check_bootstrap", {"marker": ENV}),
             ("check_bootstrap", {"marker": LOSS}),
             ("credential", {"cred_changed": [["/h/.config/gh/hosts.yml", "changed"]]})]
    for kind, kw in cases:
        ev = _lf_handoff(p, tid, "blocked" if kind == "guard" else "failed", **kw)
        want = {"local_fault": [kind], "used": [], **({"own": "guard"} if kind == "guard" else {})}   # a guard stop is the task's own
        assert json.loads(ev["data"]) == want, (kind, ev["data"])
    s = mm.stats(p.db)["box-a"]
    assert s["handoffs"] == 0 and s["failures"] == 0 and s["local"] == 4, s
    p.db.add_task("next soak", "s", kind="work", tier="light", origin="user", labels=["resource:box-a"])
    Daemon(p.base).check_resource_trouble(every_s=0)
    assert not p.db.q("SELECT id FROM events WHERE kind='resource_trouble'"), "local faults raised resource trouble"
    line = mm.trouble_line("box-a", s, mm.load(), set())
    assert "4 local faults not counted (guard refusals, credential alerts, check bootstrap faults" in line, line
    assert "waits only" not in line and "machines sharing its tags: box-b" in line
    # A bad run whose run dir shows a local fault is counted apart too; one without counts.
    bad = p.base / "lf-bad"
    bad.mkdir()
    (bad / ENV).write_text("{}\n")
    p.db.x("INSERT INTO runs(task, role, status, dir, started, ended) VALUES(?,?,?,?,?,?)",
           (tid, "worker", "failed", str(bad), time.time() - 70, time.time() - 60))
    assert mm.stats(p.db)["box-a"]["runs"] == 0 and mm.stats(p.db)["box-a"]["local"] == 5
    assert localfault.kinds(p.base / "nowhere") == [] and localfault.tag(bad, {}, {"box-a"}) == \
        {"local_fault": ["check_bootstrap"], "used": []}


def test_failures_of_commands_that_ran_on_the_resource_still_count_and_raise_trouble(env):
    """The same local markers on a run that held the resource (a `ttp lock` grant, an exclusive hold or a
    remote command there) count against it, as does a failure with no local fault: trouble still starts."""
    p = make(env)
    from ttp import machines as mm
    from ttp.daemon import Daemon
    from ttp.envfault import MARKER as ENV
    mm.add("box-a", tags="cpu")
    tid = p.db.add_task("soak", "s", kind="work", tier="light", origin="user", labels=["resource:box-a"])
    ev = _lf_handoff(p, tid, marker=ENV, used=["box-a"])
    assert json.loads(ev["data"]) == {"local_fault": ["check_bootstrap"], "used": ["box-a"]}
    assert _lf_handoff(p, tid)["data"] is None, "a plain failure was tagged local"
    s = mm.stats(p.db)["box-a"]
    assert s["handoffs"] == 2 and s["failures"] == 2 and not s["local"], s
    p.db.add_task("next soak", "s", kind="work", tier="light", origin="user", labels=["resource:box-a"])
    Daemon(p.base).check_resource_trouble(every_s=0)
    (row,) = p.db.q("SELECT text FROM events WHERE kind='resource_trouble'")
    assert "2 hand-offs failed or blocked" in row["text"] and "local faults" not in row["text"], row["text"]


def test_ssh_to_the_resource_counts_its_failures_and_only_role_or_provenance_refusals_are_local(env, monkeypatch):
    """A run that ran a command on the resource over plain ssh, scp or rsync used it (the Bash hook records
    the destination in onhost), so its failure counts against the resource even beside a refusal. Only
    worker-role, provenance and project local guard refusals are guard faults: a full-suite, no-device or
    user-site refusal alone tags nothing local."""
    p = make(env)
    from ttp import hook, localfault, machines as mm, onhost
    from ttp.hook import REFUSALS_FILE
    assert hook.ssh_targets("cd x && timeout 9 ssh -o BatchMode=yes -p 22 me@box-a 'make' | tail") == ["box-a"]
    assert hook.ssh_targets("scp f u@box-b:/tmp/ && rsync -az ./ box-c:d/") == ["box-b", "box-c"]
    assert hook.ssh_targets("echo ssh box-a; ls host:dir") == []
    mm.add("box-a", tags="cpu")
    tid = p.db.add_task("soak", "s", kind="work", tier="light", origin="user", labels=["resource:box-a"])
    run_dir = p.base / "lf-ssh"
    run_dir.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run_dir))
    hook.post_tool_use({"tool_name": "Bash", "tool_input": {"command": "ssh box-a 'pytest -x'"}})
    assert localfault.used(run_dir) == {"box-a"}
    assert json.loads((run_dir / onhost.FILE).read_text())["box-a"]["kind"] == "ssh"
    full = (REFUSALS_FILE, json.dumps({"ts": 1, "kind": "full_suite", "command": "pytest"}) + "\n")
    prov = (REFUSALS_FILE, json.dumps({"ts": 1, "kind": "provenance", "command": "edit"}) + "\n")
    # ssh to the resource and a full-suite refusal: a plain failure, counted against box-a.
    assert _lf_handoff(p, tid, marker=full, used=["box-a"])["data"] is None
    # Only a full-suite, no-device or user-site refusal, the resource unused: no local fault either.
    for k in ("full_suite", "no_device", "user_site"):
        (run_dir / REFUSALS_FILE).write_text(json.dumps({"kind": k}) + "\n")
        assert localfault.kinds(run_dir) == [], k
    # A provenance refusal on a run that ssh'd to the resource: tagged and used, but a guard stop is the task's own.
    assert json.loads(_lf_handoff(p, tid, marker=prov, used=["box-a"])["data"]) == \
        {"local_fault": ["guard"], "used": ["box-a"], "own": "guard"}
    # A provenance refusal only, the resource never used: counted apart.
    assert json.loads(_lf_handoff(p, tid, "blocked", marker=prov)["data"]) == \
        {"local_fault": ["guard"], "used": [], "own": "guard"}
    s = mm.stats(p.db)["box-a"]
    assert s["failures"] == 1 and s["local"] == 1, s


def test_worker_role_and_provenance_denials_of_the_real_hook_are_logged_and_tag_the_run_local(env, monkeypatch):
    """Every refusal the tool hook gives is in the run's refusals.jsonl: a worker-role guard (a harness-only
    tool) as `worker_role`, a guard on untrusted input (the run's mark file) as `provenance`, so localfault
    tags a run that never used its resource local. A guard that logs its own kind keeps it, once."""
    p = make(env)
    from ttp import hook, localfault, untrusted
    from ttp.hook import REFUSALS_FILE

    def refusals(run_dir):
        return [json.loads(x) for x in (run_dir / REFUSALS_FILE).read_text().splitlines()]

    for i, (payload, kind) in enumerate((
            ({"tool_name": "CronCreate", "tool_input": {"cron": "* * * * *"}}, "worker_role"),
            ({"tool_name": "Bash", "tool_input": {"command": f"rm $TTP_RUN_DIR/{untrusted.RUN_MARK}"}}, "provenance"),
            ({"tool_name": "Write", "tool_input": {"file_path": f"/x/{untrusted.RUN_MARK}", "content": ""}},
             "provenance"))):
        run_dir = p.base / f"lf-hook-{i}"
        run_dir.mkdir()
        monkeypatch.setenv("TTP_RUN_DIR", str(run_dir))
        out, _ = hook.pre_tool_use({**payload, "cwd": str(p.base)})
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", payload
        rows = refusals(run_dir)
        assert [r["kind"] for r in rows] == [kind] and rows[0]["reason"].startswith("tt-project: "), rows
        assert localfault.kinds(run_dir) == ["guard"], payload
    # An allowed call logs nothing; a guard that logs its own kind (no_device here) is not logged again.
    run_dir = p.base / "lf-hook-ok"
    run_dir.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run_dir))
    hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(p.base)})
    assert not (run_dir / REFUSALS_FILE).exists()
    monkeypatch.setattr(hook, "device_command", lambda commands, cmd: hook._log_refusal(cmd, kind="no_device") or "no")
    out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "tt-smi -r 0"}, "cwd": str(p.base)})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert [r["kind"] for r in refusals(run_dir)] == ["no_device"] and localfault.kinds(run_dir) == []


def test_hand_off_marks_a_tasks_own_stop_but_not_one_that_reports_the_machine_failing(env):
    """Through the daemon's hand-off path: a blocked hand-off waiting on its retry_when probe, or on an open
    dependency, carries the own-stop marker; one whose summary reports an unreachable host or a timeout does not."""
    p = make(env)
    from ttp import machines as mm
    mm.add("box-w", tags="cpu")
    tid = p.db.add_task("soak", "s", kind="work", tier="light", origin="user", labels=["resource:box-w"])
    dep = p.db.add_task("first", "s", kind="work", tier="light", origin="user")
    ev = _lf_handoff(p, tid, "blocked", question="should it go on?", retry_when="test -e /soak/done", summary="waiting for the soak to finish")
    assert json.loads(ev["data"]) == {"own": "wait"}
    ev = _lf_handoff(p, tid, "blocked", question="should it go on?", retry_when="test -e /soak/done", summary="ssh 255: host unreachable")
    assert ev["data"] is None
    assert mm.stats(p.db)["box-w"]["failures"] == 1
    p.db.update_task(tid, depends_on=[dep])
    ev = _lf_handoff(p, tid, "failed", summary="could not go on")
    assert json.loads(ev["data"]) == {"own": "dependency"}
    assert mm.stats(p.db)["box-w"]["failures"] == 1
    ev = _lf_handoff(p, tid, "failed", summary="box-w timed out mid-run")   # the machine failed: counted though a dependency is open
    assert ev["data"] is None and mm.stats(p.db)["box-w"]["failures"] == 2


def test_a_budget_stop_and_a_spent_wait_limit_are_the_tasks_own_stop(env):
    """Through the daemon's hand-off path: a run that ended on its dollar budget, and a waiting hand-off past
    budget.max_waits, carry the own-stop marker, so machines.stats counts no failure of the machine."""
    p = make(env)
    from ttp import machines as mm, turnsize
    from ttp.providers.base import RunUsage
    mm.add("box-w", tags="cpu")
    tid = p.db.add_task("soak", "s", kind="work", tier="light", origin="user", labels=["resource:box-w"])
    ev = _lf_handoff(p, tid, "failed", usage=RunUsage(cost_usd=0.1, extra={"subtype": turnsize.OVER}))
    assert json.loads(ev["data"]) == {"own": "budget"}
    p.db.update_task(tid, result=json.dumps({"waits": 10 ** 6}))
    ev = _lf_handoff(p, tid, "waiting", retry_when="false", summary="waiting for the soak")
    assert json.loads(ev["data"]) == {"own": "run limit"}, (ev["kind"], ev["data"])
    assert mm.stats(p.db)["box-w"]["failures"] == 0


def test_own_stop_marker_keeps_the_notes_saved_on_the_run_and_judges_the_jobs_of_this_hand_off(env, monkeypatch):
    """The marker is added to the run note now in the db (its other keys stay), and the own-jobs stop reads the
    task as this hand-off stored it, not as the previous hand-off left it."""
    p = make(env)
    from ttp import holdescalate
    tid = p.db.add_task("soak", "s", kind="work", tier="light", origin="user")
    saved = {"not_waste": "its checks ran", "route": {"arm": "claude"}, "session_id": "s-1"}
    ev = _lf_handoff(p, tid, "blocked", run_note=saved, question="should it go on?", retry_when="test -e /soak/done", summary="waiting")
    assert json.loads(ev["data"]) == {"own": "wait"}
    assert p.last_run_note == {**saved, "own": "wait"}
    seen = []
    monkeypatch.setattr(holdescalate, "own_jobs_run", lambda db, t, now: seen.append(t["result"]) or "live job" in t["result"])
    p.db.update_task(tid, result=json.dumps({"summary": "waits on its live job"}))
    ev = _lf_handoff(p, tid, "failed", summary="gave up", retry_when="")
    assert ev["data"] is None and "live job" not in seen[-1]
    ev = _lf_handoff(p, tid, "failed", summary="its live job still runs")
    assert json.loads(ev["data"]) == {"own": "own jobs"}
