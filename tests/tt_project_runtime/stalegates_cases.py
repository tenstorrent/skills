# Stale-gate sweep tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects these
# tests under its name. Add new stalegates.py tests (re-home, dead or unneeded dependency, unreasoned gate,
# promise owners, detector, must-act settle) here.
from __future__ import annotations

_SG_MACHINES = {"box-a": {"tags": ["cpu"]}, "box-b": {"tags": ["cpu"]}, "box-c": {"tags": ["gpu"]}}
_SG_CFG = {"coordinator": {"stale_gate_min": 30}, "machines": {"allowed": ["box-a", "box-b", "box-c"]}}
_SG_OLD = 3600   # seconds past the task's creation: well over the 30 min threshold


def _sg_env(monkeypatch):
    from ttp import machines
    monkeypatch.setattr(machines, "load", lambda: dict(_SG_MACHINES))
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {})


def _sg_task(p, title="run the suite", spec="s", labels=(), status="queued", deps=(), kind="work"):
    tid = p.db.add_task(title, spec, kind=kind)
    p.db.update_task(tid, labels=list(labels), depends_on=list(deps), status=status)
    return tid


def _sg_labels(p, tid):
    return json.loads(p.db.task(tid)["labels"])


def _sg_events(p, status=None):
    return p.db.q("SELECT * FROM events WHERE kind='stale_gate'" + (f" AND status='{status}'" if status else "")
                  + " ORDER BY id")


def _sg_hold(p, name, by="user", reason="hold"):
    from ttp.db import PAUSED_RESOURCES_KEY
    p.db.set_kv(PAUSED_RESOURCES_KEY, {**p.db.kv(PAUSED_RESOURCES_KEY, {}),
                                       name: {"by": by, "reason": reason, "since": time.time()}})


def test_stalegate_held_machine_rehomes_the_task_and_keeps_the_hold(env, monkeypatch):
    """A queued task on a machine the user paused moves at once to another allowed machine of the same tag;
    the user's pause stays as it was, and the move is logged on the task."""
    from ttp import stalegates
    from ttp.db import PAUSED_RESOURCES_KEY
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-a-dev")
    held = p.db.kv(PAUSED_RESOURCES_KEY, {})
    tid = _sg_task(p, labels=["resource:box-a-dev", "exclusive:box-a-dev"])
    done = stalegates.sweep(p, _SG_CFG, time.time())
    assert done and _sg_labels(p, tid) == ["resource:box-b-dev", "exclusive:box-b-dev"]
    assert p.db.task(tid)["status"] == "queued" and p.db.kv(PAUSED_RESOURCES_KEY, {}) == held
    obs = p.db.q("SELECT text FROM events WHERE fingerprint LIKE ?", (f"stale_gate_cleared:{tid}:%",))
    assert obs and "box-a-dev is held (the user's pause" in obs[0]["text"] and "box-b" in obs[0]["text"]
    assert "and requeued" not in obs[0]["text"]   # a queued task is not requeued, only moved
    assert stalegates.sweep(p, _SG_CFG, time.time()) == []   # nothing left to fix


def test_stalegate_lent_machine_rehomes_a_blocked_task(env, monkeypatch):
    """A machine lent to another team (a project hold ending on a probe) frees a task blocked on it: moved to
    another allowed machine, requeued, its blocked reason gone."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-a", by="project", reason="lent to another team until the hand-back probe passes")
    tid = _sg_task(p, labels=["resource:box-a"], status="blocked")
    p.db.update_task(tid, blocked_reason="box-a is held")
    stalegates.sweep(p, _SG_CFG, time.time())
    t = p.db.task(tid)
    assert t["status"] == "queued" and t["blocked_reason"] is None and _sg_labels(p, tid) == ["resource:box-b"]
    obs = p.db.q("SELECT text FROM events WHERE fingerprint LIKE ?", (f"stale_gate_cleared:{tid}:%",))
    assert obs and "and requeued" in obs[0]["text"]


def test_stalegate_outage_rehomes_and_machine_specific_or_no_alternative_raises(env, monkeypatch):
    """A machine marked out of service moves a task off it; a task naming the machine itself, or one whose machine
    has no allowed alternative, is raised once it is over 30 min old, never moved: one item per outage record
    (stale_gate-outage-<machine>) listing its tasks."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    machine_ledger.set_outage("box-a", "repair", "demo", "2h")
    machine_ledger.set_outage("box-c", "repair", "demo", "2h")
    moved = _sg_task(p, labels=["resource:box-a"])
    named = _sg_task(p, title="check box-a firmware", labels=["resource:box-a"])
    alone = _sg_task(p, labels=["resource:box-c"])
    now = time.time()
    stalegates.sweep(p, _SG_CFG, now)
    assert _sg_labels(p, moved) == ["resource:box-b"]
    assert _sg_labels(p, named) == ["resource:box-a"] and _sg_labels(p, alone) == ["resource:box-c"]
    assert _sg_events(p) == []   # under 30 min: not yet raised
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    ev = _sg_events(p, "queued")
    assert {json.loads(e["data"])["must_act"]["key"] for e in ev} == {"stale_gate-outage-box-a", "stale_gate-outage-box-c"}
    by_key = {json.loads(e["data"])["must_act"]["key"]: e for e in ev}
    assert f"task #{named} " in by_key["stale_gate-outage-box-a"]["text"]
    assert f"task #{alone} " in by_key["stale_gate-outage-box-c"]["text"]
    assert len(stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60)) == 0   # raised once


def test_stalegate_dead_dependency_dropped_unless_the_spec_names_it(env, monkeypatch):
    """A cancelled dependency the task never names is dropped and the task requeued once the block is over the
    threshold (until then it stays blocked, as the dead-dependency event says); one its spec names is raised
    for the coordinator to re-point instead."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    dead = _sg_task(p, status="cancelled")
    other = _sg_task(p, status="done")
    free = _sg_task(p, deps=[dead, other], status="blocked")
    p.db.update_task(free, blocked_reason=f"dependency #{dead} failed")
    named = _sg_task(p, spec=f"continue the work of #{dead}", deps=[dead], status="blocked")
    now = time.time()
    stalegates.sweep(p, _SG_CFG, now)
    t = p.db.task(free)
    assert json.loads(t["depends_on"]) == [dead, other] and t["status"] == "blocked"   # too young yet
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    t = p.db.task(free)
    assert json.loads(t["depends_on"]) == [other] and t["status"] == "queued"
    assert p.db.task(named)["status"] == "blocked"
    assert [json.loads(e["data"])["must_act"]["key"] for e in _sg_events(p, "queued")] == [f"stale_gate-{named}"]


def test_stalegate_unneeded_dependency_dropped_after_30_min_only(env, monkeypatch):
    """A live dependency whose output the task neither names nor shares a file with is dropped, but only after
    the gate is 30 min old; a task naming a file the dependency touches, or a review, keeps its gate."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    dep = _sg_task(p, title="edit lib/core.py", spec="change lib/core.py", status="queued")
    running = _sg_task(p, title="build the image", spec="build", status="running")
    ahead = _sg_task(p, title="write notes", spec="notes", deps=[running])
    loose = _sg_task(p, title="write the docs", spec="docs/guide.md", deps=[dep])
    shared = _sg_task(p, title="test lib/core.py", spec="run lib/core.py tests", deps=[dep])
    review = _sg_task(p, title="review the change", spec="s", deps=[dep], kind="review")
    now = time.time()
    stalegates.sweep(p, _SG_CFG, now)
    assert json.loads(p.db.task(loose)["depends_on"]) == [dep]   # too young
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    assert json.loads(p.db.task(loose)["depends_on"]) == []
    assert json.loads(p.db.task(shared)["depends_on"]) == [dep]
    assert json.loads(p.db.task(review)["depends_on"]) == [dep]
    assert json.loads(p.db.task(ahead)["depends_on"]) == [running]   # a running dependency is making progress


