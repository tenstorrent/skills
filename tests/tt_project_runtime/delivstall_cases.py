# Per-deliverable stall clock tests (ttp/delivstall.py) of tests/test_tt_project_runtime.py, which runs this
# file in its own namespace (see _include_cases there): helpers come from that file and obligations_cases.py.
from __future__ import annotations


def _started_order(env, monkeypatch, text="build the deliverable", tid=None, mid=None):
    """An order owned by a task whose run started a minute after it; returns (p, now, tid, oid, stalls, check)."""
    from ttp import delivstall, obligations as ob
    p, d, now, tid0, check, mid0, raised = _order_setup(env, monkeypatch)
    tid = tid0 if tid is None else tid
    oid = ob.add_order(p, text, mid0 if mid is None else mid, [tid], due=now + 24 * 3600,
                       action_class="change", now=now).split()[1]
    p.db.x("INSERT INTO runs(task, role, started, status) VALUES(?,?,?,?)", (tid, "worker", now + 60, "running"))
    return p, now, tid, oid, lambda: raised((delivstall.KIND,)), check


def test_a_started_order_with_no_evidence_raises_one_stall_while_its_owner_works_on_other_things(env, monkeypatch):
    """The owner keeps running (other runs, other work) for 3 h but files nothing for this order: one
    deliverable_stalled must-act event, never repeated by later ticks; evidence ends the episode and
    retires it, and only a later stall opens episode 2."""
    import json
    from ttp import obligations as ob
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    check(now + 600)
    p.db.x("INSERT INTO runs(task, role, started, status) VALUES(?,?,?,?)",   # a long coordinator turn
           (None, "coordinator", now + 700, "running"))
    p.db.post("in", "urgent: how is it going?", chat="c1")   # left unanswered: an alert, not progress
    for h in (1, 1.5):   # other runs of the owner are not evidence for this key
        p.db.x("INSERT INTO runs(task, role, started, ended, status) VALUES(?,?,?,?,?)",
               (tid, "worker", now + h * 3600, now + h * 3600 + 60, "done"))
    check(now + 1.9 * 3600)
    assert stalls() == []
    for h in (2.1, 2.5, 3):
        check(now + h * 3600)
    evs = stalls()
    assert [e["fingerprint"] for e in evs] == [f"obligation:{oid}:stall:1"]
    assert json.loads(evs[0]["data"])["must_act"]["key"] == oid and evs[0]["task"] == tid
    assert oid in evs[0]["text"] and f"#{tid} (" in evs[0]["text"] and "started, nothing filed" in evs[0]["text"]
    assert f"ttp obligation progress {oid}" in evs[0]["text"]
    ob.record(p, oid, "progress", "commit abc123", tid, now=now + 3.2 * 3600)
    check(now + 3.3 * 3600)
    assert [e["status"] for e in stalls()] == ["handled"], "new evidence ends the episode"
    check(now + 5.1 * 3600)
    assert len(stalls()) == 1
    check(now + 5.3 * 3600)
    assert [e["fingerprint"] for e in stalls()][-1] == f"obligation:{oid}:stall:2"
    assert "commit abc123" in stalls()[-1]["text"]


def test_an_unstarted_order_has_no_stall_clock(env, monkeypatch):
    from ttp import delivstall, obligations as ob
    p, d, now, tid, check, mid, raised = _order_setup(env, monkeypatch)
    ob.add_order(p, "build it", mid, [tid], due=now + 24 * 3600, action_class="change", now=now)
    check(now + 4 * 3600)
    assert raised((delivstall.KIND,)) == [] and raised((ob.ORDER_LATE_KIND,)) != []


def test_a_second_order_of_the_same_owner_with_fresh_evidence_stays_quiet_while_the_first_is_stale(env, monkeypatch):
    from ttp import obligations as ob
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    mid2 = p.db.post("in", "also write the report", chat="c1")
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now, mid2))
    oid2 = ob.add_order(p, "write the report", mid2, [tid], due=now + 24 * 3600, action_class="change",
                        now=now).split()[1]
    check(now + 600)
    for h in (1, 2, 3):
        ob.record(p, oid2, "progress", f"report draft {h}", tid, now=now + h * 3600)
    check(now + 3 * 3600 + 60)
    assert [e["fingerprint"] for e in stalls()] == [f"obligation:{oid}:stall:1"]
    assert f"last evidence 0.0 h ago: #{tid}: report draft 3" in "\n".join(ob.promise_lines(p.db, now + 3 * 3600 + 60))


