# Peer-request tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects these
# tests under its name. Add new peerreq.py tests (a note another project sent, tracked until owned and answered) here.
from __future__ import annotations


def _pr_note(p, text="please add the rule", frm="gamma", now=None, **kw):
    """A note project `frm` addressed to `p`, read by p's daemon; its fingerprint."""
    from ttp import upstream
    now = now or time.time()
    assert upstream.send(frm, 3, p.name, text, now=now, **kw) == "sent"
    upstream.ingest(p, p.config(), now)
    return next(n["fp"] for n in _inbox() if n["to"] == p.name and n["spec"].endswith(text))


def _pr_events(p):
    return p.db.q("SELECT * FROM events WHERE kind='peer_request_unowned' ORDER BY id")


def test_an_addressed_note_from_another_project_opens_a_request_and_one_must_act_per_owner_window(env):
    from ttp import peerreq
    p = make(env)
    now = time.time()
    fp = _pr_note(p, now=now)
    key = peerreq.key_of(fp)
    assert peerreq.is_open(p.db, key)
    assert peerreq.sweep(p, p.config(), now + 60) == [] and _pr_events(p) == []
    for t in (now + 1801, now + 2400, now + 3599):   # repeated ticks in one window raise it once
        peerreq.sweep(p, p.config(), t)
    ev = _pr_events(p)
    assert len(ev) == 1 and key in ev[0]["text"] and "gamma" in ev[0]["text"]
    assert peerreq.sweep(p, p.config(), now + 3601) == [key] and len(_pr_events(p)) == 2   # still unowned: the next window
    assert json.loads(ev[0]["data"])["must_act"]["kind"] == "peer_request_unowned"
    assert any(key in x for x in peerreq.digest_lines(p.db, now + 3600)) and "no owner" in peerreq.digest_lines(p.db, now)[1]


def test_an_fyi_note_a_daemon_page_a_reply_and_an_outage_hand_off_open_no_request(env):
    from ttp import peerreq, upstream
    p = make(env)
    base = {"to": p.name, "project": "gamma", "from": "worker", "spec": "a plain ask", "fp": "a" * 64}
    assert peerreq.opens(base)
    assert not peerreq.opens({**base, "spec": peerreq.FYI_PREFIX + "the suite passed"})
    assert peerreq.opens({**base, "spec": "FYI: the suite passed, please rerun"})
    assert not peerreq.opens({**base, "from": "daemon"}) and not peerreq.opens({**base, "outage": {"label": "x"}})
    assert not peerreq.opens({**base, "reply_to": "b" * 16}) and not peerreq.opens({**base, "confirms": ["b" * 16]})
    assert not peerreq.opens({**base, "to": None})
    fp = _pr_note(p, peerreq.FYI_PREFIX + "no action needed")
    assert not peerreq.has_fp(p.db, fp) and peerreq.digest_lines(p.db, time.time()) == []
    assert upstream.reply_of("[reply to note " + "c" * 16 + "] done") == "c" * 16


def test_an_interim_ack_keeps_a_request_open_and_a_terminal_reply_closes_it(env):
    from ttp import peerreq, upstream
    p = make(env)
    now = time.time()
    fp = _pr_note(p, now=now)
    key = peerreq.key_of(fp)
    upstream.send(p.name, 1, "gamma", "got it, looking at it", reply_to=fp[:16], now=now + 5)
    peerreq.sweep(p, p.config(), now + 10)
    assert peerreq.is_open(p.db, key)
    upstream.send(p.name, 1, "gamma", "done: the rule is added", reply_to=fp[:16], now=now + 20)
    peerreq.sweep(p, p.config(), now + 30)
    assert not peerreq.is_open(p.db, key)
    assert peerreq.sweep(p, p.config(), now + 4000) == [] and _pr_events(p) == []


def test_a_request_note_event_is_never_rule_settled_but_an_fyi_one_still_is(env):
    from ttp import peerreq, wakesettle
    p = make(env)
    _pr_note(p, "please add the rule")
    _pr_note(p, peerreq.FYI_PREFIX + "just so you know")
    rows = p.db.q("SELECT * FROM events WHERE kind='upstream_note' ORDER BY id")
    assert len(rows) == 2
    args = ((), False, time.time(), 60.0, set())
    assert wakesettle.settle_reason(p.db, rows[0], None, *args) is None
    assert wakesettle.settle_reason(p.db, rows[1], None, *args) == "upstream note: the daemon files it"


