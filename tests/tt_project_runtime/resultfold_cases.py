# Result fold tests (resultfold.py) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): a waiting task's own detached jobs hand in result rows without a
# worker run per row. Add new tests of that here.
from __future__ import annotations


def _fold_wait(p, tmp_path, reap, request, rows_n=0, after=0, job="sleep"):
    """A task asleep on `ttp detach --check <job> --rows <file> --after <after>` with a running (or, for
    job="true", an already ended) detached job; the rows file holds `rows_n` lines. Returns (tid, probe, rows file, rc)."""
    from ttp import detach
    run_dir = p.runs / f"fold-{len(list(p.runs.glob('fold-*')))}"
    run_dir.mkdir(parents=True, exist_ok=True)
    request.addfinalizer(lambda: reap(tmp_path))   # the detached job outlives its test
    cmd = ["sleep", "60"] if job == "sleep" else ["true"]
    r = _ttp_run(p, "detach", "soak", "--", *cmd, env={"TTP_RUN_DIR": str(run_dir)}, timeout=HANG_S)
    assert r.returncode == 0, r.stderr
    rc = (run_dir / "soak.rc").resolve()
    want = ("running", "queued") if job == "sleep" else ("ended",)
    assert _until_true(lambda: detach.state(rc)[0] in want), detach.state(rc)
    rows = run_dir / "rows.txt"
    rows.write_text("".join(f"row {i}\n" for i in range(rows_n)))
    probe = f"ttp detach --check {shlex.quote(str(rc))} --rows {shlex.quote(str(rows))} --after {after}"
    tid = p.db.add_task("run the long job", "s", kind="work", tier="standard", origin="user")
    p.db.x("INSERT INTO runs(task,role,provider,started,ended,status,dir) VALUES(?,?,?,?,?,?,?)",
           (tid, "worker", "fake", time.time() - 1800, time.time() - 900, "ok", str(run_dir)))
    p.db.update_task(tid, status="queued", not_before=time.time() + 3600, result=json.dumps(
        {"status": "waiting", "summary": "job running", "retry_after_s": 3600, "retry_when": probe,
         "waiting_since": time.time() - 900}))
    return tid, probe, rows, rc


def _fold_daemon(p):
    from ttp import daemon as dmod
    d = dmod.Daemon(p.base)
    d._start_probe = lambda *a, **k: None
    return d


def _probe_passed(d, tid, probe):
    d._probe_left = [(tid, object(), probe, 0, "", "", "")]   # its probe answered exit 0: a pass
    d.probe_waiting()


def _fold_runs(p, tid):
    return len(p.db.q("SELECT id FROM runs WHERE task=?", (tid,)))


def _fold_results(p, tid):
    from ttp import progress
    return [r for r in progress.entries(p.state) if r["kind"] == "result" and r.get("task") == str(tid)]


def test_new_result_rows_of_a_live_own_job_fold_into_the_record_and_wake_no_worker(env, tmp_path, reap_tmp_processes, request):
    p = make(env)
    tid, probe, rows, rc = _fold_wait(p, tmp_path, reap_tmp_processes, request, rows_n=3)
    d = _fold_daemon(p)
    runs = _fold_runs(p, tid)
    _probe_passed(d, tid, probe)
    assert (p.db.task(tid)["not_before"] or 0) > time.time() + 600, "a new row woke the task"
    assert "woke" not in json.loads(p.db.task(tid)["result"])
    assert _fold_runs(p, tid) == runs, "folding a result is no run"
    got = _fold_results(p, tid)
    assert len(got) == 1 and "3 new rows" in got[0]["reason"] and "row 2" in got[0]["reason"], got
    rows.write_text(rows.read_text() + "row 3\nrow 4\n")
    _probe_passed(d, tid, probe)
    got = _fold_results(p, tid)
    assert len(got) == 2 and "2 new rows" in got[1]["reason"] and "5 in all" in got[1]["reason"], got
    _probe_passed(d, tid, probe)   # the same rows again: nothing new to record
    assert len(_fold_results(p, tid)) == 2
    assert (p.db.task(tid)["not_before"] or 0) > time.time() + 600


def test_a_task_wakes_when_its_own_job_ended_even_with_new_rows(env, tmp_path, reap_tmp_processes, request):
    p = make(env)
    tid, probe, rows, rc = _fold_wait(p, tmp_path, reap_tmp_processes, request, rows_n=2, job="true")
    d = _fold_daemon(p)
    _probe_passed(d, tid, probe)
    assert (p.db.task(tid)["not_before"] or 0) <= time.time() + 600, "the ended job's pass must wake the task"
    assert _fold_results(p, tid) == [], "an ended job is for the worker to read, not folded"


def test_the_fold_ignores_rows_at_or_below_after_and_a_changed_probe_counts_again(env, tmp_path, reap_tmp_processes, request):
    from ttp import resultfold
    p = make(env)
    tid, probe, rows, rc = _fold_wait(p, tmp_path, reap_tmp_processes, request, rows_n=2, after=2)
    task = p.db.task(tid)
    assert resultfold.fold_own_rows(p, task, probe, time.time()) is False, "no rows past --after: not the rows that passed it"
    rows.write_text("a\nb\nc\n")
    assert resultfold.fold_own_rows(p, task, probe, time.time()) is True
    again = probe.replace("--after 2", "--after 1")
    assert resultfold.fold_own_rows(p, task, again, time.time()) is True   # a new probe: counted from its own --after
    assert [r["reason"].split(" new row")[0] for r in _fold_results(p, tid)] == ["1", "2"]
    assert resultfold.fold_own_rows(p, task, "ttp detach --check x --after 0", time.time()) is False, "no --rows: nothing to fold"


def test_the_fold_needs_every_checked_job_to_run(env, tmp_path, reap_tmp_processes, request):
    from ttp import resultfold
    p = make(env)
    tid, probe, rows, rc = _fold_wait(p, tmp_path, reap_tmp_processes, request, rows_n=2)
    task = p.db.task(tid)
    both = probe.replace("--rows", f"{shlex.quote(str(tmp_path / 'nojob.rc'))} --rows")
    assert resultfold.fold_own_rows(p, task, both, time.time()) is False, "a job nobody recorded is not a running one"
    assert resultfold.fold_own_rows(p, task, probe, time.time()) is True


def test_rows_args_reads_the_rows_file_and_after_in_either_form(env):
    from ttp import detach
    assert detach.rows_args("ttp detach --check j --rows r.txt --after 4") == ("r.txt", 4)
    assert detach.rows_args("ttp detach --check j --rows=r.txt --after=4") == ("r.txt", 4)
    assert detach.rows_args("ttp detach --check j --rows r.txt") == ("r.txt", 0)
    assert detach.rows_args("ttp detach --check j") is None
    assert detach.rows_args("ttp detach --check j --rows r.txt --after x") is None
    assert detach.rows_args("ttp detach --check j --host h --rows r.txt --after 1") is None


def test_a_growing_rows_file_is_the_waits_own_job_progress(env, tmp_path, reap_tmp_processes, request):
    from ttp import detach
    p = make(env)
    tid, probe, rows, rc = _fold_wait(p, tmp_path, reap_tmp_processes, request, rows_n=1)
    old = time.time() - 7200
    os.utime(rows, (old, old))
    base = detach.last_progress(probe, None)
    os.utime(rows, None)
    assert detach.last_progress(probe, None) > base
