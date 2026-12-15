# Queue-wait escalation tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects these
# tests under its name. Add new queuewait.py tests (detector, options, must-act settle, daily metric) here.
from __future__ import annotations

QW_CFG = {"coordinator": {"queue_wait_escalate_min": 30}, "budget": {"max_parallel_workers": 6}}


def _qw_host(p, now, mine_at, cap=4, queued=20, limit_set=False):
    """A fake host checks state: `cap` running (cap `cap`), `queued` queued, one of them task 7 of `p` (made
    here: a label of a task that is gone raises nothing)."""
    if not p.db.one("SELECT id FROM tasks WHERE id=7"):
        _qw_task7(p)
    q = [f"other task #{i} (run 1) ttp checks" for i in range(queued - 1)] + [f"{p.name} task #7 (run 3) ttp checks"]
    return {"limit": cap, "running": [f"other task #{90 + i} (run 1)" for i in range(cap)], "queued": q,
            "queued_at": [now - 600] * (queued - 1) + [mine_at], "priority": [], "urgent": [], "parked": [],
            "limit_set": limit_set}


def _qw_task7(p):
    while (tid := p.db.add_task(f"t{len(p.db.q('SELECT id FROM tasks'))}", "s", kind="code")) < 7:
        pass
    return tid


def _qw_events(p, status=None):
    return p.db.q("SELECT * FROM events WHERE kind='queue_wait'" + (f" AND status='{status}'" if status else "")
                  + " ORDER BY id")


def test_queue_wait_fires_on_a_full_checks_queue_with_options_then_clears(env):
    """Criterion: '4 running (cap 4), 20 queued' with a task of this project queued 40 min raises one must-act
    item naming the queue, cap, occupancy, holders and options; the same mark never raises twice; an end
    of the wait settles it and the daily metric counts it."""
    from ttp import mustact, alerts, queuewait
    p = make(env)
    now = time.time()
    host = _qw_host(p, now, now - 40 * 60)
    assert queuewait.scan(p, QW_CFG, now - 15 * 60, host) == []   # 25 min: under the threshold
    fps = queuewait.scan(p, QW_CFG, now, host, cores=64)
    assert len(fps) == 1 and queuewait.scan(p, QW_CFG, now + 60, host, cores=64) == []
    ev = _qw_events(p)[0]
    assert ev["kind"] in mustact.KINDS and ev["task"] == 7
    assert ev["severity"] == "normal" and alerts.rides_along(ev)   # every host slot taken: host-held
    t = ev["text"]
    assert "qwait-7-checks" in t and "41 min" in t and "4 running (cap 4), 20 queued" in t, t   # as of the rescan
    assert "other task #90" in t and "raise the host-wide checks cap from 4 to 6 (host limit 8)" in t, t
    assert "spill" not in t   # no check host is listed: no spill route
    assert "qwait-7-checks" in mustact.block(p.db, [ev["id"]])
    assert queuewait.scan(p, QW_CFG, now + 120, {}) == []
    assert _qw_events(p, "queued") == []   # the wait ended: its open item is settled
    line = queuewait.daily_line(p.db, QW_CFG, now + 120)
    assert line.startswith("queue_wait_over: 1 queue wait(s) over 30 min") and "checks 1" in line
    assert "no unblock action" in line


def test_queue_wait_options_leave_out_forbidden_routes(env):
    """A cap someone set is never offered for raising; a device the user paused leaves no option and
    the user is told once; a user's own task is never offered for cancelling."""
    from ttp import queuewait
    from ttp.db import PAUSED_RESOURCES_KEY
    p = make(env)
    now = time.time()
    queuewait.scan(p, QW_CFG, now, _qw_host(p, now, now - 40 * 60, limit_set=True), cores=64)
    assert "raise the host-wide checks cap" not in _qw_events(p)[0]["text"]
    tid = p.db.add_task("dev run", "s", kind="work", origin="user")
    p.db.update_task(tid, not_before=now + 600, result=json.dumps(
        {"status": "waiting", "retry_when": "ttp lock --probe dev0", "waiting_since": now - 50 * 60}))
    p.db.set_kv(PAUSED_RESOURCES_KEY, {"dev0": {"by": "user", "reason": "hold", "since": now}})
    w = {"task": tid, "queue": "device", "res": "dev0", "since": now - 3000}
    assert queuewait.options(p.db, w, QW_CFG, p.db.paused_resources(), {"dev0", "dev1"}) == []
    p.db.set_kv(PAUSED_RESOURCES_KEY, {})
    opts = queuewait.options(p.db, w, QW_CFG, {}, {"dev0", "dev1"})
    assert any("dev1" in o for o in opts) and not any("cancel" in o for o in opts), opts
    p.db.set_kv(PAUSED_RESOURCES_KEY, {"dev0": {"by": "user", "reason": "hold", "since": now}})
    told = lambda: p.db.q("SELECT id FROM messages WHERE direction='out' AND text LIKE '%only you can clear%'")  # noqa: E731
    queuewait.scan(p, QW_CFG, now, {}, {"dev0", "dev1"})
    queuewait.scan(p, QW_CFG, now + 31 * 60, {}, {"dev0", "dev1"})
    assert len(told()) == 1
    assert any(f"qwait-{tid}-device" in e["text"] for e in _qw_events(p))


def test_queue_wait_settle_records_an_act_or_raises_again_once_the_wait_doubles(env):
    """No acting action (a plain reply to every chat counts not): no immediate re-wake, nor at the next
    30-minute mark; the wait doubling since the raise (40 to 80 min) raises it again. A config_set or a reply
    naming the key settles it for this wait."""
    from ttp import mustact, queuewait
    p = make(env)
    now = time.time()
    host = _qw_host(p, now, now - 40 * 60)
    queuewait.scan(p, QW_CFG, now, host)
    ev = _qw_events(p)[0]
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    mustact.settle(p, [ev["id"]], [{"type": "reply", "chat": "all", "text": "ok"}], [0], now)
    assert not p.db.q("SELECT id FROM events WHERE kind='must_act_rewake'")
    assert queuewait.scan(p, QW_CFG, now + 5 * 60, host) == []
    assert queuewait.scan(p, QW_CFG, now + 31 * 60, host) == []   # the next mark: same cause, not doubled
    assert len(queuewait.scan(p, QW_CFG, now + 40 * 60, host)) == 1   # 80 min: doubled
    assert queuewait.scan(p, QW_CFG, now + 41 * 60, host) == []
    ev2 = _qw_events(p)[-1]
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev2["id"],))
    act = {"type": "reply", "chat": "all", "text": "qwait-7-checks: held by the host checks cap, a safety cap"}
    mustact.settle(p, [ev2["id"]], [act], [0], now + 42 * 60)
    assert queuewait.scan(p, QW_CFG, now + 200 * 60, host) == []
    line = queuewait.daily_line(p.db, QW_CFG, now + 200 * 60)
    assert "median 52" in line and "0 with none" in line, line
    it = {"key": "qwait-7-checks", "chat": "all", "tasks": [7], "kind": mustact.QUEUE_KIND}
    assert mustact.acted(it, [{"type": "config_set", "key": "x", "value": 1}], [0]) == "config_set"
    assert mustact.acted(it, [{"type": "notify", "text": "busy"}], [0]) is None
    assert mustact.acted(it, [{"type": "task_update", "id": 7, "priority": 1}], [0])


