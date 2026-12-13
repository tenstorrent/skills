# Known, ready work not started (ttp/unstarted.py, Daemon.check_unstarted) and the coordinator's
# parked-work nudge. tests/test_tt_project_runtime.py runs this file in its own namespace (see
# _include_cases there): helpers, fixtures and imports come from that file.
from __future__ import annotations


def _unstarted_events(p, kind):
    return p.db.q("SELECT * FROM events WHERE kind=? ORDER BY id", (kind,))


def _ready_setup(env, monkeypatch):
    """A project with nothing else to do and a daemon; check(at) runs one ready check at `at`."""
    from ttp.daemon import Daemon
    p = make(env)
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    d.kicks = []   # dispatch kicks (Daemon._kick_dispatch) recorded, not run
    monkeypatch.setattr(d, "dispatch", lambda: d.kicks.append(time.time()))

    def check(at):
        monkeypatch.setattr(time, "time", lambda: at)
        d._unstarted_checked = at - 60
        d.check_unstarted()
        return _unstarted_events(p, "ready_not_started")
    return p, d, check


def test_a_daemon_restart_keeps_the_ready_wait_already_seen_and_a_long_silence_does_not(env, monkeypatch):
    p, d, check = _ready_setup(env, monkeypatch)
    tid = p.db.add_task("waiting work", "s", kind="work", tier="light", origin="coordinator", priority=3)
    start = time.time()
    check(start + 60)
    check(start + 120)
    first = d._ready_acc[tid]["first"]

    def restart(at):   # a new daemon process: no sightings in memory, the first check only settles
        for a in ("_ready_acc", "_unstarted_checked", "_unstarted_ready", "_unstarted_seen", "_unstarted_held"):
            d.__dict__.pop(a, None)
        monkeypatch.setattr(time, "time", lambda: at)
        d.check_unstarted()
        assert d._ready_acc.get(tid, {}).get("first") == first if at - start < 4000 else tid not in d._ready_acc
    restart(start + 125)
    check(start + 185)
    assert d._ready_acc[tid]["first"] == first and "daemon_gap" not in d._ready_acc[tid]["causes"]
    restart(start + 5000)   # the sightings are older than readywait.SAVED_S: dropped, the wait counts afresh
    check(start + 5060)
    assert d._ready_acc[tid]["first"] == start + 5060


def test_ready_not_started_after_10_min_and_2_min_at_priority_1_once_and_clears_on_start(env, monkeypatch):
    p, d, check = _ready_setup(env, monkeypatch)
    routine = p.db.add_task("routine work", "s", kind="work", tier="light", origin="coordinator", priority=3)
    urgent = p.db.add_task("urgent work", "s", kind="work", tier="light", origin="coordinator", priority=1)
    start = time.time()
    assert check(start + 60) == []
    got = check(start + 150)
    assert [(e["task"], e["fingerprint"]) for e in got] == [(urgent, f"ready_not_started:{urgent}:0")]
    assert "worker slot free; held by" in got[0]["text"] and f"#{urgent}" in got[0]["text"]
    assert len(check(start + 540)) == 1, "priority 3 waits its 10 minutes"
    got = check(start + 610)
    assert [e["task"] for e in got] == [urgent, routine]
    assert len(check(start + 900)) == 2, "one event per stay, never raised again"
    p.db.update_task(routine, status="running")
    check(start + 960)
    ev = p.db.one("SELECT status FROM events WHERE fingerprint=?", (f"ready_not_started:{routine}:0",))
    assert ev["status"] == "handled", "it clears once the task starts"
    assert _unstarted_events(p, "ready_backlog") == [], "free slots and no gate: the plain alarm, no backlog"


def _start_run(p, d, at, title="other work"):
    """A worker run of the core provider started at `at` for a task of its own (a slot turning over)."""
    tid = p.db.add_task(title, "s", kind="work", tier="light", origin="coordinator", priority=3)
    p.db.update_task(tid, status="running")
    p.db.x("INSERT INTO runs(task, role, provider, started, status) VALUES(?,?,?,?,?)",
           (tid, "worker", d.cfg.get("core_provider", "claude"), at, "running"))
    return tid


def test_ready_not_started_reports_a_backlog_while_more_tasks_are_ready_than_free_slots(env, monkeypatch):
    """Five ready tasks, three slots, runs starting as slots free: the queue drains. The late ones raise no
    alarm; one handled backlog record gives the queue depth, live runs and free slots. Once the backlog is
    gone the plain alarm is back, from when it drained."""
    p, d, check = _ready_setup(env, monkeypatch)
    p.set_config("budget.max_parallel_workers", 3)
    d.cfg = p.config()
    d.update_gates()
    ids = [p.db.add_task(f"queued work {i}", "s", kind="work", tier="light", origin="coordinator", priority=3)
           for i in range(5)]
    start = time.time()
    check(start + 60)
    _start_run(p, d, start + 650)
    assert check(start + 700) == [], "a backlog drains: no ready-not-started alarm"
    got = _unstarted_events(p, "ready_backlog")
    assert len(got) == 1 and got[0]["status"] == "handled" and got[0]["severity"] == "low"
    core = d.cfg.get("core_provider", "claude")
    assert f"5 ready on {core} (queue depth)" in got[0]["text"] and "1 run" in got[0]["text"]
    assert "2 free slots" in got[0]["text"] and "not a stall" in got[0]["text"]
    _start_run(p, d, start + 1300)
    assert check(start + 1400) == [] and len(_unstarted_events(p, "ready_backlog")) == 1, "one per episode"
    for tid in ids[:3]:
        p.db.update_task(tid, status="done")
    p.db.x("UPDATE runs SET status='done', ended=? WHERE status='running'", (start + 1450,))
    assert check(start + 1500) == [], "drained: each wait counts from here"
    assert [e["task"] for e in check(start + 2110)] == ids[3:], "no backlog, free slots: the plain alarm"
    assert "since" not in (p.db.kv("ready_backlog") or {}).get(core, {}), "the episode ended"


def test_ready_backlog_with_free_slots_and_no_start_is_a_stall(env, monkeypatch):
    """More ready than free slots, but a free slot left unused and no run started for READY_S: the queue is
    not draining, so the plain alarm is raised, naming the backlog; a fresh start mutes it again."""
    from ttp import unstarted
    p, d, check = _ready_setup(env, monkeypatch)
    p.set_config("budget.max_parallel_workers", 3)
    d.cfg = p.config()
    d.update_gates()
    ids = [p.db.add_task(f"queued work {i}", "s", kind="work", tier="light", origin="coordinator", priority=3)
           for i in range(5)]
    start = time.time()
    _start_run(p, d, start - 100)   # live, but started before the task's window
    check(start + 60)
    got = check(start + 60 + unstarted.READY_S + 10)
    assert [e["task"] for e in got] == ids, "free slots, nothing started: a stall"
    assert "does not explain it" in got[0]["text"] and "5 ready on" in got[0]["text"]
    assert _unstarted_events(p, "ready_backlog") == []
    _start_run(p, d, start + 700)
    assert [e["status"] for e in check(start + 720)] == ["handled"] * 5, "draining again: the alarms clear"
    assert len(_unstarted_events(p, "ready_backlog")) == 1


def test_ready_not_started_names_the_backlog_a_red_spend_gate_left_until_it_drains(env, monkeypatch):
    """A red gate holds three tasks (its own alert). Once it clears, tasks still waiting while runs start
    name when it cleared and why it held, not an unexplained stall; with free slots and no start since it
    cleared, the plain alarm; once the gate cleared long ago, the plain alarm too."""
    from ttp import budget as bud
    from ttp import unstarted
    p, d, check = _ready_setup(env, monkeypatch)
    ids = [p.db.add_task(f"queued work {i}", "s", kind="work", tier="light", origin="coordinator", priority=3)
           for i in range(3)]
    green = dict(d.gates)
    d.gates = {prov: bud.Gate(provider=prov, level="red", max_parallel=0, allow_new_work=False,
                              cause="no new work at red: global daily cap reached") for prov in green}
    start = time.time()
    _start_run(p, d, start + 2990)   # before the gate cleared: no sign the queue drains after it
    assert check(start + 60) == [] and check(start + 3000) == [], "the red gate has its own alert"
    core = d.cfg.get("core_provider", "claude")
    assert (p.db.kv("ready_backlog") or {})[core]["stopped"] is True
    d.gates = green
    assert check(start + 3060) == []
    got = check(start + 3700)
    assert [e["task"] for e in got] == ids, "free slots and no start since the gate cleared: a stall"
    assert "or since the gate cleared" in got[0]["text"]
    assert _unstarted_events(p, "ready_backlog") == []
    _start_run(p, d, start + 3710)
    assert [e["status"] for e in check(start + 3720)] == ["handled"] * 3, "the queue the gate left drains"
    got = _unstarted_events(p, "ready_backlog")
    assert len(got) == 1, got
    assert f"3 ready on {core} (queue depth)" in got[0]["text"] and "4 free slots" in got[0]["text"]
    assert "the spend gate cleared at" in got[0]["text"] and "global daily cap reached" in got[0]["text"]
    later = start + 3060 + unstarted.BACKLOG_S + 60
    p.db.x("UPDATE runs SET status='done', ended=? WHERE status='running'", (later - 10,))
    check(later)
    assert "since" not in (p.db.kv("ready_backlog") or {}).get(core, {}), "the gate cleared long ago: no backlog"
    assert len(_unstarted_events(p, "ready_backlog")) == 1


def test_ready_not_started_waits_for_one_dispatch_pass_after_the_spend_gate_that_held_it_cleared(env, monkeypatch):
    """Tasks a red gate held past their ready time, seen by a daemon that restarted as it cleared (so
    their wait counts from when they became ready): in the few minutes after the clear, no
    ready_not_started wakes the coordinator until a dispatch pass that began after the clear has had its
    chance to start them; after such a pass, or once unstarted.CLEARED_WAIT_S passed, the alarm is raised."""
    from ttp import budget as bud
    from ttp import unstarted
    p, d, check = _ready_setup(env, monkeypatch)
    ids = [p.db.add_task(f"queued work {i}", "s", kind="work", tier="light", origin="coordinator", priority=3)
           for i in range(2)]
    green = dict(d.gates)
    d.gates = {prov: bud.Gate(provider=prov, level="red", max_parallel=0, allow_new_work=False,
                              cause="no new work at red: global daily cap reached") for prov in green}
    start = time.time()
    d._dispatch_pass_at = start + 2900   # a pass while the gate was still red
    assert check(start + 60) == [] and check(start + 3000) == [], "the red gate has its own alert"
    d.gates = green
    cleared = start + 3060
    assert check(cleared) == [], "just cleared: no dispatch pass since"
    d._unstarted_seen, d._unstarted_held, d._unstarted_ready = {}, set(), None   # a restarted daemon
    assert check(cleared + 120) == [], "still no dispatch pass since the clear"
    d._dispatch_pass_at = cleared + 150  # the pass after the clear ran and left them waiting
    got = check(cleared + 180)
    assert [e["task"] for e in got] == ids, "a pass had its chance: the alarm"
    # Without a pass, the wait ends after CLEARED_WAIT_S.
    p.db.x("DELETE FROM events WHERE kind='ready_not_started'")
    d._dispatch_pass_at = start
    assert check(cleared + unstarted.CLEARED_WAIT_S - 30) == []
    assert [e["task"] for e in check(cleared + unstarted.CLEARED_WAIT_S + 30)] == ids


def test_ready_backlog_never_hides_deadline_work(env, monkeypatch):
    """An urgent p1 task in a queue deeper than its free slots keeps its alarm: deadline work is no backlog."""
    p, d, check = _ready_setup(env, monkeypatch)
    p.set_config("budget.max_parallel_workers", 1)
    d.cfg = p.config()
    d.update_gates()
    for i in range(2):
        p.db.add_task(f"queued work {i}", "s", kind="work", tier="light", origin="coordinator", priority=3)
    hot = p.db.add_task("urgent: user-ordered fix", "urgent: the user asked for it now", kind="work",
                        tier="light", origin="user", priority=1)
    start = time.time()
    check(start + 30)
    got = check(start + 700)
    assert hot in [e["task"] for e in got], got


