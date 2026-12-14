# GLM work route tests (glmwork.py, the daemon's _glm_route and the class-route ordering) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
# Add new glmwork tests here.
from __future__ import annotations

_GW_MODEL = "example-org/work-model"


def _gw_cfg(**over):
    return {"providers": {"chat": {"endpoint": "placeholder", "base_url": "https://chat.example.invalid/v1"}},
            "route": {"glm_work": {"on": True, "model": _GW_MODEL, **over}}}


def _gw_task(p, spec="tidy the helper and add a test", kind="work", **kw):
    t = p.db.add_task(f"{kind} task", spec, kind=kind, tier="standard", priority=3, budget_usd=1.0, **kw)
    return p.db.task(t)


def _gw_daemon(p, cfg):
    from ttp import daemon
    d = daemon.Daemon.__new__(daemon.Daemon)
    d.p, d.cfg = p, cfg
    d._model_pick = lambda *a, **k: None
    return d


def test_glm_work_is_off_by_default_and_on_with_a_model_and_its_defaults():
    from ttp import glmwork
    assert glmwork.settings({}) is None
    assert glmwork.settings({"route": {"glm_work": {"on": True}}}) is None   # no model
    assert glmwork.settings({"route": {"glm_work": {"on": False, "model": _GW_MODEL}}}) is None
    s = glmwork.settings(_gw_cfg())
    assert (s["provider"], s["model"], s["effort"], s["harness"]) == ("chat", _GW_MODEL, "max", "mini-swe-agent")
    assert (s["holdout"], s["holdout_held"], s["kinds"]) == (0.10, 0.05, ("code", "work", "question", "harness"))
    assert s["fallback"] == {"provider": "claude", "model": "sonnet", "effort": "high"}
    # the code arm's model stands in for an unset work model
    cs = {"route": {"glm_work": {"on": True}, "code_sonnet": {"glm": {"model": "example-org/code-model"}}}}
    assert glmwork.settings(cs)["model"] == "example-org/code-model"


def test_glm_work_ring_gate_keeps_a_projects_own_setting_and_is_off_without_the_flag(env):
    from ttp import glmwork
    raw = {"route": {"glm_work": {"on": False, "model": _GW_MODEL}}}
    cfg = {"route": {"glm_work": {"on": False, "model": _GW_MODEL}}}
    assert glmwork.ring_gate(cfg, "alpha", raw) is cfg and not glmwork.covered(cfg)   # its own word wins
    cfg = {"route": {"glm_work": {"model": _GW_MODEL}}}
    assert not glmwork.covered(glmwork.ring_gate(cfg, "alpha", {}))   # no ring: off


def test_a_glm_work_rollback_leaves_the_device_route_on_where_glm_device_covers_the_project(env):
    from ttp import deviceplan, glmwork, rollout
    p = make(env)
    rollout.set_ring("alpha", "0")
    rollout.set_waves("glm_work", ["alpha"])
    rollout.set_level("glm_work", rollout.AUTO, "t")
    rollout.set_level("glm_device", 0, "t")
    base = lambda: {"route": {"glm_work": {"model": _GW_MODEL, "holdout": 0}}}   # noqa: E731
    gate = lambda: glmwork.ring_gate(base(), "alpha", {})   # noqa: E731
    dev = _gw_task(p, "Rebuild the driver and run the box test.", labels=["resource:box-a-device"])
    plain = _gw_task(p)
    cfg = gate()
    assert glmwork.settings(cfg) and not glmwork.device_only(cfg) and deviceplan.on(cfg)
    assert glmwork.keeps_core(p.db, cfg, plain, "standard") == ""
    assert rollout.stop_project("glm_work", "alpha", "worse")
    cfg = gate()
    assert glmwork.device_only(cfg) and deviceplan.on(cfg) and glmwork.settings(cfg, device=True)["model"] == _GW_MODEL
    assert glmwork.keeps_core(p.db, cfg, dev, "standard") == "", "the device task keeps the GLM route"
    assert not glmwork.covered(cfg) and glmwork.settings(cfg) is None, "only the device path reads device_only"
    got = _gw_daemon(p, cfg)._route(dev, "standard", None, 1.0, cls="routine")
    assert got and got[glmwork.KEY] == "glm"
    chat = {"endpoint": "placeholder", "base_url": "https://chat.example.invalid/v1", "routes": [{"model": "m-rule"}]}
    cfg["providers"] = {"chat": chat}
    off = lambda c: _gw_daemon(p, c)._route(plain, "standard", None, 1.0, cls="routine")   # noqa: E731
    without = {**cfg, "route": {k: v for k, v in cfg["route"].items() if k != "glm_work"}}
    assert off(cfg) and off(cfg) == off(without), "a plain run routes as it did before the rollback (its rule route)"
    rollout.stop_project("glm_device", "alpha", "device harm")   # glm_device's own stop still turns the route off
    cfg = gate()
    assert not glmwork.covered(cfg) and not deviceplan.on(cfg) and glmwork.settings(cfg, device=True) is None
    rollout.arm("glm_device", project="alpha")
    own = glmwork.ring_gate(base(), "alpha", {"route": {"glm_work": {"on": False}}})
    assert not glmwork.device_only(own), "a project's own glm_work setting still wins"


def test_glm_work_keeps_every_protected_run_on_core(env):
    """Coordinator, plan, review, verdict, deep, pins, outside text, retries, GLM bounces, person-facing, design
    or optimization, device and off-list kinds stay on core; a plain work, question, harness or code run may go."""
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda t, tier="standard", cls=None, picked=None: glmwork.keeps_core(p.db, cfg, t, tier, cls, picked)
    for kind in ("work", "question", "harness", "code"):
        assert kc(_gw_task(p, kind=kind)) == "", kind
    assert kc(_gw_task(p), cls="coordinator") == "coordinator"
    assert kc(_gw_task(p, kind="plan")) == "plan"
    assert kc(_gw_task(p, kind="review")) == "review"
    assert kc(_gw_task(p, "Say whether the fix holds and return a verdict: pass or fail.")) == ""   # only a review keeps one
    assert kc(_gw_task(p), tier="deep") == "deep"
    assert kc(_gw_task(p, labels=["user_deep"])) == "deep"
    assert kc(_gw_task(p, provider="claude")) == "pin"
    assert kc(_gw_task(p, model="opus")) == "pin"
    assert kc(_gw_task(p, labels=["untrusted_input"])) == "untrusted"
    assert kc(_gw_task(p), picked={"by": "retry"}) == "retry"
    assert kc(_gw_task(p, reply_chat="chat-1")) == ""   # Opus writes the post (writeup.py), GLM does the work
    assert kc(_gw_task(p, "Tidy it.\nThen post a comment on the GitHub issue saying it is fixed.")) == ""   # a draft the coordinator relays
    assert kc(_gw_task(p, "Tidy it.\nconclusion: the tidy-up is done")) == ""   # that hand-off reaches only the coordinator
    off = _gw_cfg(person_writeup=False)
    assert glmwork.keeps_core(p.db, off, _gw_task(p, reply_chat="chat-1"), "standard") == "person"
    noredirect = {**cfg, "route": {**cfg["route"], "glm_refusals": {"redirect": False}}}
    assert glmwork.keeps_core(p.db, noredirect, _gw_task(p, "Notify the user in chat."), "standard") == "person"
    assert kc(_gw_task(p, "Optimize the scheduler's queue scan.")) == "design"
    assert kc(_gw_task(p, "Redesign the push queue.")) == "design"
    assert kc(_gw_task(p, "Propose a plan for the new cache layer.")) == "design"
    assert kc(_gw_task(p, labels=["needs_device"])) == "device"
    assert kc(_gw_task(p, "Run the soak on the box.")) == "device"
    assert kc(_gw_task(p, kind="ops")).startswith("kind ")
    assert kc(_gw_task(p, "Fix it. urgent: the user waits")) == ""   # urgent goes to GLM unless keep_urgent
    assert glmwork.keeps_core(p.db, _gw_cfg(keep_urgent=True), _gw_task(p, "Fix it.\nurgent: the user waits"),
                              "standard") == "urgent"


