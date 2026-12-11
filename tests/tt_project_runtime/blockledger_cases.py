# Blocked-time ledger tests (blockledger.py, `ttp block-log`, `ttp blocked`, the daily review's line) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there):
# helpers, fixtures and imports come from that file. Add new blocked-time ledger tests here.
from __future__ import annotations


def _bl_task(p, title, status, now, priority=3, blocked_ago=None, reason="x", kind="task_blocked"):
    tid = p.db.add_task(title)
    p.db.x("UPDATE tasks SET status=?, priority=?, created=?, updated=? WHERE id=?",
           (status, priority, now - 86400, now - 30, tid))
    if blocked_ago:
        p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
               (now - blocked_ago, "t", kind, f"#{tid} {title} is blocked: {reason}", None, "handled", tid))
    return tid


def test_block_ledger_rows_name_the_rule_and_class_of_each_blocked_interval(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    a = _bl_task(p, "waits on a rule", "blocked", now, blocked_ago=7200, reason="held by R-ab12 until later")
    b = _bl_task(p, "waits on words", "blocked", now, blocked_ago=3600, reason="keep the 60 min hold for the nightly job")
    c = _bl_task(p, "in review", "review", now, blocked_ago=1800, kind="task_review", reason="review")
    rs = {r["task"]: r for r in bl.rows(p.db, now - 86400, now)}
    assert (rs[a]["rule"], rs[a]["minutes"], rs[a]["safety"]) == ("R-ab12", 120.0, "rule")
    assert rs[b]["rule"].startswith("keep the min hold") and rs[b]["safety"] == "convenience"
    assert rs[c]["safety"] == "review or push" and rs[c]["kind"] == "review"
    assert [r["minutes"] for r in bl.rows(p.db, now - 86400, now)] == sorted(
        [r["minutes"] for r in bl.rows(p.db, now - 86400, now)], reverse=True)


def test_block_ledger_counts_a_hold_that_began_before_the_window_and_ignores_the_title(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    old = _bl_task(p, "kernels", "blocked", now, blocked_ago=30 * 3600, reason="keep the 60 min hold for the nightly job")
    titled = _bl_task(p, "review the post-processing merge", "blocked", now, blocked_ago=3600, reason="keep the 60 min hold")
    rs = {r["task"]: r for r in bl.rows(p.db, now - 86400, now)}
    assert rs[old]["minutes"] == pytest.approx(24 * 60, abs=1) and rs[old]["start"] == pytest.approx(now - 86400, abs=1)
    assert rs[titled]["safety"] == "convenience"
    p.db.x("UPDATE events SET text=? WHERE task=?", (f"#{titled} review the post-processing merge: keep the 60 min hold", titled))
    plain = {r["task"]: r for r in bl.rows(p.db, now - 86400, now)}[titled]   # the waiting event's form, no 'blocked'
    assert plain["safety"] == "convenience" and plain["rule"].startswith("keep the min hold")


def test_block_ledger_clips_queue_waits_and_log_rows_to_the_window(env):
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t = _bl_task(p, "queued long", "queued", now)
    p.db.set_kv(queuewait.KV, {"open": {"k": {"task": t, "queue": "checks", "since": now - 3 * 86400}}})
    bl.append(p.db, "keep 60 min", t, 3 * 86400, "a long loss")
    rs = bl.rows(p.db, now - 3600, now)
    assert {r["source"]: r["minutes"] for r in rs if r["source"] in ("queue", "cli")} == {"queue": 60.0, "cli": 60.0}


def test_block_ledger_overlapping_episodes_of_one_tasks_queue_wait_count_their_span_once(env):
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t, o = _bl_task(p, "waits", "queued", now), _bl_task(p, "other", "queued", now)
    p.db.set_kv(queuewait.KV, {"hist": [{"task": t, "queue": "workers", "since": now - m * 60, "end": now - 60}
                                        for m in (126, 401, 532)]
                               + [{"task": o, "queue": "workers", "since": now - 121 * 60, "end": now - 60},
                                  {"task": t, "queue": "checks", "since": now - 61 * 60, "end": now - 60}],
                               "open": {"k": {"task": t, "queue": "workers", "since": now - 30 * 60}}})
    rs = [r for r in bl.rows(p.db, now - 86400, now) if r["source"] == "queue"]
    got = {}
    for r in rs:
        k = (r["task"], r["rule"])
        got[k] = (round(got.get(k, (0, 0))[0] + r["minutes"], 1), got.get(k, (0, 0))[1] + r["n"])
    assert got == {(t, "queue:workers"): (531.0 + 1.0, 4), (o, "queue:workers"): (120.0, 1),
                   (t, "queue:checks"): (60.0, 1)}, got   # each episode counts once; the open one adds its last minute


def test_block_ledger_counts_a_hold_that_began_before_the_window_and_ended_inside_it(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    t = _bl_task(p, "moved on", "queued", now, blocked_ago=5 * 3600, reason="keep the 60 min hold")
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 3 * 3600, now - 3 * 3600 + 60))
    rs = [r for r in bl.rows(p.db, now - 4 * 3600, now) if r["task"] == t]
    assert [r["minutes"] for r in rs] == [pytest.approx(60, abs=1)]


def test_block_ledger_refusals_are_one_row_per_run_and_rule(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    t = _bl_task(p, "refused often", "queued", now)
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 7200, now - 7000))
    d = p.state / "runs" / str(p.db.one("SELECT max(id) AS i FROM runs")["i"])
    d.mkdir(parents=True)
    (d / "refusals.jsonl").write_text("".join(json.dumps({"ts": now - 7100 + i, "kind": "full_suite"}) + "\n" for i in range(10)))
    rs = [r for r in bl.rows(p.db, now - 86400, now) if r["source"] == "refusal"]
    assert [(r["rule"], r["n"], r["start"]) for r in rs] == [("full_suite", 10, pytest.approx(now - 7100, abs=1))]



def test_block_ledger_a_projects_local_guard_refusal_is_a_guard_row(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    t = _bl_task(p, "refused by a local guard", "queued", now)
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 7200, now - 7000))
    d = p.state / "runs" / str(p.db.one("SELECT max(id) AS i FROM runs")["i"])
    d.mkdir(parents=True)
    (d / "refusals.jsonl").write_text(json.dumps({"ts": now - 7100, "kind": "local:no_raw_device.py"}) + "\n")
    rs = [r for r in bl.rows(p.db, now - 86400, now) if r["source"] == "refusal"]
    assert [(r["rule"], r["safety"]) for r in rs] == [("local:no_raw_device.py", "guard")]

