# Repeat high events: highfold.py. A high or critical event a coordinator turn already met and decided
# nothing on is folded into that turn within coordinator.high_fold_window_s; new, changed, user, acted-on or
# out-of-window ones still wake. Exec'd into test_tt_project_runtime.py: make, _batch_setup and _turn_within
# are in scope.


def _high(p, clock, text, kind="stale_gate", task=7, source="daemon", severity="high", fp=None):
    return p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task) VALUES(?,?,?,?,?,?,?,?)",
                  (clock[0], source, kind, fp or f"{kind}:{task}:{clock[0]:.0f}", severity, text, "queued", task))


def _after_turn(p, d, ids, decided, run=1):
    """What the daemon does when a turn that met `ids` ends: settle them and remember them."""
    from ttp import highfold
    p.db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
    highfold.record(p.db, d.cfg, ids, decided, run, now=time.time())


def test_a_repeat_high_event_after_a_no_op_turn_is_folded_and_counted(env, monkeypatch):
    """The same high event (task, kind, text with numbers masked) within the window of a turn that decided
    nothing starts no turn; it is marked handled and counted in wake_decisions (gate repeat)."""
    from ttp import highfold, wakesettle
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    first = _high(p, clock, "task #7 sits behind a gate that cannot clear: box keeps failing for 31 min")
    assert _turn_within(d, clock, starts, 120), "a first high event must wake"
    _after_turn(p, d, [first], decided=False)
    clock[0] += 600
    second = _high(p, clock, "task #7 sits behind a gate that cannot clear: box keeps failing for 44 min")
    assert not _turn_within(d, clock, starts, 1800), "a repeat of a seen, left-alone high event woke a turn"
    assert p.db.one("SELECT status FROM events WHERE id=?", (second,))["status"] == "handled"
    assert wakesettle.summary(p.db, 0)["gates"][highfold.GATE]["skip"] == 1


def test_a_new_changed_acted_on_user_or_late_high_event_still_wakes_at_once(env, monkeypatch):
    """Another task, another text, a raised severity, a signature a turn acted on, a user source, a critical event of a task
    a deadline hangs on and a repeat past the window each wake; so does a high event no turn has met."""
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    seen = _high(p, clock, "gate cannot clear")
    acted = _high(p, clock, "needs a decision", kind="pr_findings", task=8)
    _after_turn(p, d, [seen], decided=False)
    _after_turn(p, d, [acted], decided=True)
    deadline = p.db.add_task("deadline", "urgent: the user waits\ns")
    for case in ({"text": "gate cannot clear", "task": 9}, {"text": "gate is different now", "kind": "task_failed"},
                 {"text": "needs a decision", "task": 8, "kind": "pr_findings"},
                 {"text": "gate cannot clear", "source": "user"},
                 {"text": "gate cannot clear", "severity": "critical"},
                 {"text": "gate cannot clear", "severity": "critical", "task": deadline}):
        clock[0] += 60
        _high(p, clock, case.pop("text"), **case)
        assert _turn_within(d, clock, starts, 120), f"{case} must still wake"
        p.db.x("UPDATE events SET status='handled' WHERE status='queued'")
    clock[0] += 7 * 3600
    _high(p, clock, "gate cannot clear")
    assert _turn_within(d, clock, starts, 120), "a repeat past the window must reach a turn again"


def test_a_user_message_wakes_with_a_repeat_high_event_and_the_fold_can_be_turned_off(env, monkeypatch):
    from ttp import highfold
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    seen = _high(p, clock, "gate cannot clear")
    _after_turn(p, d, [seen], decided=False)
    again = _high(p, clock, "gate cannot clear")
    assert highfold.screen(p.db, {"coordinator": {"high_fold_window_s": 0}},
                           [{"id": again, "kind": "stale_gate", "severity": "high", "source": "daemon", "task": 7}],
                           clock[0]), "window 0 must turn the fold off"
    p.db.x("INSERT INTO messages(ts, chat, direction, provenance, text, handled) VALUES(?,?,?,?,?,0)",
           (clock[0], "main", "in", "user", "status?"))
    assert _turn_within(d, clock, starts, 120), "a user message must wake with the repeat in its batch"


