# Live model demotion (modeldemote.py: chat model vs the next eligible model per class) tests of
# tests/test_tt_project_runtime.py, which runs this file in its namespace (see _include_cases there).
from __future__ import annotations

_DM_USER = {"TTP_RUN_ID": "", "TTP_RUN_DIR": "", "TTP_NOTE_RUN_DIR": "", "TTP_TASK_ID": "", "TTP_TASK": ""}


def _dm_task(p, model, bad=False, tier="light", wall=60, fallback="none", at=None, spec="Rename helpers."):
    """One ended task whose first worker run ran on the chat provider with `model`."""
    from ttp import route
    at = time.time() - 3600 if at is None else at
    tid = p.db.add_task(f"{model} task", spec, kind="code", tier=tier, priority=3)
    p.db.update_task(tid, status="failed" if bad else "done")
    note = {route.KEY: {"tier": tier, "to": "chat", "model": model, "fallback": fallback, "wall_s": wall}}
    p.db.x("INSERT INTO runs(task,role,provider,model,status,started,note) VALUES(?,'worker','chat',?,'ok',?,?)",
           (tid, model, at, json.dumps(note)))
    return tid


def _dm_fill(p, model, bad, n, **kw):
    for i in range(n):
        _dm_task(p, model, bad=i < bad, **kw)


def _dm_project(env, monkeypatch, ranking=("m-a", "m-b")):
    from ttp import project
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "bench-home")   # no host bench record leaks in
    p = make(env)
    _route_config(p, model_ranking=list(ranking))
    return p


def test_model_demote_needs_min_samples_and_the_margin(env, monkeypatch):
    from ttp import modeldemote
    p = _dm_project(env, monkeypatch)
    _dm_fill(p, "m-a", 5, 7)   # 7 samples: under min_samples 8
    _dm_fill(p, "m-b", 0, 8)
    assert modeldemote.check(p, p.config()) == [], "too few samples: no action"
    _dm_fill(p, "m-a", 0, 1)   # 5/8 bad against 0/8, but within a 70-point margin
    p.set_config("providers.chat.demote", {"margin_pts": 70})
    assert modeldemote.check(p, p.config()) == []
    assert not modeldemote.record(p.db, "m-a", "light")


def test_model_demote_past_the_margin_demotes_alerts_once_and_routes_the_next_model(env, monkeypatch):
    from ttp import modeldemote, modelrank, route
    from ttp.daemon import Daemon
    p = _dm_project(env, monkeypatch)
    _dm_fill(p, "m-a", 4, 8)    # 50% bad
    neutral = _dm_task(p, "m-a", fallback="timeout")   # inconclusive: neither another sample nor another failure
    _dm_fill(p, "m-b", 1, 8)    # 12.5% bad: 37.5 points better
    _dm_fill(p, "m-a", 0, 8, tier="standard")   # another class stays open
    _dm_fill(p, "m-b", 0, 8, tier="standard")
    got = modeldemote.samples(p, p.config(), 0, time.time() + 10000)
    assert got[neutral]["neutral"]
    assert len([s for s in got.values() if s["cls"] == "light" and not s["neutral"]]) == 16
    d = Daemon(p.base)
    alerts = []
    monkeypatch.setattr(d, "alert", lambda key, text, **k: alerts.append((key, text, k.get("severity"))))
    d.trip_model_routing()
    assert [(k, s) for k, _, s in alerts] == [("model-demote:m-a|light", "low")]
    assert "4/8 against m-b's 1/8" in alerts[0][1]
    rec = modeldemote.record(p.db, "m-a", "light")
    assert rec["state"] == "demoted" and rec["by"]["by"] == "harness" and rec["peer"] == "m-b"
    now = time.time()
    route.write_served(p.state, "chat", True, "HTTP 200", ["m-a", "m-b"], now)
    cfg = p.config()
    assert modelrank.pick(p.db, cfg, p.state, "m-a", now, "light") == ("m-b", "demoted for light")
    assert modelrank.pick(p.db, cfg, p.state, "m-a", now, "standard") is None, "up for its other class"
    assert modelrank.better(p.db, cfg, p.state, "m-b", now, True, "light") != "m-a"
    lines = modeldemote.digest_lines(p.db, now - 7200, now)
    assert len(lines) == 1 and lines[0].startswith("- demote m-a (light, by harness)")
    assert modeldemote.digest_lines(p.db, now + 1, now + 2) == [], "once: only since the last coordinator turn"
    d._model_trip_checked = 0.0
    d.trip_model_routing()   # already demoted: no second alert
    assert len(alerts) == 1