def test_ready_not_started_leaves_out_paused_resources_and_full_slots(env, monkeypatch):
    from ttp.db import PAUSED_RESOURCES_KEY
    p, d, check = _ready_setup(env, monkeypatch)
    p.db.set_kv(PAUSED_RESOURCES_KEY, {"dev-x": {"reason": "hold", "by": "coordinator", "since": 1}})
    p.db.add_task("needs the paused box", "s", kind="work", tier="light", origin="coordinator",
                  priority=1, labels=["resource:dev-x"])
    start = time.time()
    assert check(start + 900) == [], "a paused resource has its own alert"
    p.db.set_kv(PAUSED_RESOURCES_KEY, {})
    p.set_config("budget.max_parallel_workers", 1)
    d.cfg = p.config()
    d.update_gates()
    busy = p.db.add_task("holds the slot", "s", kind="work", tier="light", origin="coordinator", priority=3)
    p.db.update_task(busy, status="running")
    for prov in {g for g in d.gates} | {"claude"}:
        p.db.x("INSERT INTO runs(task, role, provider, started, status) VALUES(?,?,?,?,?)",
               (busy, "worker", prov, start, "running"))
    assert check(start + 1800) == [], "every slot taken: worker_slots' lane, not this check"


def _sent_back_review(p, start):
    """A p1 review whose run ended at `start` and whose approved head then waited in the push queue."""
    tid = p.db.add_task("review a change", "s", kind="review", tier="standard", origin="coordinator", priority=1)
    p.db.x("UPDATE tasks SET created=?, status='pushing' WHERE id=?", (start - 600, tid))
    p.db.x("INSERT INTO runs(task, role, provider, started, ended, status) VALUES(?,?,?,?,?,?)",
           (tid, "reviewer", "claude", start - 300, start, "ok"))
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, created, updated) VALUES(?,?,?,?,?,?,?)",
           (tid, "work-branch", "abc123", "push-branch", "approved", start, start))
    return tid


def _send_back(p, tid, at, monkeypatch):
    """The push queue sends the head back with a conflict at `at` (pushq._requeue, as _settle does)."""
    from ttp import pushq
    monkeypatch.setattr(time, "time", lambda: at)
    p.db.x("UPDATE push_queue SET status='conflict', updated=? WHERE task=?", (at, tid))
    pushq._requeue(p.db, p.db.task(tid), "push conflict: work-branch conflicts with push-branch")


def test_ready_not_started_counts_a_review_the_push_queue_sent_back_from_its_requeue(env, monkeypatch):
    """Hours in 'pushing' are no wait for a worker: a review sent back by the push queue is ready from
    then, not from its last run's end, while the daemon runs and after a restart alike."""
    p, d, check = _ready_setup(env, monkeypatch)
    start = time.time()
    tid = _sent_back_review(p, start)
    assert check(start + 60) == []
    assert check(start + 10200) == [], "it waits in the push queue: not ready"
    _send_back(p, tid, start + 10230, monkeypatch)
    assert p.db.task(tid)["status"] == "queued"
    assert check(start + 10240) == [], "sent back 10 s ago: its next tick starts it"
    got = check(start + 10380)
    assert [e["task"] for e in got] == [tid] and "ready 2 min" in got[0]["text"]

    p.db.x("DELETE FROM events")   # a daemon restart: no earlier check, only the records
    other = _sent_back_review(p, start)
    _send_back(p, other, start + 10230, monkeypatch)
    d._unstarted_seen, d._unstarted_held, d._unstarted_ready = {}, set(), None
    assert check(start + 10240) == [], "the push queue's record says both came back 10 s ago"
    assert [e["task"] for e in check(start + 10380)] == [tid, other]


def test_ready_not_started_counts_a_task_back_in_the_queue_from_the_check_that_missed_it(env, monkeypatch):
    """A task back in the queue with no record of when (a wait whose probe passed, a requeue) counts from
    the previous check that did not find it ready, not from its last run's end."""
    p, d, check = _ready_setup(env, monkeypatch)
    start = time.time()
    tid = p.db.add_task("waits on a probe", "s", kind="work", tier="light", origin="coordinator", priority=1)
    p.db.x("UPDATE tasks SET created=?, status='waiting' WHERE id=?", (start - 600, tid))
    p.db.x("INSERT INTO runs(task, role, provider, started, ended, status) VALUES(?,?,?,?,?,?)",
           (tid, "worker", "claude", start - 300, start, "ok"))
    assert check(start + 7200) == []
    p.db.x("UPDATE tasks SET status='queued' WHERE id=?", (tid,))
    assert check(start + 7260) == [], "back for at most a minute"
    assert [e["task"] for e in check(start + 7380)] == [tid]


def test_check_slot_wait_skips_a_task_the_ready_check_already_raised(env, monkeypatch):
    """Both checks watch an urgent task with a free slot: one event, whichever raised first."""
    p, d, check = _ready_setup(env, monkeypatch)
    urgent = p.db.add_task("urgent work", "s", kind="work", tier="light", origin="coordinator", priority=1)
    monkeypatch.setattr(d, "_start_hold", lambda t, prov, ctx: "budget")   # a hold neither check leaves out
    start = time.time()
    assert len(check(start + 700)) == 1
    d._slot_wait_checked = start + 640
    d.check_slot_wait()
    assert p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'slot_wait:%'") == []
    p.db.x("DELETE FROM events WHERE kind='ready_not_started'")
    d._slot_wait_checked = start + 640
    d.check_slot_wait()
    assert len(p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'slot_wait:%'")) == 1, "without it, slot_wait raises"


def _held_urgent_wait(env, monkeypatch):
    """An urgent task held by a start hold (stubbed: a gate the live-job check does not know) for an hour;
    returns (p, d, tid, wait) where wait() runs one slot-wait check and returns the Urgent wait events."""
    p, d, _ = _ready_setup(env, monkeypatch)
    tid = p.db.add_task("opt bench rows", "s", kind="work", tier="light", origin="coordinator", priority=1)
    p.db.x("UPDATE tasks SET created=? WHERE id=?", (time.time() - 3600, tid))
    monkeypatch.setattr(d, "_start_hold", lambda t, prov, ctx: "budget")

    def wait():
        d._slot_wait_checked = time.time() - 60
        d.check_slot_wait()
        return p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'slot_wait:%' ORDER BY id")
    return p, d, tid, wait


def test_urgent_wait_skips_a_task_with_a_live_detached_job_of_its_own_whatever_its_gate(env, monkeypatch):
    p, d, tid, wait = _held_urgent_wait(env, monkeypatch)
    child, _ = _cc_detached_job(p, tid)   # its hold names no job; the real custom-probe gate is in urgent_cases
    try:
        assert wait() == [], "a task at work on its own running job is not held"
    finally:
        child.kill()
        child.wait()
    [ev] = wait()
    assert ev["task"] == tid and ev["status"] == "queued" and ev["text"].startswith(f"Urgent wait: #{tid} ")


def test_urgent_and_cap_waits_are_counted_not_woken_under_an_observation_mute_on_daemon(env, monkeypatch):
    from ttp import loadcaps, screen
    p, d, tid, wait = _held_urgent_wait(env, monkeypatch)
    screen.mute(p.db, "daemon", f"Urgent wait: #{tid} ", 4, why="known")
    [ev] = wait()
    assert ev["status"] == "muted" and ev["severity"] == "normal"
    assert p.db.kv(screen.MUTES_KEY)[0]["count"] == 1
    screen.mute(p.db, "daemon", "Cap wait: #9 ", 4, why="known")
    d._raise_wait(loadcaps.CAP_WAIT, "cap_wait:9:1", "normal", "Cap wait: #9 is ready", tid, time.time())
    d._raise_wait(loadcaps.CAP_WAIT, "cap_wait:8:1", "normal", "Cap wait: #8 is ready", tid, time.time())
    got = {e["fingerprint"]: e["status"] for e in p.db.q("SELECT * FROM events WHERE kind=?", (loadcaps.CAP_WAIT,))}
    assert got == {"cap_wait:9:1": "muted", "cap_wait:8:1": "queued"}


def _promise(p, chat="c1", text="I'll post the bench numbers by 15:00."):
    from ttp import coordinator as coord
    from ttp import obligations as ob
    assert coord.apply(p, [{"type": "reply", "chat": chat, "text": text}]) == []
    return next(o for o in ob.items(p.db) if o.get("promise") and o["promise"]["chat"] == chat)


def test_announced_promise_with_no_owner_raised_after_10_min_naming_none_and_cleared_on_close(env):
    from ttp import obligations as ob
    from ttp import unstarted
    p = make(env)
    _no_events(p)
    o = _promise(p)
    t0 = float(o["created"])
    assert unstarted.announced(p, t0 + 540) == []
    assert unstarted.announced(p, t0 + 610) == [f"announced_not_started:{o['id']}"]
    ev = _unstarted_events(p, "announced_not_started")[0]
    assert "Owner: none" in ev["text"] and "announced 10 min ago" in ev["text"] and "no owner task" in ev["text"]
    assert unstarted.announced(p, t0 + 900) == [], "one event per promise"
    ob.record(p, o["id"], "receipt", "numbers posted", None)
    unstarted.announced(p, t0 + 960)
    assert p.db.one("SELECT status FROM events WHERE id=?", (ev["id"],))["status"] == "handled"


def test_announced_task_priority_1_raised_after_5_min_names_its_deferral_and_clears_on_a_run(env):
    from ttp import unstarted
    p = make(env)
    _no_events(p)
    tid = p.db.add_task("send the summary", "s", kind="work", tier="light", origin="coordinator", priority=1)
    t0 = p.db.task(tid)["created"]
    p.db.update_task(tid, reply_chat="c9", not_before=t0 + 7200,
                     labels=json.dumps(["start_after:7200", "start_why:later"]))
    assert unstarted.announced(p, t0 + 240) == []
    assert unstarted.announced(p, t0 + 310) == [f"announced_not_started:t{tid}"]
    ev = _unstarted_events(p, "announced_not_started")[0]
    assert ev["task"] == tid and f"Owner: #{tid}" in ev["text"] and "start_after" in ev["text"]
    p.db.x("INSERT INTO runs(task, role, provider, started, status) VALUES(?,?,?,?,?)",
           (tid, "worker", "claude", t0 + 320, "running"))
    unstarted.announced(p, t0 + 330)
    assert p.db.one("SELECT status FROM events WHERE id=?", (ev["id"],))["status"] == "handled"


@pytest.mark.parametrize("hold", ["ask", "paused", "dependency"])
def test_announced_owner_held_externally_raises_nothing(env, hold):
    from ttp import unstarted
    from ttp.db import PAUSED_RESOURCES_KEY
    p = make(env)
    _no_events(p)
    dep = p.db.add_task("upstream step", "s", kind="work", tier="light", origin="coordinator")
    labels = ["resource:dev-x"] if hold == "paused" else []
    tid = p.db.add_task("the announced step", "s", kind="work", tier="light", origin="coordinator",
                        labels=labels, depends_on=[dep] if hold == "dependency" else None)
    p.db.update_task(tid, reply_chat="c3")
    if hold == "ask":
        p.db.post("out", f"Should #{tid} use the new data set?", kind="ask", chat="c3")
    elif hold == "paused":
        p.db.set_kv(PAUSED_RESOURCES_KEY, {"dev-x": {"reason": "hold", "by": "user", "since": 1}})
    else:
        p.db.update_task(dep, status="running")
    t0 = p.db.task(tid)["created"]
    assert unstarted.announced(p, t0 + 1800) == []
    assert _unstarted_events(p, "announced_not_started") == []


def _pushing_owner(p, batched: bool):
    """A promise owned by an approved review in status pushing with an open push-queue row: batched in
    an unfinished batch whose marker does not exist (dead by pushq.alive), or approved."""
    from ttp import obligations as ob
    o = _promise(p, chat="c4")
    tid = p.db.add_task("Review #1: the change", "s", kind="review", tier="light", origin="coordinator")
    ob.attach(p, o["id"], [tid])
    p.db.update_task(tid, status="pushing")
    t0 = float(o["created"])
    p.db.x("INSERT INTO push_batches(id, marker, target, started) VALUES('b1', ?, 'origin/x', ?)",
           (str(p.base / "no-such-marker.json"), t0))
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, batch, created, updated) "
           "VALUES(?, 'ttp/t', ?, 'origin/x', ?, ?, ?, ?)",
           (tid, "a" * 40, "batched" if batched else "approved", "b1" if batched else None, t0, t0))
    return tid, t0