@pytest.mark.parametrize("reason,kind,want", [
    ("waiting on resource:blx-device", "waiting", "held resource"),
    ("check:abc123 failed", "blocked", "check"),
    ("per user msg #12", "blocked", "user message"),
    ("holds under R-1a2b", "blocked", "rule"),
    ("waits for the review", "waiting", "review or push"),
    ("anything", "review", "review or push"),
    ("the user's pause stands", "blocked", "a pause or hold the user set"),
    ("the daily budget is spent", "blocked", "credential, money or a step only the user holds"),
    ("task budget reached before the change landed", "blocked", "convenience"),
    ("the project spend cap is reached", "blocked", "credential, money or a step only the user holds"),
    ("resource:dev-box held, queue too large", "waiting", "held resource"),
    ("task budget reached, paused by the user", "blocked", "a pause or hold the user set"),
    ("a keep constant of 60 minutes", "waiting", "convenience")])
def test_block_ledger_safety_class(reason, kind, want):
    from ttp import blockledger as bl
    assert bl.safety_of(reason, kind) == want


def test_block_ledger_counts_guard_refusals_queue_waits_and_the_block_log(env):
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t = _bl_task(p, "refused twice", "queued", now)
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 7200, now - 7000))
    rid = p.db.one("SELECT max(id) AS i FROM runs")["i"]
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now - 7010, "t", "task_blocked", "x", None, "handled", t))
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 3000, now - 2900))
    d = p.state / "runs" / str(rid)
    d.mkdir(parents=True)
    (d / "refusals.jsonl").write_text(
        json.dumps({"ts": now - 7100, "kind": "full_suite", "command": "pytest"}) + "\nnot json\n")
    (d / "glm_refusals.jsonl").write_text(
        json.dumps({"ts": now - 7050, "rule": "records", "class": "harmful", "n": 2, "why": "x"}) + "\n"
        + json.dumps({"ts": now - 7040, "rule": "redirected", "class": "redirect", "n": 1, "why": "y"}) + "\n")
    (d / "refusals.jsonl").write_text((d / "refusals.jsonl").read_text()
                                      + json.dumps({"ts": now - 7030, "kind": "no_device", "command": "tt-smi"}) + "\n")
    p.db.set_kv(queuewait.KV, {"hist": [{"task": t, "queue": "checks", "since": now - 5000, "end": now - 4400}]})
    bl.append(p.db, "keep 60 min", t, 300, "refused a restart")
    rs = bl.rows(p.db, now - 86400, now)
    by = {r["rule"]: r for r in rs if r["source"] != "task"}
    assert by["full_suite"]["source"] == "refusal" and by["full_suite"]["n"] == 1
    assert by["records"]["n"] == 1 and by["records"]["minutes"] > 60   # until the task next ran
    assert (by["records"]["safety"], by["no_device"]["safety"]) == ("guard", "guard")   # safety guards are no rules to retire
    assert by["full_suite"]["safety"] == by["redirected"]["safety"] == "convenience"
    assert all(r["end"] <= now - 3000 for r in bl.rows(p.db, now - 86400, now - 3000) if r["source"] == "refusal")
    assert by["queue:checks"]["minutes"] == 10.0
    assert (by["keep 60 min"]["minutes"], by["keep 60 min"]["source"]) == (5.0, "cli")
    assert [e["rule"] for e in bl.by_rule(rs, 1)] == [rs[0]["rule"]]


def test_block_ledger_share_counts_only_ordered_work_and_each_task_once(env, monkeypatch):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)   # open intervals and the log row end at `now`, at any hour of the day
    a = _bl_task(p, "ordered", "blocked", now, priority=1, blocked_ago=3600, reason="held by a keep constant")
    b = _bl_task(p, "routine", "blocked", now, blocked_ago=3600, reason="held by a keep constant")
    bl.append(p.db, "keep constant", a, 1800, "overlaps its blocked interval")
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?)", (now - 7200, a, b))
    s = bl.window_share(p.db, now - 7200, now)
    assert s["ordered_min"] == pytest.approx(120, abs=1) and s["blocked_min"] == pytest.approx(60, abs=1)
    assert s["share"] == pytest.approx(0.5, abs=0.01)
    assert bl.TARGET == 0.05


def test_block_log_and_blocked_commands_and_the_daily_line(env, capsys, monkeypatch):
    from ttp import blockledger as bl, cli, unblock
    p = make(env)
    monkeypatch.chdir(p.root)
    now = time.time()
    t = _bl_task(p, "ordered", "blocked", now, priority=1, blocked_ago=1200, reason="held by a keep constant")
    cli.cmd_block_log(types.SimpleNamespace(rule="keep constant", task=t, seconds=90.0, why="restart refused"))
    log = (p.state / bl.LOG).read_text().splitlines()
    assert json.loads(log[0])["rule"] == "keep constant" and json.loads(log[0])["seconds"] == 90.0
    line = next(x for x in unblock.lines(p.db, now, {}) if x.startswith("Blocked time: "))
    assert "of ordered work (target 5%); top: " in line and "keep constant" in line
    cli.cmd_blocked(types.SimpleNamespace(days=1.0, json=True, done=None, how=None))
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["target"] == 0.05 and {e["rule"] for e in out["top"]} == {"held by a keep constant", "keep constant"}
    assert {e["safety"] for e in out["top"]} == {"convenience"}
    cli.cmd_blocked(types.SimpleNamespace(days=1.0, json=False, done=None, how=None))
    assert "of ordered work over 1 d (target 5%)" in capsys.readouterr().out


def _bl_wait(p, title, now, ago, probe, reason="x", status="waiting"):
    """A task stuck since `ago` s with its task_waiting event's retry_when probe."""
    tid = _bl_task(p, title, status, now, priority=1)
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now - ago, "t", "task_waiting", f"#{tid} {title} is waiting: {reason}",
            json.dumps({"wait": reason, "probe": probe}), "handled", tid))
    return tid