def test_stalegate_unreasoned_gate_cleared_after_30_min_and_cited_one_kept(env, monkeypatch):
    """A start_when gate over 30 min old that states no reason is cleared and the task requeued; one with a
    why, a cited rule id or a `needs #id` stays."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    since = time.time() - _SG_OLD
    gate = lambda extra=(): ["start_when:test -e /nowhere", f"deferred_since:{since}", *extra]   # noqa: E731
    bare = _sg_task(p, labels=gate())
    why = _sg_task(p, labels=gate(["start_why:the data lands"]))
    rule = _sg_task(p, spec="waits per R-hold-17", labels=gate())
    needs = _sg_task(p, spec="needs #3 output", labels=gate())
    now = time.time()
    stalegates.sweep(p, _SG_CFG, now - 20 * 60)   # the gate is 40 min old at that moment: over the threshold
    assert _sg_labels(p, bare) == []
    for tid in (why, rule, needs):
        assert "start_when:test -e /nowhere" in _sg_labels(p, tid)
    assert p.db.q("SELECT id FROM events WHERE fingerprint LIKE ?", (f"stale_gate_cleared:{bare}:gate:%",))


def test_stalegate_promise_whose_only_owner_is_stuck_is_repointed_or_raised(env, monkeypatch):
    """A promise whose every live owner sits behind a stale gate gets its one clear replacement; with none,
    it is raised as stale_gate-<id>; a later open task naming the owner becomes its owner."""
    from ttp import obligations, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-c")
    owner = _sg_task(p, title="the promised work", labels=["resource:box-c"])   # no alternative of its tag
    now = time.time()
    oid = obligations.add(p, "ship the promised work", [owner], now=now)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    keys = {json.loads(e["data"])["must_act"]["key"] for e in _sg_events(p, "queued")}
    assert keys == {f"stale_gate-{owner}", f"stale_gate-{oid}"}
    carrier = _sg_task(p, title="carry on", spec=f"carries on #{owner}")
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60)
    assert carrier in obligations._owner_ids(obligations.get(p.db, oid))


def test_stalegate_never_repoints_a_promise_to_a_task_detached_from_it(env, monkeypatch):
    from ttp import obligations, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-c")
    owner = _sg_task(p, title="the promised work", labels=["resource:box-c"])
    review = _sg_task(p, title=f"Review #{owner}", kind="review")
    now = time.time()
    oid = obligations.add(p, "ship the promised work", [owner, review], now=now)
    obligations.detach_owner(p, oid, review, "a review of it, not its producer", now=now)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    o = obligations.get(p.db, oid)
    assert obligations._owner_ids(o) == [owner] and obligations._detached(o, review)


def test_stalegate_torn_obligations_state_gives_no_promise_findings_and_the_rest_still_runs(env, monkeypatch):
    """A torn obligation (any error while reading its owners) gives no promise findings; the task findings and
    the Course check's stale-gate line still come out."""
    from ttp import coursecheck, obligations, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-c")
    tid = _sg_task(p, labels=["resource:box-c"])
    now = time.time()
    obligations.add(p, "ship the promised work", [tid], now=now)

    def torn(db, o):
        raise ValueError("torn owners")
    monkeypatch.setattr(obligations, "live_owner_ids", torn)
    found = stalegates.findings(p.db, _SG_CFG, now + _SG_OLD)
    assert stalegates.promises(p.db, _SG_CFG, found, now + _SG_OLD) == []
    lines, _ = coursecheck.lines(p.db, _SG_CFG, None, now + _SG_OLD)
    assert any(f"#{tid}" in x and "stale gate" in x for x in lines), lines


def test_stalegate_detector_fires_in_the_course_check_and_off_switch(env, monkeypatch):
    """The Course check names a task held over 30 min behind a held machine and nothing under 30 min; the
    threshold 0 turns the sweep and the detector off."""
    from ttp import coursecheck, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-c")
    tid = _sg_task(p, labels=["resource:box-c"])
    now = time.time()
    assert not any("stale gate" in x for x in coursecheck.lines(p.db, _SG_CFG, None, now)[0])
    lines, ident = coursecheck.lines(p.db, _SG_CFG, None, now + _SG_OLD)
    assert any(f"#{tid}" in x and "stale gate" in x and "box-c is held" in x for x in lines), lines
    assert f"stale_gate:{tid}" in ident
    off = {**_SG_CFG, "coordinator": {"stale_gate_min": 0}}
    assert stalegates.findings(p.db, off, now + _SG_OLD) == [] and stalegates.sweep(p, off, now + _SG_OLD) == []


def test_stalegate_a_machine_name_sharing_a_prefix_is_not_renamed_and_a_probe_naming_it_is_raised(env, monkeypatch):
    """Only resources on the held machine move: `box-ab` is another machine than `box-a`; a task whose probe
    waits on the held machine is not moved but raised; a dead dependency whose files the task shares is raised."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-a")
    two = _sg_task(p, labels=["resource:box-a", "read:box-ab"])
    probe = _sg_task(p, labels=["resource:box-a", "start_when:ssh box-a true", f"deferred_since:{time.time() - _SG_OLD}"])
    dead = _sg_task(p, title="fix lib/core.py", spec="lib/core.py", status="failed")
    shared = _sg_task(p, title="test lib/core.py", spec="run lib/core.py", deps=[dead], status="blocked")
    now = time.time()
    stalegates.sweep(p, _SG_CFG, now)
    assert _sg_labels(p, two) == ["resource:box-b", "read:box-ab"]
    assert "resource:box-a" in _sg_labels(p, probe) and p.db.task(shared)["status"] == "blocked"
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    keys = {json.loads(e["data"])["must_act"]["key"] for e in _sg_events(p, "queued")}
    assert keys == {f"stale_gate-{probe}", f"stale_gate-{shared}"}


def test_stalegate_a_busy_lock_in_trouble_is_not_a_down_machine(env, monkeypatch):
    """Resources the trouble report lists that are no known machine (a lock, a pool) never move or raise a task."""
    from ttp import machines, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None:
                        {"device": {"failures": 2}, "box-c": {"failures": 2}})
    p = make(env)
    pooled = _sg_task(p, labels=["resource:device"])
    gone = _sg_task(p, labels=["resource:box-c"])
    now = time.time() + _SG_OLD
    stalegates.sweep(p, _SG_CFG, now)
    assert _sg_labels(p, pooled) == ["resource:device"] and _sg_events(p) != []
    assert {json.loads(e["data"])["must_act"]["key"] for e in _sg_events(p)} == {f"stale_gate-{gone}"}


def test_stalegate_a_planned_future_start_after_is_never_cleared(env, monkeypatch):
    """A start_after still in the future is a planned time deferral, never an unreasoned gate: it is
    kept with no why and no cited id, however old the deferral; a past one is still cleared."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    now = time.time()
    planned = _sg_task(p, labels=[f"start_after:{now + 2 * 3600:.0f}",
                                  f"deferred_since:{now - 3600:.0f}"])
    past = _sg_task(p, labels=[f"start_after:{now - 60:.0f}", f"deferred_since:{now - 3600:.0f}"])
    stalegates.sweep(p, _SG_CFG, now)
    assert _sg_labels(p, planned) == [f"start_after:{now + 2 * 3600:.0f}", f"deferred_since:{now - 3600:.0f}"]
    assert _sg_labels(p, past) == []


