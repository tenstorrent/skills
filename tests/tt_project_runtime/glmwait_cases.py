# GLM window wait tests (glmwait.py, release flag glm_quota_wait) of tests/test_tt_project_runtime.py, which runs
# this file in its own namespace (see _include_cases there): a GLM-picked start that would fall back on quota,
# pacing or full slots waits a bounded, shown time for GLM's next window. Add new GLM wait tests here.
from __future__ import annotations


def _gw_setup(env, monkeypatch, cause="quota", until_s=600, on=True, max_min=None):
    """A project with the GLM work route on (no holdout) and the wait flag set; each start's route falls back
    for `cause`: quota (the bucket refills `until_s` from now; `until_s` may be a {title: s} map), paced
    (the quota is exhausted and resets `until_s` from now) or busy (the routed slots stayed full)."""
    from ttp import configwho
    from ttp import daemon as dmod
    p = make(env)
    p.set_config("core_provider", "claude")
    _route_config(p, route=None)
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "holdout": 0, "quota_wait": on},
                 by=configwho.by("user", via="cli"))
    if max_min is not None:
        p.set_config("providers.chat.glm_wait_max_min", max_min)
    monkeypatch.setattr(dmod.route, "cooling", lambda db, name, now: "")
    d = dmod.Daemon(p.base)
    if cause == "quota":
        def alt(task, model, cls, now, tier):
            s = until_s.get(task.get("title"), 600) if isinstance(until_s, dict) else until_s
            return {"from": model, "until": now + s, "why": "bucket empty"}
        monkeypatch.setattr(d, "_quota_alt", alt)
    elif cause == "paced":
        monkeypatch.setattr(dmod.glmquota, "paced", lambda cfg, task, cls=None, now=None: dmod.glmquota.REASON)
        monkeypatch.setattr(dmod.glmquota, "view", lambda cfg, now=None: {
            "exhausted": True, "reset": (now or time.time()) + until_s, "short": True})
    elif cause == "busy":
        real = d._no_room
        monkeypatch.setattr(d, "_no_room", lambda prov, ctx: "slots" if prov == "chat" else real(prov, ctx))
        monkeypatch.setattr(d, "_route_wait", lambda task, now: None)
    return p, d


def _gw_dispatch(p, d, monkeypatch, *tasks):
    """Add `tasks` (dicts of task_add fields) when given, dispatch once; returns {title: provider} of the starts."""
    from ttp import budget as bud
    from ttp import coordinator as coord
    started = {}
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.update(
        {k["task"]["title"]: provider}) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    for prov in ("claude", "chat"):
        d.gates[prov] = bud.Gate(prov, regime="windows", max_parallel=6)
    for t in tasks:
        assert coord.apply(p, [{"type": "task_add", "spec": "s", "kind": "work", "tier": "standard",
                                "priority": 3, **t}]) == []
    d.dispatch()
    return list(started), started


def _gw_record(p):
    from ttp import glmwait
    f = p.state / glmwait.FILE
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


@pytest.mark.parametrize("cause,reason", [("quota", "quota"), ("paced", "paced"), ("busy", "busy_wait_expired")])
def test_a_glm_picked_start_waits_for_a_near_glm_window_instead_of_starting_on_sonnet(env, monkeypatch, cause, reason):
    # cells: wait-quota, wait-paced, wait-busy
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, cause, until_s=600)
    running, started = _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})
    assert running == [] and started == {}, "it waits, it does not start on the fallback model"
    (w,) = glmwait.waits(p.db).values()
    assert w["reason"] == reason and w["then"] == "Sonnet" and w["max_min"] == 30
    assert w["until"] - w["since"] <= 30 * 60 + 1


def test_with_the_flag_off_a_glm_picked_start_falls_back_at_once(env, monkeypatch):
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota", on=False)
    running, _ = _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})
    assert running == ["sum the logs"] and glmwait.waits(p.db) == {}