def test_queue_wait_covers_worker_slots_and_polled_checks(env):
    """A ready task never started while every worker slot is taken, and a worker polling its own detached
    checks, each raise one item; a task whose checks hold a running slot does not."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    busy = p.db.add_task("busy", "s", kind="code")
    p.db.update_task(busy, status="running")
    p.db.x("INSERT INTO runs(task,role,started,status) VALUES(?,?,?,'running')", (busy, "worker", now - 3600))
    ready = p.db.add_task("ready", "s", kind="code")
    p.db.x("UPDATE tasks SET created=? WHERE id=?", (now - 45 * 60, ready))
    poll = p.db.add_task("poll", "s", kind="code")
    p.db.update_task(poll, not_before=now + 300, blocked_reason="next try 12:00", result=json.dumps(
        {"status": "waiting", "retry_when": f"ttp checks --result {_qw_slot_wait(p)}", "waiting_since": now - 35 * 60}))
    cfg = {**QW_CFG, "budget": {"max_parallel_workers": 1}}
    full = {"limit": 4, "running": [f"other task #{i} (run 1)" for i in range(4)], "queued": ["other task #9 (run 1)"]}
    got = {(w["task"], w["queue"]) for w in queuewait.collect(p, cfg, now, full)}
    assert (ready, "workers") in got and (poll, "checks") in got, got
    host = {"running": [f"{p.name} task #{poll} (run 2) ttp checks"], "limit": 4, "queued": ["other task #9 (run 1)"]}
    assert (poll, "checks") not in {(w["task"], w["queue"]) for w in queuewait.collect(p, cfg, now, host)}
    assert len(queuewait.scan(p, cfg, now, full)) == 2


def test_a_deflake_task_waits_in_the_workers_queue_only_from_its_not_before(env):
    """The time a deferred task is held (a deflake task's next-day not_before) is no queue wait: no item
    before it, and once it passes the wait counts from not_before, not from when the task was made."""
    from ttp import gatejudge, queuewait
    p = make(env)
    now = time.time()
    busy = p.db.add_task("busy", "s", kind="code")
    p.db.update_task(busy, status="running")
    p.db.x("INSERT INTO runs(task,role,started,status) VALUES(?,?,?,'running')", (busy, "worker", now - 3600))
    (tid,) = gatejudge.deflake(p.db, ["tests/test_m.py::test_a"], {"head": "f" * 40, "check": "pytest"}, now)
    p.db.x("UPDATE tasks SET created=? WHERE id=?", (now - 3 * 3600, tid))
    assert p.db.task(tid)["not_before"] > now
    cfg = {**QW_CFG, "budget": {"max_parallel_workers": 1}}
    assert tid not in {w["task"] for w in queuewait.collect(p, cfg, now, None)}
    assert queuewait.scan(p, cfg, now, None) == []
    nb = now - 45 * 60   # its day began 45 minutes ago
    p.db.update_task(tid, not_before=nb)
    got = [w for w in queuewait.collect(p, cfg, now, None) if w["task"] == tid]
    assert [(w["queue"], w["since"]) for w in got] == [("workers", nb)], got


def _qw_slot_wait(p, rc=False, slot=True, pid=None):
    """A run dir whose detached checks wait for a host-wide slot: checks.pid naming a live process (this
    one, or `pid`), checks-slot.wait, and checks.rc only when `rc` (its checks finished)."""
    from ttp import cli
    from ttp.runner import proc_start
    d = p.state / "runs" / f"qw-{len(list((p.state / 'runs').glob('qw-*'))) if (p.state / 'runs').exists() else 0}"
    d.mkdir(parents=True, exist_ok=True)
    pid = os.getpid() if pid is None else pid
    (d / cli.CHECKS_PID).write_text(json.dumps({"pid": pid, "started": proc_start(pid) or "gone"}))
    if slot:
        (d / cli.CHECKS_SLOT_WAIT).write_text("{}")
    if rc:
        (d / cli.CHECKS_RC).write_text("0\n")
    return d


def test_queue_wait_checks_needs_an_open_task_with_a_live_slot_wait_and_a_nonempty_queue(env):
    """A false '#N has waited 99 min on the checks queue: 3 running (cap 4), 0 queued' (#7815: done, its
    checks long finished, the holders another project's). A checks wait is raised only for an open task
    with a live wait record (its checks queued or waiting for a slot) while the host queue has someone
    waiting: a done task, a run whose checks finished, ran or died, and a queue with 0 queued raise nothing;
    a real wait still raises one."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    full = {"limit": 4, "running": [f"other task #{i} (run 1)" for i in range(3)], "queued": ["other task #9 (run 1)"]}
    empty = {**full, "queued": []}

    def wait(name, run_dir, status=None):
        tid = p.db.add_task(name, "s", kind="code")
        p.db.update_task(tid, not_before=now + 300, blocked_reason="waiting for checks; its probe says not yet" + NT,
                         result=json.dumps({"status": "waiting", "retry_when": f"ttp checks --result {run_dir}",
                                            "waiting_since": now - 99 * 60}))
        if status:
            p.db.update_task(tid, status=status)
        return tid

    def got(host):
        return {w["task"] for w in queuewait.collect(p, QW_CFG, now, host) if w["queue"] == "checks"}

    real = wait("real", _qw_slot_wait(p))
    done = wait("done", _qw_slot_wait(p), "done")
    gone = wait("cancelled", _qw_slot_wait(p), "cancelled")
    finished = wait("finished", _qw_slot_wait(p, rc=True))
    running = wait("running", _qw_slot_wait(p, slot=False))
    dead = wait("dead", _qw_slot_wait(p, pid=2 ** 22 + 7))
    nodir = wait("nodir", p.state / "runs" / "absent")
    assert got(full) == {real}, got(full)
    assert got(empty) == set(), "0 queued on the host: no checks slot to wait for"
    queuewait.scan(p, QW_CFG, now, empty)
    assert _qw_events(p) == []
    queuewait.scan(p, QW_CFG, now, full)
    assert [e["text"].split(":", 1)[0] for e in _qw_events(p)] == [f"qwait-{real}-checks"], _qw_events(p)
    assert {done, gone, finished, running, dead, nodir}.isdisjoint(got(full))


NT = "; next try 07:10 PST"   # the tail the daemon puts on every waiting task's reason (daemon.py, sweepskip.NEXT_TRY)


@pytest.mark.parametrize("probe,reason,want", [
    ("ttp checks --result /r/1", "waiting for checks (ttp checks: queued for a host-wide checks slot (pid 9))" + NT,
     ("checks", "")),
    ("ttp checks --result /r/1", "waiting for checks; its probe says not yet" + NT, ("checks", "")),
    ("", "waiting for ttp checks: queued for a host-wide checks slot" + NT, ("checks", "")),
    ("ttp checks --result /r/1", "waiting for checks (ttp checks: running (pid 9))" + NT, None),
    ("ttp push --result /r/m", "waiting for the push; next try Fri 07:10 PST", ("push", "")),
    ("ttp push --result /r/m", "waiting for the push; next try 2026-12-03 07:10 PST", ("push", "")),   # a week out: dated
    ("ttp lock --probe dev0", "waiting for dev0 held by #5" + NT, ("device", "dev0")),
    ("ttp lock --probe 'build-dir'", "waiting for build-dir" + NT, ("lock", "build-dir")),
    ("ttp devq status 3", "waiting for the device run" + NT, ("device", "")),
    ("ttp pool-wait --check x", "waiting for a Slurm node" + NT, ("pool", "")),
    ("", "waiting for CPU admission on the host" + NT, ("cpu", "")),
    ("ttp detach --check /r/job", "waiting for the build" + NT, None),
    ("echo ttp checks", "waiting for checks" + NT, None),
    ("landed:#12", "waiting for landed:#12" + NT, None),
    ("ttp ci --repo o/r --branch b", "waiting for ttp ci on o/r" + NT, None),
    ("ttp ack-wait probe --from proj-b --hash ab12", "waiting for proj-b's reply" + NT, None),
    ("ttp notify --check true", "waiting for the user's sign-in" + NT, None),
    ("", "waiting for the user" + NT, None),
])
def test_queue_wait_classifies_each_queue(probe, reason, want):
    """The daemon's real reasons: its '; next try' tail never makes a wait a checks wait; the probe decides
    first; a worker's running checks are no queue wait."""
    from ttp import queuewait
    assert queuewait.classify(probe, reason, {"dev0"}) == want


def test_queue_wait_raises_an_urgent_own_wait_at_the_configured_mark_and_on_a_user_held_resource(env):
    """An urgent task waiting on its own probe (a smoke, a cluster job) no queue explains is raised at the
    configured mark, naming its probe's last words and resources; a routine one is not; a resource a user pause
    holds raises it at once, with routes around it."""
    from ttp import progress, queuewait
    p = make(env)
    now = time.time()

    def waiting(title, spec, mins, labels=None):
        tid = p.db.add_task(title, spec, kind="code")
        p.db.update_task(tid, not_before=now + 300, blocked_reason="waiting for its smoke job" + NT,
                         labels=json.dumps(labels or []),
                         result=json.dumps({"status": "waiting", "retry_when": "sh probe.sh",
                                            "waiting_since": now - mins * 60}))
        progress.note_probe(p.db, tid, "sh probe.sh", 1, "smoke job PENDING (Resources)", now=now - 60)
        return tid

    early = waiting("early", "urgent: user asked", 10)
    late = waiting("late", "urgent: user asked", 40, ["resource:boxA"])
    waiting("routine", "s", 50)
    assert len(queuewait.scan(p, QW_CFG, now, {"limit": 0, "running": [], "queued": []})) == 1
    ev = _qw_events(p)
    assert len(ev) == 1 and f"qwait-{late}-own" in ev[0]["text"] and "PENDING (Resources)" in ev[0]["text"]
    assert "boxA" in ev[0]["text"] and "beside the review" in ev[0]["text"]
    p.db.set_kv("paused_resources", {"boxB": {"reason": "hold", "since": now, "by": "user"}})
    p.db.update_task(early, labels=json.dumps(["resource:boxB"]))
    assert queuewait.scan(p, QW_CFG, now + 1, {"limit": 0, "running": [], "queued": []})
    held = [e for e in _qw_events(p) if f"qwait-{early}-own" in e["text"]]
    assert held and "held by a user pause: boxB" in held[0]["text"]


def _qw_own_detached(p, now, title, rc, reason, probe=None, probe_at=None, minutes=40):
    from ttp import progress
    probe = probe or f"ttp detach --check /runs/{title.replace(' ', '-')}.rc"
    tid = p.db.add_task(title, "urgent: user asked", kind="code")
    p.db.update_task(tid, not_before=now + 300, blocked_reason="waiting for its detached job" + NT,
                     result=json.dumps({"status": "waiting", "retry_when": probe,
                                        "waiting_since": now - minutes * 60}))
    progress.note_probe(p.db, tid, probe, rc, reason, now=probe_at or now - 60)
    return tid


def test_queue_wait_a_live_own_detached_job_is_quiet_but_a_dead_job_error_or_deadline_raises(env, monkeypatch):
    """A running detached job needs no queue-wait wake; its end, a failed step or a deadline probe does."""
    from ttp import detach, queuewait
    p = make(env)
    now = time.time()
    states = {"live": "running", "dead": "lost", "error": "running", "diagnostic": "running",
              "zero": "running", "stale": "lost", "held": "running", "queued": "queued", "unknown": "lost",
              "truncated": "running", "relative": "running"}
    seen = []
    monkeypatch.setattr(detach, "state", lambda rc: seen.append(rc) or (states.get(rc.stem, "lost"), ""))
    monkeypatch.setattr(detach, "step_failures", lambda rc: [{"reason": "row failed"}] if rc.stem == "error" else [])
    live = _qw_own_detached(p, now, "live", 1, "job: running (pid 42)")
    dead = _qw_own_detached(p, now, "dead", 4, "job: gone without an exit code")
    error = _qw_own_detached(p, now, "error", 1, "job: running; 1 failed step, last at noon: row failed")
    deadline = _qw_own_detached(p, now, "deadline", 1, "job: running (pid 42)",
                                'ttp detach --check /runs/job.rc || test "$(date +%s)" -ge 123')
    _qw_own_detached(p, now, "diagnostic", 1, "job: running; failed step counter unavailable")
    _qw_own_detached(p, now, "zero", 1, "job: running; 0 failed steps, last at noon: none")
    stale = _qw_own_detached(p, now, "stale", 4, "job: gone without an exit code", probe_at=now - 50 * 60)
    held = _qw_own_detached(p, now, "held", 1, "job: running (pid 42)")
    relative = _qw_own_detached(p, now, "relative", 1, "relative: running", "ttp detach --check relative.rc")
    assigned = _qw_own_detached(p, now, "assigned", 1, "relative: running",
                                "RC=relative.rc; ttp detach --check $RC")
    (p.root / "relative.rc").write_text("")
    p.db.update_task(held, labels=json.dumps(["resource:boxA"]))
    p.db.set_kv("paused_resources", {"boxA": {"reason": "hold", "since": now, "by": "user"}})
    raised = queuewait.scan(p, QW_CFG, now, {"limit": 0, "running": [], "queued": []})
    raised += queuewait.scan(p, QW_CFG, now + 1, {"limit": 0, "running": [], "queued": []})
    tasks = {json.loads(e["data"])["must_act"]["tasks"][0] for e in _qw_events(p)}
    assert tasks == {dead, error, deadline, stale, held}
    assert {live, relative, assigned}.isdisjoint(tasks) and len(raised) == 5
    assert p.root / "relative.rc" in seen
    for name, want in (("queued", False), ("unknown", False), ("truncated", True)):
        probe = f"ttp detach --check /runs/{name}.rc"
        state = {"probe": probe, "rc": 1, "last": now}
        assert queuewait._live_own_job(probe, state, now - 60) is want
    probe = "ttp detach --check /runs/job.rc"
    assert queuewait.own_job(probe)
    assert not queuewait._live_own_job(probe, {"probe": "sh other", "rc": 1, "last": now}, now - 60)
    hand = {"status": "waiting", "retry_when": "ttp detach --check /runs/live.rc", "waiting_since": now + 60}
    p.db.update_task(live, result=json.dumps(hand))
    assert queuewait.scan(p, QW_CFG, now + 120, {}) == []
    assert live not in {json.loads(e["data"])["must_act"]["tasks"][0] for e in _qw_events(p)}
    for rc in (1, 75, 255):
        probe = "ttp detach --check /runs/live.rc"
        assert queuewait._live_own_job(probe, {"probe": probe, "rc": rc, "last": now}, now - 60)


def test_queue_wait_an_urgent_own_wait_uses_the_configured_escalation_mark(env, monkeypatch):
    """An urgent own wait uses the default merged mark and a project's configured mark."""
    from ttp import progress, project, queuewait
    assert "URGENT_OWN_MIN" not in vars(queuewait)
    p = make(env)
    now = time.time()
    tid = p.db.add_task("own", "urgent: user asked", kind="code")
    hand = {"status": "waiting", "retry_when": "sh probe.sh", "waiting_since": now - 20 * 60}
    p.db.update_task(tid, not_before=now + 300, result=json.dumps(hand))
    progress.note_probe(p.db, tid, "sh probe.sh", 1, "still waiting", now=now - 60)
    cfg = project.deep_merge(project.DEFAULT_CONFIG, {})
    assert queuewait.scan(p, cfg, now, {}) == []
    hand["waiting_since"] = now - 30 * 60
    p.db.update_task(tid, result=json.dumps(hand))
    assert len(queuewait.scan(p, cfg, now + 60, {})) == 1
    p.db.x("DELETE FROM events")
    p.db.set_kv(queuewait.KV, {})
    cfg = project.deep_merge(cfg, {"coordinator": {"queue_wait_escalate_min": 45}})
    hand["waiting_since"] = now - 40 * 60
    p.db.update_task(tid, result=json.dumps(hand))
    assert queuewait.scan(p, cfg, now + 120, {}) == []
    hand["waiting_since"] = now - 50 * 60
    p.db.update_task(tid, result=json.dumps(hand))
    assert len(queuewait.scan(p, cfg, now + 180, {})) == 1
    p.db.update_task(tid, status="done")
    p.db.x("DELETE FROM events")
    p.db.set_kv(queuewait.KV, {})
    _, producer = _qw_landing(p, now, "failed", 3600, monkeypatch)
    raised = queuewait.scan(p, cfg, now, {})
    assert len(raised) == 1 and f"qwait-{producer}-producer" in _qw_events(p)[0]["text"]


def test_queue_wait_a_live_own_job_keeps_the_episode_across_a_reworded_rewait(env, monkeypatch):
    """A wake and reworded probe keep a raised legacy episode and its doubling schedule."""
    from ttp import blockledger, detach, progress, queuewait
    p = make(env)
    now = time.time()
    mode = {"job": "lost", "reworded": "lost"}
    monkeypatch.setattr(detach, "state", lambda rc: (mode.get(rc.stem, "lost"), ""))
    monkeypatch.setattr(detach, "step_failures", lambda rc: [])
    tid = _qw_own_detached(p, now, "job", 4, "job: gone without an exit code", minutes=10)
    cfg = {"coordinator": {"queue_wait_escalate_min": 15}}
    assert queuewait.scan(p, cfg, now, {}) == [] and _qw_events(p) == []
    assert not [r for r in blockledger.rows(p.db, now - 3600, now + 60) if r["source"] == "queue"]
    pending_line = queuewait.daily_line(p.db, cfg, now + 20 * 60)
    assert len(queuewait.scan(p, cfg, now + 10 * 60, {})) == 1
    assert [r for r in blockledger.rows(p.db, now - 3600, now + 11 * 60) if r["source"] == "queue"]
    p.db.update_task(tid, status="running", result=json.dumps({"status": "done"}))
    p.db.x("INSERT INTO runs(task,role,started,ended,status) VALUES(?,?,?,?,?)",
           (tid, "worker", now + 11 * 60, now + 11 * 60 + 20, "done"))
    assert queuewait.scan(p, cfg, now + 11 * 60 + 30, {}) == []
    st = p.db.kv(queuewait.KV)
    st["open"][f"{tid}:own"].pop("probe")   # a raised episode recorded before probes were kept
    p.db.set_kv(queuewait.KV, st)
    reworded = "ttp detach --check /runs/reworded.rc"
    hand = {"status": "waiting", "retry_when": reworded, "waiting_since": now + 15 * 60}
    p.db.update_task(tid, status="queued", result=json.dumps(hand))
    assert queuewait.scan(p, cfg, now + 15 * 60, {}) == []
    rec = p.db.kv(queuewait.KV)["open"][f"{tid}:own"]
    assert rec["since"] == now - 10 * 60 and rec["raise"]["n"] == 1
    assert rec["probe"] == reworded and p.db.kv(queuewait.KV)["hist"] == []
    mode["reworded"] = "running"
    hand["waiting_since"] = now + 16 * 60
    p.db.update_task(tid, result=json.dumps(hand))
    progress.note_probe(p.db, tid, reworded, 1, "job: running", now=now + 16 * 60)
    assert queuewait.scan(p, cfg, now + 16 * 60, {}) == []
    mode["reworded"] = "lost"
    hand["waiting_since"] = now + 17 * 60
    p.db.update_task(tid, result=json.dumps(hand))
    progress.note_probe(p.db, tid, reworded, 4, "job: gone without an exit code", now=now + 17 * 60)
    assert queuewait.scan(p, cfg, now + 17 * 60, {}) == []
    p.db.x("UPDATE events SET status='handled' WHERE kind='queue_wait'")
    assert queuewait.scan(p, cfg, now + 29 * 60, {}) == []
    assert len(queuewait.scan(p, cfg, now + 30 * 60, {})) == 1
    rec = p.db.kv(queuewait.KV)["open"][f"{tid}:own"]
    assert rec["since"] == now - 10 * 60 and rec["raise"]["n"] == 2
    assert pending_line.startswith("queue_wait_over: no queue wait")
    assert rec["probe"] == reworded and p.db.kv(queuewait.KV)["hist"] == []


def test_queue_wait_a_producer_keeps_the_episode_across_a_wake_run(env, monkeypatch):
    """A producer wake and re-wait also keeps the original doubling schedule."""
    from ttp import progress, queuewait
    p = make(env)
    now = time.time()
    prod, tid = _qw_landing(p, now, "failed", 3600, monkeypatch)
    cfg = {"coordinator": {}}
    assert len(queuewait.scan(p, cfg, now, {})) == 1
    p.db.update_task(tid, status="running")
    p.db.x("INSERT INTO runs(task,role,started,ended,status) VALUES(?,?,?,?,?)",
           (tid, "worker", now + 30, now + 50, "done"))
    assert queuewait.scan(p, cfg, now + 60, {}) == []
    p.db.update_task(tid, status="queued")
    probe = f"landed:#{prod}"
    progress.note_probe(p.db, tid, probe, 1, f"producer #{prod} failed", now=now + 5 * 60)
    assert queuewait.scan(p, cfg, now + 5 * 60, {}) == []
    progress.note_probe(p.db, tid, probe, 1, f"producer #{prod} failed", now=now + 39 * 60)
    p.db.x("UPDATE events SET status='handled' WHERE kind='queue_wait'")
    assert len(queuewait.scan(p, cfg, now + 40 * 60, {})) == 1
    rec = p.db.kv(queuewait.KV)["open"][f"{tid}:producer"]
    assert rec["since"] == now - 40 * 60 and rec["raise"]["n"] == 2


def test_queue_wait_a_parked_acted_episode_stays_settled(env):
    """Reopening a parked episode does not revive an item whose action already settled it."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    tid = _qw_own_detached(p, now, "job", 4, "job: gone without an exit code")
    assert len(queuewait.scan(p, {"coordinator": {}}, now, {})) == 1
    ev = _qw_events(p, "queued")[0]
    st = p.db.kv(queuewait.KV)
    rec = st["open"][f"{tid}:own"]
    rec["acted"], rec["parked"] = "task_update", ev["id"]
    p.db.set_kv(queuewait.KV, st)
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    assert queuewait.scan(p, {"coordinator": {}}, now + 60, {}) == []
    assert _qw_events(p, "queued") == []


def test_queue_wait_skips_running_checks_and_finished_tasks(env):
    """A worker whose own checks run (cap 0: the host view lists none) waits on no queue; a done or
    cancelled task whose label is still in the host queue raises nothing, so no option names it."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    run = p.db.add_task("run", "s", kind="code")
    p.db.update_task(run, not_before=now + 300, blocked_reason="waiting for checks (ttp checks: running (pid 9))" + NT,
                     result=json.dumps({"status": "waiting", "retry_when": "ttp checks --result /tmp/x",
                                        "waiting_since": now - 40 * 60}))
    assert queuewait.collect(p, QW_CFG, now, {"limit": 0, "running": [], "queued": []}) == []
    gone = p.db.add_task("gone", "s", kind="code")
    p.db.update_task(gone, status="done")
    host = {"limit": 4, "running": [], "queued": [f"{p.name} task #{gone} (run 1)"], "queued_at": [now - 3600]}
    assert queuewait.collect(p, QW_CFG, now, host) == [] and queuewait.scan(p, QW_CFG, now, host) == []


def test_queue_wait_folds_into_an_active_mute_with_an_open_owner(env):
    """A throughput-class mute of the host-wide checks slot whose owner task is open raises no item for
    any checks wait; once the owner is done, or the mute ends, the item is raised."""
    from ttp import queuewait, screen
    p = make(env)
    now = time.time()
    assert _qw_task7(p) == 7
    fix = p.db.add_task("fix the checks slot", "s", kind="code")
    p.db.set_kv(screen.MUTES_KEY, [{"source": "wait_stale", "match": "host-wide checks slot", "below": "high",
                                    "why": f"fix queued as #{fix}", "since": now, "until": now + 3600, "count": 0,
                                    "throughput": {"owner": {"task": fix}, "max_h": 12}}])
    host = _qw_host(p, now, now - 40 * 60)
    assert queuewait.scan(p, QW_CFG, now, host, cores=64) == []
    p.db.update_task(fix, status="done")
    assert len(queuewait.scan(p, QW_CFG, now + 60, host, cores=64)) == 1
    p.db.x("UPDATE events SET status='handled' WHERE kind='queue_wait'")   # the turn handled it
    f2 = p.db.add_task("fix again", "s", kind="code")   # the wait doubling, with the mute ending instead of its owner
    p.db.set_kv(screen.MUTES_KEY, [{"source": "wait_stale", "match": "host-wide checks slot", "below": "high",
                                    "why": f"#{f2}", "since": now, "until": now + 35 * 60, "count": 0,
                                    "throughput": {"owner": {"task": f2}, "max_h": 12}}])
    assert queuewait.scan(p, QW_CFG, now + 34 * 60, host) == []   # 74 min, the mute holds
    assert queuewait.scan(p, QW_CFG, now + 36 * 60, host) == []   # mute over, 76 min: not doubled
    assert len(queuewait.scan(p, QW_CFG, now + 42 * 60, host)) == 1


def test_queue_wait_mute_matches_only_the_queue_and_the_task_itself(env):
    """A mute folds a wait only by the queue's own words or the waiting task's reason without task ids: a
    task-keyed mute of a holder ('#91' in the item's Holding list, or '#9' inside '#91') or of a task the
    reason names raises the item; a task-keyed mute of the waiting task itself folds only its own wait."""
    from ttp import queuewait, screen
    p = make(env)
    now = time.time()
    assert _qw_task7(p) == 7
    fix = p.db.add_task("fix", "s", kind="code")
    p.db.update_task(7, blocked_reason=f"checks queued behind #91 and #{fix}; next try 08:10 PST")

    def mute(match, source="progress"):
        p.db.set_kv(screen.MUTES_KEY, [{"source": source, "match": match, "below": "high", "why": f"#{fix}",
                                        "since": now, "until": now + 3600, "count": 0,
                                        "throughput": {"owner": {"task": fix}, "max_h": 12}}])
        p.db.x("DELETE FROM events WHERE kind='queue_wait'")
        p.db.set_kv(queuewait.KV, {})

    host = _qw_host(p, now, now - 40 * 60)
    assert "#91" in queuewait.text({**queuewait.collect(p, QW_CFG, now, host)[0]}, [], now)
    for m in ("#91", "#9", "probe:#91", f"#{fix}", "next try"):
        mute(m)
        assert len(queuewait.scan(p, QW_CFG, now, host, cores=64)) == 1, m
    mute("#7")
    assert queuewait.scan(p, QW_CFG, now, host, cores=64) == []
    mute("host-wide checks slot", "wait_stale")
    assert queuewait.scan(p, QW_CFG, now, host, cores=64) == []
    mute("#7")   # another task's wait on the same queue still raises under #7's mute
    b = p.db.add_task("b", "s", kind="code")
    host2 = {**host, "queued": host["queued"] + [f"{p.name} task #{b} (run 1)"],
             "queued_at": host["queued_at"] + [now - 41 * 60]}
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now, host2, cores=64)] == [str(b)]