def test_announced_owner_pushing_in_a_live_push_queue_counts_as_started(env, monkeypatch):
    """An owner the push queue delivers is the daemon's work: no announced_not_started while its batch
    runs or it waits in a queue that is not stalled (old code: 'pushing without starting')."""
    from ttp import pushq, unstarted
    p = make(env)
    _no_events(p)
    tid, t0 = _pushing_owner(p, batched=True)
    monkeypatch.setattr(pushq, "alive", lambda marker: (True, {"phase": "checks"}))
    assert unstarted.announced(p, t0 + 1800) == []
    p.db.x("UPDATE push_queue SET status='approved', batch=NULL")
    assert unstarted.announced(p, t0 + 1900) == []
    assert _unstarted_events(p, "announced_not_started") == []
    p.db.x("DELETE FROM push_queue")   # pushing with no queue row holding it: nothing will pick it up
    assert len(unstarted.announced(p, t0 + 2000)) == 1
    assert "pushing without starting" in _unstarted_events(p, "announced_not_started")[0]["text"]


@pytest.mark.parametrize("stall", ["dead batch", "dying", "not landing"])
def test_announced_owner_pushing_in_a_dead_push_queue_pages_through_the_queue_event(env, stall):
    """A dead batch or a stalled queue holds a pushing owner: no announced_not_started (the queue is
    not alive, so the owner is not started), while the queue's own events page it."""
    from ttp import pushq, unstarted
    p = make(env)
    _no_events(p)
    tid, t0 = _pushing_owner(p, batched=stall == "dead batch")
    alerts = []
    if stall == "dead batch":
        assert pushq.holding(p.db, tid) == (False, "push batch b1 not running")
        p.db.set_kv(pushq.KV, {"deaths": pushq.DYING_AFTER - 1})
        b = p.db.one("SELECT * FROM push_batches WHERE id='b1'")
        pushq._died(p, b, {}, lambda kind, text, **k: alerts.append(kind), "died", t0 + 60)
        assert alerts == ["push_queue_dying"]
        assert p.db.one("SELECT 1 FROM events WHERE kind='push_batch_died'")
    elif stall == "dying":
        p.db.set_kv(pushq.KV, {"deaths": pushq.DYING_AFTER})
    else:
        p.db.set_kv(pushq.KV, {"landing_told": t0 + 30})
    live, words = pushq.holding(p.db, tid)
    assert not live and ("stalled" in words), words
    assert unstarted.announced(p, t0 + 1800) == []
    assert _unstarted_events(p, "announced_not_started") == []


def _notes(p):
    from ttp import coordinator as coord
    return [n for n in p.db.kv(coord.NOTES_KEY) or [] if "without start_after" in n]


@pytest.mark.parametrize("why", ["", "later", "do it after the refactor", "check the inbox later",
                                 "the userland cleanup first", "metadata tidy-up first"])
def test_parked_nudge_for_a_deferral_naming_no_external_fact_never_refuses_and_counts(env, why):
    from ttp import coordinator as coord
    from ttp import unstarted
    p = make(env)
    add = {"type": "task_add", "title": "write the report", "spec": "Write it.", "start_after": "2h"}
    assert coord.apply(p, [{**add, "why": why} if why else add]) == [], "it never refuses"
    t = p.db.one("SELECT * FROM tasks WHERE title=?", ("write the report",))
    assert t["not_before"], "the deferral still applies"
    assert len(_notes(p)) == 1 and unstarted.RULE in _notes(p)[0]
    assert p.db.kv(unstarted.NUDGE_KV)["n"] == 1


def test_parked_nudge_folds_into_the_tasks_existing_note_one_note_per_action(env):
    # A note already written for the task (a flag) keeps its place; the nudge rides in it.
    from ttp import coordinator as coord
    from ttp import unstarted
    p = make(env)
    for probe in ("test -f out/now", "test -f state/ready/box1.READY"):   # a live probe is the named fact
        assert coord.apply(p, [{"type": "task_add", "title": probe, "spec": "s", "start_when": probe}]) == []
        assert not any(unstarted.RULE in n for n in p.db.kv(coord.NOTES_KEY) or [])
    assert coord.apply(p, [{"type": "task_add", "title": "both", "spec": "s", "start_after": "2h",
                            "start_when": "test -f out/now"}]) == []
    assert _notes(p) == [] and not p.db.kv(unstarted.NUDGE_KV)
    out = ["task_add: #12 added", "task_add: #1 added; flagged: x"]
    unstarted.add_nudge(out, "task_add: #1", "task_add: #1 is deferred: rule")
    assert out == ["task_add: #12 added", "task_add: #1 added; flagged: x; is deferred: rule"]
    unstarted.add_nudge(out, "task_add: #2", "task_add: #2 is deferred: rule")
    assert out[-1] == "task_add: #2 is deferred: rule"   # no note of its own yet: a new one


@pytest.mark.parametrize("why", ["after #12 lands", "the nightly data must accumulate first",
                                 "the user answers the ask", "the shared box is reserved until then",
                                 "the release window opens at 18:00"])
def test_no_parked_nudge_when_the_why_names_an_external_fact_or_nothing_is_deferred(env, why):
    from ttp import coordinator as coord
    p = make(env)
    assert coord.apply(p, [{"type": "task_add", "title": "deferred", "spec": "s", "start_after": "2h",
                            "why": why}]) == []
    assert coord.apply(p, [{"type": "task_add", "title": "now", "spec": "s", "why": "later"}]) == []
    assert _notes(p) == []


def test_parked_nudge_when_task_update_adds_spec_to_work_deferred_over_10_min(env):
    from ttp import coordinator as coord
    from ttp import unstarted
    p = make(env)
    far = p.db.add_task("far", "s", kind="work", tier="light", origin="coordinator")
    near = p.db.add_task("near", "s", kind="work", tier="light", origin="coordinator")
    now = time.time()
    p.db.update_task(far, not_before=now + 1800)
    p.db.update_task(near, not_before=now + 300)
    assert coord.apply(p, [{"type": "task_update", "id": near, "spec": "also do the second step"},
                           {"type": "task_update", "id": far, "priority": 2}]) == []
    assert _notes(p) == []
    assert coord.apply(p, [{"type": "task_update", "id": far, "spec": "also do the second step"}]) == []
    assert [n.split(" added")[0] for n in _notes(p)] == [f"task_update: #{far}"]
    assert p.db.kv(unstarted.NUDGE_KV)["n"] == 1


def test_ready_followup_of_a_hand_off_is_announced_work_owned_by_the_task_that_takes_it_up(env):
    """A `ready:` follow-up is a ready-work signal: none taken up in 10 min names owner none; a later task
    titled as it is its owner, held externally raises nothing, and its run clears the event."""
    from ttp import unstarted
    p = make(env)
    _no_events(p)
    src = p.db.add_task("wait on the soak", "s", kind="code", tier="light", origin="coordinator", priority=3)
    fups = [{"title": "ready: write the release notes for the soak change", "spec": "x"},
            {"title": "continue: read the soak result", "spec": "y"}]
    p.db.update_task(src, status="waiting", result=json.dumps({"status": "waiting", "followups": fups}))
    t0 = time.time()
    p.db.x("INSERT INTO runs(task, role, provider, started, ended, status) VALUES(?,?,?,?,?,?)",
           (src, "worker", "claude", t0 - 300, t0, "done"))
    assert unstarted.announced(p, t0 + 540) == []
    assert unstarted.announced(p, t0 + 610) == [f"announced_not_started:f{src}.0"], "only the ready: one"
    ev = _unstarted_events(p, "announced_not_started")[0]
    assert "Owner: none" in ev["text"] and "write the release notes" in ev["text"]
    # Taken up by a task with the step as its title, parked behind a dependency on the waiting task.
    own = p.db.add_task("Write the release notes for the soak change", "s", kind="work", tier="light",
                        origin="coordinator", priority=3, depends_on=[src])
    assert "dependency" in (unstarted.external_hold(p.db, p.db.task(own), {}) or "")
    unstarted.announced(p, t0 + 620)
    assert p.db.one("SELECT status FROM events WHERE id=?", (ev["id"],))["status"] == "handled", \
        "an owner held by a task still waiting is an external hold: retired, no turn"
    # A short step text is not matched by chance in another task's spec.
    src2 = p.db.add_task("other", "s", kind="code", tier="light", origin="coordinator", priority=3)
    p.db.update_task(src2, status="done", result=json.dumps({"followups": [{"title": "Ready: bump"}]}))
    p.db.x("INSERT INTO runs(task, role, provider, started, ended, status) VALUES(?,?,?,?,?,?)",
           (src2, "worker", "claude", t0 - 300, t0, "done"))
    p.db.add_task("unrelated", "please bump the counter", kind="work", tier="light", origin="coordinator")
    assert unstarted.announced(p, t0 + 700) == [f"announced_not_started:f{src2}.0"]
    taker = p.db.add_task("bump", "s", kind="work", tier="light", origin="coordinator")
    p.db.x("INSERT INTO runs(task, role, provider, started, status) VALUES(?,?,?,?,?)",
           (taker, "worker", "claude", t0 + 710, "running"))
    unstarted.announced(p, t0 + 720)
    assert p.db.one("SELECT status FROM events WHERE fingerprint=?",
                    (f"announced_not_started:f{src2}.0",))["status"] == "handled", "its owner started"


def test_a_handed_off_follow_up_of_any_kind_stays_in_the_digest_until_taken_up_or_dropped(env, capsys):
    from ttp import cli, unstarted
    from ttp import coordinator as coord

    def drop(*args):
        try:
            cli.main(["task", p.name, "drop-followup", *args])
        except SystemExit as e:
            return e.code or 0
        return 0
    p = make(env)
    src = p.db.add_task("review the soak change", "s", kind="review", tier="light", origin="coordinator", priority=3)
    fups = [{"title": "Add a soak timeout to the nightly config", "spec": "x"},
            {"title": "Document the soak flags", "spec": "y"},
            {"title": "continue: read the soak result", "spec": "z"},
            {"title": "upstream: soak timeouts for every project", "spec": "w"},
            {"title": "Fold me", "spec": "v"}]
    p.db.update_task(src, status="done", result=json.dumps({"status": "done", "followups": fups}))
    now = time.time()
    ids = [p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
                  (now, f"task:{src}", "followup_proposed", "normal",
                   f"proposed follow-up{' (folded into #1: same file)' if f['title'] == 'Fold me' else ''}: "
                   f"{f['title']} — {f['spec']}", status, src))
           for f, status in zip(fups, ("queued", "handled", "handled", "handled", "handled"))]
    assert [f["id"] for f in unstarted.open_followups(p.db, now)] == [ids[1]], \
        "the queued one is in this turn's events; continue:, upstream: and folded ones have their own owner"
    assert unstarted.open_followups(p.db, now + unstarted.MAX_AGE_S + 1) == [], "one not taken up within 24 h leaves the list"
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ids[0],))   # a turn or gate handled it
    digest = coord.digest(p, {}, [], [])
    assert "## Open follow-ups" in digest and f"- {ids[0]}: Add a soak timeout" in digest \
        and f"- {ids[1]}: Document the soak flags (from #{src})" in digest
    p.db.add_task("Add a soak timeout to the nightly config", "s", kind="code", tier="light", origin="coordinator")
    assert drop(str(ids[1]), "") != 0
    assert drop(str(ids[1]), "covered by the existing docs") == 0
    assert f"follow-up {ids[1]} of #{src} dropped" in capsys.readouterr().out
    assert unstarted.open_followups(p.db, now) == [] and "## Open follow-ups" not in coord.digest(p, {}, [], [])