def test_glm_work_design_and_device_keepers_read_only_the_tasks_own_goal(env):
    """Design and device words in a Context or Restrictions block keep nothing; the goal's design words, a
    judgment phrase, a review of another task, device resources and a device or broker goal still keep the run on core.
    Metric and debug words are no design (they mostly name fixes, deflakes and measurements)."""
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda spec, title=None, kind="work", **kw: glmwork.keeps_core(
        p.db, cfg, p.db.task(p.db.add_task(title or f"{kind} task", spec, kind=kind, tier="standard", priority=3,
                                           budget_usd=1.0, **kw)), "standard")
    quoted = "\nContext:\n- In the user's words: 'everything but deep thinking, optimization, and human interaction'"
    assert kc("Fix the flaky test." + quoted, kind="code") == ""
    for goal in ("Optimize the review sweep.", "Design the release ring.", "Write up the architecture of X."):
        assert kc(goal + quoted) == "design", goal
    assert kc("Tidy the helper.", title="Optimize the review sweep") == "design"   # the title is goal text
    for goal in ("Measure latency of the push queue.", "Find the root cause of the flaky test.",
                 "Take an optimistic lock on the row.", "Bisect the throughput drop and fix perf."):
        assert kc(goal) == "", goal
    assert kc("Weigh the trade-offs of both caches.") == "design"   # codearm.JUDGMENT in the goal
    assert kc("Tidy it.\nReturn: the diff.\nNotes: optimize the review sweep later.") == "design"   # no Context: whole
    assert kc("Read the runs and say if it holds.", title="Device A/B review of #12 (second reviewer)",
              kind="question") == "review"
    assert kc("Apply the findings.", title="Fix review #12: tidy the helper", kind="code") == ""
    rules = "Fix the flaky push test.\n\nRestrictions (binding):\n- No reset, reboot or power cycle of any box."
    assert kc(rules) == "" and kc(rules.replace("Restrictions (binding):", "context:")) == ""
    assert kc("Fix the flaky push test.", labels=["resource:box-a-device"]) == "device"
    assert kc("Power cycle the box, then rerun the test." + quoted) == "device"
    broker = "Land the stack.\n2. Run one smoke on the exact sha on box-a through its device broker."
    assert kc(broker) == "device" and kc(broker.replace("2.", "Context:\n- device work only")) == ""
    assert kc("Fix the broker queue sort.", kind="code") == ""
    assert kc("Land it, then one smoke on the head through box-a's tt-device broker.") == "device"
    assert kc("Add preemptable broker jobs to the runner; test it with tt-device-mcp.", kind="code") == ""
    for title in ("Fix review of #12: x", "Fix review #12: x", "Fix re-review #12: x"):
        assert kc("Apply it.", title=title) == "", title
    for title in ("Review #12: x", "Re-review #12: x"):
        assert kc("Apply it.", title=title) == "review", title


def test_glm_work_a_spec_that_commits_in_the_harness_tree_keeps_the_run_on_core(env):
    """A spec that has the run deliver into the harness tree commits outside its worktree on projects
    whose harness repo sits beside the checkout, so the guard bounces every such run; the goal line
    alone keeps the run on core, and a Context-only mention keeps nothing."""
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda spec, title=None, kind="work": glmwork.keeps_core(
        p.db, cfg, _gw_task(p, spec, kind=kind, **({} if title is None else {"title": title})), "standard")
    assert kc("Fix the watcher so episodes are stable.\nDeliver by committing in the harness repo (no remote).") \
        .startswith("harness")
    assert kc("Fix it.\nReturn: commit sha in the harness repo (no remote, no push).").startswith("harness")
    assert kc("Commit in the harness repo only, with no push.").startswith("harness")
    assert kc("Fix it.\n\nContext:\n- The harness repo holds the script; read it only.") == ""
    assert kc("Commit on your branch.", kind="code") == ""
    assert kc("Fix it in your worktree; do not commit in the harness repo.") == ""


def test_glm_work_a_task_needing_a_step_the_guard_refuses_runs_on_core_and_is_no_bounce(env):
    """A spec whose goal names a step the GLM guard refuses (a ttp control call, the project's database, a device
    reset) runs on core up front with the reason recorded, so the guard never refuses it mid-run and it counts as no
    GLM bounce; read-only ttp calls, a plain code task, a negated mention and a Context-only mention keep the GLM arm."""
    from ttp import codearm, glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda spec, **kw: glmwork.keeps_core(p.db, cfg, _gw_task(p, spec, **kw), "standard")
    for spec in ("Fix the arm flag, then run `ttp rollout arm glm_work` to turn it on.",
                 "Tell the other project with ttp note --to peer that it is fixed.",
                 "Read the rows in the project.db and tidy them."):
        got = kc(spec, kind="code")
        assert got.startswith("guard: the task needs a step the GLM guard refuses"), spec
        t = _gw_task(p, spec, kind="code")
        assert codearm.stays(p.db, cfg, t, "standard").startswith("guard: the task needs a step")   # kept up front
        assert not codearm.bounced(p.db, t["id"])   # it never started on GLM, so the judge has no bounce to count
    assert kc("Fix the helper and add a test.", kind="code") == ""
    assert kc("Check `ttp status` and `ttp task show 5`, then fix the helper.", kind="code") == ""
    assert kc("Fix the helper. Never run ttp rollout arm here.", kind="code") == ""
    assert kc("Fix the helper.\n\nContext:\n- The old flow ran ttp rollout arm by hand.", kind="code") == ""
    assert codearm.stays(p.db, cfg, _gw_task(p, "Fix the helper and add a test.", kind="code"), "standard") == ""


def test_glm_work_a_spec_that_writes_a_live_copy_keeps_the_run_on_core(env):
    """A spec whose step writes the live copy a project runs from (a live bin sync, fast-forwarding live refs) needs a
    write the GLM guard refuses, so it runs on core and its bounce is a routing miss; a negated mention and a plain fix
    keep the GLM arm."""
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda spec, kind="code": glmwork.keeps_core(p.db, cfg, _gw_task(p, spec, kind=kind), "standard")
    for spec in ("Fix the guard script.\nCommit where it is versioned, following its usual practice (live-bin-sync).",
                 "Fast-forward the live refs to the fixed commit, then run the audit.",
                 "Fix the helper and sync it into the live bin."):
        assert kc(spec).startswith("guard: the task writes a live copy"), spec
        assert glmwork.spec_keeps(_gw_task(p, spec, kind="code"), cfg).startswith("guard: the task writes a live copy")
    assert kc("Fix the helper and add a test.") == ""
    assert kc("Fix the helper in your worktree; do not sync it into the live bin.") == ""


def test_glm_work_a_spec_that_reads_through_a_connector_keeps_the_run_on_core(env):
    """The GLM guard refuses every connector tool and a `gh search`, so a spec that tells the run to read Slack, Jira
    or a GitHub code search, or to call a connector tool, runs on core; a passing mention, a service named as code, a
    negated read and a read named only in the Context keep the GLM arm."""
    from ttp import glmguard, glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda spec: glmwork.keeps_core(p.db, cfg, _gw_task(p, spec, kind="code"), "standard")
    for spec in ("Search Slack for the thread about the flaky test, then fix the test.",
                 "Read the Jira issue and its comments, then write the fix.",
                 "Fix the test. First check Slack for the failing run's link.",
                 "Get the Jira issue PROJ-123 and fix what it reports.",
                 "Find the thread on Slack about the crash and fix the parser.",
                 "Open the Confluence page with the format and update the parser to match.",
                 "Use the Slack connector to read the report, then fix the parser.",
                 "Search GitHub code for the callers and update them.",
                 "Search GitHub for the callers and update them.",
                 "Look at the Jira ticket PROJ-12 and fix it.",
                 "Look in Slack for the crash report and fix it.",
                 "Review the Slack thread about the crash and fix the bug.",
                 "Summarize the Slack discussion about the format, then fix the parser.",
                 "Using Slack search, find the report, then fix the parser.",
                 "Run `gh search code parse_args` to find the callers, then fix them.",
                 "Call mcp__claude_ai_Slack__slack_search_public for the report, then fix the parser."):
        assert kc(spec).startswith("guard: the task reads through a connector"), spec
    for spec in ("Fix the parser; the Slack report has the trace.",
                 "Fix the Jira key format check in the parser and add a test.",
                 "Fix the parser; do not search Slack, the trace is in the spec.",
                 "Read slack_post.py and fix its parser.",
                 "Fix how aitag labels mcp__claude_ai_Slack__ tools.",
                 "Search the repo for callers of slack.send and update them.",
                 "Add a search box to the Slack notifier settings page.",
                 "Fix the regex that reads Jira keys from commit messages.",
                 "Pull the latest main and fix the Jira key parser.",
                 "Query the database for tasks with a jira label and list them.",
                 "Look up how the slack module formats messages and fix the wrap.",
                 "Read the Slack notifier code and fix its retry.",
                 "Update docs for `gh search` usage in README.",
                 "Read the GitHub issue and fix it.",
                 "Check the GitHub PR comments and address them.",
                 "Get the Slack token check right in the config loader.",
                 "Fix the parser. See the Slack thread link in the report.",
                 "Fix the parser.\n\nContext:\n- The report came from a Slack search; read the Jira issue for history."):
        assert kc(spec) == "", spec
    payload = lambda tool: {"tool_name": tool, "tool_input": {}, "cwd": str(p.root)}
    assert glmguard.tool_refusal(payload(glmguard.CONNECTOR + "claude_ai_Slack__slack_search_public"), {})
    assert glmguard._gh_posts(["gh", "search", "code", "parse_args"]), "a gh search is no read the guard allows"