def test_the_quota_alternate_comes_first_and_ends_a_kept_wait(env, monkeypatch):
    # cells: alternate-first
    p, d = _gw_setup(env, monkeypatch, "quota")
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == []
    monkeypatch.setattr(d, "_quota_alt", lambda task, model, cls, now, tier: {
        "from": model, "until": now + 600, "why": "bucket empty", "to": "alt-model"})
    running, started = _gw_dispatch(p, d, monkeypatch)
    assert running == ["sum the logs"] and started["sum the logs"] == "chat"
    (rec,) = _gw_record(p)
    assert rec["outcome"] == "alternate" and rec["reason"] == "quota"


def test_urgent_work_falls_back_at_once_while_other_work_waits(env, monkeypatch):
    # cells: urgent-falls-back
    p, d = _gw_setup(env, monkeypatch, "quota")
    running, started = _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"},
                                    {"title": "fix the outage", "priority": 1}, {"title": "answer", "reply_chat": "c1"})
    assert sorted(running) == ["answer", "fix the outage"] and set(started.values()) == {"claude"}


def test_a_wait_past_its_bound_falls_back_and_is_recorded(env, monkeypatch):
    # cells: maxwait-falls-back
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == []
    waits = glmwait.waits(p.db)
    (k,) = waits
    waits[k]["since"] -= 31 * 60
    p.db.set_kv(glmwait.KV, waits)
    running, _ = _gw_dispatch(p, d, monkeypatch)
    assert running == ["sum the logs"] and glmwait.waits(p.db) == {}
    (rec,) = _gw_record(p)
    assert rec["outcome"] == "sonnet" and rec["waited_s"] >= 31 * 60 and rec["end"] == "quota"


def test_a_glm_window_further_off_than_the_bound_falls_back_at_once(env, monkeypatch):
    # cells: far-reset-falls-back
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota", until_s={"far": 45 * 60, "near": 10 * 60})
    running, started = _gw_dispatch(p, d, monkeypatch, {"title": "far"}, {"title": "near"})
    assert running == ["far"] and started["far"] == "claude" and len(glmwait.waits(p.db)) == 1


def test_a_kept_wait_shows_in_status_with_its_window_bound_and_fallback(env, monkeypatch):
    # cells: wait-shown-in-status
    from ttp import cli
    p, d = _gw_setup(env, monkeypatch, "quota")
    _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})
    text = cli.status_text(p)
    assert re.search(r"queued, waiting for GLM's window at .+ \(at most 30 min\), then Sonnet: sum the logs", text), text


def test_a_wait_that_gets_glm_records_its_minutes_and_block_ledger_line(env, monkeypatch):
    # cells: wait-minutes-recorded
    from ttp import blockledger, glmwait
    p, d = _gw_setup(env, monkeypatch, "quota", max_min=20)
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == []
    d = type(d)(p.base)   # a daemon restart keeps the wait
    waits = glmwait.waits(p.db)
    (k,) = waits
    assert waits[k]["max_min"] == 20
    waits[k]["since"] -= 300
    p.db.set_kv(glmwait.KV, waits)
    monkeypatch.setattr(d, "_quota_alt", lambda task, model, cls, now, tier: None)   # GLM has room again
    running, _ = _gw_dispatch(p, d, monkeypatch)
    assert running == ["sum the logs"]
    (rec,) = _gw_record(p)
    assert rec["outcome"] == "glm" and rec["task"] == int(k) and rec["project"] == p.name
    assert rec["tier"] == "standard" and 299 <= rec["waited_s"] < 400 and rec["started"] >= rec["since"]
    log = (Path(p.db.path).parent / blockledger.LOG).read_text().splitlines()
    assert any(json.loads(x)["rule"] == glmwait.RULE and json.loads(x)["task"] == int(k) for x in log)