def test_stalegate_a_task_blocked_on_a_user_ask_stays_blocked(env, monkeypatch):
    """Dropping a dead dependency never starts a task held for another reason: one blocked on a user
    ask keeps its status and blocked reason, only the dependency is dropped."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    dead = _sg_task(p, status="failed")
    ask = _sg_task(p, deps=[dead], status="blocked")
    p.db.update_task(ask, blocked_reason=f"ask #{dead}: waiting on the user's word")
    stalegates.sweep(p, _SG_CFG, time.time())
    stalegates.sweep(p, _SG_CFG, time.time() + _SG_OLD)
    t = p.db.task(ask)
    assert json.loads(t["depends_on"]) == [] and t["status"] == "blocked"
    assert t["blocked_reason"] == f"ask #{dead}: waiting on the user's word"
    obs = p.db.q("SELECT text FROM events WHERE fingerprint LIKE ?", (f"stale_gate_cleared:{ask}:dep:%",))
    assert obs and "and requeued" not in obs[0]["text"]


def test_stalegate_a_wait_whose_retry_when_is_the_dead_dependency_is_released(env, monkeypatch):
    """A waiting task whose retry probe waits on the dead dependency is released once the sweep
    drops it: requeued at once, its retry timer cleared."""
    from ttp import stalegates
    from ttp.db import dump_result
    _sg_env(monkeypatch)
    p = make(env)
    dead = _sg_task(p, status="cancelled")
    waiting = _sg_task(p, deps=[dead])
    p.db.update_task(waiting, not_before=time.time() + 1800,
                     result=dump_result({"status": "waiting", "summary": "waits",
                                         "retry_when": f"landed:#{dead}"}))
    stalegates.sweep(p, _SG_CFG, time.time())
    stalegates.sweep(p, _SG_CFG, time.time() + _SG_OLD)
    t = p.db.task(waiting)
    assert json.loads(t["depends_on"]) == [] and t["status"] == "queued" and t["not_before"] is None


def test_stalegate_rehomes_only_onto_a_resource_the_target_machine_has(env, monkeypatch):
    """A resource is re-homed only when the swapped name lands on the target machine: when the new
    name is another machine's, the task is left where it was instead of re-pointed wrong."""
    from ttp import machines, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "load", lambda: {"box-a": {"tags": ["cpu"]},
                                                   "box-b": {"tags": ["cpu"]},
                                                   "box-b-dev": {"tags": ["cpu"]}})
    p = make(env)
    _sg_hold(p, "box-a")
    clash = _sg_task(p, labels=["resource:box-a-dev"])
    plain = _sg_task(p, labels=["resource:box-a"])
    now = time.time()
    stalegates.sweep(p, _SG_CFG, now)
    assert _sg_labels(p, clash) == ["resource:box-a-dev"]      # box-b-dev is another machine
    assert _sg_labels(p, plain) == ["resource:box-b"]
    assert _sg_events(p) == []   # too young to raise yet
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    assert _sg_labels(p, clash) == ["resource:box-a-dev"]      # never silently retried forever
    assert {json.loads(e["data"])["must_act"]["key"] for e in _sg_events(p)} == {f"stale_gate-{clash}"}
    lines = [x for x, _ in stalegates.course_lines(p.db, _SG_CFG, now + _SG_OLD)]
    assert any(f"#{clash}" in x and "held" in x for x in lines), lines
    assert not any("moved" in x for x in lines if f"#{clash}" in x), lines   # it was not moved


def test_stalegate_a_block_naming_the_resource_is_released_by_the_rehome(env, monkeypatch):
    """A task blocked by a paused *resource* (its reason names the resource, not the machine alias)
    is requeued too when the re-home moves it: the sweep looks at the resource it moved, not only
    the alias."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-a")
    tid = _sg_task(p, labels=["resource:box-a-dev"], status="blocked")
    p.db.update_task(tid, blocked_reason="waits for a paused resource: box-a-dev (ttp resume)")
    stalegates.sweep(p, _SG_CFG, time.time())
    t = p.db.task(tid)
    assert t["status"] == "queued" and t["blocked_reason"] is None
    assert _sg_labels(p, tid) == ["resource:box-b-dev"]


def test_stalegate_releases_a_wait_naming_the_dep_without_a_hash(env, monkeypatch):
    """A retry probe that names the dependency as `ttp landed --task N`, and a task left in a
    literal waiting status, are released when the dead dependency is dropped."""
    from ttp import stalegates
    from ttp.db import dump_result
    _sg_env(monkeypatch)
    p = make(env)
    dead = _sg_task(p, status="failed")
    landed = _sg_task(p, deps=[dead])
    p.db.update_task(landed, not_before=time.time() + 1800,
                     result=dump_result({"status": "waiting", "summary": "waits",
                                         "retry_when": f"ttp landed --task {dead}"}))
    literal = _sg_task(p, deps=[dead], status="waiting")
    p.db.update_task(literal, not_before=time.time() + 1800,
                     result=dump_result({"status": "waiting", "summary": "waits",
                                         "retry_when": f"landed:#{dead}"}))
    stalegates.sweep(p, _SG_CFG, time.time())
    stalegates.sweep(p, _SG_CFG, time.time() + _SG_OLD)
    for tid in (landed, literal):
        t = p.db.task(tid)
        assert json.loads(t["depends_on"]) == [] and t["status"] == "queued" and t["not_before"] is None


def test_stalegate_clearing_a_gate_keeps_a_timer_from_another_source(env, monkeypatch):
    """Clearing an unreasoned start_when gate never wipes a not_before another hold set (a retry
    timer): only the deferral's own labels go."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    now = time.time()
    tid = _sg_task(p, labels=["start_when:test -e /nowhere", f"deferred_since:{now - 4000:.0f}"])
    p.db.update_task(tid, not_before=now + 3600)
    stalegates.sweep(p, _SG_CFG, now)
    t = p.db.task(tid)
    assert _sg_labels(p, tid) == [] and t["not_before"] == now + 3600