def test_a_high_blocked_hand_off_that_waits_on_its_own_probe_is_folded_the_first_time_and_others_wake(env):
    """A task_blocked high event of a task blocked with a retry_when probe (or an until/start_when wait) is
    marked handled and counted (gate anchored); an ask-anchored block, a block with no wait, a task no longer
    blocked and a deadline task's block stay queued, so they still wake."""
    from ttp import highfold, wakesettle
    p = make(env)
    now = time.time()
    hand = json.dumps({"status": "blocked", "retry_when": "test -e /x/ok || exit 1"})

    def block(title, status="blocked", spec="s", **kw):
        t = p.db.add_task(title, spec)
        p.db.update_task(t, status=status, **kw)
        return t

    def event(t, severity="high"):
        i = p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task) VALUES(?,?,?,?,?,?,?,?)",
                   (now, f"task:{t}", "task_blocked", f"task_blocked:{t}", severity, f"#{t} is blocked: x", "queued", t))
        return {"id": i, "kind": "task_blocked", "severity": severity, "source": f"task:{t}", "task": t}

    folded = [event(t) for t in (block("probe", result=hand), block("deferred", labels=["start_when:test -e /y || exit 1"]),
                                 block("anchored", labels=["waits:until:2099-01-01"]))]
    wakes = [event(t) for t in (block("ask", labels=["waits:ask:5"], result=hand),
                                block("bare", result=json.dumps({"status": "blocked", "retry_when": "now"})),
                                block("moved on", status="queued", result=hand))]
    wakes.append(event(block("deadline", spec="urgent: the user waits\\ns", result=hand), "critical"))
    left = highfold.screen(p.db, p.config(), folded + wakes, now)
    assert [e["id"] for e in left] == [e["id"] for e in wakes]
    status = {r["id"]: r["status"] for r in p.db.q("SELECT id, status FROM events")}
    assert {status[e["id"]] for e in folded} == {"handled"} and {status[e["id"]] for e in wakes} == {"queued"}
    assert wakesettle.summary(p.db, 0)["gates"][highfold.ANCHORED_GATE]["skip"] == 1


def _gate(p, clock, text, task=7, cause="down:box-a", since=None, **kw):
    """A stale_gate event as stalegates raises it: its fingerprint ends with the time the gate began."""
    return _high(p, clock, text, task=task, fp=f"stale_gate:{task}:{cause}:{since or clock[0]:.0f}", **kw)


def test_a_repeat_stale_gate_with_only_its_reason_changed_is_folded_after_any_turn_that_met_it(env, monkeypatch):
    """A stale_gate event is keyed by its gate (task, cause, machine) and the task's gate labels, not its text or
    the time the gate began: the same gate raised again with another job named in its reason, after a turn that
    answered it with a task_update (decided) or a noop, starts no turn."""
    from ttp import highfold, wakesettle
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    first = _gate(p, clock, "box-a keeps failing its tasks; detached job one alive, no progress for 31 min", since=100)
    assert _turn_within(d, clock, starts, 120), "a first stale_gate must wake"
    _after_turn(p, d, [first], decided=True)
    clock[0] += 900
    second = _gate(p, clock, "box-a keeps failing its tasks. It names the machine itself: re-home it", since=900)
    assert not _turn_within(d, clock, starts, 1800), "a stale_gate with the same gate woke a turn"
    assert p.db.one("SELECT status FROM events WHERE id=?", (second,))["status"] == "handled"
    assert wakesettle.summary(p.db, 0)["gates"][highfold.GATE]["skip"] == 1