def test_an_owned_request_runs_on_its_owners_evidence_and_a_task_change_never_resets_it(env):
    """Owned, a request is raised once per deliverable-clock window with no evidence: the owner's run start and
    task changes do not reset it, `ttp obligation progress <key>` from the owner's run does; the digest shows the
    evidence and the next raise; the owner done closes it."""
    from ttp import obligations, peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    t = p.db.add_task(f"answer {key}", "do it")
    cfg = {**p.config(), "coordinator": {"deliverable_clock_h": 1}}
    assert peerreq.sweep(p, cfg, now) == []                  # owned from now
    p.db.update_task(t, status="running")                    # a run start is no evidence
    assert peerreq.sweep(p, cfg, now + 3601) == [key] and peerreq.sweep(p, cfg, now + 3700) == []
    assert "filed no evidence" in _pr_events(p)[-1]["text"] and f"#{t}" in _pr_events(p)[-1]["text"]
    assert "evidence on" in obligations.record(p, key, "progress", "commit abc123", t, now=now + 3700)
    assert peerreq.sweep(p, cfg, now + 3800) == [] and _pr_events(p)[-1]["status"] == "handled"   # evidence retires it
    line = peerreq.digest_lines(p.db, now + 3800)[1]
    assert f"owner #{t}, last evidence 1 min ago (#{t}: commit abc123), next raise in 58 min" in line
    assert peerreq.sweep(p, cfg, now + 3700 + 3601) == [key] and "commit abc123" in _pr_events(p)[-1]["text"]
    with pytest.raises(ValueError, match="does not own"):
        obligations.record(p, key, "progress", "x", p.db.add_task("unrelated", "x"), now=now + 7400)
    p.db.update_task(t, status="done")
    peerreq.sweep(p, cfg, now + 7400)
    assert not peerreq.is_open(p.db, key)   # the owner's receipt closes it
    assert [e["status"] for e in _pr_events(p)] == ["handled", "handled"]   # and retires its queued item


def test_a_finished_owner_closes_a_request_only_when_no_other_owner_or_open_heir_carries_it(env):
    from ttp import peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    a, b = p.db.add_task(f"answer {key}", "x"), p.db.add_task("second part", "x")
    peerreq.act(p.db, key, [b], "")
    peerreq.sweep(p, p.config(), now + 10)
    p.db.update_task(a, status="done")
    peerreq.sweep(p, p.config(), now + 15)
    fix = p.db.add_task(f"Fix review #{a}: tighten it", "x")   # carries a's work on, made after a sweep saw a done
    peerreq.sweep(p, p.config(), now + 20)
    assert peerreq.is_open(p.db, key)   # b is still open
    p.db.update_task(b, status="done")
    peerreq.sweep(p, p.config(), now + 30)
    assert peerreq.is_open(p.db, key) and f"#{fix}" in peerreq.digest_lines(p.db, now + 30)[1]   # a's heir carries it
    p.db.update_task(fix, status="done")
    peerreq.sweep(p, p.config(), now + 40)
    assert not peerreq.is_open(p.db, key)


def test_an_owner_done_leaving_a_rest_keeps_the_request_open_until_its_continuation_is_done(env):
    import json
    from ttp import peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    a = p.db.add_task(f"answer {key}", "x")
    peerreq.sweep(p, p.config(), now + 10)
    p.db.update_task(a, status="done", result=json.dumps({"status": "done", "summary": "half of it", "followups": [
        {"title": "continue: the rest", "spec": "x"}]}))
    assert peerreq.sweep(p, p.config(), now + 20) == [] and peerreq.is_open(p.db, key)   # a's hand-off leaves a rest
    assert peerreq.sweep(p, p.config(), now + 20 + 1801) == [key]                         # and no owner carries it
    rest = p.db.add_task("continue: the rest", "x")
    p.db.update_task(rest, labels=json.dumps([f"continues:{a}"]))
    peerreq.sweep(p, p.config(), now + 1900)
    assert f"owner #{rest}" in peerreq.digest_lines(p.db, now + 1900)[1]
    p.db.update_task(rest, status="done", result=json.dumps({"status": "done", "summary": "the rest"}))
    peerreq.sweep(p, p.config(), now + 2000)
    assert not peerreq.is_open(p.db, key)