def test_stalegate_a_machine_with_only_waits_is_not_named_as_failing(env, monkeypatch):
    """A healthy host whose tasks waited on external things (another task's landing, the run cap,
    a self-inflicted release) is not a machine that 'keeps failing its tasks': only its own
    failures (crashed runs, failed hand-offs, reboots while held) name a machine."""
    from ttp import machines, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {
        "box-c": {"failures": 2}, "box-a": {"failures": 1, "waits": 6}, "box-b": {"waits": 6}})
    p = make(env)
    on_c = _sg_task(p, labels=["resource:box-c"])
    on_a = _sg_task(p, labels=["resource:box-a"])
    on_b = _sg_task(p, labels=["resource:box-b"])
    now = time.time() + _SG_OLD
    stalegates.sweep(p, _SG_CFG, now)
    keys = {json.loads(e["data"])["must_act"]["key"] for e in _sg_events(p)}
    assert keys == {f"stale_gate-{on_c}"}, "box-c failed its own tasks; box-a and box-b only waited"



def _sg_job(p, tid, monkeypatch, live: dict):
    """A run of task `tid` with one detached job, which runs while live[tid] is true; its log was just written."""
    from ttp import detach, jobstop
    rd = p.runs / f"run-{tid}"
    rd.mkdir(parents=True)
    rc = rd / "job.rc"
    rc.with_suffix(".log").write_text("step 1 done\n")
    (rd / detach.REGISTRY).write_text(json.dumps([{"rc": str(rc), "status": "open"}]))
    p.db.x("INSERT INTO runs(task, role, started, dir, status) VALUES(?,?,?,?,?)", (tid, "worker", time.time(), str(rd), "done"))
    real = jobstop.running
    monkeypatch.setattr(jobstop, "running", lambda r: live.get(tid, False) if Path(r) == rc else real(r))


def test_stalegate_a_task_with_a_live_detached_job_is_not_stale_on_a_failing_machine(env, monkeypatch):
    """A task waiting on its own detached job is live while the job runs, however often its machine failed
    lately; once the job has ended, the failing machine raises it."""
    from ttp import machines, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {"box-c": {"failures": 3}})
    p = make(env)
    tid = _sg_task(p, labels=["resource:box-c"], status="waiting")
    live = {tid: True}
    _sg_job(p, tid, monkeypatch, live)
    assert stalegates.findings(p.db, _SG_CFG, time.time() + _SG_OLD) == []
    live[tid] = False
    found = stalegates.findings(p.db, _SG_CFG, time.time() + _SG_OLD)
    assert [(f["task"], f["action"]) for f in found] == [(tid, "raise")]


def test_stalegate_a_promise_owned_by_a_live_job_task_is_not_raised(env, monkeypatch):
    """A promise whose only owner waits on its own running detached job on a failing machine is not stale."""
    from ttp import machines, obligations, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {"box-c": {"failures": 3}})
    p = make(env)
    owner = _sg_task(p, labels=["resource:box-c"], status="waiting")
    _sg_job(p, owner, monkeypatch, {owner: True})
    now = time.time()
    obligations.add(p, "ship the promised work", [owner], now=now)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    assert _sg_events(p) == []


def test_stalegate_event_under_a_matching_mute_is_counted_and_wakes_no_turn(env, monkeypatch):
    """Active mutes on daemon:stale_gate matching a task id or a promise key hold their stale_gate events:
    counted on the mute each pass, stored muted, no must-act item; another task's event still wakes, and a
    held event wakes once its mute has ended."""
    from ttp import mustact, obligations, screen, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-c")
    held = _sg_task(p, labels=["resource:box-c"])
    other = _sg_task(p, labels=["resource:box-c"])
    now = time.time()
    oid = obligations.add(p, "ship the promised work", [other], now=now)
    screen.mute(p.db, "daemon:stale_gate", f"task #{held} ", 12, why="known", now=now)
    screen.mute(p.db, "daemon:stale_gate", f"promise {oid} ", 12, why="known", now=now)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60)
    assert len(_sg_events(p, "muted")) == 2
    assert [json.loads(e["data"])["must_act"]["key"] for e in mustact.events(p.db)] == [f"stale_gate-{other}"]
    assert [m["count"] for m in screen.mutes(p.db, now + _SG_OLD + 60)] == [2, 2]
    stalegates.sweep(p, _SG_CFG, now + 13 * 3600)
    assert _sg_events(p, "muted") == [] and len(mustact.events(p.db)) == 3


def test_stalegate_a_live_job_with_no_recent_progress_raises_its_task_and_promise(env, monkeypatch):
    """A detached job that runs but whose log has not moved within coordinator.stale_gate_progress_s exempts
    neither its task nor the promise it owns from the failing machine; the event names the idle job. A log
    that moves again exempts them once more."""
    import os
    from ttp import machines, obligations, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {"box-c": {"failures": 3}})
    p = make(env)
    tid = _sg_task(p, labels=["resource:box-c"], status="waiting")
    _sg_job(p, tid, monkeypatch, {tid: True})
    log = p.runs / f"run-{tid}" / "job.log"
    now = time.time()
    oid = obligations.add(p, "ship the promised work", [tid], now=now)
    os.utime(log, (now - 3 * 3600, now - 3 * 3600))
    found = stalegates.findings(p.db, _SG_CFG, now + _SG_OLD)
    assert [(f["task"], f["action"]) for f in found] == [(tid, "raise")]
    assert "detached job job alive, no progress since" in found[0]["gate"]
    assert stalegates.promises(p.db, _SG_CFG, found, now + _SG_OLD)[0]["oid"] == oid
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    assert any("detached job job alive, no progress since" in e["text"] for e in _sg_events(p))
    os.utime(log, (now + _SG_OLD - 60, now + _SG_OLD - 60))
    assert stalegates.findings(p.db, _SG_CFG, now + _SG_OLD) == []
    longer = {**_SG_CFG, "coordinator": {"stale_gate_min": 30, "stale_gate_progress_s": 5 * 3600}}
    os.utime(log, (now - 3 * 3600, now - 3 * 3600))
    assert stalegates.findings(p.db, longer, now + _SG_OLD) == []


def test_stalegate_a_job_with_a_declared_progress_file_is_progressing_while_that_file_moves(env, monkeypatch):
    """A detached job whose stdout log is old but whose declared --progress-file was written within
    coordinator.stale_gate_progress_s is not idle; once that file is old too, it is named as idle."""
    import os
    from ttp import detach, machines, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {"box-c": {"failures": 3}})
    p = make(env)
    tid = _sg_task(p, labels=["resource:box-c"], status="waiting")
    _sg_job(p, tid, monkeypatch, {tid: True})
    rd = p.runs / f"run-{tid}"
    beat = rd / "own.heartbeat"
    beat.write_text("x")
    reg = rd / detach.REGISTRY
    reg.write_text(json.dumps([{**json.loads(reg.read_text())[0], "progress_file": str(beat)}]))
    now = time.time()
    os.utime(rd / "job.log", (now - 3 * 3600, now - 3 * 3600))
    os.utime(beat, (now + _SG_OLD - 60, now + _SG_OLD - 60))
    assert stalegates.findings(p.db, _SG_CFG, now + _SG_OLD) == []
    os.utime(beat, (now - 3 * 3600, now - 3 * 3600))
    found = stalegates.findings(p.db, _SG_CFG, now + _SG_OLD)
    assert [(f["task"], f["action"]) for f in found] == [(tid, "raise")]