def test_an_order_owner_on_an_open_ask_is_covered_and_its_clock_restarts_when_the_ask_ends(env, monkeypatch):
    import json
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    check(now + 600)
    aid = _ob_ask(p, now + 900)
    p.db.update_task(tid, status="blocked", labels=json.dumps([f"waits:ask:{aid}"]))
    for h in (1, 3, 5):
        check(now + h * 3600)
    assert stalls() == []
    p.db.x("UPDATE messages SET handled=1 WHERE id=?", (aid,))
    p.db.update_task(tid, status="queued")
    check(now + 5 * 3600 + 300)
    check(now + 7 * 3600 + 200)
    assert stalls() == [], "the clock restarted when the ask ended"
    check(now + 7 * 3600 + 400)
    assert len(stalls()) == 1 and "ask hold ended" in stalls()[0]["text"]


def test_an_order_owner_asleep_on_a_model_free_wait_is_shown_held_not_stalled(env, monkeypatch):
    from ttp import startgate
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    check(now + 600)
    _ob_sleep(p, tid, now, "start_when")
    startgate.record(p.db, tid, "test -e /nonexistent/quota-reset", 1, "not yet", now + 700)
    for h in (2.1, 3, 4):
        check(now + h * 3600)
    assert stalls() == []


def test_the_deliverable_clock_follows_its_config_key_and_starts_no_thread(env, monkeypatch):
    import threading
    from ttp import delivstall
    assert delivstall.clock_s({"coordinator": {"deliverable_clock_h": 0.5}}) == 1800
    assert delivstall.clock_s({"coordinator": {"deliverable_clock_h": "x"}}) == delivstall.clock_s({}) == 7200
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    from ttp import obligations as ob
    cfg = {"coordinator": {"deliverable_clock_h": 1}}
    threads = threading.active_count()
    ob.check(p, now + 600, cfg)
    ob.check(p, now + 1.2 * 3600, cfg)
    assert len(stalls()) == 1 and threading.active_count() == threads


def test_a_closed_order_retires_its_open_stall_and_finished_owners_raise_none(env, monkeypatch):
    from ttp import obligations as ob
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    check(now + 600)
    check(now + 2.5 * 3600)
    assert [e["status"] for e in stalls()] == ["queued"]
    ob.drop(p, oid, "no longer wanted", now=now + 2.6 * 3600)
    check(now + 2.7 * 3600)
    assert [e["status"] for e in stalls()] == ["handled"]
    p2, now2, tid2, oid2, stalls2, check2 = _started_order(env, monkeypatch, text="ship the fix")
    check2(now2 + 600)
    p2.db.update_task(tid2, status="done")   # waits on its landing: order_landing_stuck owns that
    check2(now2 + 3 * 3600)
    assert [e for e in stalls2() if oid2 in e["fingerprint"]] == []


def test_an_order_owner_on_a_recorded_outage_is_covered(env, monkeypatch):
    from ttp import stalegates
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    monkeypatch.setattr(stalegates, "outage_owners", lambda db, cfg, now: {str(tid): "box1"})
    for h in (0.2, 2.5, 4):
        check(now + h * 3600)
    assert stalls() == []


def test_one_held_owner_does_not_cover_an_order_another_owner_could_move(env, monkeypatch):
    import json
    from ttp import obligations as ob
    p, d, now, tid, check, mid, raised = _order_setup(env, monkeypatch)
    other = p.db.add_task("the second part", "make it", kind="work", tier="light", origin="coordinator")
    oid = ob.add_order(p, "build both parts", mid, [tid, other], due=now + 24 * 3600, action_class="change",
                       now=now).split()[1]
    p.db.x("INSERT INTO runs(task, role, started, status) VALUES(?,?,?,?)", (other, "worker", now + 60, "running"))
    check(now + 600)
    aid = _ob_ask(p, now + 900)
    p.db.update_task(tid, status="blocked", labels=json.dumps([f"waits:ask:{aid}"]))
    check(now + 2.5 * 3600)
    assert [e["fingerprint"] for e in raised(("deliverable_stalled",))] == [f"obligation:{oid}:stall:1"]


