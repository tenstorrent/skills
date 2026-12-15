# Release-ring tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects
# these tests under its name. Add new release-ring tests here, not there.
from __future__ import annotations


def _roll(capsys, *argv):
    from ttp import cli
    capsys.readouterr()
    with pytest.raises(SystemExit) as e:
        cli.main(["rollout", *argv])
    out = capsys.readouterr().out
    return e.value.code, out


def test_a_flag_is_off_until_its_ring_is_reached_and_a_projects_own_setting_wins(env, capsys):
    from ttp import rollout
    for who, ring in (("scratch1", "0"), ("canary", "1")):
        assert _roll(capsys, "ring", who, ring)[0] == 0
    assert _roll(capsys, "ring", "excl", "exclude")[0] == 0
    names = ("scratch1", "canary", "everyone", "excl")
    assert not any(rollout.on("deslop", n) for n in names), "flags are off by default"
    for lv, want in (("0", {"scratch1"}), ("1", {"scratch1", "canary"}), ("2", {"scratch1", "canary", "everyone"})):
        assert _roll(capsys, "set", "deslop", lv)[0] == 0
        assert {n for n in names if rollout.on("deslop", n)} == want, "an excluded project never takes a flag"
    assert _roll(capsys, "set", "deslop", "off")[0] == 0
    own = {"deslop": {"enabled": False}}
    assert rollout.on("deslop", "excl", own) and rollout.on("deslop", "everyone", own), "its own value wins"
    assert not rollout.on("deslop", "everyone", {"deslop": {}})
    assert not rollout.on("no_such_flag", "scratch1")


def test_ring_moves_and_exclusion_are_listed_once_and_undone(env, capsys):
    from ttp import rollout
    for r in ("0", "1", "exclude", "include", "2"):
        assert _roll(capsys, "ring", "alpha", r)[0] == 0
    assert rollout.ring_of("alpha") == 2 and rollout.settings().get("rings", {}) == {}
    _roll(capsys, "ring", "alpha", "1")
    _roll(capsys, "ring", "alpha", "0")
    assert rollout.settings()["rings"] == {"0": ["alpha"]} and rollout.ring_of("alpha") == 0
    code, out = _roll(capsys, "ring", "alpha", "9")
    assert code == 2 and "ring is" in out
    assert _roll(capsys, "ring", "alpha")[0] == 2


def test_promote_walks_off_0_1_2_and_every_change_is_ledgered(env, capsys):
    from ttp import rollout
    for want in (0, 1, 2):
        assert _roll(capsys, "promote", "glm_code", "--reason", "clean")[0] == 0
        assert rollout.level("glm_code") == want
    assert "every ring already" in _roll(capsys, "promote", "glm_code")[1]
    recs = rollout.ledger("glm_code")
    assert [(r["kind"], r["from"], r["to"]) for r in recs] == [("promote", "off", 0), ("promote", 0, 1), ("promote", 1, 2)]
    assert all(r["by"] == "user" and r["ts"] for r in recs) and recs[0]["reason"] == "clean"
    assert _roll(capsys, "set", "glm_code", "2")[1].endswith("already; nothing changed\n")
    assert len(rollout.ledger("glm_code")) == 3, "a no-op writes nothing"
    code, out = _roll(capsys, "set", "glm_code", "7")
    assert code == 2 and "off, 0, 1, 2 or auto" in out
    code, out = _roll(capsys, "promote", "nope")
    assert code == 2 and "unknown flag" in out


def test_rollback_turns_the_flag_off_and_freezes_it_until_armed(env, capsys):
    from ttp import rollout
    assert "frozen" in _roll(capsys, "rollback", "eta_history", "--reason", "failed runs up")[1]
    assert rollout.level("eta_history") == rollout.OFF and rollout.frozen("eta_history")["reason"] == "failed runs up"
    code, out = _roll(capsys, "set", "eta_history", "0")
    assert code == 2 and "frozen" in out and rollout.level("eta_history") == rollout.OFF
    assert _roll(capsys, "promote", "eta_history")[0] == 2
    assert "re-armed" in _roll(capsys, "arm", "eta_history")[1]
    assert rollout.level("eta_history") == rollout.OFF, "a rollback from off arms back at off"
    assert rollout.frozen("eta_history") is None
    assert "not frozen" in _roll(capsys, "arm", "eta_history")[1]
    assert _roll(capsys, "promote", "eta_history")[0] == 0 and rollout.level("eta_history") == 0
    assert [r["kind"] for r in rollout.ledger("eta_history")] == ["rollback", "arm", "promote"]


def test_a_run_may_read_or_roll_back_but_never_widen_the_rollout(env, capsys, monkeypatch):
    from ttp import rollout
    _roll(capsys, "set", "deslop", "1")
    monkeypatch.setenv("TTP_RUN_DIR", "/nonexistent")
    for argv in (("ring", "x", "0"), ("set", "deslop", "2"), ("promote", "deslop")):
        code, out = _roll(capsys, *argv)
        assert code == 2 and "only the user's terminal" in out
    code, out = _roll(capsys, "arm", "deslop")
    assert code == 2 and "unfreezing a flag stays with the user" in out, "a run never unfreezes a flag"
    assert rollout.level("deslop") == 1 and rollout.settings().get("rings") is None
    assert _roll(capsys, "status")[0] == 0
    assert _roll(capsys, "rollback", "deslop", "demo", "--reason", "bad work")[0] == 0
    assert rollout.level("deslop") == 1 and not rollout.frozen("deslop"), "a run never rolls the whole flag back"
    assert set(rollout.rolled_back("deslop")) == {"demo"} and rollout.ledger("deslop")[-1]["by"] == "run"


def test_a_runs_rollback_for_an_outage_or_quota_is_refused_and_the_flag_is_unchanged(env, capsys, monkeypatch):
    """The 03:16 replay: a run (the coordinator's) ran `ttp rollout rollback glm_code projA` while the GLM
    endpoint answered 429 quota_exceeded; it froze glm_code for every project. Now it is refused or one project's."""
    from ttp import rollout
    _roll(capsys, "set", "glm_code", "2")
    monkeypatch.setenv("TTP_RUN_DIR", "/nonexistent")
    monkeypatch.delenv("TTP_PROJECT", raising=False)
    for reason in ("", "GLM endpoint 429 quota_exceeded until 05:00", "endpoint outage", "rate limited",
                   "endpoint unreachable", "TT Cloud token quota ran out",
                   "GLM endpoint failing", "GLM endpoint returned a 503", "GLM keeps timing out"):
        code, out = _roll(capsys, "rollback", "glm_code", "projA", *(("--reason", reason) if reason else ()))
        assert code == 2, reason
        assert "per-run fallback" in out or "quality problem" in out
    assert rollout.level("glm_code") == 2 and not rollout.frozen("glm_code") and not rollout.rolled_back("glm_code")
    assert [r["kind"] for r in rollout.ledger("glm_code")] == ["set"], "nothing was recorded"
    for reason in ("review pass fell", "pass rate down from 75% to 36%", "review pass fell on 500 tasks"):
        assert _roll(capsys, "rollback", "glm_code", "projA", "--reason", reason)[0] == 0, reason
    assert rollout.level("glm_code") == 2 and not rollout.frozen("glm_code")
    assert set(rollout.rolled_back("glm_code")) == {"projA"}
    # A run rolls its own project back under its name, not its TTP_PROJECT base path.
    p = make(env)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    assert _roll(capsys, "rollback", "glm_code", "--reason", "its quality fell")[0] == 0
    assert set(rollout.rolled_back("glm_code")) == {"projA", p.name}
    monkeypatch.delenv("TTP_RUN_DIR")
    assert _roll(capsys, "rollback", "glm_code", "--reason", "quota")[0] == 0, "the user's terminal still may"
    assert rollout.frozen("glm_code")


def test_rollout_state_is_account_wide_and_touches_no_project_file(env, capsys):
    from ttp import project, rollout
    p = make(env)
    before = {f: f.read_bytes() for f in p.base.rglob("*") if f.is_file() and f.suffix in (".json", ".md")}
    _roll(capsys, "ring", "someone", "1")
    _roll(capsys, "set", "eta_history", "1")
    assert {f: f.read_bytes() for f in before} == before
    data = json.loads(project.account_settings_path().read_text())
    assert data["rollout"] == {"flags": {"eta_history": 1}, "rings": {"1": ["someone"]}}
    assert oct(project.account_settings_path().stat().st_mode & 0o777) == "0o600"
    assert (project.HOME_DIR / rollout.LEDGER).exists()
    st = json.loads(_roll(capsys, "status", "--json")[1])
    assert st["flags"]["eta_history"]["level"] == 1 and st["rings"] == {"1": ["someone"]}
    for key in ("flags", "rings", "excluded", "thresholds", "scratch_cap_usd"):
        assert f"rollout.{key}" in project.ACCOUNT_USER_ONLY and key in project.ACCOUNT_KEYS["rollout"]


_RH = 3600.0


def _ro_flag(flag, to, ago_h, kind="set"):
    """The flag set to `to` `ago_h` hours back: its account value and a ledger record with that time."""
    from ttp import project, rollout
    rollout._put("flags", flag, to)
    rec = {"ts": time.time() - ago_h * _RH, "kind": kind, "flag": flag, "from": "off", "to": to, "reason": "t", "by": "user",
           "snapshot": {}}
    project.durable_append(project.HOME_DIR / rollout.LEDGER, json.dumps(rec) + "\n")


def _ro_runs(p, n, failed, ago_h, status_fail="failed"):
    for i in range(n):
        p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(1,'worker',?,?,?)",
               (status_fail if i < failed else "done", time.time() - ago_h * _RH - 5, time.time() - ago_h * _RH))


def _ro_landed(p, took_h, cost, ago_h, tier="standard"):
    tid = p.db.add_task("t", "s", kind="code", tier=tier)
    land = time.time() - ago_h * _RH
    p.db.x("UPDATE tasks SET created=?, spent_usd=? WHERE id=?", (land - took_h * _RH, cost, tid))
    p.db.x("INSERT INTO task_landings(marker, task, sha, target, ts) VALUES(?,?,?,?,?)", (f"m{tid}", tid, "a" * 40, "main", land))


def test_health_signals_fail_only_past_their_threshold_and_sample_minimum(env):
    from ttp import rollout_health as rh
    p = make(env)
    th, now = rh.thresholds({"thresholds": {"min_runs": 20, "min_landings": 3}}), time.time() + 60
    since = now - 24 * _RH
    _ro_runs(p, 40, 4, 100)                # baseline: 10% failed
    _ro_runs(p, 19, 19, 5)                 # too few runs to judge
    assert rh.signals(p.db, since, now, th)["failing"] == [] and not rh.signals(p.db, since, now, th)["enough"]
    _ro_runs(p, 1, 1, 5, "lost")           # 20 runs, all failed
    _ro_runs(p, 30, 30, 5, "auth")         # auth failures are not counted
    v = rh.signals(p.db, since, now, th)
    assert v["runs"] == 20 and any(s.startswith("failed runs 100% against 10%") for s in v["failing"])
    _ro_landed(p, 1, 2.0, 100)
    _ro_landed(p, 1, 2.0, 101)
    for _ in range(2):
        _ro_landed(p, 3, 9.0, 3)
    assert not [s for s in rh.signals(p.db, since, now, th)["failing"] if "landing" in s], "two landings are too few"
    _ro_landed(p, 3, 9.0, 2)
    failing = rh.signals(p.db, since, now, th)["failing"]
    assert any("median time to land 3.0 h against 1.0 h" in s for s in failing)
    assert any("cost per landing $9.00 against $2.00" in s for s in failing)
    assert rh.thresholds({"thresholds": {"cost_x": 5, "bogus": 1, "stuck_h": "x"}})["cost_x"] == 5.0
    assert "bogus" not in rh.thresholds({"thresholds": {"bogus": 1}})


# A replay of a real model-route rollback (sanitized): the 24 window runs on the GLM arm before the
# health watch switched the flag off, as (hours before the check, status, cut by a host reboot). Both
# "lost" runs died when their host rebooted; the daemon marked them at its next start.
_REBOOT_WINDOW = [(9.9, "ok", 0), (9.1, "ok", 0), (9.0, "ok", 0), (8.7, "ok", 0), (7.9, "ok", 0),
                  (7.6, "ok", 0), (7.3, "ok", 0), (7.2, "ok", 0), (6.9, "fallback", 0), (6.7, "lost", 1),
                  (6.3, "fallback", 0), (4.0, "fallback", 0), (3.6, "ok", 0), (2.5, "ok", 0), (2.0, "ok", 0),
                  (2.0, "fallback", 0), (1.7, "fallback", 0), (1.5, "ok", 0), (1.1, "ok", 0), (1.1, "ok", 0),
                  (1.0, "ok", 0), (0.7, "ok", 0), (0.6, "fallback", 0), (0.01, "lost", 1)]


_ROUTED = {"glm_work": "glm", "code_arm": "glm"}   # a GLM run's route entry: the work and code routes took it


def _ro_glm_run(p, tid, status, ago_h, note=None, routed=_ROUTED):
    end = time.time() - ago_h * _RH
    note = {**(note or {}), "route": {**routed, **((note or {}).get("route") or {})}}
    p.db.x("INSERT INTO runs(task,role,provider,model,status,started,ended,note) VALUES(?,'worker','chat',"
           "'zai-org/GLM-5.3',?,?,?,?)", (tid, status, end - 60, end, json.dumps(note)))


def test_a_run_a_host_reboot_or_crash_cut_never_counts_toward_a_model_route_rollback(env):
    # cells: reboot_replay, reboot_cut_every_glm_flag, crash_cut, genuine_failure_counts, other_loss_counts
    from ttp import rollout, rollout_health as rh
    p = make(env, "replay")
    tid = p.db.add_task("t", "s", kind="code", tier="standard")
    _ro_task_runs(p, 400, 4, 100, glm=False)   # the baseline: 1% of the off-arm runs failed
    now, since, th = time.time(), time.time() - 10 * _RH, rh.thresholds(None)
    reboot = {"not_waste": "reboot", "lost_to_reboot": "b0", "boot_at": 1.0, "shutdown": "unclean"}
    for ago, status, cut in _REBOOT_WINDOW:
        _ro_glm_run(p, tid, status, ago, reboot if cut else None)
    for flag in _ARMS:
        v = rh.signals(p.db, since, now, th, rollout.FLAGS[flag]["area"], flag)
        assert v["failing"] == [] and v["failed"] == 0 and v["runs"] == 22, (flag, v)
    p.db.x("UPDATE runs SET note=? WHERE provider='chat'", (json.dumps({"route": _ROUTED}),))   # before the fix: the same runs, counted
    assert rh.signals(p.db, since, now, th, "route", "glm_code")["failing"] == [
        "failed runs 8% against 1% for the same task kinds (24 runs)"]
    p.db.x("UPDATE runs SET note=? WHERE provider='chat' AND status='lost'", (json.dumps({"lost_to_crash": True, "route": _ROUTED}),))
    assert rh.signals(p.db, since, now, th, "route", "glm_code")["failing"] == [], "a crash cut is left out too"
    _ro_glm_run(p, tid, "failed", 0.5)
    _ro_glm_run(p, tid, "lost", 0.4)        # lost to something else: the task's own failure
    got = rh.signals(p.db, since, now, th, "route", "glm_code")
    assert got["failing"] == ["failed runs 8% against 1% for the same task kinds (24 runs)"], got


def _ro_kind_runs(p, kind, n, failed, ago_h):
    tid = p.db.add_task("r", "s", kind=kind)
    for i in range(n):
        p.db.x("INSERT INTO runs(task,role,status,started,ended) VALUES(?,'worker',?,?,?)",
               (tid, "failed" if i < failed else "done", time.time() - ago_h * _RH - 5, time.time() - ago_h * _RH))


def test_a_cost_or_rate_check_needs_20_landings_by_default_and_the_sample_is_configurable(env):
    # cells: min_sample: the 2026-11-18 false trip (cost per landing $5.46 against $3.65 on 6 landings)
    from ttp import rollout_health as rh
    p = make(env)
    now = time.time() + 60
    since = now - 24 * _RH
    for i in range(10):
        _ro_landed(p, 1, 3.65, 100 + i)
    for i in range(6):
        _ro_landed(p, 5, 5.46, 3 + i)
    assert rh.DEFAULTS["min_landings"] == 20
    v = rh.signals(p.db, since, now, rh.thresholds(None), "eta", "deslop")
    assert v["failing"] == [] and v["matched_landings"] == 6 and not v["enough"], "6 landings are too few to judge"
    got = rh.signals(p.db, since, now, rh.thresholds({"thresholds": {"min_landings": 6}}), "eta", "deslop")["failing"]
    assert any(s.startswith("cost per landing $5.46 against $3.65 for the same task kinds (6 landings") for s in got)


def test_cost_time_and_failure_rate_compare_the_same_task_kinds_never_a_raw_average(env):
    # cells: like_for_like
    from ttp import rollout_health as rh
    p = make(env)
    now = time.time() + 60
    since, th = now - 24 * _RH, rh.thresholds(None)
    for i in range(20):                      # baseline: cheap light work and dearer standard work, raw $3.00
        _ro_landed(p, 0.5, 1.0, 100 + i, "light")
        _ro_landed(p, 2, 5.0, 100 + i, "standard")
    for i in range(22):                      # window: only standard work, each at its own kind's baseline
        _ro_landed(p, 2, 5.0, 2 + i / 10, "standard")
    for i in range(3):                       # a kind the baseline lacks is left out of the sample
        _ro_landed(p, 9, 40.0, 1, "deep")
    _ro_kind_runs(p, "review", 40, 12, 100)  # baseline: reviews fail 30%, code 0%: raw 15%
    _ro_kind_runs(p, "code", 40, 0, 100)
    _ro_kind_runs(p, "review", 30, 9, 2)     # window: only reviews, still 30%
    v = rh.signals(p.db, since, now, th, "review", "deslop")
    assert v["failing"] == [], v["failing"]
    assert v["landings"] == 25 and v["matched_landings"] == 22 and set(v["kinds"]) == {"code/standard"}
    assert v["matched_runs"] == 30 and v["enough"]
    _ro_kind_runs(p, "review", 10, 10, 1)    # now 19 of 40 reviews failed: 47.5% against their own 30%
    got = rh.signals(p.db, since, now, th, "review", "deslop")["failing"]
    assert got == ["failed runs 48% against 30% for the same task kinds (40 runs)"], got