def test_every_line_listing_a_tasks_follow_ups_prints_their_ids_and_task_show_lists_them(env, capsys):
    """The proposed-follow-up event and the digest carry the id `drop-followup` takes; follow-ups past the cap
    get an id too, quietly (no turn woken), and the overflow note says so; `ttp task show` lists each with its id."""
    from ttp import cli, unstarted
    from ttp import coordinator as coord
    from ttp.daemon import MAX_FOLLOWUPS, Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    tid = p.db.add_task("soak the nightly change", "s", kind="work", tier="standard", origin="coordinator")
    p.db.update_task(tid, status="running")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    fups = [{"title": f"Follow-up number {n}", "spec": "do it"} for n in range(1, MAX_FOLLOWUPS + 3)]
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "soaked", "followups": fups}))
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    events = p.db.q("SELECT id, kind, text, status FROM events WHERE task=? AND kind='followup_proposed' ORDER BY id",
                    (tid,))
    assert len(events) == len(fups), "a follow-up past the cap got no id"
    assert [e["status"] for e in events] == ["queued"] * MAX_FOLLOWUPS + ["handled"] * 2
    for e, f in zip(events, fups):
        assert e["text"].startswith(f"proposed follow-up (id {e['id']}): {f['title']}"), e["text"]
    [notes] = p.db.q("SELECT text FROM events WHERE task=? AND kind='task_notes'", (tid,))
    assert "More proposed follow-ups, each recorded with its id but waking no turn" in notes["text"] \
        and f"`ttp task {p.name} show {tid}`" in notes["text"] \
        and f"{MAX_FOLLOWUPS + 1}. Follow-up number {MAX_FOLLOWUPS + 1}" in notes["text"], notes["text"]
    digest = coord.digest(p, {}, [e["id"] for e in events[:2]], [])
    assert f"proposed follow-up (id {events[0]['id']}): Follow-up number 1" in digest
    assert unstarted.event_ids(p.db, tid, ["Follow-up number 2", f"Follow-up number {MAX_FOLLOWUPS + 2}"]) \
        == [events[1]["id"], events[-1]["id"]]
    cli.main(["task", p.name, "show", str(tid)])
    out = capsys.readouterr().out
    assert "proposed follow-ups (id: title):" in out and f"- {events[0]['id']}: Follow-up number 1" in out \
        and "(no id" not in out and f"- {events[-1]['id']}: Follow-up number {MAX_FOLLOWUPS + 2}" in out, out


def test_a_follow_up_title_that_starts_another_title_gets_its_own_event_id(env):
    from ttp import unstarted
    p = make(env)
    tid = p.db.add_task("t", "s", kind="code")
    ids = [p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
                  (time.time(), "task", "followup_proposed", "normal", f"proposed follow-up (id {n}): {t} — spec",
                   "queued", tid)) for n, t in enumerate(("fix the build cache", "fix the build"), 1)]
    assert unstarted.event_ids(p.db, tid, ["fix the build", "fix the build cache"]) == [ids[1], ids[0]]


def test_status_and_web_name_the_dependency_a_queued_task_waits_on(env):
    """A queued task held by an unfinished dependency is not ready, so no ready check names it: ttp status
    and the web app's task row say what it waits on and that task's state."""
    import shutil
    import subprocess
    from ttp.cli import status_text
    from ttp.web import health
    p = make(env)
    p.db.x("UPDATE tasks SET status='done'")
    first = p.db.add_task("continue the measurement", "s", kind="code", origin="coordinator")
    p.db.update_task(first, status="waiting")
    then = p.db.add_task("review the change", "s", kind="review", origin="coordinator", depends_on=[first])
    free = p.db.add_task("ready work", "s", origin="coordinator")
    h = health(p, p.db, now=time.time())
    assert [(t["id"], [(d["id"], d["status"]) for d in t["on"]]) for t in h["dep_held"]] == [(then, [(first, "waiting")])]
    line = next(ln for ln in status_text(p).splitlines() if ln.startswith(f"  #{then} "))
    assert line == f"  #{then} queued, waits on #{first} (waiting): review the change", line
    assert not [ln for ln in status_text(p).splitlines() if ln.startswith(f"  #{free} queued, waits")]
    js = (RUNTIME / "ttp" / "web" / "app.js").read_text()
    assert "depWait(t) ? esc(depWait(t))" in js[js.index("function taskRow"):]
    node = shutil.which("node")
    if node:
        fn = js[js.index("const depWait ="):js.index("// A chain's metric")]
        out = subprocess.run([node, "-e", fn + "console.log(JSON.stringify([depWait({status: 'queued', waits_on: [7, null]}),"
                              "depWait({status: 'queued', waits_on: []}), depWait({status: 'running', waits_on: [7]})]))"],
                             capture_output=True, text=True, timeout=30)
        assert json.loads(out.stdout) == ["waits on #7", "", ""], out.stderr


def test_an_urgent_task_ready_with_a_free_slot_kicks_dispatch_and_routine_work_does_not(env, monkeypatch):
    """The model-free detector: a priority 1 task ready past READY_P1_S with a free slot and no hold kicks
    dispatch from the check (it does not wait for the tick's own dispatch step) and its event says so."""
    from ttp import unstarted
    p, d, check = _ready_setup(env, monkeypatch)
    routine = p.db.add_task("routine work", "s", kind="work", tier="light", origin="coordinator", priority=3)
    p1 = p.db.add_task("urgent work", "s", kind="work", tier="light", origin="coordinator", priority=1)
    start = time.time()
    assert check(start + 60) == [] and d.kicks == []
    got = check(start + unstarted.READY_P1_S + 30)
    assert [e["task"] for e in got] == [p1] and "kicked dispatch" in got[0]["text"]
    assert len(d.kicks) == 1, "one kick for the urgent task"
    p.db.update_task(p1, status="running")
    d.kicks.clear()
    assert routine not in [e["task"] for e in check(start + 300)] and d.kicks == [], "priority 3 never kicks"


def test_a_deadline_task_held_only_by_full_slots_raises_at_60_s_naming_what_fills_them(env, monkeypatch):
    """A fresh `urgent:` line or an obligation owner whose resources are free but whose worker slots
    (burst slots included) are all taken is raised after unstarted.READY_URGENT_S, naming the slots' users."""
    from ttp import unstarted, urgent
    p, d, check = _ready_setup(env, monkeypatch)
    core = d.cfg.get("core_provider", "claude")
    gate = d.gates[core]
    full = gate.max_parallel + urgent.extra_slots(d.cfg)
    for i in range(full):
        tid = p.db.add_task(f"busy {i}", "s", kind="code" if i % 2 else "review", tier="light", origin="user")
        p.db.update_task(tid, status="running")
        p.db.x("INSERT INTO runs(task, role, provider, status, started) VALUES(?,?,?,?,?)",
               (tid, "worker", core, "running", time.time()))
    hot = p.db.add_task("user deadline", "s\nurgent: the user waits on it", kind="work", tier="light",
                        origin="user", priority=1)
    plain = p.db.add_task("routine p1", "s", kind="work", tier="light", origin="coordinator", priority=1)
    start = time.time()
    assert check(start + 30) == []
    got = check(start + 30 + unstarted.READY_URGENT_S + 5)
    assert [e["task"] for e in got] == [hot], "the deadline task only; routine priority 1 is a slot wait"
    assert "every worker slot taken but its resources free" in got[0]["text"]
    assert f"they hold {full} runs (" in got[0]["text"] and " review" in got[0]["text"]
    assert d.kicks == [], "no free slot: nothing to kick"
    assert plain not in [e["task"] for e in check(start + 30 + unstarted.READY_URGENT_S + 70)]


def test_a_deadline_task_held_by_full_slots_is_raised_only_with_its_resources_free_and_slot_waits_on(
        env, monkeypatch):
    """The full-slots event says the resources are free: a start with empty slots (as _log_slot_fill
    checks) must find nothing else holding it, and coordinator.urgent_slot_wait_min 0 turns it off."""
    from ttp import unstarted
    p, d, check = _ready_setup(env, monkeypatch)
    core = d.cfg.get("core_provider", "claude")
    for i in range(d.gates[core].max_parallel + 1):
        tid = p.db.add_task(f"busy {i}", "s", kind="work", tier="light", origin="user")
        p.db.update_task(tid, status="running")
        p.db.x("INSERT INTO runs(task, role, provider, status, started) VALUES(?,?,?,?,?)",
               (tid, "worker", core, "running", time.time()))
    hot = p.db.add_task("user deadline", "s\nurgent: the user waits on it", kind="work", tier="light",
                        origin="user", priority=1)
    start = time.time()
    held = {"kind": "lock", "resource": "box-device", "holders": []}
    monkeypatch.setattr(d, "_resource_hold", lambda task, reserve=False: held)
    assert check(start + 30) == []
    assert check(start + 30 + unstarted.READY_URGENT_S + 5) == [], "its lock is busy: no free-resources claim"
    monkeypatch.setattr(d, "_resource_hold", lambda task, reserve=False: None)
    d.cfg["coordinator"]["urgent_slot_wait_min"] = 0
    assert check(start + 30 + unstarted.READY_URGENT_S + 70) == [], "slot-wait events turned off"
    d.cfg["coordinator"]["urgent_slot_wait_min"] = 10
    assert check(start + 200) == [], "a hold restarts its clock"
    assert [e["task"] for e in check(start + 200 + unstarted.READY_URGENT_S + 5)] == [hot]