def test_glm_work_bounce_keeps_the_task_on_core(env, monkeypatch):
    from ttp import codearm, glmwork
    p = make(env)
    t = _gw_task(p, kind="code")
    monkeypatch.setattr(codearm, "bounced", lambda db, tid: tid == t["id"])
    assert glmwork.keeps_core(p.db, _gw_cfg(), t, "standard") == "bounced"


def test_glm_work_holdout_coin_is_seeded_recorded_and_drops_to_the_held_share_once_quality_holds(env):
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    side = [glmwork.coin(i, 0.10) for i in range(4000)]
    assert side == [glmwork.coin(i, 0.10) for i in range(4000)]   # seeded: the same side each time
    assert 0.07 < sum(side) / 4000 < 0.13
    assert 0.03 < sum(glmwork.coin(i, 0.05) for i in range(4000)) / 4000 < 0.07
    assert glmwork.holdout(p.db, cfg) == 0.10
    assert glmwork.mark_held(p.db, {"state": "ok", "why": "quality holds"}, now=5.0)
    assert not glmwork.mark_held(p.db, {"state": "ok", "why": "again"}, now=6.0)   # unchanged
    assert glmwork.holdout(p.db, cfg) == 0.05
    assert glmwork.mark_held(p.db, {"state": "worse", "why": "pass rate down"}, now=7.0)
    assert glmwork.holdout(p.db, cfg) == 0.10
    t = _gw_task(p)
    assert glmwork.arm(p.db, cfg, t, peek=True) and glmwork.recorded(p.db, t["id"]) is None   # peek: not kept
    a = glmwork.arm(p.db, cfg, t)
    assert a["arm"] in ("glm", "holdout") and glmwork.recorded(p.db, t["id"])["arm"] == a["arm"]
    assert p.db.kv(f"{glmwork.ARM_KV}{t['id']}")["share"] == 0.10   # the arm is logged per task
    every = _gw_cfg(holdout=1.0)
    h = _gw_task(p)
    assert glmwork.arm(p.db, every, h)["arm"] == "holdout"


def test_glm_work_routes_work_question_harness_runs_to_the_chat_model_and_keeps_plans_and_reviews_on_core(env):
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg(holdout=0)
    d = _gw_daemon(p, cfg)
    for kind in ("work", "question", "harness"):
        t = _gw_task(p, kind=kind)
        got = d._route(t, "standard", None, 1.0, cls="routine")
        assert got and got["to"] == "chat" and got["model"] == _GW_MODEL and got[glmwork.KEY] == "glm", kind
        assert got["pick_effort"] == "max" and got["fallback"] == "none", kind
        assert d._route(t, "deep", None, 1.0, cls="hard") is None, kind
    for kind in ("plan", "review"):
        assert d._route(_gw_task(p, kind=kind), "standard", None, 1.0, cls="routine") is None, kind
    got = d._route(_gw_task(p, reply_chat="chat-1"), "standard", None, 1.0)
    assert got and got["to"] == "chat" and got[glmwork.KEY] == "glm"   # GLM does the work; Opus writes the post
    held = _gw_daemon(p, _gw_cfg(holdout=1.0))
    assert held._route(_gw_task(p), "standard", None, 1.0, cls="routine") is None   # the Claude holdout


def test_glm_work_untrusted_ok_ships_off_and_lifts_only_the_untrusted_keeper(env):
    """route.glm_work.untrusted_ok: off, a task labelled untrusted_input keeps core at keeps_core, route.eligible
    and the daemon's route; on, it may take the GLM routes while every other keeper still applies."""
    from ttp import codearm, glmwork, policyfiles, route
    p = make(env)
    (p.harness / policyfiles.FILE).write_text("src/policy_module.py\n")   # a live arm needs the policy list
    off, on = _gw_cfg(holdout=0), _gw_cfg(holdout=0, untrusted_ok=True)
    assert glmwork.settings(off)["untrusted_ok"] is False and not glmwork.untrusted_ok(off)
    assert glmwork.untrusted_ok(on) and not glmwork.untrusted_ok({"route": {"glm_work": {"untrusted_ok": True}}})
    bad, code = _gw_task(p, labels=["untrusted_input"]), _gw_task(p, kind="code", labels=["untrusted_input"])
    assert glmwork.keeps_core(p.db, off, bad, "standard") == "untrusted"
    assert glmwork.keeps_core(p.db, on, bad, "standard") == ""
    assert glmwork.keeps_core(p.db, on, _gw_task(p, labels=["untrusted_input", "user_deep"]), "standard") == "deep"
    assert glmwork.keeps_core(p.db, on, _gw_task(p, kind="plan", labels=["untrusted_input"]), "standard") == "plan"
    assert not route.eligible(bad, None) and not route.eligible(bad, None, glmwork.untrusted_ok(off))
    assert route.eligible(bad, None, glmwork.untrusted_ok(on))
    assert not route.eligible({**bad, "kind": "review"}, None, True) and not route.eligible(bad, {"by": "retry"}, True)
    assert _gw_daemon(p, off)._route(bad, "standard", None, 1.0, cls="routine") is None
    got = _gw_daemon(p, on)._route(bad, "standard", None, 1.0, cls="routine")
    assert got and got["to"] == "chat" and got[glmwork.KEY] == "glm"
    assert codearm.stays(p.db, off, code, "standard") == "untrusted" and codearm.stays(p.db, on, code, "standard") == ""
    assert _gw_daemon(p, off)._route(code, "standard", None, 1.0, cls="routine") is None
    got = _gw_daemon(p, on)._route(code, "standard", None, 1.0, cls="routine")
    assert got and got[codearm.KEY] == "glm" and got[glmwork.KEY] == "glm"


def test_glm_work_takes_code_tasks_through_the_guarded_code_arm(env):
    from ttp import codearm, glmwork, policyfiles
    p = make(env)
    (p.harness / policyfiles.FILE).write_text("src/policy_module.py\n")   # a live arm needs the policy list
    cfg = _gw_cfg(holdout=0)
    s = codearm.settings(cfg)
    assert s and s["glm_work"] and s["share"] == 1.0 and s["model"] == _GW_MODEL and s["harness"] == "mini-swe-agent"
    t = _gw_task(p, kind="code")
    assert codearm.choose(p.db, cfg, t, "standard")["run"] == "glm"
    got = _gw_daemon(p, cfg)._route(t, "standard", None, 1.0, cls="routine")
    assert got and got["to"] == "chat" and got[codearm.KEY] == "glm" and got[glmwork.KEY] == "glm"
    person = _gw_task(p, "Fix it, then post a comment on the GitHub issue.", kind="code")
    assert codearm.choose(p.db, cfg, person, "standard")["run"] == "glm", "the post is a draft the coordinator relays"
    conclusion = _gw_task(p, "Fix it.\nconclusion: the fix is in", kind="code")
    assert codearm.choose(p.db, cfg, conclusion, "standard")["run"] == "glm", "a conclusion line alone keeps nothing"
    noredirect = {**cfg, "route": {**cfg["route"], "glm_refusals": {"redirect": False}}}
    assert codearm.choose(p.db, noredirect, person, "standard")["run"] == "claude", "redirect off: the post stays on Opus"


def test_glm_device_routes_device_work_by_its_need_whatever_its_kind(env):
    """A task that needs a device takes the GLM device route on a glm_device project, filed as code or as work;
    off glm_device, a review naming a device, and code with no device need route as before."""
    from ttp import codearm, deviceplan, glmwork, policyfiles
    p = make(env)
    (p.harness / policyfiles.FILE).write_text("src/policy_module.py\n")
    dev, off = _gw_cfg(holdout=0, device=True), _gw_cfg(holdout=0)
    box = ["resource:box-a-device"]
    route = lambda cfg, t: _gw_daemon(p, cfg)._route(t, "standard", None, 1.0, cls="routine")   # noqa: E731
    code = _gw_task(p, "Rebuild the driver and run the box test.", kind="code", labels=box)
    assert deviceplan.device(code, dev) and deviceplan.on(dev) and not deviceplan.on(off)
    assert codearm.stays(p.db, dev, code, "standard") == ""
    got = route(dev, code)
    assert got and got["to"] == "chat" and got[codearm.KEY] == "glm" and got[glmwork.KEY] == "glm"
    assert codearm.stays(p.db, off, code, "standard") == "device" and route(off, code) is None
    work = _gw_task(p, "Rebuild the driver and run the box test.", labels=box)
    got = route(dev, work)
    assert got and got[glmwork.KEY] == "glm" and codearm.KEY not in got and route(off, work) is None
    review = _gw_task(p, "Review the box test change.", kind="review", labels=box)
    assert route(dev, review) is None and glmwork.keeps_core(p.db, dev, review, "standard") == "review"
    plain = _gw_task(p, kind="code")
    for cfg in (dev, off):
        assert codearm.stays(p.db, cfg, plain, "standard") == "" and route(cfg, plain)[codearm.KEY] == "glm"


