# Tests of checkspill.stay_local (a checks run starts here, overloaded, beside spill hosts with room) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there):
# helpers, fixtures and imports come from that file. Add new tests of that detector here.
from __future__ import annotations


def _overloaded(monkeypatch, demand=99.0, cores=4):
    from ttp import checkcap
    monkeypatch.setattr(checkcap, "cores", lambda: cores)
    monkeypatch.setattr(checkcap, "cpu_demand", lambda: demand)


def _stay_events(p):
    return [r["text"] for r in p.db.q("SELECT text FROM events WHERE fingerprint LIKE 'checkspill:stay-local:%'")]


def test_a_run_that_starts_here_overloaded_beside_a_spill_host_with_room_is_recorded_and_told_once_an_hour(
        env, tmp_path, monkeypatch):
    from ttp import checkspill
    p, repo, run, remote = _spill_setup(env, tmp_path, monkeypatch, ["check-host-a", "check-host-b"])
    _overloaded(monkeypatch)
    checkspill._note_host("check-host-a", cores=64, load=3.0)
    checkspill._note_host("check-host-b", cores=64, load=60.0)   # over its load line (0.75 x 64): no room
    checkspill._note_pick(p.name, "", ["check-host-a (no ready checks env; install off)"])
    now = time.time()
    assert checkspill.stay_local(p, p.config(), now) == {"check-host-a": "no ready checks env; install off"}
    runs = p.db.kv(checkspill.STAY_KV)["runs"]
    assert runs[0]["hosts"] == {"check-host-a": "no ready checks env; install off"} and runs[0]["cores"] == 4
    (text,) = _stay_events(p)
    assert "check-host-a (no ready checks env; install off)" in text and "check-host-b" not in text
    assert f"ttp config {p.name} checks.spill_install true" in text   # the exact fix, for a coordinator to run
    assert checkspill.stay_local(p, p.config(), now + 60)   # recorded again, told again only after an hour
    assert len(_stay_events(p)) == 1 and len(p.db.kv(checkspill.STAY_KV)["runs"]) == 2
    later = now + checkspill.STAY_EVERY_S + 1
    checkspill._note_host("check-host-a", cores=64, load=3.0, now=later)
    checkspill.stay_local(p, p.config(), later)
    assert len(_stay_events(p)) == 2


def test_no_stay_event_while_this_machine_has_cores_or_no_host_has_room(env, tmp_path, monkeypatch):
    from ttp import checkspill, project
    p, repo, run, remote = _spill_setup(env, tmp_path, monkeypatch, ["check-host-a"])
    cfg, now = p.config(), time.time()
    checkspill._note_host("check-host-a", cores=64, load=3.0, now=now)
    _overloaded(monkeypatch, demand=3.9, cores=4)   # below its cores
    assert checkspill.stay_local(p, cfg, now) == {}
    _overloaded(monkeypatch, demand=4.0, cores=4)   # at its cores
    assert checkspill.stay_local(p, cfg, now) != {}
    p.db.set_kv(checkspill.STAY_KV, {})
    for why, undo in (
            ("load line", lambda: checkspill._note_host("check-host-a", cores=64, load=48.0, now=now)),
            ("stale read", lambda: checkspill._note_host("check-host-a", cores=64, load=3.0,
                                                         now=now - checkspill.SKIP_SHOW_S - 5)),
            ("unreachable", lambda: (checkspill._note_host("check-host-a", cores=64, load=3.0, now=now),
                                     checkspill._note_host("check-host-a", failed="ssh cannot reach it", now=now))),
            ("banned", lambda: (checkspill._note_host("check-host-a", cores=64, load=3.0, now=now),
                                project.set_account_setting(checkspill.NO_SPILL_KEY, ["check-host-a"])))):
        undo()
        assert checkspill.stay_local(p, cfg, now) == {}, why
    assert not p.db.kv(checkspill.STAY_KV)