def test_a_promise_clock_starts_when_it_gets_its_first_owner(env, monkeypatch):
    from ttp import delivstall, obligations as ob
    p, d, now, tid, check, mid, raised = _order_setup(env, monkeypatch)
    sent = p.db.x("INSERT INTO messages(ts,direction,kind,text,handled) VALUES(?,?,?,?,?)",
                  (now, "out", "reply", "I'll post the report here tomorrow.", 1))
    ob.record_promises(p, [(sent, "c1", "I'll post the report here tomorrow.")], {tid: "c1"}, now=now - 3 * 3600)
    st = p.db.kv(ob.KV)
    (o,) = [o for o in st["items"].values() if o.get("promise")]
    assert delivstall.start(o) is None, "no owner yet: no clock"
    ob._attach(p, o, [tid], now, automatic=True)   # owned 3 h after it was made
    p.db.set_kv(ob.KV, st)
    assert delivstall.start(o) == float(o["owners"][str(tid)]["since"])
    check(now + 60)
    check(now + 1.9 * 3600)
    assert raised((delivstall.KIND,)) == []
    check(now + 2.1 * 3600)
    assert len(raised((delivstall.KIND,))) == 1


def test_a_reply_alone_does_not_act_on_a_stall_but_waking_its_owner_does(env, monkeypatch):
    from ttp import mustact
    it = {"kind": "deliverable_stalled", "key": "o1", "chat": "c1", "tasks": [7]}
    assert mustact.acted(it, [{"type": "reply", "chat": "c1", "text": "still on it"}], {0}) is None
    assert mustact.acted(it, [{"type": "task_update", "id": 7, "wake_now": True}], {0})


def test_an_owner_asleep_on_a_wait_naming_one_order_leaves_its_other_order_stalled(env, monkeypatch):
    from ttp import obligations as ob
    from ttp.db import dump_result
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    check(now + 600)   # the first order's start is stamped before the second order exists
    mid2 = p.db.post("in", "please build the other deliverable", chat="c1")
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now, mid2))
    oid2 = ob.add_order(p, "build the other deliverable", mid2, [tid], due=now + 24 * 3600,
                        action_class="change", now=now).split()[1]
    st = ob._load(p.db)
    st["items"][oid2]["promise"]["started"] = now + 60
    p.db.set_kv(ob.KV, st)
    wake = now + 8 * 3600
    p.db.update_task(tid, status="queued", not_before=wake, blocked_reason="waiting for its packet",
                     result=dump_result({"status": "waiting", "waiting_for": f"obligation {oid}'s packet",
                                         "retry_when": f'test "$(date +%s)" -ge {int(wake)}', "waiting_since": now}))
    for h in (1, 2.5, 3):
        check(now + h * 3600)
    assert [e["fingerprint"] for e in stalls()] == [f"obligation:{oid2}:stall:1"]


def test_an_owner_asleep_on_a_wait_naming_a_plain_obligation_leaves_its_order_stalled(env, monkeypatch):
    from ttp import obligations as ob
    from ttp.db import dump_result
    p, now, tid, oid, stalls, check = _started_order(env, monkeypatch)
    check(now + 600)
    plain = ob.add(p, "the plain table", [tid], now=now)
    wake = now + 8 * 3600
    p.db.update_task(tid, status="queued", not_before=wake, blocked_reason="waiting for its table",
                     result=dump_result({"status": "waiting", "waiting_for": f"obligation {plain}'s table",
                                         "retry_when": f'test "$(date +%s)" -ge {int(wake)}', "waiting_since": now}))
    for h in (1, 2.5, 3):
        check(now + h * 3600)
    assert [e["fingerprint"] for e in stalls()] == [f"obligation:{oid}:stall:1"]