def test_queue_wait_fix_owner_is_never_another_waiter_on_the_queue(env):
    """A task_update naming the key on another task waiting on the same queue (a priority bump of the queue
    head) owns no cause; on a task not waiting there it does."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    a, b, c = (p.db.add_task(x, "s", kind="code") for x in "abc")
    host = {"limit": 4, "running": [], "priority": [], "urgent": [], "parked": [],
            "queued": [f"{p.name} task #{a} (run 1)", f"{p.name} task #{b} (run 1)"], "queued_at": [now - 40 * 60] * 2}
    queuewait.scan(p, QW_CFG, now, host)
    ev = json.loads(_qw_events(p)[0]["data"])["must_act"]
    it = {"key": ev["key"], "tasks": ev["tasks"], "episode": ev["episode"]}
    other = b if ev["tasks"] == [a] else a
    assert queuewait.fix_owner(p.db, it, [{"type": "task_update", "id": other, "priority": 1,
                                           "note": it["key"]}], [0]) is None
    assert queuewait.fix_owner(p.db, it, [{"type": "task_update", "id": c, "note": it["key"]}], [0]) == c


def test_queue_wait_one_act_per_queue_cause(env):
    """An item acted on with a task_add naming its key makes that task the cause's owner: other tasks'
    waits on the same queue raise nothing while it is open, and again once it is done. A priority bump of
    the waiting task itself owns no cause."""
    from ttp import mustact, queuewait
    p = make(env)
    now = time.time()
    a, b = p.db.add_task("a", "s", kind="code"), p.db.add_task("b", "s", kind="code")
    host = {"limit": 4, "running": [], "priority": [], "urgent": [], "parked": [],
            "queued": [f"{p.name} task #{a} (run 1)"], "queued_at": [now - 40 * 60]}
    queuewait.scan(p, QW_CFG, now, host)
    ev = _qw_events(p)[0]
    k = f"qwait-{a}-checks"
    acts = [{"type": "task_add", "title": "spill checks", "spec": f"for {k}: spill them", "kind": "code"}]
    fix = p.db.add_task("spill checks", f"for {k}: spill them", kind="code")
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    mustact.settle(p, [ev["id"]], acts, [0], now)
    host2 = {**host, "queued": host["queued"] + [f"{p.name} task #{b} (run 1)"], "queued_at": [now - 40 * 60] * 2}
    assert queuewait.scan(p, QW_CFG, now + 60, host2) == []
    p.db.update_task(fix, status="done")
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 120, host2)] == [str(b)]
    it = {"key": k, "tasks": [a]}
    assert queuewait.fix_owner(p.db, it, [{"type": "task_update", "id": a, "priority": 1, "note": k}], [0]) is None


def test_queue_wait_rule_is_in_the_role_prompt_every_provider_reads():
    """The rule lives in coordinator.md, which the per-wake and the session coordinator of every provider read."""
    text = (RUNTIME.parent / "template" / "prompts" / "coordinator.md").read_text()
    assert "qwait-<task>-<queue>" in text and "safety rule that holds it" in text


def test_queue_wait_raises_at_most_three_a_scan_longest_first(env):
    """Five tasks of the project queued 40-80 min: the first scan raises the three longest waits, the next
    the other two; none twice."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    ids = [p.db.add_task(f"t{i}", "s", kind="code") for i in range(1, 6)]
    host = {"limit": 4, "running": [], "priority": [], "urgent": [], "parked": [],
            "queued": [f"{p.name} task #{i} (run 1)" for i in ids],
            "queued_at": [now - (40 + 10 * i) * 60 for i in range(1, 6)]}
    first = queuewait.scan(p, QW_CFG, now, host)
    assert [fp.split(":")[1] for fp in first] == [str(i) for i in ids[:1:-1]]
    assert sorted(fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 60, host)) == sorted(map(str, ids[:2]))
    assert queuewait.scan(p, QW_CFG, now + 120, host) == []