def test_a_shadow_flag_is_exempt_from_every_health_judgment_and_the_daemon_never_rolls_it_back(env, tmp_path):
    # cells: shadow_exempt
    from ttp import rollout, rollout_health as rh
    p, d = _watch(env)
    rollout.set_ring(p.name, "1")
    _ro_flag("eta_history", 1, 30)
    for i in range(25):
        _ro_landed(p, 1, 1.0, 100 + i)
        _ro_landed(p, 9, 20.0, 1 + i / 10)
    _ro_runs(p, 40, 4, 100)
    _ro_runs(p, 30, 30, 1)
    repo, spec = _ro_repo(tmp_path, "etaledger.py")
    d.p.root = type(p.root)(repo)
    _ro_revert(p, spec)
    stuck = p.db.add_task("s", "s", kind="code", status="running")
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (time.time() - 5 * _RH, stuck))
    p.db.x("INSERT INTO alerts(key,severity,text,raised) VALUES('after_push_failed','high','x',?)", (time.time() - _RH,))
    v = rh.verdict(p.db, "eta_history", 1, rollout.ledger(), {}, time.time() + 60, repo)
    assert v["failing"] == [] and v["shadow"]
    exempt = " | ".join(v["exempt"])
    for what in ("failed runs", "cost per landing", "median time to land", "forward revert", "no run and no change"):
        assert what in exempt, what
    d.rollout_watch()                        # a clean vote may promote it; it is never rolled back
    assert rollout.frozen("eta_history") is None and rollout.level("eta_history") in (1, 2)
    assert p.db.one("SELECT 1 FROM messages WHERE ref='rollout_rollback:eta_history'") is None, "no alert either"
    saved = dict(rollout.FLAGS["eta_history"])
    try:
        rollout.FLAGS["eta_history"].pop("shadow")
        assert rh.verdict(p.db, "eta_history", 1, rollout.ledger(), {}, time.time() + 60, repo)["failing"]
    finally:
        rollout.FLAGS["eta_history"].clear()
        rollout.FLAGS["eta_history"].update(saved)
    assert "-> off" in rollout.rollback("eta_history", "by hand", "user") and rollout.level("eta_history") == rollout.OFF
    assert rollout.status()["flags"]["eta_history"]["shadow"] and not rollout.status()["flags"]["deslop"]["shadow"]


def test_a_real_per_kind_regression_over_20_landings_still_rolls_the_flag_back_and_says_why(env):
    # cells: real_trip
    from ttp import rollout
    p, d = _watch(env)
    rollout.set_ring(p.name, "1")
    _ro_flag("deslop", 1, 30)
    for i in range(20):
        _ro_landed(p, 1, 2.0, 100 + i)
        _ro_landed(p, 1, 4.0, 1 + i / 10)
    assert d.rollout_watch() == ["deslop"] and not rollout.on("deslop", p.name)
    why = rollout.rolled_back("deslop")[p.name]["why"]
    assert "cost per landing $4.00 against $2.00 for the same task kinds (20 landings: code/standard 20 at $4.00 " \
           "against $2.00)" in why, why
    note = p.db.one("SELECT text FROM messages WHERE ref='rollout_rollback:deslop'")["text"]
    assert "cost per landing $4.00" in note and "20 landings" in note


def test_health_flags_a_new_high_alert_in_the_flags_area_a_forward_revert_and_a_stuck_task(env):
    from ttp import postland, rollout, rollout_health as rh
    p = make(env)
    th, now = rh.thresholds(None), time.time() + 60
    since = now - 24 * _RH
    area = "push"   # the push queue's area (push_isolation graduated: it runs for every project)
    ins = "INSERT INTO alerts(key, raised, severity, text) VALUES(?,?,?,'x')"
    p.db.x(ins, ("push_not_landing", now - 100 * _RH, "high"))     # seen in the baseline: not new
    p.db.x(ins, ("push_not_landing", now - 5 * _RH, "high"))
    p.db.x(ins, ("push_queue_dying", now - 5 * _RH, "low"))        # not high
    p.db.x(ins, ("some_other_key", now - 5 * _RH, "high"))         # in no area
    assert rh.signals(p.db, since, now, th, area)["failing"] == []
    p.db.x(ins, ("after_push_failed", now - 4 * _RH, "high"))
    assert rh.signals(p.db, since, now, th, area)["failing"] == ["new alert after_push_failed"]
    rid = p.db.add_task("Redo #7 alone: x", "s", kind="code", origin="daemon")   # reverted before landing: routine
    assert not any("revert" in s for s in rh.signals(p.db, since, now, th, area)["failing"])
    p.db.x("DELETE FROM tasks WHERE id=?", (rid,))
    p.db.add_task(f"Revert #7 ttp/t7-x{postland.REVERT_TITLE_TAIL}", "Forward revert of aaa..bbb by the post-landing checks.",
                  kind="review", status="pushing")
    got = rh.signals(p.db, since, now, th, area, "glm_code")
    assert not any("revert" in s for s in got["failing"]) and got["unattributed"], "an unreadable revert counts against no flag"
    p.db.x("DELETE FROM tasks WHERE title LIKE 'Revert %'")
    tid = p.db.add_task("stuck", "s", kind="code")
    p.db.x("UPDATE tasks SET status='running', updated=? WHERE id=?", (now - 3 * _RH, tid))
    assert any(f"#{tid}" in s for s in rh.signals(p.db, since, now, th)["failing"])
    p.db.x("INSERT INTO runs(task,role,status,started) VALUES(?,'worker','running',?)", (tid, now - 3 * _RH))
    assert not any(f"#{tid}" in s for s in rh.signals(p.db, since, now, th)["failing"]), "a live run is not stuck"


def test_a_flags_window_starts_when_it_reached_the_ring_and_a_rollback_resets_it(env):
    from ttp import rollout, rollout_health as rh
    recs = [{"flag": "f", "kind": k, "to": t, "ts": ts} for k, t, ts in
            (("set", 0, 10), ("promote", 1, 20), ("promote", 2, 30), ("rollback", "off", 40), ("arm", "off", 41),
             ("clean", 0, 42), ("set", 1, 50))]
    assert rh.entered("f", 0, recs[:3]) == 10 and rh.entered("f", 1, recs[:3]) == 20 and rh.entered("f", 2, recs[:3]) == 30
    assert rh.entered("f", 0, recs) == 50 and rh.entered("f", 1, recs) == 50 and rh.entered("f", 2, recs) is None
    assert rh.entered("f", 2, recs[:1]) is None


def test_a_flag_promotes_only_with_every_listed_projects_clean_vote_after_the_soak(env):
    from ttp import rollout, rollout_health as rh
    now = time.time()
    _ro_flag("deslop", 1, 30)
    rollout.vote("deslop", "alpha", {})
    rollout.vote("deslop", "alpha", {})
    assert [r["reason"] for r in rollout.ledger("deslop") if r["kind"] == "clean"] == ["alpha clean"], "one vote each"
    names = ["alpha", "beta"]
    recs = lambda: rollout.ledger()
    assert not rh.ready("deslop", 1, names, recs(), {}, now), "beta has not voted"
    rollout.vote("deslop", "beta", {})
    assert rh.ready("deslop", 1, names, recs(), {}, now + 1)
    assert not rh.ready("deslop", 1, names, recs(), {"thresholds": {"soak_h_1": 40}}, now), "the soak has not passed"
    assert not rh.ready("deslop", 2, names, recs(), {}, now) and not rh.ready("deslop", 1, [], recs(), {}, now)
    assert rollout.frozen("deslop") is None, "votes never thaw or freeze a flag"


def _watch(env, name="demo"):
    from ttp.daemon import Daemon
    p = make(env, name)
    return p, Daemon(p.base)


def test_the_daemon_switches_a_flag_off_for_its_own_project_alone_on_a_failing_signal_without_a_model(env):
    # cells: watch_project_off, watch_rearm_window
    from ttp import rollout
    p, d = _watch(env)
    rollout.set_ring(p.name, "1")
    rollout.set_ring("other", "1")
    _ro_flag("deslop", 1, 3)
    _ro_runs(p, 40, 4, 100)
    _ro_runs(p, 20, 20, 1)
    assert d.rollout_watch() == ["deslop"]
    assert rollout.level("deslop") == 1 and rollout.frozen("deslop") is None, "the fleet keeps the flag"
    assert not rollout.on("deslop", p.name) and rollout.on("deslop", "other")
    back = rollout.rolled_back("deslop")[p.name]
    assert "failed runs" in back["why"] and rollout.ledger("deslop")[-1]["by"] == f"daemon:{p.name}"
    note = p.db.one("SELECT text, severity FROM messages WHERE ref='rollout_rollback:deslop'")
    assert note["severity"] == "normal" and f"switched off in {p.name} alone" in note["text"]
    assert f"rollout arm deslop {p.name}" in note["text"]
    d._last_rolloutwatch = 0
    assert d.rollout_watch() == [], "switched off here: nothing more to do"
    assert [r["kind"] for r in rollout.ledger("deslop")] == ["set", "project_rollback"]
    assert "re-armed in" in rollout.arm("deslop", "fix landed", "user", p.name) and rollout.on("deslop", p.name)
    d._last_rolloutwatch = 0
    d.rollout_watch()
    assert p.name not in rollout.rolled_back("deslop"), "the runs that switched it off never count again"
    assert "-> off" in rollout.rollback("deslop", "by hand", "user") and rollout.frozen("deslop"), "the terminal's freeze stays"


def test_the_daemon_leaves_a_projects_own_setting_and_unlisted_rings_alone_and_runs_every_15_minutes(env):
    from ttp import rollout
    p, d = _watch(env)
    _ro_flag("deslop", 1, 3)
    _ro_runs(p, 40, 4, 100)
    _ro_runs(p, 20, 20, 1)
    assert d.rollout_watch() == [] and rollout.level("deslop") == 1, "ring 2 is not covered by level 1"
    rollout.set_ring(p.name, "1")
    cfg = p.read_config()[0]
    cfg.setdefault("deslop", {})["enabled"] = False
    p.config_path.write_text(json.dumps(cfg))
    d._load_config()
    d._last_rolloutwatch = 0
    assert d.rollout_watch() == [] and rollout.level("deslop") == 1
    assert d.rollout_watch() == [] and d._last_rolloutwatch > time.time() - 5


def test_the_daemon_votes_clean_and_promotes_when_the_ring_is_complete(env):
    from ttp import rollout
    p, d = _watch(env)
    rollout.set_ring(p.name, "1")
    _ro_flag("eta_history", 1, 30)
    _ro_runs(p, 40, 4, 100)
    _ro_runs(p, 24, 2, 1)
    assert d.rollout_watch() == ["eta_history"] and rollout.level("eta_history") == 2
    assert [r["kind"] for r in rollout.ledger("eta_history")] == ["set", "clean", "promote"]
    assert rollout.ledger("eta_history")[-1]["by"] == f"daemon:{p.name}"


def test_a_ring_with_no_samples_for_72_hours_stays_and_leaves_a_low_note(env):
    from ttp import rollout
    p, d = _watch(env)
    rollout.set_ring(p.name, "1")
    _ro_flag("deslop", 1, 80)
    assert d.rollout_watch() == []
    assert rollout.level("deslop") == 1 and rollout.frozen("deslop") is None
    note = p.db.one("SELECT text, severity FROM messages WHERE ref='rollout_thin:deslop'")
    assert note["severity"] == "low" and "too few runs" in note["text"]


def _spend(p, usd, ago_h=1):
    p.db.x("INSERT INTO ledger(ts,provider,source,usd) VALUES(?,?,?,?)", (time.time() - ago_h * _RH, "claude", "task:1", usd))


def test_a_scratch_project_has_a_25_dollar_daily_cap_that_only_it_gets_and_that_can_be_raised_or_off(env):
    from ttp import rollout
    p = make(env, "scratch1")
    assert rollout.scratch_state(p.db, p.name) is None, "a project in no ring 0 list has no scratch cap"
    rollout.set_ring(p.name, "0")
    _spend(p, 10.0)
    _spend(p, 99.0, ago_h=30)
    assert rollout.scratch_state(p.db, p.name) == (25.0, 10.0), "the default; spend older than a day does not count"
    assert rollout.scratch_state(p.db, p.name, {"scratch_cap_usd": 60})[0] == 60.0, "the project's own value wins"
    from ttp.project import set_account_setting
    set_account_setting("rollout.scratch_cap_usd", 40)
    assert rollout.scratch_state(p.db, p.name)[0] == 40.0
    assert rollout.scratch_state(p.db, p.name, {"scratch_cap_usd": 0}) is None, "0 turns the cap off"
    rollout.set_ring(p.name, "1")
    assert rollout.scratch_state(p.db, p.name) is None, "a ring 1 project is never capped"


def test_the_scratch_cap_holds_only_routine_work_and_never_ordered_or_urgent_work():
    from ttp import rollout
    over, under = (25.0, 26.0), (25.0, 5.0)
    plain = {"id": 7, "priority": 3, "spec": "do a thing", "reply_chat": None}
    assert rollout.scratch_hold(None, plain) is None
    assert rollout.scratch_hold(under, plain) is None
    why = rollout.scratch_hold(over, plain)
    assert why and why.startswith(rollout.SCRATCH_NOTE) and "$26.00 of $25" in why
    assert rollout.scratch_hold(over, dict(plain, reply_chat="chat1")) is None, "answering the user's chat"
    assert rollout.scratch_hold(over, plain, owners={7: 0}) is None, "an owner of an open order"
    assert rollout.scratch_hold(over, dict(plain, priority=1)) is None, "urgent"
    assert rollout.scratch_hold(over, dict(plain, spec="urgent: the user waits")) is None


def test_dispatch_leaves_a_routine_task_queued_past_the_scratch_cap_and_starts_a_chat_task(env):
    from ttp import rollout
    from ttp.daemon import Daemon
    p = make(env, "scratch2")
    rollout.set_ring(p.name, "0")
    _spend(p, 30.0)
    routine = p.db.add_task("routine", "do a thing", kind="work", tier="light", priority=3)
    d = Daemon(p.base)
    started = []
    d._start_hold = lambda task, provider, ctx, reserve=False: started.append(task["id"]) or "logged_out"
    d._dispatch({})
    assert routine not in started, "past $25 a day a routine task is not even offered a start"
    assert p.db.task(routine)["blocked_reason"].startswith(rollout.SCRATCH_NOTE)
    ordered = p.db.add_task("ordered", "answer", kind="work", tier="light", priority=3, reply_chat="chat1")
    d._dispatch({})
    assert ordered in started and routine not in started, "work the user ordered is never held by the cap"


def test_a_new_alert_votes_rollback_only_for_the_flag_in_its_own_area_by_the_keys_the_harness_raises(env):
    from ttp import rollout, rollout_health as rh
    p = make(env)
    th, now = rh.thresholds(None), time.time() + 60
    since = now - 24 * _RH
    raise_ = lambda key, sev: p.db.post("out", "x", kind="alert", severity=sev, ref=key)   # the path every alert takes
    for key, sev in (("auth:glm", "high"), ("model-trip:glm|code", "low"), ("model-demote:m|code", "low"),
                     ("route-model-missing:std|m", "normal"), ("after_push_failed", "high"), ("push_tip_failing", "high"),
                     ("auth:claude", "low"), ("eta_ledger_stale", "high")):
        raise_(key, sev)
    area = lambda flag: rollout.FLAGS[flag]["area"]
    got = lambda flag: rh.signals(p.db, since, now, th, area(flag))["failing"]
    assert got("glm_code") == ["new alert auth:glm"], "model routing trips are low and never stored: not judged"
    assert rh.signals(p.db, since, now, th, "push")["failing"] == ["new alert after_push_failed", "new alert push_tip_failing"]
    assert "push_isolation" not in rollout.FLAGS, "graduated: the push batch survival runs for every project"
    for none in ("eta_history", "deslop"):
        assert got(none) == [], none
    assert rh.signals(p.db, since, now, th)["failing"] == [], "no area, no alert votes"
    p.db.x("UPDATE alerts SET raised=? WHERE key='auth:glm'", (now - 100 * _RH,))   # already in the baseline: not new
    assert got("glm_code") == []
    recs = [{"flag": "glm_code", "kind": "set", "to": 1, "ts": since}]
    assert rh.verdict(p.db, "glm_code", 0, recs, {}, now)["failing"] == got("glm_code"), "the daemon's path judges the same"


def test_every_alert_prefix_of_an_area_is_a_key_the_runtime_raises():
    import re
    from pathlib import Path
    from ttp import rollout, rollout_health as rh
    src = {f.name: f.read_text() for f in Path(rh.__file__).parent.glob("*.py") if f.name != "rollout_health.py"}
    assert {a["area"] for a in rollout.FLAGS.values()} <= set(rh.ALERT_AREAS)
    for area, prefixes in rh.ALERT_AREAS.items():
        for pre in prefixes:
            pat = re.compile(r"(alert\(\s*f?|_ALERT\s*=\s*)[\"']" + re.escape(pre))
            assert any(pat.search(t) for t in src.values()), f"{area}: nothing in the runtime raises {pre!r}"


_ALERT_CALLS: list = []


def _alert_calls() -> list:
    """(key start, severity) of every alert(...) call in the runtime, read once: every prefix scans the same
    files, and only these pairs are kept, not the parsed sources. A call without a severity is high, the
    default of Daemon.alert."""
    import ast
    from pathlib import Path
    from ttp import rollout_health as rh
    if _ALERT_CALLS:
        return _ALERT_CALLS
    for f in sorted(Path(rh.__file__).parent.glob("*.py")):
        for n in ast.walk(ast.parse(f.read_text())):
            if not (isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) == "alert" and n.args):
                continue
            key = n.args[0]
            head = (key.values[0] if isinstance(key, ast.JoinedStr) and key.values else key)
            if not (isinstance(head, ast.Constant) and isinstance(head.value, str)):
                continue
            sev = {k.arg: k.value for k in n.keywords}.get("severity") or (n.args[2] if len(n.args) > 2 else None)
            _ALERT_CALLS.append((head.value, sev.value if isinstance(sev, ast.Constant) else "high"))
    return _ALERT_CALLS


def _raised_severities(pre: str) -> set[str]:
    """The severities the runtime's alert(...) calls give a key starting with `pre`; none found: the key is
    raised some other way, as high."""
    return {sev for start, sev in _alert_calls() if start.startswith(pre)}


def test_every_alert_prefix_of_an_area_is_stored_where_the_health_watch_reads_it(env):
    from ttp import alerts, rollout_health as rh
    p = make(env)
    th = rh.thresholds(None)
    for area, prefixes in rh.ALERT_AREAS.items():
        keys = []
        for pre in prefixes:
            assert "high" in (_raised_severities(pre) or {"high"}), f"{area}: {pre} is never raised high: not stored"
            keys.append(pre + "x" if pre.endswith(":") else pre)
        for key in keys:
            assert alerts.tracked("alert", "high", key), f"{area}: {key} raised high is not stored as an alert"
            p.db.post("out", "x", kind="alert", severity="high", ref=key)
        now = time.time() + 60   # read after the posts, never ahead of a slow scan
        assert rh.signals(p.db, now - 24 * _RH, now, th, area)["failing"] == [f"new alert {k}" for k in sorted(keys)], area


def _eta_pair(p, now, shown_s, history=3):
    """A landed code task with an ETA of `shown_s` seconds logged when it started, after `history` earlier
    landed code tasks (the history estimate reads them); returns its ref."""
    from ttp import etaledger
    for i in range(history):
        _landed_code(p, now, created=-40000 - 900 * i, runs=((-39900 - 900 * i, -39300 - 900 * i),),
                     pushed=-39000 - 900 * i)
    tid = _landed_code(p, now, created=-7200, runs=((-7000, -6500),), pushed=-600)
    etaledger.record(p.db, p, [(f"t{tid}", "code", {"end": now - 7000 + shown_s, "path": [tid]})], now - 7000)
    etaledger.settle(p.db, now)
    return f"t{tid}"