def test_user_ordered_urgent_device_work_not_started_or_stuck_in_ttp_lock_raises_one_high_event_naming_the_holder(
        env, monkeypatch, tmp_path):
    """Daemon.check_urgent_start: a fresh `urgent:` task with a machine resource still queued after
    coordinator.urgent_start_wait_min (5) names what holds it; once running, an open `ttp lock` wait that
    long names the lock's other holders. One high event per task and run; routine p1, an urgent task
    without a resource and 0 (off) raise nothing."""
    import fcntl
    from ttp import db as dbmod, locks, urgent
    from ttp.daemon import Daemon
    p = make(env)
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    assert d.cfg["coordinator"]["urgent_start_wait_min"] == urgent.START_WAIT_MIN == 5

    def add(title, spec, labels, priority=3):
        tid = p.db.add_task(title, spec, kind="work", tier="light", origin="user", priority=priority)
        p.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps(labels), tid))
        return tid
    hot = add("reset the box", "s\nurgent: the user ordered it", ["resource:box-a"])
    add("routine p1 on the box", "s", ["resource:box-a"], priority=1)
    add("urgent, no machine", "s\nurgent: the user ordered it", [])
    p.db.set_kv(dbmod.PAUSED_RESOURCES_KEY, {"box-a": {"reason": "held", "since": time.time(), "by": "user"}})
    start = time.time()

    def check(at):
        monkeypatch.setattr(time, "time", lambda: at)
        d._urgent_start_checked = at - 60
        d.check_urgent_start()
        return p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'urgent_%' ORDER BY id")
    assert check(start + 4 * 60) == [], "under 5 minutes"
    got = check(start + 5 * 60 + 5)
    assert [(e["task"], e["fingerprint"], e["severity"]) for e in got] == [(hot, f"urgent_start:{hot}:0", "high")]
    assert "held by pause on resource box-a" in got[0]["text"], got[0]["text"]
    assert len(check(start + 7 * 60)) == 1, "once per task and run"

    # Running, its `ttp lock` wait open: the other project's holder is named; its own hold is not.
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    p.db.update_task(hot, status="running")
    rid = p.db.x("INSERT INTO runs(task, role, provider, status, started, dir) VALUES(?,?,?,?,?,?)",
                 (hot, "worker", "claude", "running", start + 8 * 60, str(run_dir)))
    locks.record_wait(run_dir, "42:1.0", start + 8 * 60, None, ["box-a"])
    slot = d._slot_paths("box-a")[0]
    slot.parent.mkdir(parents=True, exist_ok=True)
    slot.write_text(json.dumps({"holder": "other #7 (run 9)", "project": "other", "task_id": "7", "run_id": "9"}))
    fd = os.open(slot, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert len(check(start + 12 * 60)) == 1, "a wait under 5 minutes"
        got = check(start + 13 * 60 + 5)
        assert got[-1]["fingerprint"] == f"urgent_lock:{hot}:{rid}" and got[-1]["severity"] == "high"
        assert "box-a: other #7 run 9" in got[-1]["text"] and "in `ttp lock`" in got[-1]["text"]
        assert len(check(start + 15 * 60)) == 2, "once per run"
        slot.write_text(json.dumps({"holder": "itself", "project": p.name, "task_id": str(hot), "run_id": str(rid)}))
        p.db.x("DELETE FROM events WHERE fingerprint LIKE 'urgent_lock:%'")
        assert len(check(start + 16 * 60)) == 1, "its own hold is no other holder"
        d.cfg["coordinator"]["urgent_start_wait_min"] = 0
        p.db.x("DELETE FROM events")
        slot.write_text(json.dumps({"holder": "other #7 (run 9)", "project": "other", "task_id": "7"}))
        assert check(start + 20 * 60) == [], "0 turns it off"
    finally:
        os.close(fd)
        locks.record_wait(run_dir, "42:1.0", start + 8 * 60, start + 20 * 60)


def test_an_urgent_task_asleep_on_its_own_wait_is_never_held_by_nothing_and_counts_from_its_wake(
        env, monkeypatch):
    """check_urgent_start: a queued urgent task asleep on its own retry_when (its timer ahead, or past
    with the probe's last answer "not yet") raises no urgent_start, however long ago its last run
    ended; once the wait passes (_wake_waiting) its wait counts from the wake. An urgent task
    with no wait still raises 'held by nothing now'."""
    from ttp.daemon import Daemon, dump_result
    p = make(env)
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    d.settling = lambda: False
    start = time.time()
    probe = "ttp checks --result /tmp/checks-run"

    def add(title):
        tid = p.db.add_task(title, "s\nurgent: the user ordered it", kind="work", tier="light", origin="user")
        p.db.x("UPDATE tasks SET labels=?, created=? WHERE id=?", (json.dumps(["resource:box-a"]), start - 3600, tid))
        return tid
    asleep, plain = add("sleeps on its checks"), add("waits on nothing")
    rid = p.db.x("INSERT INTO runs(task, role, provider, status, started, ended) VALUES(?,?,?,?,?,?)",
                 (asleep, "worker", "claude", "done", start - 1800, start - 1200))
    p.db.update_task(asleep, not_before=start + 3600,
                     result=dump_result({"status": "waiting", "retry_when": probe}))
    logged = []
    monkeypatch.setattr("ttp.daemon.log", lambda _p, line: logged.append(line))

    def check(at):
        monkeypatch.setattr(time, "time", lambda: at)
        d._urgent_start_checked = at - 60
        d.check_urgent_start()
        return {e["task"]: e for e in p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'urgent_start:%'")}
    got = check(start + 60)
    assert set(got) == {plain} and got[plain]["severity"] == "high", got
    assert "held by nothing now" in got[plain]["text"], got[plain]["text"]
    assert [x for x in logged if f"task {asleep} held by its own wait: `{probe}`" in x], logged
    check(start + 120)
    assert len([x for x in logged if f"task {asleep} held by its own wait" in x]) == 1, "logged once per run"
    # Its timer ran out, the probe's last answer still "not yet": still its own wait.
    p.db.update_task(asleep, not_before=start + 300)
    d._probe_rc[asleep] = (1, start + 290, probe)
    assert asleep not in check(start + 310)
    d._probe_rc[asleep] = (75, start + 600, probe)
    p.db.update_task(asleep, not_before=start + 900)
    assert asleep not in check(start + 610)
    # probe_waiting puts it back to sleep; the wait passes at +20 min: counted from then, raised 5 min later.
    p.db.update_task(asleep, not_before=start + 3600)
    monkeypatch.setattr(time, "time", lambda: start + 1200)
    d._wake_waiting(p.db.task(asleep), "probe passed", start + 1200)
    assert asleep not in check(start + 1200 + 4 * 60)
    got = check(start + 1200 + 5 * 60 + 5)
    assert got[asleep]["fingerprint"] == f"urgent_start:{asleep}:{rid}" and "held by nothing now" in got[asleep]["text"]


def test_an_urgent_task_asleep_on_a_timed_retry_when_is_held_by_it_with_no_probe_answer_kept(env, monkeypatch):
    """check_urgent_start: a waiting urgent task whose planned-check timer ran out while the daemon holds
    no answer of its retry_when probe (a restart forgot it, the probe was re-pointed) is still held by that
    wait, never by nothing; an answer that is not "not yet" (it passed) ends it."""
    from ttp.daemon import Daemon, dump_result
    p = make(env)
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    d.settling = lambda: False
    start = time.time()
    probe = f'test "$(date +%s)" -ge {int(start) + 7200}'
    tid = p.db.add_task("sleeps until a time", "s\nurgent: the user ordered it", kind="work", tier="light",
                        origin="user")
    p.db.x("UPDATE tasks SET labels=?, created=? WHERE id=?", (json.dumps(["resource:box-a"]), start - 3600, tid))
    p.db.update_task(tid, not_before=start + 60, result=dump_result({"status": "waiting", "retry_when": probe,
                                                          "waiting_since": start}))
    monkeypatch.setattr("ttp.daemon.log", lambda _p, line: None)

    def check(at):
        monkeypatch.setattr(time, "time", lambda: at)
        d._urgent_start_checked = at - 60
        d.check_urgent_start()
        return {e["task"] for e in p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'urgent_start:%'")}
    assert not d._probe_rc and tid not in check(start + 20 * 60)
    d._probe_rc[tid] = (1, start + 20 * 60, probe)
    assert tid not in check(start + 21 * 60)
    d._probe_rc[tid] = (0, start + 22 * 60, probe)
    assert tid in check(start + 23 * 60), "its probe passed: nothing holds it"


def test_the_daemons_own_backoffs_and_start_gates_are_never_an_urgent_tasks_own_wait(env, monkeypatch):
    """check_urgent_start: not_before set by the daemon (a dispatch backoff: resource busy +30 s, a
    failed start +60 s, a lock retry) or a start_after deferral is not the task's own wait: an urgent
    task in a backoff loop still raises urgent_start, a deferred one is held by its start gate, and a
    woken waiting task counts from its wake, which a later backoff never resets."""
    from ttp.daemon import Daemon, dump_result
    p = make(env)
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    d.settling = lambda: False
    start = time.time()

    def add(title, labels=()):
        tid = p.db.add_task(title, "s\nurgent: the user ordered it", kind="work", tier="light", origin="user")
        p.db.x("UPDATE tasks SET labels=?, created=? WHERE id=?",
               (json.dumps(["resource:box-a", *labels]), start - 3600, tid))
        return tid
    backoff, gated = add("dispatch backs off"), add("deferred", [f"start_after:{start + 1800:.0f}"])
    woken = add("woken, then backs off")
    p.db.update_task(gated, not_before=start + 1800)
    p.db.update_task(woken, not_before=start + 3600,
                     result=dump_result({"status": "waiting", "retry_when": "ttp checks --result /tmp/x"}))
    logged = []
    monkeypatch.setattr("ttp.daemon.log", lambda _p, line: logged.append(line))

    def check(at, nb):
        monkeypatch.setattr(time, "time", lambda: at)
        p.db.update_task(backoff, not_before=nb)
        d._urgent_start_checked = at - 60
        d.check_urgent_start()
        return {e["task"]: e for e in p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'urgent_start:%'")}
    got = check(start + 20, start + 40)   # resource busy: +30 s ahead of its last try
    assert backoff in got and "held by" in got[backoff]["text"], (got, logged)
    assert gated in got and "held by its start gate" in got[gated]["text"], got
    assert not [x for x in logged if f"task {backoff} held by its own wait" in x
                or f"task {gated} held by its own wait" in x], logged
    assert woken not in got, "asleep on its own wait"
    # Woken at +60 s; dispatch then backs off, not_before 20 s ahead and 10 s behind in turn.
    monkeypatch.setattr(time, "time", lambda: start + 60)
    d._wake_waiting(p.db.task(woken), "probe passed", start + 60)
    for i, at in enumerate(range(120, 60 + 5 * 60, 30)):
        p.db.update_task(woken, not_before=start + at + (20 if i % 2 else -10))
        assert woken not in check(start + at, start + at), at
    p.db.update_task(woken, not_before=start + 60 + 5 * 60 + 25)
    got = check(start + 60 + 5 * 60 + 5, start)
    assert woken in got, "counted from its wake, not from the latest backoff"


def test_an_urgent_code_task_deferred_by_a_bare_not_before_is_held_by_it_never_by_its_unrun_premise(
        env, monkeypatch):
    """check_urgent_start: a queued urgent code task whose bare not_before (the tests gate sets one, no
    start_after label) is ahead is held by that not_before, named with its time; its premise command
    runs only once it is ready, so the event never blames the premise. Once the not_before passes, an
    unrun premise is named again."""
    from ttp import timefmt
    from ttp.daemon import Daemon
    p = make(env)
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    d.settling = lambda: False
    start = time.time()
    tid = p.db.add_task("deflake", "s\nurgent: the user ordered it\npremise_cmd: true", kind="code",
                        tier="light", origin="user")
    p.db.x("UPDATE tasks SET labels=?, created=? WHERE id=?", (json.dumps(["resource:box-a"]), start - 3600, tid))
    p.db.update_task(tid, not_before=start + 3 * 3600)

    def check(at):
        monkeypatch.setattr(time, "time", lambda: at)
        d._urgent_start_checked = at - 60
        d.check_urgent_start()
        return {e["task"]: e["text"] for e in p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'urgent_start:%'")}
    text = check(start + 60)[tid]
    assert f"its not_before: deferred until {timefmt.short(start + 3 * 3600, p, start + 60)}" in text, text
    assert "premise" not in text, text
    p.db.x("DELETE FROM events WHERE fingerprint LIKE 'urgent_start:%'")
    text = check(start + 3 * 3600 + 60)[tid]
    assert "premise command" in text and "not_before" not in text, text


def test_an_expect_claim_with_no_owner_open_20_min_is_never_announced_not_started(env):
    """A claim is promise-shaped but owes no work: an expect claim still open 20 min on raises no
    announced_not_started and shows in neither the promises digest nor the sweep's items."""
    from ttp import obligations as ob, sweep, unstarted
    p = make(env)
    _no_events(p)
    now = time.time()
    out = p.db.post("out", "it is live", chat="c1", kind="reply")
    [line] = ob.record_claims(p, [(out, "c1", [{"text": "the service is live", "expect": "true",
                                                 "due": now + 3600}])], {}, now=now)
    oid = line.split()[1]
    assert ob.get(p.db, oid)["receipt"] is None
    assert unstarted.announced(p, now + 1200) == [] and _unstarted_events(p, unstarted.ANNOUNCED_KIND) == []
    assert ob.open_promises(p.db) == [] and ob.promise_lines(p.db, now + 1200) == []
    assert not [i for i in sweep.items(p.db, now + 1200) if i.get("promise") == oid]


def test_one_stuck_user_ordered_task_held_by_full_slots_gives_one_wake_across_the_three_start_checks(
        env, monkeypatch):
    """check_unstarted (READY_URGENT_S), check_urgent_start (5 min) and check_slot_wait (10 min) all see one
    user-ordered urgent task held only by full worker slots: one event per run and hold, in whatever order
    they run and also once a turn handled it. A ready_not_started retired because its hold ended does not
    count, so the next hold is raised once."""
    from ttp import obligations, unstarted, urgent
    p, d, check = _ready_setup(env, monkeypatch)
    core = d.cfg.get("core_provider", "claude")
    for i in range(d.gates[core].max_parallel + urgent.extra_slots(d.cfg)):
        tid = p.db.add_task(f"busy {i}", "s", kind="work", tier="light", origin="user")
        p.db.update_task(tid, status="running")
        p.db.x("INSERT INTO runs(task, role, provider, status, started) VALUES(?,?,?,?,?)",
               (tid, "worker", core, "running", time.time()))
    hot = p.db.add_task("reset the box", "s\nurgent: the user ordered it", kind="work", tier="light",
                        origin="user", priority=1)
    p.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps(["resource:box-a"]), hot))
    start = time.time()

    def run(at, *which):
        monkeypatch.setattr(time, "time", lambda: at)
        for name in which:
            setattr(d, {"unstarted": "_unstarted_checked", "urgent_start": "_urgent_start_checked",
                        "slot_wait": "_slot_wait_checked"}[name], at - 60)
            getattr(d, f"check_{name}")()
        return [(e["task"], e["fingerprint"].split(":")[0]) for e in p.db.q(
            "SELECT * FROM events WHERE task=? AND fingerprint NOT LIKE 'urgent_lock:%' ORDER BY id", (hot,))]
    every = ("slot_wait", "urgent_start", "unstarted")   # the tick's order
    assert run(start + 30, *every) == []
    one = [(hot, unstarted.READY_KIND)]
    assert run(start + 30 + unstarted.READY_URGENT_S + 5, *every) == one
    assert run(start + 6 * 60, *every) == one, "urgent_start after the deadline event: one wake"
    p.db.x("UPDATE events SET status='handled' WHERE task=?", (hot,))
    assert run(start + 11 * 60, *every) == one, "slot_wait after it, handled by a turn: still one wake"
    # Its hold ended (check_unstarted retires its event): the next hold is a new event, raised once.
    p.db.x("UPDATE events SET status='queued' WHERE task=?", (hot,))
    assert obligations._retire(p.db, start + 11 * 60, "held: resource", f"{unstarted.READY_KIND}:{hot}:0") == 1
    assert run(start + 12 * 60, *every) == [
        (hot, unstarted.READY_KIND), (hot, "slot_wait")], "a retired event is no open one"
    # Any one of the three first: the other two leave it.
    for first in every:
        p.db.x("DELETE FROM events WHERE task=?", (hot,))
        rest = [n for n in every if n != first]
        got = run(start + 13 * 60, first)
        assert len(got) == 1, (first, got)
        assert run(start + 14 * 60, *rest) == got, f"{first} first: the others raised again"


def test_an_urgent_lock_wait_names_only_the_holders_of_the_lock_it_waits_on(env, monkeypatch, tmp_path):
    """Daemon.check_urgent_start, running branch: a task with two resources whose open `ttp lock` wait is on
    the second names only that lock's holders, not the first's; a wait naming no lock (a checks lane or a
    push) names none and raises nothing. record_wait keeps the locks when the closing call leaves them out."""
    import fcntl
    from ttp import locks
    from ttp.daemon import Daemon
    p = make(env)
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    hot = p.db.add_task("flash both boxes", "s\nurgent: the user ordered it", kind="work", tier="light",
                        origin="user", priority=3)
    p.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps(["resource:box-a", "resource:box-b"]), hot))
    p.db.update_task(hot, status="running")
    start = time.time()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rid = p.db.x("INSERT INTO runs(task, role, provider, status, started, dir) VALUES(?,?,?,?,?,?)",
                 (hot, "worker", "claude", "running", start, str(run_dir)))
    fds = []
    for res, task in (("box-a", "5"), ("box-b", "7")):
        slot = d._slot_paths(res)[0]
        slot.parent.mkdir(parents=True, exist_ok=True)
        slot.write_text(json.dumps({"holder": f"other #{task}", "project": "other", "task_id": task, "run_id": "9"}))
        fds.append(os.open(slot, os.O_RDWR))
        fcntl.flock(fds[-1], fcntl.LOCK_EX)

    def check(at):
        monkeypatch.setattr(time, "time", lambda: at)
        d._urgent_start_checked = at - 60
        d.check_urgent_start()
        return p.db.q("SELECT * FROM events WHERE fingerprint LIKE 'urgent_lock:%' ORDER BY id")
    try:
        locks.record_wait(run_dir, "push:1:1.0", start, None)   # no lock named: not a resource wait
        assert check(start + 10 * 60) == [], "a wait naming no lock names every resource's holders"
        locks.record_wait(run_dir, "42:2.0", start + 60, None, ["box-b"])
        (ev,) = check(start + 10 * 60)
        assert ev["fingerprint"] == f"urgent_lock:{hot}:{rid}"
        assert "box-b: other #7 run 9" in ev["text"], ev["text"]
        assert "box-a" not in ev["text"] and "#5" not in ev["text"], "a holder of a lock it does not wait on"
        assert "waited 9 min" in ev["text"], "from the start of the wait on that lock"
        locks.record_wait(run_dir, "42:2.0", start + 60, start + 11 * 60)
        assert [r[2] for r in locks.wait_rows(run_dir) if r[1] is not None] == [["box-b"]], \
            "the closing record keeps its locks"
    finally:
        for fd in fds:
            os.close(fd)
        locks.record_wait(run_dir, "push:1:1.0", start, start + 20 * 60)



def _own_checks_wait(p, name, state, tmp_path, now):
    """A queued task woken from a wait on its own `ttp checks --result <run>`: the run is `live` (its pid
    alive, as while it runs or waits for a host checks slot), `queued` (for the daemon) or `dead` (a pid
    record that no longer matches, no exit code)."""
    from ttp import cli, detach
    from ttp.daemon import dump_result
    from ttp.runner import proc_start
    run = p.runs / name
    run.mkdir(parents=True)
    if state == "queued":
        detach.enqueue(p.state, run / cli.CHECKS_RC, run / "checks.log", ["ttp", "checks"], str(tmp_path), {},
                       checks={"cmd": ["--", "true"], "fresh": False, "worktree": str(tmp_path), "head": "x"})
    else:
        (run / cli.CHECKS_PID).write_text(json.dumps(
            {"pid": os.getpid(), "started": proc_start(os.getpid()) if state == "live" else "an earlier start"}))
    tid = p.db.add_task(f"sleeps on {state} checks", "s", kind="code", tier="light", origin="coordinator")
    p.db.update_task(tid, not_before=now - 1, result=dump_result(
        {"status": "waiting", "retry_when": f"ttp checks --result {run}", "waiting_since": now - 3600,
         "woke": "timer"}))
    return tid, run


def test_ready_not_started_skips_a_task_on_its_own_live_or_queued_checks_and_pages_a_dead_one(
        env, monkeypatch, tmp_path):
    """check_unstarted and check_resume_wait: a woken wait whose own `ttp checks` run is live (running or
    waiting for a host checks slot) or queued for the daemon is held by that run, never 'held by nothing';
    one whose run is dead with no exit code still pages, as does a live one once its run ends."""
    from ttp import cli, resumefirst
    p, d, check = _ready_setup(env, monkeypatch)
    d.settling = lambda: False
    start = time.time()
    live, _ = _own_checks_wait(p, "5001", "live", tmp_path, start)
    queued, _ = _own_checks_wait(p, "5002", "queued", tmp_path, start)
    dead, _ = _own_checks_wait(p, "5003", "dead", tmp_path, start)
    check(start + 60)
    d.cfg["coordinator"]["resume_wait_min"] = 5
    monkeypatch.setattr(time, "time", lambda: start + 6 * 60)
    d.check_resume_wait()
    resumed = p.db.q("SELECT task FROM events WHERE fingerprint LIKE ?", (f"{resumefirst.FP}:%",))
    assert [r["task"] for r in resumed] == [dead], resumed
    got = check(start + 11 * 60)
    assert [e["task"] for e in got] == [dead], [(e["task"], e["text"]) for e in got]
    assert "held by nothing dispatch records as a hold" in got[0]["text"]
    assert len(check(start + 30 * 60)) == 1, "held ones stay held, the dead one is raised once"
    # The live run ends: nothing holds it now, so it counts from that check and pages after its threshold.
    (p.runs / "5001" / cli.CHECKS_RC).write_text("0\n")
    assert [e["task"] for e in check(start + 31 * 60)] == [dead]
    assert live in [e["task"] for e in check(start + 42 * 60)]
    assert queued not in [e["task"] for e in check(start + 42 * 60)]


def test_a_ready_task_in_a_kept_glm_window_wait_raises_nothing_before_its_bound(env, monkeypatch):
    """The wait for GLM's window is a known, bounded hold: no "held by nothing" event while it lasts;
    one whose bound passed is raised as before."""
    p, d, check = _ready_setup(env, monkeypatch)
    tid = p.db.add_task("urgent work", "s", kind="work", tier="light", origin="coordinator", priority=1)
    start = time.time()
    p.db.set_kv("glm_wait", {str(tid): {"since": start, "until": start + 900, "reason": "quota", "max_min": 15}})
    assert check(start + 150) == [] and check(start + 600) == []
    assert check(start + 1000) == []   # free of the hold: ready from this check on
    got = check(start + 1200)
    assert [e["task"] for e in got] == [tid] and "nothing dispatch records as a hold" in got[0]["text"]


def test_resume_wait_names_a_kept_glm_window_wait_as_a_hold_and_still_fires_past_its_bound(env, monkeypatch):
    """check_resume_wait: a woken wait that keeps a bounded wait for GLM's window is held by it, so no "held by
    nothing" observation is raised inside the bound; once the window has passed with the task still not started
    the observation is raised, and a raised one is retired as soon as the window wait is kept again."""
    from ttp import glmwait, resumefirst
    p, d, check = _ready_setup(env, monkeypatch)
    d.settling = lambda: False
    d.cfg["coordinator"]["resume_wait_min"] = 5
    start = time.time()
    tid = p.db.add_task("woken, waits for glm", "s", kind="code", tier="light", origin="coordinator")
    p.db.update_task(tid, not_before=start - 1, result=json.dumps(
        {"status": "waiting", "retry_when": "true", "waiting_since": start - 3600, "woke": "timer"}))
    p.db.set_kv(glmwait.KV, {str(tid): {"since": start, "until": start + 25 * 60, "reason": "busy_wait_expired",
                                        "tier": "light", "max_min": 30, "then": "Sonnet"}})

    def raised(at):
        monkeypatch.setattr(time, "time", lambda: at)
        d._resume_wait_checked = 0.0
        d.check_resume_wait()
        return p.db.q("SELECT status, text FROM events WHERE fingerprint LIKE ?", (f"{resumefirst.FP}:{tid}:%",))

    assert raised(start + 10 * 60) == [] and raised(start + 20 * 60) == []   # inside the bound: a known hold
    got = raised(start + 30 * 60)   # the window has passed and nothing started it
    assert len(got) == 1 and "nothing dispatch records as a hold" in got[0]["text"], got
    p.db.set_kv(glmwait.KV, {str(tid): {"since": start, "until": start + 60 * 60, "reason": "quota", "tier": "light",
                                        "max_min": 30, "then": "Sonnet"}})   # a later wait of the task
    assert [r["status"] for r in raised(start + 31 * 60)] == ["handled"], "retired once held again"


def test_ready_not_started_counts_a_glm_window_wait_inside_its_bound_as_a_hold_and_pages_a_past_one(env, monkeypatch):
    """check_unstarted: a queued task keeping a bounded wait for GLM's window is held by that wait, named in its
    hold record and never paged; once the window has passed with the task still not started, nothing holds it."""
    from ttp import glmwait
    p, d, check = _ready_setup(env, monkeypatch)
    d.settling = lambda: False
    start = time.time()
    tid = p.db.add_task("waits for glm", "s", kind="work", tier="light", origin="coordinator", priority=3)
    p.db.set_kv(glmwait.KV, {str(tid): {"since": start, "until": start + 25 * 60, "reason": "quota", "tier": "light",
                                        "max_min": 30, "then": "Sonnet"}})
    check(start + 60)
    assert check(start + 20 * 60) == [] and tid in d._unstarted_held
    assert check(start + 24 * 60) == []
    check(start + 40 * 60)   # the window has passed: nothing holds it now, so it counts from this check
    got = check(start + 52 * 60)
    assert [e["task"] for e in got] == [tid], got


def test_the_ready_check_keeps_the_cap_in_force_and_ready_state_at_a_waits_start_and_end(env, monkeypatch):
    """Each sight of a ready task keeps the limit in force, the runs counted against it (and how many have
    no live process) and whether the task was ready; the run's ready_wait carries the first and the last."""
    from ttp import readywait
    p, d, check = _ready_setup(env, monkeypatch)
    p.set_config("budget.max_parallel_workers", 1)
    d.cfg = p.config()
    d.gates = {}   # no provider gate: the project's own worker limit is the one in force
    busy = p.db.add_task("running work", "s", kind="work", tier="light", origin="coordinator", priority=3)
    p.db.x("INSERT INTO runs(task, role, started, status, provider) VALUES(?,?,?,?,?)",
           (busy, "worker", time.time(), "running", "claude"))
    monkeypatch.setattr(d, "_run_alive", lambda r: False)   # its process is gone: a slot no work holds
    tid = p.db.add_task("waiting work", "s", kind="work", tier="light", origin="coordinator", priority=3)
    p.db.x("UPDATE tasks SET status='running' WHERE id=?", (busy,))
    start = time.time()
    check(start + 60)
    check(start + 120)
    e = d._ready_acc[tid]
    want = {"key": "budget.max_parallel_workers", "limit": 1, "running": 1, "lost": 1, "ready": True}
    assert e["cap0"] == want and e["cap1"] == want, e
    rw = readywait.take(d._ready_acc, tid, start + 130, start, start + 120)
    assert rw["wait_cap"] == {"start": want, "end": want}, rw
    assert readywait.cap_record("resource", "k", 2, 2, 0)["ready"] is False   # held by a pause or lock: not ready
    assert "by" not in readywait.cap_record("project_cap", "k", 2, 2, 0)
    assert readywait.cap_record("machine_limit", "k", 2, 1, 0)["by"] == "machine_limit"   # not the project cap's doing


def _cap_seen(env, monkeypatch, gate_kw, running=3, hold=None, reserve=0, routed_to=None):
    """Run two ready checks of a held task under a provider gate; the cap record kept for its wait."""
    from ttp import budget as bud, throughput, urgent
    p, d, check = _ready_setup(env, monkeypatch)
    core = d.cfg.get("core_provider", "claude")
    d.gates = {core: bud.Gate(provider=core, **gate_kw)}
    if routed_to:
        d.gates[routed_to] = bud.Gate(provider=routed_to, max_parallel=2)
    for i in range(running):
        t = p.db.add_task(f"running {i}", "s", kind="work", tier="light", origin="coordinator", priority=3)
        p.db.x("UPDATE tasks SET status='running' WHERE id=?", (t,))
        p.db.x("INSERT INTO runs(task, role, started, status, provider) VALUES(?,?,?,?,?)",
               (t, "worker", time.time(), "running", core))
    monkeypatch.setattr(d, "_run_alive", lambda r: True)
    monkeypatch.setattr(urgent, "reserve_slots", lambda *a, **k: reserve)
    if hold:
        monkeypatch.setattr(d, "_start_hold", hold)
    tid = p.db.add_task("waiting work", "s", kind="work", tier="light", origin="coordinator", priority=3)
    start = time.time()
    check(start + 60)
    check(start + 120)
    rec = d._ready_acc[tid]["cap1"]
    return rec, throughput._cap_state(rec)


def test_the_ready_check_records_the_slot_count_the_start_hold_enforced_not_the_providers_limit(env, monkeypatch):
    """3 of 4 slots busy with one kept for urgent work: the task waits at its effective cap of 3, a wait at
    the cap, not idle capacity under the provider's 4."""
    rec, state = _cap_seen(env, monkeypatch, {"max_parallel": 4}, reserve=1)
    assert (rec["limit"], rec["running"], "by" in rec) == (3, 3, False), rec
    assert state == "capacity_contention", rec


def test_the_ready_check_does_not_read_a_closed_spend_gate_as_idle_capacity(env, monkeypatch):
    """Free slots under the provider's limit, held by a closed spend gate: not idle eligible capacity."""
    rec, state = _cap_seen(env, monkeypatch, {"max_parallel": 4, "allow_new_work": False})
    assert (rec["running"] < rec["limit"], rec["by"], state) == (True, "budget_gate", None), rec


def test_the_ready_check_does_not_read_a_routed_slot_wait_as_idle_capacity(env, monkeypatch):
    """Free slots under the provider's limit, held because the host's routed slots are full: the record
    names the route wait, not the provider's count."""
    def routed(task, provider, ctx, **kw):
        ctx.setdefault("route_wait", {})[task["id"]] = "glm"   # the provider its tier is routed to
        ctx.setdefault("slot", {})[task["id"]] = "glm"
        ctx.setdefault("full", {})[task["id"]] = 2
        return "gate"
    rec, state = _cap_seen(env, monkeypatch, {"max_parallel": 4}, hold=routed, routed_to="glm")
    assert (rec["by"], rec["limit"], rec["running"], state) == ("route_wait", 2, 0, None), rec   # glm's slots, not core's


def test_the_ready_check_records_a_glm_window_wait_as_a_hold_the_provider_window_made(env, monkeypatch):
    """A task waiting for GLM's window keeps a cap record naming it, which the daily line classes as capacity
    contention, not unknown."""
    from ttp import glmwait, throughput
    p, d, check = _ready_setup(env, monkeypatch)
    d.settling = lambda: False
    d.gates = {}
    start = time.time()
    tid = p.db.add_task("waits for glm", "s", kind="work", tier="light", origin="coordinator", priority=3)
    p.db.set_kv(glmwait.KV, {str(tid): {"since": start, "until": start + 25 * 60, "reason": "quota", "tier": "light",
                                        "max_min": 30, "then": "Sonnet"}})
    check(start + 60)
    check(start + 120)
    rec = d._ready_acc[tid]["cap1"]
    assert (rec["by"], rec["ready"], throughput._cap_state(rec)) == ("glm_window", True, "capacity_contention"), rec


def _live_continue_setup(env, result, order=True, hop=False):
    """A task that hands off `result` (its run dir's result.json), owning an open obligation when `order` (or, with
    `hop`, a `continue:` hop of the task that owns it); returns (project, task id, obligation key or None,
    check(age_s) -> the must-act events raised)."""
    from ttp import mustact, obligations, unstarted
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    p.set_config("chains.auto", False)   # no automatic hop: the follow-up waits for a turn
    tid = p.db.add_task("measure the chat lane", "s", kind="work", tier="standard", origin="coordinator")
    oid = obligations.add(p, "report the chat lane numbers (user msg #1)", owners=[tid]) if order else None
    if hop:
        p.db.update_task(tid, status="done")
        tid = p.db.add_task("continue: measure the chat lane, part 2", "s", kind="work", tier="standard",
                            origin="coordinator", parent=tid)
    p.db.update_task(tid, status="running")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(result))
    d = Daemon(p.base)
    d._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)

    def check(age_s):
        p.db.x("UPDATE events SET ts=? WHERE kind='followup_proposed'", (time.time() - age_s,))
        d._continues_checked = 0.0
        d.check_unqueued_continues()
        return p.db.q("SELECT * FROM events WHERE kind=? ORDER BY id", (mustact.LIVE_CONT_KIND,))
    return p, tid, oid, check