def test_queue_wait_offers_a_spill_host_only_when_it_can_take_checks_now(env):
    """#6883: a checks wait's item lists a spill host as an option only when it can take checks now (allowed,
    not paused, its lock not refused); with every spill host paused it lists none and names the pause."""
    from ttp import db as dbm
    from ttp import machines, queuewait
    p = make(env)
    now = time.time()
    hosts = ["check-host-a", "check-host-b"]
    p.charter_path.write_text("# Charter\n## Resources\n" + "".join(f"- {h}: a check host\n" for h in hosts))
    for h in hosts:
        machines.add(h)
    cfg = {**QW_CFG, "delivery": {"checks_spill_hosts": hosts}}
    host = _qw_host(p, now, now - 40 * 60)

    def item():
        p.db.x("DELETE FROM events WHERE kind='queue_wait'")
        p.db.set_kv(queuewait.KV, {})
        assert len(queuewait.scan(p, cfg, now, host, cores=64)) == 1
        return _qw_events(p)[0]["text"]

    t = item()
    assert "spill to an allowed check host (check-host-a, check-host-b)" in t and "No spill host" not in t, t
    p.db.set_kv(dbm.PAUSED_RESOURCES_KEY, {"check-host-a": {"reason": "user hold", "by": "user", "since": now}})
    t = item()
    assert "spill to an allowed check host (check-host-b)" in t, "a paused host is never offered"
    p.db.set_kv(dbm.PAUSED_RESOURCES_KEY, {h: {"reason": "user hold", "by": "user", "since": now} for h in hosts})
    t = item()
    assert "spill to" not in t, "no spill host can take checks: none is offered"
    assert "No spill host can take checks now (check-host-a: paused: user hold; check-host-b: paused: user hold)" in t, t
    assert "Options: (1)" in t, "the other options stay"
    p.db.set_kv(dbm.PAUSED_RESOURCES_KEY, {})
    w = {"task": 7, "queue": "checks", "since": now - 2400}
    assert not any("spill to" in o for o in queuewait.options(p.db, w, cfg, {})), "never offered unchecked"
    assert any("spill to" in o for o in queuewait.options(p.db, w, cfg, {}, spill=queuewait.spill_ready(p, cfg)))


