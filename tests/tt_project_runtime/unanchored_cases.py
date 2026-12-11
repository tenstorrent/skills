# Tests of blocks with no recorded end (ttp/anchors.py derive and unanchored, Daemon.sweep_holds) and of
# follow-up folding ignoring the shared test aggregator files (ttp/fupfold.py) of tests/test_tt_project_runtime.py,
# which runs this file in its own namespace (see _include_cases there): helpers, fixtures and imports come from it.
from __future__ import annotations


def _blocked(p, title, reason, labels=(), age_s=0.0, handoff=True):
    tid = p.db.add_task(title, "spec", kind="work", tier="light", origin="user", labels=list(labels))
    p.db.update_task(tid, status="blocked", blocked_reason=reason,
                     result=json.dumps({"status": "blocked", "summary": "stuck"}) if handoff else None)
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (time.time() - age_s, tid))
    return tid


def test_a_block_naming_a_busy_resource_is_anchored_on_it_and_a_free_one_is_not(env, monkeypatch):
    from ttp import anchors
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "_resource_ready", lambda name: name != "rig-a")
    p.db.add_task("holder", "spec", kind="work", tier="light", origin="user", labels=["resource:rig-a"])
    own = _blocked(p, "own resource", "waiting for the device", labels=["resource:rig-a"])
    named = _blocked(p, "named resource", "rig-a is in use by another run")
    free = _blocked(p, "free resource", "rig-b is in use", labels=["resource:rig-b"])
    budget = _blocked(p, "budget block", "task budget exhausted", labels=["resource:rig-a"], handoff=False)
    none = _blocked(p, "nothing named", "needs a look")
    d.sweep_holds()
    got = {t: anchors.anchor(p.db.task(t)) for t in (own, named, free, none, budget)}
    assert got == {own: ("resource", "rig-a"), named: ("resource", "rig-a"), free: None, none: None, budget: None}, got


def test_a_block_naming_a_machine_with_a_known_outage_is_anchored_on_its_end(env, monkeypatch):
    from ttp import anchors, machine_ledger
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    end = time.time() + 7200
    monkeypatch.setattr(machine_ledger, "outage_entries",
                        lambda now=None, doc=None: {"box7": {"other": {"why": "repair", "until": end}}})
    monkeypatch.setattr(d, "_resource_ready", lambda name: True)
    tid = _blocked(p, "bench run", "box7 is down for repair")
    d.sweep_holds()
    kind, value = anchors.anchor(p.db.task(tid))
    assert kind == "until" and abs(float(value) - end) < 1
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (time.time() - 40 * 60, tid))
    d.sweep_holds()
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (anchors.UNANCHORED_EVENT,))


def test_a_block_with_no_derivable_anchor_raises_one_event_after_30_minutes(env):
    from ttp import anchors, sweep
    from ttp import coordinator as coord
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    young = _blocked(p, "young block", "needs a look", age_s=10 * 60)
    old = _blocked(p, "old block", "needs a look", age_s=45 * 60)
    events = lambda: p.db.q("SELECT * FROM events WHERE kind=?", (anchors.UNANCHORED_EVENT,))   # noqa: E731
    for _ in range(4):
        d.sweep_holds()
    (ev,) = events()
    assert f"#{old} old block" in ev["text"] and f"#{young} " not in ev["text"] and ev["status"] == "queued"
    labels, _ = coord.effort_triggers(p.db, p.config(), [ev["id"]], None)
    assert anchors.TRIGGER in labels
    Daemon(p.base).sweep_holds()   # a restart does not raise it again
    assert len(events()) == 1
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (time.time() - 50 * 60, young))
    p.db.set_kv(anchors.SINCE_KEY, {})
    d.sweep_holds()
    d.sweep_holds()
    assert len(events()) == 2 and f"#{young} young block" in events()[1]["text"]
    # Both lists name the blocks by id with their age.
    assert any(f"#{old} (" in x and f"#{young} (" in x for x in sweep.review_lines(p.db))
    eid = sweep.start(p.db, p.config(), "test", time.time())
    assert any(f"#{old} (" in x and f"#{young} (" in x for x in sweep.digest_lines(p.db, [eid], time.time()))
    # The daily review's unblocking lines read the same rows: the older block is named first.
    from ttp import unblock
    (hold_line,) = [x for x in unblock.lines(p.db, time.time(), p.config()) if x.startswith("holds with no anchor")]
    assert f"2: #{young} " in hold_line and f"#{old} " in hold_line


def test_a_follow_up_sharing_only_a_test_aggregator_file_is_not_folded_but_a_source_file_is(env):
    p = make(env)
    (p.root / "tests" / "tt_project_runtime").mkdir(parents=True, exist_ok=True)
    (p.root / "tests" / "tt_project_runtime" / "x_cases.py").write_text("")
    other = p.db.add_task("small fix", "Fix the message in tests/test_tt_project_runtime.py and "
                          "tests/test_tt_project_plugin.py.", kind="harness", origin="coordinator")
    twin = p.db.add_task("area work", "Touch tests/test_extra.py.", kind="harness", origin="coordinator")
    (p.root / "tests" / "extra").mkdir(exist_ok=True)
    (p.root / "tests" / "extra" / "y_cases.py").write_text("")
    tid = _urgent_done(env, p, "Tidy", [
        {"title": "next step: add a test", "spec": "Add it in tests/test_tt_project_runtime.py and tests/test_extra.py."}])
    (ev,) = _proposed(p, tid)
    assert "folded into" not in ev["text"], ev["text"]
    assert "Folded" not in p.db.task(other)["spec"] and "Folded" not in p.db.task(twin)["spec"]
    real = p.db.add_task("source work", "Edit plugins/x/runtime/ttp/core.py.", kind="harness", origin="coordinator")
    tid2 = _urgent_done(env, p, "Tidy again", [
        {"title": "next step: guard core", "spec": "Guard plugins/x/runtime/ttp/core.py in tests/test_tt_project_runtime.py."}])
    assert f"Folded follow-up from #{tid2} (same file plugins/x/runtime/ttp/core.py)" in p.db.task(real)["spec"]