def test_an_earlier_owner_that_failed_never_keeps_open_a_request_a_later_owner_finished(env):
    from ttp import peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    a = p.db.add_task(f"answer {key}", "x")
    peerreq.sweep(p, p.config(), now + 10)
    p.db.update_task(a, status="failed")
    peerreq.sweep(p, p.config(), now + 20)
    b = p.db.add_task(f"answer {key} again", "x")
    peerreq.sweep(p, p.config(), now + 30)
    p.db.update_task(b, status="done")
    peerreq.sweep(p, p.config(), now + 40)
    assert not peerreq.is_open(p.db, key)


def test_a_held_owner_raises_nothing_and_its_clock_restarts_when_the_hold_ends(env):
    import json
    from ttp import peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    t = p.db.add_task(f"answer {key}", "x")
    cfg = {**p.config(), "coordinator": {"deliverable_clock_h": 1}}
    peerreq.sweep(p, cfg, now)
    aid = _ob_ask(p, now + 600)
    p.db.update_task(t, status="blocked", labels=json.dumps([f"waits:ask:{aid}"]))
    assert peerreq.sweep(p, cfg, now + 3601) == [] and peerreq.sweep(p, cfg, now + 7300) == []
    assert f"held: #{t}" in peerreq.digest_lines(p.db, now + 7300)[1]
    p.db.x("UPDATE messages SET handled=1 WHERE id=?", (aid,))
    p.db.update_task(t, status="queued")
    assert peerreq.sweep(p, cfg, now + 7400) == [] and peerreq.sweep(p, cfg, now + 7400 + 3500) == []
    assert peerreq.sweep(p, cfg, now + 7400 + 3601) == [key]   # one clock from the hold's end


def test_an_owner_asleep_on_a_wait_naming_only_its_obligation_leaves_its_request_on_the_clock(env):
    from ttp import obligations as ob
    from ttp import peerreq
    from ttp.db import dump_result
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    t = p.db.add_task(f"answer {key}", "x")
    o = ob.add(p, "the packet to send", [t], now=now)
    cfg = {**p.config(), "coordinator": {"deliverable_clock_h": 1}}
    peerreq.sweep(p, cfg, now)
    wake = now + 6 * 3600

    def sleep_on(what):
        p.db.update_task(t, status="queued", not_before=wake, blocked_reason="waiting; its probe says not yet",
                         result=dump_result({"status": "waiting", "waiting_for": what, "waiting_since": now,
                                             "retry_when": f'test "$(date +%s)" -ge {int(wake)}'}))

    sleep_on(f"obligation {o}'s packet")
    assert peerreq.sweep(p, cfg, now + 3601) == [key]   # the wait serves the obligation, not the request
    sleep_on(f"the reply to {key}")
    assert peerreq.sweep(p, cfg, now + 7300) == []   # a wait naming the request holds it
    assert f"held: #{t} (asleep" in peerreq.digest_lines(p.db, now + 7300)[1]


def test_an_owner_asleep_on_a_wait_naming_only_its_request_leaves_its_obligation_on_the_clock(env):
    from ttp import obligations as ob
    from ttp import peerreq
    from ttp.db import dump_result
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    t = p.db.add_task(f"answer {key}", "x")
    o = ob.add(p, "the packet to send", [t], now=now)
    peerreq.sweep(p, p.config(), now)
    wake = now + 6 * 3600
    p.db.update_task(t, status="queued", not_before=wake, blocked_reason="waiting; its probe says not yet",
                     result=dump_result({"status": "waiting", "waiting_for": f"the reply to {key}", "waiting_since": now,
                                         "retry_when": f'test "$(date +%s)" -ge {int(wake)}'}))
    assert ob.check(p, now + 2 * 3600 + 60) == [f"obligation:{o}:1"]   # the wait serves the request, not the obligation
    assert "OVERDUE" in ob.lines(p.db, now + 2 * 3600 + 60)[0]


def test_an_owner_on_a_machine_recorded_down_holds_its_request_and_its_clock_restarts_after(env, monkeypatch):
    from ttp import peerreq, stalegates
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    t = p.db.add_task(f"answer {key}", "x")
    cfg = {**p.config(), "coordinator": {"deliverable_clock_h": 1}}
    peerreq.sweep(p, cfg, now)
    monkeypatch.setattr(stalegates, "outage_owners", lambda db, cfg, at: {str(t): "box-a"} if at < now + 7300 else {})
    assert peerreq.sweep(p, cfg, now + 3601) == []
    assert f"held: #{t} (outage box-a)" in peerreq.digest_lines(p.db, now + 3601)[1]
    assert peerreq.sweep(p, cfg, now + 7400) == [] and peerreq.sweep(p, cfg, now + 7400 + 3500) == []
    assert peerreq.sweep(p, cfg, now + 7400 + 3601) == [key]   # one clock from the outage's end