def test_queue_wait_workers_counts_dispatch_live_slots_and_names_the_precheck_gate(env, monkeypatch):
    """#6939's false item: tasks still 'running' while parked on their own checks and another provider's live
    runs outnumber the cap, yet dispatch has a free slot on the waiting task's provider: no workers item. A
    review held by its daemon pre-checks waiting for a host slot raises a checks item, never a workers one.
    Only once the provider's own live runs fill its slots does the head of the line raise a workers item,
    naming those runs alone and no 'raise max_parallel_workers' when the cap is a budget gate's cut."""
    from ttp import daemon as dm, queuewait
    from ttp.cli import CHECKS_SLOT_WAIT
    p = make(env)
    p.set_config("budget.max_parallel_workers", 2)
    d = dm.Daemon(p.base)
    d.cfg = p.config()
    core, now = d.cfg.get("core_provider", "claude"), time.time()
    other = "codex" if core != "codex" else "claude"
    for i in range(4):   # parked on their own checks: status running, no live worker run
        p.db.update_task(p.db.add_task(f"parked {i}", "s", kind="code"), status="running")
    for i in range(3):   # another provider's live runs: its own slots
        t = p.db.add_task(f"other {i}", "s", kind="code", provider=other)
        p.db.update_task(t, status="running")
        p.db.x("INSERT INTO runs(task,role,started,status,provider) VALUES(?,?,?,'running',?)",
               (t, "worker", now - 3600, other))
    live = p.db.add_task("live", "s", kind="code")
    p.db.update_task(live, status="running")
    p.db.x("INSERT INTO runs(task,role,started,status,provider) VALUES(?,?,?,'running',?)",
           (live, "worker", now - 3600, core))
    code = p.db.add_task("c", "s", kind="code")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (code,))
    out = p.state / dm.PRECHECKS_DIR / f"t{code}-ab12cd34ef56"
    out.mkdir(parents=True)
    (out / CHECKS_SLOT_WAIT).write_text(json.dumps({"since": now - 50 * 60, "pid": 1}))
    rev = p.db.add_task("review", "r", kind="review", priority=1, labels=[dm.PRECHECK_LABEL + out.name])
    ready = p.db.add_task("ready", "s", kind="code")
    p.db.x("UPDATE tasks SET created=? WHERE id IN (?,?)", (now - 50 * 60, rev, ready))
    monkeypatch.setattr(d, "_precheck_holds", lambda t, now: t["id"] == rev)
    cfg = {**QW_CFG, "budget": {"max_parallel_workers": 2}}
    slot = {"limit": 4, "running": [f"other task #{i} (run 1)" for i in range(4)], "queued": [f"{p.name} {out.name}"]}
    assert queuewait.collect(p, cfg, now, {}, hold=d._queue_hold(now)) == [], "0 queued on the host: no slot wait"
    got = {(w["task"], w["queue"]) for w in queuewait.collect(p, cfg, now, slot, hold=d._queue_hold(now))}
    assert got == {(rev, "checks")}, got   # 1 live run of 2 on its provider: dispatch starts `ready`
    assert {(w["task"], w["queue"]) for w in queuewait.collect(p, cfg, now, {})} == {(rev, "workers")}, \
        "the plain count (4 runs on two providers against 2) is the false item the hold removes"
    full = p.db.add_task("full", "s", kind="code")
    p.db.update_task(full, status="running")
    p.db.x("INSERT INTO runs(task,role,started,status,provider) VALUES(?,?,?,'running',?)",
           (full, "worker", now - 60, core))
    w = {x["queue"]: x for x in queuewait.collect(p, cfg, now, slot, hold=d._queue_hold(now))}
    assert set(w) == {"checks", "workers"} and w["workers"]["task"] == ready and w["workers"]["cap"] == 2, w
    assert sorted(w["workers"]["running"]) == sorted(f"{p.name} task #{t} (priority 3)" for t in (live, full)), w
    assert queuewait.options(p.db, {**w["workers"], "cap_why": "4 configured; the budget gate allows 2"},
                             {"budget": {"max_parallel_workers": 4}}, {}, cores=64)[0].startswith("cut the stale")
    opts = queuewait.options(p.db, w["workers"], cfg, {}, cores=64)
    assert "raise budget.max_parallel_workers from 2 to 3" in opts[0], opts
    import dataclasses
    from ttp import budget as bud
    gate = bud.evaluate(p.db, d.cfg, core, bud.plan_windows(p.db))
    monkeypatch.setitem(d.gates, core, dataclasses.replace(gate, allow_new_work=False))
    got = {(x["task"], x["queue"]) for x in queuewait.collect(p, cfg, now, slot, hold=d._queue_hold(now))}
    assert got == {(rev, "checks")}, f"the spend gate holds it, not the slots: {got}"
    monkeypatch.setitem(d.gates, core, gate)
    from ttp import checkcap
    monkeypatch.setattr(checkcap, "state", lambda: {"limit": 4, "running": [], "queued": slot["queued"], "parked": []})
    d.cfg.setdefault("coordinator", {})["queue_wait_escalate_min"] = 30
    d.check_queue_waits(every_s=0)   # the daemon's own scan passes its dispatch hold
    assert {(e["task"], json.loads(e["data"])["must_act"]["key"]) for e in _qw_events(p)} == \
        {(rev, f"qwait-{rev}-checks"), (ready, f"qwait-{ready}-workers")}


def test_a_ready_task_its_own_lock_holds_is_no_workers_wait_and_the_line_moves_on(env, monkeypatch):
    """A ready task that full slots and a lock (its own detached job's, under a plain run label) both hold
    would not start on a free slot: it books no workers wait, and the next ready task is the head of the line."""
    from ttp import daemon as dm, queuewait
    p = make(env)
    p.set_config("budget.max_parallel_workers", 1)
    d = dm.Daemon(p.base)
    d.cfg = p.config()
    core, now = d.cfg.get("core_provider", "claude"), time.time()
    live = p.db.add_task("live", "s", kind="code")
    p.db.update_task(live, status="running")
    p.db.x("INSERT INTO runs(task,role,started,status,provider) VALUES(?,?,?,'running',?)",
           (live, "worker", now - 3600, core))
    boxed = p.db.add_task("boxed", "s", kind="code", priority=1, labels=["resource:box-a"])
    after = p.db.add_task("after", "s", kind="code")
    real = d._resource_hold
    monkeypatch.setattr(d, "_resource_hold", lambda t, reserve=False: {
        "kind": "lock", "resource": "box-a", "holders": [{"label": f"task #{boxed} (run 9)", "alive": True}]}
        if t["id"] == boxed else real(t, reserve))
    cfg = {**QW_CFG, "budget": {"max_parallel_workers": 1}}
    got = [(w["task"], w["queue"]) for w in queuewait.collect(p, cfg, now, {}, hold=d._queue_hold(now))]
    assert got == [(after, "workers")], got


def test_queue_wait_item_shows_the_holders_when_read_not_when_raised(env):
    """#6957: an item raised before a slot changes hands is rewritten while unread, so a later read names the
    new holder and occupancy, not the one that let go; an acted item's wait ending still settles it."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    host = _qw_host(p, now, now - 40 * 60)
    assert len(queuewait.scan(p, QW_CFG, now, host, cores=64)) == 1
    assert "other task #90" in _qw_events(p, "queued")[0]["text"]
    later = {**host, "running": ["other task #500 (run 9)"]}
    assert queuewait.scan(p, QW_CFG, now + 120, later, cores=64) == []   # no new item: the open one is rewritten
    evs = _qw_events(p)
    assert len(evs) == 1 and evs[0]["status"] == "queued", evs
    t = evs[0]["text"]
    assert "other task #500" in t and "other task #90" not in t and "1 running (cap 4)" in t and "42 min" in t, t
    f = json.loads(evs[0]["data"])[queuewait.FOLD]   # NEW EVENTS folds by this data: it is rewritten too
    assert "other task #500" in f["ctx"] and "other task #90" not in f["ctx"] and "42 min" in f["item"], f


def test_queue_wait_start_flip_keeps_one_episode_and_a_short_gap_does_not_end_it(env):
    """The checks queue's queued_at and the hand-off's waiting_since name the same wait 60 s apart: a scan
    seeing only one of them never reopens the episode or raises again. A gap under GRACE_S parks the unread
    item and revives it when the wait shows again; a gap past it ends the episode and settles the item."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    tid = p.db.add_task("t", "s", kind="code")
    p.db.update_task(tid, not_before=now + 600)
    # a live slot wait (fa747ad2a): its run's checks wait for a host slot, while the host queue has someone waiting
    hand = {"status": "waiting", "retry_when": f"ttp checks --result {_qw_slot_wait(p)}",
            "waiting_since": now - 40 * 60}
    q = {"limit": 4, "running": [], "priority": [], "urgent": [], "parked": [],
         "queued": [f"{p.name} task #{tid} (run 1)"], "queued_at": [now - 39 * 60]}
    other = {"limit": 4, "running": [], "queued": ["other task #9 (run 1)"]}   # not this task's queue entry
    p.db.update_task(tid, result=json.dumps(hand))
    assert len(queuewait.scan(p, QW_CFG, now, other)) == 1   # the hand-off's start
    p.db.update_task(tid, result=json.dumps({"status": "waiting"}))
    for i in range(1, 6):   # only the queue's start, 60 s later, then the hand-off's again
        p.db.update_task(tid, result=json.dumps(hand if i % 2 == 0 else {"status": "waiting"}))
        assert queuewait.scan(p, QW_CFG, now + i * 60, q) == []
    st = p.db.kv(queuewait.KV)
    assert list(st["open"]) == [f"{tid}:checks"] and st["open"][f"{tid}:checks"]["since"] == now - 40 * 60
    assert len(_qw_events(p, "queued")) == 1 and not st.get("hist")
    p.db.update_task(tid, result=json.dumps({"status": "waiting"}))
    queuewait.scan(p, QW_CFG, now + 11 * 60, {})   # gone for a while: its unread item is parked
    assert _qw_events(p, "queued") == [] and f"{tid}:checks" in p.db.kv(queuewait.KV)["open"]
    assert queuewait.scan(p, QW_CFG, now + 20 * 60, q) == []   # back within the grace: no new raise
    assert len(_qw_events(p, "queued")) == 1 and len(_qw_events(p)) == 1
    queuewait.scan(p, QW_CFG, now + 21 * 60, {})
    queuewait.scan(p, QW_CFG, now + 20 * 60 + queuewait.GRACE_S + 1, {})   # past the grace: ended
    st = p.db.kv(queuewait.KV)
    assert st["open"] == {} and len(st["hist"]) == 1 and _qw_events(p, "queued") == []