def _sg_outage_world(p, reason="route down"):
    """box-c (no allowed alternative) in a recorded outage, with three tasks on it and a promise owned by one."""
    from ttp import machine_ledger, obligations
    machine_ledger.set_outage("box-c", reason, "demo", "6h", covers="network")
    tids = [_sg_task(p, title=f"job {i}", labels=["resource:box-c"]) for i in range(3)]
    now = time.time()
    oid = obligations.add(p, "ship the promised work", [tids[0]], now=now)
    return tids, oid, now


def test_stalegate_one_outage_record_raises_one_event_for_its_tasks_and_promise(env, monkeypatch):
    """One outage record holding 3 tasks and 1 promise raises exactly one stale_gate event (4 before the
    grouping), keyed stale_gate-outage-<machine>, listing every holder; repeated sweeps and a renewed expiry
    raise nothing more."""
    from ttp import machine_ledger, mustact, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    ev = _sg_events(p, "queued")
    assert len(ev) == 1
    it = mustact.item(ev[0])
    assert it["key"] == "stale_gate-outage-box-c" and it["tasks"] == sorted(tids) and it["promises"] == [oid]
    assert all(f"task #{t} " in ev[0]["text"] for t in tids) and f"promise {oid}" in ev[0]["text"]
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60)
    machine_ledger.set_outage("box-c", "route down", "demo", "6h", covers="network", now=now + _SG_OLD + 120)   # renewal
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 180)
    assert len(_sg_events(p)) == 1


def test_stalegate_one_answer_settles_every_holder_of_the_outage_and_a_new_holder_joins_it(env, monkeypatch):
    """A noop naming the key, a task_update of any listed task or an obligation on the listed promise each
    settle the item; once answered, a renewed expiry and a task gated later raise no new event, while a
    still-queued item lists the later task."""
    from ttp import mustact, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    it = mustact.item(_sg_events(p, "queued")[0])
    for acts in ([{"type": "noop", "why": "stale_gate-outage-box-c: the route outage blocks every alternative"}],
                 [{"type": "task_update", "id": tids[2], "text": "x"}],
                 [{"type": "obligation", "key": oid, "evidence": "x"}]):
        assert mustact.acted(it, acts, {0}), acts
    late = _sg_task(p, title="late job", labels=["resource:box-c"])
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60)
    queued = _sg_events(p, "queued")
    assert len(queued) == 1 and f"task #{late} " in queued[0]["text"] and late in mustact.item(queued[0])["tasks"]
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (queued[0]["id"],))   # the turn answered it
    _sg_task(p, title="later job", labels=["resource:box-c"])
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 120)
    assert _sg_events(p, "queued") == [] and len(_sg_events(p)) == 1


def test_stalegate_outage_item_comes_back_once_for_a_new_reason_or_a_reopened_record(env, monkeypatch):
    """A changed reason text, or a record that ended and returned, is a new episode: exactly one new event
    each; the old item, if still queued, is handled."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")
    machine_ledger.set_outage("box-c", "switch replaced, still down", "demo", "6h", covers="network",
                              now=now + _SG_OLD + 60)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 120)
    assert len(_sg_events(p)) == 2 and len(_sg_events(p, "queued")) == 1
    p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")
    machine_ledger.clear_outage("box-c")
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 180)   # the record ended: its episode is forgotten
    assert _sg_events(p, "queued") == [] and stalegates._open_episodes(p.db, now, {}) == {}
    machine_ledger.set_outage("box-c", "switch replaced, still down", "demo", "6h", covers="network",
                              now=now + _SG_OLD + 240)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 300)
    assert len(_sg_events(p)) == 3 and len(_sg_events(p, "queued")) == 1


def _sg_at(day_offset, hhmm):
    """An absolute end (UTC) `day_offset` days ahead at `hhmm`: a re-stamp's `until`."""
    import datetime as dt
    d = dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=day_offset)
    return f"{d.isoformat()}T{hhmm}:00Z"


def test_stalegate_restamps_moving_the_end_and_the_still_note_keep_the_outage_item_settled(env, monkeypatch):
    """Re-stamps of one outage that move its end back and forth (18:30, 17:22, 18:30, 17:41), rewrite its
    '(still refused at HH:MM)' note (past midnight, with its date), and let a second project's entry lapse and
    come back raise nothing new once the item is answered."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p, "route down since 16:15 PST 12-12 (still refused at 16:49 PST)")
    machine_ledger.set_outage("box-c", "route down since 16:15 PST: box unreachable", "peer", "70m",
                              covers="network", now=now)
    t0 = now + _SG_OLD
    stalegates.sweep(p, _SG_CFG, t0)
    assert len(_sg_events(p)) == 1
    p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")   # the turn answered it
    for i, (end, at) in enumerate([("18:30", "16:58 PST"), ("17:22", "17:10 PST"), ("18:30", "23:55 PST 12-12"),
                                    ("17:41", "00:10 PST 12-13")]):
        machine_ledger.set_outage("box-c", f"route down since 16:15 PST 12-12 (still refused at {at})", "demo",
                                  _sg_at(1, end), covers="network", now=t0 + i * 600 + 60)
        if i == 2:   # the second project's entry lapsed at the last sweep; re-stamped, only its time differs
            machine_ledger.set_outage("box-c", "route down since 16:20 PST: box unreachable", "peer", "1h",
                                      covers="network", now=t0 + i * 600 + 60)
        stalegates.sweep(p, _SG_CFG, t0 + i * 600 + 120)
    assert len(_sg_events(p)) == 1 and _sg_events(p, "queued") == []


def test_stalegate_a_new_cause_on_a_restamped_outage_raises_once(env, monkeypatch):
    """A cause that changes once its times are stripped raises one new item; its own re-stamps after that, and
    the earlier cause coming back in the same outage, raise nothing more."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p, "route down (still refused at 16:49 PST)")
    t0 = now + _SG_OLD
    stalegates.sweep(p, _SG_CFG, t0)
    p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")
    stamps = ["switch failed at 17:02 PST", "switch failed at 17:30 PST", "route down (still refused at 17:40 PST)"]
    for i, why in enumerate(stamps):
        machine_ledger.set_outage("box-c", why, "demo", _sg_at(1, "18:30"), covers="network", now=t0 + i * 600 + 60)
        stalegates.sweep(p, _SG_CFG, t0 + i * 600 + 120)
        if i == 0:
            assert len(_sg_events(p, "queued")) == 1 and "switch failed" in _sg_events(p, "queued")[0]["text"]
            p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")
    assert len(_sg_events(p)) == 2 and _sg_events(p, "queued") == []