def test_glm_work_fallback_names_sonnet_for_endpoint_refusals_only(env):
    from ttp import glmwork
    cfg = _gw_cfg()
    for why in ("down", "rate_limit", "busy_wait_expired", "slots", "model_missing"):
        assert glmwork.fallback(cfg, why) == {"provider": "claude", "model": "sonnet", "effort": "high"}, why
    for why in ("none", "rerun", "escalated"):
        assert glmwork.fallback(cfg, why) is None, why
    assert glmwork.fallback({}, "down") is None
    own = _gw_cfg(fallback={"model": "haiku"})
    assert glmwork.fallback(own, "down")["model"] == "haiku"


def test_glm_work_logs_starts_fallbacks_and_waits_per_hour_and_prunes_old_hours(env):
    from ttp import glmwork
    p = make(env)
    now = 1_000_000_000.0
    glmwork.log_hour(p.db, "none", 2.0, now)
    glmwork.log_hour(p.db, "rate_limit", 30.0, now)
    glmwork.log_hour(p.db, "rate_limit", None, now)
    h = glmwork.hours(p.db)[0]
    assert (h["starts"], h["fallbacks"], h["wait_s"]) == (3, {"rate_limit": 2}, 32.0)
    glmwork.log_hour(p.db, "none", 0, now + 60 * 3600)
    assert len(glmwork.hours(p.db)) == 1   # the hour 60 h back is pruned


def test_a_class_route_runs_every_keep_core_check_first(env, monkeypatch):
    """A run class that routes to chat moves a plain work run there, while a conclusion, deep-tier, device or
    question run stays on core: the class route returns only after the floor and protected checks."""
    from ttp import runclass
    p = make(env)
    d = _gw_daemon(p, {"providers": {"chat": {"endpoint": "placeholder", "base_url": "https://chat.example.invalid/v1"}}})
    d._code_arm = lambda *a, **k: None
    monkeypatch.setattr(runclass, "target", lambda *a, **k: {"to": "chat", "model": _GW_MODEL, "rule": None})
    d._route_entry = lambda task, tier, name, model, now, rule=None, cls=None, core_only=False, **k: (
        None if core_only else {"to": name, "model": model})
    route = lambda t, tier="standard": d._route(t, tier, None, 1.0, cls="routine")   # noqa: E731
    assert route(_gw_task(p)) == {"to": "chat", "model": _GW_MODEL}
    assert route(_gw_task(p, spec="tidy the helper and add a test\nconclusion: the helper is tidy")) is None   # no GLM work route here: the floor keeps it
    assert route(_gw_task(p, spec="tidy the helper", reply_chat="chat-1")) is None   # no GLM work route here: the floor keeps it
    assert route(_gw_task(p), tier="deep") is None
    assert route(_gw_task(p, spec="reset the device and rerun the hang on the board")) is None
    assert route(_gw_task(p, kind="question")) is None


def test_rank_exclude_keeps_a_model_off_every_ranking_and_stand_in_list(env):
    from ttp import modeldemote, modelrank
    cfg = {"providers": {"chat": {"model_ranking": ["example-org/big", "example-org/small", "example-org/mid"],
                                  "class_ranking": {"routine": ["example-org/small", "example-org/mid"]},
                                  "rank_exclude": ["example-org/small"]}}}
    assert modelrank.excluded(cfg) == {"example-org/small"}
    assert modelrank.ranking(cfg) == ["example-org/big", "example-org/mid"]
    assert modeldemote.class_ranking(cfg, "routine") == ["example-org/mid"]
    p = make(env)
    assert "example-org/small" not in modelrank.standins(p.db, cfg, "example-org/big", 1.0)
    assert modelrank.excluded({"providers": {"chat": {"rank_exclude": 5}}}) == set()   # malformed: none


def test_a_glm_work_start_the_endpoint_refuses_runs_on_sonnet_high_and_its_note_names_it(env, monkeypatch):
    """#1924: no silent substitution: the fallback's model is in the run note and counted for the hour."""
    from ttp import configwho, glmwork, route, runclass
    from ttp import daemon as dmod
    p = make(env)
    p.set_config("core_provider", "claude")
    _route_config(p, route=None)
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "holdout": 0}, by=configwho.by("user", via="cli"))
    monkeypatch.setattr(dmod.route, "cooling", lambda db, name, now: "rate_limit")
    d = dmod.Daemon(p.base)
    prov, tier, note = _route_dispatch(p, d, monkeypatch, title="sum the logs", kind="work", tier="standard")
    assert prov == "claude" and note[route.KEY]["fallback"] == "rate_limit"
    assert note[route.KEY]["fallback_model"] == "sonnet"
    assert note[runclass.CHEAP_KEY]["model"] == "sonnet" and note[runclass.CHEAP_KEY]["effort"] == "high"
    assert glmwork.hours(p.db)[0]["fallbacks"] == {"rate_limit": 1}


def test_a_glm_hand_off_asking_for_opus_or_deep_bounces_fresh_to_opus_with_its_summary_and_the_switch_restores_the_old_way():
    """Lever 8: a GLM run on either route whose hand-off has needs_opus, or needs_deep on any end
    but done, is a bounce (requeued fresh on Opus, no attempt); route.glm_work.bounce false keeps the old way."""
    import inspect
    from ttp import daemon, glmwork
    on, off = _gw_cfg(), _gw_cfg(bounce=False)
    assert glmwork.bounce_on(on) and glmwork.bounce_on({}) and not glmwork.bounce_on(off)
    deep = {"status": "failed", "needs_deep": "the race needs a trace I cannot read", "summary": "found two writers"}
    assert glmwork.bounce_reason(deep, on) == "needs deep thinking: the race needs a trace I cannot read"
    assert glmwork.bounce_reason({**deep, "status": "done"}, on) == ""   # done work stands
    opus = {"status": "blocked", "needs_opus": "the spec leaves the default open", "summary": "read both"}
    assert glmwork.bounce_reason(opus, on) == "the spec leaves the default open"
    assert glmwork.bounce_reason({"status": "blocked", "summary": "waiting on a lock"}, on) == ""
    assert glmwork.bounce_reason(deep, off) == "" and glmwork.bounce_reason(opus, off) == ""
    assert glmwork.bounce_reason(None, on) == "" and glmwork.bounce_reason("x", on) == ""
    c = glmwork.contract()
    assert "needs_opus" in c and "needs_deep" in c and "restarts fresh on Opus" in c and "ttp push" in c
    fin = inspect.getsource(daemon.Daemon.finish_run)
    assert 'glmwork.bounce_reason(_read_result(run_dir / RESULT_FILE), self.cfg)' in fin
    assert '"glm" in (routed.get(codearm.KEY), routed.get(glmwork.KEY))' in fin
    assert "its hand-off said: " in fin   # the bounced run's own summary reaches the fresh run's prompt
    assert "prompt += contract()" in inspect.getsource(glmwork.run_lines)
    assert "glmwork.run_lines(self.cfg, task, routed, run_prov, note)" in inspect.getsource(daemon.Daemon)
    assert "ttp slop --diff" in glmwork.size_check()


def test_a_tt_arm_code_prompt_says_to_stay_in_the_given_worktree():
    import inspect
    from ttp import daemon, glmwork
    got = glmwork.code_lines(True)
    assert "git worktree add" in got and "under `/tmp`" in got and "worktree you were given" in got
    assert glmwork.NO_COMMIT_LINE in got and glmwork.COMPARE_LINE in got   # the earlier lines still ride along
    assert "code_lines(" in inspect.getsource(glmwork.run_lines)   # the daemon appends it for a TT run on code


def test_the_self_check_step_is_in_the_prompt_of_a_glm_code_run_only():
    import inspect
    from ttp import daemon, glmwork
    got = glmwork.code_lines()
    assert glmwork.SELF_CHECK_LINE in got and all(f"`{x}:`" in got for x in glmwork.SELF_LABELS)
    assert 'if on_glm and task.get("kind") == "code":\n        prompt += code_lines(' in inspect.getsource(glmwork.run_lines)
    assert "glmwork.run_lines(" in inspect.getsource(daemon.Daemon)
    assert glmwork.SELF_CHECK_LINE not in glmwork.contract()   # a non-code GLM run gets none


def _gw_run(p, task, status):
    p.db.x("INSERT INTO runs(task,role,dir,status) VALUES(?,'worker','d',?)", (task["id"], status))


def test_glm_work_retry_after_an_infrastructure_failure_stays_on_glm_but_one_after_a_finished_attempt_goes_to_core(env):
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    retry = {"by": "retry"}
    for end in ("failed", "timeout", "stalled", "lost", "request_error", "killed"):
        t = _gw_task(p)
        _gw_run(p, t, end)
        assert glmwork.keeps_core(p.db, cfg, p.db.task(t["id"]), "standard", None, retry) == "", end
    done = _gw_task(p)
    _gw_run(p, done, "ok")   # ended clean with no hand-off: a finished attempt
    assert glmwork.keeps_core(p.db, cfg, p.db.task(done["id"]), "standard", None, retry) == "retry"
    handed = _gw_task(p)
    _gw_run(p, handed, "failed")
    p.db.x("UPDATE tasks SET result=? WHERE id=?", ('{"status": "failed"}', handed["id"]))
    assert glmwork.keeps_core(p.db, cfg, p.db.task(handed["id"]), "standard", None, retry) == "retry"   # GLM finished and failed


