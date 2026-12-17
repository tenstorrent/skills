# State-prune tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file. Add new
# stateprune.py tests here.
from __future__ import annotations

import json
import os
import time

_SP_DISK = {"state_keep_newest": 1, "state_keep_days": 14}


def _sp_project(tmp_path):
    """A project with only what the prune reads: a database and a config the daemon accepts."""
    from ttp.project import Project
    p = Project(tmp_path / "tt-project")
    p.harness.mkdir(parents=True, exist_ok=True)
    (p.harness / "project.json").write_text(json.dumps({"name": "sprune"}))
    return p


def _sp_run(p, rid, task=None, status="ok", age_d=20.0, files=("result.json", "output.jsonl"), text='{"status": "done"}'):
    """A run folder of `age_d` days with its runs row: the shape the daemon really stores."""
    d = p.runs / str(rid)
    d.mkdir(parents=True)
    for name in files:
        (d / name).write_text(json.dumps([{"name": "job", "status": "running", "rc": str(d / "job.rc")}])
                              if name == "detached.json"
                              else text if name == "result.json" else "content")
    p.db.x("INSERT INTO runs(id, task, role, started, ended, status, dir) VALUES(?,?,?,?,?,?,?)",
           (rid, task, "worker", time.time() - age_d * 86400, time.time() - age_d * 86400 + 10, status, str(d)))
    os.utime(d, (time.time() - age_d * 86400,) * 2)
    return d


def test_state_prune_keeps_open_running_and_in_flight_runs_and_the_recent(env, tmp_path):
    from ttp import stateprune
    p = _sp_project(tmp_path)
    done = p.db.add_task("done", "s", status="done")
    open_ = p.db.add_task("open", "s", status="queued")
    gone = _sp_run(p, 101, done, age_d=20)                       # the one prunable item
    _sp_run(p, 102, open_, age_d=25)                             # a waiting task's run: kept
    _sp_run(p, 103, done, status="running", age_d=25)            # the run is running: kept
    _sp_run(p, 104, done, age_d=25, files=("result.json", "detached.json", "job.log"))
    _sp_run(p, 105, done, age_d=25, files=("notes-to.jsonl",))   # an unfiled note: kept
    _sp_run(p, 107, None, age_d=25)                              # no runs row: kept
    p.db.x("DELETE FROM runs WHERE id=107")
    _sp_run(p, 106, done, age_d=1)                               # recent: kept
    got = stateprune.prune_plan(p, _SP_DISK)
    assert [r["path"] for r in got["prune"]] == [str(gone)], got["prune"]
    kept = got["kinds"]["runs"]["kept"]
    assert got["kinds"]["runs"]["prunable"] == 1 and got["kinds"]["runs"]["bytes"] > 0
    assert kept == {"an open task's run": 1, "the run is running": 1, "within keep_newest": 1,
                    "a job has not written its exit code": 1, "a note is still unfiled": 1,
                    "it has no run record": 1}, kept


def test_state_prune_keeps_the_newest_n_and_prunes_completed_beyond_it(env, tmp_path):
    from ttp import stateprune
    p = _sp_project(tmp_path)
    t = p.db.add_task("done", "s", status="done")
    for rid, age in ((1, 40), (2, 30), (3, 20)):
        _sp_run(p, rid, t, age_d=age)
    _sp_run(p, 4, t, age_d=10)                    # beyond keep_newest, within keep_days: kept
    _sp_run(p, 5, t, age_d=2)
    got = stateprune.prune_plan(p, {**_SP_DISK, "state_keep_newest": 1})
    assert [r["path"] for r in got["prune"]] == [str(p.runs / "1"), str(p.runs / "2"), str(p.runs / "3")]
    assert got["kinds"]["runs"]["kept"] == {"within keep_newest": 1, "newer than keep_days": 1}