def test_the_store_drops_its_oldest_closed_requests_past_kept_and_never_an_open_one(env, monkeypatch):
    from ttp import peerreq
    monkeypatch.setattr(peerreq, "KEPT", 2)
    p = make(env)
    now = time.time()
    k1, k2 = (peerreq.key_of(_pr_note(p, f"ask {i}", frm=f"peer{i}", now=now + i)) for i in (1, 2))
    peerreq.act(p.db, k1, [], "done elsewhere")
    k3, k4 = (peerreq.key_of(_pr_note(p, f"ask {i}", frm=f"peer{i}", now=now + i)) for i in (3, 4))
    assert sorted(p.db.kv(peerreq.KV)) == sorted([k2, k3, k4])


def test_a_sweep_reads_the_tasks_once_and_the_inbox_once_for_all_open_requests(env, monkeypatch):
    from ttp import ackwait, peerreq
    from ttp import db as dbmod
    p = make(env)
    now = time.time()
    keys = [peerreq.key_of(_pr_note(p, f"ask {i}", frm=f"peer{i}", now=now)) for i in range(4)]
    for k in keys[:2]:
        peerreq.act(p.db, k, [p.db.add_task(f"answer {k}", "x")], "")
    reads, real = [], ackwait._inbox
    monkeypatch.setattr(ackwait, "_inbox", lambda: reads.append(1) or real())
    for at in (now + 60, now + 4000):
        reads.clear()
        dbmod.query_cost()
        peerreq.sweep(p, p.config(), at)
        assert sum(c[0] for shape, c in dbmod.query_cost().items() if "FROM tasks" in shape) == 1 and reads == [1]


def test_a_coordinator_obligation_action_attaches_an_owner_or_drops_with_a_why_never_on_an_ack(env):
    from ttp import peerreq
    p = make(env)
    now = time.time()
    k1, k2 = peerreq.key_of(_pr_note(p, "ask one", now=now)), peerreq.key_of(_pr_note(p, "ask two", now=now))
    with pytest.raises(ValueError, match="acknowledgement closes nothing"):
        peerreq.act(p.db, k1, [], "")
    assert peerreq.is_open(p.db, k1)
    t = p.db.add_task("handle the ask", "x")
    assert "attached" in peerreq.act(p.db, k1, [t], "")
    assert "dropped: not ours" in peerreq.act(p.db, k2, [], "not ours")
    peerreq.sweep(p, p.config(), now + 4000)
    assert _pr_events(p) == []   # k1 is owned and fresh, k2 dropped
    assert not peerreq.is_open(p.db, k2) and peerreq.is_open(p.db, k1)
    done = p.db.add_task("already finished", "x")
    p.db.update_task(done, status="done")
    with pytest.raises(ValueError, match="is done, so not attached"):
        peerreq.act(p.db, k1, [done], "")
    with pytest.raises(ValueError, match="no task #"):
        peerreq.act(p.db, k1, [10 ** 6], "")
    assert peerreq.is_open(p.db, k1)


def test_an_owner_lapse_raises_the_unowned_item_again_and_a_reply_does_not_act_on_it(env):
    from ttp import mustact, peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    t = p.db.add_task("handle it", "x")
    peerreq.act(p.db, key, [t], "")
    peerreq.sweep(p, p.config(), now + 10)
    p.db.update_task(t, status="cancelled")
    peerreq.sweep(p, p.config(), now + 20)          # owner gone: the clock restarts
    with pytest.raises(ValueError, match="is cancelled, so not attached"):   # attached once, closed now: no owner
        peerreq.act(p.db, key, [t], "")
    assert peerreq.sweep(p, p.config(), now + 20 + 1801) == [key]
    assert peerreq.sweep(p, p.config(), now + 20 + 1900) == []
    it = {"key": key, "chat": "all", "tasks": [], "kind": mustact.PEER_KIND}
    acts = [{"type": "reply", "text": f"on it {key}"}, {"type": "notify", "text": key}]
    assert mustact.acted(it, acts, {0, 1}) is None
    assert mustact.acted(it, [{"type": "obligation", "key": key, "why": "x"}], {0})