_LIVE_FUPS = [{"title": "continue: add the second model's lane", "spec": "Run the same rows on the other model."},
              {"title": "tidy the bench notes", "spec": "Merge the two notes."}]


def test_a_live_orders_continue_follow_up_from_a_waiting_hand_off_is_raised_once_after_15_min(env):
    """A waiting hand-off of a task that owns an open obligation records its `continue:` follow-up with an id
    (a later run overwrites the hand-off) and, 15 min on with no task taking it up, one must-act item names the
    obligation, the task and the follow-up: model-free, raised once, settled by a task_add that continues it."""
    from ttp import mustact, unstarted
    p, tid, oid, check = _live_continue_setup(env, {
        "status": "waiting", "summary": "first rows done", "waiting_for": "a free board", "retry_after_s": 900,
        "followups": _LIVE_FUPS})
    assert p.db.task(tid)["status"] == "queued"
    fup, plain = p.db.q("SELECT id, text, status, data FROM events WHERE task=? AND kind='followup_proposed' "
                        "ORDER BY id", (tid,))
    assert fup["status"] == "handled" and f"(id {fup['id']})" in fup["text"] \
        and json.loads(fup["data"])["title"] == _LIVE_FUPS[0]["title"], "the continue: one, with its id"
    assert plain["status"] == "handled" and json.loads(plain["data"])["title"] == _LIVE_FUPS[1]["title"]
    p.db.update_task(tid, result=json.dumps({"status": "done", "summary": "later run, no follow-ups"}))
    assert check(unstarted.LIVE_CONT_AFTER_S - 120) == [], "raised before 15 min"
    [ev] = check(unstarted.LIVE_CONT_AFTER_S + 60)
    it = mustact.item(ev)
    assert ev["status"] == "queued" and ev["task"] == tid and it["tasks"] == [tid] and it["obligations"] == [oid]
    assert oid in ev["text"] and f"#{tid}" in ev["text"] and _LIVE_FUPS[0]["title"] in ev["text"] \
        and f"drop-followup {fup['id']}" in ev["text"], ev["text"]
    assert it["key"] in mustact.block(p.db, [ev["id"]])
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    assert len(check(unstarted.LIVE_CONT_AFTER_S + 60)) == 1, "raised twice"
    # A second waiting hand-off with the same follow-up records no second id.
    run_dir = env["tmp"] / f"run-{tid}"
    (run_dir / "result.json").write_text(json.dumps({"status": "waiting", "summary": "more rows",
                                                     "waiting_for": "a free board", "followups": _LIVE_FUPS}))
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p.db.update_task(tid, status="running")
    Daemon(p.base)._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    assert len(p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))) == 2
    assert mustact.acted(it, [{"type": "task_add", "title": _LIVE_FUPS[0]["title"], "continues": tid}], [0])