def test_block_ledger_a_wait_on_the_tasks_own_detached_job_is_work_not_blocked_time(env):
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t, o, d = (_bl_task(p, title, "queued", now, priority=1) for title in ("runs its suite", "waits on a box", "waits on a landing"))
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?,?)", (now - 7200, t, o, d))
    job = "ttp detach --check /r/runs/9/suite2.rc && ttp detach --check /r/x.rc"
    p.db.set_kv(queuewait.KV, {"hist": [{"task": t, "queue": "own", "since": now - 3590, "end": now - 600, "probe": job}],
                               "open": {"k": {"task": o, "queue": "own", "since": now - 3590, "probe": "ssh box true"},
                                        "l": {"task": d, "queue": "own", "since": now - 3590, "probe": "landed:#4244"}}})
    rs = [r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"]
    assert {r["task"]: r["rule"] for r in rs} == {t: "own job", o: "queue:own", d: "dependency"}
    assert [e["rule"] for e in bl.top(p.db, now) if e["rule"] in ("own job", "queue:own")] == ["queue:own"]
    share = bl.window_share(p.db, now - 7200, now, rs)
    assert share["blocked_min"] == pytest.approx(60 + 60, abs=1), "the box and the landing waits count"


def test_block_ledger_review_rows_and_clock_gated_windows(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    r = _bl_task(p, "in review", "review", now, priority=1, blocked_ago=1800, kind="task_review", reason="held by R-ab12")
    w = _bl_wait(p, "lands at night", now, 3600,
                 'test "$(date +%s)" -ge 1796673600', reason="for landing on the push branch")
    m = _bl_wait(p, "box or deadline", now, 3600, 'ssh box true || test "$(date +%s)" -ge 1796673600', reason="the box")
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?,?)", (now - 7200, r, w, m))
    rs = {x["task"]: x for x in bl.rows(p.db, now - 7200, now) if x["source"] == "task"}
    assert (rs[r]["rule"], rs[w]["rule"]) == ("review", "planned window")
    assert rs[m]["rule"] != "planned window", "a real wait with a deadline is no planned window"
    assert "planned window" not in [e["rule"] for e in bl.top(p.db, now)]
    assert bl.window_share(p.db, now - 7200, now)["blocked_min"] == pytest.approx(30 + 60, abs=1)


def test_block_ledger_redirect_refusals_hold_no_minutes_and_count_once(env):
    """A GLM redirect is logged by both glmguard and the hook: one row under the guard's name, its count
    kept, 0 minutes; a refusal that stops the run still holds time until the task next ran."""
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    t = _bl_task(p, "redirected", "queued", now)
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 7200, now - 7000))
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now - 7010, "t", "task_blocked", "x", None, "handled", t))   # the run handed off blocked
    p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 3000, now - 2900))
    d = p.state / "runs" / str(p.db.one("SELECT min(id) AS i FROM runs WHERE task=?", (t,))["i"])
    d.mkdir(parents=True)
    (d / "glm_refusals.jsonl").write_text("".join(
        json.dumps({"ts": now - 7100 + i, "rule": "scratch", "class": "redirect", "n": 1, "why": "x"}) + "\n" for i in range(2)))
    (d / "refusals.jsonl").write_text("".join(
        json.dumps({"ts": now - 7100 + i, "kind": "worker_role", "guard": "scratch", "class": "redirect"}) + "\n"
        for i in range(2)) + json.dumps({"ts": now - 7050, "kind": "worker_role", "guard": "pytest_n", "class": "harmful"}) + "\n")
    rs = {r["rule"]: r for r in bl.rows(p.db, now - 86400, now) if r["source"] == "refusal"}
    assert set(rs) == {"scratch", "pytest_n"}
    assert (rs["scratch"]["n"], rs["scratch"]["minutes"]) == (2, 0.0)
    assert rs["pytest_n"]["minutes"] > 60
    top = [e["rule"] for e in bl.top(p.db, now, safety=True)]   # worker-role refusals are a safety guard
    assert "pytest_n" in top and "scratch" not in top


def test_the_hook_logs_the_refusing_guards_name(env, monkeypatch):
    """Refusals keep their kind (localfault reads it) and name the guard, which blockledger keys them by."""
    from ttp import hook
    from ttp.hook import REFUSALS_FILE
    p = make(env)
    run_dir = p.base / "guard-names"
    run_dir.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run_dir))
    monkeypatch.setenv("TTP_WAITS_IDLE", "1")
    monkeypatch.setenv("TTP_TEST_SLOTS", "4")
    for cmd in ("sleep 600", "python3 -m pytest -n 16 tests/a.py"):
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(p.base)})
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd
    rows = [json.loads(x) for x in (run_dir / REFUSALS_FILE).read_text().splitlines()]
    assert [(r["kind"], r["guard"]) for r in rows] == [("worker_role", "sleep_wait"), ("worker_role", "pytest_n")]