def test_eta_history_shadow_logs_a_pair_and_a_baseline_only_with_the_flag_on(env, capsys):
    from ttp import cli, costlevers, etaledger
    p = make(env)
    now = time.time()
    assert not costlevers.lever_on(p, "eta_history")
    _eta_pair(p, now, 3600)
    rows = [json.loads(x) for x in etaledger._path(p.db).read_text().splitlines()]
    assert rows and all("hist" not in r for r in rows), "flag off: nothing new is read or logged"
    assert etaledger.shadow(p.db, now - 7 * 86400)["count"] == 0
    assert costlevers.eta_shadow_line(p, now - 7 * 86400) == ""
    capsys.readouterr()
    cli.main(["eta", p.name, "--calibration"])
    assert "ETA calibration" in (out := capsys.readouterr().out) and "ETA shadow" not in out
    # Flag on: each ETA is logged beside its history estimate, and the baseline line renders.
    p.set_config("eta.history", True)
    _eta_pair(p, now, 1800)
    rows = [json.loads(x) for x in etaledger._path(p.db).read_text().splitlines()]
    assert sum("hist" in r for r in rows) == 1
    sh = etaledger.shadow(p.db, now - 7 * 86400)
    assert sh["count"] == 1 and sh["current"]["median"] >= 0 and sh["hist"]["median"] >= 0
    line = costlevers.eta_shadow_line(p, now - 7 * 86400)
    assert line.startswith("ETA shadow (eta_history, 7 d): 1 compared; abs error median/p90 current ")
    assert any("ETA shadow" in x for x in costlevers.status_lines(p, now))
    capsys.readouterr()
    cli.main(["eta", p.name, "--calibration"])
    assert "ETA shadow (eta_history, 7 d): 1 compared" in capsys.readouterr().out


_RT = "plugins/tt-project/runtime/ttp/"


def _git(repo, *argv):
    import subprocess
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *argv],
                          capture_output=True, text=True, check=True).stdout.strip()


