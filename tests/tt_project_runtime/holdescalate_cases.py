# Hold escalation tests (holdescalate.run, selfblock.raise_due) of tests/test_tt_project_runtime.py, which runs
# this file in its own namespace (see _include_cases there): helpers, fixtures and imports come from that file
# (_bl_task is blockledger_cases.py's). Add new hold-escalation tests here.
from __future__ import annotations


def _he_events(p):
    return p.db.q("SELECT * FROM events WHERE kind='hold_escalate' ORDER BY id")


def _he_hold(p, now, minutes, reason, priority=1, title="ordered work"):
    return _bl_task(p, title, "blocked", now, priority=priority, blocked_ago=minutes * 60, reason=reason)


def test_hold_escalate_never_clears_a_safety_hold(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    held = {_he_hold(p, now, 40, r, title=r): r for r in (
        "held by R-ab12 until later", "needs your credentials to continue", "a charter Restriction forbids it",
        "waits on resource:dev-box", "paused by the user until they say so")}
    for step in (0, 600, 3600):
        he.run(p.db, {}, now + step)
    assert {p.db.task(t)["status"] for t in held} == {"blocked"}
    texts = [e["text"] for e in _he_events(p)]
    assert len(texts) == 3 and all("(safety: " in t and "proceeds" not in t for t in texts)
    assert not any("resource" in t or "paused" in t for t in texts)   # a lock or a user pause shows, no wake


def test_hold_escalate_raises_a_convenience_hold_at_five_minutes_and_clears_it_at_ten(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    t = _he_hold(p, now, 6, "waiting for the shipping window to open")
    assert [d["did"] for d in he.run(p.db, {}, now)] == ["escalated"]
    ev = _he_events(p)
    assert len(ev) == 1 and "held 6 min" in ev[0]["text"] and "proceeds at" in ev[0]["text"] and "unless you cite a safety gate" in ev[0]["text"]
    assert he.run(p.db, {}, now + 60) == [] and p.db.task(t)["status"] == "blocked"
    assert [d["did"] for d in he.run(p.db, {}, now + 301)] == ["proceeded"]
    task = p.db.task(t)
    assert task["status"] == "queued" and not task["blocked_reason"]
    assert "auto-proceeded past for the shipping window to open after 11 min (holdescalate)" in task["spec"]
    assert p.db.kv(f"holdescalate:proceeded:{t}")["minutes"] == 11
    from ttp import blockledger as bl
    assert any(r["rule"] == "auto-proceed" and r["task"] == t for r in bl.rows(p.db, now - 86400, now + 400))
    assert he.run(p.db, {}, now + 900) == [] and len(_he_events(p)) == 1   # one escalation per hold episode


def test_hold_escalate_releases_a_held_self_fix_only_on_a_fresh_failing_check_and_cancels_one_that_healed(env):
    from ttp import heal, holdescalate as he
    p = make(env)
    now = time.time()
    tid = {n: _he_hold(p, now, 6, "held at dispatch: duplicates #1 (same fix)", title=f"Self-fix: heal check {n} failing")
           for n in ("svc-a", "svc-b", "svc-c")}
    for n, t in tid.items():
        p.db.update_task(t, labels=[heal.LABEL + n])
        heal._save(p.db, n, {"status": "unhealthy", "last_check": now - 3600, "task": t})
    assert {d["did"] for d in he.run(p.db, {}, now)} == {"escalated"}
    assert he.run(p.db, {}, now + 301) == []   # no check result since the hold began: no release yet
    assert {p.db.task(t)["status"] for t in tid.values()} == {"blocked"}
    other = _he_hold(p, now, 6, "waiting for the shipping window to open", title="Self-fix: heal check svc-d failing")
    p.db.update_task(other, labels=[heal.LABEL + "svc-d"])   # not a dispatch hold: its check's result is not read
    heal._save(p.db, "svc-a", {"status": "unhealthy", "last_check": now + 302, "task": tid["svc-a"]})
    heal._save(p.db, "svc-b", {"status": "healthy", "last_check": now + 302})
    assert sorted(d["did"] for d in he.run(p.db, {}, now + 303)) == ["escalated", "healed", "proceeded"]
    assert p.db.task(tid["svc-a"])["status"] == "queued"
    b = p.db.task(tid["svc-b"])
    assert b["status"] == "cancelled" and "healed by itself" in b["blocked_reason"]
    # a check that stopped running holds its fix an hour at most
    assert [d["did"] for d in he.run(p.db, {}, now + he.HEAL_WAIT_S)] == ["proceeded"] * 2
    assert p.db.task(tid["svc-c"])["status"] == "queued" and p.db.task(other)["status"] == "queued"


def test_hold_escalate_clears_a_deferral_and_stops_on_a_safety_cite(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    d = p.db.add_task("deferred order")
    p.db.x("UPDATE tasks SET priority=1, labels=? WHERE id=?",
           (json.dumps([f"start_after:{now + 86400}", "start_why:nightly window", f"deferred_since:{now - 600}"]), d))
    held = _he_hold(p, now, 8, "waiting for the shipping window to open", title="held")
    he.run(p.db, {}, now)
    p.db.update_task(held, blocked_reason="held by R-ab12 until later")   # a safety cite added after the escalation
    he.run(p.db, {}, now + 400)
    assert p.db.task(held)["status"] == "blocked"
    task = p.db.task(d)
    assert task["status"] == "queued" and json.loads(task["labels"]) == []
    assert any(e["status"] == "queued" and f"#{d} " in e["text"] for e in _he_events(p))


def test_hold_escalate_leaves_routine_work_open_dependencies_asks_and_review_alone(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    routine = _he_hold(p, now, 90, "waiting for the shipping window to open", priority=3, title="routine")
    root = p.db.add_task("root")
    dep = _he_hold(p, now, 90, "waiting for the shipping window to open", title="dependent")
    p.db.update_task(dep, depends_on=[root])
    ask = _he_hold(p, now, 90, "ask:12", title="asked")
    rev = _bl_task(p, "in review", "review", now, priority=1, blocked_ago=5400, kind="task_review", reason="review")
    assert he.run(p.db, {}, now) == [] and he.run(p.db, {}, now + 900) == []
    assert [p.db.task(i)["status"] for i in (routine, dep, ask, rev)] == ["blocked", "blocked", "blocked", "review"]


def test_hold_escalate_config_turns_it_off_or_stops_at_the_event(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    t = _he_hold(p, now, 30, "waiting for the shipping window to open")
    assert he.run(p.db, {"hold_escalate_min": 0}, now) == [] and not _he_events(p)
    assert [d["did"] for d in he.run(p.db, {"hold_proceed_min": 0}, now)] == ["escalated"]
    assert "proceeds at" not in _he_events(p)[0]["text"]
    assert he.run(p.db, {"hold_proceed_min": 0}, now + 3600) == [] and p.db.task(t)["status"] == "blocked"


def test_hold_escalate_runs_from_the_selfblock_scan_and_is_a_stuck_event(env):
    from ttp import coordinator, selfblock
    p = make(env)
    now = time.time()
    _he_hold(p, now, 30, "waiting for the shipping window to open")
    selfblock.raise_due(p.db, now)
    assert len(_he_events(p)) == 1 and coordinator.EFFORT_EVENT_TRIGGERS["hold_escalate"] == "stuck"


def test_hold_escalate_proceeds_once_per_run_and_leaves_a_running_or_capped_task(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    t = _he_hold(p, now, 6, "task budget reached, split the change")
    he.run(p.db, {}, now)
    assert [d["did"] for d in he.run(p.db, {}, now + 301)] == ["proceeded"]
    p.db.x("UPDATE tasks SET status='blocked', blocked_reason='task budget reached, split the change' WHERE id=?", (t,))
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now + 400, "t", "task_blocked", f"#{t} ordered work is blocked: task budget reached", None, "handled", t))
    for step in (800, 1200, 2400):   # the budget gate put it back and no run started: no second proceed, no loop
        assert he.run(p.db, {}, now + step) == []
    assert p.db.task(t)["status"] == "blocked" and len(_he_events(p)) == 1
    capped = _he_hold(p, now, 6, "waiting for the shipping window to open", title="capped")
    p.db.x("UPDATE tasks SET status='failed', attempts=3, max_attempts=3 WHERE id=?", (capped,))
    running = _he_hold(p, now, 6, "waiting for the shipping window to open", title="running")
    p.db.x("UPDATE tasks SET status='running' WHERE id=?", (running,))
    assert he._proceed(p.db, p.db.task(capped), {"kind": "blocked"}, "r", 9, now) is False
    assert he._proceed(p.db, p.db.task(running), {"kind": "blocked"}, "r", 9, now) is False
    assert p.db.task(capped)["status"] == "failed" and p.db.task(running)["status"] == "running"
    assert "auto-proceeded" not in (p.db.task(running)["spec"] or "") and p.db.kv(f"holdescalate:proceeded:{running}") is None


def test_hold_escalate_defaults_are_the_project_config_defaults(monkeypatch):
    import importlib
    from ttp import holdescalate, project
    monkeypatch.setitem(project.DEFAULT_CONFIG["coordinator"], "hold_escalate_min", 9)
    monkeypatch.setitem(project.DEFAULT_CONFIG["coordinator"], "hold_proceed_min", 7)
    try:
        assert importlib.reload(holdescalate).DEFAULTS == {"hold_escalate_min": 9, "hold_proceed_min": 7}
    finally:
        monkeypatch.undo()
        importlib.reload(holdescalate)
    assert holdescalate.DEFAULTS == {k: project.DEFAULT_CONFIG["coordinator"][k] for k in holdescalate.DEFAULTS}


def test_hold_escalate_treats_a_start_when_probe_as_an_outside_wait(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    d = p.db.add_task("rebase after the merge")
    labels = [f"start_when:test -e {p.base}/merged", "start_why:rebases only after the other PR has merged into main",
              f"deferred_since:{now - 3600}"]
    p.db.x("UPDATE tasks SET priority=1, labels=? WHERE id=?", (json.dumps(labels), d))
    out = [he.run(p.db, {}, now + step) for step in (0, 600, 3600)]
    assert out[0] == [{"task": d, "rule": out[0][0]["rule"], "minutes": 60, "safety": he.OUTSIDE, "did": "shown"}]
    assert out[1] == out[2] == [] and not _he_events(p)
    assert p.db.task(d)["status"] == "queued" and json.loads(p.db.task(d)["labels"]) == labels


def test_hold_escalate_raises_one_hold_once_though_it_is_recorded_again(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    cfg = {"hold_proceed_min": 0}
    t = _he_hold(p, now, 6, "waiting for the shipping window to open")
    assert [d["did"] for d in he.run(p.db, cfg, now)] == ["escalated"]
    p.db.x("UPDATE tasks SET status='waiting' WHERE id=?", (t,))   # re-recorded: a new segment, so a later hold start
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now + 30, "t", "task_waiting", f"#{t} ordered work is waiting: waiting for the shipping window to open",
            None, "handled", t))
    assert he.run(p.db, cfg, now + 400) == [] and len(_he_events(p)) == 1
    p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?,?,?,?,?)", (t, "worker", now + 500, now + 520, "done"))
    p.db.x("UPDATE tasks SET status='blocked' WHERE id=?", (t,))
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now + 900, "t", "task_blocked", f"#{t} ordered work is blocked: waiting for the shipping window to open",
            None, "handled", t))
    assert [d["did"] for d in he.run(p.db, cfg, now + 1300)] == ["escalated"]   # a run came between: a new hold


def test_a_start_after_deferral_on_outside_data_is_never_proceeded(env):
    """A start_after deferral whose why names an outside fact (data that must accumulate, a cited
    user message) is an outside wait, like a start_when probe: shown, never auto-proceeded. The
    task_update deferral check keeps the same gate through the same classifier."""
    from ttp import convgate, holdescalate as he
    from ttp.coordinator import deferral_update
    p = make(env)
    now = time.time()
    why = ("needs data that must accumulate: the after-figure is the full 24 h window, "
           "like-for-like with the 24 h before-figure (user msg #1)")
    t = p.db.add_task("compare the before and after figures")
    p.db.x("UPDATE tasks SET priority=1 WHERE id=?", (t,))
    upd, after, when, note = deferral_update(p.db, p.db.task(t), {"start_after": "23h", "why": why}, p)
    assert after and any(str(lb).startswith("start_after:") for lb in upd["labels"])   # the check keeps the gate
    p.db.update_task(t, **upd)
    assert any(str(lb).startswith(f"start_why:{why}") for lb in json.loads(p.db.task(t)["labels"])), upd["labels"]
    assert convgate.safety_class(why, None) is not None      # one classifier serves both callers
    assert convgate.safety_class("needs data that must accumulate first") == "data that must accumulate"
    assert he._hold(p.db, p.db.task(t), now)["cls"] == convgate.safety_class(why, None)
    out = [he.run(p.db, {}, now + step) for step in (3600, 3900, 7200)]
    assert [r["did"] for rows in out for r in rows] == ["shown"] and out[0][0]["safety"] == he.OUTSIDE
    task = p.db.task(t)
    assert task["status"] == "queued" and "auto-proceeded" not in (task["spec"] or "")
    assert any(str(lb).startswith("start_after:") for lb in json.loads(task["labels"]))
    assert not _he_events(p)


def test_a_start_after_deferral_with_no_outside_reason_still_proceeds(env):
    """A start_after deferral whose why names no outside fact stays a convenience hold: it
    escalates and proceeds after hold_proceed_min, as before."""
    from ttp import convgate, holdescalate as he
    p = make(env)
    now = time.time()
    t = p.db.add_task("tidy the notes")
    p.db.x("UPDATE tasks SET priority=1, labels=? WHERE id=?",
           (json.dumps([f"start_after:{now + 8 * 3600:.0f}", "start_why:later",
                        f"deferred_since:{now - 600}"]), t))
    assert convgate.safety_class("later", None) is None
    assert he._hold(p.db, p.db.task(t), now).get("cls") is None
    assert [d["did"] for d in he.run(p.db, {}, now)] == ["escalated"]
    assert [d["did"] for d in he.run(p.db, {}, now + 301)] == ["proceeded"]
    task = p.db.task(t)
    assert "auto-proceeded" in (task["spec"] or "") and json.loads(task["labels"]) == []


def test_a_start_after_deferral_the_check_kept_is_never_proceeded_without_a_stored_why(env):
    """The deferral check records the class it kept (`start_safety`); a start_after held that way
    stays an outside wait for hold-escalate though no why was stored (an older deferral, or a why
    cut at START_WHY_CHARS before its cite)."""
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    t = p.db.add_task("compare the before and after figures")
    p.db.x("UPDATE tasks SET priority=1, labels=? WHERE id=?",
           (json.dumps([f"start_after:{now + 8 * 3600:.0f}", "start_safety:the user's word",
                        f"deferred_since:{now - 3600}"]), t))
    assert [d["did"] for d in he.run(p.db, {}, now) + he.run(p.db, {}, now + 600)] == ["shown"]
    assert p.db.task(t)["status"] == "queued" and "auto-proceeded" not in (p.db.task(t)["spec"] or "")


def test_a_why_alone_on_a_start_after_deferral_runs_the_deferral_check(env):
    """A task_update that adds only a `why` to a start_after deferral stores it (the fix
    hold-escalate asks for), and the same classifier then classes the hold; a why that names no
    outside fact is stored too and stays a convenience."""
    from ttp import coordinator as coord, holdescalate as he
    p = make(env)
    now = time.time()
    t = p.db.add_task("compare the before and after figures")
    p.db.x("UPDATE tasks SET priority=3, labels=? WHERE id=?",
           (json.dumps([f"start_after:{now + 8 * 3600:.0f}", f"deferred_since:{now - 600}"]), t))
    coord.apply(p, [{"type": "task_update", "id": t, "why": "later"}])
    assert "start_why:later" in json.loads(p.db.task(t)["labels"])
    assert he._hold(p.db, p.db.task(t), now)["cls"] is None
    coord.apply(p, [{"type": "task_update", "id": t, "why": "needs data that must accumulate first"}])
    assert he._hold(p.db, p.db.task(t), now)["cls"] == "data that must accumulate"


def test_a_why_on_a_started_task_with_an_old_start_after_label_is_not_refused(env):
    """A why sent with a spec change to a running task that once had a start_after still applies."""
    from ttp import coordinator as coord
    p = make(env)
    t = p.db.add_task("steer me")
    p.db.x("UPDATE tasks SET status='running', labels=? WHERE id=?",
           (json.dumps([f"start_after:{time.time() - 3600:.0f}"]), t))
    coord.apply(p, [{"type": "task_update", "id": t, "why": "steer it", "spec": "more"}])
    assert "more" in p.db.task(t)["spec"]


def _he_ran(p, tid, ended, n=1):
    for _ in range(n):
        p.db.x("INSERT INTO runs(task,role,provider,status,started,ended,cost_usd) VALUES(?,?,?,?,?,?,?)",
               (tid, "worker", "claude", "error", ended - 60, ended, 0.5))


def test_hold_escalate_leaves_a_task_its_run_cap_would_refuse_to_the_run_cap_event(env):
    from ttp import blockledger as bl, holdescalate as he
    p = make(env)
    now = time.time()
    t = _he_hold(p, now, 6, "waiting for the shipping window to open")
    _he_ran(p, t, now - 7200, n=4)   # chains.max_task_runs 4: dispatch would block it again at once
    for step in (0, 301, 900):
        assert he.run(p.db, {}, now + step) == []
    assert p.db.task(t)["status"] == "blocked" and _he_events(p) == []
    assert not any(r["rule"] == "auto-proceed" for r in bl.rows(p.db, now - 86400, now + 1000))
    p.set_config("chains.max_task_runs", 0)
    p.set_config("chains.max_idle_runs", 0)   # no cap: the hold escalates as before
    assert [d["did"] for d in he.run(p.db, {}, now + 960)] == ["escalated"]


def test_hold_escalate_counts_the_held_age_from_the_tasks_last_run(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    t = _bl_task(p, "ordered work", "waiting", now, priority=1, blocked_ago=600 * 60, kind="task_waiting",
                 reason="waiting for the shipping window to open")
    _he_ran(p, t, now - 8 * 60)   # woken and run since its first wait: the hold it is in began when that run ended
    assert [d["minutes"] for d in he.run(p.db, {}, now)] == [8]
    assert "held 8 min" in _he_events(p)[0]["text"]


def test_hold_escalate_leaves_a_task_whose_hand_off_waits_on_its_own_live_detached_job(env):
    """A task handed off blocked on its own live detached job is working, not held: no escalation until that job
    ends. A hold on anything else still escalates, even while a job of its own runs."""
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    own = _he_hold(p, now, 6, "waiting for the soak to finish", title="soak")
    other = _he_hold(p, now, 6, "waiting for the shipping window to open")
    child, rc = _cc_detached_job(p, own)
    child2, _ = _cc_detached_job(p, other)
    p.db.x("UPDATE runs SET started=?", (now - 600,))   # the runs that handed off blocked
    p.db.update_task(own, result=json.dumps({"status": "blocked", "next_step": f"ttp detach --check {rc.parent}/soak"}))
    try:
        assert [d["task"] for d in he.run(p.db, {}, now)] == [other]
    finally:
        for c in (child, child2):
            c.kill()
            c.wait()
    assert [d["task"] for d in he.run(p.db, {}, now + 1) if d["did"] == "escalated"] == [own]


def test_hold_escalate_leaves_a_task_whose_hand_off_waits_on_its_own_remote_detached_job(env):
    """A wait on the task's own `ttp detach --remote` job, whose host answered the last probe, is work in
    progress too: no escalation until its host stops answering."""
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    tid = _he_hold(p, now, 6, "waiting for the soak to finish", title="soak")
    d = p.runs / f"job-{tid}"
    d.mkdir(parents=True)
    p.db.x("INSERT INTO runs(task, role, started, status, dir) VALUES(?,?,?,?,?)", (tid, "worker", now - 600, "done", str(d)))
    meta = d / "soak.remote.json"
    meta.write_text(json.dumps({"host": "box-a", "path": "/x/soak", "probe": {"state": "running"}}))
    p.db.update_task(tid, result=json.dumps({"status": "blocked", "retry_when":
                                             f"ttp detach --check --host box-a --mirror {d} /x/soak"}))
    assert he.run(p.db, {}, now) == []
    meta.write_text(json.dumps({"host": "box-a", "path": "/x/soak", "probe": {"state": "unreachable"}}))
    assert [x["task"] for x in he.run(p.db, {}, now + 1) if x["did"] == "escalated"] == [tid]


def test_hold_escalate_a_wait_on_an_own_job_with_a_failed_step_or_an_old_remote_run(env, monkeypatch):
    """A live own job with a failed step is no longer work in progress (as queuewait's _live_own_job reads it): the
    hold escalates. A remote job counts over every run of the task, as onhost.live_jobs reads them, however old."""
    from ttp import detach, jobstop
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    own = _he_hold(p, now, 6, "waiting for the soak to finish", title="soak")
    child, rc = _cc_detached_job(p, own)
    p.db.x("UPDATE runs SET started=?", (now - 600,))
    p.db.update_task(own, result=json.dumps({"status": "blocked", "next_step": f"ttp detach --check {rc.parent}/soak"}))
    monkeypatch.setattr(detach, "step_failures", lambda rc: [{"reason": "row failed"}])
    try:
        assert [d["task"] for d in he.run(p.db, {}, now) if d["did"] == "escalated"] == [own]
    finally:
        child.kill()
        child.wait()
    old = _he_hold(p, now, 6, "waiting for the soak to finish", title="old soak")
    d = p.runs / f"job-{old}"
    d.mkdir(parents=True)
    p.db.x("INSERT INTO runs(task, role, started, status, dir) VALUES(?,?,?,?,?)",
           (old, "worker", now - (jobstop.SWEEP_DAYS + 6) * 86400, "done", str(d)))
    (d / "soak.remote.json").write_text(json.dumps({"host": "box-a", "path": "/x/soak", "probe": {"state": "running"}}))
    t = p.db.task(old)
    assert jobstop.task_job_count(p, old, now) == 1
    assert jobstop.waits_on_live_job(p, {**dict(t), "result": json.dumps(
        {"status": "blocked", "retry_when": f"ttp detach --check --host box-a --mirror {d} /x/soak"})}, now)


def test_a_blocked_hand_off_with_a_retry_when_probe_is_an_anchored_hold_the_sweep_requeues_when_it_passes(env):
    """A worker's blocked hand-off with a retry_when probe records it as the task's `when` anchor (so it is no
    hold with no anchor, and the model-free hold sweep requeues it once the probe passes); one with no probe or
    `now` stays unanchored, a start_when hold keeps its own deferral."""
    from ttp import anchors
    from ttp.daemon import Daemon
    p = make(env)
    a, b, c = (p.db.add_task(n) for n in ("probe", "none", "start when"))
    p.db.update_task(a, status="blocked", result=json.dumps({"status": "blocked", "retry_when": " test -e /x/ok || exit 1 "}))
    p.db.update_task(b, status="blocked", result=json.dumps({"status": "blocked", "retry_when": "now"}))
    p.db.update_task(c, status="blocked", labels=["start_when:test -e /y/ok || exit 1"],
                     result=json.dumps({"status": "blocked", "retry_when": "true"}))
    assert anchors.retry_anchor(p.db.task(b)) is None and anchors.retry_anchor(p.db.task(c)) is None
    spent = p.db.add_task("spent")   # a daemon block over an older, woken hand-off: its probe is spent, not an anchor
    p.db.update_task(spent, status="blocked", result=json.dumps({"status": "waiting", "woke": "x", "retry_when": "true"}))
    assert anchors.retry_anchor(p.db.task(spent)) is None
    Daemon(p.base).sweep_holds()
    assert anchors.anchor(p.db.task(a)) == ("when", "test -e /x/ok || exit 1")
    assert anchors.anchor(p.db.task(b)) is None and anchors.anchor(p.db.task(c)) is None
    assert anchors.retry_anchor(p.db.task(a)) is None, "already anchored"
    assert [r["task"] for r in anchors.stale(p.db, {"coordinator": {"hold_max_h": 0.0001}}, time.time() + 7200,
                                              anchors.track(p.db, time.time()))] == [b, spent]


def test_hold_escalate_leaves_a_blocked_task_on_its_own_retry_when_probe_alone(env):
    """A blocked hand-off whose retry_when probe has not passed yet (exit 1), anchored or not, is waiting on
    that probe: it is neither escalated nor requeued. One with no probe and no cited rule still escalates."""
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    anchored = _he_hold(p, now, 40, "waiting for the shipping window to open", title="anchored")
    p.db.update_task(anchored, labels=["waits:when:test -e /x/ok || exit 1"])
    unanchored = _he_hold(p, now, 40, "waiting for the shipping window to open", title="unanchored")
    p.db.update_task(unanchored, result=json.dumps({"status": "blocked", "retry_when": "test -e /y/ok || exit 1"}))
    bare = _he_hold(p, now, 40, "waiting for the shipping window to open", title="bare")
    for step in (0, 301, 900):
        done = he.run(p.db, {}, now + step)
        assert {d["task"] for d in done} <= {bare}, done
    assert {p.db.task(t)["status"] for t in (anchored, unanchored)} == {"blocked"}
    assert [e["task"] for e in _he_events(p)] == [bare]
    assert p.db.task(bare)["status"] == "queued"


def _he_on(p, now, resource, minutes=40, reason="waiting for the shipping window to open"):
    t = _he_hold(p, now, minutes, reason)
    p.db.update_task(t, labels=[f"resource:{resource}"])
    return t


def test_hold_escalate_stays_quiet_while_the_holds_machine_has_a_known_outage(env):
    from ttp import holdescalate as he, machine_ledger as ml, machines as mm
    p = make(env)
    mm.add("box-a", tags="device")
    now = time.time()
    t = _he_on(p, now, "box-a")
    ml.set_outage("box-a", "tray swap", "ops", "1d", now=now)
    for step in (0, 600, 3600):
        assert he.run(p.db, {}, now + step) == []
    assert _he_events(p) == [] and p.db.task(t)["status"] == "blocked"
    assert "#%d (known outage on box-a)" % t in he.quiet_line(p.db, now + 3600)
    ml.clear_outage("box-a", "ops", now=now + 7200)
    he.run(p.db, {}, now + 7300)
    assert len(_he_events(p)) == 1, "the outage ended: the hold escalates as before"


def test_hold_escalate_stays_quiet_under_a_user_pause_only(env):
    from ttp import coordinator as coord, holdescalate as he
    p = make(env)
    now = time.time()
    coord.pause_resource(p, "board-u", True, reason="hold for the user", by="user")
    coord.pause_resource(p, "board-c", True, reason="repair", by="coordinator", end={"end_when": "test -e out/fixed"})
    quiet = _he_on(p, now, "board-u")
    loud = _he_on(p, now, "board-c")
    he.run(p.db, {}, now)
    text = " ".join(e["text"] for e in _he_events(p))
    assert f"#{loud}" in text and f"#{quiet} " not in text, text
    assert f"#{quiet} (user pause on board-u)" in he.quiet_line(p.db, now)


def test_hold_escalate_settles_a_wait_on_its_own_probe_and_live_jobs_after_showing_it_once(env):
    """A waiting task on its own retry_when probe that runs fine (exit 1) while its detached job runs is shown
    once as an own-wait (no proceed), then settled with no event, also across a tick that skips it (a silent
    blocked-probe hold keeps its mark); once the probe or the job stops being fine the next showing is a fresh one, with no event for a hold already raised."""
    from ttp import holdescalate as he
    from ttp import progress
    p = make(env)
    now = time.time()
    probe = "test -e /y/ok || exit 1"
    tid = _he_hold(p, now, 40, "waiting for the soak to finish", title="soak")
    p.db.update_task(tid, result=json.dumps({"status": "waiting", "retry_when": probe}))
    p.db.x("UPDATE tasks SET status='waiting', updated=? WHERE id=?", (now - 2400, tid))
    child, rc = _cc_detached_job(p, tid)
    p.db.x("UPDATE runs SET started=?", (now - 600,))
    try:
        progress.note_probe(p.db, tid, probe, 1, "not yet", now - 10)
        first = he.run(p.db, {}, now)
        assert [(d["task"], d["did"]) for d in first] == [(tid, "shown")] and [e["task"] for e in _he_events(p)] == [tid]
        assert "own detached jobs" in _he_events(p)[0]["text"]
        assert he.run(p.db, {}, now + 60) == [] and len(_he_events(p)) == 1
        assert p.db.task(tid)["status"] == "waiting"
        p.db.update_task(tid, result=json.dumps({"status": "blocked", "retry_when": probe}))
        p.db.x("UPDATE tasks SET status='blocked' WHERE id=?", (tid,))   # blocked on its probe: silent, its mark stays
        assert he.run(p.db, {}, now + 90) == [] and len(_he_events(p)) == 1
        p.db.x("UPDATE tasks SET status='waiting', updated=? WHERE id=?", (now - 2400, tid))
        assert he.run(p.db, {}, now + 100) == [] and len(_he_events(p)) == 1
        progress.note_probe(p.db, tid, probe, 255, "ssh: unreachable", now + 100)   # the probe broke: no longer settled
        assert [d for d in he.run(p.db, {}, now + 120) if d["did"] == "shown"] == []
        progress.note_probe(p.db, tid, probe, 1, "not yet", now + 200)
        again = he.run(p.db, {}, now + 220)
        assert [(d["task"], d["did"]) for d in again] == [(tid, "shown")] and len(_he_events(p)) == 2   # the broken probe raised one; the hold it raised adds none
    finally:
        child.kill()
        child.wait()


def test_hold_escalate_shows_an_own_wait_its_run_cap_would_refuse_with_no_event(env):
    """An own-wait whose run cap dispatch would refuse at once is left to the run_cap event: shown, no event."""
    from ttp import holdescalate as he
    from ttp import progress
    p = make(env)
    now = time.time()
    probe = "test -e /y/ok || exit 1"
    tid = _he_hold(p, now, 40, "waiting for the soak to finish", title="soak")
    p.db.update_task(tid, result=json.dumps({"status": "waiting", "retry_when": probe}))
    p.db.x("UPDATE tasks SET status='waiting', updated=? WHERE id=?", (now - 2400, tid))
    child, rc = _cc_detached_job(p, tid)
    p.db.x("UPDATE runs SET started=?", (now - 600,))
    _he_ran(p, tid, now - 7200, n=4)   # chains.max_task_runs 4: dispatch would refuse it at once
    try:
        progress.note_probe(p.db, tid, probe, 1, "not yet", now - 10)
        assert [(d["task"], d["did"]) for d in he.run(p.db, {}, now)] == [(tid, "shown")] and not _he_events(p)
        assert he.run(p.db, {}, now + 60) == [] and not _he_events(p)
    finally:
        child.kill()
        child.wait()


def test_hold_escalate_keeps_a_start_when_deferral_on_its_own_jobs_quiet(env):
    """A deferral on its start_when probe never woke anyone; running its own detached job while the probe runs
    fine (exit 1) settles it as an own-wait without adding an event."""
    from ttp import holdescalate as he
    from ttp import progress
    p = make(env)
    now = time.time()
    probe = f"test -e {p.base}/soaked || exit 1"
    tid = p.db.add_task("report the soak")
    labels = [f"start_when:{probe}", "start_why:reports once the soak has finished", f"deferred_since:{now - 3600}"]
    p.db.x("UPDATE tasks SET priority=1, labels=? WHERE id=?", (json.dumps(labels), tid))
    child, rc = _cc_detached_job(p, tid)
    p.db.x("UPDATE runs SET started=?", (now - 600,))
    try:
        progress.note_probe(p.db, tid, probe, 1, "not yet", now - 10)
        first = he.run(p.db, {}, now)
        assert [(d["task"], d["did"], d["rule"]) for d in first] == [(tid, "shown", "own jobs")] and not _he_events(p)
        assert he.run(p.db, {}, now + 60) == [] and not _he_events(p)
        assert p.db.task(tid)["status"] == "queued"
    finally:
        child.kill()
        child.wait()


def _own_probe_hold(p, now, probe, with_job=True):
    tid = _he_hold(p, now, 6, "waiting for the soak to finish", title="soak")
    p.db.update_task(tid, result=json.dumps({"status": "waiting", "retry_when": probe}))
    p.db.x("UPDATE tasks SET status='waiting', updated=? WHERE id=?", (now - 400, tid))
    child = None
    if with_job:
        child, rc = _cc_detached_job(p, tid)
        p.db.x("UPDATE runs SET started=?", (now - 600,))
    return tid, child


def test_hold_escalate_waits_for_the_first_check_of_an_own_probe_while_its_own_job_runs(env):
    from ttp import holdescalate as he
    from ttp import progress
    p = make(env)
    now = time.time()
    probe = "test -e /y/ok || exit 1"
    tid, child = _own_probe_hold(p, now, probe)
    try:
        assert [d["did"] for d in he.run(p.db, {}, now)] == ["shown"]   # no verdict yet, own job alive: the own-wait notice, never a hold notice
        assert [json.loads(e["data"])["stage"] for e in _he_events(p)] == ["own-wait"]
        assert p.db.task(tid)["status"] == "waiting"
        progress.note_probe(p.db, tid, probe, 1, "not yet", now + 10)   # first check: not yet, as before
        assert he.run(p.db, {}, now + 20) == []   # settled: shown once, no event again
        progress.note_probe(p.db, tid, probe, 255, "ssh: unreachable", now + 30)   # a broken probe is no own-wait
        assert [d["did"] for d in he.run(p.db, {}, now + 40)] == ["escalated"]
    finally:
        child.kill()
        child.wait()


def test_hold_escalate_waits_a_default_retry_period_for_the_first_check_of_an_own_probe(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    tid, child = _own_probe_hold(p, now, "test -e /y/ok || exit 1")   # no retry_after_s: the first check comes after the default 1800 s
    try:
        assert [d["did"] for d in he.run(p.db, {}, now)] == ["shown"]
        assert he.run(p.db, {}, now + 1860) == []   # past one default period, the check not yet recorded: still not held
    finally:
        child.kill()
        child.wait()


def test_hold_escalate_ignores_a_not_yet_record_of_an_older_hold_for_the_same_probe(env):
    from ttp import holdescalate as he
    from ttp import progress
    p = make(env)
    now = time.time()
    probe = "test -e /y/ok || exit 1"
    tid, child = _own_probe_hold(p, now, probe)
    try:
        progress.note_probe(p.db, tid, probe, 255, "ssh: unreachable", now - 5000)   # left by an earlier wait on the same probe text
        assert [d["did"] for d in he.run(p.db, {}, now)] == ["shown"]
    finally:
        child.kill()
        child.wait()


def test_hold_escalate_stops_waiting_for_a_first_check_that_never_comes(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    tid, child = _own_probe_hold(p, now, "test -e /y/ok || exit 1")
    try:
        later = now + 7200   # no record for the probe long after the hold began: it never ran or it broke
        assert [d["did"] for d in he.run(p.db, {}, later)] == ["escalated"]
    finally:
        child.kill()
        child.wait()


def test_hold_escalate_still_escalates_an_unchecked_own_probe_with_no_own_job_alive(env):
    from ttp import holdescalate as he
    p = make(env)
    now = time.time()
    _own_probe_hold(p, now, "test -e /y/ok || exit 1", with_job=False)
    assert [d["did"] for d in he.run(p.db, {}, now)] == ["escalated"]