def test_block_ledger_a_wait_on_another_tasks_landing_is_a_dependency_and_empty_rows_are_not_listed(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    a = _bl_wait(p, "after the fix", now, 1800, "ttp landed --task 4242", reason="for landing of task on relay")
    b = _bl_task(p, "deferred", "blocked", now, blocked_ago=1800, reason="start_when landed:#4243")
    _bl_task(p, "just now", "blocked", now, blocked_ago=1, reason="keep the 60 min hold")
    rs = {r["task"]: r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "task"}
    assert (rs[a]["rule"], rs[b]["rule"]) == ("dependency", "dependency")
    assert bl.top(p.db, now) == []
    assert not bl.listed(bl.rows(p.db, now - 7200, now))


DATE_GATE = 'test "$(date +%s)" -ge "$(date -d \'2026-11-29 07:00 PST\' +%s)" || exit 1'


def test_block_ledger_a_fixed_date_clock_gate_is_a_planned_window_and_raises_no_own_wait(env):
    """A probe that only compares now with a fixed date (`date -d '<text>' +%s`, `test` or `[ ]`, an optional
    `|| exit 1`) is a planned window in the ledger, the unblock sweep and the queue-wait scan; one that also
    runs another command stays a real wait on the task's own probe."""
    from ttp import blockledger as bl, queuewait, unblock, unstarted
    p = make(env)
    now = time.time()
    other = 'ttp landed --check && ' + DATE_GATE
    for probe, ok in ((DATE_GATE, True), ('[ $(date +%s) -ge 1796673600 ]', True), ('test "$(date +%s)" -ge "1796673600"', True),
                      (other, False), ('test "$(date +%s)" -ge "$(date -d "$(cat f)" +%s)"', False),
                      (DATE_GATE + '; curl x', False)):
        assert bool(unstarted.TIME_ONLY.match(probe)) is ok, probe
        assert (unblock.classify_wait({"retry_when": probe}) == ("self", "planned window")) is ok, probe
    a, b = _bl_task(p, "starts at seven", "queued", now), _bl_task(p, "runs a check", "queued", now)
    p.db.set_kv(queuewait.KV, {"open": {"a": {"task": a, "queue": "own", "since": now - 3600, "probe": DATE_GATE},
                                        "b": {"task": b, "queue": "own", "since": now - 3600, "probe": other}}})
    rs = {r["task"]: r["rule"] for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"}
    assert rs == {a: "planned window", b: "queue:own"}
    for probe, raised in ((DATE_GATE, False), (other, True)):
        t = p.db.add_task(probe[:20], "urgent: user asked", kind="code")
        p.db.update_task(t, not_before=now + 300, blocked_reason="waiting",
                         result=json.dumps({"status": "waiting", "retry_when": probe, "waiting_since": now - 3600}))
        got = [w for w in queuewait.collect(p, {"coordinator": {}, "budget": {}}, now, {"limit": 0, "running": [], "queued": []})
               if w["task"] == t]
        assert bool(got) is raised and all(w["queue"] == "own" for w in got), (probe, got)


STANDARD_TIME_PROBES = ('test "$(date +%s)" -ge "$(date -d \'2026-11-29 14:45 UTC\' +%s)" || exit 1',
                        'test "$(date +%s)" -ge "$(date -d \'2026-11-29 23:30 UTC\' +%s)" || exit 1')


def _bl_event(p, tid, kind, ts, data):
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (ts, "t", kind, f"#{tid} {kind}", json.dumps(data), "handled", tid))


@pytest.mark.parametrize("probe", STANDARD_TIME_PROBES)
def test_block_ledger_the_standard_start_when_time_probe_is_a_planned_window_in_every_view(env, probe):
    """The start_when time probe the coordinator writes (nested `date -d '<date> UTC'`, `|| exit 1`) is a planned
    window: no queue-wait episode opens for it, and an episode stored for it (one opened before the scan skipped
    it, with or without the probe kept) is a planned window in the ledger, never queue:own."""
    from ttp import blockledger as bl, queuewait, unblock, unstarted
    p = make(env)
    now = time.time()
    assert unstarted.TIME_ONLY.match(probe) and unblock.classify_wait({"retry_when": probe}) == ("self", "planned window")
    t = p.db.add_task("waits for its start time", "urgent: user asked", kind="code")
    p.db.update_task(t, not_before=now + 300, blocked_reason="waiting",
                     result=json.dumps({"status": "waiting", "retry_when": probe, "waiting_since": now - 3600}))
    assert not [w for w in queuewait.collect(p, {"coordinator": {}, "budget": {}}, now, {"limit": 0, "running": [], "queued": []})
                if w["task"] == t]
    kept, legacy = _bl_task(p, "kept its probe", "queued", now), _bl_task(p, "stored no probe", "queued", now)
    _bl_event(p, legacy, "start_when_passed", now - 60, {"since": now - 3600, "when": probe})
    p.db.set_kv(queuewait.KV, {"open": {"k": {"task": kept, "queue": "own", "since": now - 3600, "probe": probe},
                                        "l": {"task": legacy, "queue": "own", "since": now - 3600}}})
    rs = {r["task"]: r["rule"] for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"}
    assert rs == {kept: "planned window", legacy: "planned window"}


def test_block_ledger_an_episode_stored_without_its_probe_is_classed_from_the_wait_the_task_had(env):
    """Episodes kept before the probe was stored (7 days of history) read the start_when the task passed as the
    wait ended (a landing is a dependency), else the waiting hand-off in force: a self-wait is the task's own
    job however its probe was written; one with neither stays a real queue wait."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    dep, own, ext = (_bl_task(p, title, "queued", now, priority=1) for title in ("after a landing", "polls its jobs", "outside"))
    _bl_event(p, dep, "start_when_passed", now - 60, {"since": now - 3600, "when": "landed:#4244"})
    _bl_event(p, own, "task_waiting", now - 3700, {"wait": "self", "why": "suite running", "probe": "sh poll-jobs.sh"})
    p.db.set_kv(queuewait.KV, {"open": {str(t): {"task": t, "queue": "own", "since": now - 3600} for t in (dep, own, ext)}})
    rs = {r["task"]: r["rule"] for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"}
    assert rs == {dep: "dependency", own: "own job", ext: "queue:own"}


def test_block_ledger_a_self_paced_or_user_held_urgent_wait_is_not_queue_own(env):
    """An urgent episode a live detached job parked, a poller script of the task's own run folders, and a wait whose
    start_why cites the user's word or a safety rule are not queue faults (the 24 h blocked share's top cause was
    these); a probe naming nothing of the task's own stays queue:own."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    names = ("parked", "poller", "user", "safety", "plain")
    ids = {n: _bl_task(p, n, "queued", now, priority=1) for n in names}
    run = Path(p.db.path).parent / "runs" / "9001"
    run.mkdir(parents=True)
    (run / "poll.sh").write_text("exit 1\n")
    p.db.x("INSERT INTO runs(id,task,role,status,started,ended,dir) VALUES(?,?,?,?,?,?,?)",
           (9001, ids["poller"], "worker", "ok", now - 4000, now - 3900, str(run)))
    p.db.update_task(ids["user"], labels=json.dumps(["start_when:test -e /x/marker || exit 1",
                                                     "start_why:user msg #12 holds it until the freeze ends"]))
    p.db.update_task(ids["safety"], labels=json.dumps(["start_when:test -e /x/m2 || exit 1",
                                                       "start_why:safety: a lock held by another task"]))
    probes = {"parked": "test -e /nowhere/x || exit 1", "poller": f"sh {run}/poll.sh",
              "user": "test -e /x/marker || exit 1", "safety": "test -e /x/m2 || exit 1", "plain": "ssh box true"}
    p.db.set_kv(queuewait.KV, {"open": {n: {"task": ids[n], "queue": "own", "since": now - 3600, "probe": probes[n],
                                            **({"parked": True} if n == "parked" else {})} for n in names}})
    got = {r["task"]: r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"}
    assert {n: got[ids[n]]["rule"] for n in names} == {"parked": "own job", "poller": "own job", "user": "user hold",
                                                      "safety": "safety hold", "plain": "queue:own"}
    assert got[ids["user"]]["safety"] != "convenience" and got[ids["safety"]]["safety"] != "convenience"
    assert got[ids["plain"]]["safety"] == "convenience"


def test_block_ledger_an_urgent_episode_inside_the_tasks_own_blocked_row_is_counted_once(env):
    """A task's blocked or waiting row already holds the time: a queue-wait episode over the same minutes
    adds no second row (it showed the same minutes again under queue:own), while one over a time the task's
    rows do not hold stays."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    both = _bl_task(p, "held and queued", "blocked", now, priority=1, blocked_ago=3600)
    only = _bl_task(p, "only queued", "queued", now, priority=1)
    p.db.set_kv(queuewait.KV, {"open": {str(t): {"task": t, "queue": "own", "since": now - 3500, "probe": "sh x.sh"}
                                        for t in (both, only)}})
    rows = [r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"]
    assert [(r["task"], r["rule"]) for r in rows] == [(only, "queue:own")]


def test_block_ledger_an_urgent_episode_counts_only_the_part_no_blocked_row_holds(env):
    """An episode that starts before the task's own blocked row and runs into it keeps its uncovered minutes,
    even when the blocked row holds most of it; the covered minutes are counted once."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t = _bl_task(p, "queued then blocked", "blocked", now, priority=1, blocked_ago=3600)
    p.db.set_kv(queuewait.KV, {"open": {str(t): {"task": t, "queue": "own", "since": now - 5400, "probe": "sh x.sh"}}})
    rows = [r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"]
    assert [(r["task"], r["minutes"]) for r in rows] == [(t, 30.0)]


def test_block_ledger_an_urgent_episode_split_into_gaps_counts_once_in_its_rule(env):
    """A blocked row inside an urgent episode splits it into two gap rows; the rule's count is episodes,
    so the first gap counts 1 and the other 0, while the minutes of both stay."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t = _bl_task(p, "queued, blocked, queued", "queued", now, priority=1, blocked_ago=4000)
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now - 2000, "t", "task_queued", "requeued", None, "handled", t))
    p.db.set_kv(queuewait.KV, {"hist": [{"task": t, "queue": "own", "since": now - 7000, "end": now - 600,
                                         "probe": "sh x.sh"}]})
    rows = [r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"]
    assert len(rows) == 2
    got = [r for r in bl.by_rule(rows) if r["rule"] == "queue:own"]
    assert [r["count"] for r in got] == [1] and got[0]["minutes"] == round(sum(r["minutes"] for r in rows), 1)



def test_block_ledger_an_urgent_episode_counts_on_its_first_gap_that_keeps_minutes(env):
    """An urgent episode whose first gap rounds to 0.0 minutes gives its count to the next gap, so the
    rule still counts the episode once after listed() drops the empty gap."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t = _bl_task(p, "queued, blocked, queued", "queued", now, priority=1, blocked_ago=4000)
    p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
           (now - 2000, "t", "task_queued", "requeued", None, "handled", t))
    p.db.set_kv(queuewait.KV, {"hist": [{"task": t, "queue": "own", "since": now - 4001, "end": now - 600,
                                         "probe": "sh x.sh"}]})
    rows = [r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"]
    assert sorted(r["minutes"] for r in rows)[0] == 0.0 and sum(r["n"] for r in rows) == 1
    got = [r for r in bl.by_rule(bl.listed(rows)) if r["rule"] == "queue:own"]
    assert [r["count"] for r in got] == [1]

def test_block_ledger_worker_role_and_pyaudit_refusals_without_a_class_are_redirects(env):
    """Worker-role, provenance and pyaudit refusals logged with no class showed the allowed way and the run went
    on: 0 minutes, count kept, a safety guard, even when the run later hands off waiting for a planned retry.
    A run handed back to Opus (glm_guard.json in its folder) still holds the time until the task next ran."""
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()

    def run(handed_back, kind):
        t = _bl_task(p, f"{kind} {handed_back}", "queued", now)
        p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 7200, now - 7000))
        p.db.x("INSERT INTO events(ts,source,kind,text,data,status,task) VALUES(?,?,?,?,?,?,?)",
               (now - 7010, "t", "task_waiting", "x", json.dumps({"wait": "self", "why": "retry"}), "handled", t))
        p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,?,?,?,?)", (t, "worker", "ok", now - 3000, now - 2900))
        d = p.state / "runs" / str(p.db.one("SELECT min(id) AS i FROM runs WHERE task=?", (t,))["i"])
        d.mkdir(parents=True)
        (d / "refusals.jsonl").write_text("".join(
            json.dumps({"ts": now - 7100 + i, "kind": kind, "guard": f"g-{kind}"}) + "\n" for i in range(3)))
        if handed_back:
            (d / "glm_guard.json").write_text("{}")
        return [r for r in bl.rows(p.db, now - 86400, now) if r["task"] == t]

    for kind in ("worker_role", "pyaudit"):
        [r] = run(False, kind)
        assert (r["n"], r["minutes"], r["safety"]) == (3, 0.0, "guard"), r
    [r] = run(True, "worker_role")
    assert r["minutes"] > 60 and r["safety"] == "guard"


