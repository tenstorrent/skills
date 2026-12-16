# GLM work share and wave gate (glmshare.py, `ttp stats --glm-share`) tests of tests/test_tt_project_runtime.py,
# which runs this file in its own namespace (see _include_cases there). Add new glmshare tests here.
from __future__ import annotations

_GS_GLM = "example-org/GLM-9"


def _gs_task(p, kind="code", status="done", labels=()):
    tid = p.db.add_task(f"t {kind} {len(p.db.q('SELECT id FROM tasks'))}", "Do it.", kind=kind, tier="standard",
                        origin="coordinator", priority=3, labels=list(labels))
    p.db.x("UPDATE tasks SET status=? WHERE id=?", (status, tid))
    return tid


def _gs_run(p, task, start, hours, provider="chat", model=_GS_GLM, role="worker", note=None):
    return p.db.x("INSERT INTO runs(task,role,provider,model,started,ended,status,cost_usd,note) VALUES(?,?,?,?,?,?,?,?,?)",
                  (task, role, provider, model, start, None if hours is None else start + hours * 3600, "done", 0.0,
                   json.dumps(note or {})))


def _gs_review(p, of, status):
    return _gs_task(p, kind="review", status=status, labels=[f"auto_review:{of}"])


def test_glm_share_counts_model_hours_and_runs_per_role_and_quality_per_arm(env, capsys):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 20 * 3600
    _gs_run(p, None, t, 1, provider="claude", model="opus", role="coordinator")
    _gs_run(p, None, t, 1, role="coordinator")                                   # a coordinator turn on GLM
    a = _gs_task(p)                                                              # glm arm by its record
    p.db.set_kv(f"glm_work_arm:{a}", {"arm": "glm", "why": "covered", "ts": t})
    _gs_run(p, a, t, 2)
    _gs_review(p, a, "done")
    b = _gs_task(p, status="failed")                                             # holdout: the Claude arm
    p.db.set_kv(f"glm_work_arm:{b}", {"arm": "holdout", "why": "holdout", "ts": t})
    _gs_run(p, b, t, 1, provider="claude", model="opus")
    rb = _gs_review(p, b, "failed")
    fix = _gs_task(p, labels=[f"review_fix:{rb}", f"continues:{b}"])
    p.db.x("INSERT INTO events(ts,source,kind,text,task) VALUES(?,?,?,?,?)",
           (t + 9000, "user", "task_requeued", f"#{b} requeued from failed by the user", b))
    c = _gs_task(p, kind="work")                                                 # routed, fell back to Claude
    _gs_run(p, c, t, 0.5, provider="claude", model="opus", note={"route": {"to": "chat", "fallback": "needs_opus"}})
    d = _gs_task(p, kind="work", labels=["needs_device", "resource:box-a-device"])   # device work on a lower-case glm
    _gs_run(p, d, t, 1, model="other-org/glm-mini")
    p.db.x("INSERT INTO events(ts,source,kind,text,task) VALUES(?,?,?,?,?)", (t + 600, "watcher", "device_hang", "box-a-device hung", d))
    r = _gs_task(p, kind="review")
    _gs_run(p, r, t, 0.5, provider="claude", model="opus")
    _gs_run(p, None, now - 3 * 86400, 5, provider="chat", role="coordinator")   # before the window: not counted
    _gs_run(p, c, now - 3600, None, provider="claude", model="opus")             # still running: up to now
    p.db.x("INSERT INTO ledger(ts,provider,usd) VALUES(?,?,?)", (t, "claude", 12.0))
    p.db.x("INSERT INTO ledger(ts,provider,usd) VALUES(?,?,?)", (t, "chat", 5.0))
    p.db.set_kv("corrections", [{"msg": "m", "ts": t}, {"msg": "old", "ts": now - 9 * 86400}])
    s = glmshare.report(p, now - 86400, now)
    # 8 runs, 8 model-hours; GLM: the coordinator turn 1h, code 2h, device 1h.
    assert (s["total"]["runs"], s["total"]["glm_runs"], s["total"]["hours"], s["total"]["glm_hours"]) == (8, 3, 8.0, 4.0)
    assert (s["total"]["hour_pct"], s["total"]["run_pct"]) == (50.0, 37.5)
    ro = s["roles"]
    assert (ro["coordinator"]["hours"], ro["coordinator"]["hour_pct"], ro["coordinator"]["run_pct"]) == (2.0, 50.0, 50.0)
    assert (ro["code"]["hours"], ro["code"]["glm_hours"], ro["code"]["hour_pct"]) == (3.0, 2.0, 66.7)
    assert (ro["work"]["hours"], ro["work"]["hour_pct"]) == (1.5, 0.0)
    assert (ro["device"]["hours"], ro["device"]["hour_pct"]) == (1.0, 100.0)
    assert (ro["review"]["hours"], ro["review"]["hour_pct"]) == (0.5, 0.0)
    assert ro["plan"]["hour_pct"] is None
    g, c_ = s["arms"]["glm"], s["arms"]["claude"]
    assert (g["tasks"], g["done"], g["failed"], g["reviewed"], g["first_pass_pct"], g["incidents"]) == (2, 2, 0, 1, 100.0, 1)
    assert (c_["tasks"], c_["done"], c_["failed"], c_["reopened"], c_["first_pass_pct"]) == (2, 1, 1, 1, 0.0)
    assert (c_["fix_rounds_per_reviewed"], c_["bounces"], c_["incidents"], c_["done_per_day"]) == (1.0, 1, 0, 1.0)
    assert fix not in (a, b, c, d)
    assert s["claude_usd_per_day"] == 12.0
    assert s["corrections"]["n"] == 1 and s["corrections"]["per_arm"] is None and s["corrections"]["note"]
    out = glmshare.text(s)
    assert "GLM 50% of 8.0 model-h, 37.5% of 8 runs" in out and "Claude $12.00/day" in out
    # The CLI prints it, one project or each named one.
    from ttp import cli
    cli.main(["stats", "demo", "--glm-share", "--since", str(now - 86400), "--until", str(now), "--json"])
    assert json.loads(capsys.readouterr().out)["total"]["glm_hours"] == 4.0
    cli.main(["stats", "--glm-share", "--projects", "demo,nope", "--since", str(now - 86400), "--until", str(now)])
    got = capsys.readouterr().out
    assert "demo: GLM 50%" in got and "nope: not a project on this machine" in got


def _gs_decided(p, start, passed, provider="chat", arm=None, ts=None):
    tid = _gs_task(p, status="done" if passed else "failed")
    if arm:
        p.db.set_kv(f"glm_work_arm:{tid}", {"arm": arm, "why": "x", "ts": ts or start})
    _gs_run(p, tid, start, 1, provider=provider, model=_GS_GLM if provider == "chat" else "opus")
    _gs_review(p, tid, "done" if passed else "failed")
    return tid


def test_glm_share_judge_waits_for_enough_glm_tasks_then_compares_with_the_project_s_own_claude_baseline(env):
    from ttp import glmshare
    p = make(env)
    cfg = {"route": {"glm_work": {"min_tasks": 3, "min_base": 5, "worse_pts": 15}}}
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    assert glmshare.judge(p, cfg, now)["state"] == "wait"          # no arm records yet
    st = glmshare.settings({})
    assert (st["min_tasks"], st["min_base"], st["advance_pts"], st["rollback_pts"]) == (25, 10, 5.0, 15.0)
    assert glmshare.settings(cfg)["rollback_pts"] == 15.0                # the older worse_pts sets the rollback margin
    # Baseline: 4 of 5 passed in the 14 days before the first arm record, plus a passing holdout task.
    for ok in (1, 1, 1, 1, 0):
        _gs_decided(p, t0 - 3 * 86400, ok, provider="claude")
    _gs_decided(p, t0 - 20 * 86400, 0, provider="claude")           # older than 14 days: not baseline
    _gs_decided(p, t0 + 3600, 1, provider="claude", arm="holdout")
    g1 = _gs_decided(p, t0, 1, arm="glm")
    _gs_decided(p, t0 + 3600, 1, arm="glm")
    v = glmshare.judge(p, cfg, now)
    assert (v["state"], v["n"]) == ("wait", 2) and "2 of 3 GLM tasks" in v["why"]
    _gs_decided(p, t0 + 7200, 1, arm="glm")
    v = glmshare.judge(p, cfg, now)
    assert (v["state"], v["n"]) == ("ok", 3), v
    assert "GLM 3 tasks with an outcome; Claude baseline 6 with an outcome" in v["why"]
    assert "first review pass rate GLM 100 vs Claude 83.3 (too few outcomes to compare yet)" in v["why"]
    # Any device incident on a GLM run (on a device it changed): worse.
    p.db.update_task(g1, labels=["resource:box-a-device"])
    p.db.x("INSERT INTO events(ts,source,kind,text,task) VALUES(?,?,?,?,?)",
           (t0 + 60, "watcher", "device_reset", "box-a-device reset", g1))
    v = glmshare.judge(p, cfg, now)
    assert v["state"] == "worse" and "1 device incident" in v["why"]
    p.db.x("DELETE FROM events WHERE kind='device_reset'")
    for _ in range(3):
        _gs_decided(p, t0 + 9000, 0, arm="glm")
    v = glmshare.judge(p, cfg, now)
    # The same 43.3-point gap is noise at this sample (the two-proportion test): the wave holds.
    assert (v["state"], v["n"]) == ("wait", 5) and "holding the wave: first review pass rate" in v["why"]
    # With the significance test off, the same gap rolls back.
    v = glmshare.judge(p, {"route": {"glm_work": {"min_tasks": 3, "min_base": 5, "worse_pts": 15, "worse_p": 1.0}}}, now)
    assert (v["state"], v["n"]) == ("worse", 5)
    assert "first review pass rate GLM 40 vs Claude 83.3, worse by 43.3, past the rollback margin of 15" in v["why"]
    # Inside a wider rollback margin but past the advance margin: the wave holds.
    v = glmshare.judge(p, {"route": {"glm_work": {"min_tasks": 3, "min_base": 5, "rollback_pts": 50}}}, now)
    assert v["state"] == "wait" and "holding the wave: first review pass rate" in v["why"]