def test_a_busy_wait_rechecks_its_bound_each_pass_with_the_real_slot_wait(env, monkeypatch):
    # cells: wait-busy
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "busy")
    monkeypatch.setattr(d, "_route_wait", type(d)._route_wait.__get__(d))
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == [] and glmwait.waits(p.db) == {}
    (tid,) = d._route_waits
    d._route_waits[tid] -= 100   # the routed slot wait (route.wait_s) is over: the GLM wait takes over
    assert _gw_dispatch(p, d, monkeypatch)[0] == []
    waits = glmwait.waits(p.db)
    (k,) = waits
    assert waits[k]["reason"] == "busy_wait_expired"
    waits[k]["since"] -= 31 * 60
    p.db.set_kv(glmwait.KV, waits)
    running, started = _gw_dispatch(p, d, monkeypatch)
    assert running == ["sum the logs"] and started["sum the logs"] == "claude", "the bound is checked on the next pass"
    (rec,) = _gw_record(p)
    assert rec["outcome"] == "sonnet" and rec["end"] == "busy_wait_expired"


def test_status_hides_a_kept_wait_whose_window_has_passed(env, monkeypatch):
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})
    assert len(glmwait.shown(p.db)) == 1
    assert glmwait.shown(p.db, time.time() + 31 * 60) == []


def _gw_routed(fallback, until=None):
    from ttp import glmwork, modelquota
    r = {glmwork.KEY: "glm", "fallback": fallback, "tier": "standard"}
    if until:
        r[modelquota.KEY] = {"until": until}
    return r


def test_a_task_held_fallen_back_and_held_again_waits_30_minutes_in_total(env, monkeypatch):
    # cells: wait-total-bound
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    task, now, cfg = {"id": 7}, 1_000_000.0, d.cfg
    kept = glmwait.gate(p.db, cfg, p.name, task, _gw_routed("quota", now + 20 * 60), now, False, True)
    assert kept and kept["max_min"] == 30
    # GLM's window opened 20 minutes in and the run started there: it took a 429 whose reset is later.
    now += 20 * 60
    assert glmwait.gate(p.db, cfg, p.name, task, _gw_routed("none"), now, False, True) is None
    now += 60
    assert glmwait.gate(p.db, cfg, p.name, task, _gw_routed("quota", now + 15 * 60), now, False, True) is None, \
        "15 minutes more would make 35 minutes in total"
    assert glmwait.waits(p.db, now) == {}
    left = glmwait.gate(p.db, cfg, p.name, task, _gw_routed("quota", now + 9 * 60), now, False, True)
    assert left and left["max_min"] <= 10, "only the minutes left of the 30 are shown"
    # the bound survives a daemon restart: the total is in the project database
    from ttp import daemon as dmod
    dmod.Daemon(p.base)
    later = now + 9 * 60
    assert glmwait.gate(p.db, cfg, p.name, task, _gw_routed("quota", later + 5 * 60), later, False, True) is None
    rec = _gw_record(p)
    assert [r["outcome"] for r in rec] == ["glm", "sonnet"] and rec[-1]["total_s"] >= 29 * 60


def test_a_busy_wait_after_earlier_wait_minutes_waits_what_is_left_of_the_bound(env, monkeypatch):
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "busy")
    task, now = {"id": 8}, 1_000_000.0
    p.db.set_kv(glmwait.KV_TOTAL, {"8": {"s": 20 * 60, "ts": now}})
    kept = glmwait.gate(p.db, d.cfg, p.name, task, _gw_routed("busy_wait_expired"), now, False, True)
    assert kept and kept["max_min"] == 10 and kept["until"] == now + 10 * 60