def test_block_ledger_probe_class_names_what_a_held_wait_is_on(env):
    from ttp import blockledger as bl
    cls = lambda probe, down=None: bl.probe_class(probe, {}, down)
    assert cls("test -e /h/user-hold-x || exit 1") == "user_hold"
    assert cls("ttp detach --check /r/runs/9/suite.rc") == "own_job"
    assert cls("landed:#12") == cls("ttp landed --task 12") == "landing"
    assert cls("ssh box7 true", {"box7": {}}) == "outage" and cls("ssh box70 true", {"box7": {}}) == "other"
    assert cls("test -e /tmp/box7-done", {"box7": {}}) == "other", "a file name is no machine"
    assert cls("test -e /tmp/some-marker") == "other"


@pytest.mark.parametrize("cell,probe,why,known,want", [
    ("safety-cite", "test -e /tmp/some-marker", "safety: device hold on box-a", {}, "safety"),
    ("plain-word-safety", "test -e /tmp/some-marker", "holds the device lock until the audit ends", {}, "safety"),
    ("usermsg-cite", "test -e /tmp/some-marker", "held per user msg #12", {}, "user_hold"),
    ("outage-alias-arg", "/w/bin/broker_ready.sh box-b || exit 1", "",
     {"box-a": {"hostname": "host-a.example"}, "box-b": {"hostname": "host-a"}}, "outage"),
    ("outage-alias-arg", "ssh host-a true", "", {"box-a": {"hostname": "host-a.example"}}, "outage"),
    ("outside-fact", "git -C /w/other ls-remote origin main | grep -q . || exit 1", "", {}, "outside_fact"),
    ("plain-other", "/w/bin/broker_ready.sh box-c || exit 1", "waiting for the soak", {"box-a": {}}, "other"),
    ("plain-other", "test -e /tmp/box-a-done", "", {"box-a": {}}, "other"),
    ("plain-other", "/w/bin/broker_ready.sh 10.9.9.9", "", {"box-a": {"hostname": "10.1.2.3"}}, "other"),
    ("plain-other", "/usr/bin/grep -q box-a /tmp/log", "", {}, "other"),
])
def test_block_ledger_probe_class_reads_the_wait_why_box_aliases_and_outside_facts(env, cell, probe, why, known, want):
    """A held wait's why citing a safety rule (rulecite.SAFETY: `safety: <kind>` or a plain word like
    "holds the device lock") or a user message, a probe script's argument naming a down machine by any
    of its aliases, and an outside fact each get their own class; anything else stays other."""
    from ttp import blockledger as bl
    assert bl.probe_class(probe, {}, {"box-a": {}}, why, known) == want, cell


