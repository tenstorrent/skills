# A blocked hand-off that asks nothing is filed waiting or done (quietblock.py): tests of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
from __future__ import annotations


def _blocked_finish(env, **hand):
    from ttp.daemon import Daemon
    p = _device_project(env, device=False)
    t = _dev_task(p, title="bench")
    after, _ = _finish_dev(p, Daemon(p.base), t, {"status": "blocked", "summary": "round 3 measured", **hand})
    return p, t["id"], after


def _digest_text(p):
    from ttp import coordinator
    ids = [e["id"] for e in p.db.q("SELECT id FROM events WHERE status='queued'")]
    return coordinator.digest(p, {}, ids, [])


def test_a_blocked_hand_off_with_a_probe_and_no_question_is_filed_waiting_and_reaches_the_digest(env):
    p, tid, after = _blocked_finish(env, retry_when="false", waiting_for="the next round")
    assert after["status"] == "queued" and json.loads(after["result"])["status"] == "waiting"
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='task_blocked'", (tid,))
    assert not p.db.q("SELECT id FROM events WHERE task=? AND severity IN ('high','critical')", (tid,))
    (ev,) = p.db.q("SELECT * FROM events WHERE task=? AND kind='blocked_status'", (tid,))
    assert ev["severity"] == "normal" and ev["status"] == "queued" and "ride_along" in ev["data"]
    assert "round 3 measured" in _digest_text(p)


def test_a_blocked_hand_off_with_a_settled_outcome_and_no_question_is_filed_done(env):
    p, tid, after = _blocked_finish(env, outcome="rejected")
    assert after["status"] != "blocked" and json.loads(after["result"])["status"] == "done"
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='task_blocked'", (tid,))
    assert "round 3 measured" in p.db.one("SELECT text FROM events WHERE task=? AND kind='blocked_status'", (tid,))["text"]


def test_a_blocked_hand_off_with_a_question_or_nothing_settled_still_wakes_the_coordinator(env):
    for hand in ({"question": "Which box?", "retry_when": "false"}, {"question": "ok?", "outcome": "kept"},
                 {"blocked_reason": "needs a credential", "retry_when": "false"}, {}):
        p, tid, after = _blocked_finish(env, **hand)
        assert after["status"] == "blocked", hand
        assert p.db.one("SELECT severity FROM events WHERE task=? AND kind='task_blocked'", (tid,))["severity"] == "high", hand
        assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='blocked_status'", (tid,)), hand


def test_a_blocked_review_with_a_settled_outcome_is_never_filed_done():
    from ttp import quietblock
    hand = {"status": "blocked", "outcome": "rejected", "summary": "s"}
    assert quietblock.refile(hand, review=True) is None
    assert quietblock.refile(hand)["status"] == "done"
    assert quietblock.refile({**hand, "retry_when": "false"}, review=True)["status"] == "waiting"