def _ro_repo(tmp_path, *changed):
    """A throwaway repo: a base commit, then one commit changing the runtime files `changed`. Returns
    (repo, the revert task's spec naming that span)."""
    repo = tmp_path / "repo"
    (repo / _RT).mkdir(parents=True)
    _git(tmp_path, "init", "-q", str(repo))
    for n in ("etaledger.py", "deslop.py", "daemon.py", "sched.py", "costlevers.py", "codearm.py"):
        (repo / _RT / n).write_text("x = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    for n in changed:
        (repo / _RT / n).write_text("x = 1\n")
    _git(repo, "commit", "-qam", "change")
    sha = _git(repo, "rev-parse", "HEAD")
    return str(repo), f"Forward revert of {base[:10]}..{sha[:10]} by the post-landing checks."


def _ro_revert(p, spec):
    from ttp import postland
    return p.db.add_task(f"Revert #7 ttp/t7-x{postland.REVERT_TITLE_TAIL}", spec, kind="review", status="pushing")


def _revert_count(p, flag, repo):
    from ttp import rollout, rollout_health as rh
    now = time.time() + 60
    return rh.signals(p.db, now - 24 * _RH, now, rh.thresholds(None), rollout.FLAGS[flag]["area"], flag, repo)


def test_a_revert_counts_only_against_a_flag_whose_gated_code_the_reverted_commit_touched(env, tmp_path):
    # cells: unrelated_revert, gated_revert
    p = make(env)
    repo, spec = _ro_repo(tmp_path, "sched.py")
    _ro_revert(p, spec)
    for flag in ("deslop", "glm_code", "coord_wake_settle"):
        got = _revert_count(p, flag, repo)
        assert got["failing"] == [] and got["unattributed"] == [], f"{flag}: a revert of unrelated code is no signal"
    p.db.x("DELETE FROM tasks WHERE title LIKE 'Revert %'")
    repo, spec = _ro_repo(tmp_path / "b", "deslop.py")
    _ro_revert(p, spec)
    got = _revert_count(p, "deslop", repo)
    assert len(got["failing"]) == 1 and "1 forward revert(s) of a landed change" in got["failing"][0]
    assert _revert_count(p, "coord_wake_settle", repo)["failing"] == [], "another flag's code is not this one's"


def _ro_change_repo(tmp_path, file, lines):
    """A throwaway repo whose one change rewrites runtime `file` with `lines`; returns (repo, spec)."""
    from pathlib import Path
    repo, spec = _ro_repo(tmp_path, "sched.py")
    base = spec.split()[3].split("..")[0]
    (Path(repo) / _RT / file).write_text(lines)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    return repo, f"Forward revert of {base}..{_git(repo, 'rev-parse', 'HEAD')[:10]} by the post-landing checks."


def test_a_revert_counts_for_a_shared_file_only_when_its_changed_lines_name_the_flags_own_code(env, tmp_path,
                                                                                                monkeypatch):
    # cells: unnamed_shared_change, named_shared_change, own_module_change, own_file_change
    p = make(env)
    cases = [("daemon.py", "y = 2\n", 0), ("daemon.py", "q = cfg('route.glm_work.quota_wait')\n", 1),
             ("daemon.py", "import glmwait\n", 1), ("daemon.py", "# glm_quota_wait: hold\n", 1),
             ("glmwait.py", "y = 2\n", 1)]
    for n, (file, lines, count) in enumerate(cases):
        repo, spec = _ro_change_repo(tmp_path / str(n), file, lines)
        p.db.x("DELETE FROM tasks WHERE title LIKE 'Revert %' OR title LIKE 'Fix %'")
        _ro_authored(p, monkeypatch, spec, "chat", "glm-5.3")
        assert len(_revert_count(p, "glm_quota_wait", repo)["failing"]) == count, (file, lines)


def _ro_authored(p, monkeypatch, spec, provider, model, failing=""):
    """A code task run on `provider`/`model`, then the post-landing revert of its landing (the span `spec`
    names) and the revert's fix task naming the failing tests, both written by postland.apply."""
    import json
    from ttp import postland, pushq
    t = p.db.add_task("code: x", "s", kind="code", status="done")
    p.db.x("INSERT INTO runs(task,role,provider,model,started,status,cost_usd,note) VALUES(?,?,?,?,?,?,?,?)",
           (t, "worker", provider, model, time.time(), "done", 0.0,
            json.dumps({"route": _ROUTED} if provider == "chat" else {})))
    base, sha = spec.split()[3].split("..")
    monkeypatch.setattr(pushq, "approve", lambda *a, **k: [])   # the queue row is not what is counted
    assert postland.apply(p, {"sha": sha, "target": "up/main"}, {
        "outcome": "guilty", "ids": failing.split(), "cmd": "pytest", "tail": "",
        "entry": {"task": t + 100, "branch": f"ttp/t{t}-x", "sha": sha, "base": base},
        "revert_head": "c" * 40, "revert_branch": "revert/x"}) == "guilty"


def test_a_revert_freezes_a_model_route_flag_only_when_its_arm_made_the_change_or_its_tests_failed(env, tmp_path,
                                                                                                    monkeypatch):
    # cells: other_arm_revert, glm_arm_revert, gated_test_revert
    from pathlib import Path
    p = make(env)
    repo, spec = _ro_repo(tmp_path, "codearm.py", "deslop.py", "sched.py")
    (Path(repo) / "tests" / "tt_project_runtime").mkdir(parents=True)
    (Path(repo) / "tests" / "tt_project_runtime" / "codearm_cases.py").write_text("def test_arm(env):\n    pass\n")
    (Path(repo) / "tests" / "test_other.py").write_text(
        "def test_unrelated(env):\n    pass\n\n\ndef test_share(env):\n    set_('route.code_sonnet.glm_share')\n")
    _ro_authored(p, monkeypatch, spec, "claude", "claude-opus-5-5", "tests/test_other.py::test_unrelated tests/x.py::test_gone[a]")
    got = _revert_count(p, "glm_code", repo)
    assert got["failing"] == [] and got["unattributed"] == [], "a claude-arm change touching codearm.py: no freeze"
    assert len(_revert_count(p, "deslop", repo)["failing"]) == 1, "a flag with no arm still counts touched files"
    for failing in ("tests/test_tt_project_runtime.py::test_arm", "tests/test_other.py::test_share[x]"):
        p.db.x("DELETE FROM tasks WHERE title LIKE 'Revert %' OR title LIKE 'Fix %'")
        _ro_authored(p, monkeypatch, spec, "claude", "claude-opus-5-5", failing)
        assert len(_revert_count(p, "glm_code", repo)["failing"]) == 1, f"{failing} exercises the flag's code"
    p.db.x("DELETE FROM tasks WHERE title LIKE 'Revert %' OR title LIKE 'Fix %'")
    _ro_authored(p, monkeypatch, spec, "chat", "glm-5.3", "tests/test_other.py::test_unrelated")
    got = _revert_count(p, "glm_code", repo)
    assert len(got["failing"]) == 1 and "forward revert(s) of a landed change" in got["failing"][0]
    repo2, spec2 = _ro_repo(tmp_path / "b", "sched.py")
    p.db.x("DELETE FROM tasks WHERE title LIKE 'Revert %' OR title LIKE 'Fix %'")
    _ro_authored(p, monkeypatch, spec2, "chat", "glm-5.3")
    assert _revert_count(p, "glm_code", repo2)["failing"] == [], "a GLM change outside the flag's code: as before"


def test_a_revert_of_a_run_schedules_change_does_not_trip_the_eta_flag_in_shadow(env, tmp_path):
    # cells: shadow_flag, unrelated_revert: the 2026-11-17 false trip (a daemon.py change reverted, eta_history rolled back)
    from ttp import rollout
    p = make(env)
    repo, spec = _ro_repo(tmp_path, "daemon.py")
    _ro_revert(p, spec)
    assert _revert_count(p, "eta_history", repo)["failing"] == []
    assert _revert_count(p, "deslop", repo)["failing"] == []
    assert rollout.FLAGS["eta_history"]["shadow"] is True


def test_a_shadow_flag_never_counts_a_revert_even_of_its_own_code(env, tmp_path):
    # cells: shadow_flag, shadow_exempt
    p = make(env)
    repo, spec = _ro_repo(tmp_path, "etaledger.py")
    _ro_revert(p, spec)
    assert _revert_count(p, "eta_history", repo)["failing"] == []
    from ttp import rollout
    saved = dict(rollout.FLAGS["eta_history"])
    try:
        rollout.FLAGS["eta_history"].pop("shadow")
        assert len(_revert_count(p, "eta_history", repo)["failing"]) == 1, "the same revert counts once the flag is not shadow"
    finally:
        rollout.FLAGS["eta_history"].clear()
        rollout.FLAGS["eta_history"].update(saved)


def test_a_revert_whose_commit_cannot_be_resolved_is_listed_unattributed_and_fails_no_flag(env, tmp_path):
    # cells: unattributed_revert
    from ttp import rollout, rollout_health as rh
    p = make(env)
    repo, _ = _ro_repo(tmp_path, "deslop.py")
    gone = _ro_revert(p, "Forward revert of 1234567890..abcdef1234 by the post-landing checks.")
    none = _ro_revert(p, "no span in this text")
    for flag in rollout.FLAGS:
        got = _revert_count(p, flag, repo)
        assert got["failing"] == [] and got["unattributed"] == [f"#{gone}", f"#{none}"], flag
    assert _revert_count(p, "deslop", None)["unattributed"] == [f"#{gone}", f"#{none}"], "no repo: unresolved too"
    now = time.time() + 60
    recs = [{"flag": "deslop", "kind": "set", "to": 1, "ts": now - 24 * _RH}]
    v = rh.verdict(p.db, "deslop", 1, recs, {}, now, repo)
    assert v["unattributed"] == [f"#{gone}", f"#{none}"] and v["failing"] == []


def test_the_daemon_passes_its_project_root_so_a_gated_revert_rolls_the_flag_back_and_an_unrelated_one_does_not(env, tmp_path):
    from ttp import rollout
    p, d = _watch(env)
    rollout.set_ring(p.name, "1")
    _ro_flag("deslop", 1, 3)
    repo, spec = _ro_repo(tmp_path, "sched.py")
    d.p.root = type(p.root)(repo)
    _ro_revert(p, spec)
    assert d.rollout_watch() == [] and rollout.level("deslop") == 1
    repo, spec = _ro_repo(tmp_path / "g", "deslop.py")
    d.p.root = type(p.root)(repo)
    p.db.x("DELETE FROM tasks WHERE title LIKE 'Revert %'")
    _ro_revert(p, spec)
    d._last_rolloutwatch = 0
    assert d.rollout_watch() == ["deslop"] and "forward revert" in rollout.rolled_back("deslop")[p.name]["why"]


def test_every_flag_call_site_lies_in_the_files_the_flags_code_list_names():
    # cells: gated_revert: the health watch trusts rollout.FLAGS[flag]["code"], so a new on() call site must be listed
    import re
    from pathlib import Path
    from ttp import rollout
    rt = Path(rollout.__file__).parent
    pat = re.compile(r"(?:rollout\.on|lever_on|costlevers\.lever_on)\(\s*(?:[\w.]+\s*,\s*)?[\"'](\w+)[\"']")
    sites: dict[str, set[str]] = {}
    for f in rt.glob("*.py"):
        if f.name in ("rollout.py", "rollout_health.py"):
            continue
        for flag in pat.findall(f.read_text()):
            sites.setdefault(flag, set()).add(_RT + f.name)
    assert set(sites) <= set(rollout.FLAGS), f"on() names a flag that is not in FLAGS: {set(sites) - set(rollout.FLAGS)}"
    assert "eta_history" in sites and "glm_code" in sites, "the scan must find the known call sites"
    for flag, files in sites.items():
        assert files <= set(rollout.FLAGS[flag]["code"]), f"{flag}: on() outside its code list: {sorted(files - set(rollout.FLAGS[flag]['code']))}"
    for flag, meta in rollout.FLAGS.items():
        assert all((rt.parent.parent.parent.parent / c).is_file() for c in meta["code"]), f"{flag}: a listed code file does not exist"


# Waves: auto's ordered project lists and the model-free wave gate (rollout.wave_tick).

def _judge(states):
    """A judge answering `states[name]` (ok, worse or wait) for the project of that name."""
    def judge(p, cfg, now):
        return {"state": states[p.name], "why": f"{p.name} {states[p.name]}", "n": 12}
    return judge


def _wave_projects(tmp_path, *names):
    from types import SimpleNamespace
    return {n: SimpleNamespace(name=n, config_path=tmp_path / "none" / "project.json") for n in names}


def test_waves_are_set_and_cleared_only_from_the_terminal(env, capsys, monkeypatch):
    from ttp import project, rollout
    assert _roll(capsys, "waves", "glm_work", "alpha,beta", "gamma")[0] == 0
    assert rollout.waves("glm_work") == [["alpha", "beta"], ["gamma"]] and rollout.wave_at("glm_work") == 0
    assert rollout.ledger("glm_work")[-1]["kind"] == "waves"
    code, out = _roll(capsys, "waves", "glm_work", "alpha", "alpha,beta")
    assert code == 2 and "one wave only" in out
    code, out = _roll(capsys, "waves", "deslop", "alpha")
    assert code == 2 and "no wave gate" in out
    monkeypatch.setenv("TTP_RUN_DIR", "/nonexistent")
    for argv in (("waves", "glm_work", "clear"), ("set", "glm_work", "auto")):
        code, out = _roll(capsys, *argv)
        assert code == 2 and "only the user's terminal" in out
    code, out = _roll(capsys, "arm", "glm_work", "alpha")
    assert code == 2 and "rollout.run_rearm is off" in out
    monkeypatch.delenv("TTP_RUN_DIR")
    assert _roll(capsys, "set", "glm_work", "auto")[0] == 0
    code, out = _roll(capsys, "waves", "glm_work", "clear")
    assert code == 2 and "another level" in out
    _roll(capsys, "set", "glm_work", "off")
    assert _roll(capsys, "waves", "glm_work", "clear")[0] == 0 and rollout.waves("glm_work") == []
    for key in ("waves", "wave_at", "project_rollback"):
        assert f"rollout.{key}" in project.ACCOUNT_USER_ONLY and key in project.ACCOUNT_KEYS["rollout"]


def test_auto_needs_waves_and_covers_the_waves_up_to_the_current_one(env, capsys):
    from ttp import rollout
    code, out = _roll(capsys, "set", "glm_work", "auto")
    assert code == 2 and "no waves" in out and rollout.level("glm_work") == rollout.OFF
    code, out = _roll(capsys, "set", "deslop", "auto")
    assert code == 2 and "no wave gate" in out
    _roll(capsys, "waves", "glm_work", "alpha,beta", "gamma")
    assert _roll(capsys, "set", "glm_work", "auto")[0] == 0 and rollout.level("glm_work") == rollout.AUTO
    assert {n for n in ("alpha", "beta", "gamma", "delta") if rollout.on("glm_work", n)} == {"alpha", "beta"}
    rollout._put("wave_at", "glm_work", 1)
    assert {n for n in ("alpha", "beta", "gamma", "delta") if rollout.on("glm_work", n)} == {"alpha", "beta", "gamma"}
    rollout.set_ring("beta", "exclude")
    assert not rollout.on("glm_work", "beta"), "an excluded project never takes a flag"
    assert rollout.on("glm_work", "delta", {"route": {"glm_work": {"on": False}}}), "its own setting wins"
    assert "auto" in _roll(capsys, "promote", "glm_work")[1] and rollout.level("glm_work") == rollout.AUTO


def test_the_one_paste_rollout_is_harmless_to_paste_again_and_keeps_the_current_wave(env, capsys):
    from ttp import rollout
    paste = (("waves", "glm_work", "alpha,beta", "gamma", "delta"), ("set", "glm_work", "auto", "--reason", "go"))
    for argv in paste:
        assert _roll(capsys, *argv)[0] == 0
    rollout._put("wave_at", "glm_work", 1)
    entries = len(rollout.ledger("glm_work"))
    outs = [_roll(capsys, *argv) for argv in paste]
    assert [c for c, _ in outs] == [0, 0] and "unchanged" in outs[0][1] and "already" in outs[1][1]
    assert rollout.level("glm_work") == rollout.AUTO and rollout.wave_at("glm_work") == 1
    assert len(rollout.ledger("glm_work")) == entries, "a second paste records nothing"


def test_the_daemon_loop_returns_while_the_wave_judges_read_cold_run_tails(env, capsys, tmp_path, monkeypatch):
    from ttp import glmshare, rollout
    from ttp.daemon import Daemon
    from ttp.project import Project
    now = 1_000_000_000.0 + 60 * 86400
    t0 = now - 5 * 86400
    cfg = {"route": {"glm_work": {"min_tasks": 6, "min_base": 4, "worse_p": 1.0}}}
    projs = {"alpha": make(env, "alpha"), "beta": _second_project(env, "beta")}
    for name, p in projs.items():
        for _ in range(4):
            _gs_decided(p, t0 - 3 * 86400, 1, provider="claude")
        for i in range(6):
            tid = _gs_decided(p, t0 + i * 3600, 0, arm="glm")
            d = tmp_path / name / f"run-{tid}"
            d.mkdir(parents=True)
            (d / "output.jsonl").write_text(json.dumps({"message": {"model": _GS_GLM}}) + "\n")
            p.db.x("UPDATE runs SET dir=? WHERE task=? AND role='worker'", (str(d), tid))
        p.set_config("route.glm_work", {**cfg["route"]["glm_work"], "model": _GS_GLM})
    # A cold start: no run's served model read yet. The wave thread opens each project itself: a sqlite connection serves only the thread that made it.
    monkeypatch.setattr(rollout, "local_projects", lambda: {n: Project(p.base) for n, p in projs.items()})
    import threading
    reads, readers, gate, me = [], set(), threading.Event(), threading.get_ident()
    real_open = open

    def slow_open(file, mode="r", *args, **kwargs):
        if str(file).endswith("output.jsonl") and "b" in mode:
            reads.append(str(file))
            readers.add(threading.get_ident())
            if threading.get_ident() != me:
                gate.wait(5)   # a tail read stays pending until the loop pass below has returned
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", slow_open)
    _roll(capsys, "waves", "glm_work", "alpha,beta")
    _roll(capsys, "set", "glm_work", "auto")
    daemon = Daemon(projs["alpha"].base)
    daemon._load_config()
    monkeypatch.setattr("ttp.daemon.time.time", lambda: now)
    daemon._device_ab_checked = daemon._glm_work_judged = now
    daemon.watch_run_classes()
    assert me not in readers, "the loop pass reads no tail itself"
    job = daemon._wave_job
    assert job.is_alive() and len(reads) < 12, "the pass returned with the judges still pending"
    daemon._run_class_checked = daemon._rollout_waves_checked = 0.0
    daemon.watch_run_classes()
    assert daemon._wave_job is job   # one wave pass at a time
    gate.set()
    job.join(timeout=30)
    assert not job.is_alive() and len(reads) == 12 and readers == {job.ident}
    assert "worse than the Claude baseline" in rollout.rolled_back("glm_work")["alpha"]["why"]
    rollout.wave_tick(now + 3600, glmshare.judge, projs)
    assert len(reads) == 12   # a later pass, as after a restart, reads no tail again


def test_a_failing_wave_judge_is_logged_and_the_daemon_loop_carries_on(env, monkeypatch):
    from ttp import rollout
    from ttp.daemon import Daemon
    p = make(env, "alpha")

    def broken(*a, **k):
        raise RuntimeError("judge broke")

    monkeypatch.setattr(rollout, "wave_tick", broken)
    daemon = Daemon(p.base)
    daemon._load_config()
    daemon.watch_run_classes()
    first = daemon._wave_job
    first.join(timeout=30)
    failed = "rollout wave tick failed: RuntimeError: judge broke"
    assert (p.logs / "daemon.log").read_text().count(failed) == 1
    daemon._run_class_checked = daemon._rollout_waves_checked = 0.0
    daemon.watch_run_classes()   # the next pass starts a new judge
    assert daemon._wave_job is not first
    daemon._wave_job.join(timeout=30)
    assert (p.logs / "daemon.log").read_text().count(failed) == 2, "the new judge ran, and failed the same way"


def test_the_wave_gate_waits_then_advances_once_every_project_of_the_wave_is_ok_once_an_hour(env, capsys, tmp_path):
    from ttp import rollout
    _roll(capsys, "waves", "glm_work", "alpha,beta", "gamma")
    _roll(capsys, "set", "glm_work", "auto")
    projs, now = _wave_projects(tmp_path, "alpha", "beta", "gamma"), time.time()
    states = {"alpha": "ok", "beta": "wait", "gamma": "ok"}
    assert rollout.wave_tick(now, _judge(states), projs) == [] and rollout.wave_at("glm_work") == 0
    states["beta"] = "ok"
    assert rollout.wave_tick(now + 1800, _judge(states), projs) == [], "once an hour per flag"
    recs = rollout.wave_tick(now + 3600, _judge(states), projs)
    assert [(r["op"], r["wave"], r["projects"]) for r in recs] == [("advance", 1, ["gamma"])]
    assert rollout.wave_at("glm_work") == 1 and rollout.on("glm_work", "gamma")
    last = rollout.ledger("glm_work")[-1]
    assert last["op"] == "advance" and last["flag"] == "glm_work" and "alpha ok" in last["why"]
    assert rollout.wave_tick(now + 7200, _judge(states), projs) == [], "the last wave: nothing more to open"
    assert rollout.wave_tick(now + 9000, _judge(states), {}) == [] and rollout.wave_at("glm_work") == 1


def test_a_worse_project_is_rolled_back_alone_and_the_terminal_rearms_it(env, capsys, tmp_path):
    from ttp import rollout
    _roll(capsys, "waves", "glm_work", "alpha,beta", "gamma")
    _roll(capsys, "set", "glm_work", "auto")
    projs, now = _wave_projects(tmp_path, "alpha", "beta", "gamma"), time.time()
    states = {"alpha": "worse", "beta": "ok", "gamma": "ok"}
    recs = rollout.wave_tick(now, _judge(states), projs)
    assert [(r["op"], r["project"]) for r in recs] == [("project_rollback", "alpha")], "no advance in a tick that rolled back"
    assert not rollout.on("glm_work", "alpha") and rollout.on("glm_work", "beta") and rollout.level("glm_work") == "auto"
    assert rollout.rolled_back("glm_work")["alpha"]["why"] == "alpha worse"
    assert "glm_pct" not in recs[0], "a verdict without the comparison writes none"
    assert "rolled back in alpha alone" in _roll(capsys, "status")[1]
    recs = rollout.wave_tick(now + 3600, _judge(states), projs)
    assert [r["op"] for r in recs] == ["advance"], "a rolled-back project no longer holds its wave"
    assert "re-armed in alpha" in _roll(capsys, "arm", "glm_work", "alpha")[1]
    assert rollout.on("glm_work", "alpha") and rollout.ledger("glm_work")[-1]["op"] == "project_arm"
    assert "not rolled back" in _roll(capsys, "arm", "glm_work", "alpha")[1]
    assert rollout.frozen("glm_work") is None


def test_a_worse_glm_code_project_is_rolled_back_alone_at_its_ring_level_with_its_rearm_line(env, capsys):
    """glm_code at a ring level: the wave gate judges the ring's projects on their code-arm records, rolls back
    only the worse one and only that flag, and opens no wave; a project glm_work covers or whose own setting wins
    is left alone."""
    from ttp import rollout
    projs = {"alpha": make(env, "alpha"), **{n: _second_project(env, n) for n in ("beta", "gamma", "delta", "eps")}}
    for n in ("alpha", "beta", "delta", "eps"):
        _roll(capsys, "ring", n, "1")   # gamma stays in ring 2, which level 1 does not cover
    _roll(capsys, "set", "glm_code", "1")
    _roll(capsys, "waves", "glm_code", "beta", "gamma")
    _roll(capsys, "waves", "glm_work", "delta")
    _roll(capsys, "set", "glm_work", "auto")   # delta's code tasks are glm_work's
    now = time.time()
    t0 = now - 5 * 86400
    for n, p in projs.items():
        p.set_config("route.glm_work", {"min_tasks": 4, "min_base": 4, "model": _GS_GLM})
        for _ in range(4):
            _gs_code_arm(p, t0 - 3 * 86400, 1, arm="sonnet")
        for _ in range(4):   # beta's GLM code passes like its baseline; the others' fails
            _gs_code_arm(p, t0 + 3600, n == "beta", arm="glm")
    projs["eps"].set_config("route.code_sonnet.glm_share", 0.5)   # its own value wins over the flag
    recs = rollout.wave_tick(now, None, projs)
    assert [(r["op"], r["flag"], r["project"]) for r in recs] == [("project_rollback", "glm_code", "alpha")], recs
    raw = {n: p.raw_config() for n, p in projs.items()}
    assert not rollout.on("glm_code", "alpha", raw["alpha"]) and rollout.on("glm_code", "beta", raw["beta"])
    assert rollout.level("glm_code") == 1 and rollout.wave_at("glm_code") == 0
    assert rollout.on("glm_work", "delta") and rollout.rolled_back("glm_work") == {}, "glm_work is not moved"
    out = _roll(capsys, "status")[1]
    assert ("rolled back in alpha alone: worse than the Claude baseline past the rollback margin: "
            "first review pass rate") in out
    assert "`ttp rollout arm glm_code alpha`" in out
    assert "re-armed in alpha" in _roll(capsys, "arm", "glm_code", "alpha")[1]
    assert rollout.on("glm_code", "alpha", raw["alpha"])
    assert rollout.wave_tick(now + 3600, None, projs) == [], "alpha waits for new outcomes; beta's ok opens no wave"


def test_only_a_ring_judge_flag_is_judged_at_a_ring_level(env, capsys):
    """At a ring level the wave gate judges only a flag marked `ring_judge` (glm_code); glm_work and glm_device
    there are left to the health watch, even for a worse project."""
    from ttp import rollout
    assert [f for f in rollout.FLAGS if rollout.FLAGS[f].get("ring_judge")] == ["glm_code"]
    projs = {"alpha": make(env, "alpha")}
    _roll(capsys, "ring", "alpha", "1")
    for flag in ("glm_work", "glm_device", "glm_code"):
        _roll(capsys, "set", flag, "1")
    recs = rollout.wave_tick(time.time(), _judge({"alpha": "worse"}), projs)
    assert [(r["op"], r["flag"], r["project"]) for r in recs] == [("project_rollback", "glm_code", "alpha")], recs
    assert rollout.rolled_back("glm_work") == rollout.rolled_back("glm_device") == {}


def test_a_ring_change_while_judging_drops_a_ring_level_verdict_not_an_auto_one(env, capsys):
    """The rings changing while the gate judges void a ring-level flag's verdicts (the next hour judges again);
    a flag at auto does not read the rings and keeps its verdicts."""
    from ttp import rollout
    projs = {"alpha": make(env, "alpha")}
    _roll(capsys, "ring", "alpha", "1")
    _roll(capsys, "set", "glm_code", "1")
    _roll(capsys, "waves", "glm_work", "alpha")
    _roll(capsys, "set", "glm_work", "auto")
    calls = []

    def judge(p, cfg, now):
        _roll(capsys, "ring", "alpha", "1" if calls else "2")   # each judge call moves alpha's ring
        calls.append(p.name)
        return {"state": "worse", "why": "worse", "n": 12}
    recs = rollout.wave_tick(time.time(), judge, projs)
    assert calls == ["alpha", "alpha"]
    assert [(r["op"], r["flag"], r["project"]) for r in recs] == [("project_rollback", "glm_work", "alpha")], recs

def test_a_rollback_record_carries_both_pass_rates_and_the_baseline_window(env, capsys, tmp_path):
    from ttp import rollout
    _roll(capsys, "waves", "glm_work", "alpha")
    _roll(capsys, "set", "glm_work", "auto")
    projs, now = _wave_projects(tmp_path, "alpha"), time.time()
    v = {"state": "worse", "why": "worse; " + "x" * 400, "n": 25, "glm_pct": 40.0, "base_pct": 60.0,
         "base_window": [now - 86400, now]}
    rollout.wave_tick(now, lambda p, cfg, at: v, projs)
    last = rollout.ledger("glm_work")[-1]
    assert last["op"] == "project_rollback" and len(last["why"]) == 300, "the reason is cut, the numbers are not"
    assert (last["glm_pct"], last["base_pct"], last["base_window"]) == (40.0, 60.0, [now - 86400, now])


def test_each_wave_move_or_rollback_raises_one_event_in_the_project_it_concerns(env, capsys, tmp_path):
    from ttp import rollout
    g = make(env, "gamma")
    projs = {**_wave_projects(tmp_path, "alpha", "delta"), "gamma": g}
    _roll(capsys, "waves", "glm_work", "alpha", "gamma", "delta")
    _roll(capsys, "set", "glm_work", "auto")
    now = time.time()
    states = {"alpha": "ok", "gamma": "ok", "delta": "ok"}
    assert [r["projects"] for r in rollout.wave_tick(now, _judge(states), projs)] == [["gamma"]]
    assert [r["projects"] for r in rollout.wave_tick(now + 3600, _judge(states), projs)] == [["delta"]]
    states["gamma"] = "worse"
    assert [r["op"] for r in rollout.wave_tick(now + 7200, _judge(states), projs)] == ["project_rollback"]
    assert rollout.project_events(g, now) == ["rollout_wave", "rollout_wave"], "wave 2 is not about it"
    assert rollout.project_events(g, now) == [], "reported once"
    texts = [r["text"] for r in g.db.q("SELECT text FROM events WHERE kind='rollout_wave' ORDER BY id")]
    assert "opened wave 1" in texts[0] and "ttp rollout arm glm_work gamma" in texts[1]


def test_status_shows_a_projects_overriding_own_setting_since_it_was_set(env, capsys):
    from ttp import rollout, timefmt
    p = make(env, "alpha")
    p.set_config("route.code_sonnet.glm_share", 0)
    _roll(capsys, "set", "glm_code", "2")
    o = rollout.status()["flags"]["glm_code"]["overrides"]
    assert [(x["project"], x["value"]) for x in o] == [("alpha", 0)]
    assert o[0]["since"] == rollout.override_since(p, "route.code_sonnet.glm_share") and o[0]["since"] <= time.time()
    out = _roll(capsys, "status")[1]
    assert f"in alpha: 0 (own setting; rollout on), overriding the rollout since {timefmt.long(o[0]['since'], p.raw_config())}" in out
    raw = p.read_config()[0]
    raw.setdefault("deslop", {})["enabled"] = True
    p.config_path.write_text(json.dumps(raw))
    _roll(capsys, "set", "deslop", "0")
    assert rollout.status()["flags"]["deslop"]["overrides"][0]["since"] == p.config_path.stat().st_mtime, \
        "no recorded set: project.json's time"
    _roll(capsys, "set", "glm_code", "off")
    assert rollout.status()["flags"]["glm_code"]["overrides"] == [], "only for a flag the user turned on"


def test_an_overriding_own_setting_raises_one_event_a_day(env, capsys):
    from ttp import rollout
    p = make(env, "alpha")
    p.set_config("route.code_sonnet.glm_share", 0)
    now = time.time()
    assert rollout.project_events(p, now) == [], "the flag is off: nothing overridden"
    _roll(capsys, "set", "glm_code", "1")
    assert rollout.project_events(p, now) == ["rollout_override"]
    assert rollout.project_events(p, now + 60) == []
    assert rollout.project_events(p, now + 86400) == ["rollout_override"]
    text = p.db.one("SELECT text FROM events WHERE kind='rollout_override'")["text"]
    assert "route.code_sonnet.glm_share = 0 overrides it" in text and "ttp config alpha" in text


def _ro_task_runs(p, n, failed, ago_h, glm, role="worker", kind="code", routed=_ROUTED):
    """`n` runs ending `ago_h` hours back on one task of `kind`, the first `failed` failed; on GLM (its route
    entry `routed`) or Claude."""
    tid = p.db.add_task("r", "s", kind=kind, tier="standard")
    end = time.time() - ago_h * _RH
    note = json.dumps({"route": routed} if glm else {})
    for i in range(n):
        p.db.x("INSERT INTO runs(task,role,provider,model,status,started,ended,note) VALUES(?,?,?,?,?,?,?,?)",
               (tid, role, "chat" if glm else "claude", "glm-5.3" if glm else "opus",
                "failed" if i < failed else "done", end - 5, end, note))
    return tid


_ARMS = ("glm_code", "glm_work", "glm_device")


def _flag_health(p, flag):
    from ttp import rollout, rollout_health as rh
    now = time.time() + 60
    return rh.signals(p.db, now - 24 * _RH, now, rh.thresholds(None), rollout.FLAGS[flag]["area"], flag)


def test_a_model_route_flag_is_blamed_for_failed_runs_only_on_its_arm(env):
    # cells: failed_runs_off_arm, failed_runs_on_arm, coord_turns
    p = make(env)
    _ro_task_runs(p, 40, 4, 100, glm=False)
    _ro_task_runs(p, 20, 20, 1, glm=False)            # Claude runs fail: the GLM route ran none of them
    for flag in _ARMS + ("glm_coord",):
        got = _flag_health(p, flag)
        assert got["failing"] == [] and got["runs"] == 0, flag
    assert any(s.startswith("failed runs") for s in _flag_health(p, "deslop")["failing"]), "no arm: project-wide"
    _ro_task_runs(p, 20, 20, 1, glm=True)
    for flag in _ARMS:
        got = _flag_health(p, flag)
        assert got["runs"] == 20 and any(s.startswith("failed runs 100% against 10%") for s in got["failing"]), flag
    assert _flag_health(p, "glm_coord")["failing"] == [], "worker runs are not coordinator turns"
    _ro_task_runs(p, 40, 4, 100, glm=False, role="coordinator")
    _ro_task_runs(p, 20, 20, 1, glm=True, role="coordinator")
    assert any(s.startswith("failed runs") for s in _flag_health(p, "glm_coord")["failing"])


def _ro_model_runs(p, model, n, failed, ago_h, served_by=None, tid=None):
    """`n` chat runs on `model` ending `ago_h` hours back, the first `failed` failed; `served_by` is the
    quota alternate the run note's route entry names."""
    tid = tid or p.db.add_task("r", "s", kind="code", tier="standard")
    end = time.time() - ago_h * _RH
    note = json.dumps({"route": {"quota_alt": {"from": "zai-org/GLM-5.3", "until": end + 1, "why": "empty",
                                               "to": served_by}}}) if served_by else json.dumps({"route": _ROUTED})
    for i in range(n):
        p.db.x("INSERT INTO runs(task,role,provider,model,status,started,ended,note) VALUES(?,?,?,?,?,?,?,?)",
               (tid, "worker", "chat", model, "failed" if i < failed else "done", end - 5, end, note))


def test_the_quota_alternate_flag_is_blamed_only_for_runs_the_alternate_served(env):
    # cells: flash_failures_no_rollback, primary_failures_no_rollback, alternate_failures_roll_back, other_flags_unchanged
    p = make(env)
    _ro_task_runs(p, 400, 4, 100, glm=False)                 # the project's baseline: 1% failed
    _ro_model_runs(p, "zai-org/GLM-5.3-Flash", 25, 2, 1)     # 25 runs, 2 failed, none on the alternate
    got = _flag_health(p, "glm_quota_alt")
    assert got["failing"] == [] and got["runs"] == 0, got
    _ro_model_runs(p, "zai-org/GLM-5.3", 25, 25, 1)          # the primary model fails: not the alternate's
    got = _flag_health(p, "glm_quota_alt")
    assert got["failing"] == [] and got["runs"] == 0, got
    for flag in ("glm_code", "glm_work"):                    # the other route flags still judge every GLM run
        got = _flag_health(p, flag)
        assert got["runs"] == 50 and any(s.startswith("failed runs 54% against 1%") for s in got["failing"]), (flag, got)
    _ro_model_runs(p, "qwen/Qwen3.8-27B-fast", 20, 20, 1, served_by="qwen/Qwen3.8-27B-fast")
    got = _flag_health(p, "glm_quota_alt")
    assert got["runs"] == 20 and any(s.startswith("failed runs 100% against ") for s in got["failing"]), got


def test_a_run_that_handed_its_task_on_is_not_a_failed_run_of_the_route(env):
    # cells: handoff_note, bounce_to_opus, plain_failure_counts
    p = make(env)
    _ro_task_runs(p, 400, 4, 100, glm=False)
    tid = p.db.add_task("h", "s", kind="code", tier="standard")
    notes = [{"not_waste": "handoff"}, {"route": {"fallback": "needs_opus"}}, {}]
    for i, note in enumerate(notes * 7):
        _ro_glm_run(p, tid, "failed", 1 + i / 100, note or None)
    got = _flag_health(p, "glm_code")
    assert got["runs"] == 21 and got["failed"] == 7, got   # only the 7 plain failures
    p.db.x("UPDATE runs SET note=? WHERE provider='chat'", (json.dumps({"route": _ROUTED}),))
    assert _flag_health(p, "glm_code")["failed"] == 21, "before: every hand-off counted as failed"


@pytest.mark.parametrize("flag, route, other", [("glm_work", "glm_work", "code_arm"), ("glm_code", "code_arm", "glm_work"),
                                                ("glm_quota_wait", "glm_work", None)])
def test_a_glm_flag_is_blamed_only_for_runs_it_routed(env, flag, route, other):
    # cells: glm_work, glm_code, glm_quota_wait
    p = make(env)
    _ro_task_runs(p, 400, 4, 100, glm=False)                          # the project's baseline: 1% failed
    _ro_task_runs(p, 25, 25, 1, glm=True, routed={})                  # fixed config sent these to GLM: no flag's run
    if other:                                                         # another flag's route took these
        _ro_task_runs(p, 25, 25, 1, glm=True, routed={other: "glm"})
    got = _flag_health(p, flag)
    assert got["failing"] == [] and got["runs"] == 0, got
    _ro_task_runs(p, 20, 20, 1, glm=True, routed={route: "glm"})
    got = _flag_health(p, flag)
    assert got["runs"] == 20 and any(s.startswith("failed runs 100% against ") for s in got["failing"]), got


def test_a_glm_flags_baseline_is_the_work_that_ran_off_glm(env):
    # cells: unrouted_glm_failures_in_the_baseline
    p = make(env)
    _ro_task_runs(p, 400, 4, 100, glm=False)                          # baseline: 1% failed
    _ro_task_runs(p, 400, 400, 100, glm=True, routed={})              # fixed-config GLM runs, all failed: not the baseline
    _ro_task_runs(p, 20, 4, 1, glm=True, routed={"glm_work": "glm"})  # the flag's own: 20% failed
    got = _flag_health(p, "glm_work")
    assert any(s.startswith("failed runs 20% against 1%") for s in got["failing"]), got


def test_a_revert_counts_against_the_quota_alternate_only_when_the_alternate_ran_the_change(env):
    # cells: flash_run_not_the_alternates, alternate_run_is
    from ttp import rollout_health as rh
    p = make(env)
    flash, alt = (p.db.add_task("c", "s", kind="code") for _ in range(2))
    for tid, model, by in ((flash, "zai-org/GLM-5.3-Flash", None), (alt, "qwen/Qwen3.8-27B-fast", "qwen/Qwen3.8-27B-fast")):
        _ro_model_runs(p, model, 1, 0, 1, by, tid)
    assert not rh._by_arm(p.db, f"Revert #1 ttp/t{flash}-x", "glm_quota_alt")
    assert rh._by_arm(p.db, f"Revert #1 ttp/t{alt}-x", "glm_quota_alt")
    assert rh._by_arm(p.db, f"Revert #1 ttp/t{flash}-x", "glm_code")


def test_a_model_route_flag_is_blamed_for_landings_only_when_its_arm_ran_the_task(env):
    # cells: landings_off_arm, landings_on_arm
    p = make(env)

    def landed(took_h, cost, ago_h, glm):
        _ro_landed(p, took_h, cost, ago_h)
        tid = p.db.one("SELECT MAX(id) id FROM tasks")["id"]
        p.db.x("INSERT INTO runs(task,role,provider,model,status,started,ended,note) VALUES(?,?,?,?,?,?,?,?)",
               (tid, "worker", "chat" if glm else "claude", "glm-5.3" if glm else "opus", "done", 1, 2,
                json.dumps({"route": _ROUTED})))
    for i in range(20):
        landed(1, 2.0, 100 + i, glm=False)
        landed(3, 9.0, 1 + i / 10, glm=False)          # slow and dear, all on Claude
    for flag in _ARMS + ("glm_coord",):
        assert not [s for s in _flag_health(p, flag)["failing"] if "landing" in s], flag
    assert len([s for s in _flag_health(p, "deslop")["failing"] if "landing" in s]) == 2, "no arm: project-wide"
    for i in range(20):
        landed(3, 9.0, 1 + i / 10, glm=True)
    for flag in _ARMS:
        failing = _flag_health(p, flag)["failing"]
        assert any("median time to land 3.0 h against 1.0 h" in s for s in failing), flag
        assert any("cost per landing $9.00 against $2.00" in s for s in failing), flag


def test_a_stuck_task_counts_against_a_glm_flag_only_when_its_own_glm_run_stalled(env):
    # cells: stuck_off_arm, stuck_on_arm, stuck_batch_member
    import json
    from ttp import batchrun
    p = make(env)
    stale = time.time() - 3 * _RH

    def stuck(*glm):
        tid = p.db.add_task("s", "s", kind="code")
        for i, g in enumerate(glm):
            p.db.x("INSERT INTO runs(task,role,provider,model,status,started,ended,note) VALUES(?,?,?,?,?,?,?,?)",
                   (tid, "worker", "chat" if g else "claude", "glm-5.3" if g else "opus",
                    "fallback" if g else "done", stale - 100 + i, stale - 50 + i, json.dumps({"route": _ROUTED})))
        p.db.x("UPDATE tasks SET status='running', updated=? WHERE id=?", (stale, tid))
        return tid
    bounced = stuck(True, False)                       # a GLM run bounced to Claude, which ran last
    for flag in _ARMS + ("glm_coord",):
        got = _flag_health(p, flag)
        assert got["failing"] == [] and got["reported"] == [f"#{bounced}"], flag
    assert any(f"#{bounced}" in s for s in _flag_health(p, "deslop")["failing"]), "no arm: project-wide"
    own = stuck(False, True)                           # its own GLM run was the last one
    for flag in _ARMS:
        got = _flag_health(p, flag)
        assert any(f"#{own}" in s for s in got["failing"]) and got["reported"] == [f"#{bounced}"], flag
    assert not _flag_health(p, "glm_coord")["failing"], "a coordinator-turn arm runs no task"
    lead = p.db.add_task("lead", "s", kind="code", status="queued")
    p.db.x("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"status": "waiting"}), lead))
    p.db.set_kv(batchrun.KV + str(lead), {"id": f"b{lead}", "lead": lead, "members": [bounced, own]})
    for flag in _ARMS + ("glm_coord", "deslop", "coord_wake_settle"):
        got = _flag_health(p, flag)
        assert not any("no run and no change" in s for s in got["failing"]) and got["reported"] == [], \
            f"{flag}: a task waiting in a live batch is not stuck"


@pytest.mark.parametrize("flag", ["glm_code", "glm_work", "glm_device", "glm_coord", "glm_probes", "glm_quota_alt",
                                  "glm_quota_wait", "eta_history", "deslop", "coord_wake_settle", "worker_cpu_ceiling", "pyaudit", "copy_lane",
                                  "inline_review"])
def test_every_flag_s_health_watch_switches_off_only_its_own_project(env, flag):
    # cells: glm_code, glm_work, glm_device, glm_coord, glm_probes, glm_quota_alt, glm_quota_wait, eta_history, deslop,
    # coord_wake_settle, worker_cpu_ceiling, pyaudit, copy_lane, inline_review
    from ttp import rollout
    assert set(rollout.FLAGS) == {"glm_code", "glm_work", "glm_device", "glm_coord", "glm_probes", "glm_quota_alt",
                                  "glm_quota_wait", "eta_history", "deslop", "coord_wake_settle", "worker_cpu_ceiling", "pyaudit", "copy_lane",
                                  "inline_review"}, \
        "a new flag gets a cell here"
    p, d = _watch(env)
    rollout.set_ring(p.name, "1")
    rollout.set_ring("other", "1")
    _ro_flag(flag, 1, 3)
    role = "coordinator" if flag == "glm_coord" else "worker"
    _ro_task_runs(p, 40, 4, 100, glm=False, role=role)
    _ro_task_runs(p, 40, 4, 100, glm=True, role=role)
    _ro_task_runs(p, 20, 20, 1, glm=True, role=role)
    if flag == "glm_quota_alt":   # its runs are the ones an alternate served
        p.db.x("UPDATE runs SET note=? WHERE provider='chat'", (json.dumps({"route": {"quota_alt": {"to": "alt"}}}),))
    if rollout.FLAGS[flag].get("shadow"):
        assert d.rollout_watch() == [] and rollout.on(flag, p.name), "a shadow flag changes no run: never switched off"
        return
    assert d.rollout_watch() == [flag]
    assert rollout.level(flag) == 1 and rollout.frozen(flag) is None
    assert not rollout.on(flag, p.name) and rollout.on(flag, "other")
    assert [r["kind"] for r in rollout.ledger(flag)][-1] == "project_rollback"


def test_the_coordinator_digest_shows_flag_states_and_a_rearm_since_the_last_wake(env, monkeypatch, capsys):
    from ttp import rollout
    p = make(env)
    monkeypatch.setattr(rollout, "local_projects", lambda: {p.name: p})   # never the host's real registry
    last_wake = time.time() - 5
    got = rollout.digest_lines(p, last_wake)
    assert got[0] == rollout.DIGEST_HEADER and len(got) == 3 and "GLM share" in got[2], \
        "nothing changed: the state line and the GLM share line"
    assert "glm_device: off" in got[1] and "glm_code: off" in got[1]
    # The wave gate rolls the project back for the flag, then the user re-arms it from the terminal.
    rollout.stop_project("glm_device", p.name, "a step GLM took on its own")
    assert _roll(capsys, "arm", "glm_device", p.name, "--reason", "repro passed")[0] == 0
    _roll(capsys, "set", "glm_code", "2")
    got = rollout.digest_lines(p, last_wake)   # the next wake
    text = "\n".join(got)
    assert "glm_device rolled back for this project by daemon at" in text
    assert "glm_device re-armed for this project by the user at" in text
    assert "glm_code set to 2" in text
    assert not any("eta_history" in line for line in got[2:]), "older entries stay out"
    # The next wake again: only newer moves show.
    aged = [l for l in rollout.digest_lines(p, time.time()) if "GLM share" not in l]   # the share line's window moves
    assert aged == [got[0], got[1]], "its change lines age out"
    # The coordinator's digest itself carries the section.
    from ttp import coordinator as coord
    secs = dict(coord.digest_parts(p, {}, [], [])[0])
    assert "re-armed for this project" in secs["rollout"], "the section reaches the coordinator"


def test_a_task_held_only_for_a_release_flag_wakes_when_the_flag_is_armed(env, monkeypatch, capsys):
    from ttp import daemon as dmod, rollout
    from ttp.daemon import Daemon
    p = make(env)
    monkeypatch.setattr(dmod, "PROBE_EVERY_S", 0)
    _roll(capsys, "set", "glm_device", "2")   # the flag is on for the project until its own rollback
    rollout.stop_project("glm_device", p.name, "a step GLM took on its own")
    tid = p.db.add_task("GLM device work", "s", kind="work", origin="user")
    hand = {"status": "waiting", "summary": "held only while the glm_device flag is off for this project",
            "waiting_for": "the glm_device flag", "retry_after_s": 3600,
            "retry_when": "ttp rollout on glm_device"}
    p.db.update_task(tid, status="queued", not_before=time.time() + 3600, result=json.dumps(hand))

    def cycle():
        _settle_deferred(d, tid)
        return p.db.task(tid)

    d = Daemon(p.base)
    task = cycle()
    assert task["not_before"] > time.time() and d._probe_rc[tid][0] == 1, "the flag is off: it stays held"
    assert _roll(capsys, "arm", "glm_device", p.name)[0] == 0   # the user re-arms, no note sent
    task = cycle()
    woke = json.loads(task["result"])
    assert woke.get("woke") == "probe passed" and task["not_before"] <= time.time(), "woken by the flag alone"
    assert task["status"] == "queued", "dispatched with no coordinator turn"


def test_rollout_on_for_a_project_that_does_not_exist_is_a_broken_probe(env, capsys, monkeypatch):
    """`ttp rollout on FLAG PROJECT` with a PROJECT that does not exist must not fall back to the
    current project's flag: a typo in the name is a broken probe (exit 2), not a wrong answer."""
    p = make(env)
    _roll(capsys, "set", "glm_device", "2")   # the flag is on, so a probe for it would pass
    monkeypatch.chdir(p.root)   # with no name the probe would read this project
    code, out = _roll(capsys, "on", "glm_device", "no-such-project")
    assert code == 2 and "no project no-such-project" in out, "a typo in the project name"
    code, out = _roll(capsys, "on", "glm_device", p.name)
    assert code == 0 and p.name in out, "the named project's flag is still read"


def test_arm_restores_the_level_the_flag_had_before_the_rollback(env, capsys):
    """`arm` alone puts a rolled-back flag back at the level the rollback took it from: one command,
    no `set` after it."""
    from ttp import rollout
    _roll(capsys, "ring", "canary", "1")
    _roll(capsys, "set", "glm_code", "1")
    rollout.rollback("glm_code", "failed runs up", "daemon:canary")
    assert rollout.level("glm_code") == rollout.OFF and rollout.frozen("glm_code")
    code, out = _roll(capsys, "arm", "glm_code")
    assert code == 0 and "re-armed at 1, its level before the rollback" in out
    assert rollout.level("glm_code") == 1 and rollout.frozen("glm_code") is None
    assert rollout.on("glm_code", "canary") and not rollout.on("glm_code", "everyone")
    last = rollout.ledger("glm_code")[-1]
    assert last["kind"] == "arm" and last["to"] == 1


def test_arm_leaves_in_force_a_hand_set_level_or_off_for_auto_without_waves(env, capsys):
    """The level `arm` leaves in force, printed and ledgered (so the digest's change line names it too):
    a level set by hand after the rollback wins over the restored one, and auto restored onto no waves
    leaves the flag off."""
    from ttp import rollout
    from ttp import project
    _roll(capsys, "set", "deslop", "1")
    rollout.rollback("deslop", "failed runs up", "daemon:x")
    project.set_account_setting("rollout.flags", {"deslop": 2})   # a hand set while frozen: it wins
    code, out = _roll(capsys, "arm", "deslop")
    assert code == 0 and "re-armed at 2, the level set by hand" in out, "the hand-set level, not the restored 1"
    assert rollout.level("deslop") == 2 and rollout.frozen("deslop") is None
    last = rollout.ledger("deslop")[-1]
    assert last["kind"] == "arm" and last["to"] == 2
    _roll(capsys, "waves", "glm_code", "alpha,beta")
    _roll(capsys, "set", "glm_code", "auto")
    rollout.rollback("glm_code", "failed runs up", "daemon:x")
    _roll(capsys, "waves", "glm_code", "clear")   # auto restored onto no waves would turn nothing on
    assert "re-armed (off)" in _roll(capsys, "arm", "glm_code")[1]
    last = rollout.ledger("glm_code")[-1]
    assert last["kind"] == "arm" and last["to"] == rollout.OFF
    assert rollout.level("glm_code") == rollout.OFF


def test_arm_with_a_project_restores_only_that_project(env, capsys):
    """`arm FLAG PROJECT` clears that project's own rollback and no other project's: the flag is on
    for it again, the others stay as they were."""
    from ttp import rollout
    p = make(env)
    _roll(capsys, "set", "glm_device", "2")
    assert rollout.stop_project("glm_device", "alpha", "a step GLM took on its own")
    assert rollout.stop_project("glm_device", p.name, "another step")
    code, out = _roll(capsys, "arm", "glm_device", "alpha")
    assert code == 0 and "re-armed in alpha" in out and "on for it again" in out
    assert rollout.on("glm_device", "alpha"), "the project is back at its pre-rollback state"
    assert not rollout.on("glm_device", p.name), "the other rolled-back project stays rolled back"
    assert p.name in rollout.rolled_back("glm_device") and "alpha" not in rollout.rolled_back("glm_device")


def _rearm_setup(env, monkeypatch):
    """A fix task landed on the push branch, and a second project that runs a release built from it:
    what a run's re-arm checks. Returns (project, target, fix task, landed head)."""
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    target = _second_project(env, "rearmed")
    fix = p.db.add_task("the fix", "s", kind="code", status="done", branch="ttp/t9-fix")
    _commit(repo, "fix.txt", "the fix\n")
    _git_out(repo, "push", "-q", "origin", "HEAD:proj")
    head = _git_out(repo, "rev-parse", "HEAD")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, pushed_sha, created, updated) "
           "VALUES(?,?,?,?,?,?,?,?,?)", (fix, "ttp/t9-fix", head, "origin/proj", "landed", head, head, now, now))
    return p, target, fix, head, _git_out(p.root, "rev-parse", head + "^")