def test_model_demote_excludes_inconclusive_runs_and_keeps_a_substantive_review_failure(env, monkeypatch):
    from ttp import modeldemote
    p = _dm_project(env, monkeypatch)

    def handoff(tid, summary, fault="", run_status="ok", upstream=None, stopped=None):
        rid = p.db.one("SELECT id FROM runs WHERE task=?", (tid,))["id"]
        p.db.x("UPDATE runs SET status=? WHERE id=?", (run_status, rid))
        run_dir = p.runs / str(rid)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(json.dumps({"status": "failed", "summary": summary}))
        bridge = {"last_fault": fault, **({"upstream": {"status": upstream}} if upstream else {})}
        (run_dir / "exit.json").write_text(json.dumps({"bridge": bridge, "stopped": stopped}))

    def bounce(tid, reason):
        rid = p.db.one("SELECT id FROM runs WHERE task=?", (tid,))["id"]
        run_dir = p.runs / str(rid)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(json.dumps({"status": "needs_opus", "needs_opus": reason}))

    def add_review(fallback="none"):
        tid = _dm_task(p, "m-a", fallback=fallback)
        rv = p.db.add_task(f"Review #{tid}", "s", kind="review", origin="daemon", labels=[f"auto_review:{tid}"])
        p.db.x("INSERT INTO review_stats(task,ts,outcome) VALUES(?,?,?)", (rv, time.time(), "changes_needed"))
        return tid

    neutral = [_dm_task(p, "m-a", fallback=f) for f in ("timeout", "quota", "rate_limit", "error")]
    bridge = _dm_task(p, "m-a", bad=True)
    handoff(bridge, "bridge failed", "error")
    refused = _dm_task(p, "m-a", bad=True)
    handoff(refused, "no answer", upstream=529)
    capped = _dm_task(p, "m-a", bad=True)
    handoff(capped, "out of time", stopped="timeout")
    model_bounce = _dm_task(p, "m-a", fallback="needs_opus")
    routing_bounce = _dm_task(p, "m-a", fallback="needs_opus", spec="Fix the parser. Post the result to the Slack channel.")
    bounce(routing_bounce, "must send a Slack message")
    chat_bounce = _dm_task(p, "m-a", fallback="needs_opus")
    p.db.update_task(chat_bounce, reply_chat="c1")
    bounce(chat_bounce, "needs a person")
    comment_bounce = _dm_task(p, "m-a", fallback="needs_opus")
    bounce(comment_bounce, "the comment parser needs a redesign; post-processing is broken")
    advisor_bounce = _dm_task(p, "m-a", fallback="needs_opus")
    bounce(advisor_bounce, "both advisor calls timed out")
    substantive = _dm_task(p, "m-a", bad=True)
    handoff(substantive, "the change is wrong", run_status="failed")
    no_handoff = _dm_task(p, "m-a", fallback="no_handoff")
    reviewed = add_review()
    transport_then_review = add_review("error")
    got = modeldemote.samples(p, p.config(), 0, time.time() + 1)
    for tid in neutral:
        assert got[tid]["neutral"] and not got[tid]["bad"], (tid, got[tid])
    assert got[bridge]["neutral"], "a bridge connection failure is not a model outcome"
    assert got[refused]["neutral"], "an in-flight 529 is not a model outcome"
    assert got[capped]["neutral"], "a wall-cap kill after the hand-off is not a model outcome"
    assert got[model_bounce]["bad"] and not got[model_bounce]["neutral"]
    for tid in (routing_bounce, chat_bounce):   # the task talks to a person: routing sent it to the wrong model
        assert got[tid]["neutral"] and not got[tid]["bad"], (tid, got[tid])
    assert got[comment_bounce]["bad"] and not got[comment_bounce]["neutral"], "the reason's words are no routing"
    assert got[advisor_bounce]["neutral"] and not got[advisor_bounce]["bad"]
    assert got[substantive]["bad"] and not got[substantive]["neutral"]
    assert got[no_handoff]["bad"] and not got[no_handoff]["neutral"]
    assert got[reviewed]["bad"] and not got[reviewed]["neutral"]
    assert got[transport_then_review]["neutral"], "a failed review of work the model never handed off"