def test_a_new_episode_of_an_outage_item_is_not_folded_into_the_one_a_turn_already_met(env, monkeypatch):
    """An outage record's stale_gate event ends its fingerprint in the record's episode, which material_key
    keeps: a later episode (a changed reason, a reopened record) is a new signature and wakes, where an
    ordinary stale_gate event of the same task and text would be folded."""
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    first = _high(p, clock, "3 items wait on box-a", task=7, fp="stale_gate:outage:box-a:1000")
    assert _turn_within(d, clock, starts, 120), "a first outage item must wake"
    _after_turn(p, d, [first], decided=False)
    clock[0] += 600
    _high(p, clock, "3 items wait on box-a", task=7, fp="stale_gate:outage:box-a:2000")
    assert _turn_within(d, clock, starts, 1800), "a new episode of the outage was folded"


def test_a_stale_gate_whose_gate_changed_or_whose_window_passed_wakes_and_other_high_events_are_unaffected(env, monkeypatch):
    """A new machine, a new probe on the task, a changed task status, another task or the window passing wakes
    again; a non-stale_gate high event of a turn that decided on it still wakes, and one it left alone still folds
    by its masked text."""
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    t = p.db.add_task("gated", "s")
    p.db.update_task(t, labels=["start_when:test -e /a || exit 1"])
    seen = _gate(p, clock, "box-a keeps failing", task=t)
    acted = _high(p, clock, "needs a decision", kind="task_failed", task=t)
    left = _high(p, clock, "box load 31", kind="task_failed", task=t, source="watcher")
    _after_turn(p, d, [seen, left], decided=False)
    _after_turn(p, d, [acted], decided=True)
    p.db.x("UPDATE events SET status='handled'")
    clock[0] += 60
    folded = _high(p, clock, "box load 44", kind="task_failed", task=t, source="watcher")
    assert not _turn_within(d, clock, starts, 120), "a masked-number repeat of another kind must still fold"
    assert p.db.one("SELECT status FROM events WHERE id=?", (folded,))["status"] == "handled"
    _high(p, clock, "needs a decision", kind="task_failed", task=t)
    assert _turn_within(d, clock, starts, 120), "a repeat of a high event a turn acted on must wake"
    p.db.x("UPDATE events SET status='handled' WHERE status='queued'")
    for change in ("machine", "probe", "status", "task"):
        clock[0] += 60
        if change == "machine":
            _gate(p, clock, "box-a keeps failing", task=t, cause="down:box-b")
        elif change == "probe":
            p.db.update_task(t, labels=["start_when:test -e /b || exit 1"])
            _gate(p, clock, "box-a keeps failing", task=t)
        elif change == "status":
            p.db.update_task(t, status="blocked")
            _gate(p, clock, "box-a keeps failing", task=t)
        else:
            _gate(p, clock, "box-a keeps failing", task=t + 1)
        assert _turn_within(d, clock, starts, 120), f"a changed {change} must wake"
        p.db.x("UPDATE events SET status='handled' WHERE status='queued'")
    p.db.update_task(t, status="queued", labels=["start_when:test -e /a || exit 1"])
    clock[0] += 7 * 3600
    _gate(p, clock, "box-a keeps failing", task=t)
    assert _turn_within(d, clock, starts, 120), "a stale_gate past the window must reach a turn again"


def _skips(p, gate):
    from ttp import wakesettle
    return (wakesettle.summary(p.db, 0)["gates"].get(gate) or {}).get("skip", 0)


def _pre_setup(env, monkeypatch):
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    return p, d, clock, starts