def _rearm_runs(target, status):
    """A run of `target` whose hand-off says `status`, as its runs folder holds it."""
    (target.runs / "7").mkdir(parents=True, exist_ok=True)
    res = target.runs / "7" / "result.json"
    res.write_text(json.dumps({"status": status, "summary": "the replay"}))
    # Finished after the rollback: a file's time comes from a coarser clock than time.time() and can read a
    # few milliseconds before a rollback recorded just ahead of it, so it is set rather than left to the write.
    after = time.time() + 1
    os.utime(res, (after, after))
    return "7"


def _rearm_daemon(target, commit, ticked=True):
    """The target's daemon runs `commit`: its heartbeat carries a verified receipt naming it, its
    daemon record names the live pid identity.probe looks for, and (`ticked`) it completed a tick."""
    from ttp import identity
    from ttp.project import hostname
    pid = os.getpid()
    (target.state / "heartbeat").write_text(json.dumps({"pid": pid, "receipt": {
        "pid": pid, "version": "0.0.1", "commit": commit, "provenance": "verified", "instance": "i1"}}))
    target.db.set_kv("daemon", {"pid": pid, "host": hostname()})
    tick = target.state / identity.TICK_FILE
    tick.write_text(json.dumps({"instance": "i1"})) if ticked else tick.unlink(missing_ok=True)