def test_a_project_with_an_empty_spill_list_or_an_exclusion_is_told_why_the_pool_host_stayed_unused(
        env, tmp_path, monkeypatch):
    from ttp import checkspill, project
    p, repo, run, remote = _spill_setup(env, tmp_path, monkeypatch, [])
    project.set_account_setting(checkspill.ACCOUNT_KEY, ["check-host-a", "check-host-b"])
    _overloaded(monkeypatch)
    now = time.time()
    for h in ("check-host-a", "check-host-b"):
        checkspill._note_host(h, cores=64, load=3.0, now=now)
    got = checkspill.stay_local(p, p.config(), now)
    assert set(got) == {"check-host-a", "check-host-b"}
    assert all("own spill list is empty" in w for w in got.values()), got
    assert "check-host-a: add it to delivery.checks_spill_hosts" in _stay_events(p)[0]
    p.set_config("delivery.checks_spill_hosts", ["check-host-a"])
    p.set_config("delivery.checks_spill_exclude", ["check-host-b"])
    got = checkspill.stay_local(p, p.config(), now)
    assert got["check-host-b"] == "excluded by the project (delivery.checks_spill_exclude)"
    assert got["check-host-a"].startswith("a free slot here let the run start")
    got = checkspill.stay_local(p, p.config(), now, here="its checks cannot spill (x: needs a CLI)")
    assert got["check-host-a"] == "its checks cannot spill (x: needs a CLI)"
    checkspill._note_pick(p.name, "", ["check-host-a (its load is near its cores)"])
    got = checkspill.stay_local(p, p.config(), now, since=time.time() + 5)   # a pick before this run began is not its
    assert got["check-host-a"].startswith("a free slot here")


def test_ttp_checks_that_starts_here_overloaded_with_its_only_spill_host_excluded_tells_the_coordinator(
        env, tmp_path, monkeypatch):
    from ttp import checkspill, cli
    p, repo, run, remote = _spill_setup(env, tmp_path, monkeypatch, ["check-host-a"])
    p.set_config("delivery.checks_spill_exclude", ["check-host-a"])
    p.set_config("delivery.push_checks", ["true"])
    checkspill._note_host("check-host-a", cores=64, load=3.0)
    _overloaded(monkeypatch)
    cli.main(["checks", "--fresh"])
    (text,) = _stay_events(p)
    assert "check-host-a (excluded by the project (delivery.checks_spill_exclude))" in text
    assert "check-host-a: drop it from delivery.checks_spill_exclude" in text
    p.set_config("delivery.checks_spill_exclude", [])
    _overloaded(monkeypatch, demand=0.5)   # an idle machine: the run starts here and says nothing
    p.db.x("DELETE FROM events")
    cli.main(["checks", "--fresh"])
    assert not _stay_events(p)


def test_a_pre_run_hook_refusal_names_its_reason_and_setting_in_the_event(env, tmp_path, monkeypatch):
    from ttp import checkspill
    p, repo, run, remote = _spill_setup(env, tmp_path, monkeypatch, ["check-host-a"])
    _overloaded(monkeypatch)
    checkspill._note_host("check-host-a", cores=64, load=3.0)
    checkspill._note_pick(p.name, "", ["check-host-a (its pre-run hook says not now (checks.spill_pre_cmd): rows busy)"])
    assert checkspill.stay_local(p, p.config())
    (text,) = _stay_events(p)
    assert "rows busy" in text and "check-host-a: fix or loosen checks.spill_pre_cmd" in text


def test_a_run_with_checks_that_cannot_spill_names_that_and_a_spilled_run_with_a_local_check_says_nothing(
        env, tmp_path, monkeypatch):
    from ttp import checkspill, cli
    p, repo, run, remote = _spill_setup(env, tmp_path, monkeypatch, ["check-host-a"])
    checkspill._note_host("check-host-a", cores=64, load=3.0)
    _overloaded(monkeypatch)
    p.set_config("delivery.push_checks", [{"run": "true", "host": "local"}])
    cli.main(["checks", "--fresh"])
    (text,) = _stay_events(p)
    assert "check-host-a (its checks cannot spill (" in text
    p.db.x("DELETE FROM events")
    log = tmp_path / "where.log"
    p.set_config("delivery.push_checks", [f"pwd >> {log}", {"run": "true", "host": "local"}])
    lane = _spill_lane(p, repo)   # the slots here are busy: the run spills, keeping its local check here
    try:
        cli.main(["checks", "--fresh"])
    finally:
        lane.close()
    assert json.loads((run / "checks.json").read_text()).get("spilled_to") == "check-host-a"
    assert not _stay_events(p)