def test_a_high_event_an_open_task_owns_is_pre_screened_and_counted(env, monkeypatch):
    """An open task's spec carries its fingerprint: no turn; the owner gone (done) or the event critical, it wakes."""
    from ttp import highfold
    p, d, clock, starts = _pre_setup(env, monkeypatch)
    fp = "route_down:fingerprint-abcdef"
    p.db.add_task("track it", f"Context: the condition {fp} is being worked.")
    ev = _high(p, clock, "the route is down for 40 min", kind="route_down", task=None, fp=fp)
    assert not _turn_within(d, clock, starts, 120), "a fingerprint named in an open task's spec must pre-screen"
    assert p.db.one("SELECT status FROM events WHERE id=?", (ev,))["status"] == "handled"
    assert _skips(p, highfold.PRESCREEN_GATE) == 1
    clock[0] += 60
    _high(p, clock, "the route is down for 45 min", kind="route_down", task=None, fp=fp, severity="critical")
    assert _turn_within(d, clock, starts, 120), "a critical event always wakes"
    p.db.x("UPDATE events SET status='handled' WHERE status='queued'")
    p.db.x("UPDATE tasks SET status='done'")
    clock[0] += 60
    _high(p, clock, "the route is down for 55 min", kind="route_down", task=None, fp=fp)
    assert _turn_within(d, clock, starts, 120), "with no open owner the event wakes"


def test_a_high_event_about_a_paused_resource_is_pre_screened_unless_critical_or_about_a_user_message(env, monkeypatch):
    from ttp import highfold
    p, d, clock, starts = _pre_setup(env, monkeypatch)
    p.db.add_task("unrelated work", "Do it.")
    p.db.set_kv("paused_resources", {"box-a": {"reason": "the user's hold", "since": clock[0], "by": "user"}})
    _high(p, clock, "box-a lost its link", kind="box_down", task=None, fp="box_down:box-a")
    assert not _turn_within(d, clock, starts, 120), "an event about a paused resource woke a turn"
    assert _skips(p, highfold.PRESCREEN_GATE) == 1
    from ttp import wakesettle
    assert "prescreen 1" in wakesettle.line(p.db, 0), "the daily review counts the pre-screened high events"
    assert "box-a" in p.db.paused_resources(), "a pause is never lifted or moved"
    for sev, text in (("critical", "box-a lost its link"), ("high", "box-a is down; user msg #12 asked about it")):
        clock[0] += 60
        _high(p, clock, text, kind="box_down", task=None, fp="box_down:box-a", severity=sev)
        assert _turn_within(d, clock, starts, 120), f"{sev} {text!r} must wake"
        p.db.x("UPDATE events SET status='handled' WHERE status='queued'")


def test_a_high_event_about_a_machine_under_a_known_outage_is_pre_screened_the_first_time_too(env, monkeypatch):
    from ttp import highfold, machine_ledger as ml, machines as mm
    p, d, clock, starts = _pre_setup(env, monkeypatch)
    mm.add("box-a", tags="device")
    p.db.add_task("unrelated work", "Do it.")
    ml.set_outage("box-a", "route down", p.name, "6h", now=time.time())
    _high(p, clock, "box-a lost its link", kind="box_down", task=None, fp="box_down:box-a")
    assert not _turn_within(d, clock, starts, 120), "an event about a known-outage machine woke a turn"
    assert _skips(p, highfold.PRESCREEN_GATE) == 1
    clock[0] += 60
    _high(p, clock, "box-b lost its link", kind="box_down", task=None, fp="box_down:box-b")
    assert _turn_within(d, clock, starts, 120), "another machine still wakes"