def test_a_run_rearm_is_refused_without_the_setting_the_evidence_or_a_deployed_fix(env, monkeypatch, capsys):
    """A run's `arm FLAG PROJECT` needs the account setting on, a fix that landed and is deployed, and
    a replay that passed; each missing piece refuses with its own reason and nothing is re-armed."""
    from ttp import project, rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    _roll(capsys, "set", "glm_device", "2")
    rollout.stop_project("glm_device", target.name, "a step GLM took on its own")
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    monkeypatch.setenv("TTP_RUN_ID", "55")
    monkeypatch.setenv("TTP_TASK", "77")
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", _rearm_runs(target, "done"))
    assert code == 2 and "rollout.run_rearm is off" in out, "the setting is off by default"
    project.set_account_setting("rollout.run_rearm", True)
    code, out = _roll(capsys, "arm", "glm_device", target.name)
    assert code == 2 and "carries its evidence" in out, "no --fix and --replay"
    never = p.db.add_task("a change that never landed", "s", status="done")
    path = env["tmp"] / "replay.json"
    path.write_text(json.dumps({"status": "done", "summary": "the replay"}))
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(never), "--replay", "7")
    assert code == 2 and "is not on the push branch" in out, "the named fix task never landed"
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", "7")
    assert code == 2 and "cannot tell what" in out and "runs" in out, "no verified running receipt names what the target runs"
    _rearm_daemon(target, older)
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", "7")
    assert code == 2 and "which does not contain fix task" in out, "what the target runs holds no fix"
    _rearm_daemon(target, head)
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", "8")
    assert code == 2 and "names neither a result file nor a run" in out, "no such run of the target"
    old = time.time() - 3600
    os.utime(path, (old, old))
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", str(path))
    assert code == 2 and "finished before the rollback" in out, "a replay from before the rollback answers nothing"
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix),
                      "--replay", _rearm_runs(target, "failed"))
    assert code == 2 and "did not pass" in out, "a failing replay is no evidence"
    path.write_text("not a result record")
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", str(path))
    assert code == 2 and "is not a result record" in out, "an unreadable path is no evidence"
    code, out = _roll(capsys, "arm", "glm_device", "unknown-project", "--fix", str(fix), "--replay", "7")
    assert code == 2 and "is not rolled back" in out, "a healthy project has nothing to re-arm"
    assert target.name in rollout.rolled_back("glm_device"), "nothing was re-armed"


def test_a_run_rearm_reads_the_running_daemon_not_the_files_on_disk(env, monkeypatch, capsys):
    """A re-arm reads the fix's deployment from the target daemon's verified receipt, as `ttp
    deployed` does: files an upgrade merged but the daemon has not restarted onto do not count."""
    from ttp import project, rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    _roll(capsys, "set", "glm_device", "2")
    rollout.stop_project("glm_device", target.name, "a step GLM took on its own")
    project.set_account_setting("rollout.run_rearm", True)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    monkeypatch.setenv("TTP_RUN_ID", "55")
    monkeypatch.setenv("TTP_TASK", "77")
    (target.harness / "runtime" / "ttp" / "SOURCE_COMMIT").write_text(head)   # the files hold the fix
    _rearm_daemon(target, older)   # ... while the daemon still runs the release before it
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix),
                      "--replay", _rearm_runs(target, "done"))
    assert code == 2 and "does not contain fix task" in out, "the files cannot answer for the running daemon"
    _rearm_daemon(target, head, ticked=False)   # restarted onto the fix, no completed tick yet
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix),
                      "--replay", _rearm_runs(target, "done"))
    assert code == 2 and "has not completed a tick" in out, "a restart counts once its daemon completed a tick"


def test_a_run_re_arms_one_project_on_evidence_and_records_it_in_the_ledger(env, monkeypatch, capsys):
    """With the setting on and every check passing, a run's `arm FLAG PROJECT --fix --replay` re-arms
    that one project, records who armed it and the evidence in the ledger, and status shows it."""
    from ttp import project, rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    _roll(capsys, "set", "glm_device", "2")
    rollout.stop_project("glm_device", target.name, "a step GLM took on its own")
    assert not rollout.on("glm_device", target.name)
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(target, head)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    monkeypatch.setenv("TTP_RUN_ID", "55")
    monkeypatch.setenv("TTP_TASK", "77")
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix),
                      "--replay", _rearm_runs(target, "done"), "--reason", "fix landed and its replay passed")
    assert code == 0 and "re-armed in " + target.name in out and "on for it again" in out
    assert rollout.on("glm_device", target.name) and target.name not in rollout.rolled_back("glm_device")
    rec = rollout.ledger("glm_device")[-1]
    assert (rec["op"], rec["project"], rec["by"]) == ("project_arm", target.name, "run")
    assert (rec["run"], rec["run_task"], rec["fix"]) == ("55", "77", fix)
    assert rec["deployed"] == head and rec["replay"] == "7" and rec["run_project"] == str(p.base)
    assert rec["replay_file"] == str(target.runs / "7" / "result.json"), "the ledger names the file it read"
    code, out = _roll(capsys, "status")
    assert code == 0 and f"last re-armed in {target.name} by a run: fix #{fix}" in out and "replay 7" in out


def test_a_run_rearms_on_a_fix_another_project_landed_once_its_build_holds_it(env, monkeypatch, capsys):
    """A run in the rolled-back project names a fix task of another project registered here as PROJECT:TASK:
    it arms once that task's landing is in the build the project runs, refuses naming what is missing
    before, and the ledger records the form used."""
    from ttp import project, rollout
    from ttp.project import register
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    register("fixer", {"host": "testhost", "dir": str(p.root)})
    _roll(capsys, "set", "glm_device", "2")
    rollout.stop_project("glm_device", target.name, "a step GLM took on its own")
    project.set_account_setting("rollout.run_rearm", True)
    monkeypatch.setenv("TTP_PROJECT", str(target.base))
    monkeypatch.chdir(target.root)
    monkeypatch.setenv("TTP_RUN_DIR", str(target.state / "runs" / "55"))
    monkeypatch.setenv("TTP_RUN_ID", "55")
    replay = _rearm_runs(target, "done")
    for bad, why in (("nowhere:1", "fix project nowhere is not registered"),
                     ("fixer:x", "--fix takes TASK or PROJECT:TASK"),
                     (f"fixer:{fix + 99}", "is not on the push branch")):
        code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", bad, "--replay", replay)
        assert code == 2 and why in out, bad
    _rearm_daemon(target, older)
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", f"fixer:{fix}", "--replay", replay)
    assert code == 2 and f"runs {older[:12]}, which does not contain fix task #fixer:{fix}" in out
    _rearm_daemon(target, head)
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", f"fixer:{fix}", "--replay", replay)
    assert code == 0 and "re-armed in " + target.name in out, out
    rec = rollout.ledger("glm_device")[-1]
    assert (rec["op"], rec["fix"], rec["deployed"]) == ("project_arm", f"fixer:{fix}", head)

def _rearm_tt_run(target, run_id, model, started=None):
    """An ended TT-model run of the re-armed project, on the fake model `model`."""
    d = target.runs / str(run_id)
    d.mkdir(parents=True, exist_ok=True)
    at = started if started is not None else time.time() - 60
    target.db.x("INSERT INTO runs(id,role,provider,model,status,started,ended,dir) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, "worker", "chat", model, "ok", at, at + 1, str(d)))


def test_a_rearm_replay_must_use_a_model_that_served_recent_tt_runs(env, monkeypatch, capsys):
    """With five recent TT runs, a replay on an unused model is refused with the live models and counts;
    a replay on one of them passes, and below five runs the check is skipped and the arm says so."""
    from ttp import project, rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    _roll(capsys, "set", "glm_device", "2")
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(target, head)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))

    for run_id, model in enumerate(("model-b", "model-b", "model-c", "model-c", "model-c"), 100):
        _rearm_tt_run(target, run_id, model)
    replay = _rearm_runs(target, "done")
    _rearm_tt_run(target, int(replay), "model-a")
    rollout.stop_project("glm_device", target.name, "a quality regression")
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", replay)
    assert code == 2 and "model-a served none" in out
    assert "model-b (2)" in out and "model-c (3)" in out
    assert target.name in rollout.rolled_back("glm_device")

    served_b = json.dumps({"model_used": "model-b"})
    target.db.x("UPDATE runs SET note=? WHERE id=?", (served_b, int(replay)))
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", replay)
    assert code == 0 and "re-armed in " + target.name in out
    assert target.name not in rollout.rolled_back("glm_device")

    _rearm_tt_run(p, 808, "model-a")
    _rearm_tt_run(target, 808, "model-b")   # a same-id target row must not supply the replay's model
    p.db.x("UPDATE runs SET provider='claude' WHERE id=808")
    replay_in_p = p.runs / "808" / "result.json"
    replay_in_p.write_text(json.dumps({"status": "done", "summary": "the replay"}))
    rollout.stop_project("glm_device", target.name, "another quality regression")
    after = time.time() + 1
    os.utime(replay_in_p, (after, after))
    args = ("arm", "glm_device", target.name, "--fix", str(fix), "--replay", str(replay_in_p))
    code, out = _roll(capsys, *args)
    assert code == 2 and "model-a served none" in out
    assert "6 recent TT-model runs" in out and "model-b (3)" in out and "model-c (3)" in out
    p.db.x("UPDATE runs SET note=? WHERE id=808", (json.dumps({"model_used": "model-b"}),))
    code, out = _roll(capsys, *args)
    assert code == 0 and "re-armed in " + target.name in out

    target.db.x("DELETE FROM runs WHERE id>=100")
    for run_id, model in enumerate(("model-b", "model-c", "model-c"), 100):
        _rearm_tt_run(target, run_id, model)
    replay = _rearm_runs(target, "done")
    rollout.stop_project("glm_device", target.name, "another quality regression")
    code, out = _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", replay)
    skip = "recent TT-model check skipped: 3 runs in the last 2 days (need 5)"
    assert code == 0 and skip in out
    assert target.name not in rollout.rolled_back("glm_device")
    assert rollout.ledger("glm_device")[-1]["model_check"] == skip

    boundary_now = time.time()
    _rearm_tt_run(target, 200, "model-a", boundary_now - rollout.REARM_LOOKBACK_S)
    _rearm_tt_run(target, 201, "model-b", boundary_now - rollout.REARM_LOOKBACK_S - 1)
    monkeypatch.setattr(rollout.time, "time", lambda: boundary_now)
    why, note = rollout.rearm_replay_model(target, p, str(target.runs / replay / "result.json"))
    assert not why and "skipped: 4 runs" in note


@pytest.mark.parametrize("flag", ["glm_work", "glm_code"])
def test_a_main_route_rearm_accepts_its_configured_model_when_alternates_served_recent_runs(
        env, monkeypatch, capsys, flag):
    from ttp import project, rollout
    p, target, fix, head, _ = _rearm_setup(env, monkeypatch)
    main, alternate = "glm-main", "alternate-model"
    setting = "route.glm_work" if flag == "glm_work" else "route.code_sonnet.glm"
    target.set_config(setting, {"model": main})
    if flag == "glm_work":
        target.set_config("route.glm_work.on", True)
    else:
        target.set_config("route.code_sonnet.glm_share", 1)
    _roll(capsys, "set", flag, "2")
    _roll(capsys, "set", "glm_quota_alt", "2")
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(target, head)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    for run_id in range(100, 105):
        _rearm_tt_run(target, run_id, alternate)
        note = {"route": {"quota_alt": {"from": main, "to": alternate}}}
        target.db.x("UPDATE runs SET note=? WHERE id=?", (json.dumps(note), run_id))
    replay = _rearm_runs(target, "done")
    res = target.runs / replay / "result.json"

    def attempt(model):
        res.write_text(json.dumps({"status": "done", "summary": "the replay", "replay_model": model}))
        after = time.time() + 1
        os.utime(res, (after, after))
        rollout.stop_project(flag, target.name, "a quality regression")
        return _roll(capsys, "arm", flag, target.name, "--fix", str(fix), "--replay", replay)

    code, out = attempt("glm-stale")
    assert code == 2 and "configured to serve" in out, "an owned setting does not hide the project rollback"
    code, out = attempt(main)
    assert code == 0, out
    res.write_text(json.dumps({"status": "done", "summary": "the replay", "replay_model": "glm-stale"}))
    why, note = rollout.rearm_replay_model(target, p, str(res), flag=flag)
    assert not why and note.startswith("recent TT-model check skipped: 0 runs"), \
        "an enabled route keeps the small-sample rule instead of the rolled-back configured-model fallback"
    code, out = attempt("glm-stale")
    assert code == 2 and "configured to serve" in out and target.name in rollout.rolled_back(flag)

    target.set_config(setting, {"model": ""})
    code, out = attempt(main)
    assert code == 2 and "no model configured" in out and target.name in rollout.rolled_back(flag)
    target.set_config(setting, {"model": main})
    route_key = "glm_work" if flag == "glm_work" else "code_arm"
    for run_id in range(200, 205):
        _rearm_tt_run(target, run_id, main)
        target.db.x("UPDATE runs SET note=? WHERE id=?",
                    (json.dumps({"route": {route_key: "glm"}}), run_id))
    code, out = attempt(main)
    assert code == 0, out
    code, out = attempt("glm-stale")
    assert code == 2 and "5 recent TT-model runs" in out and "glm-main (5)" in out, out
    assert "alternate-model" not in out


def _rearm_declared_setup(env, monkeypatch, capsys):
    """A rollback of glm_device in `target`, five recent TT runs on model-b and model-c, a replay run driven
    by model-a: (project, target, fix, the replay run's result.json)."""
    from ttp import project, rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    _roll(capsys, "set", "glm_device", "2")
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(target, head)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    for run_id, model in enumerate(("model-b", "model-b", "model-c", "model-c", "model-c"), 100):
        _rearm_tt_run(target, run_id, model)
    replay = _rearm_runs(target, "done")
    _rearm_tt_run(target, int(replay), "model-a")
    rollout.stop_project("glm_device", target.name, "a quality regression")
    return p, target, fix, target.runs / replay / "result.json"


def _rearm_with(capsys, target, fix, path):
    return _roll(capsys, "arm", "glm_device", target.name, "--fix", str(fix), "--replay", str(path))


def test_a_rearm_replay_judges_the_model_a_result_declares_not_the_run_that_drove_it(env, monkeypatch, capsys):
    from ttp import rollout
    p, target, fix, res = _rearm_declared_setup(env, monkeypatch, capsys)
    code, out = _rearm_with(capsys, target, fix, res)
    assert code == 2 and "model-a served none" in out, "nothing declared: the driving run's model decides"
    for model, ok in (("model-z", False), ("model-b", True)):
        res.write_text(json.dumps({"status": "done", "summary": "the replay", "replay_model": model}))
        after = time.time() + 1
        os.utime(res, (after, after))
        code, out = _rearm_with(capsys, target, fix, res)
        assert (code == 0) is ok, out
        assert ok or f"replay model {model} served none" in out
    assert target.name not in rollout.rolled_back("glm_device")


def _rearm_member_setup(env, monkeypatch, replay_model="model-a"):
    """glm_quota_alt's alternate model-a rolled back in `target` alone (its `PROJECT:MODEL` member key), the
    fix deployed there and a replay run declaring `replay_model`: (target, fix, member key, replay run id)."""
    from ttp import project, rollout
    p, target, fix, head, _ = _rearm_setup(env, monkeypatch)
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(target, head)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    member = f"{target.name}:model-a"
    rollout.stop_project("glm_quota_alt", member, "the alternate failed its quota runs")
    replay = _rearm_runs(target, "done")
    res = target.runs / replay / "result.json"
    res.write_text(json.dumps({"status": "done", "summary": "the replay", "replay_model": replay_model}))
    after = time.time() + 1
    os.utime(res, (after, after))
    return target, fix, member, replay


def test_a_run_re_arms_one_rolled_back_alternate_by_its_member_key(env, monkeypatch, capsys):
    from ttp import rollout
    target, fix, member, replay = _rearm_member_setup(env, monkeypatch)
    code, out = _roll(capsys, "arm", "glm_quota_alt", member, "--fix", str(fix), "--replay", replay)
    assert code == 0 and f"re-armed in {target.name}: alternate model-a is used there again" in out, out
    assert "recent TT-model check skipped: 0 runs" in out, "the member arm prints the check it skipped"
    assert member not in rollout.rolled_back("glm_quota_alt")
    rec = rollout.ledger("glm_quota_alt")[-1]
    assert (rec["op"], rec["project"], rec["model"], rec["by"]) == ("project_arm", target.name, "model-a", "run")
    assert rec["fix"] == fix and rec["replay"] == replay


def test_a_member_rearm_is_refused_for_an_alternate_that_is_not_rolled_back(env, monkeypatch, capsys):
    from ttp import rollout
    target, fix, member, replay = _rearm_member_setup(env, monkeypatch)
    other = f"{target.name}:model-b"
    code, out = _roll(capsys, "arm", "glm_quota_alt", other, "--fix", str(fix), "--replay", replay)
    assert code == 2 and f"{other} is not rolled back for glm_quota_alt" in out
    assert member in rollout.rolled_back("glm_quota_alt")
    code, out = _roll(capsys, "arm", "glm_quota_alt", member, "--fix", str(fix), "--replay", replay)
    assert code == 0 and member not in rollout.rolled_back("glm_quota_alt"), "the rolled-back member re-arms"


def test_a_member_rearm_is_refused_when_its_project_is_not_registered(env, monkeypatch, capsys):
    from ttp import rollout
    target, fix, member, replay = _rearm_member_setup(env, monkeypatch)
    rollout.stop_project("glm_quota_alt", "unknown:model-a", "the alternate failed its quota runs")
    code, out = _roll(capsys, "arm", "glm_quota_alt", "unknown:model-a", "--fix", str(fix), "--replay", replay)
    assert code == 2 and "unknown is not registered on this machine" in out, out
    assert "unknown:model-a" in rollout.rolled_back("glm_quota_alt")


def test_a_member_rearm_is_refused_when_the_replay_used_another_model(env, monkeypatch, capsys):
    from ttp import rollout
    target, fix, member, replay = _rearm_member_setup(env, monkeypatch, replay_model="model-b")
    code, out = _roll(capsys, "arm", "glm_quota_alt", member, "--fix", str(fix), "--replay", replay)
    assert code == 2 and "replay model model-b is not the alternate model-a being re-armed" in out, out
    assert member in rollout.rolled_back("glm_quota_alt")


def test_a_project_key_rearm_of_a_model_flag_is_unchanged_beside_a_member_rollback(env, monkeypatch, capsys):
    """A project key re-arms the project alone, whatever model its replay used; its rolled-back alternate
    stays rolled back until its own member key re-arms it."""
    from ttp import rollout
    target, fix, member, replay = _rearm_member_setup(env, monkeypatch, replay_model="model-b")
    rollout.stop_project("glm_quota_alt", target.name, "quota runs failed")
    code, out = _roll(capsys, "arm", "glm_quota_alt", target.name, "--fix", str(fix), "--replay", replay)
    assert code == 0 and f"re-armed in {target.name}:" in out and "alternate" not in out, out
    assert target.name not in rollout.rolled_back("glm_quota_alt") and member in rollout.rolled_back("glm_quota_alt")
    res = target.runs / replay / "result.json"
    res.write_text(json.dumps({"status": "done", "summary": "the replay", "replay_model": "model-a"}))
    after = time.time() + 1
    os.utime(res, (after, after))
    code, out = _roll(capsys, "arm", "glm_quota_alt", member, "--fix", str(fix), "--replay", replay)
    assert code == 0 and member not in rollout.rolled_back("glm_quota_alt"), out