@pytest.mark.parametrize("cell,probe,want", [
    ("own-job-retry", "/s/runs/41/tmp/probe_ds.sh", "own_job"),
    ("own-job-retry", "bash /s/runs/40/waitall.sh || exit 1", "own_job"),
    ("own-job-retry", "R=/s/runs/41; ttp detach --check $R/a.rc && /s/runs/41/wait2.sh", "own_job"),
    ("own-job-retry", "test -e /s/runs/41/job.done", "own_job"),
    ("own-job-retry", 'test -e "/s/runs/41/a;b"', "own_job"),
    ("own-job-retry", 'test -e "/s/runs/41/a;b" && /w/bin/poll.sh', "other"),
    ("own-job-retry", "test -e /s/runs/41/job.done'", "other"),   # unparseable quoting
    ("own-job-retry", "ttp checks --result /s/runs/41", "own_job"),
    ("own-job-retry", "ttp detach --check --host box-b /s/runs/41/soak", "own_job"),
    ("own-job-retry", "/s/runs/42/waitall.sh", "other"),
    ("own-job-retry", "/s/runs/41/../42/waitall.sh", "other"),
    ("own-job-retry", "/s/runs/41/w.sh && /w/bin/poll.sh", "other"),
    ("own-job-retry", "/s/runs/41/w.sh && ssh box-c true", "other"),
    ("own-job-retry", "test -e /s/runs/41/a.rc -a -e /tmp/x", "other"),
    ("own-job-retry", "ttp push --result /s/pushes/a.js && curl -sf https://example.invalid/x", "other"),
    ("dependency-task-show", "ttp task proj show 12 | grep -q 'status: done'", "dependency"),
    ("dependency-task-show", "ttp task proj show #12 | grep -q done", "dependency"),
    ("landing-unchanged", "landed:#12", "landing"),
    ("landing-unchanged", "ttp landed --task 12", "landing"),
])
def test_block_ledger_probe_class_reads_own_run_folder_waits_and_waits_on_another_task(env, cell, probe, want):
    """A retry_when on the task's own work (its detached jobs, checks or push, a script or marker in one of its
    own run folders) is own_job; a script in another run folder or a probe that also waits on anything else is
    not. A probe reading another task's record is a dependency; a landing stays a landing."""
    from ttp import blockledger as bl
    assert bl.probe_class(probe, {}, {}, "", {}, ["/s/runs/40", "/s/runs/41/"]) == want, cell
    assert bl.probe_class("/s/runs/41/tmp/probe_ds.sh", {}, {}) == "other", "no run folders: no own script"


def test_block_ledger_a_dependency_wait_stays_inside_non_safety_blocked_time_with_its_share_shown(env, capsys, monkeypatch):
    """dependency-nonsafety: a wait on another task's landing is blocked, non-safety time; its share is shown
    beside the non-safety share and never taken out of it, so the target is never met by redefinition."""
    from ttp import blockledger as bl, cli
    p = make(env)
    monkeypatch.chdir(p.root)
    now = time.time()
    a = _bl_wait(p, "after the fix", now, 3600, "ttp landed --task 4242", reason="for landing of task on relay")
    b = _bl_task(p, "held by a rule", "blocked", now, priority=1, blocked_ago=3600, reason="held by R-ab12 until later")
    c = _bl_wait(p, "after the review", now, 3600, "ttp task p show 4243 | grep -q done", reason="until the review ends")
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?,?)", (now - 7200, a, b, c))
    s = bl.window_share(p.db, now - 7200, now)
    assert s["share"] == pytest.approx(0.5, abs=0.01) and s["safety_share"] == pytest.approx(1 / 6, abs=0.01)
    assert s["non_safety_share"] == pytest.approx(1 / 3, abs=0.01) and s["dependency_share"] == pytest.approx(1 / 3, abs=0.01)
    cli.cmd_blocked(types.SimpleNamespace(days=1.0, json=False, done=None, how=None))
    assert "of the other, waits on other tasks 33.3%" in capsys.readouterr().out
    assert "waits on other tasks 33.3% (inside the share)" in bl.daily_line(p.db, now)
    # a dependency wait a safety gate of the same task also held is safety time, never counted again
    rs = [{"task": a, "minutes": 60, "rule": "dependency", "safety": "convenience", "start": now - 3600, "end": now},
          {"task": a, "minutes": 60, "rule": "R-ab12", "safety": "guard", "start": now - 3600, "end": now},
          {"task": b, "minutes": 60, "rule": "other", "safety": "convenience", "start": now - 3600, "end": now}]
    assert bl.window_share(p.db, now - 7200, now, rs)["dependency_share"] == 0
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?,?)", (now - 300, a, b, c))
    s = bl.window_share(p.db, now - 7200, now)
    assert s["dependency_share"] <= s["non_safety_share"]