def test_queue_wait_a_later_episode_of_the_same_task_and_queue_is_raised(env):
    """An episode that ended past GRACE_S leaves its fingerprints in events: a later wait of the same task
    on the same queue opens a new episode and raises under its own fingerprint, not the ended one's."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    tid = p.db.add_task("dev run", "s", kind="work", origin="user")
    wait = lambda t: p.db.update_task(tid, not_before=t + 600, result=json.dumps(   # noqa: E731
        {"status": "waiting", "retry_when": "ttp lock --probe dev0", "waiting_since": t - 40 * 60}))
    wait(now)
    first = queuewait.scan(p, QW_CFG, now, {}, {"dev0"})
    assert len(first) == 1
    p.db.update_task(tid, result=json.dumps({"status": "waiting"}))
    queuewait.scan(p, QW_CFG, now + 60, {}, {"dev0"})
    later = now + 60 + queuewait.GRACE_S + 1
    queuewait.scan(p, QW_CFG, later, {}, {"dev0"})   # past the grace: the first episode ended
    assert p.db.kv(queuewait.KV)["open"] == {}
    wait(later + 3600)
    second = queuewait.scan(p, QW_CFG, later + 3600, {}, {"dev0"})
    assert len(second) == 1 and second != first
    (rec,) = p.db.kv(queuewait.KV)["open"].values()
    assert rec["raise"]["n"] == 1 and len(_qw_events(p)) == 2


def test_queue_wait_raises_again_only_on_a_changed_cause_or_a_doubled_wait(env):
    """Same cause: no raise at the next marks; the options running out (a user pause) is a new cause; a wait
    that doubles since its last raise is raised again."""
    from ttp import queuewait
    from ttp.db import PAUSED_RESOURCES_KEY
    p = make(env)
    now = time.time()
    tid = p.db.add_task("dev run", "s", kind="work", origin="user")
    p.db.update_task(tid, priority=1, not_before=now + 600, result=json.dumps(
        {"status": "waiting", "retry_when": "ttp lock --probe dev0", "waiting_since": now - 40 * 60}))
    seen = lambda t: [e for e in _qw_events(p) if e["ts"] == t]   # noqa: E731
    handle = lambda: p.db.x("UPDATE events SET status='handled' WHERE kind='queue_wait'")   # noqa: E731
    assert len(queuewait.scan(p, QW_CFG, now, {}, {"dev0", "dev1"})) == 1
    assert seen(now)[0]["severity"] == "high"   # not a checks wait: no ride-along
    handle()
    assert queuewait.scan(p, QW_CFG, now + 31 * 60, {}, {"dev0", "dev1"}) == []
    p.db.set_kv(PAUSED_RESOURCES_KEY, {"dev0": {"by": "user", "reason": "hold", "since": now}})
    assert len(queuewait.scan(p, QW_CFG, now + 32 * 60, {}, {"dev0", "dev1"})) == 1   # no option left now
    handle()
    assert queuewait.scan(p, QW_CFG, now + 60 * 60, {}, {"dev0", "dev1"}) == []   # 100 min: under 2 x 72
    fps = queuewait.scan(p, QW_CFG, now + 105 * 60, {}, {"dev0", "dev1"})   # 145 min: doubled
    assert [fp.rsplit(":", 1)[1] for fp in fps] == ["3"]


def test_queue_wait_checks_wait_with_a_free_slot_is_not_host_held(env):
    """A checks wait while a host slot is free is no host hold: it is raised high and starts a turn; with
    every slot taken it is raised at normal and rides along."""
    from ttp import alerts, queuewait
    p = make(env)
    now = time.time()
    tid = p.db.add_task("t", "s", kind="code")
    lab = [f"{p.name} task #{tid} (run 1)"]
    free = {"limit": 4, "running": ["other task #1 (run 1)"], "priority": [], "urgent": [], "parked": [],
            "queued": lab, "queued_at": [now - 40 * 60]}
    queuewait.scan(p, QW_CFG, now, free)
    ev = _qw_events(p)[0]
    assert ev["severity"] == "high" and not alerts.rides_along(ev)
    assert not queuewait.host_held({"queue": "checks", "cap": 4, "running": ["a"]})
    assert queuewait.host_held({"queue": "checks", "cap": 4, "running": ["a"] * 4})
    assert queuewait.host_held({"queue": "checks", "cap": None, "running": []})
    assert not queuewait.host_held({"queue": "push", "cap": 1, "running": ["a"]})


def test_queue_wait_old_episode_key_carries_over_without_a_raise(env):
    """An open episode recorded under the old `<task>:<queue>:<since>` key merges into the new key and adopts
    the current cause without a raise; an act recorded on the old key still lands."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    host = _qw_host(p, now, now - 40 * 60)
    old = f"7:checks:{now - 40 * 60:.0f}"
    p.db.set_kv(queuewait.KV, {"open": {old: {"task": 7, "queue": "checks", "res": "", "since": now - 40 * 60,
                                              "acted": None}}})
    assert queuewait.scan(p, QW_CFG, now, host) == []
    assert list(p.db.kv(queuewait.KV)["open"]) == ["7:checks"]
    queuewait.record_act(p.db, old, now + 60)
    assert p.db.kv(queuewait.KV)["open"]["7:checks"]["acted"] == now + 60

def test_queue_wait_raise_carries_fold_data(env):
    """Each raise's data carries the parts NEW EVENTS folds by queue (coordinator.fold_events): the key, the
    options and the queue's state; the event text is the item, the queue, the state and the numbered options."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    host = _qw_host(p, now, now - 40 * 60)
    assert len(queuewait.scan(p, QW_CFG, now, host, cores=64)) == 1
    first = _qw_events(p)[0]
    f = json.loads(first["data"])[queuewait.FOLD]
    assert f["group"] == "the checks queue" and f["item"] == "qwait-7-checks: #7 has waited 40 min", f
    assert f["ctx"].startswith("4 running (cap 4), 20 queued. Holding: other task #90"), f
    assert any("raise the host-wide checks cap from 4 to 6" in o for o in f["opts"]), f
    assert first["text"].startswith(f"{f['item']} on the checks queue: {f['ctx']} Options: (1) "), first["text"]


def test_queue_wait_counts_a_detached_push_lock_holder_and_raises_nothing_while_it_lives(env):
    """A `ttp push --detach` never writes push_queue: it holds the branch push lock and runs a marker.
    The push wait counts the lock's live holder (step, minutes held) and the other running markers, and
    raises nothing while the holder lives within its limit; a dead holder (lock free) or an overdue one
    still raises, naming who holds it."""
    from ttp import locks, push, queuewait
    assert queuewait.PUSH_HOLD_LIMIT_S == push.CHECK_LIMIT_FLOOR_S
    p = make(env)
    now = time.time()
    tid = p.db.add_task("review", "s", kind="review")
    p.db.update_task(tid, not_before=now + 600, result=json.dumps(
        {"status": "waiting", "retry_when": "ttp push --result /r/m", "waiting_since": now - 40 * 60}))
    assert p.db.q("SELECT id FROM push_queue") == []
    paths = push.lock_paths(p, "origin", "team/feature")
    held = []
    try:
        f = locks.try_take(paths, "task #41 (run 9)", "ttp push")   # as push.take labels it
        held.append(f)
        push.Steps(f).go("checks")
        folder = p.state / push.DETACHED
        folder.mkdir(parents=True, exist_ok=True)
        for rid, task in (("m-holder", 41), ("m-wait", 42)):
            marker = folder / f"{rid}.json"
            log = marker.with_suffix(".log")
            log.write_text(f"ttp push: waiting up to 1831 s for push:origin/team/feature (held by task #41)\n"
                           if task == 42 else "ttp push: running the checks\n")
            marker.write_text(json.dumps({"id": rid, "status": "running", "task": task, "log": str(log),
                                          "target": "origin/team/feature",
                                          "pid": os.getpid() if task == 41 else 999999}))
            held.append(locks.try_take([push._run_lock(marker)], f"task #{task}", "ttp push --detach"))
        info = queuewait._holders(p.db, p, "push", "", QW_CFG, now)
        assert info.pop("live") is True and len(info["running"]) == 1, info
        assert "task #41" in info["running"][0] and "step checks" in info["running"][0], info
        assert len(info["queued"]) == 1 and "task #42" in info["queued"][0] \
            and "waiting up to 1831 s" in info["queued"][0], info
        assert [w for w in queuewait.collect(p, QW_CFG, now) if w["queue"] == "push"] == []
        queuewait.scan(p, QW_CFG, now)
        assert _qw_events(p) == [], "no wait raised behind a live push in its turn"
        # Held past its limit: overdue, raised, and the text names the holder.
        later = now + queuewait.PUSH_HOLD_LIMIT_S + 60
        queuewait.scan(p, QW_CFG, later)
        ev = _qw_events(p)
        assert len(ev) == 1 and "1 running (cap 1)" in ev[0]["text"] and "task #41" in ev[0]["text"] \
            and "Holding: none seen" not in ev[0]["text"], ev
        locks.relabel(f, {"since": "garbled"})
        info = queuewait._holders(p.db, p, "push", "", QW_CFG, now)
        assert not info.get("live") and len(info["running"]) == 1, "an unreadable start is never within its limit"
    finally:
        for f in held:
            f.close()
    # Its pid gone, the lock is free: nothing holds it, so the wait is raised as before.
    info = queuewait._holders(p.db, p, "push", "", QW_CFG, now)
    assert not info.get("live") and info["running"] == [] and info["queued"] == [], info
    assert [w["task"] for w in queuewait.collect(p, QW_CFG, now) if w["queue"] == "push"] == [tid]


def test_a_push_batch_holding_its_branch_and_run_locks_is_a_holder_not_a_waiter(env):
    from ttp import locks, push, queuewait
    p = make(env)
    now = time.time()
    bid = "batch-20261111-080135-1"
    held = []
    try:
        held.append(locks.try_take(push.lock_paths(p, "origin", "team/feature"), f"push batch {bid}", "the push queue"))
        folder = p.state / push.DETACHED
        folder.mkdir(parents=True, exist_ok=True)
        marker = folder / f"{bid}.json"
        log = marker.with_suffix(".log")
        log.write_text("ttp push: running the checks\n")
        marker.write_text(json.dumps({"id": bid, "kind": "batch", "status": "running", "log": str(log),
                                      "target": "origin/team/feature", "pid": None}))
        held.append(locks.try_take([push._run_lock(marker)], f"push batch {bid}", "the push queue"))
        info = queuewait._holders(p.db, p, "push", "", QW_CFG, now)
        assert len(info["running"]) == 1 and info["queued"] == [], info
    finally:
        for f in held:
            f.close()


def _qw_reset(p):
    from ttp import queuewait
    p.db.x("DELETE FROM events WHERE kind='queue_wait'")
    p.db.set_kv(queuewait.KV, {})


def _qw_answered(p, now, cap=4, depth=20):
    """Task a's routine checks wait raised and answered with a task_update naming its key (no fix owner);
    returns (a, b, host_of(tasks, cap, depth)): b is a second routine task."""
    from ttp import mustact, queuewait
    a, b = p.db.add_task("a", "s", kind="code"), p.db.add_task("b", "s", kind="code")

    def host_of(tasks, cap=cap, depth=depth, at=None):
        q = [f"other task #{900 + i} (run 1)" for i in range(depth - len(tasks))] + \
            [f"{p.name} task #{t} (run 1)" for t in tasks]
        return {"limit": cap, "running": [f"other task #{90 + i} (run 1)" for i in range(cap)], "priority": [],
                "urgent": [], "parked": [], "queued": q,
                "queued_at": [now - 600] * (depth - len(tasks)) + [at or now - 40 * 60] * len(tasks)}
    assert len(queuewait.scan(p, QW_CFG, now, host_of([a]))) == 1
    ev = _qw_events(p)[0]
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    mustact.settle(p, [ev["id"]], [{"type": "task_update", "id": a, "spec": f"qwait-{a}-checks: held by the cap"}],
                   [0], now)
    return a, b, host_of


def test_queue_wait_answer_covers_routine_waits_under_the_same_cause(env):
    """#7961: once the coordinator answered one routine wait's item, a second routine task waiting on the same
    queue under the same cause raises nothing; it is counted, and the queue's line names the count."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    a, b, host_of = _qw_answered(p, now)
    assert queuewait.scan(p, QW_CFG, now + 60, host_of([a, b])) == []
    rec = next(r for r in p.db.kv(queuewait.KV)["open"].values() if r["task"] == b)
    assert rec.get("covered") == f"qwait-{a}-checks"
    assert queuewait._covered_note(p.db.kv(queuewait.KV), {"task": a, "queue": "checks", "res": ""}).startswith(
        f"1 more wait(s) on this queue are covered by the answer to qwait-{a}-checks")
    queuewait.scan(p, QW_CFG, now + 120, {})
    assert "1 covered by an earlier answer" in queuewait.daily_line(p.db, QW_CFG, now + 120)