def _rearm_checked_run(q, run_id, task, head, passed=True, result="done", foreground=False):
    """Run `run_id` of project `q` for `task`: its hand-off says `result` and, unless `head` is None, its
    `ttp checks` on `head` exited 0 (`passed`) or 1, detached (checks.rc) or, with `foreground`, in the
    foreground (an ended checks.running and no checks.rc). Returns its result.json path."""
    d = q.runs / str(run_id)
    d.mkdir(parents=True, exist_ok=True)
    at = time.time() + 1    # ended after the rollback it answers
    q.db.x("INSERT INTO runs(id,task,role,provider,model,status,started,ended,dir) VALUES(?,?,?,?,?,?,?,?,?)",
           (run_id, task, "worker", "claude", "model-a", "ok", at - 1, at, str(d)))
    if head is not None:
        if foreground:
            (d / "checks.running").write_text(json.dumps({"pid": 4242, "detached": False, "since": at - 1,
                                                          "ended": at, "rc": 0 if passed else 1}))
        else:
            (d / "checks.rc").write_text("0" if passed else "1")
        (d / "checks.json").write_text(json.dumps({"head": head, "passed": passed, "purpose": "candidate",
                                                   "ts": at}))
    res = d / "result.json"
    res.write_text(json.dumps({"status": result, "summary": "the fix"}))
    os.utime(res, (at, at))
    return res


def test_a_flag_routing_no_model_rearms_on_passed_checks_of_a_head_holding_the_fix(env, monkeypatch, capsys):
    """A flag whose registry entry routes no work to a model re-arms on a replay whose `ttp checks` passed
    on a head holding the fix (the fix task's own checks, read from its earlier run when the replay run
    has none, and a rebased landing counts); failed checks and a head without the fix are refused. A flag
    that routes work to a model still needs the replay's model to have served recent runs."""
    from ttp import project, rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(target, head)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    for run_id, model in enumerate(("model-b", "model-b", "model-c", "model-c", "model-c"), 100):
        _rearm_tt_run(target, run_id, model)
    flag = next(k for k, v in rollout.FLAGS.items() if not v.get("arm"))

    def arm(name, res):
        rollout.stop_project(name, target.name, "a slower landing")
        return _roll(capsys, "arm", name, target.name, "--fix", str(fix), "--replay", str(res))

    _rearm_checked_run(p, 300, fix, head, passed=False)
    code, out = arm(flag, _rearm_checked_run(p, 301, fix, None, result="waiting"))
    assert code == 2 and "its checks did not pass" in out, "the newest checks of the fix task failed"
    _rearm_checked_run(p, 302, fix, older)
    code, out = arm(flag, _rearm_checked_run(p, 303, fix, None, result="waiting"))
    assert code == 2 and "lacks fix task" in out, "checks on the head before the fix"
    assert target.name in rollout.rolled_back(flag)

    # The fix landed in two parts with an unrelated commit between them; the fix task checked its second
    # part on top of its first, before the rebase: that head holds both patches but not the push branch's
    # history.
    branch = _git_out(p.root, "rev-parse", "--abbrev-ref", "HEAD")
    _git_out(p.root, "checkout", "-q", "-b", "pre-rebase", head)
    _commit(p.root, "fix2.txt", "the second part\n")
    rebased = _git_out(p.root, "rev-parse", "HEAD")
    _git_out(p.root, "checkout", "-q", branch)
    _commit(p.root, "other.txt", "unrelated\n")
    _commit(p.root, "fix2.txt", "the second part\n")
    tip = _git_out(p.root, "rev-parse", "HEAD")
    _git_out(p.root, "push", "-q", "origin", "HEAD:proj")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, pushed_sha, created, updated) "
           "VALUES(?,?,?,?,?,?,?,?,?)", (fix, "ttp/t9-fix", tip, "origin/proj", "landed", tip, tip, now, now))
    _rearm_daemon(target, tip)
    code, out = arm(flag, _rearm_checked_run(p, 304, fix, head))
    assert code == 2 and "lacks fix task" in out, "checks on the first part only"
    _rearm_checked_run(p, 305, fix, rebased)
    code, out = arm(flag, _rearm_checked_run(p, 306, fix, None, result="waiting"))
    assert code == 0 and "re-armed in " + target.name in out, out
    assert target.name not in rollout.rolled_back(flag)
    assert rollout.ledger(flag)[-1]["checks"].startswith(f"checks passed on {rebased[:12]}")

    other = p.db.add_task("a later run", "s", status="done")
    code, out = arm(flag, _rearm_checked_run(p, 307, other, rebased))
    assert code == 2 and "lacks fix task" in out, "only the fix task's own head may hold the fix by its patches"
    code, out = arm(flag, _rearm_checked_run(p, 308, other, tip))
    assert code == 0, out

    _roll(capsys, "set", "glm_device", "2")
    code, out = arm("glm_device", _rearm_checked_run(p, 309, fix, tip))
    assert code == 2 and "model-a served none" in out, "a model flag keeps the model match"


def _rearm_own_project(env, monkeypatch, capsys):
    """A fix task landed in this project, rolled back here for a flag routing no work to a model, and the
    fix task's checked head before the push edited it: (project, flag, fix, landed head, its parent, that
    head, an arm(result.json) that re-arms this project)."""
    from ttp import project, rollout
    p, _target, fix, head, older = _rearm_setup(env, monkeypatch)
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(p, head)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    flag = next(k for k, v in rollout.FLAGS.items() if not v.get("arm"))
    branch = _git_out(p.root, "rev-parse", "--abbrev-ref", "HEAD")
    _git_out(p.root, "checkout", "-q", "-b", "before-the-push", older)
    (p.root / "fix.txt").write_text("the fix, before the push edited it\n")
    _git_out(p.root, "add", "fix.txt")
    _git_out(p.root, "commit", "-qm", "the fix as first written")   # no patch, subject or date match
    pre = _git_out(p.root, "rev-parse", "HEAD")
    _git_out(p.root, "checkout", "-q", branch)

    def arm(res):
        rollout.stop_project(flag, p.name, "a slower landing")
        return _roll(capsys, "arm", flag, p.name, "--fix", str(fix), "--replay", str(res))
    return p, flag, fix, head, older, pre, arm


def test_a_rearm_in_the_fix_tasks_own_project_takes_its_checks_of_the_change_the_push_edited(env, monkeypatch, capsys):
    """Re-arming the project the fix task belongs to: the fix task's own checks of a head the push rebased
    and edited count, since its landing is on the release that runs; another task's checks of that head
    stay refused."""
    from ttp import rollout
    p, flag, fix, _head, _older, pre, arm = _rearm_own_project(env, monkeypatch, capsys)
    _rearm_checked_run(p, 400, fix, pre)
    code, out = arm(_rearm_checked_run(p, 401, fix, None, result="waiting"))
    assert code == 0 and "re-armed in " + p.name in out, out
    assert rollout.ledger(flag)[-1]["checks"].startswith(f"checks passed on {pre[:12]}")
    other = p.db.add_task("a later run", "s", status="done")
    code, out = arm(_rearm_checked_run(p, 402, other, pre))
    assert code == 2 and "lacks fix task" in out, "another task's head without the fix"


def test_a_rearm_takes_no_own_checks_while_a_later_part_of_the_fix_is_not_on_the_release(env, monkeypatch, capsys):
    """A fix task that landed in two parts: its own checks of the first part's head do not count while the
    release that runs holds only that part."""
    p, _flag, fix, head, _older, pre, arm = _rearm_own_project(env, monkeypatch, capsys)
    _rearm_checked_run(p, 410, fix, pre)
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, pushed_sha, created, updated) "
           "VALUES(?,?,?,?,?,?,?,?,?)", (fix, "ttp/t9-fix", pre, "origin/proj", "landed", pre, pre, now, now))
    code, out = arm(_rearm_checked_run(p, 411, fix, None, result="waiting"))
    assert code == 2, out


def test_a_rearm_takes_foreground_checks_by_their_recorded_end(env, monkeypatch, capsys):
    """Checks run in the foreground write no checks.rc: their ended checks.running holds the exit code. A
    foreground pass on a head holding the fix counts; a failed one, one not ended and a pass on a head
    without the fix stay refused."""
    p, _flag, _fix, head, older, _pre, arm = _rearm_own_project(env, monkeypatch, capsys)
    other = p.db.add_task("a later run", "s", status="done")
    code, out = arm(_rearm_checked_run(p, 403, other, older, foreground=True))
    assert code == 2 and "lacks fix task" in out, "a foreground pass on a head without the fix"
    code, out = arm(_rearm_checked_run(p, 404, other, head, passed=False, foreground=True))
    assert code == 2 and "its checks did not pass" in out, "a failed foreground run"
    res = _rearm_checked_run(p, 405, other, head, foreground=True)
    running = p.runs / "405" / "checks.running"
    running.write_text(json.dumps({k: v for k, v in json.loads(running.read_text()).items() if k not in ("ended", "rc")}))
    code, out = arm(res)
    assert code == 2 and "its checks did not pass" in out, "a foreground run that has not ended"
    code, out = arm(_rearm_checked_run(p, 406, other, head, foreground=True))
    assert code == 0 and "re-armed in " + p.name in out, out


def test_a_rearm_slice_passes_on_its_own_bar_and_the_ledger_records_it(env, monkeypatch, capsys, tmp_path):
    from ttp import rollout
    p, target, fix, res = _rearm_declared_setup(env, monkeypatch, capsys)
    cut = tmp_path / "result-single_defect.json"

    def write(**fields):
        cut.write_text(json.dumps({"class": "single_defect", "k": 22, "n": 24, "bar": 56.6,
                                   "model": "model-b", "claude": {"k": 4, "n": 6}, **fields}))
        after = time.time() + 1
        os.utime(cut, (after, after))
        return _rearm_with(capsys, target, fix, cut)

    code, out = write(k=13)   # 54.2% is below 56.6
    assert code == 2 and "13/24 is below its bar" in out
    for bad in ({"bar": float("nan")}, {"k": 30}, {"n": 0}):   # not a slice: the status check refuses it
        code, out = write(**bad)
        assert code == 2 and "did not pass" in out and "names no model" not in out
    code, out = write(model="")
    assert code == 2 and "names no model" in out
    code, out = write(model="model-z")
    assert code == 2 and "model-z served none" in out
    code, out = write()
    assert code == 0 and "re-armed in " + target.name in out
    assert rollout.ledger("glm_device")[-1]["replay_slice"] == {"model": "model-b", "k": 22, "n": 24, "bar": 56.6,
                                                         "claude": {"k": 4, "n": 6}}
    assert target.name not in rollout.rolled_back("glm_device")


def test_a_rearm_slice_needs_enough_graded_cells_and_a_baseline_that_passes_some(env, monkeypatch, capsys, tmp_path):
    """A replay of one graded alternate cell, too few Claude cells, or a Claude baseline that passed none (a bar
    of 0) is refused with the counts; 12 and 6 graded with Claude passing one re-arms. The minimums are the
    account's, and a project's own entry wins."""
    from ttp import project, rollout
    p, target, fix, res = _rearm_declared_setup(env, monkeypatch, capsys)
    cut = tmp_path / "result-single_defect.json"

    def write(k=12, n=12, bar=0.0, claude=(1, 6)):
        cut.write_text(json.dumps({"class": "single_defect", "k": k, "n": n, "bar": bar, "model": "model-b",
                                   **({"claude": {"k": claude[0], "n": claude[1]}} if claude else {})}))
        after = time.time() + 1
        os.utime(cut, (after, after))
        return _rearm_with(capsys, target, fix, cut)

    code, out = write(k=0, n=1)
    assert code == 2 and "1 graded alternate cells (need 12)" in out, "one graded cell"
    code, out = write(claude=(1, 5))
    assert code == 2 and "Claude passed 1 of 5 graded (need 6" in out, "too few Claude cells"
    code, out = write(claude=(0, 6))
    assert code == 2 and "Claude passed 0 of 6" in out and "0% baseline" in out and "more graded cells" in out
    code, out = write(claude=None)
    assert code == 2 and "Claude passed 0 of 0" in out, "a record with no baseline shows nothing"
    assert target.name in rollout.rolled_back("glm_device"), "nothing was re-armed"
    project.set_account_setting("rollout.rearm_min_graded", {"alt": 20, "projects": {target.name: {"alt": 8, "claude": 2}}})
    assert rollout.min_graded(target.name) == {"alt": 8, "claude": 2}
    assert rollout.min_graded("other") == {"alt": 20, "claude": 6}
    code, out = write(k=8, n=8, claude=(1, 2))
    assert code == 0 and "re-armed in " + target.name in out, "the project's own minimums"
    for bad in ({"alt": 0, "claude": True, "projects": []}, {"projects": "x"}, {"projects": {"x": 3}}, "x", None):
        assert rollout.min_graded("x", {"rearm_min_graded": bad}) == rollout.MIN_GRADED, bad


def _push_landed_fix(p, repo, title, path):
    """Another fix task landed on the push branch the way _rearm_setup's is: (task, landed head)."""
    fix = p.db.add_task(title, "s", kind="code", status="done", branch=f"ttp/t-{path}")
    _commit(repo, path, f"{title}\n")
    _git_out(repo, "push", "-q", "origin", "HEAD:proj")
    head = _git_out(repo, "rev-parse", "HEAD")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, pushed_sha, created, updated) "
           "VALUES(?,?,?,?,?,?,?,?,?)", (fix, f"ttp/t-{path}", head, "origin/proj", "landed", head, head, now, now))
    return fix, head


def _daemon_starts(monkeypatch, target, starts, provenance="verified"):
    """`target`'s daemon log written by the daemon's own logger: one start line per (time, commit)."""
    from ttp import daemon
    stamp = time.strftime
    for ts, c in starts:
        with monkeypatch.context() as m:
            m.setattr(time, "strftime", lambda fmt, *_a, ts=ts: stamp(fmt, time.localtime(ts)))
            daemon.log(target, f"{daemon.START}1 host=h boot=b version=0.0.1 commit={c[:12]} instance=i "
                               f"provenance={provenance} harness_head=none runtime_tree=none")


def _stopped_window(env, monkeypatch, tmp_path):
    """The rollback replay: 10 GLM device runs of `target`, 6 handed back to Opus. Fix A goes live between the
    first 3 stops and the next 2, which fix B covers; B goes live before the last stop, a refused push no fix
    covers. Returns (p, target, cfg, fix A, fix B, {run id: (ts, bounced)})."""
    from ttp import deviceplan, glmguard
    p, target, fix_a, head_a, older = _rearm_setup(env, monkeypatch)
    fix_b, head_b = _push_landed_fix(p, p.root, "fix b", "fixb.txt")
    cfg = _dp_cfg(device=True, device_audits=2)
    t = target.db.task(target.db.add_task("soak", "Run the soak on the box.", kind="work"))
    base = float(int(time.time()) - 7200)
    _daemon_starts(monkeypatch, target, [(base, older), (base + 600, head_a), (base + 1200, head_b)])
    plan = [(60, "power"), (120, "power"), (180, "out_of_plan"), (240, ""), (700, "gate"), (760, "gate"),
            (820, ""), (1300, "guard"), (1360, ""), (1420, "")]
    runs = {}
    for i, (dt, kind) in enumerate(plan, 1):
        (tmp_path / f"r{i}").mkdir()
        run, _ = _dp_run(tmp_path / f"r{i}")
        if kind:
            (run / glmguard.HIT).write_text(json.dumps({"kind": kind, "why": "stopped"}))
        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: base + dt)
            deviceplan.run_end(target.db, cfg, target.name, t, i, run, "")
        runs[i] = (base + dt, bool(kind))
    return p, target, cfg, fix_a, fix_b, runs


def test_stops_a_live_fix_covers_no_longer_count_toward_the_rollback(env, monkeypatch, capsys, tmp_path):
    """The replay: 6 of the last 10 runs stopped rolls back; once fixes record the 5 stops from before they went
    live, 1 stop counts and the verdict names the ones not counted."""
    from ttp import deviceplan
    p, target, cfg, fix_a, fix_b, runs = _stopped_window(env, monkeypatch, tmp_path)
    assert deviceplan.judge(target, cfg, time.time())["state"] == "worse"
    _roll(capsys, "set", "glm_device", "2")
    code, out = _roll(capsys, "fixed", "glm_device", target.name, "--fix", str(fix_a), "--runs", "1,2,3")
    assert code == 0, out
    code, out = _roll(capsys, "fixed", "glm_device", target.name, "--fix", str(fix_b), "--runs", "5,6")
    assert code == 0, out
    v = deviceplan.judge(target, cfg, time.time())
    assert v["state"] != "worse" and f"3 stops not counted: fixed by task #{fix_a}" in v["why"] \
        and f"2 stops not counted: fixed by task #{fix_b}" in v["why"], v


def test_a_stop_after_its_fix_went_live_still_counts(env, monkeypatch, capsys, tmp_path):
    """A fix listing a stop that happened once it was live did not prevent it: that stop keeps counting."""
    from ttp import deviceplan
    p, target, cfg, fix_a, fix_b, runs = _stopped_window(env, monkeypatch, tmp_path)
    _roll(capsys, "fixed", "glm_device", target.name, "--fix", str(fix_b), "--runs", "5,6,8")
    assert f"2 stops not counted: fixed by task #{fix_b}" in deviceplan.judge(target, cfg, time.time())["why"]


def test_rollout_fixed_takes_a_fix_another_project_landed(env, monkeypatch, capsys, tmp_path):
    """Run in the stopped project, `fixed --fix PROJECT:TASK` reads the fix from that project and records the form."""
    from ttp import deviceplan
    from ttp.project import register
    p, target, cfg, fix_a, fix_b, runs = _stopped_window(env, monkeypatch, tmp_path)
    register("fixer", {"host": "testhost", "dir": str(p.root)})
    monkeypatch.setenv("TTP_PROJECT", str(target.base))
    monkeypatch.chdir(target.root)
    code, out = _roll(capsys, "fixed", "glm_device", target.name, "--fix", f"fixer:{fix_a}", "--runs", "1,2,3")
    assert code == 0, out
    assert f"3 stops not counted: fixed by task #fixer:{fix_a}" in deviceplan.judge(target, cfg, time.time())["why"]

def test_a_pushed_fix_no_daemon_ran_is_refused_and_excludes_nothing(env, monkeypatch, capsys, tmp_path):
    """Pushed is not live: a fix no daemon start of the project ran is refused and no stop stops counting."""
    from ttp import rollout
    p, target, cfg, fix_a, fix_b, runs = _stopped_window(env, monkeypatch, tmp_path)
    fix_c, _ = _push_landed_fix(p, p.root, "fix c", "fixc.txt")
    code, out = _roll(capsys, "fixed", "glm_device", target.name, "--fix", str(fix_c), "--runs", "8")
    assert code == 2 and "is not live in" in out and not rollout.fixed_stops(target.name, "glm_device"), out


def test_another_projects_fix_record_excludes_no_stop(env, monkeypatch, capsys, tmp_path):
    """A fix recorded for one project's runs leaves the same run ids of another project counted."""
    from ttp import deviceplan
    p, target, cfg, fix_a, fix_b, runs = _stopped_window(env, monkeypatch, tmp_path)
    other = _second_project(env, "neighbour")
    _daemon_starts(monkeypatch, other, [(time.time() - 7200, _git_out(p.root, "rev-parse", "HEAD~2")),
                                        (time.time() - 3600, _git_out(p.root, "rev-parse", "HEAD"))])
    for fix, ids in ((fix_a, "1,2,3"), (fix_b, "5,6")):
        code, out = _roll(capsys, "fixed", "glm_device", other.name, "--fix", str(fix), "--runs", ids)
        assert code == 0, out
    assert deviceplan.judge(target, cfg, time.time())["state"] == "worse"