def test_a_declared_prune_path_follows_its_own_rules_and_stays_off_forbidden_folders(env, tmp_path):
    from ttp import stateprune
    p = _sp_project(tmp_path)
    for name, age in (("w-old1", 30), ("w-old2", 20), ("w-new", 2)):
        d = p.state / "watch" / name
        d.mkdir(parents=True)
        (d / "out.txt").write_text("x" * 4096)
        os.utime(d, (time.time() - age * 86400,) * 2)
    for rel in ("archive/keep", "worktrees/wt", "scratch/x"):
        d = p.state / rel
        d.mkdir(parents=True)
        (d / "f.txt").write_text("x")
        os.utime(d, (time.time() - 40 * 86400,) * 2)
    got = stateprune.prune_plan(p, {"state_prune_paths": [
        {"glob": "watch/*", "keep_newest": 1, "keep_days": 7},
        {"glob": "archive/*", "keep_newest": 0, "keep_days": 0},
        {"glob": "scratch/*", "keep_newest": 0, "keep_days": 0}]})
    assert all(r["path"].startswith(str(p.state) + os.sep) for r in got["prune"])
    assert all(pathlib.Path(r["path"]).relative_to(p.state).parts[0] not in ("archive", "worktrees")
               for r in got["prune"])                        # nothing outside state/, never those two
    assert [str(pathlib.Path(r["path"]).relative_to(p.state)) for r in got["prune"]] \
        == ["scratch/x", "watch/w-old1", "watch/w-old2"]     # the declared entry's own keep rules


def test_a_dry_run_changes_nothing_and_reports_bytes_then_a_real_prune_stubs_and_logs(env, tmp_path):
    from ttp import stateprune
    p = _sp_project(tmp_path)
    d = _sp_run(p, 9, p.db.add_task("done", "s", status="done"), age_d=20,
                files=("result.json", "big.bin"), text='{"status": "done", "summary": "finished"}')
    (d / "big.bin").write_bytes(b"\0" * 8192)
    got = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 14})
    assert got["kinds"]["runs"]["bytes"] >= 8192              # st_blocks of the folder it would free
    stateprune.prune_apply(p, got["prune"], dry_run=True)
    assert (d / "big.bin").exists() and not (p.state / "state-prune.jsonl").exists()
    stateprune.prune_apply(p, got["prune"])
    assert not (d / "big.bin").exists()
    assert json.loads((d / "result.json").read_text())["status"] == "done"   # the kept stub
    lines = (p.state / "state-prune.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1 and set(json.loads(lines[0])) >= {"ts", "path", "bytes", "files", "reason"}


def test_nothing_is_pruned_while_a_worktree_prune_holds_the_prune_lock(env, tmp_path):
    import fcntl
    from ttp import stateprune
    p = _sp_project(tmp_path)
    d = _sp_run(p, 9, p.db.add_task("done", "s", status="done"), age_d=20, files=("result.json", "big.bin"))
    rows = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 14})["prune"]
    p.state.mkdir(parents=True, exist_ok=True)
    fd = os.open(p.state / "prune.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        lines, pruned = stateprune.prune_apply(p, rows)
        assert "prune.lock" in lines[0] and pruned == []   # nothing pruned while the lock is held
        assert (d / "big.bin").exists() and not (p.state / "state-prune.jsonl").exists()
    finally:
        os.close(fd)
    stateprune.prune_apply(p, rows)
    assert not (d / "big.bin").exists()


def test_a_folder_a_queued_job_or_open_task_names_is_kept(env, tmp_path):
    from ttp import stateprune
    p = _sp_project(tmp_path)
    t = p.db.add_task("done", "s", status="done")
    _sp_run(p, 21, t, age_d=25)                     # a queued job's run: kept
    q = p.state / "detach-queue"
    q.mkdir(parents=True)
    (q / "21-soak.json").write_text(json.dumps({"rc": str(p.runs / "21" / "soak.rc")}))
    _sp_run(p, 22, t, age_d=25)                      # named by an open task's probe: kept
    p.db.add_task("open", "s", status="queued")
    p.db.x("UPDATE tasks SET result=? WHERE id=(SELECT MAX(id) FROM tasks)",
           (json.dumps({"retry_when": f"ttp checks --result {p.runs / '22'}"}),))
    _sp_run(p, 23, t, age_d=25, files=("result.json", "worktree-leftovers"))   # leftovers a sweep moved: kept
    _sp_run(p, 24, t, age_d=25)                       # named by an open task's spec: kept
    p.db.add_task(f"open0 {p.runs / '24'}", f"read {p.runs / '24'}/out", status="queued")
    r = p.state / "check-reports" / ("a" * 32)       # a receipt with checks running: kept
    r.mkdir(parents=True)
    (r / "checks.running").write_text(json.dumps({"pid": os.getpid()}))
    os.utime(r, (time.time() - 25 * 86400,) * 2)
    p.db.add_task("open2", "s", status="queued")
    p.db.x("UPDATE tasks SET result=? WHERE id=(SELECT MAX(id) FROM tasks)",
           (json.dumps({"retry_when": "nothing"}),))
    got = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 0})
    assert got["prune"] == [], got["prune"]
    kept = {k: got["kinds"][k]["kept"] for k in ("runs", "receipts")}
    assert kept["runs"] == {"an open task or queued job names it": 3, "a worker's worktree or its leftovers are in it": 1}, kept
    assert kept["receipts"] == {"the checks are running": 1}, kept


