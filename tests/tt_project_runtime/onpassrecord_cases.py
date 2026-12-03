# Recording an on_pass_cmd's hand-off tests of tests/test_tt_project_runtime.py, which runs this file in its
# own namespace (see _include_cases there). Add new tests of how a finished on_pass_cmd is recorded here.
from __future__ import annotations

_COUNTED_DONE = ('echo start >> "$COUNT"; printf \'{"status":"done","summary":"published"}\' > "$TTP_RESULT"')


def _counted_on_pass_task(p, tmp_path, monkeypatch):
    """A task waiting on a passed probe whose on_pass_cmd records each start in `count` and writes a done
    result; the task id, its run dir and the start count file."""
    count = tmp_path / "starts"
    monkeypatch.setenv("COUNT", str(count))
    tid, run_dir = _on_pass_cmd_task(p, tmp_path, _COUNTED_DONE)
    return tid, run_dir, count


def _starts(count):
    return count.read_text().split() if count.exists() else []


def test_an_on_pass_cmd_that_wrote_done_is_recorded_after_one_start_when_its_hand_off_overruns_the_tick_step(
        env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod, stepclock
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    tid, run_dir, count = _counted_on_pass_task(p, tmp_path, monkeypatch)
    _settle_probe(d, tid)
    assert tid in d._on_pass, p.db.task(tid)["blocked_reason"]
    d._on_pass[tid][0].wait(120)
    # The hand-off's own prefetch (the slop review of its diff, a push remote question) runs past the step budget.
    monkeypatch.setattr(dmod.Daemon, "_prefetch_remote", lambda self, *a, **kw: time.sleep(5))
    stepclock.begin("probe_waiting", 0.2, 0.1)
    try:
        with pytest.raises(stepclock.StepBudgetSpent):   # the step ends once the hand-off is recorded
            d._poll_on_pass(time.time())
    finally:
        stepclock.end()
    task = p.db.task(tid)
    assert task["status"] == "done", (task["status"], task["blocked_reason"])
    assert json.loads(task["result"])["summary"] == "published"
    # Later passes of its probe start nothing: the wait is over, and the command ran once.
    d.probe_waiting()
    assert _starts(count) == ["start"]


def test_a_valid_result_from_an_earlier_start_is_adopted_not_run_again(env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    tid, run_dir, count = _counted_on_pass_task(p, tmp_path, monkeypatch)
    _settle_probe(d, tid)
    d._on_pass[tid][0].wait(120)
    # Recording fails once (the daemon died or errored after the command ended), leaving its result on disk.
    real = dmod.Daemon._finish_rounds
    monkeypatch.setattr(dmod.Daemon, "_finish_rounds", lambda self, t: (_ for _ in ()).throw(RuntimeError("db busy")))
    d._poll_on_pass(time.time())
    monkeypatch.setattr(dmod.Daemon, "_finish_rounds", real)
    task = p.db.task(tid)
    assert task["status"] == "queued" and tid not in d._on_pass
    assert (run_dir / "on_pass" / "result.json").exists()
    d2 = dmod.Daemon(p.base)   # a restarted daemon knows nothing of the first one's command
    _settle_probe(d2, tid)
    d2.probe_waiting()
    task = p.db.task(tid)
    assert task["status"] == "done", (task["status"], task["blocked_reason"])
    assert json.loads(task["result"])["summary"] == "published"
    assert _starts(count) == ["start"], "the command ran again"


def test_a_failed_exit_is_not_adopted_even_with_a_valid_result_on_disk(env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    count = tmp_path / "starts"
    monkeypatch.setenv("COUNT", str(count))
    tid, run_dir = _on_pass_cmd_task(p, tmp_path, 'echo start >> "$COUNT"; '
                                     'printf \'{"status":"done","summary":"x"}\' > "$TTP_RESULT"; exit 3')
    _settle_on_pass(d, tid)
    task = p.db.task(tid)
    assert task["status"] != "done" and "exit 3" in json.loads(task["result"])["woke"], dict(task)
    assert task["blocked_reason"].startswith("on_pass_cmd ended, hand-off not recorded: exit 3"), task["blocked_reason"]
    # Its valid result came with a failed exit: a later start of the wait does not adopt it.
    out = run_dir / "on_pass"
    assert (out / "result.json").exists() and (out / "exit").read_text().strip() == "3"
    assert dmod.Daemon._adopted_on_pass(out, {"cmd": "x", "n": 1}) is False
    assert dmod.Daemon._adopted_on_pass(out, {"cmd": "x", "n": 1}, {"status": "done", "summary": "y"}) is False
    assert _starts(count) == ["start"]


def test_a_wait_whose_command_ended_unrecorded_says_so_and_a_third_start_raises_one_alarm(env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    tid, run_dir, count = _counted_on_pass_task(p, tmp_path, monkeypatch)
    _settle_probe(d, tid)
    d._on_pass[tid][0].wait(120)
    monkeypatch.setattr(dmod.Daemon, "_finish_rounds", lambda self, t: (_ for _ in ()).throw(RuntimeError("db busy")))
    d._poll_on_pass(time.time())
    why = p.db.task(tid)["blocked_reason"]
    assert why.startswith("on_pass_cmd ended, hand-off not recorded: ") and "db busy" in why, why
    assert "running its on_pass_cmd" not in why
    # Three starts for one wait (a command that wrote nothing, its daemon lost each time) raise one alarm.
    tid, run_dir = _on_pass_cmd_task(p, tmp_path, "true")
    for i in range(4):
        assert d._start_on_pass(p.db.task(tid), time.time()) is True
        d._on_pass.pop(tid)[0].wait(60)
        alarms = p.db.q("SELECT * FROM events WHERE kind='on_pass_restarts' AND task=?", (tid,))
        assert len(alarms) == (1 if i >= 2 else 0), (i, [a["text"] for a in alarms])
    assert "3 times" in alarms[0]["text"]


def test_a_record_past_the_tick_budget_still_keeps_its_branch_steps(env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod, stepclock
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    tid, run_dir, count = _counted_on_pass_task(p, tmp_path, monkeypatch)
    _settle_probe(d, tid)
    d._on_pass[tid][0].wait(120)
    steps = []
    monkeypatch.setattr(dmod.Daemon, "_prefetch_remote", lambda self, *a, **kw: steps.append("prefetch"))
    monkeypatch.setattr(dmod.Daemon, "_rescue_detached", lambda self, *a, **kw: steps.append("rescue"))
    monkeypatch.setattr(dmod.Daemon, "_adopt_own_branch", lambda self, *a, **kw: steps.append("adopt"))
    checks = []
    monkeypatch.setattr(dmod.handoffcheck, "prefetch", lambda *a, **kw: checks.append("checks"))
    monkeypatch.setattr(stepclock, "over", lambda: True)   # the budget is spent before the record starts
    d._poll_on_pass(time.time())
    assert steps == ["rescue", "adopt"], steps
    assert checks == ["checks"], checks   # the project's hand-off checks still run before the finish's write lock
    assert p.db.task(tid)["status"] == "done" and _starts(count) == ["start"]


def test_a_record_past_the_tick_budget_logs_a_branch_step_that_fails_and_still_records(env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod, stepclock
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    tid, run_dir, count = _counted_on_pass_task(p, tmp_path, monkeypatch)
    _settle_probe(d, tid)
    d._on_pass[tid][0].wait(120)

    def fail(*a, **kw):
        raise OSError("remote unreachable")
    monkeypatch.setattr(dmod.Daemon, "_prefetch_remote", lambda self, *a, **kw: None)
    monkeypatch.setattr(dmod.handoffcheck, "prefetch", fail)
    monkeypatch.setattr(stepclock, "over", lambda: True)
    d._poll_on_pass(time.time())
    assert "the hand-off checks failed to run early: OSError: remote unreachable" in (p.logs / "daemon.log").read_text()
    assert p.db.task(tid)["status"] == "done" and _starts(count) == ["start"]


def test_a_command_that_exited_0_without_a_result_is_not_run_again_when_recording_its_on_pass_failed(
        env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    count = tmp_path / "starts"
    monkeypatch.setenv("COUNT", str(count))
    tid, run_dir = _on_pass_cmd_task(p, tmp_path, 'echo start >> "$COUNT"')
    task = p.db.task(tid)
    fallback = {"status": "done", "summary": "published"}
    assert d._start_on_pass(task, time.time(), fallback=fallback) is True
    d._on_pass[tid][0].wait(60)
    real = dmod.Daemon._finish_rounds
    monkeypatch.setattr(dmod.Daemon, "_finish_rounds", lambda self, t: (_ for _ in ()).throw(RuntimeError("db busy")))
    d._poll_on_pass(time.time())
    assert _starts(count) == ["start"] and tid not in d._on_pass
    monkeypatch.setattr(dmod.Daemon, "_finish_rounds", real)
    # The next pass of its probe adopts the exit 0 it saw instead of running the command again.
    assert d._start_on_pass(p.db.task(tid), time.time(), fallback=fallback) is True
    assert _starts(count) == ["start"], _starts(count)
    assert "recording the result its earlier start left" in p.db.task(tid)["blocked_reason"]


def test_each_then_stage_runs_its_command_even_when_it_is_the_same_command(env, monkeypatch, tmp_path):
    """The start count and exit an earlier stage left are not the next stage's: its command starts."""
    p = make(env)
    d = _then_daemon(p, monkeypatch)
    count = tmp_path / "starts"
    monkeypatch.setenv("COUNT", str(count))
    cmd = 'echo start >> "$COUNT"'
    tid, _ = _then_task(p, tmp_path, [{"retry_when": "true", "on_pass_cmd": cmd}], on_pass_cmd=cmd,
                        on_pass={"status": "done", "summary": "published"})
    _settle_on_pass(d, tid)
    assert json.loads(p.db.task(tid)["result"]).get("then_stage") == 1, p.db.task(tid)["blocked_reason"]
    _settle_on_pass(d, tid)
    task = p.db.task(tid)
    assert task["status"] == "done", (task["status"], task["blocked_reason"])
    assert _starts(count) == ["start", "start"], "the last stage adopted the first stage's exit"


def test_a_step_stop_during_the_record_is_raised_again_once_the_hand_off_is_recorded(env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod, stepclock
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    tid, run_dir, count = _counted_on_pass_task(p, tmp_path, monkeypatch)
    _settle_probe(d, tid)
    d._on_pass[tid][0].wait(120)

    def cut(self, *a, **kw):
        raise stepclock.StepBudgetSpent("probe_waiting")
    monkeypatch.setattr(dmod.Daemon, "_prefetch_remote", cut)
    with pytest.raises(stepclock.StepBudgetSpent):   # the step still ends: nothing swallows its stop
        d._poll_on_pass(time.time())
    assert p.db.task(tid)["status"] == "done" and _starts(count) == ["start"]


def test_a_record_that_keeps_failing_raises_the_alarm_though_the_command_never_runs_again(env, monkeypatch, tmp_path):
    p = make(env)
    from ttp import daemon as dmod
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    d = dmod.Daemon(p.base)
    tid, run_dir, count = _counted_on_pass_task(p, tmp_path, monkeypatch)
    _settle_probe(d, tid)
    d._on_pass[tid][0].wait(120)
    monkeypatch.setattr(dmod.Daemon, "_finish_rounds", lambda self, t: (_ for _ in ()).throw(RuntimeError("db busy")))
    for _ in range(3):   # each pass adopts the result, and its record fails again
        d._poll_on_pass(time.time())
        d._start_on_pass(p.db.task(tid), time.time())
    assert _starts(count) == ["start"]
    assert len(p.db.q("SELECT * FROM events WHERE kind='on_pass_restarts' AND task=?", (tid,))) == 1