def test_rollout_fixed_refuses_a_fix_that_never_landed(env, monkeypatch, capsys, tmp_path):
    """`ttp rollout fixed` needs the fix task's change on the push branch, as `ttp landed --task` reads it."""
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    never = p.db.add_task("a change that never landed", "s", status="done")
    code, out = _roll(capsys, "fixed", "glm_device", target.name, "--fix", str(never), "--runs", "1")
    assert code == 2 and "is not on the push branch" in out, out


def test_rollout_status_shows_the_stops_a_fix_took_out_of_the_count(env, monkeypatch, capsys, tmp_path):
    """Stops not counted stay visible: status names how many, the fix task and when it went live."""
    p, target, cfg, fix_a, fix_b, runs = _stopped_window(env, monkeypatch, tmp_path)
    _roll(capsys, "fixed", "glm_device", target.name, "--fix", str(fix_a), "--runs", "1,2,3")
    code, out = _roll(capsys, "status")
    assert f"in {target.name}: fixed by task #{fix_a} (live " in out and "covers stops 1,2,3; those from before" in out, out


def test_a_fix_is_live_from_the_first_start_that_ran_it_after_one_that_did_not(env, monkeypatch):
    """A fix reverted and redeployed went live at its first start, not its redeploy."""
    from ttp import rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    t = float(int(time.time()) - 7200)
    _daemon_starts(monkeypatch, target, [(t, older), (t + 60, head), (t + 120, older), (t + 180, head)])
    assert rollout.fix_live(p.root, target, [head]) == (t + 60, head[:12])


def test_a_fix_the_oldest_start_on_record_already_ran_has_no_live_time(env, monkeypatch):
    """A log that no longer shows a start without the fix cannot tell when it went live."""
    from ttp import rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    t = float(int(time.time()) - 7200)
    _daemon_starts(monkeypatch, target, [(t, head), (t + 60, older), (t + 120, head)])
    assert rollout.fix_live(p.root, target, [head]) == (0.0, "")


def test_an_unverified_daemon_start_names_no_runtime(env, monkeypatch):
    """A start whose code is not verified is no evidence of what the project ran."""
    from ttp import rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    _daemon_starts(monkeypatch, target, [(time.time() - 120, older), (time.time() - 60, head)], provenance="unverified")
    assert rollout.daemon_starts(target) == []


def test_digest_and_status_word_each_flags_effective_state_and_source_alike(env, capsys):
    from ttp import rollout
    p = make(env, "alpha")
    p.set_config("coordinator.routine.mode", "shadow")
    _roll(capsys, "set", "glm_code", "2")
    line = rollout.digest_lines(p, time.time())[1]
    assert "glm_coord: shadow (own setting; rollout off)" in line, "on only by its own setting"
    assert "glm_code: on (rollout level 2, ring 2)" in line, "on by the rollout"
    assert "deslop: off (rollout off)" in line, "off"
    out = _roll(capsys, "status")[1]
    assert "in alpha: shadow (own setting; rollout off)" in out, "the status view words it as the digest does"


def _coordinator_session(env, monkeypatch, name="alpha"):
    """A project with a running coordinator run row, and the env its daemon gives that run."""
    from ttp import rollout
    p = make(env, name)
    rid = p.db.x("INSERT INTO runs(role,started,status) VALUES('coordinator',?,'running')", (time.time(),))
    for k, v in (("TTP_RUN_DIR", str(p.runs / str(rid))), ("TTP_ROLE", "coordinator"), ("TTP_RUN_ID", str(rid)),
                 ("TTP_PROJECT", str(p.base))):
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TTP_TASK", raising=False)
    return p, rollout


def test_the_coordinator_session_sets_and_promotes_a_flag_up_to_its_level_on_a_reason(env, capsys, monkeypatch):
    p, rollout = _coordinator_session(env, monkeypatch)
    code, out = _roll(capsys, "set", "deslop", "0")
    assert code == 2 and "--reason" in out and rollout.level("deslop") == rollout.OFF
    assert _roll(capsys, "set", "deslop", "0", "--reason", "arm the canary")[0] == 0
    assert _roll(capsys, "promote", "deslop", "--reason", "canary clean")[0] == 0 and rollout.level("deslop") == 1
    assert [(r["kind"], r["by"], r["reason"]) for r in rollout.ledger("deslop")] == [
        ("set", "coordinator:alpha", "arm the canary"), ("promote", "coordinator:alpha", "canary clean")]
    assert "last changed by coordinator:alpha: canary clean" in _roll(capsys, "status")[1]
    assert _roll(capsys, "set", "deslop", "off", "--reason", "pause it")[0] == 0 and rollout.level("deslop") == rollout.OFF


def test_the_coordinator_session_never_sets_level_2_auto_rings_or_waves(env, capsys, monkeypatch):
    p, rollout = _coordinator_session(env, monkeypatch)
    _roll(capsys, "set", "glm_work", "1", "--reason", "canary")
    for argv in (("set", "glm_work", "2"), ("promote", "glm_work"), ("set", "glm_work", "auto"),
                 ("ring", "alpha", "0"), ("waves", "glm_work", "alpha")):
        code, out = _roll(capsys, *argv, "--reason", "wider")
        assert code == 2 and "ring 2 needs the user's word" in out, (argv, out)
    assert rollout.level("glm_work") == 1 and rollout.settings().get("rings") is None
    assert rollout.settings().get("waves") is None


def test_a_task_run_or_a_forged_coordinator_env_is_refused_and_off_restores_the_old_refusal(env, capsys, monkeypatch):
    from ttp.project import set_account_setting
    p, rollout = _coordinator_session(env, monkeypatch)
    run_id = os.environ["TTP_RUN_ID"]
    monkeypatch.setenv("TTP_TASK", "7")
    code, out = _roll(capsys, "set", "deslop", "1", "--reason", "worker")
    assert code == 2 and "only the user's terminal" in out, "a task run is no coordinator"
    monkeypatch.delenv("TTP_TASK")
    monkeypatch.setenv("TTP_RUN_ID", "999")
    code, out = _roll(capsys, "set", "deslop", "1", "--reason", "forged")
    assert code == 2 and "only the user's terminal" in out, "no coordinator run row: the env alone is nothing"
    monkeypatch.setenv("TTP_RUN_ID", run_id)
    for off in ("off", -1):
        set_account_setting("rollout.coordinator_max_level", off)
        code, out = _roll(capsys, "set", "deslop", "1", "--reason", "x")
        assert code == 2 and "only the user's terminal" in out and rollout.level("deslop") == rollout.OFF
    assert not rollout.ledger("deslop")


def test_a_run_never_clears_or_sets_the_coordinators_level(env, capsys, monkeypatch):
    from ttp import cli
    p, rollout = _coordinator_session(env, monkeypatch)
    for argv in (["--account", "rollout.coordinator_max_level", "2"], ["--account", "rollout.coordinator_max_level", ""]):
        with pytest.raises(SystemExit) as e:
            cli.main(["config", *argv])
        assert e.value.code and "coordinator_max_level" not in str(rollout.settings())


def _rearm_run_row(q, run_id, task, status, ended=None):
    """A run `run_id` of project `q` on `task`, with a result.json saying `status`, ended at `ended` (now)."""
    d = q.runs / str(run_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps({"status": status, "summary": "the replay"}))
    q.db.x("INSERT INTO runs(id, task, role, status, started, ended) VALUES(?,?,?,?,?,?)",
           (run_id, task, "worker", "ok", time.time() - 5, ended or time.time()))
    return d / "result.json"


def test_a_bare_replay_id_in_two_projects_reads_the_fix_tasks_run_or_refuses_naming_both(env, monkeypatch):
    """The same run id can exist in the re-armed project and in this one: the run of the --fix task (a task
    of this project) is read, an id none owns is refused with both files named, and every answer names a file."""
    from ttp import rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    theirs = _rearm_run_row(target, 24, p.db.add_task("their own work", "s", status="done"), "failed")
    mine = _rearm_run_row(p, 24, fix, "done")
    assert rollout.rearm_replay("24", target, p, time.time() - 60, fix) == ("", str(mine)), "the fix task's run"
    other = p.db.add_task("another fix", "s", status="done")
    why, read = rollout.rearm_replay("24", target, p, time.time() - 60, other)
    assert "more than one project" in why and str(theirs) in why and str(mine) in why and not read, why
    target.db.x("UPDATE runs SET task=? WHERE id=24", (other,))
    p.db.x("UPDATE runs SET task=? WHERE id=24", (other,))
    target.db.x("UPDATE runs SET task=? WHERE id=24", (fix,))
    why, read = rollout.rearm_replay("24", target, p, time.time() - 60, fix)
    assert "more than one project" in why, "the target numbers its tasks on its own: its task #fix is not ours"
    only = _rearm_run_row(target, 31, 9999, "failed")
    assert f"read {only}" in rollout.rearm_replay("31", target, p, time.time() - 60, fix)[0]
    p.db.x("UPDATE runs SET task=? WHERE id=24", (fix,))
    why, read = rollout.rearm_replay("24", target, p, time.time() + 600, fix)
    assert "finished before the rollback" in why and str(mine) in why


def test_a_replay_that_ended_in_a_model_free_wait_passes_once_its_task_is_done(env, monkeypatch):
    """A run that went into a model-free wait keeps "waiting" in its result.json: it is evidence once its task
    is done and it was the task's last run, measured on the run's end (a later edit of the task changes
    nothing); an open task or a later run is not, and a result path reads the same as the run id."""
    from ttp import rollout
    p, target, fix, head, older = _rearm_setup(env, monkeypatch)
    res = _rearm_run_row(p, 40, fix, "waiting")
    assert rollout.rearm_replay("40", target, p, time.time() - 60, fix) == ("", str(res))
    assert rollout.rearm_replay(str(res), target, p, time.time() - 60, fix) == ("", str(res)), "a path is the same run"
    relative = os.path.relpath(res, os.getcwd())
    assert rollout.rearm_replay(relative, target, p, time.time() - 60, fix) == ("", str(res)), "a relative path too"
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (time.time() + 5, fix))
    assert "finished before the rollback" in rollout.rearm_replay("40", target, p, time.time() + 1, fix)[0], \
        "the task's later edit is not the replay's end"
    task = p.db.add_task("still open", "s", status="waiting")
    _rearm_run_row(p, 41, task, "waiting")
    assert "its result says waiting" in rollout.rearm_replay("41", target, p, 0.0, fix)[0]
    _rearm_run_row(p, 42, fix, "done")   # the task was run again and finished there: run 40 is not its outcome
    assert "its result says waiting" in rollout.rearm_replay("40", target, p, 0.0, fix)[0]


def _glm_work_scope_setup(env, monkeypatch, capsys, dated=True):
    """An on, level-1 glm_work project narrowed to single_defect, with a deployed fix and live replay model."""
    from ttp import project
    p, target, fix, head, _ = _rearm_setup(env, monkeypatch)
    _roll(capsys, "ring", target.name, "1")
    _roll(capsys, "set", "glm_work", "1")
    project.set_account_setting("route.glm_work", {"model": "model-b"})
    if dated:
        code, out = _roll(capsys, "arm", "glm_work", target.name, "--scope", "single_defect")
        assert code == 0, out
    else:
        project.set_account_setting("rollout.project_scope", {"glm_work": {target.name: "single_defect"}})
    project.set_account_setting("rollout.run_rearm", True)
    _rearm_daemon(target, head)
    for run_id, model in enumerate(("model-b", "model-b", "model-c", "model-c", "model-c"), 100):
        _rearm_tt_run(target, run_id, model)
    monkeypatch.setenv("TTP_RUN_DIR", str(p.state / "runs" / "55"))
    return p, target, fix


def _glm_work_scope_replay(path, status=None, n=12):
    data = {"class": "single_defect", "k": n, "n": n, "bar": 0.0, "model": "model-b",
            "claude": {"k": 1, "n": 6}}
    if status:
        data = {"status": status, "summary": "the replay", "replay_model": "model-b"}
    path.write_text(json.dumps(data))
    after = time.time() + 1
    os.utime(path, (after, after))
    return str(path)


def _glm_work_effective_scope(target):
    from ttp import glmwork, project
    raw = target.raw_config()
    return glmwork.scope(glmwork.ring_gate(project.layered(raw), target.name, raw))


@pytest.mark.parametrize("narrowing, account_off", [
    ("ledger", False), ("ledger", True), ("project", False), ("account", False)])
def test_an_evidenced_scope_widening_rearms_an_already_on_glm_work_project(
        env, monkeypatch, capsys, tmp_path, narrowing, account_off):
    from ttp import project, rollout
    _, target, fix = _glm_work_scope_setup(env, monkeypatch, capsys, dated=narrowing == "ledger")
    if narrowing != "ledger":
        configured = {"on": True, "model": "model-b", "scope": "single_defect"}
        if narrowing == "project":
            target.set_config("route.glm_work", configured)
        else:
            project.set_account_setting("route.glm_work", configured)
    if account_off:
        project.set_account_setting("route.glm_work", {"on": False, "model": "model-b"})
        target.set_config("route.glm_work", {"on": True, "model": "model-b"})
    replay = _glm_work_scope_replay(tmp_path / "result.json")
    code, out = _roll(capsys, "arm", "glm_work", target.name, "--fix", str(fix),
                      "--replay", replay, "--scope", "all")
    assert code == 0 and "re-armed in " + target.name in out, out
    assert rollout.scope("glm_work", target.name) == "all" and _glm_work_effective_scope(target) == "all"
    assert rollout.on("glm_work", target.name) and rollout.level("glm_work") == 1
    assert target.name not in rollout.rolled_back("glm_work")
    rec = rollout.ledger("glm_work")[-1]
    assert (rec["op"], rec["project"], rec["scope"], rec["by"]) == ("project_arm", target.name, "all", "run")
    assert rec["fix"] == fix and rec["replay"] == replay

    rollout.stop_project("glm_work", target.name, "a quality regression")
    assert target.name in rollout.rolled_back("glm_work") and not rollout.on("glm_work", target.name)
    assert _glm_work_effective_scope(target) == "all", "rollback does not restore the narrower scope"
    os.utime(replay, (time.time() + 2, time.time() + 2))
    code, out = _roll(capsys, "arm", "glm_work", target.name, "--fix", str(fix),
                      "--replay", replay, "--scope", "all")
    assert code == 0, "the ordinary rolled-back re-arm still works: " + out
    assert rollout.level("glm_work") == 1 and target.name not in rollout.rolled_back("glm_work")


@pytest.mark.parametrize("kind, expected", [
    ("missing", "carries its evidence"), ("small", "1 graded alternate cells (need 12)"),
    ("failed", "did not pass"), ("own_off", "not rolled back"), ("account_off", "not rolled back"),
    ("undated", "narrowed scope has no arm timestamp"), ("stale", "finished before the rollback")])
def test_a_scope_widening_refuses_replay_evidence_that_does_not_meet_the_rearm_bar(
        env, monkeypatch, capsys, tmp_path, kind, expected):
    from ttp import project, rollout
    _, target, fix = _glm_work_scope_setup(env, monkeypatch, capsys, dated=kind != "undated")
    if kind == "own_off":
        target.set_config("route.glm_work", {"on": False, "model": "model-b"})
    elif kind == "account_off":
        project.set_account_setting("route.glm_work", {"on": False, "model": "model-b"})
    args = ["arm", "glm_work", target.name, "--fix", str(fix), "--scope", "all"]
    if kind != "missing":
        replay = _glm_work_scope_replay(tmp_path / "result.json", status="failed" if kind == "failed" else None,
                                        n=1 if kind == "small" else 12)
        args += ["--replay", replay]
        if kind == "stale":
            os.utime(replay, (0, 0))
    before = len(rollout.ledger("glm_work"))
    raw = target.raw_config()
    effective = _glm_work_effective_scope(target)
    code, out = _roll(capsys, *args)
    assert code == 2 and expected in out, out
    assert rollout.scope("glm_work", target.name) == "single_defect" and rollout.level("glm_work") == 1
    assert _glm_work_effective_scope(target) == effective
    assert len(rollout.ledger("glm_work")) == before and target.raw_config() == raw


def test_a_rearm_with_a_scope_keeps_it_per_project_and_records_it_in_the_ledger(env, capsys):
    from ttp import rollout
    _roll(capsys, "waves", "glm_work", "alpha,beta", "gamma")
    _roll(capsys, "set", "glm_work", "auto")
    assert rollout.scope("glm_work", "alpha") == "all", "no scope until a re-arm gives one"
    assert "re-armed in alpha" in _roll(capsys, "arm", "glm_work", "alpha", "--scope", "single_defect")[1]
    assert rollout.scope("glm_work", "alpha") == "single_defect" and rollout.scope("glm_work", "beta") == "all"
    assert rollout.ledger("glm_work")[-1]["scope"] == "single_defect"
    assert _roll(capsys, "arm", "deslop", "alpha", "--scope", "single_defect")[0] != 0, "only glm_work has a scope"
    assert _roll(capsys, "arm", "glm_work", "--scope", "single_defect")[0] != 0, "a scope names its project"
    assert rollout.scope("glm_work", "alpha") == "single_defect"


def test_the_daemon_queues_one_rearm_task_per_own_rollback_once_it_is_old_and_again_after_one_closes(env):
    from ttp import rollout
    from ttp.project import set_account_setting
    p, d = _watch(env)
    now = time.time()
    rollout._put("project_rollback", "deslop", {p.name: {"ts": now - 13 * 3600, "why": "failed runs past the margin"},
                                                "other": {"ts": now - 50 * 3600, "why": "not ours"}})
    rollout._put("project_rollback", "glm_quota_alt", {f"{p.name}:example/M": {"ts": now - 20 * 3600, "why": "worse"}})
    rollout._put("project_rollback", "inline_review", {p.name: {"ts": now - 3600, "why": "too new"}})
    made = d.rearm_watch()
    assert len(made) == 2, "an old own rollback and an own alternate's; never another project's or a fresh one"
    tasks = {t["id"]: t for t in p.db.q("SELECT * FROM tasks")}
    deslop = next(t for t in tasks.values() if "deslop" in t["title"])
    assert f"ttp rollout arm deslop {p.name} --fix" in deslop["spec"] and "failed runs past the margin" in deslop["spec"]
    assert f"rearm:deslop:{p.name}" in deslop["labels"] and deslop["origin"] == "daemon"
    assert any(f"rearm:glm_quota_alt:{p.name}:example/M" in t["labels"] for t in tasks.values())
    d._rearm_checked = 0
    assert d.rearm_watch() == [], "one open task per rollback"
    p.db.x("UPDATE tasks SET status='cancelled', updated=? WHERE id=?", (time.time(), deslop["id"]))
    d._rearm_checked = 0
    assert d.rearm_watch() == [], "a closed one is followed only after the same wait"
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (time.time() - 13 * 3600, deslop["id"]))
    d._rearm_checked = 0
    assert len(d.rearm_watch()) == 1, "the rollback still stands: asked again"
    assert d.rearm_watch() == [], "hourly"
    set_account_setting("rollout.rearm_after_h", 0)
    p.db.x("UPDATE tasks SET status='cancelled', updated=0")
    d._rearm_checked = 0
    assert d.rearm_watch() == [], "0 turns it off"