def test_block_ledger_a_done_target_nothing_can_land_is_a_stuck_landing_not_a_dependency(env):
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    x = p.db.add_task("feature", "s", kind="code")
    p.db.update_task(x, status="done", branch=f"ttp/t{x}-feature")
    live = p.db.add_task("still running", "s", kind="code")
    p.db.update_task(live, status="running")
    a = _bl_wait(p, "after the feature", now, 3 * 3600, f"ttp landed --task {x}")
    b = _bl_wait(p, "after the live one", now, 3 * 3600, f"landed:#{live}")
    rs = {r["task"]: r for r in bl.rows(p.db, now - 86400, now) if r["source"] == "task"}
    assert (rs[a]["rule"], rs[b]["rule"]) == (bl.STUCK, "dependency")
    assert [e["rule"] for e in bl.top(p.db, now)] == [bl.STUCK], "a stuck landing is a blocker to retire"
    p.db.add_task(f"Review #{x}", "s", kind="review", depends_on=[x])   # an open review can land it
    rs = {r["task"]: r for r in bl.rows(p.db, now - 86400, now) if r["source"] == "task"}
    assert rs[a]["rule"] == "dependency"


def test_block_ledger_share_splits_safety_gates_from_other_blocked_time_and_keeps_its_old_keys(env, capsys, monkeypatch):
    from ttp import blockledger as bl, cli
    p = make(env)
    monkeypatch.chdir(p.root)
    now = time.time()
    a = _bl_task(p, "held by a rule", "blocked", now, priority=1, blocked_ago=3600, reason="held by R-ab12 until later")
    b = _bl_task(p, "held by words", "blocked", now, priority=1, blocked_ago=3600, reason="keep the 60 min hold")
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?)", (now - 7200, a, b))
    s = bl.window_share(p.db, now - 7200, now)
    assert (s["share"], s["blocked_min"], s["ordered_min"]) == (0.5, pytest.approx(120, abs=1), pytest.approx(240, abs=1))
    assert s["safety_share"] == pytest.approx(0.25, abs=0.01) and s["non_safety_share"] == pytest.approx(0.25, abs=0.01)
    cli.cmd_blocked(types.SimpleNamespace(days=1.0, json=False, done=None, how=None))
    assert "safety gates 25.0%, other 25.0% (own running jobs count as running)" in capsys.readouterr().out
    cli.cmd_blocked(types.SimpleNamespace(days=1.0, json=True, done=None, how=None))
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["share"]["non_safety_share"] == pytest.approx(0.25, abs=0.01)


PR_PROBE = ('d=/p/state/pr46-merge-probe.git; [ -d "$d" ] || git init -q --bare "$d" || exit 1; '
            'timeout 50 git -C "$d" fetch -q https://example.com/o/r.git main || exit 1')
VAR_JOB = 'R=/p/state/runs/9; ttp detach --check $R/a.rc && ttp detach --check "${R}/b.rc"'
OUTSIDE_PROBES = {"git fetch compound": PR_PROBE, "watcher marker": "test -e /p/state/pr-comment-watch/o_r_1.merged",
                  "marker in brackets": "[ -f /p/state/repo-readable ] || exit 1",
                  "note status or date": 'ttp note --status 4fd2 || test "$(date +%s)" -ge 1795655700',
                  "deployed version": "cd /p && ttp deployed 2>&1 | grep -q '^other.*ok: running 0.2.1687'",
                  "gh query": "gh pr view 46 --repo o/r --json mergedAt | grep -q mergedAt"}
OWN_PROBES = {"ssh to a box": "ssh box true", "a run's own marker": "test -e /p/state/runs/9/done.marker",
              "wrapper script": "/p/state/runs/9/wait2.sh", "marker through a variable": "R=/p/state/runs/9; test -e $R/done",
              "marker on a box": "ssh box test -f /p/state/x.done", "marker in a worktree": "test -e /p/worktrees/t9/build/done"}