def test_a_watcher_observation_under_a_pause_or_known_outage_is_counted_not_woken(env, monkeypatch):
    """The watcher's schedule names a machine or resource that is paused or recorded as down: the
    observation is recorded muted and counted; another watcher still wakes. No observation_mute is needed."""
    from ttp import highfold, machine_ledger as ml
    from ttp import machines as mm
    p, d, clock, starts = _pre_setup(env, monkeypatch)
    mm.add("box-a", tags="device")
    now = time.time()
    p.db.x("INSERT INTO schedules(name, kind, every_s, payload, enabled) VALUES(?,?,?,?,1)",
           ("idle-runner", "command", 600, json.dumps({"command": "true", "heal": {"check": "true", "machine": "box-a"}})))
    p.db.x("INSERT INTO schedules(name, kind, every_s, payload, enabled) VALUES(?,?,?,?,1)",
           ("other", "command", 600, json.dumps({"command": "true", "heal": {"check": "true", "machine": "box-b"}})))
    d.observe("watcher:idle-runner", "bench runner idle on box-a", "high")
    assert p.db.one("SELECT status FROM events WHERE source='watcher:idle-runner'")["status"] == "queued"
    p.db.x("UPDATE events SET status='handled'")
    ml.set_outage("box-a", "route down", p.name, "6h", now=now)
    d.observe("watcher:idle-runner", "bench runner stalled on box-a", "high", repeat=True)
    assert p.db.one("SELECT status FROM events WHERE source='watcher:idle-runner' ORDER BY id DESC")["status"] == "muted"
    assert _skips(p, highfold.OBSERVATION_GATE) == 1
    d.observe("watcher:other", "something else broke", "high")
    assert p.db.one("SELECT status FROM events WHERE source='watcher:other'")["status"] == "queued"
    p.db.set_kv("paused_resources", {"box-b": {"reason": "hold", "since": now, "by": "user"}})
    d.observe("watcher:other", "something else is still broken", "high", repeat=True)
    assert p.db.one("SELECT status FROM events WHERE source='watcher:other' ORDER BY id DESC")["status"] == "muted"


def _wait_event(p, now, task, kind, text, severity="high"):
    i = p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task) VALUES(?,?,?,?,?,?,?,?)",
               (now, "daemon", kind, f"{kind}:{task}:{now:.0f}:{text[:8]}", severity, text, "queued", task))
    return {"id": i, "kind": kind, "severity": severity, "source": "daemon", "task": task, "ts": now}


def _own_wait_task(p, title="soak", probe="test -e x.done"):
    t = p.db.add_task(title, "s")
    p.db.update_task(t, status="queued", labels=[f"start_when:{probe}"])
    return t


def test_a_repeat_own_job_queue_wait_with_new_probe_words_is_folded_after_a_no_op_turn(env):
    """A `qwait-<task>-own` event quotes its probe's last words, so its text changes; it is folded by task and
    state (gate wait-own) once a no-op turn met one, while its task waits on its own start probe. The first
    one, one after a turn that acted, one whose task state changed and one of another task still wake."""
    from ttp import highfold, wakesettle
    p = make(env)
    now = time.time()
    t, other = _own_wait_task(p), _own_wait_task(p, "other")

    def wait(task, says):
        return _wait_event(p, now, task, "queue_wait", f"qwait-{task}-own: urgent #{task} has waited 41 min. Its probe last said: {says}")

    first = wait(t, "first part done")
    assert [e["id"] for e in highfold.screen(p.db, p.config(), [first], now)] == [first["id"]], "the first one wakes"
    _after_turn_at(p, [first["id"]], decided=False, now=now)
    again, elsewhere = wait(t, "second part done"), wait(other, "second part done")
    left = highfold.screen(p.db, p.config(), [again, elsewhere], now + 60)
    assert [e["id"] for e in left] == [elsewhere["id"]], "another task's first wait still wakes"
    assert wakesettle.summary(p.db, 0, now + 3600)["gates"][highfold.WAIT_GATE]["skip"] == 1
    p.db.update_task(t, status="blocked")
    later = wait(t, "all done")
    assert highfold.screen(p.db, p.config(), [later], now + 120) == [later], "a changed task state wakes"
    _after_turn_at(p, [later["id"]], decided=True, now=now + 130)
    after_act = wait(t, "third part done")
    assert highfold.screen(p.db, p.config(), [after_act], now + 140) == [after_act], "a turn that acted clears it"