def test_model_demote_judges_a_task_by_its_models_own_last_run(env, monkeypatch):
    from ttp import modeldemote
    p = _dm_project(env, monkeypatch)

    def run(tid, status, handoff=None, provider="chat", first=False, model="m-a"):
        if first:
            rid = p.db.one("SELECT id FROM runs WHERE task=?", (tid,))["id"]
            p.db.x("UPDATE runs SET status=? WHERE id=?", (status, rid))
        else:
            rid = p.db.x("INSERT INTO runs(task,role,provider,model,status,started) VALUES(?,'worker',?,?,?,?)",
                         (tid, provider, model, status, time.time() - 1800))
        if handoff:
            (p.runs / str(rid)).mkdir(parents=True, exist_ok=True)
            (p.runs / str(rid) / "result.json").write_text(json.dumps({"status": handoff, "summary": "s"}))

    lost_then_failed = _dm_task(p, "m-a", bad=True)
    run(lost_then_failed, "lost", first=True)
    run(lost_then_failed, "failed", "failed")
    lost_then_done = _dm_task(p, "m-a")
    run(lost_then_done, "lost", first=True)
    run(lost_then_done, "ok", "done")
    waiting_then_lost = _dm_task(p, "m-a", bad=True)
    run(waiting_then_lost, "ok", "waiting", first=True)
    run(waiting_then_lost, "lost")
    lost_then_core = _dm_task(p, "m-a")
    run(lost_then_core, "lost", first=True)
    run(lost_then_core, "ok", "done", provider="claude")
    handed_then_lost = _dm_task(p, "m-a", bad=True)
    run(handed_then_lost, "ok", "waiting", first=True)
    run(handed_then_lost, "lost")
    rv = p.db.add_task(f"Review #{handed_then_lost}", "s", kind="review", origin="daemon",
                       labels=[f"auto_review:{handed_then_lost}"])
    p.db.x("INSERT INTO review_stats(task,ts,outcome) VALUES(?,?,?)", (rv, time.time(), "changes_needed"))
    lost_then_other = _dm_task(p, "m-a", bad=True)
    run(lost_then_other, "lost", first=True)
    run(lost_then_other, "failed", "failed", model="m-b")
    got = modeldemote.samples(p, p.config(), 0, time.time() + 1)
    assert got[handed_then_lost]["bad"] and not got[handed_then_lost]["neutral"], "its own work failed review"
    assert got[lost_then_other]["neutral"], "another model's hand-off is not this model's outcome"
    assert got[lost_then_failed]["bad"] and not got[lost_then_failed]["neutral"], "a later failed hand-off counts"
    assert not got[lost_then_done]["bad"] and not got[lost_then_done]["neutral"], "a later done counts"
    for tid in (waiting_then_lost, lost_then_core):   # the model's last run ended outside it
        assert got[tid]["neutral"] and not got[tid]["bad"], (tid, got[tid])