def test_stalegate_an_outage_that_ends_and_a_new_one_with_the_same_cause_raises_again(env, monkeypatch):
    """An outage whose end passes, seen ended by a sweep, then recorded again with the same text is a new
    outage: one new item."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    t0 = now + _SG_OLD
    stalegates.sweep(p, _SG_CFG, t0)
    p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")
    stalegates.sweep(p, _SG_CFG, now + 7 * 3600)   # its 6 h end passed
    assert "box-c" not in (p.db.kv(stalegates.OUTAGES_KEY) or {})
    machine_ledger.set_outage("box-c", "route down", "demo", "6h", covers="network", now=now + 7 * 3600 + 60)
    stalegates.sweep(p, _SG_CFG, now + 7 * 3600 + 120)
    assert len(_sg_events(p)) == 2 and len(_sg_events(p, "queued")) == 1


def test_stalegate_gates_not_on_an_outage_record_keep_one_event_each(env, monkeypatch):
    """Gates that are not a machine's outage record (here a hold on the machine) are not folded: one event
    per task."""
    from ttp import mustact, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    _sg_hold(p, "box-c")
    held = [_sg_task(p, labels=["resource:box-c"]) for _ in range(2)]
    stalegates.sweep(p, _SG_CFG, time.time() + _SG_OLD)
    assert {mustact.item(e)["key"] for e in _sg_events(p, "queued")} == {f"stale_gate-{t}" for t in held}


def test_stalegate_a_probe_gated_task_and_a_promise_across_two_holds_are_not_folded_wrongly(env, monkeypatch):
    """A task whose start_when probe names the outage machine folds into its item; a promise whose owners sit
    on two different outage machines, or on an outage and a hold, is raised on its own."""
    from ttp import machine_ledger, machines, mustact, obligations, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "load", lambda: {**_SG_MACHINES, "box-d": {"tags": ["tpu"]}})
    cfg = {**_SG_CFG, "machines": {"allowed": ["box-a", "box-b", "box-c", "box-d"]}}
    p = make(env)
    machine_ledger.set_outage("box-c", "route down", "demo", "6h", covers="network")
    machine_ledger.set_outage("box-d", "power work", "demo", "6h")
    a = _sg_task(p, title="on c", labels=["resource:box-c"])
    probe = _sg_task(p, title="probe c", labels=["start_when:ssh box-c true || exit 1"])
    b = _sg_task(p, title="on d", labels=["resource:box-d"])
    now = time.time()
    both = obligations.add(p, "spans two outages", [a, b], now=now)
    stalegates.sweep(p, cfg, now + _SG_OLD)
    keys = {mustact.item(e)["key"]: mustact.item(e) for e in _sg_events(p, "queued")}
    assert f"stale_gate-{both}" in keys, keys
    c_item = keys["stale_gate-outage-box-c"]
    assert probe in c_item["tasks"] and a in c_item["tasks"]
    assert both not in c_item.get("promises", [])


def test_stalegate_two_projects_renewing_one_outage_alternately_raise_no_new_event(env, monkeypatch):
    """Each project's entry on a machine renews on its own, and the merged record's order follows each
    entry's start: the reason the episode keys on does not change, so no new event comes."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    machine_ledger.set_outage("box-c", "route down", "proj-a", "6h", covers="network")
    machine_ledger.set_outage("box-c", "switch swap", "proj-b", "6h", covers="network")
    _sg_task(p, labels=["resource:box-c"])
    now = time.time()
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")
    for i, by in enumerate(["proj-a", "proj-b", "proj-a"]):
        machine_ledger.set_outage("box-c", "route down" if by == "proj-a" else "switch swap", by, "6h",
                                  covers="network", now=now + _SG_OLD + 60 * (i + 1))
        stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60 * (i + 1) + 30)
    assert len(_sg_events(p)) == 1 and _sg_events(p, "queued") == []


def test_stalegate_a_muted_holder_is_left_out_of_the_outage_item_and_a_muted_item_is_held(env, monkeypatch):
    """A mute naming one task, by id or by its old per-task key, keeps it out of the outage item (counted); a mute naming the item's key holds
    the whole item, which wakes once the mute ends."""
    from ttp import machine_ledger, mustact, screen, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    screen.mute(p.db, "daemon:stale_gate", f"task #{tids[1]} ", 12, why="known", now=now)
    screen.mute(p.db, "daemon:stale_gate", f"stale_gate-{tids[2]}", 12, why="set before the grouping", now=now)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    it = mustact.item(_sg_events(p, "queued")[0])
    assert it["tasks"] == [tids[0]]
    p.db.x("UPDATE events SET status='handled' WHERE kind='stale_gate'")
    machine_ledger.set_outage("box-c", "switch swap", "demo", "6h", covers="network", now=now + _SG_OLD + 60)
    screen.mute(p.db, "daemon:stale_gate", "stale_gate-outage-box-c", 1, why="known", now=now + _SG_OLD + 60)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 120)
    assert _sg_events(p, "queued") == [] and len(_sg_events(p, "muted")) == 1
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 2 * 3600)
    assert len(_sg_events(p, "queued")) == 1


def test_stalegate_an_outage_item_swept_unanswered_does_not_settle_a_task_gated_later(env, monkeypatch):
    """When every holder of a still-queued outage item has left, the item is handled with no answer; a task
    gated on the same record afterwards raises a new event (it is not settled by an answer nobody gave)."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    for t in tids:
        p.db.update_task(t, status="cancelled")
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60)
    assert _sg_events(p, "queued") == []
    late = _sg_task(p, title="late job", labels=["resource:box-c"])
    stalegates.sweep(p, _SG_CFG, now + 2 * _SG_OLD)
    queued = _sg_events(p, "queued")
    assert len(queued) == 1 and f"task #{late} " in queued[0]["text"]


def test_stalegate_the_outage_item_is_settled_by_a_real_turn_answer_with_no_rewake(env, monkeypatch):
    """A turn whose noop names the outage key settles the item through mustact.settle (no rewake); a turn that
    touches nothing leaves it to be raised once more."""
    from ttp import mustact, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    ev = _sg_events(p, "queued")[0]
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    before = len(p.db.q("SELECT id FROM events"))
    assert mustact.settle(p, [ev["id"]], [{"type": "noop", "why": "stale_gate-outage-box-c: route outage"}], {0},
                          now + _SG_OLD + 10) == []
    assert len(p.db.q("SELECT id FROM events")) == before
    mustact.settle(p, [ev["id"]], [{"type": "noop", "why": "all quiet"}], {0}, now + _SG_OLD + 20)
    assert len(p.db.q("SELECT id FROM events")) == before + 1


def test_stalegate_a_reason_change_while_the_item_is_still_queued_raises_one_new_event_not_one_per_sweep(env, monkeypatch):
    """The reason changes while the first item is unanswered: the old item is handled and exactly one new one
    is raised, however many sweeps follow."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    machine_ledger.set_outage("box-c", "switch replaced, still down", "demo", "6h", covers="network",
                              now=now + _SG_OLD + 30)
    for i in range(5):
        stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60 * (i + 1))
    assert len(_sg_events(p)) == 2 and len(_sg_events(p, "queued")) == 1