def test_the_cli_prunes_state_and_keeps_task_show_working(env, tmp_path, capsys):
    from ttp import cli
    p = make(env)
    cfg = json.loads((p.harness / "project.json").read_text())
    cfg.setdefault("disk", {})["state_keep_newest"] = 0     # one run: the newest-N rule keeps it otherwise
    (p.harness / "project.json").write_text(json.dumps(cfg))
    tid = p.db.add_task("done thing", "spec", status="done")
    d = p.runs / "77"
    d.mkdir(parents=True)
    (d / "result.json").write_text('{"status": "done", "summary": "all good"}')
    (d / "output.jsonl").write_text("{}")
    os.utime(d, (time.time() - 40 * 86400,) * 2)
    p.db.x("INSERT INTO runs(id, task, role, started, ended, status, dir) VALUES(?,?,?,?,?,?,?)",
           (77, tid, "worker", 1, 2, "ok", str(d)))
    cli.main(["prune", p.name, "--state", "--dry-run"])
    out = capsys.readouterr().out
    assert (d / "output.jsonl").exists(), "the dry run changed the run folder"
    assert "would free" in out and "st_blocks" in out and "kept:" in out
    cli.main(["prune", p.name, "--state"])
    assert not (d / "output.jsonl").exists(), "the prune left the run folder as it was"
    assert json.loads((d / "result.json").read_text())["status"] == "done", "the stub lost the outcome"
    assert (p.state / "state-prune.jsonl").is_file(), "no manifest line was written"
    cli.main(["task", p.name, "show", str(tid)])   # the stub keeps the task's run lookup working
    assert "done thing" in capsys.readouterr().out


def test_a_pruned_run_stays_in_order_is_not_listed_again_and_finished_markers_do_not_keep_it(env, tmp_path):
    from ttp import stateprune
    p = _sp_project(tmp_path)
    t = p.db.add_task("done", "s", status="done")
    old = _sp_run(p, 1, t, age_d=30, files=("result.json", "out.log", "checks.running"))
    (old / "checks.running").write_text(json.dumps({"pid": os.getpid(), "ended": 1, "rc": 0}))   # ended: no hold
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    _sp_run(p, 2, None, age_d=30)                              # a run of no task: its own status decides
    got = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 14})
    assert [r["path"] for r in got["prune"]] == [str(old), str(p.runs / "2")], got["prune"]
    stateprune.prune_apply(p, got["prune"])
    assert sorted(x.name for x in old.iterdir()) == ["result.json"]
    assert abs(old.stat().st_mtime - (time.time() - 30 * 86400)) < 60, "the stub took the time of the prune"
    again = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 14})
    assert again["prune"] == [] and again["kinds"]["runs"]["kept"] == {"already pruned to its stub": 2}