def test_model_demote_terminal_process_and_handoff_states(env, monkeypatch):
    from ttp import glmwork, modeldemote
    from ttp.hook import HANDOFF_STATES
    p = _dm_project(env, monkeypatch)
    infra = []
    for status in glmwork.INFRA_ENDS:
        tid = _dm_task(p, "m-a")
        rid = p.db.one("SELECT id FROM runs WHERE task=?", (tid,))["id"]
        p.db.x("UPDATE runs SET status=? WHERE id=?", (status, rid))
        infra.append(tid)
    handoffs = {}
    for status in HANDOFF_STATES:
        tid = _dm_task(p, "m-a", bad=status == "failed")
        rid = p.db.one("SELECT id FROM runs WHERE task=?", (tid,))["id"]
        p.db.x("UPDATE runs SET status='failed' WHERE id=?", (rid,))
        run_dir = p.runs / str(rid)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(json.dumps({"status": status, "summary": "the change is wrong"}))
        handoffs[status] = tid
    got = modeldemote.samples(p, p.config(), 0, time.time() + 1)
    for tid in infra:
        assert got[tid]["neutral"] and not got[tid]["bad"], (tid, got[tid])
    for status, tid in handoffs.items():
        assert not got[tid]["neutral"], (status, got[tid])
        assert got[tid]["bad"] == (status == "failed"), (status, got[tid])


def test_model_demote_ends_only_at_a_newer_passing_bench(env, monkeypatch):
    from ttp import modelbench, modeldemote
    p = _dm_project(env, monkeypatch)
    _dm_fill(p, "m-a", 4, 8)
    _dm_fill(p, "m-b", 0, 8)
    now = time.time()
    assert [a["action"] for a in modeldemote.check(p, p.config(), now)] == ["demote"]
    assert modeldemote.demoted(p.db, "m-a", "light", now + 60)
    path = modelbench.home() / modelbench.MODELS
    modelbench._write(path, {"m-a": {"at": now - 60, "score": 1.0, "weak": False}})   # older bench: no change
    assert modeldemote.demoted(p.db, "m-a", "light", now + 60)
    modelbench._write(path, {"m-a": {"at": now + 30, "score": 1.0, "weak": False}})
    assert not modeldemote.demoted(p.db, "m-a", "light", now + 60), "a newer passing bench ends it"
    assert modeldemote.check(p, p.config(), now + 60) == [], "the old samples do not demote it again"


def test_model_demote_a_slow_model_in_a_fast_class(env, monkeypatch):
    from ttp import modeldemote
    p = _dm_project(env, monkeypatch)
    _dm_fill(p, "m-a", 0, 8, tier="babysit", wall=50)
    _dm_fill(p, "m-b", 0, 8, tier="babysit", wall=20)
    _dm_fill(p, "m-a", 0, 8, wall=50)   # light is no fast class: speed alone does not demote
    _dm_fill(p, "m-b", 0, 8, wall=20)
    got = modeldemote.check(p, p.config())
    assert [(a["model"], a["class"]) for a in got] == [("m-a", "babysit")]
    assert "median 50s against m-b's 20s" in got[0]["why"]


def test_model_park_on_its_own_faults_and_a_bench_under_the_floor(env, monkeypatch):
    from ttp import modelbench, modeldemote, modelrank
    p = _dm_project(env, monkeypatch, ranking=("m-a", "m-b", "m-c"))
    for i in range(8):
        _dm_task(p, "m-a", fallback="malformed" if i < 2 else "none")   # 2/8 = 25% > 20%
    _dm_fill(p, "m-b", 0, 8)
    now = time.time()
    modelbench._write(modelbench.home() / modelbench.MODELS, {"m-b": {"at": now - 600, "score": 1.0},
                                                                "m-c": {"at": now - 600, "score": 0.4}})
    got = modeldemote.check(p, p.config(), now)
    assert {(a["model"], a["action"]) for a in got} == {("m-a", "park"), ("m-c", "park")}
    assert modelrank.parked(p.db, "m-a", now) and modelrank.parked(p.db, "m-c", now)
    assert modeldemote.check(p, p.config(), now + 60) == [], "parked once"