def test_queue_wait_answer_ends_when_its_cause_changes(env):
    """A cap change, a halved queue or a wait past three times the answered one raises the routine wait."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    a, b, host_of = _qw_answered(p, now)
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 60, host_of([a, b], cap=6))] == [str(b)]
    _qw_reset(p)
    a, b, host_of = _qw_answered(p, now)
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 60, host_of([a, b], depth=10))] == [str(b)]
    _qw_reset(p)
    a, b, host_of = _qw_answered(p, now)
    host = host_of([a, b])
    host["queued_at"][-1] = now - 130 * 60   # b has waited over 3x a's answered 40 min
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 60, host)] == [str(b)]


def test_queue_wait_answer_ends_when_a_spill_host_changes(env):
    """A spill host whose admission changed (here paused) is a new cause: the routine wait raises."""
    from ttp import db as dbm
    from ttp import machines, mustact, queuewait
    p = make(env)
    now = time.time()
    hosts = ["check-host-a", "check-host-b"]
    p.charter_path.write_text("# Charter\n## Resources\n" + "".join(f"- {h}: a check host\n" for h in hosts))
    for h in hosts:
        machines.add(h)
    cfg = {**QW_CFG, "delivery": {"checks_spill_hosts": hosts}}
    a, b = p.db.add_task("a", "s", kind="code"), p.db.add_task("b", "s", kind="code")
    host = {"limit": 4, "running": [f"other task #{90 + i} (run 1)" for i in range(4)], "priority": [], "urgent": [],
            "parked": [], "queued": [f"{p.name} task #{a} (run 1)", f"{p.name} task #{b} (run 1)"],
            "queued_at": [now - 40 * 60] * 2}
    assert len(queuewait.scan(p, cfg, now, {**host, "queued": host["queued"][:1], "queued_at": [now - 40 * 60]})) == 1
    ev = _qw_events(p)[0]
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    mustact.settle(p, [ev["id"]], [{"type": "reply", "chat": "all", "text": f"qwait-{a}-checks: held by the cap"}],
                   [0], now)
    assert queuewait.scan(p, cfg, now + 30, host) == []   # same spill hosts: covered
    p.db.set_kv(dbm.PAUSED_RESOURCES_KEY, {"check-host-a": {"reason": "user hold", "by": "user", "since": now}})
    assert [fp.split(":")[1] for fp in queuewait.scan(p, cfg, now + 60, host)] == [str(b)]


def test_queue_wait_answer_never_covers_an_urgent_or_owed_wait(env):
    """An urgent (priority 1 or an `urgent:` line) or user-ordered task keeps its own item under an answer."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    a, b, host_of = _qw_answered(p, now)
    p.db.update_task(b, priority=1)
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 60, host_of([a, b]))] == [str(b)]
    _qw_reset(p)
    a, b, host_of = _qw_answered(p, now)
    p.db.update_task(b, spec="urgent: the user is waiting")
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 60, host_of([a, b]))] == [str(b)]
    _qw_reset(p)
    a, b, host_of = _qw_answered(p, now)
    p.db.update_task(b, reply_chat="c1")
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, now + 60, host_of([a, b]))] == [str(b)]


def test_queue_wait_answered_key_stays_settled_across_a_new_episode(env):
    """#7961 (a key answered with a task_update and raised again 7 min later): the same task's wait coming back
    after its episode ended (GRACE_S with no sign of it) is a new episode, still covered by the answer while the
    cause holds; turned urgent, it raises."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    a, b, host_of = _qw_answered(p, now)
    gap = now + queuewait.GRACE_S + 60   # b keeps the queue held while a's wait is gone: a's episode ends
    assert queuewait.scan(p, QW_CFG, gap, host_of([b], at=now - 40 * 60)) == []
    assert not any(r["task"] == a for r in p.db.kv(queuewait.KV)["open"].values())
    both = host_of([a, b], at=now - 40 * 60 + 47)
    assert queuewait.scan(p, QW_CFG, gap + 60, both) == []
    p.db.update_task(a, priority=1)
    assert [fp.split(":")[1] for fp in queuewait.scan(p, QW_CFG, gap + 120, both)] == [str(a)]

def test_queue_wait_counts_from_the_checks_run_arrival_and_closes_when_the_run_starts(env):
    """#8438: marks counted from the worker's hand-off (300 over 30 min a day while checks to start was 0 min)
    and stayed open 30 min after the run started. A checks wait counts from its run's arrival (checks-slot.wait's
    since, as checks to start does): a run that started at once raises no mark however old its hand-off, one
    that waited 40 min raises one, and the mark closes the moment the slot is granted, with no grace."""
    from ttp import cli, queuewait
    p = make(env)
    now = time.time()
    full = {"limit": 4, "running": [f"other task #{i} (run 1)" for i in range(4)], "queued": ["other task #9 (run 1)"]}

    def wait(name, arrived):
        d = _qw_slot_wait(p)
        (d / cli.CHECKS_SLOT_WAIT).write_text(json.dumps({"since": arrived, "pid": os.getpid()}))
        tid = p.db.add_task(name, "s", kind="code")
        p.db.update_task(tid, not_before=now + 300, blocked_reason="waiting for checks; its probe says not yet" + NT,
                         result=json.dumps({"status": "waiting", "retry_when": f"ttp checks --result {d}",
                                            "waiting_since": now - 99 * 60}))
        return tid, d

    quick, _ = wait("quick", now - 60)
    slow, d = wait("slow", now - 40 * 60)
    got = {w["task"]: w["since"] for w in queuewait.collect(p, QW_CFG, now, full)}
    assert got == {quick: now - 60, slow: now - 40 * 60}, got
    queuewait.scan(p, QW_CFG, now, full)
    assert [e["text"].split(":", 1)[0] for e in _qw_events(p)] == [f"qwait-{slow}-checks"], _qw_events(p)
    assert set(p.db.kv(queuewait.KV)["open"]) == {f"{slow}:checks"}
    (d / cli.CHECKS_SLOT_WAIT).unlink()   # its slot granted: the run started
    queuewait.scan(p, QW_CFG, now + 60, full)
    st = p.db.kv(queuewait.KV)
    assert st["open"] == {} and [h["task"] for h in st["hist"]] == [slow], st
    assert st["hist"][0]["end"] - st["hist"][0]["since"] == 40 * 60, "closed when its run started, not 30 min on"


def test_queue_wait_skips_a_push_whose_own_run_holds_the_push_lock(env):
    """#8438: a task waiting on its own detached push while that push holds the branch push lock is a
    self-wait: no queue holds it, so no mark; another task's push waiting behind it still counts."""
    from ttp import locks, push, queuewait
    p = make(env)
    now = time.time()
    ids = []
    for name in ("self", "behind"):
        tid = p.db.add_task(name, "s", kind="review")
        p.db.update_task(tid, not_before=now + 600, result=json.dumps(
            {"status": "waiting", "retry_when": "ttp push --result /r/m", "waiting_since": now - 40 * 60}))
        ids.append(tid)
    f = locks.try_take(push.lock_paths(p, "origin", "team/feature"), f"task #{ids[0]} (run 2)", "ttp push")
    try:
        locks.relabel(f, {"since": now - 5 * 3600})   # overdue, so the wait behind it raises
        got = [w["task"] for w in queuewait.collect(p, QW_CFG, now) if w["queue"] == "push"]
        assert got == [ids[1]], got
    finally:
        f.close()


def _qw_landing(p, now, status, ends, monkeypatch):
    """An urgent task gated by `landed:#<producer>` past the escalation mark, and its producer in `status`
    whose estimated finish is `ends` seconds from now, or already overrun when negative (the estimate is pinned: it is not
    what these tests cover; a real one never ends before now, it flags `overrun`)."""
    from ttp import eta, progress
    prod = p.db.add_task("producer", "s", kind="code")
    p.db.x("UPDATE tasks SET status=? WHERE id=?", (status, prod))
    monkeypatch.setattr(eta, "estimate", lambda db, tid, now=None, **kw: {"end": now + max(ends, 0), "p90_end": now + max(ends, 0), "overrun": ends < 0}
                        if ends is not None else {"why": "no estimate"})
    tid = p.db.add_task("consumer", "urgent: user asked", kind="code")
    p.db.update_task(tid, labels=json.dumps([f"start_when:landed:#{prod}"]))
    progress.note_probe(p.db, tid, f"landed:#{prod}", 1, f"producer #{prod} {status}", now=now - 40 * 60)
    progress.note_probe(p.db, tid, f"landed:#{prod}", 1, f"producer #{prod} {status}", now=now - 60)
    return prod, tid


