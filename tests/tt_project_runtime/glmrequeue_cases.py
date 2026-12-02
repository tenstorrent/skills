# Requeue after a GLM run falls back (daemon._route_entry, route.fell_back_before) and the code arm's
# draw per task (codearm.choose) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there). Add new tests on these here.
from __future__ import annotations

_RQ_MODEL = "example-org/work-model"


def _rq_cfg():
    return {"providers": {"chat": {"endpoint": "placeholder", "base_url": "https://chat.example.invalid/v1"}},
            "route": {"glm_work": {"on": True, "model": _RQ_MODEL, "holdout": 0}}}


def _rq_daemon(p, cfg):
    from ttp import daemon
    d = daemon.Daemon.__new__(daemon.Daemon)
    d.p, d.cfg = p, cfg
    d._model_pick = lambda *a, **k: None
    return d


def _rq_fell_back(p, tid, cause):
    import json
    from ttp import route
    note = json.dumps({route.KEY: {"tier": "standard", "to": "chat", "model": _RQ_MODEL, "fallback": cause}})
    p.db.x("INSERT INTO runs(task,role,dir,status,provider,note) VALUES(?,'worker','d','failed','chat',?)",
           (tid, note))


def test_a_glm_run_that_fell_back_mid_run_is_rerun_on_the_core_provider_as_its_feed_line_says(env):
    from ttp import policyfiles, route
    p = make(env)
    (p.harness / policyfiles.FILE).write_text("src/policy_module.py\n")   # a live code arm needs the policy list
    d = _rq_daemon(p, _rq_cfg())
    for kind in ("code", "work"):
        for cause in ("failed", "timeout", "no_handoff"):
            t = p.db.task(p.db.add_task(f"{kind} {cause}", "tidy the helper and add a test", kind=kind,
                                        tier="standard", priority=3, budget_usd=1.0))
            first = d._route(t, "standard", None, 1.0, cls="routine")
            assert first and first["to"] == "chat" and first["fallback"] == "none", (kind, cause, first)
            _rq_fell_back(p, t["id"], cause)
            line = route.fallback_line(1, {"to": "chat", "fallback": cause, "tier": "standard"})
            assert "requeued at standard on the core provider" in line
            again = d._route(p.db.task(t["id"]), "standard", None, 1.0, cls="routine")
            assert again and again["fallback"] == "rerun", (kind, cause, again)   # starts on core, not GLM


def test_a_code_tasks_arm_is_drawn_once_and_kept_across_its_runs_and_fallbacks(env):
    from ttp import codearm, glmwork, policyfiles
    p = make(env)
    (p.harness / policyfiles.FILE).write_text("src/policy_module.py\n")
    for holdout in (0.0, 0.5, 0.9):
        cfg = _rq_cfg()
        cfg["route"]["glm_work"]["holdout"] = holdout
        for n in range(6):
            t = p.db.task(p.db.add_task(f"code {holdout} {n}", "tidy the helper and add a test", kind="code",
                                        tier="standard", priority=3, budget_usd=1.0))
            first = codearm.choose(p.db, cfg, t, "standard")
            drawn = glmwork.recorded(p.db, t["id"])
            p.db.set_kv(glmwork.HELD_KV, {"state": "ok", "why": "", "ts": 1.0})   # the holdout share moves
            _rq_fell_back(p, t["id"], "failed")
            for _ in range(3):
                got = codearm.choose(p.db, cfg, p.db.task(t["id"]), "standard")
                assert got["arm"] == first["arm"] and got["why"] == first["why"], (holdout, n)
                assert glmwork.recorded(p.db, t["id"]) == drawn
            p.db.set_kv(glmwork.HELD_KV, {})