def test_ttp_model_records_the_setter_and_the_user_word_stands(env, monkeypatch):
    from ttp import configwho, modeldemote, modelrank
    p = _dm_project(env, monkeypatch)
    r = _ttp_run(p, "model", "demote", "m-a", "--class", "light", "--why", "slow today", env=_DM_USER)
    assert r.returncode == 0, r.stderr
    rec = modeldemote.record(p.db, "m-a", "light")
    assert rec["state"] == "demoted" and configwho.role(rec["by"]) == "user" and rec["why"] == "slow today"
    coord = {**_DM_USER, "TTP_RUN_ID": "77"}
    r = _ttp_run(p, "model", "promote", "m-a", "--class", "light", env=coord)
    assert r.returncode != 0 and "only the user changes that" in r.stderr
    assert modeldemote.record(p.db, "m-a", "light")["state"] == "demoted"
    assert _ttp_run(p, "model", "promote", "m-a", "--class", "light", env=_DM_USER).returncode == 0
    _dm_fill(p, "m-a", 4, 8, at=time.time())
    _dm_fill(p, "m-b", 0, 8, at=time.time())
    assert modeldemote.check(p, p.config(), time.time() + 1) == [], "the user's promote holds the detector off"
    r = _ttp_run(p, "model", "park", "m-b", env=coord)
    assert r.returncode == 0, r.stderr
    assert configwho.role(p.db.kv(modelrank.PARKED + "m-b")["by"]) == "coordinator"
    assert _ttp_run(p, "model", "park", "m-b", "--class", "light", env=_DM_USER).returncode == 2
    assert _ttp_run(p, "model", "unpark", "m-b", env=_DM_USER).returncode == 0
    assert not p.db.kv(modelrank.PARKED + "m-b")
    assert "only the user" in _ttp_run(p, "model", "park", "m-b", env=coord).stderr
    out = _ttp_run(p, "model", env=_DM_USER).stdout
    assert "m-a|light: promoted by user" in out


def test_a_coordinator_rearm_resets_samples_without_pinning_the_detector(env, monkeypatch):
    from ttp import configwho, modeldemote
    p = _dm_project(env, monkeypatch)
    coordinator = configwho.by("coordinator", via="test")
    harness = configwho.by("harness", via="modeldemote")
    now = time.time()
    _dm_fill(p, "m-a", 8, 8)   # evidence before the re-arm no longer counts
    _dm_fill(p, "m-b", 0, 8)
    assert modeldemote.set_state(p.db, "m-a", "light", "promote", coordinator, now) == ""
    at = now + 60
    _dm_fill(p, "m-a", 4, 7, at=at)
    _dm_fill(p, "m-b", 0, 8, at=at)
    assert modeldemote.check(p, p.config(), at + 60) == [], "seven new samples: under the minimum"
    neutral = _dm_task(p, "m-a", at=at)
    run_id = p.db.one("SELECT id FROM runs WHERE task=?", (neutral,))["id"]
    assert modeldemote.set_neutral(p.db, run_id, coordinator, at, "outside the model") == ""
    assert modeldemote.check(p, p.config(), at + 60) == [], "a neutral run stays out of the sample count"
    _dm_task(p, "m-a", bad=True, at=at)
    got = modeldemote.check(p, p.config(), at + 60)
    assert [(a["model"], a["class"], a["action"]) for a in got] == [("m-a", "light", "demote")]
    rec = modeldemote.record(p.db, "m-a", "light")
    assert rec["state"] == "demoted" and configwho.role(rec["by"]) == "harness"

    assert modeldemote.set_state(p.db, "m-c", modeldemote.ANY, "unpark", coordinator, now) == ""
    assert modeldemote.set_state(p.db, "m-c", modeldemote.ANY, "park", harness, at) == "", \
        "a coordinator unpark resets the evidence but does not pin automatic parking"
    for action in ("demote", "park"):
        model = f"m-{action}"
        assert modeldemote.set_state(p.db, model, modeldemote.ANY, action, coordinator, now) == ""
        logged = p.db.kv(modeldemote.LOG_KEY)
        assert "only the coordinator" in modeldemote.set_state(
            p.db, model, modeldemote.ANY, action, harness, at)
        assert p.db.kv(modeldemote.LOG_KEY) == logged, "a refused harness action writes no automatic action"