def test_stalegate_course_check_has_one_line_per_outage_record(env, monkeypatch):
    """Tasks and a promise held by one machine down-record make one Course check line naming all of them, not
    one line per task; a gate that is not a down-record keeps its own line."""
    from ttp import stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    lines = [x for x, _ in stalegates.course_lines(p.db, _SG_CFG, now + _SG_OLD)]
    assert len(lines) == 1, lines
    assert all(f"#{t}" in lines[0] for t in tids) and f"promise {oid}" in lines[0]
    assert "stale_gate-outage-box-c" in lines[0]
    assert len({i for _, i in stalegates.course_lines(p.db, _SG_CFG, now + _SG_OLD)}) == 1


def test_stalegate_outage_item_still_queued_leaves_out_holders_muted_since(env, monkeypatch):
    """A queued machine item whose every holder is muted afterwards is swept away (not kept live and listing
    the muted holders); a holder muted while others remain drops out of the still-queued item's text."""
    from ttp import screen, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD)
    assert all(f"task #{t} " in _sg_events(p, "queued")[0]["text"] for t in tids)
    screen.mute(p.db, "daemon:stale_gate", f"task #{tids[1]} ", 12, why="known", now=now + _SG_OLD)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 60)
    assert f"task #{tids[1]} " not in _sg_events(p, "queued")[0]["text"]
    for name in ("task #", f"promise {oid}"):
        screen.mute(p.db, "daemon:stale_gate", name, 12, why="known", now=now + _SG_OLD + 60)
    stalegates.sweep(p, _SG_CFG, now + _SG_OLD + 120)
    assert _sg_events(p, "queued") == []


def _sg_held_owners(p, tid, monkeypatch, jobless=False):
    """Two owners of one obligation: `tid` gated on box-c by its resource, and a second task with no resource
    whose own live detached jobs hold box-c. Returns (job task, obligation id)."""
    from ttp import obligations, onhost
    p.db.update_task(tid, labels=["resource:box-c"])
    jt = _sg_task(p, title="soak on the far box")
    monkeypatch.setattr(onhost, "live_jobs", lambda pr, t: (1, ["box-c"], 0, []) if t["id"] == jt else (0, [], 0, []))
    return jt, obligations.add(p, "ship the promised work", [tid, jt], now=time.time())


def test_stalegate_an_obligation_whose_owners_all_wait_on_one_outage_raises_no_overdue_and_joins_its_item(env, monkeypatch):
    """One owner gated on box-c, one waiting on its own live jobs that hold box-c, box-c under a recorded
    outage: three overdue intervals raise no obligation_overdue, and the obligation is listed in the one
    stale_gate-outage item."""
    from ttp import machine_ledger, mustact, obligations as ob, stalegates
    _sg_env(monkeypatch)
    p, d, now, tid, check = _ob_setup(env, monkeypatch)
    machine_ledger.set_outage("box-c", "route down", "demo", "48h", covers="network")
    jt, oid = _sg_held_owners(p, tid, monkeypatch)
    for k in (1, 2, 3):
        at = now + k * (ob.CLOCK_S + 60)
        assert check(at) == []
        stalegates.sweep(p, _SG_CFG, at)
    ev = _sg_events(p, "queued")
    assert len(ev) == 1 and mustact.item(ev[0])["promises"] == [oid] and f"promise {oid}" in ev[0]["text"]


def test_stalegate_an_obligation_with_an_owner_not_held_by_the_outage_still_raises_overdue(env, monkeypatch):
    """With the second owner free to run, the obligation goes overdue as without a recorded outage."""
    from ttp import machine_ledger, obligations as ob, onhost
    _sg_env(monkeypatch)
    p, d, now, tid, check = _ob_setup(env, monkeypatch)
    machine_ledger.set_outage("box-c", "route down", "demo", "48h", covers="network")
    jt, oid = _sg_held_owners(p, tid, monkeypatch)
    monkeypatch.setattr(onhost, "live_jobs", lambda pr, t: (0, [], 0, []))   # the second owner holds nothing on box-c
    assert len(check(now + ob.CLOCK_S + 60)) == 1


def test_stalegate_overdue_resumes_a_full_interval_after_the_outage_record_ends(env, monkeypatch):
    """Case 3. While the record stands nothing is raised; once it ends the owners' clocks restart from that
    moment: no overdue at once, one a full interval later."""
    from ttp import machine_ledger, obligations as ob
    _sg_env(monkeypatch)
    p, d, now, tid, check = _ob_setup(env, monkeypatch)
    machine_ledger.set_outage("box-c", "route down", "demo", "48h", covers="network")
    jt, oid = _sg_held_owners(p, tid, monkeypatch)
    assert check(now + ob.CLOCK_S + 60) == []
    end = now + 3 * ob.CLOCK_S
    machine_ledger.clear_outage("box-c")
    assert check(end) == [] and check(end + ob.CLOCK_S - 60) == []
    assert len(check(end + ob.CLOCK_S + 60)) == 1


def test_stalegate_a_renewal_rewording_only_clock_times_or_the_expiry_raises_nothing_a_new_cause_does(env, monkeypatch):
    """A renewal with a later expiry, or with the embedded time in another zone, raises no new item; a
    different cause raises exactly one."""
    from ttp import machine_ledger, stalegates
    _sg_env(monkeypatch)
    p = make(env)
    tids, oid, now = _sg_outage_world(p, reason="route down since 09:30 PST")
    at = now + _SG_OLD
    stalegates.sweep(p, _SG_CFG, at)
    assert len(_sg_events(p)) == 1
    machine_ledger.set_outage("box-c", "route down since 09:30 PST", "demo", "12h", covers="network", now=at + 60)
    stalegates.sweep(p, _SG_CFG, at + 120)
    machine_ledger.set_outage("box-c", "route down since 17:30 UTC", "demo", "12h", covers="network", now=at + 180)
    stalegates.sweep(p, _SG_CFG, at + 240)
    assert len(_sg_events(p)) == 1
    machine_ledger.set_outage("box-c", "switch replaced, still down", "demo", "12h", covers="network", now=at + 300)
    stalegates.sweep(p, _SG_CFG, at + 360)
    assert len(_sg_events(p)) == 2


def _sg_probe_task(p, probe):
    """A deferred task on box-c gated on start_when `probe`."""
    return _sg_task(p, labels=["resource:box-c", f"start_when:{probe}", "start_why:waits for the lane's results", f"deferred_since:{time.time() - 4 * 3600}"])


def _sg_aged_log(p, tid, idle):
    """Make the job's log `idle` seconds old as of the sweep time of these tests, now + _SG_OLD."""
    import os
    log = p.runs / f"run-{tid}" / "job.log"
    t = time.time() + _SG_OLD - idle
    os.utime(log, (t, t))