def test_block_ledger_a_wait_on_an_outside_fact_is_its_own_class_and_a_variable_job_probe_is_own_job(env):
    """A probe on another repo's merge, a watcher's marker, another project's note or deploy is an outside
    wait: blocked time, no top blocker, no queue-wait item. A `NAME=run; ttp detach --check $NAME/x.rc` probe is
    the task's own job. A probe that checks a box or a run's own marker stays the task's own wait."""
    from ttp import blockledger as bl, queuewait, unblock, unstarted
    p = make(env)
    now = time.time()
    ids = {k: _bl_task(p, k, "queued", now, priority=1) for k in (*OUTSIDE_PROBES, *OWN_PROBES, "variable job")}
    probes = {**OUTSIDE_PROBES, **OWN_PROBES, "variable job": VAR_JOB}
    p.db.set_kv(queuewait.KV, {"open": {k: {"task": ids[k], "queue": "own", "since": now - 3600, "probe": v}
                                        for k, v in probes.items()}})
    rs = {r["task"]: r["rule"] for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"}
    assert {k: rs[ids[k]] for k in probes} == {**dict.fromkeys(OUTSIDE_PROBES, "outside fact"),
                                                **dict.fromkeys(OWN_PROBES, "queue:own"), "variable job": "own job"}
    assert unblock.wait_probes(VAR_JOB) == (["/p/state/runs/9/a.rc", "/p/state/runs/9/b.rc"], [])
    assert unblock.wait_probes("R=1; ssh box true") is None
    assert all(unstarted.OUTSIDE.search(v) for v in OUTSIDE_PROBES.values())
    assert not any(unstarted.OUTSIDE.search(v) for v in (*OWN_PROBES.values(), VAR_JOB, DATE_GATE))
    assert [e["rule"] for e in bl.top(p.db, now) if e["rule"] in ("outside fact", "own job")] == []
    share = bl.window_share(p.db, now - 7200, now, [r for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"])
    assert share["blocked_min"] == pytest.approx(60 * (len(OUTSIDE_PROBES) + len(OWN_PROBES)), abs=1)


def test_a_wait_on_an_outside_fact_is_a_ledger_row_but_raises_no_own_queue_wait_item(env):
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    host = {"limit": 0, "running": [], "queued": []}
    ids = {}
    for probe in (PR_PROBE, "test -e /p/state/pr-comment-watch/o_r_1.merged", "ssh box true"):
        t = p.db.add_task(probe[:20], "urgent: user asked", kind="code")
        p.db.x("UPDATE tasks SET priority=1, created=? WHERE id=?", (now - 7200, t))
        p.db.update_task(t, not_before=now + 300, blocked_reason="waiting",
                         result=json.dumps({"status": "waiting", "retry_when": probe, "waiting_since": now - 3600}))
        ids[probe] = t
    raised = queuewait.scan(p, {"coordinator": {}, "budget": {}}, now, host)
    assert [f.split(":")[1] for f in raised] == [str(ids["ssh box true"])], raised
    rs = {r["task"]: r["rule"] for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"}
    assert rs == {ids[PR_PROBE]: "outside fact", ids["test -e /p/state/pr-comment-watch/o_r_1.merged"]: "outside fact",
                  ids["ssh box true"]: "queue:own"}


def test_a_blocked_task_with_a_start_when_or_start_after_is_anchored_and_the_daemon_releases_it(env):
    import json as _json
    from ttp import anchors
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    now = time.time()
    bare = _bl_task(p, "bare hold", "blocked", now)
    probe_t = _bl_task(p, "probe hold", "blocked", now)
    timed = _bl_task(p, "timed hold", "blocked", now)
    p.db.update_task(probe_t, labels=["start_when:test -e /nonexistent-ttp-probe", "start_why:waits on its probe"])
    p.db.update_task(timed, labels=[f"start_after:{now - 5}"])
    assert [t["id"] for t, _ in anchors.unanchored(p.db, now)] == [bare], "only the bare hold waits on nothing"
    # The time passes: requeued with its deferral cleared; the probe (no exit 0 yet) holds its task.
    d._release_deferred_holds(now)
    assert p.db.task(timed)["status"] == "queued" and "start_after" not in p.db.task(timed)["labels"]
    assert p.db.task(probe_t)["status"] == "blocked" and p.db.task(bare)["status"] == "blocked"
    # Its probe passes: requeued, no start_when left to hold it again.
    probe = "test -e /nonexistent-ttp-probe"
    if probe_t in d._probes:   # the first sweep started it: let it end, then give it a passing verdict
        d._probes[probe_t][0].wait(_load_scaled(60))
        d._probes.pop(probe_t, None)
    d._probe_rc[probe_t] = (0, now, probe)
    d._release_deferred_holds(now)
    t = p.db.task(probe_t)
    assert t["status"] == "queued" and "start_when" not in _json.dumps(t["labels"])
    assert p.db.q("SELECT id FROM events WHERE kind='hold_released' AND task=?", (probe_t,))


def test_a_dollar_cap_block_and_a_final_workspace_block_each_raise_one_queued_event(env):
    from ttp import worktree
    from ttp.daemon import Daemon
    p = make(env)
    p.set_config("worktree.create_retries", 0)
    d = Daemon(p.base)
    tid = p.db.add_task("stuck", "s", kind="code", tier="light", origin="user")
    d._workspace_failed(p.db.task(tid), worktree.WorkspaceStuck("gone"))
    ev = p.db.q("SELECT * FROM events WHERE kind='task_blocked' AND task=?", (tid,))
    assert p.db.task(tid)["status"] == "blocked" and len(ev) == 1 and ev[0]["status"] == "queued", ev
    assert "workspace: gone" in ev[0]["text"]


def _own_wait(p, now, probe, name, labels=(), data=None):
    """A queued task with an open own-queue wait for an hour on `probe`; returns (task id, its ledger rule)."""
    from ttp import blockledger as bl, queuewait
    t = _bl_task(p, name, "queued", now, priority=1)
    if labels:
        p.db.update_task(t, labels=list(labels))
    p.db.set_kv(queuewait.KV, {"open": {"k": {"task": t, "queue": "own", "since": now - 3600, "probe": probe,
                                              **(data or {})}}})
    return t, {r["task"]: r["rule"] for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue"}[t]


def test_block_ledger_a_wait_on_the_tasks_own_worktree_scratch_folder_or_coordinator_script_is_own_job(env):
    """A probe whose script or marker lives in the task's own worktree, scratch folder or a script its
    coordinator wrote for it (runs/coord-<id>-*) is the task's own work, not blockage; the same probe under
    another task's folder stays a queue wait."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    t, rule = _own_wait(p, now, "test -e /x/state/runs/99/a.rc || exit 1", "foreign")
    assert rule == "queue:own"
    own = _bl_task(p, "own folder", "queued", now, priority=1)
    state = Path(p.db.path).parent
    for probe in (f"test -e {state.parent}/worktrees/t{own}/soak.rc || exit 1",
                  f"test -e {Path.home()}/t{own}/out/soak.rc || exit 1",
                  f"bash {state}/runs/coord-{own}-probe.sh",
                  f"test -e {state.parent}/worktrees/t{own + 1}/soak.rc || exit 1"):
        p.db.set_kv(queuewait.KV, {"open": {"k": {"task": own, "queue": "own", "since": now - 3600, "probe": probe}}})
        got = [r["rule"] for r in bl.rows(p.db, now - 7200, now) if r["source"] == "queue" and r["task"] == own]
        assert got == (["queue:own"] if probe.endswith(f"t{own + 1}/soak.rc || exit 1") else ["own job"]), (probe, got)


def test_block_ledger_a_wait_the_user_deferred_counts_no_blocked_time(env):
    """A wait whose start_why cites a user message is the user's own hold: it is no blocked time (WORK); the same
    probe held for a convenience reason, or for a safety rule, still counts."""
    from ttp import blockledger as bl
    p = make(env)
    now = time.time()
    probe = "ssh box true"
    out = {}
    for name, why in (("plain", "wait for the slot"), ("cited", "user msg #3499: wait for the model"),
                      ("safety", "safety: a lock held by another task")):
        t, rule = _own_wait(p, now, probe, name, labels=["start_when:" + probe, "start_why:" + why])
        out[name] = (rule, bl.window_share(p.db, now - 7200, now, [r for r in bl.rows(p.db, now - 7200, now)
                                           if r["source"] == "queue"])["blocked_min"])
    assert out["plain"][0] == "queue:own" and out["cited"] == ("user hold", 0) and out["safety"][0] == "safety hold"
    assert "user hold" in bl.WORK and "safety hold" not in bl.WORK