def test_a_run_s_served_model_is_read_from_its_tail_once_across_restarts(tmp_path, monkeypatch):
    import importlib
    from ttp import glmshare, route
    run = tmp_path / "run"
    run.mkdir()
    output = run / "output.jsonl"
    output.write_text(json.dumps({"message": {"model": _GS_GLM}}) + "\n")
    reads = []
    real_open = open

    def counted_open(file, mode="r", *args, **kwargs):
        if str(file).endswith("output.jsonl"):
            reads.append(str(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counted_open)
    assert glmshare.served_model("asked", "{}", str(run)) == _GS_GLM
    importlib.reload(glmshare)   # a daemon restart keeps nothing in memory
    assert glmshare.served_model("asked", "{}", str(run)) == _GS_GLM and len(reads) == 1
    assert not glmshare.row_on_tt({"provider": "claude", "model": "asked", "note": "{}", "dir": str(run)})
    assert len(reads) == 1   # a row off the chat provider never reads its tail
    with real_open(output, "a") as f:
        f.write(json.dumps({"message": {"model": "replacement-model"}}) + "\n")
    assert glmshare.served_model("asked", "{}", str(run)) == "replacement-model" and len(reads) == 2
    # A run that ends now records its model in its note, so no judge reads its tail.
    note, done = {}, tmp_path / "done"
    done.mkdir()
    (done / "output.jsonl").write_text(json.dumps({"message": {"model": _GS_GLM}}) + "\n")
    glmshare.record_served(_GS_GLM, note, done)
    assert note[glmshare.MODEL_USED] == _GS_GLM and not (done / glmshare.SERVED_FILE).exists()
    assert glmshare.row_on_tt({"provider": route.TO, "model": _GS_GLM, "note": json.dumps(note), "dir": str(done)})
    assert len(reads) == 3


def test_glm_judge_reads_run_tails_off_the_daemon_loop(env, tmp_path, monkeypatch):
    from ttp import deviceab, glmshare, glmwork
    from ttp.daemon import Daemon
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    cfg = {"route": {"glm_work": {"min_tasks": 6, "min_base": 4, "worse_p": 1.0}}}
    for _ in range(4):
        _gs_decided(p, t0 - 3 * 86400, 1, provider="claude")
    for i in range(6):
        tid = _gs_decided(p, t0 + i * 3600, 0, arm="glm")
        d = tmp_path / f"run-{tid}"
        d.mkdir()
        (d / "output.jsonl").write_text(json.dumps({"message": {"model": _GS_GLM}}) + "\n")
        p.db.x("UPDATE runs SET dir=? WHERE task=? AND role='worker'", (str(d), tid))
    expected = glmshare.judge(p, cfg, now)
    assert expected["state"] == "worse"
    for kept in tmp_path.glob(f"*/{glmshare.SERVED_FILE}"):
        kept.unlink()   # a cold start: no run's served model read yet
    reads = []
    real_open = open

    def slow_open(file, mode="r", *args, **kwargs):
        if str(file).endswith("output.jsonl") and "b" in mode:
            reads.append(str(file))
            time.sleep(0.2)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", slow_open)
    enabled = {"route": {"glm_work": {**cfg["route"]["glm_work"], "on": True, "model": _GS_GLM}}}
    p.set_config("route.glm_work", enabled["route"]["glm_work"])
    d = Daemon(p.base)
    d._load_config()
    monkeypatch.setattr("ttp.daemon.time.time", lambda: now)
    progressed = []
    monkeypatch.setattr(deviceab, "tick", lambda db, cfg, at: progressed.append(at) or {})

    def loop_pass(judge_due=True):
        d._run_class_checked = d._device_ab_checked = 0.0
        d._glm_work_judged = 0.0 if judge_due else now
        d.watch_run_classes()
        return p.db.kv(glmwork.HELD_KV)

    started = time.monotonic()
    loop_pass()
    elapsed = time.monotonic() - started
    assert elapsed < 0.75, elapsed
    assert progressed == [now]
    job = d._glm_work_job
    assert loop_pass() is None and d._glm_work_job is job   # still running: no second judge, no partial verdict
    job.join(timeout=10)
    assert not job.is_alive() and len(reads) == 6
    d.cfg = {}
    assert loop_pass(judge_due=False) is None   # disabling the route drops the pending verdict
    d._load_config()
    loop_pass()                  # re-enabling starts a fresh judge instead of applying the dropped one
    d._glm_work_job.join(timeout=10)
    d._load_config()             # tick() replaces the config dict without changing the judged settings
    complete = loop_pass(judge_due=False)
    assert complete["state"] == expected["state"]
    assert complete["why"] == expected["why"][:300]

    loop_pass()
    d._glm_work_job.join(timeout=10)
    d.cfg = json.loads(json.dumps(enabled))
    d.cfg["route"]["glm_work"]["min_tasks"] += 1
    changed = {"state": "ok", "why": "verdict under the changed settings", "ts": now}
    p.db.set_kv(glmwork.HELD_KV, changed)
    assert loop_pass(judge_due=False) == changed   # a real judge-settings change drops the old verdict
    assert d._glm_work_out is None
    assert len(reads) == 6   # later judges found each run's served model kept


def test_a_glm_judge_exception_keeps_the_last_verdict(env, monkeypatch):
    from ttp import glmshare, glmwork
    from ttp.daemon import Daemon
    p = make(env)
    now = 1_000_000_000.0
    p.set_config("route.glm_work", {"on": True, "model": _GS_GLM})
    d = Daemon(p.base)
    d._load_config()
    monkeypatch.setattr("ttp.daemon.time.time", lambda: now)
    held = {"state": "ok", "why": "last complete verdict", "ts": now - 3600}
    p.db.set_kv(glmwork.HELD_KV, held)

    def fail_judge(*args):
        raise RuntimeError("no verdict")

    monkeypatch.setattr(glmshare, "judge", fail_judge)
    d._run_class_checked = 0.0
    d._device_ab_checked = d._rollout_waves_checked = now
    d._glm_work_judged = 0.0
    d.watch_run_classes()
    d._glm_work_job.join(timeout=10)
    assert not d._glm_work_job.is_alive()
    assert d._glm_work_out is None
    d._glm_work_judged = now
    d.watch_run_classes()
    assert p.db.kv(glmwork.HELD_KV) == held


_GS_CFG = {"route": {"glm_work": {"min_tasks": 4, "min_base": 4, "worse_p": 1.0}}}


def _gs_waved(p, now, glm_passed=(1, 1, 1, 1)):
    """A project at its wave gate: 4 passing Claude tasks in the baseline window, then GLM arm tasks."""
    t0 = now - 5 * 86400
    for _ in range(4):
        _gs_decided(p, t0 - 3 * 86400, 1, provider="claude")
    return t0, [_gs_decided(p, t0 + 3600 * (i + 1), ok, arm="glm") for i, ok in enumerate(glm_passed)]


def _gs_code_arm(p, start, passed, arm="glm", ts=None):
    """A decided code-arm task: a code_arm record, one worker run and its first review."""
    from ttp import codearm
    tid = _gs_task(p)
    p.db.set_kv(f"{codearm.ARM_KV}{tid}", {"arm": arm, "why": "coin at share 0.5", "ts": ts or start})
    _gs_run(p, tid, start, 1, provider="chat" if arm == "glm" else "claude",
            model=_GS_GLM if arm == "glm" else "claude-sonnet")
    _gs_review(p, tid, "done" if passed else "failed")
    return tid


def _gs_verdict(v, name):
    return next(s["verdict"] for s in v["signals"] if s["signal"] == name)


@pytest.mark.parametrize("signal", ["fix rounds per reviewed task", "bounce rate", "tasks done per day",
                                    "user corrections"])
def test_glm_share_judge_each_new_signal_past_its_advance_margin_holds_the_wave(env, signal):
    from ttp import glmshare, route
    p = make(env)
    _gs_long_ids(p)
    now = 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    assert glmshare.judge(p, _GS_CFG, now)["state"] == "ok"
    if signal == "fix rounds per reviewed task":       # 2 of 4 reviewed GLM tasks took a fix round: 0.5 vs 0
        for tid in glm[:2]:
            rb = _gs_review(p, tid, "failed")
            _gs_task(p, labels=[f"review_fix:{rb}", f"continues:{tid}"])
    elif signal == "bounce rate":                      # 1 of 4 GLM tasks bounced to Opus: 25 points vs 0
        _gs_run(p, glm[0], t0 + 7200, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
    elif signal == "tasks done per day":               # 20 done in the 14 days before, 4 in the 5 since
        for _ in range(16):
            _gs_decided(p, t0 - 2 * 86400, 1, provider="claude")
    else:                                              # 4 user corrections in the last 7 days
        _gs_corrections(p, [(1.0, glm[0])] * 4, now)
    v = glmshare.judge(p, _GS_CFG, now)
    assert (v["state"], _gs_verdict(v, signal)) == ("wait", "hold"), v
    assert f"holding the wave: {signal}" in v["why"]


def test_glm_share_rollback_reason_leads_with_the_failing_metric_and_its_numbers(env):
    from ttp import glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    for tid in glm[:2]:   # 2 of 4 GLM tasks bounced to Opus: 50 points vs 0, past the 25-point rollback margin
        _gs_run(p, tid, t0 + 7200, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
    v = glmshare.judge(p, _GS_CFG, now)
    assert v["state"] == "worse", v
    assert v["why"].startswith("worse than the Claude baseline past the rollback margin: bounce rate; ")
    nums = v["why"].split("; ", 1)[1]
    assert "bounce rate GLM 50 vs Claude 0, worse by 50, past the rollback margin of 25" in nums.split("; ", 3)[2]
    assert "worse by -" not in v["why"]   # a passing signal is never printed as a negative "worse by"


def test_glm_share_judge_rolls_back_a_clearly_worse_glm_arm(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    _gs_waved(p, now, glm_passed=(1, 0, 0, 0))
    v = glmshare.judge(p, _GS_CFG, now)
    assert v["state"] == "worse", v
    assert _gs_verdict(v, "first review pass rate") == _gs_verdict(v, "failed or reopened rate") == "worse"
    first = glmshare._says(glmshare._failing_first(v["signals"])[0])
    nums = first.split(", worse by")[0]   # rollout stores a rollback's why cut to 300 chars: keep the numbers
    assert nums in v["why"][:300], v["why"]


def test_glm_share_judge_says_not_enough_data_below_the_minimum_sample_in_either_arm(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    _gs_waved(p, now, glm_passed=(0, 0, 0, 0))                          # clearly worse, but 4 of 25 GLM tasks
    v = glmshare.judge(p, {}, now)
    assert v["state"] == "wait" and v["why"].startswith("not enough data: 4 of 25 GLM tasks"), v
    v = glmshare.judge(p, {"route": {"glm_work": {"min_tasks": 4, "min_base": 5}}}, now)   # 4 of 5 baseline
    assert v["state"] == "wait" and "4 of 5 baseline tasks" in v["why"], v


def _gs_long_ids(p):
    """Move the project's task ids past 1000, as a long-running project's are."""
    p.db.x("INSERT INTO tasks(id,title) VALUES(1000,'x')")
    p.db.x("DELETE FROM tasks WHERE id=1000")


def _gs_corrections(p, rows, now, reply_first=False, reply_chat=None):
    """Record user corrections `(days before now, task it names or None)`, each a real inbound message
    in chat c1 (`reply_first`: the task is named by the outbound reply just before it, in chat `reply_chat` or c1,
    not by the correction's text).
    Call _gs_long_ids first: a correction names a task by a number of 3 to 6 digits."""
    from ttp import correction
    kept = []
    for days, task in rows:
        ts, named = now - days * 86400, f"#{task}" if task else "nothing"
        if reply_first and task:
            p.db.x("INSERT INTO messages(ts,direction,chat,text) VALUES(?,?,?,?)",
                   (ts - 1, "out", reply_chat or "c1", f"Task {named} is done."))
            named = "that is wrong"
        kept.append({"msg": p.db.x("INSERT INTO messages(ts,direction,chat,text) VALUES(?,?,?,?)",
                                     (ts, "in", "c1", f"you missed {named}")),
                     "ts": ts})
    p.db.set_kv(correction.KEY, kept)


def _gs_corr_judge(env, glm_at, claude_at=(), unnamed_at=(), rolled_at=3.0, later=0.0, code_rearm=False, whole=False,
                   via_reply=False, more_glm=0, reply_chat=None, whole_off=False):
    """Judge a wave-gate project armed 5 days ago, rolled back through the rollout ledger `rolled_at` days before
    `now` (None: still on; `whole`: the whole flag, not this project), with user corrections `glm_at`, `claude_at`
    and `unnamed_at` days before it that name a GLM-arm task, a Claude-arm task and no task (`via_reply`: the GLM
    task is named by the reply before the correction, not by its text), `later` days past the wave's clock;
    `whole_off`: the flag was set to off for every project instead of rolled back; `code_rearm`: glm_code stopped and
    re-armed after glm_work's rollback; the window holds 4 + `more_glm` GLM-arm tasks
    and 10 Claude-arm ones, the rates are per task."""
    from ttp import glmshare, rollout
    p = make(env)
    _gs_long_ids(p)
    now = time.time() + (rolled_at or 0.0) * 86400
    t0, glm = _gs_waved(p, now)
    for i in range(more_glm):
        _gs_decided(p, t0 + 3600 * (5 + i), 1, arm="glm")
    claude = [_gs_task(p) for _ in range(10)]
    for i, t in enumerate(claude):
        _gs_run(p, t, now - 6 * 86400 + i, 1, provider="claude", model="opus")
    if rolled_at is not None:
        if whole_off:
            rollout.set_level("glm_work", 2, "on")
        assert (rollout.set_level("glm_work", "off", "off") if whole_off else rollout.rollback("glm_work", "worse", by="user")
                if whole else rollout.stop_project("glm_work", p.name, "worse"))
    if code_rearm:
        assert rollout.stop_project("glm_code", p.name, "worse") and "re-armed" in rollout.arm("glm_code", project=p.name)
    now += later * 86400
    _gs_corrections(p, [(d, glm[0]) for d in glm_at] + [(d, claude[0]) for d in claude_at] + [(d, None) for d in unnamed_at],
                    now, reply_first=via_reply, reply_chat=reply_chat)
    return glmshare.judge(p, _GS_CFG, now)


def test_user_corrections_made_only_while_the_flag_was_off_never_hold_the_project(env):
    v = _gs_corr_judge(env, [1.0] * 10)            # 10 after the rollback: none are GLM's
    assert _gs_verdict(v, "user corrections") == "ok" and "holding the wave: user corrections" not in v["why"]


def test_user_corrections_of_glm_work_above_the_limit_and_the_claude_rate_hold_the_project(env):
    v = _gs_corr_judge(env, [4.0] * 4, [1.0])      # 4 of 4 GLM tasks against 1 correction of 10 Claude tasks
    assert _gs_verdict(v, "user corrections") == "hold"
    assert ("user corrections of GLM work while on 4 in 7 days (1.00 per GLM task, Claude work 0.10 per task; "
            "0 name no task and never hold; holds above 3)") in v["why"]


def test_user_corrections_of_glm_work_at_or_below_the_claude_rate_do_not_hold(env):
    v = _gs_corr_judge(env, [4.0] * 4, [1.0] * 15)  # 1 per GLM task, 1.5 per Claude task
    assert _gs_verdict(v, "user corrections") == "ok"


def test_user_corrections_of_a_wide_glm_arm_at_the_claude_rate_per_task_do_not_hold_the_project(env):
    v = _gs_corr_judge(env, [4.0] * 4, [1.0] * 3, more_glm=20)   # 4 of 24 GLM tasks, 3 of 10 Claude tasks
    assert _gs_verdict(v, "user corrections") == "ok" and "0.17 per GLM task" in v["why"]


def test_user_corrections_of_a_narrow_glm_arm_past_the_claude_rate_per_task_hold_with_the_same_count(env):
    v = _gs_corr_judge(env, [4.0] * 4, [1.0] * 3)   # 4 of 4 GLM tasks, 3 of 10 Claude tasks
    assert _gs_verdict(v, "user corrections") == "hold"


def test_a_correction_whose_only_task_ref_is_in_another_chat_s_reply_names_no_task(env):
    v = _gs_corr_judge(env, [4.0] * 4, via_reply=True, reply_chat="other")
    assert _gs_verdict(v, "user corrections") == "ok" and "4 name no task" in v["why"]

def test_user_corrections_naming_no_task_or_a_claude_task_never_hold_the_project(env):
    v = _gs_corr_judge(env, [], [4.0] * 5, [4.0] * 5)   # the coordinator's own reading and Claude runs: not GLM's
    assert _gs_verdict(v, "user corrections") == "ok" and "holding the wave: user corrections" not in v["why"]
    assert "user corrections of GLM work while on 0 in 7 days" in v["why"] and "5 name no task and never hold" in v["why"]


def test_a_correction_of_a_reply_that_names_a_glm_task_counts_against_glm(env):
    v = _gs_corr_judge(env, [4.0] * 4, via_reply=True)   # the corrections' own text names no task
    assert _gs_verdict(v, "user corrections") == "hold"


def test_a_correction_naming_a_message_id_of_its_chat_is_not_read_as_a_task(env):
    from ttp import correction, glmshare
    p = make(env)
    _gs_long_ids(p)
    now = time.time()
    _, glm = _gs_waved(p, now)
    p.db.x("INSERT INTO messages(id,ts,direction,chat,text) VALUES(?,?,?,?,?)", (glm[0], now - 9 * 86400, "out", "c1", "an old reply"))
    kept = [{"msg": p.db.x("INSERT INTO messages(ts,direction,chat,text) VALUES(?,?,?,?)",
                           (now - 86400, "in", "c1", f"wrong, see #{glm[0]}")), "ts": now - 86400}] * 4
    p.db.set_kv(correction.KEY, kept)
    assert glmshare.corrections_split(p.db, [(now - 5 * 86400, now)], now - 7 * 86400, now)["on"] == 0


def test_a_correction_naming_a_glm_and_a_claude_task_counts_for_each_arm(env):
    from ttp import glmshare
    p = make(env)
    _gs_long_ids(p)
    now = time.time()
    _, glm = _gs_waved(p, now)
    claude = _gs_task(p)
    _gs_run(p, claude, now - 6 * 86400, 1, provider="claude", model="opus")
    _gs_corrections(p, [(1.0, glm[0])] * 2, now)
    p.db.x("UPDATE messages SET text=text||' and #'||?", (claude,))
    got = glmshare.corrections_split(p.db, [(now - 5 * 86400, now)], now - 7 * 86400, now)
    assert got["on"] == 2 and got["glm_rate"] == 0.5 and got["claude_rate"] == 2.0


def test_a_correction_naming_a_claude_review_task_leaves_the_claude_rate_as_it_was(env):
    from ttp import glmshare
    p = make(env)
    _gs_long_ids(p)
    now = time.time()
    _, glm = _gs_waved(p, now)
    claude, review = _gs_task(p), _gs_task(p, kind="review")
    for t in (claude, review):
        _gs_run(p, t, now - 6 * 86400, 1, provider="claude", model="opus")
    _gs_corrections(p, [(1.0, claude)], now)
    spans = [(now - 5 * 86400, now)]
    base = glmshare.corrections_split(p.db, spans, now - 7 * 86400, now)["claude_rate"]
    _gs_corrections(p, [(1.0, claude), (1.0, review)] * 2, now)
    assert glmshare.corrections_split(p.db, spans, now - 7 * 86400, now)["claude_rate"] == base * 2


def test_a_correction_naming_only_a_glm_review_task_is_not_counted_against_glm(env):
    from ttp import glmshare
    p = make(env)
    _gs_long_ids(p)
    now = time.time()
    _gs_waved(p, now)
    review = _gs_task(p, kind="review")
    _gs_run(p, review, now - 4 * 86400, 1)
    _gs_corrections(p, [(1.0, review)] * 3, now)
    assert glmshare.corrections_split(p.db, [(now - 5 * 86400, now)], now - 7 * 86400, now)["on"] == 0


def _gs_spans_after(env, kind, to, own=False):
    """_on_spans of a project armed through the ledger, then a whole-flag `kind` record to `to` (a level)."""
    from ttp import glmshare, rollout
    p = make(env)
    now = time.time()
    assert "->" in rollout.set_level("glm_work", 2, "on")
    rollout.set_level("glm_work", to, "change", kind=kind)
    return glmshare._on_spans(p.name, ("glm_work",), now - 86400, now - 86400, now + 60, own), now


def test_a_whole_flag_set_to_off_ends_the_on_stretch_at_its_time(env):
    spans, now = _gs_spans_after(env, "set", "off")
    assert len(spans) == 1 and spans[0][1] < now + 30   # ends at the set, not at `now + 60`


def test_a_whole_flag_promote_that_leaves_the_flag_off_here_ends_the_on_stretch(env):
    from ttp import glmshare, rollout
    p = make(env)
    now = time.time()
    rollout.set_level("glm_work", 2, "on")
    rollout.set_level("glm_work", 0, "narrower", kind="promote")   # ring 2 is outside level 0
    assert rollout.ring_of(p.name) == 2
    spans = glmshare._on_spans(p.name, ("glm_work",), now - 86400, now - 86400, now + 60)
    assert len(spans) == 1 and spans[0][1] < now + 30


def test_a_whole_flag_set_that_turns_the_flag_back_on_here_reopens_the_stretch(env):
    from ttp import glmshare, rollout
    p = make(env)
    now = time.time()
    rollout.set_level("glm_work", 1, "narrower")   # ring 2 is outside level 1
    rollout.set_level("glm_work", 2, "wider")
    spans = glmshare._on_spans(p.name, ("glm_work",), now - 86400, now - 86400, now + 60)
    assert len(spans) == 2 and spans[0][1] < now + 30 and spans[1][1] == now + 60


def test_a_project_whose_own_setting_keeps_the_flag_on_is_not_ended_by_a_whole_flag_set_to_off(env):
    spans, now = _gs_spans_after(env, "set", "off", own=True)
    assert spans == [(now - 86400, now + 60)]


def test_a_whole_flag_arm_that_leaves_the_flag_off_here_opens_no_stretch(env):
    from ttp import glmshare, rollout
    p = make(env)
    now = time.time()
    rollout.set_level("glm_work", 2, "on")
    rollout.rollback("glm_work", "worse", by="user")
    time.sleep(0.01)   # ledger times are in ms: the arm must sort after the rollback
    rollout._record("arm", "glm_work", rollout.OFF, rollout.OFF, "fixed", "user")
    spans = glmshare._on_spans(p.name, ("glm_work",), now - 86400, now - 86400, now + 60)
    assert len(spans) == 1 and spans[0][1] < now + 30   # the rollback closed it; the arm opened none


def test_user_corrections_made_after_the_whole_flag_was_set_to_off_are_not_counted(env):
    v = _gs_corr_judge(env, [1.0] * 10, whole_off=True)   # 10 after the flag was set to off for every project
    assert _gs_verdict(v, "user corrections") == "ok" and "while on 0 in 7 days" in v["why"]


def test_a_whole_flag_rollback_ends_the_on_stretch_as_a_project_rollback_does(env):
    v = _gs_corr_judge(env, [1.0] * 10, whole=True)     # 10 after the flag was rolled back for every project
    assert _gs_verdict(v, "user corrections") == "ok" and "while on 0 in 7 days" in v["why"]


def test_a_glm_code_re_arm_does_not_turn_glm_work_s_corrections_back_on(env):
    v = _gs_corr_judge(env, [1.0] * 10, code_rearm=True)   # glm_work stays off since its rollback
    assert _gs_verdict(v, "user corrections") == "ok"


def test_user_corrections_of_glm_work_with_no_claude_work_corrections_keep_the_on_count_rule(env):
    held = _gs_corr_judge(env, [1.0] * 4, rolled_at=None, later=3.0)   # armed 8 days ago: always on
    assert _gs_verdict(held, "user corrections") == "hold" and "Claude work 0.00 per task" in held["why"]
    assert _gs_verdict(_gs_corr_judge(env, [1.0] * 3, rolled_at=None, later=3.0), "user corrections") == "ok"


def test_a_re_arm_starts_a_new_window_and_a_rolled_back_project_waits_for_new_outcomes(env):
    from ttp import glmshare, rollout
    p = make(env)
    now = time.time()
    t0, _ = _gs_waved(p, now, glm_passed=(0, 0, 0, 0))
    assert glmshare.judge(p, _GS_CFG, now)["state"] == "worse"
    assert rollout.stop_project("glm_work", p.name, "worse") and "re-armed" in rollout.arm("glm_work", project=p.name)
    later = time.time() + 600
    v = glmshare.judge(p, _GS_CFG, later)
    assert (v["state"], v["n"]) == ("wait", 0), "the outcomes before the arm no longer count"
    for _ in range(3):
        _gs_decided(p, later, 1, arm="glm")
    v = glmshare.judge(p, _GS_CFG, later + 3600)
    assert (v["state"], v["n"]) == ("wait", 3) and "3 of 4 GLM tasks" in v["why"]
    _gs_decided(p, later, 1, arm="glm")
    assert glmshare.judge(p, _GS_CFG, later + 3600)["state"] == "ok"
    assert rollout.armed_at("other", "glm_work") == 0.0, "another project's arm is its own"


def test_a_glm_code_re_arm_alone_starts_a_new_window_for_the_glm_share_judge(env):
    from ttp import glmshare, rollout
    p = make(env)
    now = time.time()
    _gs_waved(p, now, glm_passed=(0, 0, 0, 0))
    assert glmshare.judge(p, _GS_CFG, now)["state"] == "worse"
    assert rollout.stop_project("glm_code", p.name, "worse") and "re-armed" in rollout.arm("glm_code", project=p.name)
    v = glmshare.judge(p, _GS_CFG, time.time() + 600)
    assert (v["state"], v["n"]) == ("wait", 0), "the outcomes before the glm_code re-arm no longer count"


def test_glm_device_runs_leave_the_glm_work_judgment_but_a_device_incident_after_the_arm_still_rolls_back(env):
    from ttp import glmshare, rollout
    p = make(env)
    now = time.time()
    t0, _ = _gs_waved(p, now)
    box = ["needs_device", "resource:box-a-device"]
    dev = [_gs_decided(p, t0 + 7200, 0, arm="glm") for _ in range(4)]
    for tid in dev:
        p.db.update_task(tid, labels=box)
    v = glmshare.judge(p, _GS_CFG, now)
    assert (v["state"], v["n"]) == ("ok", 4), "failed device tasks are not glm_work outcomes"
    for _ in range(2):   # no device mark: the spec names the device work, and the device route runs it on GLM
        p.db.x("UPDATE tasks SET spec=? WHERE id=?", ("Run the soak on the box.", _gs_decided(p, t0 + 7200, 0, arm="glm")))
    v = glmshare.judge(p, _GS_CFG, now)
    assert (v["state"], v["n"]) == ("ok", 4), "a device task by its spec text is no glm_work outcome either"
    rollout.stop_project("glm_work", p.name, "worse")
    rollout.arm("glm_work", project=p.name)
    later = time.time() + 600
    d = _gs_decided(p, later, 1, arm="glm")
    p.db.update_task(d, labels=box)
    p.db.x("INSERT INTO events(ts,source,kind,text,task) VALUES(?,?,?,?,?)", (later + 60, "watcher", "device_reset", "box-a-device reset", d))
    v = glmshare.judge(p, _GS_CFG, later + 3600)
    assert v["state"] == "worse" and "1 device incident" in v["why"] and v["n"] == 0


def test_glm_share_counts_bad_output_per_day_from_glm_runs_exit_records(env):
    """#3660: the bridge's bad-output counters (tool input errors, unparsed arguments, reasoning-only and junk
    answers) per home-zone day, with a rate per answer and the runs hit; `ttp stats --glm-share` and the daily
    review show them. Claude runs and runs with no exit record are not counted."""
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t1, t2 = now - 30 * 3600, now - 3 * 3600

    def run(start, bridge, provider="chat", model=_GS_GLM):
        rid = _gs_run(p, None, start, 1, provider=provider, model=model)
        d = p.runs / str(rid)
        d.mkdir(parents=True, exist_ok=True)
        if bridge is not None:
            (d / "exit.json").write_text(json.dumps({"rc": 0, "bridge": bridge}))
        return rid

    run(t1, {"usage": {"calls": 40, "scanned": 40},
             "bad_output": {"tool_input_errors": 1, "args_unparsed": 1, "empty_content": 0,
                            "junk_responses": 2, "junk_hits": {"AMEAME": 2}}})
    run(t1 + 60, {"usage": {"calls": 60, "scanned": 60}})                       # clean
    run(t1 + 90, {"usage": {"calls": 70}})                                     # before the counters: not counted
    run(t1 + 120, {"usage": {"calls": 10, "scanned": 10}}, model="moonshotai/Kimi-K3.1-Pro")
    run(t2, {"usage": {"calls": 50, "scanned": 50}, "bad_output": {"empty_content": 1}})
    run(t2, {"usage": {"calls": 9}, "bad_output": {"junk_responses": 9}}, provider="claude", model="opus")
    run(t2, None)                                                             # no exit record yet
    s = glmshare.report(p, now - 2 * 86400, now)
    days = s["bad_output"]
    assert [d["runs"] for d in days] == [3, 1] and [d["answers"] for d in days] == [110, 50]
    assert (days[0]["tool_input_errors"], days[0]["args_unparsed"], days[0]["junk_responses"], days[0]["runs_hit"]) == (1, 1, 2, 1)
    assert days[0]["pct"]["junk_responses"] == 1.82 and days[1]["pct"]["empty_content"] == 2.0
    out = glmshare.text(s)
    assert "TT bad output by day" in out and "GLM bad output" not in out and "junk 2 (1.82%); loop nudges 0, loop stops 0; runs hit 1" in out
    lines = glmshare.daily_lines(p, now)
    assert len(lines) == 2 and "reasoning-only 1 (2%)" in lines[1]


def test_glm_share_names_reviews_that_ran_on_glm_only_when_there_are_any(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    r = _gs_task(p, kind="review")
    _gs_run(p, r, now - 20 * 3600, 0.5, provider="claude", model="opus")
    assert "reviews on TT models" not in glmshare.text(glmshare.report(p, now - 86400, now))
    _gs_run(p, r, now - 30 * 3600, 0.1, note={"run_class": "light"})
    _gs_run(p, r, now - 10 * 3600, 0.1, note={"run_class": "rebase"})
    _gs_run(p, None, now - 9 * 3600, 0.1, role="coordinator")
    _gs_run(p, r, now - 5 * 3600, 0.1, model="moonshotai/Kimi-K3.1-Pro", note={"run_class": "rebase"})
    s = glmshare.report(p, now - 2 * 86400, now)
    newest = datetime.datetime.fromtimestamp(now - 5 * 3600).strftime("%Y-%m-%d")
    assert f"reviews on TT models: 3, newest {newest} (run class rebase)" in glmshare.text(s)


def test_glm_share_held_groups_claude_runs_by_the_rule_that_kept_them_and_marks_the_users_own(env, capsys):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 5 * 3600
    cl = {"provider": "claude", "model": "opus"}
    def code(why, hours, **kw):
        tid = _gs_task(p)
        _gs_run(p, tid, t, hours, note={"code_arm": {"arm": "claude", "why": why}}, **cl, **kw)
        return tid
    code("policy: harness/policy_files.txt", 2)
    code("lineage of #5", 1)
    code("conclusion floor", 0.5)
    code("person: post to slack", 1)
    code("design: optimization", 0.25)
    code("holdout: seeded coin", 0.25)
    tid = _gs_task(p, kind="work")
    _gs_run(p, tid, t, 0.5, note={"route": {"to": "claude", "fallback": "rerun"}}, **cl)
    _gs_run(p, _gs_task(p, kind="review"), t, 1, **cl)
    _gs_run(p, _gs_task(p, kind="plan"), t, 0.5, **cl)
    _gs_run(p, None, t, 1, role="coordinator", **cl)
    _gs_run(p, _gs_task(p), t, 4)   # on GLM: never counted as held
    got = glmshare.held(p, now - 86400, now)
    assert list(got)[0] == "policy files" and got["policy files"]["hours"] == 2.0
    by = {k: (v["runs"], v["hours"], v["user_rule"]) for k, v in got.items()}
    assert by["lineage misses"] == (1, 1.0, False) and by["conclusion floor"] == (1, 0.5, False)
    assert by["rerun after a fallback"] == (1, 0.5, False) and by["policy files"][2] is False
    assert by["person"] == (1, 1.0, True) and by["design or optimization"][2] is True and by["holdout"][2] is True
    assert by["review"] == (1, 1.0, True) and by["plan"] == (1, 0.5, True) and by["coordinator turn"] == (1, 1.0, True)
    assert got["policy files"]["tasks"] == 1 and got["policy files"]["hour_pct"] == round(100 * 2.0 / 12.0, 1)
    s = glmshare.report(p, now - 86400, now)
    assert s["held"] == got
    assert "held off GLM by rule" in glmshare.text(s) and "policy files" in glmshare.text(s)


def test_glm_share_held_reads_the_core_reason_and_an_old_lineage_s_root(env):
    from ttp import codearm, glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t, cl = now - 5 * 3600, {"provider": "claude", "model": "opus"}
    _gs_run(p, _gs_task(p, kind="work"), t, 1, note={route.CORE_WHY: "untrusted"}, **cl)
    root = _gs_task(p)
    p.db.set_kv(f"{codearm.ARM_KV}{root}", {"arm": "claude", "why": "design: optimization"})
    _gs_run(p, _gs_task(p), t, 2, note={"code_arm": {"arm": "claude", "why": f"lineage of #{root}"}}, **cl)
    by = {k: v["hours"] for k, v in glmshare.held(p, now - 86400, now).items()}
    assert by == {"untrusted": 1.0, "design or optimization": 2.0}, by


def test_glm_share_names_a_work_follow_up_in_the_holdout_arm_holdout_not_lineage_misses(env):
    """cells: keeper-label"""
    from ttp import glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t, cl = now - 5 * 3600, {"provider": "claude", "model": "opus"}
    _gs_run(p, _gs_task(p, kind="work"), t, 1.5, note={route.CORE_WHY: "holdout: lineage of #5"}, **cl)
    _gs_run(p, _gs_task(p, kind="work"), t, 0.5, note={route.KEY: {"to": "claude", "fallback": "escalated",
                                                                      "escalated": "lineage"}}, **cl)
    by = {k: (v["hours"], v["user_rule"]) for k, v in glmshare.held(p, now - 86400, now).items()}
    assert by == {"holdout": (1.5, True), "lineage misses": (0.5, False)}, by


def test_glm_share_names_a_glm_picked_run_that_fell_back_for_room_a_capacity_fallback_not_holdout(env):
    """cells: keeper-label"""
    from ttp import glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t, cl = now - 5 * 3600, {"provider": "claude", "model": "sonnet"}
    for fb in ("paced", "quota", "busy_wait_expired"):
        _gs_run(p, _gs_task(p), t, 1, note={"code_arm": {"arm": "glm", "why": "coin at holdout 0.1"},
                                            route.KEY: {"to": "claude", "fallback": fb}}, **cl)
    work = _gs_task(p, kind="work")
    p.db.set_kv(f"{glmshare.ARM_KV}{work}", {"arm": "glm"})
    _gs_run(p, work, t, 0.5, note={route.KEY: {"to": "claude", "fallback": "quota"}}, **cl)
    _gs_run(p, _gs_task(p), t, 0.25, note={"code_arm": {"arm": "glm", "why": "coin at holdout 0.1"},
                                           route.KEY: {"to": "claude", "fallback": "rerun"}}, **cl)
    _gs_run(p, _gs_task(p), t, 2, note={"code_arm": {"arm": "claude", "why": "holdout: coin at holdout 0.1"}}, **cl)
    by = {k: (v["hours"], v["user_rule"]) for k, v in glmshare.held(p, now - 86400, now).items()}
    assert by == {"GLM capacity fallback": (3.5, False), "holdout": (2.0, True),
                  "rerun after a fallback": (0.25, False)}, by


def _gs_outcome(p, start, passed, reviewed_at, provider="chat", arm=None, ts=None):
    """A decided task whose first auto review was queued at `reviewed_at`."""
    tid = _gs_decided(p, start, passed, provider=provider, arm=arm, ts=ts)
    p.db.x("UPDATE tasks SET created=? WHERE kind='review' AND labels LIKE ?", (reviewed_at, f'%"auto_review:{tid}"%'))
    return tid


_GS_SAME = {"route": {"glm_work": {"min_tasks": 20, "min_base": 10, "min_window": 20, "worse_p": 1.0}}}


def _gs_period(p, t0, claude_after, glm_passed, claude_before=(1,) * 16 + (0,) * 4):
    """Claude reviewed before t0 (`claude_before`) and after it (`claude_after`), GLM armed at t0 and reviewed after."""
    for i, ok in enumerate(claude_before):
        _gs_outcome(p, t0 - 3 * 86400, ok, t0 - (i + 1) * 3600, provider="claude")
    for i, ok in enumerate(claude_after):
        _gs_outcome(p, t0 + 3600, ok, t0 + 86400 + i * 600, provider="claude")
    for i, ok in enumerate(glm_passed):
        _gs_outcome(p, t0 + 3600, ok, t0 + 86400 + i * 600, arm="glm", ts=t0)


def test_glm_share_judge_compares_glm_with_claude_reviewed_in_the_same_period_not_before_a_stricter_review(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    # Claude passed 80% before t0 and 60% after; GLM 55% after: no worse than Claude in its own period.
    _gs_period(p, t0, (1,) * 12 + (0,) * 8, (1,) * 11 + (0,) * 9)
    v = glmshare.judge(p, _GS_SAME, now)
    assert v["state"] != "worse", v["why"]
    assert (v["glm_pct"], v["base_pct"], v["base_window"]) == (55.0, 60.0, [t0, now])
    assert "Claude baseline 20 with an outcome since" in v["why"]


def test_glm_share_judge_rolls_back_glm_clearly_worse_than_claude_in_the_same_period(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    _gs_period(p, t0, (1,) * 12 + (0,) * 8, (1,) * 8 + (0,) * 12)
    v = glmshare.judge(p, _GS_SAME, now)
    assert v["state"] == "worse" and "first review pass rate GLM 40 vs Claude 60" in v["why"], v["why"]
    assert (v["glm_pct"], v["base_pct"], v["base_window"][0]) == (40.0, 60.0, t0)


def test_glm_share_judge_reaches_back_only_as_far_as_the_minimum_reviewed_claude_outcomes(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    # 5 Claude outcomes after t0; the 20 before it were reviewed one an hour back from t0: the newest 15 fill the window.
    _gs_period(p, t0, (1, 1, 1, 0, 0), (1,) * 20)
    v = glmshare.judge(p, _GS_SAME, now)
    assert v["base_window"] == [t0 - 15 * 3600, now]
    assert "Claude baseline 20 with an outcome" in v["why"] and v["base_pct"] == 90.0   # 3 of 5 + 15 of 15
    # Fewer than the minimum in all: the whole lookback, never further.
    v = glmshare.judge(p, {"route": {"glm_work": dict(_GS_SAME["route"]["glm_work"], min_window=40)}}, now)
    assert v["base_window"][0] == t0 - glmshare.BASE_DAYS * 86400 and "Claude baseline 25 with an outcome" in v["why"]


def test_glm_share_held_splits_person_by_how_the_task_reaches_a_person_and_reads_old_rows(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 5 * 3600
    cl = {"provider": "claude", "model": "opus"}

    def task(spec, **kw):
        tid = p.db.add_task("t person", spec, kind="work", tier="standard", origin="coordinator", priority=3, **kw)
        p.db.x("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        return tid
    _gs_run(p, task("Answer it.", reply_chat="c1"), t, 1, **cl)
    _gs_run(p, task("Fix it, then post a summary to the Slack channel."), t, 0.5, **cl)
    _gs_run(p, task("Tidy it.\nconclusion: the tidy-up is done"), t, 0.25, **cl)
    _gs_run(p, task("Do it."), t, 2, note={"code_arm": {"arm": "claude", "why": "person: post to slack"}}, **cl)   # an old row
    got = glmshare.held(p, now - 86400, now)
    by = {k: (v["runs"], v["hours"], v["user_rule"]) for k, v in got.items()}
    assert by["person:reply_chat"] == (1, 1.0, True) and by["person:instruction"] == (1, 0.5, True)
    assert by["person:conclusion"] == (1, 0.25, True) and by["person"] == (1, 2.0, True)


def test_glm_share_bounces_a_live_fix_covers_no_longer_count_toward_the_rollback(env, monkeypatch, capsys):
    """The glm_work judge reads `ttp rollout fixed` too: bounces from before a listed fix went live drop out."""
    from ttp import glmshare, route
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    now = 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(target, now)
    bounced = [_gs_run(target, tid, t0 + 7200, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
               for tid in glm[:2]]
    assert glmshare.judge(target, _GS_CFG, now)["state"] == "worse"
    _daemon_starts(monkeypatch, target, [(t0, older), (t0 + 86400, head)])
    code, out = _roll(capsys, "fixed", "glm_work", target.name, "--fix", str(fix), "--runs", ",".join(map(str, bounced)))
    v = glmshare.judge(target, _GS_CFG, now)
    assert code == 0 and v["state"] != "worse" and f"2 stops not counted: fixed by task #{fix}" in v["why"], (out, v)


def test_a_guard_that_timed_out_is_no_bounce_in_the_glm_work_judge_and_a_real_refusal_still_is(env, tmp_path):
    from ttp import glmguard, glmshare, route
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    for tid, kind in zip(glm[:2], (glmguard.TIMED_OUT, "guard")):
        run = _gs_run(p, tid, t0 + 7200, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
        (tmp_path / str(run)).mkdir()
        glmguard.hit(tmp_path / str(run), "a refusal", kind)
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(tmp_path / str(run)), run))
    tasks, runs = p.db.tasks_by_ids(glm[:2]), glmshare._worker_runs(p.db, glm[:2])
    q = glmshare.quality(p.db, _GS_CFG, glm[:2], tasks, runs, {}, {}, set(), 1.0, now)
    assert q["bounces"] == 1, "the guard's timeout is not a bounce; its refusal is"


def test_the_glm_work_judge_counts_no_bounce_that_is_our_own_fault_and_still_counts_a_real_one(env, tmp_path):
    """Replays the recorded bounce kinds behind the glm_work rollbacks (wall caps and routing bounces are
    our faults): an old guard hit whose reason is the guard's own timeout, a run whose last Opus advisor call
    timed out and a task whose spec names a refused `ttp` step after a colon (the router keeps it on core now) count
    against no arm; a real refusal still counts, also after an advisor timeout."""
    import json
    from ttp import glmassist, glmguard, glmshare, route
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now, (1,) * 5)
    p.db.x("UPDATE tasks SET spec=? WHERE id=?",
           ("Move the channel tag.\n3. All pass: `ttp push --move-tag rel/x-dogfood <T>`.", glm[2]))
    for i, tid in enumerate(glm):
        run = _gs_run(p, tid, t0 + 7200, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
        d = tmp_path / str(run)
        d.mkdir()
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(d), run))
        if i == 0:
            glmguard.hit(d, glmguard.TIMEOUT_WHY, "guard")   # recorded before the guard_timeout kind existed
        elif i == 1:
            (d / glmassist.LOG).write_text(json.dumps({"error": "TimeoutExpired: 600 s"}) + "\n")
        elif i in (3, 4):
            glmguard.hit(d, "writes another project's state", "guard")
        if i == 4:
            (d / glmassist.LOG).write_text(json.dumps({"error": "TimeoutExpired: 600 s"}) + "\n")
    assert glmguard.hit_kind(tmp_path / str(run - 4)) == glmguard.TIMED_OUT
    tasks, runs = p.db.tasks_by_ids(glm), glmshare._worker_runs(p.db, glm)
    q = glmshare.quality(p.db, _GS_CFG, glm, tasks, runs, {}, {}, set(), 1.0, now)
    assert q["bounces"] == 2, q


def test_the_glm_code_judge_counts_no_bounce_for_a_task_the_policy_check_keeps_on_claude_and_still_counts_a_real_one(env, tmp_path):
    """A GLM-arm code task whose spec names a commit range that changes a policy file is kept on Claude up front by the
    code arm (its range is read as a `Where:` line), so its bounce is a routing miss, not a GLM failure. The same
    task on the Claude arm and a task with no policy file keep their bounce."""
    import subprocess
    from types import SimpleNamespace
    from ttp import glmshare, policyfiles, route

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()
    repo = tmp_path / "repo"
    (repo / "rt").mkdir(parents=True)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (repo / "rt/prguard.py").write_text("a = 1\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    a = git("rev-parse", "HEAD")
    (repo / "rt/prguard.py").write_text("a = 2\n")
    git("commit", "-qam", "landed")
    b = git("rev-parse", "HEAD")
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    (p.harness / policyfiles.FILE).write_text("rt/prguard.py\n")
    t0, glm = _gs_waved(p, now, (1, 1, 1))
    for tid, spec in zip(glm, (f"Re-apply only {a[:10]}..{b[:10]} on top of the revert.", "Tidy the helper.",
                               f"Re-apply only {a[:10]}..{b[:10]} on top of the revert.")):
        p.db.x("UPDATE tasks SET spec=? WHERE id=?", (spec, tid))
        _gs_run(p, tid, t0 + 7200, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
    tasks, runs = p.db.tasks_by_ids(glm), glmshare._worker_runs(p.db, glm)
    keeps = glmshare._policy_keeps(SimpleNamespace(harness=p.harness, root=repo, db=p.db))

    def bounces(arm, ids):
        return glmshare.quality(p.db, _GS_CFG, ids, tasks, runs, {}, {}, set(), 1.0, now, arm=arm, keeps=keeps)["bounces"]
    assert bounces("glm", glm[:1]) == 0, "a re-applied range touching a policy file is kept on Claude up front"
    assert bounces("glm", glm[1:2]) == 1, "a task with no policy file still bounces for real"
    assert bounces("claude", glm[2:]) == 1, "the Claude baseline is counted as before"


def test_a_deep_hand_back_of_a_task_the_router_keeps_on_core_counts_as_no_bounce(env):
    """A GLM-arm task whose hand-off asks for deep thinking counts as a bounce, unless the router keeps its own words
    on core now (a routing miss, our fault)."""
    from ttp import glmshare
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    _, glm = _gs_waved(p, now, (1, 1))
    for tid, spec in zip(glm, ("Move the channel tag.\n3. All pass: `ttp push --move-tag rel/x-dogfood <T>`.", "Tidy the helper.")):
        p.db.x("UPDATE tasks SET spec=?, result=? WHERE id=?", (spec, json.dumps({"needs_deep": "design choice"}), tid))
    tasks, runs = p.db.tasks_by_ids(glm), glmshare._worker_runs(p.db, glm)
    q = glmshare.quality(p.db, _GS_CFG, glm, tasks, runs, {}, {}, set(), 1.0, now)
    assert q["bounces"] == 1, q



def test_a_refusal_of_a_write_in_the_tasks_own_worktree_of_another_repo_moves_no_bounce_pct(env, tmp_path):
    """The guard refused alternate runs a write in their task's own worktree of a second repository (the core arm is
    never refused it): that bounce counts against no arm, as does one in such a worktree the run removed from a
    scratch folder since; editing the run's identity or guard files, a write in another task's worktree and one in a
    live folder still count."""
    from ttp import glmguard, glmshare, route
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now, (1, 1, 1, 1, 1))
    area, repo = tmp_path / "work", tmp_path / "second"
    for d in (area / "tmp", area / "bin", repo):
        d.mkdir(parents=True)

    def git(*a):
        subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True)
    git("init", "-q", "-b", "main")
    git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    git("worktree", "add", "-q", "-b", f"ttp/t{glm[1]}-fix", str(area / "tmp/hwt"))
    whys = (f"it writes outside its worktree: {area}/tmp/t{glm[0]}-hwt/bin/tool (cp destination)",   # since removed
            f"refusal 3 in one run: it writes outside its worktree: {area}/tmp/hwt/a.txt",   # its own registered one
            glmguard.GUARD_WHY + f": {tmp_path}/run/glm_guard.on",
            f"it writes outside its worktree: {area}/tmp/hwt/a.txt (> target)",   # another task's worktree
            f"it writes outside its worktree: {area}/bin/t{glm[4]}-tool/run.sh (> target)")   # a live folder
    for i, (tid, why) in enumerate(zip(glm, whys)):
        rd = tmp_path / f"run{i}"
        rd.mkdir()
        glmguard.hit(rd, why)
        rid = _gs_run(p, tid, t0 + 7200, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
    tasks, runs = p.db.tasks_by_ids(glm), glmshare._worker_runs(p.db, glm)
    q = glmshare.quality(p.db, _GS_CFG, glm, tasks, runs, {}, {}, set(), 1.0, now)
    assert q["bounces"] == 3, q
    assert glmshare.quality(p.db, _GS_CFG, glm[:2], tasks, runs, {}, {}, set(), 1.0, now)["bounces"] == 0


def test_a_deep_request_counts_against_glm_only_when_a_glm_run_wrote_it(env):
    """A GLM-arm task's deep request counts as GLM's bounce only when GLM served the run that wrote it: one a Sonnet
    run wrote after GLM's run is not GLM's."""
    from ttp import glmshare
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now, (1, 1))
    _gs_run(p, glm[0], t0 + 86400, 1, provider="claude", model="claude-sonnet-5-5")
    for tid in glm:
        p.db.x("UPDATE tasks SET spec=?, result=? WHERE id=?", ("Tidy the helper.",
                                                                json.dumps({"needs_deep": "design choice"}), tid))
    tasks, runs = p.db.tasks_by_ids(glm), glmshare._worker_runs(p.db, glm)
    q = glmshare.quality(p.db, _GS_CFG, glm, tasks, runs, {}, {}, set(), 1.0, now)
    assert q["bounces"] == 1, q

def test_the_glm_code_judge_rolls_back_a_clearly_worse_code_arm_and_leaves_the_work_judge_alone(
        env, tmp_path, monkeypatch):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    for _ in range(4):     # the Claude baseline: sonnet-arm code tasks, all passing
        _gs_code_arm(p, t0 - 3 * 86400, 1, arm="sonnet")
    for i in range(4):     # the GLM arm: every task failing its first review
        tid = _gs_code_arm(p, t0 + 3600, 0, arm="glm")
        d = tmp_path / f"code-{tid}"
        d.mkdir()
        (d / "output.jsonl").write_text(json.dumps({"message": {"model": _GS_GLM}}) + "\n")
        p.db.x("UPDATE runs SET dir=? WHERE task=? AND role='worker'", (str(d), tid))
    v = glmshare.judge_code(p, _GS_CFG, now)
    assert v["state"] == "worse", v
    monkeypatch.setattr(glmshare, "TAIL_BYTES", None)   # a tail read now would fail
    assert glmshare.judge_code(p, _GS_CFG, now) == v   # each run's served model was kept by the first pass
    assert "worse than the Claude baseline past the rollback margin: first review pass rate" in v["why"]
    assert {s["signal"] for s in v["signals"]} == {"first review pass rate", "bounce rate", "tasks done per day"}
    assert _gs_verdict(v, "first review pass rate") == "worse"
    # glm_work's own judge is untouched: it still waits on the work arms, not the code arms
    w = glmshare.judge(p, _GS_CFG, now)
    assert (w["state"], w["why"]) == ("wait", "not enough data: no glm_work arm records yet")


def test_the_glm_code_judge_keeps_a_code_arm_that_matches_its_claude_baseline(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    for ok in (1, 1, 0, 0):   # each arm passes half its code tasks
        _gs_code_arm(p, t0 - 3 * 86400, ok, arm="sonnet")
        _gs_code_arm(p, t0 + 3600, ok, arm="glm")
    for _ in range(8):   # passing Claude work tasks: not code, so outside the code arm's baseline
        tid = _gs_task(p, kind="work")
        _gs_run(p, tid, t0 + 3600, 1, provider="claude", model="claude-sonnet")
        _gs_review(p, tid, "done")
    v = glmshare.judge_code(p, _GS_CFG, now)
    assert v["state"] == "ok", v
    assert v["why"].startswith("within every advance margin of the Claude baseline")
    assert "first review pass rate GLM 50 vs Claude 50, level, within the margins" in v["why"]


def test_a_task_the_opus_arm_finished_counts_only_its_bounce_not_its_review_outcome(env):
    """A GLM-arm task bounced to Opus and finished there keeps its bounce in the GLM arm's numbers, but its
    first review is Opus's verdict, not GLM's: it moves no outcome metric of the GLM arm."""
    from ttp import glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    tid = _gs_task(p, status="done")
    p.db.set_kv(f"glm_work_arm:{tid}", {"arm": "glm", "why": "x", "ts": t0})
    _gs_run(p, tid, t0 + 1800, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
    _gs_run(p, tid, t0 + 5400, 2, provider="claude", model="opus")   # Opus finishes what GLM bounced
    _gs_review(p, tid, "failed")
    v = glmshare.judge(p, _GS_CFG, now)
    assert v["glm_pct"] == 100.0, "the failed review of the Opus-finished task is not GLM's"
    assert "bounce rate GLM 20 vs Claude 0" in v["why"], v["why"]   # its bounce still counts: 1 of 5
    assert all(s["verdict"] != "worse" for s in v["signals"] if s["signal"] == "first review pass rate")
    retry = _gs_task(p, status="done")   # GLM's own work failed and Opus retried it: no bounce, still GLM's outcome
    p.db.set_kv(f"glm_work_arm:{retry}", {"arm": "glm", "why": "x", "ts": t0})
    _gs_run(p, retry, t0 + 1800, 1)
    _gs_run(p, retry, t0 + 5400, 2, provider="claude", model="opus")
    _gs_review(p, retry, "failed")
    assert glmshare.judge(p, _GS_CFG, now)["glm_pct"] < 100.0, "the retry's failed review counts against GLM"


def test_a_task_that_bounced_after_its_first_review_keeps_that_review_as_glms(env):
    """The first review judged GLM's work when the bounce came after it (a reopened task): Opus finishing it
    later does not take that review out of the GLM arm's numbers."""
    from ttp import glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    tid = _gs_task(p, status="done")
    p.db.set_kv(f"glm_work_arm:{tid}", {"arm": "glm", "why": "x", "ts": t0})
    _gs_run(p, tid, t0 + 1800, 1)
    rid = _gs_review(p, tid, "failed")   # GLM's own work, judged first
    p.db.x("UPDATE tasks SET created=? WHERE id=?", (t0 + 3600, rid))
    _gs_run(p, tid, t0 + 90000, 2, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
    _gs_run(p, tid, t0 + 95000, 3, provider="claude", model="opus")
    assert glmshare.judge(p, _GS_CFG, now)["glm_pct"] < 100.0, "the review before the bounce is GLM's"


def test_glm_share_reports_the_first_review_fail_rate_and_code_finding_share_per_probe_arm(env, capsys):
    """GLM code tasks split by task-id parity (treatment even, control odd): first reviews failed, and how many of
    those failed on a code finding (review_failure substantive or mixed, not check_only)."""
    from ttp import glmshare
    p = make(env)
    assert glmshare.report(p, 0, 1_000_000_000.0)["probes"] == {}, "the flag is off"
    p.set_config("glm.probes", True)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 20 * 3600
    even, odd = [], []
    while len(even) < 3 or len(odd) < 3:
        tid = _gs_task(p)
        (even if tid % 2 == 0 else odd).append(tid)
        _gs_run(p, tid, t, 1)
    for tid, status, kind in ((even[0], "done", None), (even[1], "failed", "substantive"), (even[2], "failed", "check_only"),
                              (odd[0], "failed", "mixed"), (odd[1], "failed", "substantive"), (odd[2], "done", None)):
        rv = _gs_review(p, tid, status)
        if kind:
            p.db.x("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"review_failure": kind}), rv))
    s = glmshare.report(p, now - 86400, now)
    got = {a: (v["reviewed"], v["failed"], v["code_findings"], v["first_fail_pct"], v["logic_bug_pct"])
           for a, v in s["probes"].items()}
    assert got == {"treatment": (3, 2, 1, 66.7, 50.0), "control": (3, 2, 2, 66.7, 100.0)}, got
    out = glmshare.text(s)
    assert "GLM code probes treatment: first review failed 66.7% of 3, 50% of the failures on a code finding" in out, out


def test_glm_share_probe_arms_count_only_tasks_made_after_the_flag_turned_on(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    old = [_gs_task(p) for _ in range(4)]
    for tid in old:
        p.db.x("UPDATE tasks SET created=? WHERE id=?", (now - 40 * 86400, tid))
        _gs_run(p, tid, now - 20 * 3600, 1)
        _gs_review(p, tid, "failed")
    p.set_config("glm.probes", True)
    assert glmshare.probes_on_since(p) > now - 40 * 86400
    new = [_gs_task(p) for _ in range(2)]
    for tid in new:
        _gs_run(p, tid, now - 20 * 3600, 1)
        _gs_review(p, tid, "done")
    arms = glmshare.report(p, now - 86400, now)["probes"]
    assert sum(v["reviewed"] for v in arms.values()) == 2 and sum(v["failed"] for v in arms.values()) == 0


def test_glm_share_probe_window_ignores_rollout_changes_that_leave_the_project_covered(env, monkeypatch):
    from ttp import glmshare, rollout
    p = make(env)
    ring = rollout.ring_of(p.name)
    rec = lambda ts, kind, old, new: {"ts": ts, "kind": kind, "flag": "glm_probes", "from": old, "to": new}
    monkeypatch.setattr(rollout, "ledger", lambda flag=None: [rec(100.0, "set", "off", ring), rec(900.0, "promote", ring, 2)])
    assert glmshare.probes_on_since(p) == 100.0   # a promote that changes nothing for this project keeps its window
    monkeypatch.setattr(rollout, "ledger", lambda flag=None: [rec(100.0, "set", "off", ring), rec(500.0, "set", ring, "off"),
                                                              rec(900.0, "set", "off", 2)])
    assert glmshare.probes_on_since(p) == 900.0
    p.set_config("glm.probes", True)
    (p.state / "config-changes.jsonl").unlink(missing_ok=True)   # set by hand, no change log: no window start
    assert glmshare.probes_on_since(p) == 0.0


def test_the_quota_alternate_judge_names_the_alternate_worse_than_its_claude_baseline(env, monkeypatch):
    from ttp import glmshare, modelquota, project, rollout, route
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "gs-quota-home")
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    assert glmshare.judge_quota(p, _GS_CFG, now)["state"] == "wait"
    for _ in range(4):
        _gs_decided(p, t0 - 3 * 86400, 1, provider="claude")
    tids = []
    for i, (m, ok) in enumerate([("alt-a", 0)] * 4 + [("alt-b", 1)] * 4):
        tid = _gs_task(p, status="done" if ok else "failed")
        tids.append(tid)
        alt = {"from": _GS_GLM, "to": m, "n": 1, "why": "empty", "until": now}
        _gs_run(p, tid, t0 + 3600 * (i + 1), 1, model=m, note={route.KEY: {"to": "chat", "model": m, modelquota.KEY: alt}})
        _gs_review(p, tid, "done" if ok else "failed")
    v = glmshare.judge_quota(p, _GS_CFG, now)
    assert (v["state"], v["model"]) == ("worse", "alt-a"), v
    assert v["why"].startswith("alternate alt-a: worse than the Claude baseline") and "Claude baseline 4 with" in v["why"]
    # An alternate's runs are its own by the model they ran on, not by a GLM name (alt-a has none).
    tasks, runs = p.db.tasks_by_ids(tids), glmshare._worker_runs(p.db, tids)
    q = lambda mine=None: glmshare.quality(p.db, _GS_CFG, tids[:4], tasks, runs, {}, {}, set(), 1, now,  # noqa: E731
                                           mine=mine)["glm_runs"]
    assert (q(), q(glmshare.row_on_glm), q(lambda r: r["model"] == "alt-a")) == (4, 0, 4)
    rollout.stop_project(modelquota.FLAG, f"{p.name}:alt-a", "worse")
    v = glmshare.judge_quota(p, _GS_CFG, now)
    assert (v["state"], v["model"]) == ("ok", "alt-b"), v


def test_a_why_line_names_the_arm_it_judges_so_an_alternates_never_says_glm():
    from ttp import glmshare
    rate = {"signal": "first review pass rate", "glm": 54.5, "base": 87.6, "worse_by": 33.1, "verdict": "worse",
            "rollback": 25, "advance": 10}
    corr = {"signal": "user corrections", "glm": 2, "glm_rate": 0.5, "base": 0.1, "unattributed": 0, "advance": 0.3}
    for s in (rate, corr):
        alt = glmshare._says(s, "alternate alt-a")
        assert "alternate alt-a" in alt and "GLM" not in alt, alt
        assert "GLM" in glmshare._says(s) and "alternate" not in glmshare._says(s)   # the GLM arm's line is as before
    assert glmshare._says(rate, "alternate alt-a").startswith("first review pass rate alternate alt-a 54.5 vs Claude 87.6")


def test_an_alternate_served_task_is_judged_by_the_alternate_judge_never_on_the_glm_side(env, monkeypatch):
    from ttp import glmshare, modelquota, project, route
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "gs-alt-side-home")
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    alt = []
    for i in range(4):   # glm-arm tasks a listed alternate served, all failing their first review
        tid = _gs_task(p, status="failed")
        p.db.set_kv(f"glm_work_arm:{tid}", {"arm": "glm", "why": "x", "ts": t0 + 3600 * (i + 5)})
        note = {route.KEY: {"to": "chat", "model": "alt-a", modelquota.KEY: {"from": _GS_GLM, "to": "alt-a", "n": 1,
                                                                            "why": "empty", "until": now}}}
        _gs_run(p, tid, t0 + 3600 * (i + 5), 1, model="alt-a", note=note)
        _gs_review(p, tid, "failed")
        alt.append(tid)
    bounced = _gs_task(p, status="done")   # an alternate run that handed its task back to Opus
    p.db.set_kv(f"glm_work_arm:{bounced}", {"arm": "glm", "why": "x", "ts": t0 + 3600 * 9})
    note = {route.KEY: {"to": "chat", "model": "alt-a", "fallback": route.BOUNCE,
                        modelquota.KEY: {"from": _GS_GLM, "to": "alt-a", "n": 1, "why": "empty", "until": now}}}
    _gs_run(p, bounced, t0 + 3600 * 9, 1, model="alt-a", note=note)
    v = glmshare.judge(p, _GS_CFG, now)
    assert (v["state"], v["n"]) == ("ok", 4), v
    assert v["why"].startswith("within every advance margin") and "GLM-served only: GLM 4 tasks" in v["why"], v
    assert "bounce rate GLM 0 vs" in v["why"], v   # the alternate's bounce is never GLM's
    q = glmshare.judge_quota(p, _GS_CFG, now)
    assert (q["model"], q["n"], q["state"]) == ("alt-a", 5, "worse"), q
    assert "bounce rate alternate alt-a 20 vs" in q["why"] and "GLM" not in q["why"], q   # 1 of its 5 tasks bounced


def test_the_alternate_judge_counts_a_task_only_when_the_alternate_wrote_the_work_reviewed(env, monkeypatch):
    from ttp import glmshare, modelquota, project, route
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "gs-alt-own-home")
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    for _ in range(4):
        _gs_decided(p, t0 - 3 * 86400, 1, provider="claude")
    alt = {"from": _GS_GLM, "to": "alt-a", "n": 1, "why": "empty", "until": now}
    note = {route.KEY: {"to": "chat", "model": "alt-a", modelquota.KEY: alt}}

    def task(i, first, status, before=(), after=()):   # the alternate's run, others' runs before/after the first review
        tid = _gs_task(p, status=status)
        s = t0 + 3600 * (i + 1)
        _gs_run(p, tid, s, 1, model="alt-a", note=note)
        for j, (prov, model) in enumerate(before):
            _gs_run(p, tid, s + 600 * (j + 1), 1, provider=prov, model=model)
        rv = _gs_review(p, tid, first)
        p.db.x("UPDATE tasks SET created=? WHERE id=?", (s + 3600, rv))
        for j, (prov, model) in enumerate(after):
            _gs_run(p, tid, s + 7200 + 600 * j, 1, provider=prov, model=model)
        return tid

    for i in range(4):
        task(i, "done", "done")   # the alternate alone wrote it
    judge = lambda: glmshare.judge_quota(p, _GS_CFG, now)   # noqa: E731
    assert (judge()["state"], judge()["n"]) == ("ok", 4), judge()
    for i in range(4, 8):   # Claude finished the work before its review failed: not the alternate's outcome
        task(i, "failed", "failed", before=[("claude", "opus")])
    v = judge()
    assert (v["state"], v["n"], v["glm_pct"]) == ("ok", 4, 100.0), v
    task(8, "failed", "failed", after=[("claude", "opus")])   # the review judged the alternate's work: a fix came after
    v = judge()
    assert (v["n"], v["glm_pct"]) == (5, 80.0), v
    assert "Claude baseline 4 with" in v["why"], v
    tid = task(9, "done", "done", before=[("claude", "opus")])   # no deciding review yet: every run is the work so far
    p.db.x("DELETE FROM tasks WHERE id=?", (tid + 1,))
    assert judge()["n"] == 5, judge()   # Claude's run left it out of the count


def test_a_glm_arm_task_a_non_glm_stand_in_served_without_a_quota_record_is_left_out_of_the_glm_side(env, monkeypatch):
    from ttp import glmshare, project
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "gs-standin-home")
    p = make(env)
    now = 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    for i in range(4):
        tid = _gs_task(p, status="failed")
        p.db.set_kv(f"glm_work_arm:{tid}", {"arm": "glm", "why": "x", "ts": t0 + 3600 * (i + 5)})
        _gs_run(p, tid, t0 + 3600 * (i + 5), 1, model="stand-in-b")
        _gs_review(p, tid, "failed")
    v = glmshare.judge(p, _GS_CFG, now)
    assert (v["state"], v["n"]) == ("ok", 4), v


def test_a_task_a_quota_alternate_served_is_never_counted_in_the_claude_baseline(env):
    from ttp import glmshare
    p = make(env)
    cfg = {"route": {"glm_work": {"min_tasks": 3, "min_base": 5}}}
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    for ok in (1, 1, 1, 1, 0):
        _gs_decided(p, t0 - 3 * 86400, ok, provider="claude")
    alt = []
    for _ in range(3):   # first run on an alternate model, no arm record: not Claude's, whatever it ran on
        tid = _gs_task(p, status="failed")
        _gs_run(p, tid, t0 - 3 * 86400, 1, model="alt-a")
        _gs_review(p, tid, "failed")
        alt.append(tid)
    for i in range(3):
        _gs_decided(p, t0 + 3600 * i, 1, arm="glm")
    fallback = _gs_task(p)
    _gs_run(p, fallback, t0 - 3 * 86400, 1, note={"model_used": "haiku"})
    _gs_review(p, fallback, "done")
    v = glmshare.judge(p, cfg, now)
    assert "Claude baseline 6 with an outcome" in v["why"] and "GLM 100 vs Claude 83.3" in v["why"], v
    runs = glmshare._worker_runs(p.db, alt + [fallback])
    assert [glmshare.arm_of(t, runs[t], {}, {}) for t in alt] == ["glm"] * 3
    assert glmshare.arm_of(fallback, runs[fallback], {}, {}) == "claude"


def _gs_sig_q(passed, reviewed):
    """One arm's quality dict with only what signals() reads."""
    return {"tasks": reviewed, "done": passed, "failed": 0, "reopened": 0, "reviewed": reviewed,
            "first_pass": passed, "fix_rounds": 0, "bounces": 0, "decided": reviewed, "glm_runs": 0,
            "incidents": 0, "first_pass_pct": round(100.0 * passed / reviewed, 1), "bad_pct": 0.0,
            "fix_rounds_per_reviewed": 0.0, "bounce_pct": 0.0, "done_per_day": 1.0}


def test_record_served_marks_a_run_the_row_names_wrong(tmp_path):
    from ttp import glmshare
    d = tmp_path / "990"
    d.mkdir()
    (d / "output.jsonl").write_text(
        '{"type": "assistant", "message": {"model": "claude-sonnet-5-5"}}\n'
        '{"type": "assistant", "parent_tool_use_id": "t1", "message": {"model": "claude-opus-5-5"}}\n'   # a subagent
        '{"type": "assistant", "message": {"model": "<synthetic>"}}\n')                                 # the CLI's own
    note = {}
    glmshare.record_served("zai-org/GLM-5.3", note, d)     # the row keeps the asked-for model
    assert note == {"model_used": "claude-sonnet-5-5"}
    note = {"model_used": "zai-org/GLM-4.5"}               # an earlier record stands
    glmshare.record_served("zai-org/GLM-5.3", note, d)
    assert note == {"model_used": "zai-org/GLM-4.5"}


def test_a_first_review_gap_past_the_rollback_margin_is_worse_only_when_it_is_significant():
    from ttp import glmshare
    st = glmshare.settings({})
    empty = {"done_per_day": 1.0, "decided": 10}
    corrections = {"on": 0, "claude_rate": 0.0, "glm_rate": 0.0, "unattributed": 0}
    # A gap past the 15-point rollback margin on a sample that cannot tell it from noise: holds.
    g = glmshare.signals(_gs_sig_q(17, 27), _gs_sig_q(45, 56), empty, empty, corrections, st)
    s = {x["signal"]: x for x in g}["first review pass rate"]
    assert (s["verdict"], s["p"] > 0.05) == ("hold", True), s
    # The same margin on a clearly significant gap rolls back.
    g = glmshare.signals(_gs_sig_q(10, 40), _gs_sig_q(45, 56), empty, empty, corrections, st)
    s = {x["signal"]: x for x in g}["first review pass rate"]
    assert s["verdict"] == "worse" and s["p"] <= st["worse_p"], s
    # A non-proportion signal keeps the margin alone: fix rounds need no significance test.
    g = glmshare.signals(_gs_q_badrounds(), _gs_sig_q(45, 56), empty, empty, corrections, st)
    s = {x["signal"]: x for x in g}["fix rounds per reviewed task"]
    assert "p" not in s and s["verdict"] == "worse", s


def _gs_q_badrounds():
    q = _gs_sig_q(45, 56)
    q["fix_rounds_per_reviewed"] = 1.0
    return q


def test_glm_arm_tasks_whose_runs_a_capacity_fallback_served_are_in_neither_arm(env):
    from ttp import glmshare, route
    p = make(env)
    glm, claude = _gs_task(p), _gs_task(p)
    p.db.set_kv(f"glm_work_arm:{glm}", {"arm": "glm", "why": "covered", "ts": 1000.0})
    p.db.set_kv(f"glm_work_arm:{claude}", {"arm": "holdout", "why": "holdout", "ts": 1000.0})
    # The GLM-arm task's run row names the asked-for model; a capacity fallback served Claude instead.
    _gs_run(p, glm, 2000.0, 1, note={"model_used": "claude-sonnet-5-5"})
    _gs_run(p, claude, 2000.0, 1, provider="claude", model="opus")
    d = p.runs / "990"                     # a second GLM-arm task whose served model only its output.jsonl names
    d.mkdir(parents=True)
    (d / "output.jsonl").write_text(
        '{"type": "system", "subtype": "init", "model": "claude-sonnet-5-5"}\n'
        '{"type": "assistant", "message": {"model": "claude-sonnet-5-5"}}\n')
    glm2 = _gs_task(p)
    p.db.set_kv(f"glm_work_arm:{glm2}", {"arm": "glm", "why": "covered", "ts": 1000.0})
    rid = _gs_run(p, glm2, 2000.0, 1)
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(d), rid))
    tasks = {t: p.db.task(t) for t in (glm, glm2, claude)}
    runs = glmshare._worker_runs(p.db, [glm, glm2, claude])
    assert not any(glmshare.row_on_tt(r) for t in (glm, glm2) for r in runs[t])
    q = glmshare.quality(p.db, p.config(), [glm, glm2], tasks, runs, {}, {}, set(), 1.0, 3000.0)
    assert q["tasks"] == 0 and q["glm_runs"] == 0, q          # neither arm holds them
    # A task whose runs a GLM model served still counts.
    glm3 = _gs_task(p)
    p.db.set_kv(f"glm_work_arm:{glm3}", {"arm": "glm", "why": "covered", "ts": 1000.0})
    _gs_run(p, glm3, 2000.0, 1)
    q2 = glmshare.quality(p.db, p.config(), [glm3], {glm3: p.db.task(glm3)},
                          glmshare._worker_runs(p.db, [glm3]), {}, {}, set(), 1.0, 3000.0)
    assert (q2["tasks"], q2["glm_runs"]) == (1, 1), q2
    # The Claude arm never loses its tasks to the rule.
    q3 = glmshare.quality(p.db, p.config(), [claude], tasks, runs, {}, {}, set(), 1.0, 3000.0, arm="claude")
    assert q3["tasks"] == 1, q3
    # A GLM-arm task whose only bounce an Opus-served row made is no GLM bounce: neither arm holds it either.
    glm4 = _gs_task(p)
    _gs_run(p, glm4, 2000.0, 1, provider="claude", model="opus",
            note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
    q4 = glmshare.quality(p.db, p.config(), [glm4], {glm4: p.db.task(glm4)},
                          glmshare._worker_runs(p.db, [glm4]), {}, {}, set(), 1.0, 3000.0)
    assert (q4["tasks"], q4["bounces"]) == (0, 0), q4


def test_a_quota_alternate_run_counts_in_the_glm_arm_quality(env, tmp_path):
    from ttp import glmshare
    p = make(env)
    tid = _gs_task(p)
    p.db.set_kv(f"glm_work_arm:{tid}", {"arm": "glm", "why": "covered", "ts": 1000.0})
    model = "moonshotai/Kimi-K3.1-Pro"
    note = {"route": {"to": "chat", "model": model, "quota_alt": {"from": "glm", "to": model, "n": 1}}}
    rid = _gs_run(p, tid, 2000.0, 1, model=model, note=note)
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(tmp_path / "missing-run-dir"), rid))
    _gs_review(p, tid, "done")
    run = glmshare._worker_runs(p.db, [tid])[tid][0]
    assert not glmshare.row_on_glm(run) and glmshare.row_on_tt(run)   # the recorded quota-alternate shape
    assert not glmshare.row_on_tt({"provider": "chat", "model": "", "note": None, "dir": None})
    standin = {"provider": "chat", "model": _GS_GLM, "dir": None,
               "note": {"model_rank": {"mid_run": [{"from": _GS_GLM, "to": model}], "ran": model, "asked": _GS_GLM}}}
    assert glmshare.row_on_tt(standin)
    q = glmshare.quality(p.db, p.config(), [tid], {tid: p.db.task(tid)}, {tid: [run]}, glmshare._reviews(p.db, 0),
                         {}, set(), 1.0, 3000.0)
    assert (q["tasks"], q["done"], q["reviewed"], q["first_pass"], q["glm_runs"]) == (1, 1, 1, 1, 1), q
    assert q["first_pass_pct"] == 100.0 and rid == run["id"]
    p.db.update_task(tid, labels=["needs_device", "resource:box-a-device"])
    p.db.x("INSERT INTO events(ts,source,kind,text,task) VALUES(?,?,?,?,?)",
           (2500.0, "watcher", "device_reset", "box-a-device reset", tid))
    with_incident = glmshare.quality(p.db, p.config(), [tid], {tid: p.db.task(tid)}, {tid: [run]},
                                     glmshare._reviews(p.db, 0), {}, set(), 1.0, 3000.0)
    assert with_incident["incidents"] == 1
    empty = _gs_task(p)
    no_runs = glmshare.quality(p.db, p.config(), [empty], {empty: p.db.task(empty)}, {empty: []}, {}, {}, set(), 1.0, 3000.0)
    assert no_runs["incidents"] == 0


def test_a_bounced_alternate_keeps_its_outcome_until_a_core_model_finishes_it(env):
    from ttp import glmshare, route
    p = make(env)
    model = "moonshotai/Kimi-K3.1-Pro"

    def measured(tid):
        return glmshare.quality(p.db, p.config(), [tid], {tid: p.db.task(tid)}, glmshare._worker_runs(p.db, [tid]),
                                glmshare._reviews(p.db, 0), {}, set(), 1.0, 3000.0)

    alternate = _gs_task(p)
    _gs_run(p, alternate, 2000.0, 1, model=model, note={route.KEY: {"fallback": route.BOUNCE}})
    _gs_review(p, alternate, "failed")
    q = measured(alternate)
    assert (q["tasks"], q["bounces"], q["reviewed"], q["first_pass"], q["glm_runs"]) == (1, 1, 1, 0, 1), q

    finished_on_core = _gs_task(p)
    _gs_run(p, finished_on_core, 2000.0, 1, model=model, note={route.KEY: {"fallback": route.BOUNCE}})
    _gs_run(p, finished_on_core, 2100.0, 1, model=model, note={"model_used": "claude-sonnet-5-5"})
    _gs_review(p, finished_on_core, "failed")
    q = measured(finished_on_core)
    assert (q["tasks"], q["bounces"], q["reviewed"], q["glm_runs"]) == (1, 1, 0, 1), q


def test_glm_share_counts_the_model_that_served_a_run_not_the_one_its_row_asked_for(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 5 * 3600
    _gs_run(p, _gs_task(p), t, 1)                                     # served by GLM
    for kind in ("code", "review"):                                   # the row asks GLM; a capacity fallback served Claude
        rid = _gs_run(p, _gs_task(p, kind=kind), t, 2)
        d = p.runs / str(rid)
        d.mkdir(parents=True)
        (d / "output.jsonl").write_text('{"type": "assistant", "message": {"model": "claude-sonnet-5-5"}}\n')
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(d), rid))
    s = glmshare.report(p, now - 86400, now)
    assert (s["total"]["glm_runs"], s["total"]["glm_hours"], s["total"]["hour_pct"]) == (1, 1.0, 20.0), s["total"]
    assert s["reviews_on_tt"] == [] and "reviews_on_glm" not in s and s["bad_output"] == []
    assert sum(v["runs"] for v in s["held"].values()) == 2, s["held"]


def test_the_digest_line_gives_the_share_with_and_without_the_largest_project(env, monkeypatch, tmp_path):
    """The rollout digest's GLM share line: this project's share, every local project's, and the same
    figure without the largest contributor, so a wake needs no `ttp stats --glm-share` call."""
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0
    _gs_run(p, _gs_task(p), now - 3600, 1)                       # 1 GLM hour here
    other = make({**env, "repo": str(tmp_path / "repo2")}, name="demo2")  # a second project, 3 Claude hours
    for _ in range(3):
        _gs_run(other, _gs_task(other), now - 3600, 1, provider="claude", model="opus")
    from ttp import rollout as _r
    monkeypatch.setattr(_r, "local_projects", lambda: {p.name: p, other.name: other})
    line = glmshare.share_line(p, now)
    assert "this project 100.0% of 1.0h" in line and "all projects 25.0%" in line, line
    assert f"without {other.name} 100.0%" in line, line


def test_the_digest_share_line_covers_its_own_day_not_the_wake_span(env, monkeypatch, tmp_path):
    """The share line's window is a fixed trailing day (the `ttp stats --glm-share --all --days 1`
    lookup a wake makes), never the minutes since the last wake: a digest called with
    since=now-60 still reports the day's share, and runs outside the day stay out."""
    from ttp import rollout
    p = make(env)
    now = 1_000_000_000.0
    _gs_run(p, _gs_task(p), now - 3600, 1)                        # inside the line's day
    old = make({**env, "repo": str(tmp_path / "repo3")}, name="demo3")
    for _ in range(3):                                             # outside it: left out
        _gs_run(old, _gs_task(old), now - 30 * 3600, 1, provider="claude", model="opus")
    monkeypatch.setattr(rollout, "local_projects", lambda: {p.name: p, old.name: old})
    share = next(l for l in rollout.digest_lines(p, now - 60, now) if l.startswith("- GLM share"))
    assert "(1 d)" in share and "this project 100.0% of 1.0h" in share, share
    assert "all projects 100.0%" in share, share


def test_the_share_line_leaves_out_the_project_the_setting_names(env, monkeypatch, tmp_path):
    """coordinator.share_exclude names the project the line's 'without' figure drops, largest or
    not; unset, the largest contributor is dropped as before."""
    from ttp import rollout
    p = make(env)
    now = 1_000_000_000.0
    _gs_run(p, _gs_task(p), now - 3600, 1)                        # 1 GLM hour here
    other = make({**env, "repo": str(tmp_path / "repo4")}, name="demo4")
    for _ in range(3):                                             # 3 Claude hours, the largest
        _gs_run(other, _gs_task(other), now - 3600, 1, provider="claude", model="opus")
    named = make({**env, "repo": str(tmp_path / "repo5")}, name="demo5")
    t = _gs_task(named)                                            # 2 hours, a smaller project
    _gs_run(named, t, now - 3600, 1)
    _gs_run(named, t, now - 3600, 1, provider="claude", model="opus")
    p.set_config("coordinator.share_exclude", named.name)
    monkeypatch.setattr(rollout, "local_projects",
                        lambda: {p.name: p, other.name: other, named.name: named})
    share = next(l for l in rollout.digest_lines(p, now - 60, now) if l.startswith("- GLM share"))
    assert f"without {named.name} 25.0%" in share and "all projects 33.3%" in share, share


def test_glm_share_splits_the_capacity_fallback_by_cause_with_recorded_and_read_back_rows(env):
    """cells: capacity-causes"""
    from ttp import glmshare, glmwait, modelquota, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t, cl = now - 23 * 3600, {"provider": "claude", "model": "sonnet"}

    def run(hours, entry, task=None, **kw):
        _gs_run(p, task or _gs_task(p), t, hours, note={"code_arm": {"arm": "glm", "why": "coin at holdout 0.1"},
                                                        route.KEY: {"to": "chat", **entry}}, **{**cl, **kw})

    run(0.1, {"fallback": "quota", "capacity_cause": "wait_skipped_exempt"})   # recorded at its start
    run(0.2, {"fallback": "paced", "capacity_cause": "wait_off"})
    run(0.4, {"fallback": "quota", modelquota.KEY: {"until": t + 3 * 3600}})   # read back: its window was far
    run(0.8, {"fallback": "quota", modelquota.KEY: {"until": t + 300}})       # read back: near, no wait: unknown
    run(1.6, {"fallback": "busy_wait_expired", "waited_s": 90.0})
    urgent = _gs_task(p)
    p.db.x("UPDATE tasks SET priority=1 WHERE id=?", (urgent,))
    run(3.2, {"fallback": "paced"}, task=urgent)
    waited = _gs_task(p)
    with open(p.state / glmwait.FILE, "w") as f:
        f.write(json.dumps({"task": waited, "outcome": "sonnet", "started": t + 10}) + "\n")
    run(6.4, {"fallback": "quota"}, task=waited)
    got = glmshare.held(p, now - 86400, now)["GLM capacity fallback"]
    assert {c: (v["runs"], v["hours"], v["recorded"]) for c, v in got["causes"].items()} == {
        "start_wait_expired": (2, 8.0, 0), "wait_skipped_urgent": (1, 3.2, 0),
        "wait_off": (1, 0.2, 1), "wait_skipped_exempt": (1, 0.1, 1), "window_beyond_bound": (1, 0.4, 0),
        "other": (1, 0.8, 0)}, got["causes"]
    text = glmshare.text({"project": "p", "days": 1, "total": {"hour_pct": 1, "hours": 1, "run_pct": 1, "runs": 1},
                          "roles": {}, "arms": {}, "held": {"GLM capacity fallback": {**got, "user_rule": False}},
                          "claude_usd_per_day": 0, "corrections": {"n": 0}})
    assert "      start_wait_expired: 8.00 h, 2 runs (0 recorded, 2 read back)" in text


def test_glm_share_names_a_keeper_for_every_route_path_and_leaves_none_unrecorded(env):
    """cells: unrecorded"""
    from ttp import glmshare, modelquota, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 23 * 3600
    paths = {   # a route entry per way a run stays off GLM: (the entry, the keeper that must name it)
        "bucket empty, alternate served": ({"fallback": "none", modelquota.KEY: {"from": "glm", "until": t + 900, "to": "alt-a"}},
                                           glmshare.CAPACITY_KEEPER),
        "minute cap, alternate served": ({"fallback": "none", modelquota.KEY: {"until": 0.0, "minute": True, "to": "alt-a"}},
                                         glmshare.CAPACITY_KEEPER),
        "alternate shared the load": ({"fallback": "timeout", modelquota.KEY: {"until": 0.0, "to": "alt-b", "n": 2}}, "quota split"),
        "alternate picked, then core after a login fault": ({"fallback": "auth", modelquota.KEY: {"until": 0.0, "to": "alt-a"}},
                                                           "route fallback: auth"),
        "endpoint rate limit": ({"fallback": "rate_limit"}, glmshare.CAPACITY_KEEPER),
        "bounced to Opus": ({"fallback": route.BOUNCE}, "needs_opus bounce"),
        "endpoint logged out": ({"fallback": "auth"}, "route fallback: auth"),
        "endpoint down": ({"fallback": "down"}, "route fallback: down"),
        "model missing": ({"fallback": "model_missing"}, "route fallback: model_missing"),
        "run ended without a hand-off": ({"fallback": "no_handoff"}, "route fallback: no_handoff"),
    }
    for entry, _ in paths.values():
        _gs_run(p, _gs_task(p), t, 1, provider="chat", model="alt-a", note={
            "code_arm": {"arm": "glm", "run": "glm", "why": "coin at holdout 0.1"}, route.KEY: {"to": "chat", **entry}})
    _gs_run(p, _gs_task(p, kind="work"), t, 1, provider="claude", model="opus", note={route.CORE_WHY: route.NO_WHY})
    got = glmshare.held(p, now - 86400, now)
    assert "unrecorded" not in got, got
    assert {k for k in got} == {want for _, want in paths.values()} | {route.NO_WHY}, got
    assert got[glmshare.CAPACITY_KEEPER]["causes"]["quota_alternate"]["runs"] == 2   # not read as a mid-run refusal


def test_glm_share_reads_back_whether_a_capacity_skip_was_needed(env):
    """cells: capacity-skip-read-back"""
    from ttp import glmshare, modelquota, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 23 * 3600

    def run(hours, entry, task=None):
        _gs_run(p, task or _gs_task(p), t, hours, provider="claude", model="sonnet", note={
            "code_arm": {"arm": "glm", "why": "coin at holdout 0.1"}, route.KEY: {"to": "chat", **entry}})

    run(0.1, {"fallback": "quota", "capacity_cause": "wait_skipped_exempt", "window_s": 0.0})     # recorded: GLM had room
    run(0.2, {"fallback": "quota", "capacity_cause": "wait_skipped_exempt", "window_s": 1800.0})  # recorded: it was closed
    run(0.4, {"fallback": "quota", "capacity_cause": "wait_skipped_urgent", "window_s": 0.0})
    urgent = _gs_task(p)
    p.db.x("UPDATE tasks SET priority=1 WHERE id=?", (urgent,))
    run(0.8, {"fallback": "quota", modelquota.KEY: {"until": t - 60}}, task=urgent)               # an older row: read back, open
    run(1.6, {"fallback": "paced"}, task=urgent)                                                    # an older row: cannot be told
    got = glmshare.held(p, now - 86400, now)[glmshare.CAPACITY_KEEPER]["causes"]
    assert got["wait_skipped_exempt"]["room"] == {"checked": 2, "open": 1, "open_hours": 0.1}, got
    assert got["wait_skipped_urgent"]["room"] == {"checked": 2, "open": 2, "open_hours": 1.2}, got
    s = {"project": "p", "days": 1, "total": {"hour_pct": 1, "hours": 1, "run_pct": 1, "runs": 1}, "roles": {}, "arms": {},
         "held": {glmshare.CAPACITY_KEEPER: {**glmshare.held(p, now - 86400, now)[glmshare.CAPACITY_KEEPER], "user_rule": False}},
         "claude_usd_per_day": 0, "corrections": {"n": 0}}
    assert "GLM had room at the start (skip not needed): 1 of 2 checked (0.10 h); 0 could not be told" in glmshare.text(s)


def test_glm_share_counts_a_run_that_started_on_glm_and_was_refused_mid_run_as_its_own_cause(env):
    """cells: capacity-causes"""
    from ttp import glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 23 * 3600
    chat = {"provider": "chat", "model": "claude-sonnet"}   # served by another model through the chat route

    def run(hours, entry, **kw):
        _gs_run(p, _gs_task(p), t, hours, note={"code_arm": {"arm": "glm", "why": "coin at holdout 0.1"},
                                                route.KEY: {"to": "chat", "fallback": "quota", **entry}}, **{**chat, **kw})

    run(0.5, {"capacity_cause": glmshare.MIDRUN})                 # recorded when the run finished
    run(1.0, {})                                                    # an older run: its route target served it
    run(2.0, {"capacity_cause": "wait_off"})                       # a recorded start cause wins over the read-back
    got = glmshare.held(p, now - 86400, now)["GLM capacity fallback"]["causes"]
    assert {c: (v["runs"], v["hours"], v["recorded"]) for c, v in got.items()} == {
        "midrun_refusal": (2, 1.5, 1), "wait_off": (1, 2.0, 1)}, got
    held = {"GLM capacity fallback": {**glmshare.held(p, now - 86400, now)["GLM capacity fallback"], "user_rule": False}}
    text = glmshare.text({"project": "p", "days": 1, "total": {"hour_pct": 1, "hours": 1, "run_pct": 1, "runs": 1},
                          "roles": {}, "arms": {}, "held": held, "claude_usd_per_day": 0, "corrections": {"n": 0}})
    assert "      midrun_refusal: 1.50 h, 2 runs (1 recorded, 1 read back)" in text, text
    assert "read back: wait_skipped_exempt and wait_off count as other" in text, text


def test_glm_share_reads_a_paced_run_back_without_the_quota_files_current_reset(env, monkeypatch):
    """cells: capacity-causes"""
    from ttp import glmquota, glmshare, route
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = (now - 23 * 3600) // 3600 * 3600 + 2400   # 20 minutes before the next UTC hour: inside the wait bound
    monkeypatch.setattr(glmquota, "view", lambda cfg, now=None: {"exhausted": True, "reset": now + 6 * 3600})
    _gs_run(p, _gs_task(p), t, 1.0, provider="claude", model="sonnet", note={
        "code_arm": {"arm": "glm", "why": "coin at holdout 0.1"}, route.KEY: {"to": "chat", "fallback": "paced"}})
    got = glmshare.held(p, now - 86400, now)["GLM capacity fallback"]["causes"]
    assert list(got) == ["other"], got


def test_the_tt_model_share_sums_glm_and_alternate_hours_per_project_and_overall(env, monkeypatch, tmp_path):
    """The TT-model share counts every chat-provider model's hours, so a run an alternate served adds to it
    while the GLM share stays the GLM model's alone; the line and the text carry both."""
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0
    _gs_run(p, _gs_task(p), now - 4 * 3600, 2)                                                # GLM: 2 h
    _gs_run(p, _gs_task(p), now - 4 * 3600, 1, model="example-org/Alternate-3-Pro")            # an alternate: 1 h
    _gs_run(p, _gs_task(p), now - 4 * 3600, 1, provider="claude", model="opus")                # Claude: 1 h
    other = make({**env, "repo": str(tmp_path / "repo2")}, name="demo2")
    _gs_run(other, _gs_task(other), now - 4 * 3600, 4, model="example-org/Alternate-3-Pro")    # 4 alternate hours
    from ttp import rollout as _r
    monkeypatch.setattr(_r, "local_projects", lambda: {p.name: p, other.name: other})
    s = glmshare.report(p, now - 86400, now)["total"]
    assert (s["hours"], s["glm_hours"], s["tt_hours"], s["hour_pct"], s["tt_pct"]) == (4.0, 2.0, 3.0, 50.0, 75.0), s
    line = glmshare.share_line(p, now)
    assert "this project 50.0% of 4.0h; all projects 25.0%" in line, line
    assert "TT models (GLM and alternates) this project 75.0%, all projects 87.5%" in line, line
    assert "TT models (GLM and alternates) 75% of the hours" in glmshare.text(glmshare.report(p, now - 86400, now)), "the text names it"


def _gs_bounce(p, task, start, hours, refusals, provider="chat", model=_GS_GLM):
    """A run with its guard refusal log (glmguard.REFUSALS) in its own folder."""
    from ttp import glmguard
    rid = _gs_run(p, task, start, hours, provider=provider, model=model)
    d = p.runs / str(rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / glmguard.REFUSALS).write_text("".join(json.dumps(r) + "\n" for r in refusals))
    return rid


def test_guard_fires_excludes_non_refusal_stops_from_guard_bounces(tmp_path):
    from ttp import glmguard, glmshare
    for kind in ("plan", "check", "guard"):
        run = tmp_path / kind
        run.mkdir()
        glmguard.hit(run, "stopped outside a guard refusal", kind=kind)
        assert glmshare.guard_fires(run)["guard_bounces"] == 0, kind
    for back, want in ((True, 1), (False, 0)):   # a refusal counts only when it handed the run back
        run = tmp_path / f"refusal-{back}"
        run.mkdir()
        glmguard.hit(run, "refused", kind="guard")
        (run / glmguard.REFUSALS).write_text(json.dumps({"rule": "credentials", "why": "w", "back": back}) + "\n")
        assert glmshare.guard_fires(run)["guard_bounces"] == want, back


def test_guard_bounces_count_tt_runs_a_refusal_sent_back_with_the_claude_hours_that_followed(env):
    """A run on a TT model (GLM or an alternate) whose guard refusal sent it back to Opus is a bounce, with the
    hours of the task's next run when Claude ran it; a redirect it went on after, a Claude run's refusal and a
    gate stop with no refusal are not."""
    from ttp import glmguard, glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    t = now - 5 * 3600
    a = _gs_task(p)
    _gs_bounce(p, a, t, 0.5, [{"rule": "secret_text", "why": "names a key", "back": False},
                              {"rule": "credentials", "why": "may not read stored secrets", "back": True}],
               model="example-org/Alt-2")
    _gs_run(p, a, t + 3600, 2, provider="claude", model="opus")
    c = _gs_task(p)                                                # its next run on another provider: no Claude hours
    _gs_bounce(p, c, t, 0.5, [{"rule": "publish", "why": "lands only with the push queue", "back": True}])
    _gs_run(p, c, t + 3600, 1, provider="codex", model="gpt")
    _gs_bounce(p, _gs_task(p), t, 0.5, [{"rule": "records", "why": "writes outside", "back": False}])
    _gs_bounce(p, _gs_task(p), t, 0.5, [{"rule": "records", "why": "writes outside", "back": True}],
               provider="claude", model="opus")
    g = _gs_run(p, _gs_task(p), t, 0.5)
    (p.runs / str(g)).mkdir(parents=True, exist_ok=True)
    glmguard.hit(str(p.runs / str(g)), "gate failed", glmguard.GATE)
    got = glmshare.guard_bounces(p, now - 86400, now)
    assert [(b["task"], b["rule"], b["why"], b["claude_h"]) for b in got] == [
        (a, "credentials", "may not read stored secrets", 2.0), (c, "publish", "lands only with the push queue", 0.0)]


def test_guard_bounce_lines_give_each_day_per_project_and_the_worst_rule_first(env, monkeypatch, tmp_path):
    """The daily review's guard-bounce lines cover every project on the host from its own records: one line per
    day of the window, zero days included, with per-project counts and hours moved to Claude, then the rules by
    count, each with its commonest reason (paths left out); [] with no bounce anywhere."""
    from ttp import glmshare, rollout
    p = make(env)
    other = make({**env, "repo": str(tmp_path / "repo6")}, name="demo6")
    monkeypatch.setattr(rollout, "local_projects", lambda: {p.name: p, other.name: other})
    now = 1_000_000_000.0 + 30 * 86400
    assert glmshare.bounce_lines(p, now) == []
    old, new = now - 3 * 86400, now - 3600
    back = lambda rule, why: [{"rule": rule, "why": why, "back": True}]   # noqa: E731
    a = _gs_task(p)
    _gs_bounce(p, a, old, 1, back("credentials", "may not edit the run's identity"))
    _gs_run(p, a, old + 3600, 1.5, provider="claude", model="opus")
    for path in ("/x/a.py", "/y/b.py"):
        _gs_bounce(other, _gs_task(other), new, 1, back("records", f"it writes outside its worktree: {path} (cp destination)"))
    _gs_bounce(p, _gs_task(p), new, 1, back("credentials", "may not edit the run's identity"))
    _gs_bounce(other, _gs_task(other), new, 1, back("credentials", "may not edit the run's identity"))
    lines = glmshare.bounce_lines(p, now)
    days = lines[:-1]
    assert len(days) == glmshare.BAD_DAYS, lines
    from ttp import timefmt
    day = lambda ts: datetime.datetime.fromtimestamp(ts, timefmt.zone(p)).strftime("%Y-%m-%d")   # noqa: E731
    by_day = {ln.split(":")[0]: ln for ln in days}
    assert by_day[day(old)] == f"{day(old)}: 1 guard bounce ({p.name} 1), 1.5 model-h moved to Claude"
    assert by_day[day(new)] == f"{day(new)}: 4 guard bounces ({other.name} 3, {p.name} 1), 0.0 model-h moved to Claude"
    assert sum(ln.endswith(": 0 guard bounces, 0.0 model-h moved to Claude") for ln in days) == glmshare.BAD_DAYS - 2
    assert lines[-1] == ("by rule, worst first (its commonest reason): credentials 3 (may not edit the run's identity "
                         "x3); records 2 (it writes outside its worktree x2)")


def test_guard_bounce_lines_name_the_top_rules_and_the_projects_they_could_not_read(env, monkeypatch, tmp_path, capsys):
    """Past the rules the line names, the rest are counted; a project whose records cannot be read is named and
    left out, never hiding the others; `ttp stats --guard-bounces` prints the same lines, or says there are none."""
    from ttp import cli, glmshare, rollout
    p = make(env)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.chdir(p.root)
    cli.main(["stats", "demo", "--guard-bounces"])
    assert capsys.readouterr().out.strip() == "no guard bounces"

    class Broken:
        name = "broken"
        db = None
    monkeypatch.setattr(rollout, "local_projects", lambda: {p.name: p, "broken": Broken()})
    now = time.time()
    for i in range(glmshare.BOUNCE_RULES + 2):
        for _ in range(glmshare.BOUNCE_RULES + 2 - i):
            _gs_bounce(p, _gs_task(p), now - 3600, 0.1, [{"rule": f"rule{i}", "why": f"reason {i}: cmd", "back": True}])
    lines = glmshare.bounce_lines(p, now)
    assert lines[-1] == "1 project(s) unreadable and left out: broken"
    assert lines[-2].startswith(f"by rule, worst first (its commonest reason): rule0 {glmshare.BOUNCE_RULES + 2} "
                                f"(reason 0 x{glmshare.BOUNCE_RULES + 2}); rule1 "), lines[-2]
    assert lines[-2].endswith("; 2 more rule(s)") and "rule6" not in lines[-2], lines[-2]
    cli.main(["stats", "demo", "--guard-bounces"])
    assert capsys.readouterr().out.strip().splitlines() == lines


def test_the_tt_run_check_reads_ctxforks_public_core_families():
    from ttp import ctxfork, glmshare
    assert set(ctxfork.FAMILIES) >= {"opus", "sonnet", "haiku"}
    assert not glmshare.row_on_tt({"provider": "chat", "model": "opus", "note": None, "dir": None})


def test_glm_share_judge_compares_a_narrowed_arm_with_the_claude_tasks_of_its_scope(env):
    from ttp import glmshare
    p = make(env)
    now, t0 = 1_000_000_000.0 + 60 * 86400, 1_000_000_000.0 + 55 * 86400
    for passed, title in ((1, "Fix typo in help"), (1, "Fix typo in usage"), (0, "Fix typo in status"),
                          (0, "Rework the queue"), (0, "Rework the cache"), (0, "Rework the router")):
        tid = _gs_decided(p, t0 - 3 * 86400, passed, provider="claude")
        p.db.update_task(tid, title=title, spec=f"Goal: {title.lower()}.")
    for _ in range(3):
        _gs_decided(p, t0, 1, arm="glm")
    base = {"min_tasks": 3, "min_base": 3, "worse_p": 1.0}
    assert "Claude baseline 6 with an outcome" in glmshare.judge(p, {"route": {"glm_work": base}}, now)["why"]
    v = glmshare.judge(p, {"route": {"glm_work": {**base, "scope": "single_defect", "on": True, "model": _GS_GLM}}}, now)
    assert "GLM 3 tasks with an outcome; Claude baseline 3 with an outcome" in v["why"], v


def _gs_hours(p, start, tt_h, other_h):
    for i in range(int(tt_h)):
        _gs_run(p, None, start + i * 60, 1)
    for i in range(int(other_h)):
        _gs_run(p, None, start + i * 60, 1, provider="claude", model="opus")


def test_share_drop_fires_under_half_its_baseline_and_holds_until_the_share_recovers(env):
    from ttp import glmshare
    p = make(env)
    now = 1_000_000_000.0 + 30 * 86400
    _gs_hours(p, now - 4 * 86400, 15, 15)                       # the 7 days before: 50%
    _gs_hours(p, now - 12 * 3600, 1, 9)                         # the last day: 10%
    got = glmshare.share_drop(p, now)
    assert got["drop"] and got["base_pct"] == 50.0 and got["day_pct"] == 10.0 and got["since"] == now
    later = now + 7 * 86400                                     # a week on, still low: the baseline is held
    _gs_hours(p, later - 12 * 3600, 1, 9)
    assert not glmshare.share_drop(p, later)["drop"], "unheld, the 7 days before are low too"
    held = glmshare.share_drop(p, later, got)
    assert held["drop"] and held["base_pct"] == 50.0 and held["since"] == now
    quiet = later + 3 * 86400                                   # too few hours: the held drop stands unjudged
    _gs_hours(p, quiet - 3600, 0, 2)
    assert glmshare.share_drop(p, quiet, got)["drop"]
    back = quiet + 3 * 86400
    _gs_hours(p, back - 12 * 3600, 3, 7)                        # 30%: at least half of 50%
    assert not glmshare.share_drop(p, back, got)["drop"]
    p.db.x("DELETE FROM runs")                                  # a baseline under 5% guards nothing
    _gs_hours(p, now - 4 * 86400, 1, 29)
    _gs_hours(p, now - 12 * 3600, 0, 10)
    assert not glmshare.share_drop(p, now)["drop"]


def test_the_daemon_raises_one_high_share_drop_event_a_day_and_queues_a_task_only_without_a_rollback(env):
    from ttp import glmshare, rollout
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    now = time.time()
    _gs_hours(p, now - 4 * 86400, 15, 15)
    _gs_hours(p, now - 12 * 3600, 1, 9)
    assert d.tt_share_watch()["drop"]
    ev = p.db.q("SELECT severity, text FROM events WHERE kind='tt_share_drop'")
    assert len(ev) == 1 and ev[0]["severity"] == "high" and "fell to 10.0%" in ev[0]["text"]
    tasks = p.db.q("SELECT id, labels FROM tasks WHERE labels LIKE '%tt_share_drop%'")
    assert len(tasks) == 1 and f"#{tasks[0]['id']}" in ev[0]["text"]
    d._tt_share_checked = 0
    d.tt_share_watch()
    assert len(p.db.q("SELECT id FROM events WHERE kind='tt_share_drop'")) == 1, "once a day"
    held = p.db.kv(glmshare.DROP_KV)
    p.db.set_kv(glmshare.DROP_KV, {**held, "told": now - 86400})
    rollout._put("project_rollback", "glm_work", {p.name: {"ts": now - 3600, "why": "worse"}})
    d._tt_share_checked = 0
    d.tt_share_watch()
    ev = p.db.q("SELECT text FROM events WHERE kind='tt_share_drop' ORDER BY id")
    assert len(ev) == 2 and "Rolled back here: glm_work" in ev[1]["text"] and "No rollback explains" not in ev[1]["text"]
    assert len(p.db.q("SELECT id FROM tasks WHERE labels LIKE '%tt_share_drop%'")) == 1, "the open one, not another"


def test_a_closed_restore_task_is_not_queued_again_for_the_same_drop_and_a_recovery_clears_the_hold(env):
    from ttp import glmshare, rollout
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    now = time.time()
    _gs_hours(p, now - 4 * 86400, 15, 15)
    _gs_hours(p, now - 12 * 3600, 1, 9)
    rollout._put("project_rollback", "deslop", {p.name: {"ts": now - 3600, "why": "x"}})   # moves no work off the TT models
    d.tt_share_watch()
    (task,) = p.db.q("SELECT id FROM tasks WHERE labels LIKE '%tt_share_drop%'")
    p.db.update_task(task["id"], status="done")
    p.db.set_kv(glmshare.DROP_KV, {**p.db.kv(glmshare.DROP_KV), "told": now - 86400})
    d._tt_share_checked = 0
    d.tt_share_watch()
    assert len(p.db.q("SELECT id FROM tasks WHERE labels LIKE '%tt_share_drop%'")) == 1, "one per drop"
    assert len(p.db.q("SELECT id FROM events WHERE kind='tt_share_drop'")) == 2
    _gs_hours(p, now - 3600, 8, 0)                              # the last day is back above half the baseline
    d._tt_share_checked = 0
    assert not d.tt_share_watch()["drop"]
    assert p.db.kv(glmshare.DROP_KV) is None


def _drop_project(env):
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    now = time.time()
    _gs_hours(p, now - 4 * 86400, 15, 15)
    _gs_hours(p, now - 12 * 3600, 1, 9)
    return p, d


def _drop_event(p):
    d_text = p.db.q("SELECT text FROM events WHERE kind='tt_share_drop'")
    return d_text[-1]["text"], p.db.q("SELECT id FROM tasks WHERE labels LIKE '%tt_share_drop:%'")


def test_a_narrowed_scope_explains_a_share_drop_and_queues_no_restore_task(env):
    from ttp import rollout
    p, d = _drop_project(env)
    rollout.arm("glm_work", "widen later", project=p.name, scope_to="single_defect")
    assert d.tt_share_watch()["drop"]
    text, tasks = _drop_event(p)
    assert "Narrowed here: glm_work scope single_defect" in text and not tasks


def test_an_open_rearm_task_is_named_and_no_restore_task_is_queued(env):
    p, d = _drop_project(env)
    rearm = p.db.add_task("Re-arm", "x", kind="work", labels=[f"rearm:glm_work:{p.name}"])
    other = p.db.add_task("Other project", "x", kind="work", labels=["rearm:glm_work:elsewhere"])
    done = p.db.add_task("Old", "x", kind="work", labels=[f"rearm:glm_code:{p.name}"])
    p.db.update_task(done, status="done")
    assert d.tt_share_watch()["drop"]
    text, tasks = _drop_event(p)
    assert f"Open re-arm or restore tasks: #{rearm}." in text and f"#{other}" not in text, text
    assert not tasks


def test_a_plain_rearm_keeps_an_old_narrowing_from_explaining_a_drop_and_an_open_restore_task_is_not_doubled(env):
    import json
    from ttp import glmshare, rollout
    p, d = _drop_project(env)
    rollout.arm("glm_work", "old", project=p.name, scope_to="single_defect")
    path = rollout._home() / rollout.LEDGER
    old = [json.loads(x) for x in path.read_text().splitlines()]
    path.write_text("".join(json.dumps({**r, "ts": time.time() - 30 * 86400}) + "\n" for r in old))
    rollout.stop_project("glm_work", p.name, "worse")
    rollout.arm("glm_work", "fixed", project=p.name)              # no --scope: the old narrowing stays set
    assert rollout.scope("glm_work", p.name) == "single_defect" and rollout.armed_at(p.name, "glm_work") > time.time() - 60
    assert d.tt_share_watch()["drop"]
    text, (task,) = _drop_event(p)
    assert "Narrowed" not in text and f"#{task['id']}" in text
    p.db.set_kv(glmshare.DROP_KV, None)                           # the share recovered and fell again: a new drop
    d._tt_share_checked = 0
    assert d.tt_share_watch()["drop"]
    text, tasks = _drop_event(p)
    assert len(tasks) == 1 and f"Open re-arm or restore tasks: #{task['id']}." in text


def test_a_narrowing_made_through_an_alternate_key_explains_a_share_drop(env):
    from ttp import rollout
    p, d = _drop_project(env)
    rollout.arm("glm_work", "alt", project=f"{p.name}:some-model", scope_to="single_defect")
    assert d.tt_share_watch()["drop"]
    text, tasks = _drop_event(p)
    assert "Narrowed here: glm_work scope single_defect" in text and not tasks


def _gs_core_bounced(p, tid, start, models=("claude-sonnet-5-5", "claude-opus-5-5")):
    """A GLM-arm task whose GLM-routed runs a core model served (a pace or capacity fallback), each handing back."""
    from ttp import route
    for i, m in enumerate(models):
        _gs_run(p, tid, start + 3600 * i, 1, provider="claude", model=m,
                note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})


def test_the_glm_work_judge_counts_no_bounce_a_core_model_s_run_made_and_still_counts_glm_s_own(env):
    """A bounce counts against the GLM arm only on a run GLM served: GLM-arm tasks whose bounced runs Sonnet or Opus
    served are left out like a capacity fallback, so the judge does not roll GLM back for them, and the minimum task
    count stays on GLM-served tasks. A GLM run's own bounce still counts."""
    from ttp import glmshare, route
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    t0, glm = _gs_waved(p, now)
    core = []
    for i in range(4):
        tid = _gs_task(p)
        p.db.set_kv(f"glm_work_arm:{tid}", {"arm": "glm", "why": "x", "ts": t0 + 3600 * (i + 10)})
        _gs_core_bounced(p, tid, t0 + 3600 * (i + 10))
        _gs_review(p, tid, "done")
        core.append(tid)
    v = glmshare.judge(p, _GS_CFG, now)
    assert v["state"] == "ok" and _gs_verdict(v, "bounce rate") != "worse", v
    assert "bounce rate GLM 0 vs" in v["why"], v["why"]
    p.db.x("DELETE FROM kv WHERE key=?", (f"glm_work_arm:{glm[0]}",))   # 3 GLM-served tasks: too few to judge
    v = glmshare.judge(p, _GS_CFG, now)
    assert (v["state"], v["n"]) == ("wait", 3), v
    q = glmshare.quality(p.db, _GS_CFG, core, p.db.tasks_by_ids(core), glmshare._worker_runs(p.db, core),
                         {}, {}, set(), 1.0, now)
    assert (q["tasks"], q["bounces"]) == (0, 0), q
    mixed = core[0]   # GLM's own run bounced first: that bounce is GLM's
    _gs_run(p, mixed, t0, 1, note={route.KEY: {"to": route.TO, "fallback": route.BOUNCE}})
    q = glmshare.quality(p.db, _GS_CFG, [mixed], p.db.tasks_by_ids([mixed]), glmshare._worker_runs(p.db, [mixed]),
                         {}, {}, set(), 1.0, now)
    assert (q["tasks"], q["bounces"]) == (1, 1), q


def test_the_glm_code_judge_counts_no_bounce_a_core_model_s_run_made(env):
    from ttp import codearm, glmshare
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    for _ in range(4):
        _gs_code_arm(p, t0 - 3 * 86400, 1, arm="sonnet")
        _gs_code_arm(p, t0 + 3600, 1, arm="glm")
    for i in range(4):
        tid = _gs_task(p)
        p.db.set_kv(f"{codearm.ARM_KV}{tid}", {"arm": "glm", "why": "coin", "ts": t0 + 3600 * (i + 10)})
        _gs_core_bounced(p, tid, t0 + 3600 * (i + 10))
        _gs_review(p, tid, "done")
    v = glmshare.judge_code(p, _GS_CFG, now)
    assert v["state"] == "ok" and _gs_verdict(v, "bounce rate") != "worse", v


def test_the_alternate_judge_counts_no_publish_hand_back_nor_a_core_model_s_bounce(env, monkeypatch):
    """The quota alternate's publish tasks (the coordinator's publish, open-PR and land wordings) hand back because
    the guard keeps publishing for Opus: routing misses, never the alternate's bounces; nor is a bounce a core model
    made on its task."""
    from ttp import glmshare, modelquota, project, route
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "gs-alt-publish-home")
    p, now = make(env), 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    for _ in range(4):
        _gs_decided(p, t0 - 3 * 86400, 1, provider="claude")
    alt = {"from": _GS_GLM, "to": "alt-a", "n": 1, "why": "empty", "until": now}
    titles = ("mechanical: publish #41's branch to its PR", "publish: org/repo PR 7 fix commit abc1234 as a fast-forward",
              "integrate: publish #42's reviewed fix and land it", "open the one draft PR for ttp/t43-x",
              "Push it: `ttp push --own --detach`", "batch-land prepare for the reviewed tasks",
              "mechanical: publish t44 head def5678 as a fast-forward of feat-x",
              "rebase PR 9's parser change onto main as a draft PR")
    tids = []
    for i, title in enumerate(titles):
        tid = p.db.add_task(title, "Do it.", kind="code", tier="standard", origin="coordinator", priority=3)
        p.db.x("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        _gs_run(p, tid, t0 + 3600 * (i + 1), 1, model="alt-a",
                note={route.KEY: {"to": "chat", "model": "alt-a", "fallback": route.BOUNCE, modelquota.KEY: alt}})
        _gs_run(p, tid, t0 + 3600 * (i + 1) + 1800, 1, provider="claude", model="claude-opus-5-5")
        tids.append(tid)
    for i in range(5):   # work the alternate wrote and passed; a Sonnet run then bounced the last one
        tid = _gs_task(p)
        _gs_run(p, tid, t0 + 3600 * (i + 10), 1, model="alt-a", note={route.KEY: {"to": "chat", "model": "alt-a",
                                                                                  modelquota.KEY: alt}})
        _gs_review(p, tid, "done")
        tids.append(tid)
    _gs_core_bounced(p, tids[-1], t0 + 3600 * 15, ("claude-sonnet-5-5",))
    v = glmshare.judge_quota(p, _GS_CFG, now)
    assert (v["model"], v["state"], v["n"]) == ("alt-a", "ok", 4) and "bounce rate alternate alt-a 0 vs" in v["why"], v
    tasks, runs = p.db.tasks_by_ids(tids), glmshare._worker_runs(p.db, tids)
    q = glmshare.quality(p.db, _GS_CFG, tids, tasks, runs, {}, {}, set(), 1.0, now,
                         mine=lambda r: r["model"] == "alt-a", own_work=True)
    assert q["bounces"] == 0, q