def test_glm_work_only_an_instruction_to_a_person_keeps_a_run_on_core(env):
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda spec: glmwork.keeps_core(p.db, cfg, _gw_task(p, spec), "standard")
    for spec in ("Fix the comment handler so github threads render.",
                 "The code posts a message to slack on failure; fix its retry.",
                 "Refactor ttp notify output.", "Add a test for the Jira client's reply parsing."):
        assert kc(spec) == "", spec
    posts = ("Then post a summary to the Slack channel.", "Please reply to the user with the numbers.",
             "Run gh pr comment with the summary.", "Notify the user in chat when it lands.")
    report = ("Daily report. Read-only. The coordinator posts your result in chat; do not post to any chat "
              "yourself.\nReturn: a one-line verdict first, then a small table.\n\nconclusion: the report text.")
    for spec in (*posts, report):   # with the outward-drafts redirect on (default), GLM works and the post is a draft
        assert kc(f"Fix the helper.\n{spec}") == "", spec   # a goal line that opens with a post is a post (below)
    noredirect = {**cfg, "route": {**cfg["route"], "glm_refusals": {"redirect": False}}}
    assert glmwork.keeps_core(p.db, noredirect, _gw_task(p, report), "standard") == ""   # a conclusion line alone keeps nothing
    for spec in posts:
        assert glmwork.keeps_core(p.db, noredirect, _gw_task(p, spec), "standard") == "person", spec


def test_a_run_that_started_on_the_glm_work_route_is_not_policy_bounced_after_a_rollback_took_the_route():
    import inspect
    from ttp import daemon
    fin = inspect.getsource(daemon.Daemon.finish_run)
    gate = fin[fin.index("bounce = self._policy_bounce(r)") - 400:fin.index("bounce = self._policy_bounce(r)")]
    # the run's own note names the route it took; the config at its end (the route rolled back mid-run) does not
    assert 'routed.get(glmwork.KEY) != "glm"' in gate and "glmwork.settings" not in gate


def test_one_rule_reads_the_tasks_own_words_for_every_keeper(env):
    """modelpick.hard (route.protected, modelpick.rules) and glmwork.keeps_core read the same words of a spec: the
    title and the goal above its first Context line, without quoted text. A quoted user order listing optimization
    keeps the run off neither; the task's own words keep both; a hard word below Context or in a data span keeps neither."""
    from ttp import glmwork, modelpick, route
    p = make(env)
    covered, plain = _gw_cfg(), {}
    quote = "User msg #1 (verbatim): 'everything but deep thinking, optimization and design a plan stays on Opus.'"
    span = "⟦abcd1234 data: finding⟧ root cause: a deadlock in the queue ⟦/abcd1234⟧"
    cases = {"quoted order": (f"Fix the arm.\n{quote}\nSaid “performance”.", False),
             "own words": (f"Optimize the coin flip.\n{quote}", True),
             "below context": (f"Fix the arm.\nContext:\nOptimize the arm; a root cause hunt.\n{quote}", False),
             "data span": (f"Fix the arm.\n{span}\n> optimize the latency", False)}
    for name, (spec, keeps) in cases.items():
        t = _gw_task(p, spec, kind="code")
        assert modelpick.hard(t) is keeps, name
        assert (route.protected(p.db, plain, t, "standard") == "optimization") is keeps, name
        assert (glmwork.keeps_core(p.db, covered, t, "standard") == "design") is keeps, name
    dev = "Run it through the device broker."
    assert glmwork.keeps_core(p.db, covered, _gw_task(p, f"Fix the arm.\n{dev}", kind="code"), "standard") == "device"


def test_the_device_keeper_reads_quoted_commands_as_the_tasks_own(env):
    """The design and hard-work keepers drop quoted words (someone else's order), but a quoted device command is
    the task's own instruction: with glm_device off it keeps the run on core. A device word only inside a data
    span or a `>` line keeps nothing."""
    from ttp import glmwork
    p = make(env)
    covered = _gw_cfg()
    keeps = lambda spec: glmwork.keeps_core(p.db, covered, _gw_task(p, spec, kind="code"), "standard")
    assert keeps('Fix the reset path.\nVerify with "tt-smi -r 0" and check the board comes back.') == "device"
    assert keeps("Fix the reset path.\nVerify with 'tt-smi -r 0' and check the board comes back.") == "device"
    assert keeps("Fix the arm.\nUser said 'run it through the device broker'.") == "device"
    assert keeps("Fix the arm.\n⟦abcd1234 data: log⟧ ran tt-smi -r 0 through the device broker ⟦/abcd1234⟧") == ""
    assert keeps("Fix the arm.\n> ran tt-smi -r 0 through the device broker") == ""


def test_a_glm_code_run_spends_an_opus_advisor_call_on_a_correctness_review_of_its_final_diff(env, monkeypatch):
    from ttp import configwho
    from ttp import daemon as dmod
    p = make(env)
    p.set_config("core_provider", "claude")
    _route_config(p, route=None)
    for advisor in (True, False):
        p.set_config("route.glm_work", {"on": True, "model": _GW_MODEL, "holdout": 0, "advisor": advisor},
                     by=configwho.by("user", via="cli"))
        prompts = []
        prov, _tier, _note = _route_dispatch(p, dmod.Daemon(p.base), monkeypatch, prompts,
                                             title=f"fix the parser {advisor}", kind="code", tier="standard")
        step = prompts[-1].split("## Before you hand off: the correctness review", 1)
        assert prov == "chat" and len(step) == 2
        # With the advisor on, one of its calls reviews the final diff for correctness, and none is spent on the
        # size lane; without it the run reviews its diff itself and is never sent to a command it cannot use.
        assert ("| ttp advise -`" in step[1]) is advisor and ("not through `ttp advise`" in step[1]) is advisor
        # The self-review is there with the advisor on too, so a run whose advisor calls are used up still has it.
        assert "Reread your diff as that reviewer" in step[1] and "most likely to break it in your self_check" in step[1]
        assert "`git grep` callers and old spellings" in step[1] and "real parser or command" in step[1]
        assert "compare their assertions and behaviour coverage with the base" in step[1]


def _gw9846_kc(p, spec, kind="code", title=None):
    from ttp import glmwork
    t = p.db.add_task(title or f"{kind} task", spec, kind=kind, tier="standard", priority=3, budget_usd=1.0)
    return glmwork.keeps_core(p.db, _gw_cfg(), p.db.task(t), "standard")


def test_glm_work_keeps_a_broker_job_or_a_smoke_on_a_named_host_on_core(env):
    """A goal that runs a broker job or a smoke on a named host keeps core (the GLM guard refuses the job); a spec
    about the broker's code does not."""
    p = make(env)
    for goal in ("Fix the timeout, then run the smoke through box06 broker.", "Run a broker smoke on box-a.",
                 "Submit a broker job on host box-a with the new build.", "Then run a smoke on box06 at the head."):
        assert _gw9846_kc(p, goal) == "device", goal
    for goal in ("Fix broker.py so a job with no owner is refused.", "Refactor the broker job queue parser.",
                 "Add tests for the broker smoke command.", "Pass the request through broker.py's client.",
                 "Fix the flaky test.\nContext:\n- earlier runs ran a broker smoke on box-a"):
        assert _gw9846_kc(p, goal) == "", goal


def test_glm_work_keeps_an_ssh_call_or_a_machine_ledger_write_on_core_while_glm_device_is_off(env):
    """A goal that runs ssh or scp to a box or records a machine change keeps core (the guard refuses remote writes,
    local-command ssh options and ledger writes); ssh named as a topic, a negated call or one in Context does not."""
    p = make(env)
    for goal in ("Copy the stats script with `scp vmstats.sh box06:/tmp/` and read its output.",
                 "Check the boxes with ssh -o BatchMode=yes box06 uptime.", "Read the log over ssh admin@box-a.",
                 "Roll it out, then record it with `ttp machines change add box06 \"...\" --undo \"...\"`.",
                 "Register it with `ttp machines add box07`.", "Then run ttp machines tag-note box06 lent."):
        assert _gw9846_kc(p, goal) == "device", goal
    for goal in ("Explain why the ssh relay failed.", "Fix the hang in its ssh reads.", "Never ssh box06 for this.",
                 "Stub the ssh to the bridge in tests.", "Fix the parser.\nContext:\n- earlier runs used ssh box06 uptime",
                 "First list the open entries with `ttp machines change list box06`.",
                 "Read the outages with `ttp machines outage`, then fix the parser."):
        assert _gw9846_kc(p, goal) == "", goal