def _waiting_handoff(env, followups, order=False):
    """A task whose run hands off `waiting` with `followups`; returns (project, task id, daemon, finish())."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    tid = p.db.add_task("soak the gate", "s", kind="work", tier="standard", origin="coordinator")
    if order:
        from ttp import obligations
        obligations.add(p, "report the gate numbers (user msg #1)", owners=[tid])
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    d = Daemon(p.base)

    def finish():
        p.db.update_task(tid, status="running")
        (run_dir / "result.json").write_text(json.dumps({"status": "waiting", "summary": "rows", "retry_after_s": 900,
                                                         "waiting_for": "a free board", "followups": followups}))
        d._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    finish()
    return p, tid, finish


def test_a_waiting_hand_off_records_every_follow_up_once_across_repeated_hand_offs(env):
    """Each follow-up of a waiting hand-off, `continue:` or not and of a task with no live order, gets one
    followup_proposed event; the task's next waiting hand-offs with the same titles record none."""
    fups = [{"title": "fix the gate's retry", "spec": "Retry once."}, {"title": "fix the gate's retry cache", "spec": "s"},
            {"title": "continue: soak part 2", "spec": "More rows."}]
    p, tid, finish = _waiting_handoff(env, fups)
    rows = p.db.q("SELECT id, text, status FROM events WHERE task=? AND kind='followup_proposed' ORDER BY id", (tid,))
    assert [r["status"] for r in rows] == ["handled"] * 2 and all(f"(id {r['id']})" in r["text"] for r in rows)
    assert [json.loads(r["data"])["title"] for r in p.db.q(
        "SELECT data FROM events WHERE task=? AND kind='followup_proposed' ORDER BY id", (tid,))] \
        == ["fix the gate's retry", "fix the gate's retry cache"], "a continue: of a task with no live order is skipped"
    finish()
    finish()
    assert len(p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))) == 2