def test_a_repeat_own_queue_wait_with_changed_options_wakes(env):
    from ttp import highfold, queuewait
    p = make(env)
    now = time.time()
    t = _own_wait_task(p)

    def wait(opts):
        e = _wait_event(p, now, t, "queue_wait", f"qwait-{t}-own: waited 40 min. Options: {opts}")
        p.db.x("UPDATE events SET data=? WHERE id=?", (json.dumps({queuewait.FOLD: {"opts": opts}}), e["id"]))
        return e

    first = wait([queuewait.NO_OPTION])
    _after_turn_at(p, [first["id"]], decided=False, now=now)
    same = wait([queuewait.NO_OPTION])
    assert highfold.screen(p.db, p.config(), [same], now + 60) == [], "the same options: folded"
    changed = wait(["raise the cap"])
    assert highfold.screen(p.db, p.config(), [changed], now + 120) == [changed], "new options are a new fact"


def test_an_own_queue_wait_on_the_tasks_detached_jobs_always_wakes(env):
    """The scan raises such a wait once its jobs ended or failed, which is a new fact."""
    from ttp import highfold
    p = make(env)
    now = time.time()
    t = _own_wait_task(p, probe="ttp detach --check x.rc")
    first = _wait_event(p, now, t, "queue_wait", f"qwait-{t}-own: waited 40 min")
    _after_turn_at(p, [first["id"]], decided=False, now=now)
    again = _wait_event(p, now + 60, t, "queue_wait", f"qwait-{t}-own: waited 41 min, probe said: step failed")
    assert highfold.screen(p.db, p.config(), [again], now + 60) == [again]


def _after_turn_at(p, ids, decided, now):
    from ttp import highfold
    p.db.x(f"UPDATE events SET status='handled' WHERE id IN ({','.join('?' * len(ids))})", ids)
    highfold.record(p.db, p.config(), ids, decided, 1, now=now)


def test_a_high_task_blocked_that_its_reply_due_already_carries_is_folded_and_others_wake(env):
    from ttp import highfold, wakesettle
    p = make(env)
    now = time.time()

    def blocked(title):
        t = p.db.add_task(title, "s")
        p.db.update_task(t, status="blocked")
        return t, _wait_event(p, now, t, "task_blocked", f"#{t} is blocked: needs a decision")

    def reply_due(t, at):
        p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
               (at, f"task:{t}", "reply_due", "normal", f"#{t} finished", "queued", t))

    (a, paired), (b, alone), (c, stale) = blocked("a"), blocked("b"), blocked("c")
    reply_due(a, now + 20)
    reply_due(c, now - 3600)
    left = highfold.screen(p.db, p.config(), [paired, alone, stale], now)
    assert [e["id"] for e in left] == [alone["id"], stale["id"]]
    assert wakesettle.summary(p.db, 0)["gates"][highfold.WAIT_GATE]["skip"] == 1


def test_a_repeat_high_hold_escalate_of_a_task_on_its_own_probe_is_folded_after_a_no_op_turn(env):
    """Only while the task still waits model-free on a probe, in the same state, after a turn that decided nothing."""
    from ttp import highfold
    p = make(env)
    now = time.time()
    waiting, bare = _own_wait_task(p), p.db.add_task("bare", "s")
    p.db.update_task(bare, status="queued")
    ev = lambda t, at: _wait_event(p, at, t, "hold_escalate", f"#{t} held 20 min: gate {chr(97 + int(at - now) // 60)}", "high")   # noqa: E731
    seeds = [ev(waiting, now), ev(bare, now)]
    assert highfold.screen(p.db, p.config(), seeds, now) == seeds, "the first of each wakes"
    _after_turn_at(p, [e["id"] for e in seeds], decided=False, now=now)
    repeats = [ev(waiting, now + 60), ev(bare, now + 60)]
    left = highfold.screen(p.db, p.config(), repeats, now + 60)
    assert [e["id"] for e in left] == [repeats[1]["id"]], "no probe to wait on: it wakes"
    p.db.update_task(waiting, status="blocked")
    moved = ev(waiting, now + 120)
    assert highfold.screen(p.db, p.config(), [moved], now + 120) == [moved], "a changed task state wakes"
    for sev in ("critical", "normal"):
        e = _wait_event(p, now + 180, waiting, "hold_escalate", f"#{waiting} held", sev)
        assert highfold.screen(p.db, p.config(), [e], now + 180) == [e]