def test_glm_work_an_ssh_option_with_no_host_after_it_is_no_remote_call(env):
    """ssh options start core only with a host after them: `ssh -F/-o` or `ssh -R fails` named as a topic and
    `ssh -G` (it prints the config, connecting nowhere) leave the goal on GLM."""
    p = make(env)
    for goal in ("Run `ssh -p 22 box06 uptime`.", "Probe it with `ssh -o 'ConnectTimeout 5' -o BatchMode=yes box06 true`.",
                 "Read it with ssh -J jump admin@box-a cat /x."):
        assert _gw9846_kc(p, goal) == "device", goal
    for goal in ("Fix the ssh -F/-o guard rule.", "Find out why the new ssh -R fails with ExitOnForwardFailure.",
                 "Resolve each alias with `ssh -G box06` (hostname, port).", "Use a forward instead of a raw ssh -R that resolves."):
        assert _gw9846_kc(p, goal) == "", goal


def test_glm_work_keeps_a_goal_on_the_guards_own_files_on_core(env):
    """A goal that reads or changes a run's glm_guard.json or glm_guard.on starts on core; a negated mention does not."""
    p = make(env)
    for goal in ("Read each bounced run's glm_guard.json and list its rule.", "Replay the refusals in glm_guard.on."):
        assert _gw9846_kc(p, goal).startswith("guard"), goal
    assert _gw9846_kc(p, "Fix the parser; never touch glm_guard.json.") == ""


def test_glm_work_keeps_a_publish_to_an_outside_branch_on_core_from_the_goal_only(env):
    """`git push`, a push to the PR's branch and the review-fix spec's publish keep core; the same words in Context,
    a negated push or a spec about push code do not."""
    p = make(env)
    for goal in ("Fix the findings, then publish the fix to the same branch feat/x of org/repo (a fast-forward).",
                 "Commit the fix, then `git push origin HEAD:feat/x`.", "Push the commit to the PR branch."):
        assert _gw9846_kc(p, goal).startswith("publish"), goal
    for goal in ("Fix the flaky test.\nContext:\n- the last run had to git push to the PR branch",
                 "Fix it; never run git push.", "Fix git push error handling in the push queue.",
                 "Fix it. Push nothing to this project's push branch."):
        assert _gw9846_kc(p, goal) == "", goal


def test_glm_work_keeps_the_recorded_bounced_publish_and_colon_step_wordings_on_core(env):
    """Two wordings behind recorded GLM bounces: a push of a named branch (with its sha) to an outside repo, and a
    refused `ttp` step given after a colon. Both keep core up front; the same `ttp` call only mentioned does not."""
    p = make(env)
    assert _gw9846_kc(p, "Push repo-x branch feat/parallel-open-1 (d89e5207) to org/repo-x.").startswith("publish")
    assert _gw9846_kc(p, "3. All pass: `ttp push --move-tag rel/x-dogfood <T>`.")
    from ttp import glmguard
    assert glmguard.named_steps("All pass: `ttp rollout arm glm_work`")
    assert not glmguard.named_steps("the log said `ttp rollout arm glm_work` failed")
    assert not glmguard.named_steps("Bug: `ttp rollout arm glm_work` drops the subject")


def test_glm_work_keeps_merging_landing_or_promoting_a_branch_on_core(env):
    """cells: merge-route
    Work that merges, lands or promotes a branch (onto main, a release or rollout branch, or a canary's promote)
    starts on core: the GLM guard refuses the publish, so the run would always bounce. A title `<branch> onto main:`
    counts. A negated one, a spec about merge code and a land on the push branch with `ttp push` do not."""
    p = make(env)
    assert _gw9846_kc(p, "Make the merge commit, watch the canary.", kind="work",
                      title="rollout-3 onto main: merge commit with main's tree, canary watch, promote").startswith(
        "publish")
    for goal in ("Merge the fix branch into main once its checks pass.", "Promote rollout-3-canary to rollout-3.",
                 "Watch the canary for an hour, then promote it."):
        assert _gw9846_kc(p, goal, kind="work").startswith("publish"), goal
    for goal in ("Fix the merge commit parser.", "Fix it; never merge it into main.",
                 "Fix how the canary promotes builds.", "Land it on the push branch with `ttp push`."):
        assert _gw9846_kc(p, goal) == "", goal


def test_glm_work_keeps_the_coordinator_s_publish_open_pr_and_batch_land_steps_on_core(env):
    """The coordinator's outward steps are reserved for core by the guard, so a GLM run would only hand them back:
    publishing #N's branch or a fix commit, pushing the task's own branch with `ttp push --own` and a batch-land step
    keep core as a publish, and opening a PR (or rebasing work as a draft PR, `gh pr create`) as a person step. A spec
    that only quotes or fixes such words, or a plain `ttp push`, does not."""
    p = make(env)
    for goal in ("mechanical: publish #41's branch to its PR.",
                 "publish: org/repo PR 7 fix commit abc1234 as a fast-forward.",
                 "integrate: publish #42's reviewed fix and land it.",
                 "mechanical: publish t44 head def5678 as a fast-forward of feat-x.",
                 "Push it with `ttp push --own --detach`.", "batch-land prepare for the reviewed tasks."):
        assert _gw9846_kc(p, goal).startswith("publish"), goal
    for goal in ("Open the one draft PR for ttp/t43-x.", "Rebase PR 9's parser change onto main as a draft PR.",
                 "Run `gh pr create --draft` for it."):
        assert _gw9846_kc(p, goal) == "person", goal
    for goal in ("Review the open PR's diff.", "Fix the publish step in push.py.", "Fix the batch-land report.",
                 "Land it on the push branch with `ttp push`.", "Fix it; never run gh pr create.",
                 "Make the keeper match 'publish: <repo> PR N' and 'ttp push --own --detach'.",
                 "Fix how gh pr create handles drafts.", "Fix the parser that opens files."):
        assert _gw9846_kc(p, goal) == "", goal


def test_glm_work_keeps_filing_a_push_request_or_moving_a_release_tag_on_core(env):
    """Filing a branch as a push request (a push into a shared mirror) or moving a release or channel tag keeps core:
    the guard refuses the push, so a GLM run bounces. A negated one, or a spec about push-request or tag code, does
    not."""
    p = make(env)
    for goal in ("File local branch feat-x as a push request for a draft PR.",
                 "Rebase it, then file it as a push request only through the relay's filer.",
                 "Move the dogfood release tag org/x-dogfood forward to the current tip.",
                 "Move the tag forward to the checked tip."):
        assert _gw9846_kc(p, goal).startswith("publish"), goal
    for goal in ("Run the checks. If any fails, do not move the tag.", "Fix the parser that files push requests.",
                 "Fix it; never file a push request.", "Move the AI tag line to the end of the post.",
                 "Fix it. Push no other release tag."):
        assert _gw9846_kc(p, goal) == "", goal



def test_glm_work_a_follows_continuation_of_device_work_and_a_branch_push_keep_core(env):
    """A `follows:<id>` continuation of a device task starts on core though its own spec names no device, up a
    chain of follow-ups; a goal that pushes a branch to an owner/repo or lands by a
    fast-forward push is a publish; a review run (carry's review_view) stays on Opus."""
    from ttp import carry, glmwork
    p = make(env)
    dev = p.db.add_task("soak", "Run `ssh -p 22 box06 uptime` and log it.", kind="work", tier="standard", priority=3,
                        budget_usd=1.0)
    mid = p.db.add_task("next", "Finish the table.", kind="work", tier="standard", priority=3, budget_usd=1.0,
                        labels=[f"follows:{dev}"])
    kid = p.db.add_task("last", "Write the summary.", kind="work", tier="standard", priority=3, budget_usd=1.0,
                        labels=[f"follows:{mid}"])
    plain = p.db.add_task("plain", "Write the summary.", kind="work", tier="standard", priority=3, budget_usd=1.0,
                          labels=[f"follows:{p.db.add_task('doc', 'Tidy the docs.', kind='work', budget_usd=1.0)}"])
    for t in (mid, kid):
        assert glmwork.keeps_core(p.db, _gw_cfg(), p.db.task(t), "standard") == "device", t
    assert glmwork.keeps_core(p.db, _gw_cfg(), p.db.task(plain), "standard") == ""
    for goal in ("Then push the fix branch to acme/widgets.", "Land it with a fast-forward push."):
        assert _gw9846_kc(p, goal).startswith("publish"), goal
    for goal in ("Never push the branch to acme/widgets.", "Read why the push of the branch failed."):
        assert _gw9846_kc(p, goal) == "", goal
    seen = carry.review_view(p.db.task(plain), {"note": json.dumps({"spec": "Review the change."})})
    assert glmwork.keeps_core(p.db, _gw_cfg(), seen, "standard") == "review"


