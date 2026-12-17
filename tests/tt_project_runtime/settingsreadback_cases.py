# Loaded-settings readback (runtime/ttp/settingsreadback.py) of tests/test_tt_project_runtime.py, which runs
# this file in its own namespace (see _include_cases there).
from __future__ import annotations

_CHECK = {"name": "leftover", "run": "ttp leftover-procs {result}"}


def _alpha(tmp_path, **settings):
    base, db = _deploy_project(tmp_path, "alpha", "0.5.0")
    cfg = json.loads((base / "harness" / "project.json").read_text())
    (base / "harness" / "project.json").write_text(json.dumps({**cfg, **settings}))
    return base


def test_a_committed_hook_whose_activating_key_is_empty_reads_back_inert_and_not_verified(env, tmp_path):
    from ttp import overview
    _deploy_lib("0.5.0")
    _alpha(tmp_path)   # worker.handoff_checks and ask_gate.refuse never set: [] by default
    got = overview.deployed(names=["alpha"], needs=["worker.handoff_checks", "ask_gate.refuse"])
    (row,) = got["projects"]
    assert got["rc"] == 1 and row["state"] == 1, got["text"]
    assert [r["state"] for r in row["settings"]["readback"]] == ["inert", "inert"]
    assert "worker.handoff_checks inert (needs \"set\", loaded [])" in row["line"], row["line"]


def test_a_needed_key_the_project_has_loaded_passes_and_a_value_is_compared_exactly(env, tmp_path):
    from ttp import overview
    _deploy_lib("0.5.0")
    _alpha(tmp_path, worker={"handoff_checks": [_CHECK], "prompt_max_bytes": 1})
    got = overview.deployed(names=["alpha"], needs=["worker.handoff_checks", "worker.prompt_max_bytes=1"])
    assert got["rc"] == 0 and "settings:" not in got["text"], got["text"]
    bad = overview.deployed(names=["alpha"], needs=["worker.prompt_max_bytes=2"])
    assert bad["rc"] == 1 and "worker.prompt_max_bytes mismatch" in bad["text"], bad["text"]
    assert overview.deployed(names=["alpha"])["rc"] == 0   # no needs: only duplicates are named


def test_an_upgrade_that_duplicated_a_hook_or_list_entry_is_flagged_beside_the_version(env, tmp_path):
    from ttp import overview
    _deploy_lib("0.5.0")
    _alpha(tmp_path, worker={"handoff_checks": [_CHECK, dict(_CHECK)]}, guards={"local": ["a.py", "b.py", "a.py"]})
    got = overview.deployed(names=["alpha"])
    (row,) = got["projects"]
    assert sorted(row["settings"]["duplicates"]) == ["guards.local", "worker.handoff_checks"], row
    assert "duplicate entries in worker.handoff_checks" in got["text"] and got["rc"] == 0, got["text"]


def test_a_check_that_passed_in_a_worktree_is_not_live_until_the_project_has_loaded_its_setting(env):
    from ttp import claimcheck
    p = make(env)
    result = {"status": "done", "summary": "The hook is live and passes.", "needs_settings": ["ask_gate.refuse"]}
    mark = claimcheck.handoff_mark(result, p)
    assert "not live, not verified" in mark and "ask_gate.refuse inert" in mark, mark
    p.set_config("ask_gate.refuse", [{"label": "x", "all_of": ["y"], "reason": "z"}])
    assert "not live" not in claimcheck.handoff_mark(result, p)
    assert "not live" not in claimcheck.handoff_mark({"summary": "ok"}, p)


def test_a_disproved_no_side_effects_claim_keeps_its_false_mark_over_the_not_live_one(env):
    from ttp import claimcheck
    p = make(env)
    result = {"summary": "done", "needs_settings": ["ask_gate.refuse"], claimcheck.FALSE_KEY: ["it wrote a file"]}
    assert "false, by the run's own records" in claimcheck.handoff_mark(result, p)


def test_a_duplicated_schedule_file_entry_and_the_registered_inert_keys_show_in_the_json_row(env, tmp_path):
    from ttp import overview
    _deploy_lib("0.5.0")
    base = _alpha(tmp_path)
    (base / "harness" / "schedules.json").write_text(json.dumps([{"name": "daily"}, {"name": "daily"}]))
    (row,) = overview.deployed(names=["alpha"])["projects"]
    assert row["settings"]["duplicates"] == ["schedules.json (rejected whole)"] and "rejected whole" in row["line"]
    assert row["settings"]["inert"] == ["worker.handoff_checks", "ask_gate.refuse"] and row["state"] == 0