def test_a_paused_project_keeps_the_raised_request_item_queued_and_stays_paused(env):
    from ttp import peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    p.db.set_kv("paused", True)
    assert peerreq.sweep(p, p.config(), now + 1801) == [key]
    assert [e["status"] for e in _pr_events(p)] == ["queued"] and p.db.kv("paused", False) is True


def test_the_digest_has_one_line_per_open_request_and_none_when_all_closed(env):
    from ttp import peerreq
    p = make(env)
    now = time.time()
    k = peerreq.key_of(_pr_note(p, now=now))
    lines = peerreq.digest_lines(p.db, now + 120)
    assert len(lines) == 2 and k in lines[1] and "2 min old" in lines[1]
    peerreq.act(p.db, k, [], "answered elsewhere")
    assert peerreq.digest_lines(p.db, now + 120) == []
    keys = [peerreq.key_of(_pr_note(p, f"ask {i}", frm=f"peer{i}", now=now)) for i in range(12)]
    capped = peerreq.digest_lines(p.db, now)
    assert len(capped) == 12 and "and 2 more" in capped[-1]
    for key in keys:
        peerreq.act(p.db, key, [], "done")
    assert peerreq.digest_lines(p.db, now) == []


def test_a_restricted_route_lets_a_drop_with_a_why_through_only_for_an_open_request(env):
    from ttp import coordroute, peerreq
    p = make(env)
    k = peerreq.key_of(_pr_note(p))
    drop = {"type": "obligation", "key": k, "why": "answered in chat"}
    assert coordroute._refusal(drop, p) == ""
    assert coordroute._refusal({**drop, "key": "o1"}, p) == "obligation beyond attaching owners"
    assert coordroute._refusal({**drop, "why": ""}, p) == "obligation beyond attaching owners"
    assert coordroute._refusal({**drop, "text": "x"}, p) == "obligation beyond attaching owners"


def test_an_answer_that_attaches_no_owner_fails_or_quiets_one_window_and_the_request_is_raised_again(env):
    """Through the coordinator's apply and mustact.settle: an obligation naming only a closed task attaches
    nothing, so it fails and the item is raised again at once; a noop naming the key settles only that window's
    item, and the request is raised again in the next window while it has no owner."""
    from ttp import coordinator, mustact, peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    assert peerreq.sweep(p, p.config(), now + 1801) == [key]
    ev = _pr_events(p)[0]
    done = p.db.add_task("already finished", "x")
    p.db.update_task(done, status="done")
    rewakes = lambda: len(p.db.q("SELECT id FROM events WHERE kind=?", (mustact.REWAKE_KIND,)))
    acts, applied = [{"type": "obligation", "key": key, "owners": [done]}], []
    problems = coordinator.apply(p, acts, applied=applied)
    assert applied == [] and "is done, so not attached" in str(problems) and peerreq.is_open(p.db, key)
    mustact.settle(p, [ev["id"]], acts, applied, now + 1900)
    assert rewakes() == 1
    acts, applied = [{"type": "noop", "why": f"{key}: later"}], []
    coordinator.apply(p, acts, applied=applied)
    mustact.settle(p, [ev["id"]], acts, applied, now + 1950)
    assert applied == [0] and rewakes() == 1
    assert peerreq.sweep(p, p.config(), now + 2000) == [] and peerreq.sweep(p, p.config(), now + 3601) == [key]


def test_a_task_in_a_closed_state_but_done_owns_no_request(env):
    from ttp import obligations, peerreq
    p = make(env)
    now = time.time()
    keys = {}
    for st in (s for s in obligations.CLOSED if s != "done"):
        keys[st] = peerreq.key_of(_pr_note(p, f"ask {st}", now=now))
        p.db.update_task(p.db.add_task(f"answer {keys[st]}", "x"), status=st)
    assert sorted(peerreq.sweep(p, p.config(), now + 1801)) == sorted(keys.values())
    assert all("no owner task" in e["text"] for e in _pr_events(p))


def test_the_request_windows_come_from_peer_config_and_a_bad_value_takes_the_default(env):
    from ttp import peerreq
    p = make(env)
    now = time.time()
    key = peerreq.key_of(_pr_note(p, now=now))
    for bad in (True, "600", -5, 1, 10 ** 9):   # 1 s is under the floor: a raise every tick
        assert peerreq.sweep(p, {"peer": {"request_owner_s": bad}}, now + 601) == []
    assert peerreq.sweep(p, {"peer": {"request_owner_s": 600}}, now + 601) == [key]