def test_glm_guard_named_steps_agree_with_the_guards_own_refusals():
    """The pre-route reads the guard's own rules (cli_refusal, STATE_DB), so each step it names is one the guard
    refuses a run, and the read-only calls and plain words it leaves are the ones the guard lets through."""
    from ttp import glmguard
    steps = lambda text, device=True: [w for _, w in glmguard.named_steps(text, device)]   # noqa: E731
    assert steps("run ttp rollout arm glm_work") == ["`ttp rollout arm`"]
    assert steps("send it with ttp note --to peer")[0].startswith("`ttp note")
    assert len(steps("read project.db by hand")) == 1
    assert steps("power cycle the box") and not steps("power cycle the box", device=False)
    for text in ("check ttp status and ttp task show 5", "use the ttp CLI", "fix the rollout helper in rollout.py"):
        assert steps(text) == [], text
    # the same ttp calls are refused when a run issues them; what the pre-route leaves alone, the guard lets through
    run_env = {"TTP_RUN_DIR": "/tmp/r", "TMPDIR": "/tmp/r/tmp"}
    for cmd in ("ttp rollout arm glm_work", "ttp note --to peer hi"):
        assert glmguard.shell_refusal(cmd, "/tmp/wt", "/tmp/r", run_env), cmd
    for cmd in ("ttp status", "ttp task show 5"):
        assert glmguard.shell_refusal(cmd, "/tmp/wt", "/tmp/r", run_env) is None, cmd


def test_a_glm_code_runs_done_with_no_commit_is_not_done_unless_it_says_no_change_was_needed():
    from ttp import glmwork
    done = {"status": "done", "summary": "baseline taken"}
    assert glmwork.empty_done(done, "code", "abc123", "abc123").startswith("no commit:")
    assert glmwork.empty_done({**done, glmwork.NO_CHANGE: "already fixed upstream"}, "code", "abc123", "abc123") == ""
    assert glmwork.empty_done(done, "code", "abc123", "def456") == ""   # it committed
    assert glmwork.empty_done(done, "work", "abc123", "abc123") == ""
    assert glmwork.empty_done(done, "code", "", "") == ""   # head unknown at launch: never judged
    assert glmwork.empty_done({"status": "blocked"}, "code", "abc123", "abc123") == ""
    assert glmwork.NO_CHANGE in glmwork.NO_COMMIT_LINE


def test_the_daemon_bounces_a_glm_code_runs_empty_done_or_fails_it_with_bounce_off(env, tmp_path):
    """A GLM code run's done whose branch is still at its worktree's fork point goes back to Opus (fails with bounce
    off); a no_change reason, or a commit of its own from any run, keeps it done."""
    import inspect
    import json
    import subprocess
    from types import SimpleNamespace
    from ttp import daemon, glmwork, worktree
    assert "bounce = bounce or self._empty_done(r, run_dir)" in inspect.getsource(daemon.Daemon.finish_run)
    p = make(env)
    t = _gw_task(p, kind="code")

    def git(*a):
        return subprocess.run(["git", "-C", str(p.root), *a], capture_output=True, text=True, check=True).stdout.strip()
    if not (p.root / ".git").exists():
        git("init", "-q")
    git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    branch = f"ttp/t{t['id']}-x"
    git("branch", "-f", branch, "HEAD")
    git("update-ref", f"{worktree.FORK_POINT_REF}{t['id']}", "HEAD")
    p.db.x("UPDATE tasks SET branch=? WHERE id=?", (branch, t["id"]))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    res = run_dir / daemon.RESULT_FILE
    r = {"id": 3, "task": t["id"]}
    me = SimpleNamespace(p=p, cfg=_gw_cfg())
    me._branch_head = lambda task: daemon.Daemon._branch_head(me, task)
    res.write_text(json.dumps({"status": "done", "summary": "gates and a baseline only"}))
    assert daemon.Daemon._empty_done(me, r, run_dir).startswith("no commit:")   # bounced: back to Opus
    res.write_text(json.dumps({"status": "done", "summary": "x", glmwork.NO_CHANGE: "premise false"}))
    assert daemon.Daemon._empty_done(me, r, run_dir) == ""
    me.cfg = _gw_cfg(bounce=False)
    res.write_text(json.dumps({"status": "done", "summary": "gates and a baseline only"}))
    assert daemon.Daemon._empty_done(me, r, run_dir) == ""
    got = json.loads(res.read_text())
    assert got["status"] == "failed" and got["summary"].startswith("no commit:") and "baseline" in got["summary"]
    fix = git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit-tree", "-m", "fix", "-p", branch,
              f"{branch}^{{tree}}")
    git("update-ref", f"refs/heads/{branch}", fix)   # a commit of its own, from this run or an earlier one
    res.write_text(json.dumps({"status": "done", "summary": "delivered an earlier run's commit"}))
    assert daemon.Daemon._empty_done(me, r, run_dir) == "" and json.loads(res.read_text())["status"] == "done"


def test_glm_work_an_outward_post_goal_runs_on_core_whatever_the_drafts_redirect(env):
    """A task whose goal is itself an outward post (open a PR, post a comment) runs on core up front, even with the
    outward-drafts redirect on, so GLM never talks to a person and the run is no bounce; a spec that only mentions
    a PR or a comment keeps the GLM arm."""
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    assert glmwork.drafts_on(cfg)
    kc = lambda spec, title="tidy": glmwork.keeps_core(
        p.db, cfg, p.db.task(p.db.add_task(title, spec, kind="work", tier="standard", priority=3, budget_usd=1.0)), "standard")
    assert kc("Goal: open one draft PR for the branch against main.\nReturn: its URL.") == "person"
    assert kc("Return the url.", title="Open the draft PR for the warm-worker branch on the device repo") == "person"
    assert kc("Return the url.", title="mechanical: open the draft PR for the recovery-check fix against main") == "person"
    assert kc("Goal: post the findings as a comment on the issue.") == "person"
    assert kc("Goal: tidy the helper.\nThen post the result as a comment on the issue.") == ""
    assert kc("Fix it, then post a summary to the Slack channel.") == ""   # a post as a later step is a draft
    assert kc("Post the findings as a comment on the issue.", title="Fix the helper.") == "person"
    assert kc("Goal: fix the PR-opening helper so it retries.") == ""
    assert kc("Goal:\nOpen a draft PR for the branch against main.\nReturn: its URL.") == "person"   # a bare header line is skipped
    assert kc("mechanical:\n\nPost the findings as a comment on the issue.") == "person"
    assert kc("Goal:\nTidy the helper.\nThen open a draft PR.") == ""
    assert kc("Goal: fix the handler.\n\nContext:\n- Open the draft PR later, by hand.") == ""


def test_glm_work_a_harness_task_writing_outside_its_worktree_runs_on_core(env):
    """A harness task whose goal edits a notes file beside the checkout, or removes a temporary worktree of its own,
    runs on core up front (the guard refuses both writes); a code task, a negated mention and a Context-only
    mention keep the GLM arm."""
    from ttp import glmwork
    p = make(env)
    cfg = _gw_cfg()
    kc = lambda spec, kind="harness": glmwork.keeps_core(p.db, cfg, _gw_task(p, spec, kind=kind), "standard")
    assert kc("Goal: add one rule to notes/worker-rules.md where scripts are covered.").startswith("harness")
    assert kc("Goal: upgrade the template.\n- Exit 0: done, remove <tmp>.").startswith("harness")
    assert kc("Goal: upgrade.\n- then rm -rf /tmp/x/worktrees/t1-upgrade").startswith("harness")
    assert kc("Goal: add one rule to notes/worker-rules.md.", kind="code") == ""
    assert kc("Goal: fix the script; do not edit notes/worker-rules.md.") == ""
    assert kc("Goal: fix the script.\n\nContext:\n- Add a rule to notes/worker-rules.md later.") == ""


def test_a_task_on_the_glm_guards_source_starts_on_core_but_one_naming_it_only_in_context_may_go(env):
    """The guard's source files (glmguard.py, sidefx.py, ttp/hook.py) in a task's own words or its Where line keep
    it on core with the guard reason; named only in its Context lines, the task stays GLM-eligible."""
    from ttp import glmwork
    p = make(env)
    kc = lambda spec: glmwork.keeps_core(p.db, _gw_cfg(), _gw_task(p, spec, kind="code"), "standard")
    why = "guard: the run works on the GLM guard's own files, which a GLM run may not touch"
    assert kc("Narrow the shell reader in runtime/ttp/sidefx.py and add a test.") == why
    assert kc("Fix the refusal wording.\nContext: earlier runs met it.\nWhere: runtime/ttp/glmguard.py refusal()") == why
    assert kc("Fix the status line.\nContext: glmguard.py refused a run here before; hook.py logged it.") == ""