def test_a_waiting_hand_off_that_adds_a_follow_up_later_records_only_the_new_one(env):
    p, tid, finish = _waiting_handoff(env, [{"title": "tidy the notes", "spec": "s"}])
    run_dir = env["tmp"] / f"run-{tid}"
    r = json.loads((run_dir / "result.json").read_text())
    r["followups"].append({"title": "fix the gate's retry", "spec": "s"})
    (run_dir / "result.json").write_text(json.dumps(r))
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p.db.update_task(tid, status="running")
    Daemon(p.base)._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    assert len(p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))) == 2


def test_a_waiting_hand_off_files_its_upstream_note_once_and_records_it(env):
    """An `upstream:` follow-up of a waiting hand-off is filed in the inbox (as a done hand-off's is), once across
    repeated hand-offs, so `ttp task show` can say it was filed."""
    from ttp import unstarted, upstream
    note = {"title": "upstream: the daemon drops a follow-up", "spec": "The tt-project daemon drops it."}
    p, tid, finish = _waiting_handoff(env, [note])
    finish()
    assert len(p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))) == 1
    inbox = upstream.path().read_text().splitlines()
    assert len(inbox) == 1 and "the daemon drops a follow-up" in inbox[0]
    [line] = unstarted.show_lines(p.db, p.db.task(tid), p.name)[1:]
    assert line.startswith("- ") and "(no id" not in line, line
    assert unstarted.open_followups(p.db, time.time()) == [], "an upstream: note is owned by the inbox"


def test_an_open_follow_up_keeps_its_title_after_a_later_hand_off_drops_it(env):
    from ttp import unstarted
    p, tid, finish = _waiting_handoff(env, [{"title": "tidy the notes", "spec": "s"}])
    p.db.update_task(tid, result=json.dumps({"status": "waiting", "summary": "again", "followups": []}))
    assert [f["title"] for f in unstarted.open_followups(p.db, time.time())] == ["tidy the notes"]


def test_a_follow_up_a_waiting_hand_off_recorded_keeps_one_event_when_the_final_hand_off_carries_it(env):
    """The waiting hand-off's follow-ups ride into the task's final hand-off; the done path records only the new ones."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p, tid, finish = _waiting_handoff(env, [{"title": "tidy the notes", "spec": "s"}])
    run_dir = env["tmp"] / f"run-{tid}"
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "rows", "followups": [
        {"title": "tidy the notes", "spec": "s"}, {"title": "fix the gate's retry", "spec": "s"}]}))
    p.db.update_task(tid, status="running")
    Daemon(p.base)._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    titles = [json.loads(r["data"])["title"] for r in p.db.q(
        "SELECT data FROM events WHERE task=? AND kind='followup_proposed' ORDER BY id", (tid,))]
    assert titles == ["tidy the notes", "fix the gate's retry"], titles
    assert [r["status"] for r in p.db.q("SELECT status FROM events WHERE task=? AND kind='followup_proposed' "
                                        "ORDER BY id", (tid,))] == ["queued", "queued"], "the final hand-off wakes the coordinator"


def test_a_final_hand_off_does_not_file_again_a_note_its_waiting_hand_off_filed(env, monkeypatch):
    from ttp import upstream
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    note = {"title": "upstream: the daemon drops a follow-up", "spec": "The tt-project daemon drops it."}
    p, tid, finish = _waiting_handoff(env, [note])
    seen = []
    real = upstream.append
    monkeypatch.setattr(upstream, "append", lambda name, task, fups: seen.append(list(fups)) or real(name, task, fups))
    run_dir = env["tmp"] / f"run-{tid}"
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "rows", "followups": [note]}))
    p.db.update_task(tid, status="running")
    Daemon(p.base)._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    assert seen == [[]], seen


def test_a_repeated_waiting_hand_off_does_not_file_an_upstream_note_again(env):
    from ttp import upstream
    note = {"title": "upstream: the daemon drops a follow-up", "spec": "The tt-project daemon drops it."}
    p, tid, finish = _waiting_handoff(env, [note])
    before = upstream.path().read_text()
    finish()
    assert upstream.path().read_text() == before and len(before.splitlines()) == 1


def test_a_final_hand_off_rewrites_the_recorded_event_with_its_own_spec_and_start_fields(env):
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p, tid, finish = _waiting_handoff(env, [{"title": "tidy the notes", "spec": "old spec"}])
    [eid] = [r["id"] for r in p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))]
    run_dir = env["tmp"] / f"run-{tid}"
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "rows", "followups": [
        {"title": "tidy the notes", "spec": "new spec", "start_after": "3d"}]}))
    p.db.update_task(tid, status="running")
    Daemon(p.base)._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    row = p.db.one("SELECT status, text FROM events WHERE id=?", (eid,))
    assert row["status"] == "queued" and "new spec" in row["text"] and "old spec" not in row["text"]
    assert "[start_after: 3d]" in row["text"] and f"(id {eid})" in row["text"], row["text"]


def test_task_show_gives_the_id_of_an_upstream_follow_up_kept_as_the_projects_own(env):
    """An `upstream:` follow-up naming nothing of tt-project is recorded without its prefix; task show finds its id."""
    from ttp import unstarted
    p, tid, finish = _waiting_handoff(env, [{"title": "upstream: fix the box's fan curve", "spec": "Tune the fan."}])
    [eid] = [r["id"] for r in p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))]
    [line] = unstarted.show_lines(p.db, p.db.task(tid), p.name)[1:]
    assert line.startswith(f"- {eid}: fix the box's fan curve"), line


def test_a_final_hand_off_marks_a_recorded_follow_up_folded_when_it_folds_it(env):
    """A follow-up a waiting hand-off recorded that the final hand-off folds into an open task is marked folded."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p, tid, finish = _waiting_handoff(env, [{"title": "tidy the notes", "spec": "s"}])
    [eid] = [r["id"] for r in p.db.q("SELECT id FROM events WHERE task=? AND kind='followup_proposed'", (tid,))]
    d = Daemon(p.base)
    d_fold = lambda *a, **k: {id(a[3][0]): (99, "an open task")}
    import ttp.fupfold as fupfold
    orig = fupfold.fold
    fupfold.fold = d_fold
    try:
        run_dir = env["tmp"] / f"run-{tid}"
        (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "rows",
                                                         "followups": [{"title": "tidy the notes", "spec": "s"}]}))
        p.db.update_task(tid, status="running")
        d._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    finally:
        fupfold.fold = orig
    row = p.db.one("SELECT status, text FROM events WHERE id=?", (eid,))
    assert row["status"] == "handled" and "(folded into #99" in row["text"] and f"(id {eid})" in row["text"], dict(row)


def test_task_show_says_filed_as_an_upstream_note_only_for_a_note_the_inbox_holds(env, capsys):
    """An id-less follow-up reads 'filed as an upstream note' only when it is an `upstream:` one the inbox holds;
    any other is unrecorded, with the command that shows the task."""
    from ttp import unstarted, upstream
    p = make(env)
    tid = p.db.add_task("soak the gate", "s", kind="work", tier="standard")
    note = {"title": "upstream: the daemon drops a follow-up", "spec": "The daemon drops it."}
    plain = {"title": "tidy the notes", "spec": "s"}
    p.db.update_task(tid, result=json.dumps({"status": "done", "summary": "x", "followups": [note, plain]}))
    task = p.db.task(tid)
    unfiled, other = unstarted.show_lines(p.db, task, p.name)[1:]
    assert "filed as an upstream note" not in unfiled, unfiled
    assert other == f"- (no id: not recorded; see `ttp task {p.name} show {tid}`): tidy the notes", other
    upstream.append(p.name, tid, [note])
    filed, other = unstarted.show_lines(p.db, task, p.name)[1:]
    assert filed == "- (no id: it was filed as an upstream note): upstream: the daemon drops a follow-up", filed
    assert "filed as an upstream note" not in other


def test_a_live_orders_continue_follow_up_the_coordinator_dropped_is_not_raised(env):
    from ttp import unstarted
    p, tid, oid, check = _live_continue_setup(env, {"status": "done", "summary": "rows done",
                                                    "followups": _LIVE_FUPS})
    [fup] = [e for e in p.db.q("SELECT id, text FROM events WHERE task=? AND kind='followup_proposed'", (tid,))
             if _LIVE_FUPS[0]["title"] in e["text"]]
    unstarted.drop_followup(p.db, fup["id"], "the other lane is out of scope")
    assert check(unstarted.LIVE_CONT_AFTER_S + 60) == [], "a dropped follow-up was raised"


def test_a_live_orders_continue_follow_up_a_task_took_up_is_not_raised(env):
    """A done hand-off's `continue:` follow-up the daemon queued as the next hop is taken up: nothing to raise."""
    from ttp import chaincap, unstarted
    p, tid, oid, check = _live_continue_setup(env, {"status": "done", "summary": "rows done",
                                                    "followups": _LIVE_FUPS})
    assert [chaincap.prev_of(t) for t in p.db.q("SELECT * FROM tasks WHERE id>?", (tid,))] == [tid]
    assert check(unstarted.LIVE_CONT_AFTER_S + 60) == [], "a follow-up a task took up was raised"


def test_a_live_orders_continue_follow_up_past_the_cap_of_a_hop_is_raised_and_a_drop_settles_it(env):
    """A `continue:` follow-up past the per-hand-off cap, from a hop of the order's owner, keeps its id and is
    raised once; dropping it then settles the item with no second wake."""
    from ttp import daemon, mustact, unstarted
    fups = [{"title": f"note {n}", "spec": "s"} for n in range(daemon.MAX_FOLLOWUPS)] + [
        {"title": "continue: add the third model's lane", "spec": "Run the rows on the third model."}]
    p, tid, oid, check = _live_continue_setup(env, {"status": "done", "summary": "rows done", "followups": fups},
                                              hop=True)
    [ev] = check(unstarted.LIVE_CONT_AFTER_S + 60)
    it = mustact.item(ev)
    assert it["tasks"] == [tid] and it["obligations"] == [oid] and fups[-1]["title"] in ev["text"]
    unstarted.drop_followup(p.db, it["followup"], "the third lane is out of scope")
    assert mustact.settle(p, [ev["id"]], [{"type": "noop"}], [], time.time()) == []
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (mustact.REWAKE_KIND,)), "a dropped follow-up re-woke"


def test_a_continue_follow_up_of_a_task_with_no_live_order_keeps_the_30_min_check_only(env):
    from ttp import unstarted
    p, tid, _, check = _live_continue_setup(env, {"status": "done", "summary": "rows done",
                                                  "followups": _LIVE_FUPS}, order=False)
    assert check(unstarted.LIVE_CONT_AFTER_S + 60) == []
    assert check(unstarted.MAX_AGE_S - 60) == []