def _qw_landing_waits(p, now, tid):
    from ttp import queuewait
    return [w for w in queuewait.collect(p, {"coordinator": {}, "budget": {}}, now, {"limit": 0, "running": [], "queued": []})
            if w["task"] == tid]


def test_queue_wait_a_landing_gate_on_a_producer_on_schedule_is_a_dependency_not_an_own_wait(env, monkeypatch):
    """cells: landed-dep-class. A `landed:#<id>` start gate on a producer that is queued, running or in review
    within its conservative finish is a dependency in the blocked-time ledger and raises no own wait; any other
    probe of the same task keeps its own wait."""
    from ttp import blockledger as bl, queuewait
    p = make(env)
    now = time.time()
    for status in ("running", "queued", "review"):
        prod, tid = _qw_landing(p, now, status, 3600, monkeypatch)
        assert queuewait.landing_gate(p.db, p.db.task(tid), now) == "", status
        assert not _qw_landing_waits(p, now, tid), status
        assert bl._wait_rule({"probe": f"landed:#{prod}"}, "x") == ("dependency", f"needs #{prod}")
        assert not queuewait.scan(p, QW_CFG, now, {"limit": 0, "running": [], "queued": []}) and not _qw_events(p)
    other = p.db.add_task("other probe", "urgent: user asked", kind="code")
    p.db.update_task(other, labels=json.dumps(["start_when:sh probe.sh"]))
    from ttp import progress
    progress.note_probe(p.db, other, "sh probe.sh", 1, "not yet", now=now - 20 * 60)
    progress.note_probe(p.db, other, "sh probe.sh", 1, "not yet", now=now - 60)
    assert queuewait.landing_gate(p.db, p.db.task(other), now) is None
    assert [w["queue"] for w in _qw_landing_waits(p, now, other)] == ["own"]


def _qw_landing_pages_once(p, now, monkeypatch, cases):
    from ttp import blockledger as bl, queuewait
    for status, ends, word in cases:
        p.db.x("DELETE FROM events")
        prod, tid = _qw_landing(p, now, status, ends, monkeypatch)
        host = {"limit": 0, "running": [], "queued": []}
        assert len(queuewait.scan(p, QW_CFG, now, host)) == 1, status
        ev = [e for e in _qw_events(p) if f"qwait-{tid}-producer" in e["text"]]
        assert len(ev) == 1 and f"producer #{prod}" in ev[0]["text"] and word in ev[0]["text"], (status, ev)
        assert {r["rule"] for r in bl.rows(p.db, now - 7200, now + 60) if r["task"] == tid and r["source"] == "queue"} \
            == {"dependency"}, status
        assert not queuewait.scan(p, QW_CFG, now + 1, host), status
        assert len([e for e in _qw_events(p) if f"qwait-{tid}-producer" in e["text"]]) == 1, status
        p.db.x("UPDATE tasks SET status='cancelled' WHERE id IN (?,?)", (prod, tid))


def test_queue_wait_a_landing_gate_pages_once_when_its_producer_stopped(env, monkeypatch):
    """cells: landed-dep-page. A failed, cancelled or blocked producer, or one with no expected finish, raises one
    page naming the producer and its state; a rescan raises no second."""
    p = make(env)
    _qw_landing_pages_once(p, time.time(), monkeypatch, (("failed", 3600, "failed"), ("cancelled", 3600, "cancelled"),
                                                         ("blocked", 3600, "blocked"), ("queued", None, "no expected finish"),
                                                         ("running", None, "no expected finish")))


def test_queue_wait_a_landing_gate_pages_once_when_its_producer_ran_past_its_conservative_finish(env, monkeypatch):
    """cells: landed-dep-stalled. A producer still running past its conservative finish raises one page naming
    it; the daemon's urgent-start and urgent-wait checks raise nothing for a landing gate on a producer on schedule."""
    from ttp.daemon import Daemon
    p = make(env)
    now = time.time()
    _qw_landing_pages_once(p, now, monkeypatch, (("running", -60, "past its expected finish"),))
    p.db.x("DELETE FROM events")
    prod, tid = _qw_landing(p, now, "running", 3600, monkeypatch)
    p.db.update_task(tid, labels=json.dumps([f"start_when:landed:#{prod}", "resource:box-a"]))
    p.db.x("UPDATE tasks SET created=?, status='queued' WHERE id=?", (now - 3600, tid))
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    d.settling = lambda: False
    monkeypatch.setattr(time, "time", lambda: now)
    d._urgent_start_checked, d._slot_wait_checked = now - 60, now - 60
    d.check_urgent_start()
    d.check_slot_wait()
    assert not p.db.q("SELECT id FROM events WHERE task=? AND (fingerprint LIKE 'urgent_start:%' OR fingerprint LIKE 'slot_wait:%')", (tid,))


def test_queue_wait_a_stalled_landing_gate_keeps_the_daemons_page_when_queue_wait_pages_are_off(env, monkeypatch):
    """cells: landed-dep-page. The daemon's start-gate checks leave a stalled landing gate to queue-wait only while
    queue-wait pages; with them off the daemon's own page stays."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    prod, tid = _qw_landing(p, now, "failed", None, monkeypatch)
    t = p.db.task(tid)
    assert queuewait.owns_landing_gate(p.db, {"coordinator": {}}, t, now)
    assert not queuewait.owns_landing_gate(p.db, {"coordinator": {"queue_wait_escalate_min": 0}}, t, now)
    p.db.x("UPDATE tasks SET status='running' WHERE id=?", (prod,))
    monkeypatch.setattr("ttp.eta.estimate", lambda db, x, now=None, **kw: {"end": now + 60, "p90_end": now + 60, "overrun": False})
    assert queuewait.owns_landing_gate(p.db, {"coordinator": {"queue_wait_escalate_min": 0}}, p.db.task(tid), now)


def test_queue_wait_a_fix_on_one_producer_does_not_hold_back_the_page_of_another(env, monkeypatch):
    """cells: landed-dep-page. A page handled by acting on one producer is no fix of another urgent task's stalled
    producer; two stalled waits of the same queue and resource still share a cause."""
    from ttp import queuewait
    p = make(env)
    now = time.time()
    fixer = p.db.add_task("fixer", "s", kind="code")
    for queue, owned in (("producer", False), ("own", True)):
        st = {"open": {"k": {"queue": queue, "res": "", "owner": fixer}}, "hist": []}
        w = {"task": 99999, "queue": queue, "res": ""}
        assert (queuewait._cause_owner(p.db, st, w, now) == fixer) is owned, queue


def test_queue_wait_an_urgent_wait_on_its_own_live_detached_job_is_quiet(env):
    """An urgent task whose probe waits on its own live detached job is at work on it: no queue-wait event until
    the job ends. A probe on anything else still raises, even while a job of its own runs."""
    from ttp import progress, queuewait
    p = make(env)
    now = time.time()

    def waiting(title, probe):
        tid = p.db.add_task(title, "urgent: user asked", kind="code")
        p.db.update_task(tid, not_before=now + 300, blocked_reason="waiting for its smoke job" + NT,
                         result=json.dumps({"status": "waiting", "retry_when": probe,
                                            "waiting_since": now - 40 * 60}))
        progress.note_probe(p.db, tid, probe, 1, "smoke job PENDING (Resources)", now=now - 60)
        return tid

    own, other = waiting("own", "sh probe.sh"), waiting("other", "sh probe.sh")
    child, rc = _cc_detached_job(p, own)
    child2, _ = _cc_detached_job(p, other)
    probe = f"sh probe.sh {rc.parent}/soak.rc"
    p.db.update_task(own, result=json.dumps({**json.loads(p.db.task(own)["result"]), "retry_when": probe}))
    progress.note_probe(p.db, own, probe, 1, "smoke job PENDING (Resources)", now=now - 60)
    try:
        queuewait.scan(p, QW_CFG, now, {"limit": 0, "running": [], "queued": []})
        texts = [e["text"] for e in _qw_events(p)]
        assert any(f"qwait-{other}-own" in x for x in texts) and not any(f"qwait-{own}-own" in x for x in texts)
    finally:
        for c in (child, child2):
            c.kill()
            c.wait()
    queuewait.scan(p, QW_CFG, now + 1, {"limit": 0, "running": [], "queued": []})
    assert [e for e in _qw_events(p) if f"qwait-{own}-own" in e["text"]]


def test_daemon_settles_a_checks_spill_item_whose_process_is_gone_even_with_escalation_off(env):
    """A checks process killed without its cleanup leaves its held-host item queued: the daemon settles it once
    the owner is dead (or its pid is another process's), and keeps the item of a live owner, one of another PID
    namespace, one with no owner and any other queue-wait item, whatever coordinator.queue_wait_escalate_min is."""
    import subprocess
    from ttp import daemon as dm, locks
    p = make(env)
    p.set_config("coordinator.queue_wait_escalate_min", 0)
    gone = subprocess.Popen(["true"])
    gone.wait()
    live = locks._owner(os.getpid())

    def add(fp, owner, episode="checks-spill:1:1000"):
        p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task,data) VALUES(?,?,?,?,?,?,?,?,?)",
               (time.time(), "daemon", "queue_wait", fp, "normal", "t", "queued", None,
                json.dumps({"must_act": {"key": fp, "kind": "queue_wait", "episode": episode, "owner": owner}})))

    add("gone", {**live, "pid": gone.pid, "pid_start": None})
    add("reused", {**live, "pid_start": "Thu Jan  1 00:00:00 1970"})
    add("alive", live)
    add("foreign", {**live, "pid": gone.pid, "pidns": "pid:[1]"})
    add("none", None)
    add("other", {**live, "pid": gone.pid}, "checks:7:1000")
    d = dm.Daemon(p.base)
    d.cfg = p.config()
    d.check_queue_waits(every_s=0)
    left = {r["fingerprint"] for r in _qw_events(p, "queued")}
    assert left == {"alive", "foreign", "none", "other"}, left