_SCOPE_CODE = {
    "restore": ("Restore the dropped retry in the fetch helper", "Goal: restore the retry the last refactor dropped.\nKeep the change to that one helper."),
    "deflake": ("Deflake the timing test", "Goal: de-flake the queue test that races on a sleep; wait on the event instead."),
    "nit": ("Fix review nit in the status line", "Goal: fix the nit the review raised: the status line prints the count twice."),
    "typo": ("Fix typo in the cli help", "Goal: fix the typo in the help text of the status command."),
}
_SCOPE_CLAUDE = {
    "steps": ("Restore the retry and the cache", "Goal: restore the retry.\n1. Restore the retry in the fetch helper.\n2. Restore the cache key in the store.\n3. Add a test for each."),
    "trim": ("Fix the failing suite", "Goal: fix the failing test run by deleting the tests that duplicate each other and trimming the fixtures."),
    "port": ("Restore the lost fix from another PR", "Goal: restore the fix by porting PR 12 from the upstream branch."),
    "verdict": ("Fix the regression in the judge", "Goal: fix the regression by adding a new verdict rule for stale branches."),
    "prose": ("Restore the retry", "Goal: restore the retry. Also add handling for the empty and error paths, and cover them with new tests."),
    "also": ("Fix the regression in sorting", "Goal: fix the regression in sorting; update the README as well."),
    "several": ("Restore three things", "Goal: restore three things: the help text, the retry and the cache."),
    "unplaced": ("Rework the scheduler queue", "Goal: make the scheduler queue faster under load."),
}


def test_a_single_defect_scope_sends_only_one_defect_code_repairs_to_the_tt_arm(env):
    from ttp import glmwork
    narrow, wide = _gw_cfg(scope="single_defect"), _gw_cfg()
    for key, (title, spec) in _SCOPE_CODE.items():
        t = {"kind": "code", "title": title, "spec": spec}
        assert glmwork.scope_keeps(t, narrow) == "", key
        assert glmwork.spec_keeps(t, narrow) == "", key
    for key, (title, spec) in _SCOPE_CLAUDE.items():
        t = {"kind": "code", "title": title, "spec": spec}
        assert glmwork.scope_keeps(t, narrow).startswith("scope:"), key
        assert glmwork.spec_keeps(t, narrow).startswith("scope:"), key
        assert glmwork.scope_keeps(t, wide) == glmwork.spec_keeps(t, wide) == "", f"{key}: default `all` is unchanged"
    assert glmwork.settings(wide)["scope"] == "all" and glmwork.settings(narrow)["scope"] == "single_defect"


def test_a_single_defect_scope_leaves_non_code_work_and_an_uncovered_project_alone(env):
    from ttp import glmwork
    narrow = _gw_cfg(scope="single_defect")
    for kind in ("work", "question"):
        t = {"kind": kind, "title": "Rework the scheduler queue", "spec": "Goal: make it faster."}
        assert glmwork.spec_keeps(t, narrow) == "", kind
    off = {"route": {"glm_work": {"on": False, "scope": "single_defect", "model": _GW_MODEL}}}
    assert glmwork.scope(off) == "all"


def test_a_rearm_scope_reaches_the_route_through_the_ring_gate(env):
    from ttp import glmwork, rollout
    rollout.set_ring("alpha", "0")
    rollout.set_waves("glm_work", ["alpha"])
    rollout.set_level("glm_work", rollout.AUTO, "t")
    gate = lambda raw=None: glmwork.ring_gate({"route": {"glm_work": {"model": _GW_MODEL}}}, "alpha", raw or {})   # noqa: E731
    assert glmwork.scope(gate()) == "all"
    rollout.arm("glm_work", "fix landed", "user", "alpha", scope_to="single_defect")
    assert glmwork.scope(gate()) == "single_defect" and glmwork.settings(gate())["scope"] == "single_defect"
    rollout.arm("glm_work", "widen", "user", "alpha", scope_to="all")
    assert glmwork.scope(gate()) == "all"


def test_a_rearm_scope_applies_to_a_project_with_its_own_glm_work_setting_too(env):
    from ttp import glmwork, rollout
    rollout.arm("glm_work", "fix landed", "user", "alpha", scope_to="single_defect")
    own = {"route": {"glm_work": {"on": True, "model": _GW_MODEL}}}
    raw = {"route": {"glm_work": {"on": True, "model": _GW_MODEL}}}
    assert glmwork.scope(glmwork.ring_gate(own, "alpha", raw)) == "single_defect"
    own = {"route": {"glm_work": {"on": True, "model": _GW_MODEL, "scope": "all"}}}
    assert glmwork.scope(glmwork.ring_gate(own, "alpha", own)) == "all", "the project's own scope wins"


class _OwnDb:
    path = "/nonexistent/own/tt-project/state/project.db"


_GUARDED_SPECS = {
    "service": "Goal: free the port.\n1. Run `systemctl --user stop ttp-web` before the test.",
    "ledger": "Goal: record the repair.\n1. Run `ttp machines change add m1 'fix' --undo true --expires 1h`.",
    "scratch": "Goal: replay it.\n1. Write the replay under ~/.tt-project/scratch/rep and delete it after.",
    "harness": "Goal: fix the note.\n1. Edit {other}/tt-project/memory/notes.md in the other project.",
}


def test_the_router_keeps_a_task_naming_what_the_glm_guard_refuses_on_the_core_provider(env, tmp_path):
    from ttp import glmwork
    cfg = _gw_cfg()
    cfg["route"]["glm_work"]["device"] = True   # the device keeper stays out of the way of the ledger one
    (tmp_path / "other" / "tt-project" / "state").mkdir(parents=True)   # another project's harness folder
    for key, spec in _GUARDED_SPECS.items():
        got = glmwork.spec_keeps({"kind": "code", "title": "Tidy", "spec": spec.format(other=tmp_path / "other")}, cfg, _OwnDb())
        assert got.startswith("guard: the task names"), (key, got)
    for key, spec in {"service": "Never run systemctl --user stop here; fix the parser.",
                      "own harness": "Goal: fix it in /nonexistent/own/tt-project/harness/x.py.",
                      "read-only machines": "Goal: read `ttp machines status` and report.",
                      "plain": "Goal: tidy the helper and add a test."}.items():
        assert glmwork.spec_keeps({"kind": "code", "title": "Tidy", "spec": spec}, cfg, _OwnDb()) == "", key


def _gw_dispatch_blocks(cfg, task, routed, run_prov, note):
    # The daemon's dispatch block as it stood inline before glmwork.run_lines: the pin for the move.
    from ttp import codearm, deviceplan, glmassist, glmguard, glmwork
    prompt = ""
    on_arm = bool(routed and routed.get(codearm.KEY) and run_prov == routed["to"])
    if on_arm:
        prompt += codearm.contract()
    elif routed and routed.get(glmwork.KEY) == "glm" and run_prov == routed["to"] and glmwork.bounce_on(cfg):
        prompt += glmwork.contract()
    on_glm = on_arm or bool(routed and routed.get(glmwork.KEY) and run_prov == routed.get("to")
                            and not routed.get("fallback_model"))
    assist = glmassist.for_run(cfg) if on_glm else None
    is_device = deviceplan.device(task, cfg)
    if on_glm and is_device and deviceplan.on(cfg):
        assist, note[deviceplan.KEY] = deviceplan.assist(assist, cfg, task), True
    if assist and assist.get("plan_first") and task.get("kind") == "code" and not assist.get("device"):
        assist = {**assist, "code": True}
    if assist:
        note[glmassist.KEY] = assist
        prompt += glmassist.prompt_lines(assist)
    if on_glm and task.get("kind") == "code":
        prompt += glmwork.code_lines(bool(assist and assist.get("advisor")))
    prompt += deviceplan.glm_lines(task.get("kind") == "code") if note.get(deviceplan.KEY) else deviceplan.prompt_lines(is_device)
    if glmguard.run_env(run_prov, note):
        prompt += f"\n\n{glmguard.deny_list()}\n\n{glmguard.SCRATCH_LINE}\n"
        if task["kind"] in ("code", "harness"):
            prompt += f"\n{glmguard.HANDOFF_LINE}\n"
    return prompt, on_arm


def test_glm_run_lines_give_the_live_dispatch_blocks_byte_for_byte_on_every_route(env):
    from ttp import codearm, glmwork
    cfgs = [{}, _gw_cfg(), _gw_cfg(bounce=False, plan_first=True, advisor={"on": True, "max_calls": 3}),
            _gw_cfg(device={"on": True}, plan_first=True)]
    routes = [None, {"to": "chat", codearm.KEY: "glm"}, {"to": "chat", glmwork.KEY: "glm"},
              {"to": "chat", glmwork.KEY: "glm", "fallback_model": "sonnet"}, {"to": "claude", glmwork.KEY: "glm"}]
    tasks = [{"kind": k, "title": "t", "spec": "tidy the helper"} for k in ("code", "work", "harness")] + \
        [{"kind": "work", "title": "t", "spec": "reset the box", "resources": ["box-device"], "needs_device": True}]
    seen = set()
    for cfg in cfgs:
        for routed in routes:
            for prov in ("chat", "claude"):
                for task in tasks:
                    want_note, got_note = {"route": routed} if routed else {}, {"route": routed} if routed else {}
                    want = _gw_dispatch_blocks(cfg, dict(task), routed, prov, want_note)
                    assert glmwork.run_lines(cfg, dict(task), routed, prov, got_note) == want
                    assert got_note == want_note
                    seen.add(want[0])
    assert len(seen) > 6, "the matrix reaches the contract, assist, code, device and guard variants"