def test_stalegate_a_planned_long_session_with_a_probe_that_runs_fine_and_a_live_lane_is_not_stale(env, monkeypatch):
    """A planned long detached session (its log 2 h old, past stale_gate_progress_s), its start_when
    probe answering a plain exit 1 (not yet), its machine with recent failures: no finding. A probe that is not
    fine (never ran, unreachable 255, or an old verdict), or a log past the default expected duration, raises."""
    from ttp import machines, progress, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {"box-c": {"failures": 3}})
    p = make(env)
    probe = "test -e /x/ok || exit 1"
    tid = _sg_probe_task(p, probe)
    _sg_job(p, tid, monkeypatch, {tid: True})
    now = time.time() + _SG_OLD
    _sg_aged_log(p, tid, 2 * 3600)
    raised = lambda: [(f["task"], f["action"]) for f in stalegates.findings(p.db, _SG_CFG, now)]
    assert raised() == [(tid, "raise")]   # no probe verdict kept: not known to run fine
    progress.note_probe(p.db, tid, probe, 255, "ssh: unreachable", now - 60)
    assert raised() == [(tid, "raise")]
    progress.note_probe(p.db, tid, probe, 1, "not yet", now - 30)
    assert raised() == []
    stalegates.sweep(p, _SG_CFG, now)
    assert _sg_events(p) == []
    _sg_aged_log(p, tid, 4 * 3600)   # idle past the expected duration: stalled
    found = stalegates.findings(p.db, _SG_CFG, now)
    assert [(f["task"], f["action"]) for f in found] == [(tid, "raise")] and "no progress since" in found[0]["gate"]
    _sg_aged_log(p, tid, 2 * 3600)
    assert raised() == []
    assert progress.probe_fine(p.db, p.db.task(tid), now + 3600) is False   # the verdict is old by then


def test_stalegate_a_declared_expected_duration_extends_the_idle_window_of_a_probe_that_runs_fine(env, monkeypatch):
    """A job whose `ttp progress report` line declared expected_wait_s is not idle until that time has passed,
    though its log is older than the default window; past it, it is named as idle."""
    from ttp import machines, progress, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {"box-c": {"failures": 3}})
    p = make(env)
    probe = "test -e /x/ok || exit 1"
    tid = _sg_probe_task(p, probe)
    _sg_job(p, tid, monkeypatch, {tid: True})
    now = time.time() + _SG_OLD
    _sg_aged_log(p, tid, 4 * 3600)
    progress.note_probe(p.db, tid, probe, 1, "not yet", now - 30)
    assert [f["action"] for f in stalegates.findings(p.db, _SG_CFG, now)] == ["raise"]
    rc = p.runs / f"run-{tid}" / "job.rc"
    rec = progress.record("result", "box/job", "session running", env={"TTP_TASK": str(tid), "TTP_DETACH_RC": str(rc)},
                          now=now - 3600, expected_wait_s=3 * 3600)
    progress.append(p.state, rec)
    assert stalegates.findings(p.db, _SG_CFG, now) == []
    assert [f["action"] for f in stalegates.findings(p.db, _SG_CFG, now + 3 * 3600)] == ["raise"]


def test_stalegate_a_machine_that_is_unreachable_with_dead_jobs_still_raises(env, monkeypatch):
    """The true positive: the machine keeps failing and the task's jobs are dead, even with a probe that ran fine."""
    from ttp import machines, progress, stalegates
    _sg_env(monkeypatch)
    monkeypatch.setattr(machines, "trouble", lambda db, now=None, seen=None: {"box-c": {"failures": 3}})
    p = make(env)
    probe = "test -e /x/ok || exit 1"
    tid = _sg_probe_task(p, probe)
    _sg_job(p, tid, monkeypatch, {tid: False})
    now = time.time() + _SG_OLD
    progress.note_probe(p.db, tid, probe, 1, "not yet", now - 30)
    found = stalegates.findings(p.db, _SG_CFG, now)
    assert [(f["task"], f["action"]) for f in found] == [(tid, "raise")]
    stalegates.sweep(p, _SG_CFG, now)
    assert any("box-c keeps failing its tasks" in e["text"] for e in _sg_events(p))


def test_machine_failures_leave_out_a_tasks_own_stops_and_count_a_real_failure(env):
    """machines.stats counts a task_failed or task_blocked event as a machine failure unless it carries the
    own-stop marker the daemon sets (a wait on a probe, a dependency or its live jobs; a budget or run-limit
    stop; a guard refusal); a failure with no marker, and an older event with none, still count."""
    from ttp import localfault, machines
    p = make(env)
    now = time.time()
    t = p.db.add_task("soak")
    p.db.update_task(t, labels=["resource:box-c"])
    for i, (kind, data) in enumerate((
            ("task_blocked", {"own": "wait"}), ("task_blocked", {"own": "dependency"}), ("task_failed", {"own": "budget"}),
            ("task_blocked", {"own": "run limit"}), ("task_failed", {"own": "guard"}), ("task_blocked", {"own": "own jobs"}))):
        p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?,?)",
               (now - 60 * i, f"task:{t}", kind, f"{kind}:{i}", "normal", "x", json.dumps(data), "new", t))
    assert machines.stats(p.db, now).get("box-c", {}).get("failures", 0) == 0, machines.stats(p.db, now)
    p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?,?)",
           (now - 5, f"task:{t}", "task_failed", "task_failed:real", "normal", "x", json.dumps({"summary": "ssh failed"}), "new", t))
    assert machines.stats(p.db, now)["box-c"]["failures"] == 1
    # A wait or a guard stop whose hand-off reports an unreachable host or timeout is still the machine's failure.
    for kind, own in (("wait", {"retry_when": "test -e /x", "summary": "ssh 255, host unreachable"}),
                      ("guard", {"summary": "command timed out on the host"}), ("jobs", {"reason": "broker refused the job"})):
        assert localfault.own_stop(own, local=["guard"] if kind == "guard" else (), jobs=kind == "jobs") == "", kind
    assert localfault.own_stop({"summary": "its job runs on"}, jobs=True) == "own jobs"
    assert localfault.own_stop({"retry_when": "test -e /x"}) == "wait" and localfault.own_stop({}) == ""
    p.db.x("INSERT INTO runs(task, role, status, dir, started, ended, note) VALUES(?,?,?,?,?,?,?)",
                 (t, "worker", "failed", str(p.base / "none"), now - 70, now - 60, json.dumps({"own": "budget"})))
    assert machines.stats(p.db, now)["box-c"]["failures"] == 1 and machines.stats(p.db, now)["box-c"]["runs"] == 0   # an own-stop run row
    assert localfault.own_stop({}, budget=True) == "budget" and localfault.own_stop({}, local=["guard"]) == "guard"
    assert localfault.own_stop_of(json.dumps({"own": "wait"})) == "wait" and localfault.own_stop_of("{}") == ""