def test_a_declared_glob_stays_in_state_and_a_receipt_an_open_check_or_follow_up_names_is_kept(env, tmp_path):
    from ttp import stateprune
    p = _sp_project(tmp_path)
    t = p.db.add_task("done", "s", status="done")
    out = tmp_path / "outside" / "x"
    out.mkdir(parents=True)
    old = (time.time() - 40 * 86400,) * 2
    for rel in ("keepme/x", "runs/9"):
        (p.state / rel).mkdir(parents=True)
        os.utime(p.state / rel, old)
    got = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 0, "state_prune_paths": [
        {"glob": "../../outside/*", "keep_newest": 0, "keep_days": 0}, {"glob": str(tmp_path / "*"),
         "keep_newest": 0, "keep_days": 0}, {"glob": "*", "keep_newest": 0, "keep_days": 0},
        {"glob": "runs/*", "keep_newest": 0, "keep_days": 0}]})
    assert [r["path"] for r in got["prune"]] == [str(p.state / "keepme")], got["prune"]   # not runs/, not outside
    live, named, done, asked = (p.state / "check-reports" / (c * 32) for c in "abcd")
    for kind in ("ask", "alert"):   # an unanswered ask keeps a folder, an old alert does not
        p.db.x("INSERT INTO messages(ts,direction,kind,text,handled) VALUES(?,?,?,?,?)",
               (time.time(), "out", kind, f"look in {asked if kind == 'ask' else done}", 0))
    for d in (live, named, done, asked):
        d.mkdir(parents=True)
        os.utime(d, old)
    (p.state / "check-runs" / live.name).mkdir(parents=True)             # its allocation is not finished
    p.db.x("INSERT INTO events(ts,source,kind,text,status,task) VALUES(?,?,?,?,?,?)",
           (time.time(), "task:1", "followup_proposed", f"probe {named}", "queued", t))
    got = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 0})
    assert [r["path"] for r in got["prune"] if r["kind"] == "receipts"] == [str(done)], got["prune"]


def test_prune_apply_reports_only_the_rows_it_really_pruned(env, tmp_path):
    """What prune_apply returns as pruned is what it deleted: a row whose folder moved on since the
    plan is kept whole and never counted as freed."""
    from ttp import stateprune
    p = _sp_project(tmp_path)
    t = p.db.add_task("done", "s", status="done")
    _sp_run(p, 8, t, age_d=30, files=("result.json", "one.bin"))
    changed = _sp_run(p, 9, t, age_d=30, files=("result.json", "two.bin"))
    rows = stateprune.prune_plan(p, {"state_keep_newest": 0, "state_keep_days": 14})["prune"]
    assert len(rows) == 2
    os.utime(changed, (time.time(),) * 2)               # it moved on since the plan: kept whole
    lines, pruned = stateprune.prune_apply(p, rows)
    assert [r["path"] for r in pruned] == [str(p.runs / "8")], pruned
    assert any("changed since the plan; kept" in line for line in lines)
    assert (changed / "two.bin").exists() and not (p.runs / "8" / "one.bin").exists()


def test_the_cli_prints_the_bytes_it_freed_not_the_plan_when_a_lock_holds_the_prune(env, tmp_path, capsys):
    """The total the CLI prints after the apply comes from the rows actually pruned: a held
    prune.lock never reports the plan's bytes as freed."""
    import fcntl
    from ttp import cli
    p = make(env)
    cfg = json.loads((p.harness / "project.json").read_text())
    cfg.setdefault("disk", {})["state_keep_newest"] = 0     # one run: the newest-N rule keeps it otherwise
    (p.harness / "project.json").write_text(json.dumps(cfg))
    tid = p.db.add_task("done thing", "spec", status="done")
    d = p.runs / "78"
    d.mkdir(parents=True)
    (d / "result.json").write_text('{"status": "done", "summary": "all good"}')
    (d / "output.jsonl").write_text("{}")
    os.utime(d, (time.time() - 40 * 86400,) * 2)
    p.db.x("INSERT INTO runs(id, task, role, started, ended, status, dir) VALUES(?,?,?,?,?,?,?)",
           (78, tid, "worker", 1, 2, "ok", str(d)))
    p.state.mkdir(parents=True, exist_ok=True)
    fd = os.open(p.state / "prune.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        cli.main(["prune", p.name, "--state"])
        out = capsys.readouterr().out
        assert "a worktree prune holds state/prune.lock" in out, out
        assert "freed 0.00 GB in 0 folder(s)" in out, out
        assert "freeing" not in out, out      # the plan's bytes are never announced as being freed
        assert (d / "output.jsonl").exists(), "the lock holder's folders stay"
    finally:
        os.close(fd)
    cli.main(["prune", p.name, "--state"])
    out = capsys.readouterr().out
    assert not (d / "output.jsonl").exists(), "the prune ran once the lock was free"
    row = json.loads((p.state / "state-prune.jsonl").read_text().splitlines()[0])
    assert f"freed {row['bytes'] / 1e9:.2f} GB in 1 folder(s)" in out, out   # the pruned row's own bytes