def test_a_repeat_own_wait_event_citing_a_user_message_still_wakes(env):
    from ttp import highfold
    p = make(env)
    now = time.time()
    t = _own_wait_task(p)
    first = _wait_event(p, now, t, "queue_wait", f"qwait-{t}-own: waited 40 min")
    _after_turn_at(p, [first["id"]], decided=False, now=now)
    again = _wait_event(p, now + 60, t, "queue_wait", f"qwait-{t}-own: waited 41 min, per the user msg asked")
    assert highfold.screen(p.db, p.config(), [again], now + 60) == [again]


def _watcher_high(p, d, clock, text, key=None, episode=None):
    """A high observation the way the daemon files it: through observe, so its issue carries the key."""
    last = p.db.one("SELECT COALESCE(MAX(id), 0) n FROM events")["n"]
    d.observe("watcher:box-hang", text, "high", repeat=True, key=key, episode=episode)   # repeat: each line is an event
    clock[0] += 1
    row = p.db.one("SELECT id FROM events WHERE source='watcher:box-hang' ORDER BY id DESC LIMIT 1")
    assert row and row["id"] > last, "the observation filed no event"
    return row["id"]


def test_a_keyed_watcher_observation_with_a_new_key_is_never_folded_as_a_repeat(env, monkeypatch):
    """Texts that differ only in numbers mask to one signature, but a new `key` (or episode) is a new condition:
    it still wakes after a no-op turn met the other key. The same key is folded; an unkeyed repeat folds as before."""
    from ttp import highfold
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    now = time.time()
    first = _watcher_high(p, d, clock, "hang on box-a chip 25 at 1609", key="hang:box-a:202612141609")
    assert [e["id"] for e in highfold.screen(p.db, p.config(), [_event_of(p, first)], now)] == [first]
    _after_turn(p, d, [first], decided=False)
    second = _watcher_high(p, d, clock, "hang on box-a chip 27 at 1628", key="hang:box-a:202612141628")
    assert [e["id"] for e in highfold.screen(p.db, p.config(), [_event_of(p, second)], now + 60)] == [second], \
        "a new key must wake a turn"
    _after_turn(p, d, [second], decided=False)
    stepped = _watcher_high(p, d, clock, "hang on box-a chip 31 at 1635", key="hang:box-a:202612141628", episode="job-2")
    assert [e["id"] for e in highfold.screen(p.db, p.config(), [_event_of(p, stepped)], now + 100)] == [stepped], \
        "a new episode of a seen key must wake"
    again = _watcher_high(p, d, clock, "hang on box-a chip 30 at 1650", key="hang:box-a:202612141628")
    assert highfold.screen(p.db, p.config(), [_event_of(p, again)], now + 120) == [], "the same key is a repeat"
    u1 = _watcher_high(p, d, clock, "unkeyed hang on box-a at 1609")
    _after_turn(p, d, [u1], decided=False)
    u2 = _watcher_high(p, d, clock, "unkeyed hang on box-a at 1628")
    assert highfold.screen(p.db, p.config(), [_event_of(p, u2)], now + 150) == [], "an unkeyed repeat still folds"
    d.observe("daemon:gap", "gap since 10", "high", repeat=True, key="gap:10")
    assert p.db.one("SELECT data FROM events WHERE source='daemon:gap'")["data"] is None, "only a watcher's key is kept"


def _event_of(p, event_id):
    r = p.db.one("SELECT id, kind, severity, source, task, ts FROM events WHERE id=?", (event_id,))
    return dict(r)