def test_a_neutral_mark_makes_a_run_ours_and_only_the_coordinator_or_user_sets_it(env, monkeypatch):
    from ttp import configwho, modeldemote
    p = _dm_project(env, monkeypatch)

    def handoff(tid, status, **extra):
        rid = p.db.one("SELECT id FROM runs WHERE task=?", (tid,))["id"]
        run_dir = p.runs / str(rid)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(json.dumps({"status": status, "summary": "s", **extra}))
        return rid

    cut = _dm_task(p, "m-a", bad=True)   # a failed hand-off after a bridge we cut: its records show no cause
    cut_run = handoff(cut, "failed")
    refused = _dm_task(p, "m-a", fallback="needs_opus")   # a bounce after a guard refused an allowed step
    refused_run = handoff(refused, "needs_opus", needs_opus="the guard refused a command")
    own = _dm_task(p, "m-a", bad=True)   # the model's own failed hand-off stays bad
    handoff(own, "failed")
    helped = _ttp_run(p, "model", "neutral", "--help")
    assert helped.returncode == 0 and "last chat run decides" in helped.stdout
    before = modeldemote.samples(p, p.config(), 0, time.time() + 1)
    assert before[cut]["bad"] and before[refused]["bad"] and before[own]["bad"]
    coord = {**_DM_USER, "TTP_RUN_ID": "77"}
    worker = {**coord, "TTP_TASK_ID": "5"}
    r = _ttp_run(p, "model", "neutral", str(cut_run), "--why", "its bridge was cut at the wall cap", env=coord)
    assert r.returncode == 0, r.stderr
    assert _ttp_run(p, "model", "neutral", str(refused_run), "--why", "the guard refused an allowed step",
                    env=_DM_USER).returncode == 0
    assert "only the coordinator or the user" in _ttp_run(p, "model", "neutral", str(own), "--why", "x", env=worker).stderr
    assert "--why" in _ttp_run(p, "model", "neutral", str(own), env=coord).stderr
    assert _ttp_run(p, "model", "neutral", "m-a", "--why", "x", env=coord).returncode != 0
    assert "has no run 999999" in _ttp_run(p, "model", "neutral", "999999", "--why", "x", env=coord).stderr
    assert not p.db.kv(f"{modeldemote.NEUTRAL_RUN}999999")
    after = modeldemote.samples(p, p.config(), 0, time.time() + 1)
    for tid in (cut, refused):
        assert after[tid]["neutral"] and not after[tid]["bad"], (tid, after[tid])
    assert after[own]["bad"] and not after[own]["neutral"]
    rec = p.db.kv(f"{modeldemote.NEUTRAL_RUN}{cut_run}")
    assert configwho.role(rec["by"]) == "coordinator" and rec["why"] == "its bridge was cut at the wall cap"
    out = _ttp_run(p, "model", env=_DM_USER).stdout
    assert f"run {cut_run}: neutral by coordinator (its bridge was cut at the wall cap)" in out
    assert f"run {refused_run}: neutral by user" in out


def test_a_parked_model_is_out_of_the_daily_bench_canary(env, monkeypatch):
    from ttp import configwho, modelbench, modeldemote, modelrank
    p = _dm_project(env, monkeypatch)
    now = time.time()
    assert modelbench.arms(["m-a", "m-b"], ["m-a", "m-b"], modelrank.parked_models(p.db), now) == \
        {"m-a": "daily", "m-b": "daily"}
    assert modeldemote.set_state(p.db, "m-a", modeldemote.ANY, "park", configwho.by("user", via="cli"), now) == ""
    assert modelbench.arms(["m-a", "m-b"], ["m-a", "m-b"], modelrank.parked_models(p.db), now + 60) == \
        {"m-b": "daily"}, "parked: weekly recheck only"
    assert modelbench.arms(["m-a", "m-b"], ["m-a", "m-b"], modelrank.parked_models(p.db), now + 8 * 86400) == \
        {"m-b": "daily", "m-a": "weekly"}
