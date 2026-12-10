# Repeat high events: highfold.py. A high or critical event a coordinator turn already met and decided
# nothing on is folded into that turn within coordinator.high_fold_window_s; new, changed, user, acted-on or
# out-of-window ones still wake. Exec'd into test_tt_project_runtime.py: make, _batch_setup and _turn_within
# are in scope.


def _high(p, clock, text, kind="stale_gate", task=7, source="daemon", severity="high"):
    return p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task) VALUES(?,?,?,?,?,?,?,?)",
                  (clock[0], source, kind, f"{kind}:{task}:{clock[0]:.0f}", severity, text, "queued", task))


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
    acted = _high(p, clock, "needs a decision", task=8)
    _after_turn(p, d, [seen], decided=False)
    _after_turn(p, d, [acted], decided=True)
    deadline = p.db.add_task("deadline", "urgent: the user waits\ns")
    for case in ({"text": "gate cannot clear", "task": 9}, {"text": "gate is different now"},
                 {"text": "needs a decision", "task": 8},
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