def test_a_paced_wait_ends_no_earlier_than_the_reset_the_quota_reports(env, monkeypatch):
    from ttp import glmquota, glmwait, glmwork
    p = make(env)
    hour = (time.time() // glmquota.HOUR_S + 1) * glmquota.HOUR_S
    now = hour - 600
    routed = {"fallback": "paced", glmwork.KEY: "glm"}
    reset = {"at": hour + 60}
    monkeypatch.setattr(glmquota, "view", lambda cfg, now=None: {"exhausted": False, "reset": reset["at"]})
    a, b = p.db.add_task("paced"), p.db.add_task("paced, reset past the bound")
    w = glmwait.gate(p.db, {}, "proj", p.db.task(a), routed, now, False, True)
    assert w and w["until"] == hour + 60, "a reset a minute past the hour: the wait ends at the reset"
    reset["at"] = now + 1900   # past the 30 min bound: it falls back now
    assert glmwait.gate(p.db, {}, "proj", p.db.task(b), routed, now, False, True) is None


def test_a_wait_whose_total_reaches_the_bound_ends_and_the_task_falls_back_at_once(env, monkeypatch):
    # cells: wait-total-bounded
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == []   # it waits
    (k,) = glmwait.waits(p.db)
    tid = int(k)
    waits = glmwait.waits(p.db)
    waits[k]["since"] -= 5 * 60          # its kept wait is 5 minutes old
    waits[k]["until"] -= 5 * 60
    p.db.set_kv(glmwait.KV, waits)
    p.db.set_kv(glmwait.KV_TOTAL, {k: {"s": 26 * 60, "ts": time.time()}})   # earlier waits: 26 min
    # the task is ready but undispatched this pass (a full slot, a step budget cut): the pass still
    # checks the per-task total, and 26 + 5 minutes is the bound
    glmwait.end_unheld(p.db, d.cfg, p.name, time.time(), {tid})
    assert glmwait.waits(p.db) == {}, "the total of its waits reached the bound"
    (rec,) = _gw_record(p)
    assert rec["end"] == "quota" and rec["outcome"] == "sonnet" and rec["waited_s"] >= 4 * 60
    assert glmwait.totals(p.db)[k]["s"] >= 30 * 60
    # so it falls back at once: its next dispatch starts on the core model, not on another wait
    running, started = _gw_dispatch(p, d, monkeypatch)
    assert running == ["sum the logs"] and started["sum the logs"] == "claude"


def test_a_wait_of_a_task_another_gate_holds_ends_at_the_next_pass(env, monkeypatch):
    # cells: stale-entry-ended
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == []   # it waits
    (k,) = glmwait.waits(p.db)
    tid = int(k)
    # its run fails and lands on a retry timer: another gate holds it, so the wait is not its hold
    p.db.update_task(tid, not_before=time.time() + 3600)
    d.dispatch()
    assert glmwait.waits(p.db) == {}, "the entry ends at the next start-loop pass"
    (rec,) = _gw_record(p)
    assert rec["end"] == "other hold" and rec["outcome"] == "held"
    assert rec["waited_s"] < 120, "the record holds no time under the other gate"


def test_time_under_another_gate_never_counts_in_the_bound_or_the_record(env, monkeypatch):
    # cells: other-hold-not-counted
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == []   # it waits
    (k,) = glmwait.waits(p.db)
    tid = int(k)
    # the entry began 20 minutes ago; its window was due 10 minutes in, then a retry gate took the
    # task: only the wait's own 10 minutes are GLM wait, not the 10 minutes under that gate
    now = time.time()
    waits = glmwait.waits(p.db, now)
    waits[k].update(since=now - 20 * 60, until=now - 10 * 60)
    p.db.set_kv(glmwait.KV, waits)
    p.db.update_task(tid, not_before=time.time() + 3600)
    glmwait.end_unheld(p.db, d.cfg, p.name, now, set())
    assert glmwait.waits(p.db, now) == {}
    (rec,) = _gw_record(p)
    assert 570 <= rec["waited_s"] <= 630 and rec["end"] == "other hold"
    assert abs(glmwait.totals(p.db)[k]["s"] - rec["waited_s"]) < 1
    # the bound keeps only what it waited: 20 minutes of it are still left for its later waits
    left = glmwait.gate(p.db, d.cfg, p.name, p.db.task(tid), _gw_routed("quota", time.time() + 9 * 60),
                        time.time(), False, True)
    assert left and left["max_min"] <= 20, "the time under the other gate is not spent"


def test_a_wait_older_than_the_bound_ends_with_only_its_window_while_a_slot_holds_its_ready_task(env, monkeypatch):
    # cells: stale-entry-ended, other-hold-not-counted
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    assert _gw_dispatch(p, d, monkeypatch, {"title": "sum the logs"})[0] == []   # it waits
    (k,) = glmwait.waits(p.db)
    now = time.time()
    waits = glmwait.waits(p.db, now)
    waits[k].update(since=now - 40 * 60, until=now - 35 * 60)   # a 5 minute window, opened 35 minutes ago
    p.db.set_kv(glmwait.KV, waits)
    glmwait.end_unheld(p.db, d.cfg, p.name, now, {int(k)})   # still queued and ready: no slot took it
    assert glmwait.waits(p.db, now) == {}, "a wait older than the bound is no longer the task's own hold"
    (rec,) = _gw_record(p)
    assert rec["end"] == "other hold" and rec["outcome"] == "held" and rec["waited_s"] == 300
    assert glmwait.totals(p.db, now)[k]["s"] == 300, "35 minutes without a slot are not GLM wait"


def test_a_wait_end_whose_record_fails_is_not_counted_again_at_the_next_pass(env, monkeypatch):
    # cells: stale-entry-ended
    from ttp import blockledger, glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    cfg, now = d.cfg, 1_000_000.0
    t = p.db.task(p.db.add_task("sum the logs"))
    assert glmwait.gate(p.db, cfg, p.name, t, _gw_routed("quota", now + 5 * 60), now, False, True)
    now += 10 * 60   # another gate holds it: it is not ready

    def full(*a, **k):
        raise OSError("disk full")
    with monkeypatch.context() as m:
        m.setattr(blockledger, "append", full)
        with pytest.raises(OSError):
            glmwait.end_unheld(p.db, cfg, p.name, now, set())
    glmwait.end_unheld(p.db, cfg, p.name, now + 60, set())   # the next pass
    assert glmwait.waits(p.db, now) == {}
    assert glmwait.totals(p.db, now)[str(t["id"])]["s"] == 300, "a wait whose record failed is not counted twice"
    assert len(_gw_record(p)) == 1


def test_a_start_past_a_wait_window_counts_only_the_window_when_it_ends_or_waits_again(env, monkeypatch):
    # cells: other-hold-not-counted
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    cfg, now = d.cfg, 1_000_000.0
    a, b = (p.db.task(p.db.add_task(title)) for title in ("sum the logs", "count the runs"))
    for t in (a, b):   # each keeps a 5 minute window
        assert glmwait.gate(p.db, cfg, p.name, t, _gw_routed("quota", now + 5 * 60), now, False, True)
    now += 25 * 60   # a full slot held both, still ready, for 20 minutes past their window
    glmwait.end_unheld(p.db, cfg, p.name, now, {a["id"], b["id"]})
    assert len(glmwait.waits(p.db, now)) == 2
    # a reaches its start and GLM has room: its record holds its 5 minute window, not the slot's 20
    assert glmwait.gate(p.db, cfg, p.name, a, _gw_routed("none"), now, False, True) is None
    (rec,) = _gw_record(p)
    assert rec["waited_s"] == 300 and rec["total_s"] == 300 and rec["outcome"] == "glm"
    # b's bucket is still empty: it waits again with 25 of the bound's 30 minutes left, not 5
    assert glmwait.gate(p.db, cfg, p.name, b, _gw_routed("quota", now + 20 * 60), now, False, True)
    now += 20 * 60
    assert glmwait.gate(p.db, cfg, p.name, b, _gw_routed("none"), now, False, True) is None
    assert _gw_record(p)[-1]["waited_s"] == 25 * 60 and glmwait.totals(p.db, now)[str(b["id"])]["s"] == 25 * 60


def test_a_start_that_does_not_wait_carries_the_cause_it_fell_back_for(env, monkeypatch):
    # cells: cause-labels
    from ttp import glmwait
    p, d = _gw_setup(env, monkeypatch, "quota")
    cfg, now = d.cfg, 1_000_000.0

    def cause(tid, routed, exempt=False, enabled=True):
        glmwait.gate(p.db, cfg, p.name, {"id": tid}, routed, now, exempt, enabled)
        return routed.get("capacity_cause")

    assert cause(1, _gw_routed("quota", now + 600), exempt="wait_skipped_urgent") == "wait_skipped_urgent"
    assert cause(2, _gw_routed("quota", now + 600), exempt=True) == "wait_skipped_exempt"
    assert cause(3, _gw_routed("quota", now + 600), enabled=False) == "wait_off"
    assert cause(4, _gw_routed("quota", now + 45 * 60)) == "window_beyond_bound"
    assert cause(5, _gw_routed("none")) is None, "a start on GLM carries no cause"
    assert glmwait.gate(p.db, cfg, p.name, {"id": 6}, _gw_routed("quota", now + 600), now, False, True)
    later = now + 31 * 60
    routed = _gw_routed("quota", later + 45 * 60)
    glmwait.gate(p.db, cfg, p.name, {"id": 6}, routed, later, False, True)
    assert routed["capacity_cause"] == "start_wait_expired", "it waited before: the wait ended, not never offered"
    slot = _gw_routed("busy_wait_expired")
    slot["waited_s"] = 60.0
    glmwait.gate(p.db, cfg, p.name, {"id": 7}, slot, now, False, False)
    assert slot["capacity_cause"] == "start_wait_expired", "the route's own slot wait expired"
    p.db.set_kv(glmwait.KV_TOTAL, {"8": {"s": 60.0, "ts": now}})   # an earlier short wait left most of the bound
    assert cause(8, _gw_routed("quota", now + 45 * 60)) == "window_beyond_bound"
    p.db.set_kv(glmwait.KV_TOTAL, {"9": {"s": glmwait.max_s(cfg), "ts": now}})
    assert cause(9, _gw_routed("quota", now + 600)) == "start_wait_expired", "its waits used up the bound"
    assert cause(10, _gw_routed("quota", 0)) == "other", "no window to be beyond the bound"
    assert cause(11, _gw_routed("quota", now - 60)) == "other", "its window already ended"
    p.db.set_kv(glmwait.KV_TOTAL, {"12": {"s": 16 * 60, "ts": now}})   # most of the bound spent
    assert cause(12, _gw_routed("quota", now + 20 * 60)) == "window_beyond_bound", "past the wait left, within the full bound"


def test_a_skipped_wait_records_whether_glm_had_room_for_each_fallback(env, monkeypatch):
    """cells: skip-room-quota, skip-room-paced, skip-room-busy"""
    from ttp import glmquota, glmshare, glmwait
    p = make(env)
    now = 1_000_000.0

    def start(fallback, until=None, view=None, exempt="wait_skipped_urgent"):
        monkeypatch.setattr(glmquota, "view", lambda cfg, now=None: view or {})
        routed = _gw_routed(fallback, until)
        assert glmwait.gate(p.db, {}, "proj", {"id": 1}, routed, now, exempt, True) is None
        assert routed["capacity_cause"] == exempt
        return routed, glmshare.room_at_start({"started": now}, routed)

    r, room = start("quota", now + 1800)           # the bucket refills in 30 minutes: the skip was needed
    assert r["window_s"] == 1800.0 and room is False
    r, room = start("quota", now - 5)              # it had refilled: the skip was not needed
    assert r["window_s"] == 0.0 and room is True
    r, room = start("paced", view={"exhausted": True, "short": True, "reset": now + 900})
    assert r["window_s"] == 900.0 and room is False
    r, room = start("paced", view={"exhausted": False, "short": False, "reset": now + 900}, exempt="wait_skipped_exempt")
    assert r["window_s"] == 0.0 and room is True
    r, room = start("paced")                        # the quota cannot be read: cannot tell
    assert "window_s" not in r and room is None
    r, room = start("busy_wait_expired")            # full slots say nothing of GLM's quota
    assert "window_s" not in r and room is None
