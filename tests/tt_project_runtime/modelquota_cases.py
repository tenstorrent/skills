# Per-model quota buckets (modelquota.py, release flag glm_quota_alt): an empty bucket is never dispatched to
# before its reset; a routed run takes the first listed alternate with room, else the core provider.


def _mq_home(env, monkeypatch):
    from ttp import project
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "mq-home")
    project.HOME_DIR.mkdir(parents=True, exist_ok=True)
    return project.HOME_DIR


def _mq_alternates(home, models):
    from ttp import modelquota, project
    project.set_account_setting(modelquota.ALT_KEY, list(models))   # straight to the file: the command refuses malformed ones
    assert json.loads((home / "settings.json").read_text())["providers"]["chat"]["quota_alternates"] == list(models)



def test_account_config_round_trips_nested_values_and_keeps_ranking_defaults(env, monkeypatch, capsys, tmp_path):
    from ttp import cli, modelquota, project, rankfresh
    _mq_home(env, monkeypatch)
    cases = [
        (modelquota.ALT_KEY, [{"model": "alt-a", "tiers": ["light"]}, {"model": "alt-b"}]),
        (rankfresh.KEY, ["example-org/model-a"]),
        ("providers.chat.rank_exclude", ["example-org/model-b"]),
        ("providers.chat.class_ranking", {"standard": ["example-org/model-a"]}),
        ("providers.chat.class_prefs", {"standard": {"prefer": "smart"}}),
        (rankfresh.SOURCE_KEY, "https://example.invalid/ranking.json"),
        (rankfresh.EVERY_KEY, 7200),
        (rankfresh.KEY_FILE_KEY, str(tmp_path / "ranking-key")),
        ("providers.chat.served_every_s", 12),
        ("providers.chat.served_idle_s", 34),
        ("providers.chat.quota_hourly_cap", 1000),
        ("providers.chat.quota_cap_lift", "auto"),
    ]
    assert {key for key, _ in cases} == set(project.ACCOUNT_NESTED_KEYS)
    for key, want in cases:
        cli.main(["config", "--account", key, json.dumps(want)])
        capsys.readouterr()
        cli.main(["config", "--account", key])
        assert json.loads(capsys.readouterr().out) == want, key
    for key, want in ((rankfresh.SOURCE_KEY, rankfresh.SOURCE), (rankfresh.EVERY_KEY, rankfresh.EVERY_S)):
        cli.main(["config", "--account", key, ""])
        capsys.readouterr()
        cli.main(["config", "--account", key])
        assert json.loads(capsys.readouterr().out) == want, key


def _mq_setup(env, monkeypatch, alternates=("alt-a", "alt-b"), served=("alt-a", "alt-b"), on=True):
    """A routed light tier on the chat endpoint, the flag on by the project's own key, `served` listed."""
    from ttp import route
    from ttp.daemon import Daemon
    home = _mq_home(env, monkeypatch)
    _mq_alternates(home, alternates)
    p = make(env)
    _route_config(p)
    if on:
        p.set_config("route.glm_work", {"quota_alt": True})
    d = Daemon(p.base)
    d._load_config()
    route.write_served(p.state, "chat", True, "HTTP 200", [_RT_MODEL, *served], time.time())
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    monkeypatch.setattr(d, "alert", lambda *a, **k: None)
    return p, d


def test_model_quota_bucket_is_set_by_a_429_or_an_empty_header_and_clears_at_its_reset(env, monkeypatch, mock_chat):
    from ttp import chatbridge, modelquota
    _mq_home(env, monkeypatch)
    ok = {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    up = mock_chat((200, ok, {"x-ratelimit-remaining-tokens": "5"}),
                   (200, ok, {"x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "1m30s"}))
    with chatbridge.Bridge(up.url, _CB_KEY, "hdr-model") as b:
        _post(b, {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
        assert modelquota.until("hdr-model") == 0.0, "tokens left: room"
        t0 = time.time()
        _post(b, {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
    t = modelquota.until("hdr-model")
    assert t0 + 85 < t < time.time() + 95, t
    assert modelquota.until("hdr-model", now=t + 1) == 0.0, "past its reset the bucket has room again"
    # A quota 429 (its resets_at already past here) marks the asked-for model to the end of this UTC hour.
    up = mock_chat((429, _QUOTA_BODY))
    with chatbridge.Bridge(up.url, _CB_KEY, "q-model") as b:
        _post(b, {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
    st = json.loads((env["tmp"] / "mq-home" / "quota" / "_models.json").read_text())
    assert st["q-model"]["until"] == (int(st["q-model"]["at"]) // 3600 + 1) * 3600
    assert (st["q-model"]["used"], st["q-model"]["limit"]) == (105_832_148, 100_000_000)
    assert _CB_KEY not in json.dumps(st) and "hdr-model" in st and "up-model" not in st
    # A later reset in the 429 is kept; header resets read as seconds, an epoch or a duration.
    modelquota.mark("r-model", {"reset": 2e10}, now=1e9)
    assert modelquota.until("r-model", now=1e9 + 1) == 2e10
    assert modelquota._reset({"x-ratelimit-reset": "30"}, 1e9) == 1e9 + 30
    assert modelquota._reset({"x-ratelimit-reset": "1900000000"}, 1e9) == 1.9e9
    assert modelquota._reset({"x-ratelimit-reset-tokens": "1h2m3s"}, 0) == 3723
    assert modelquota._reset({"x-ratelimit-reset-tokens": "6ms"}, 0) == 0.006
    assert modelquota._reset({}, 7200.5) == 10800
    # Requests at 0 reads the requests reset, not the tokens one.
    modelquota.note("rq-model", {"x-ratelimit-remaining-tokens": "9", "x-ratelimit-reset-tokens": "5s",
                                 "x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "2m"}, now=1e9)
    assert modelquota.until("rq-model", now=1e9) == 1e9 + 120
    # The endpoint's own quota headers count too (no reset given: the end of this UTC hour), and a shorter reset
    # never shortens a later mark (a daily 429 outlasts a header's hourly reset).
    modelquota.note("tt-model", {"x-quota-remaining-llm_tokens": "0"}, now=7200.5)
    assert modelquota.until("tt-model", now=7200.5) == 10800
    modelquota.note("tt-model", {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "5s"}, now=7200.5)
    assert modelquota.until("tt-model", now=7200.5) == 10800
    modelquota.note("neg-model", {"x-quota-remaining-llm_requests": "-3"}, now=7200.5)
    assert modelquota.until("neg-model", now=7200.5) == 10800


def test_model_quota_flag_off_by_default_and_never_sends_a_run_to_an_alternate_while_off(env, monkeypatch):
    from ttp import modelquota, rollout, route
    assert modelquota.FLAG in rollout.FLAGS and rollout.level(modelquota.FLAG) == "off"
    assert rollout.FLAGS[modelquota.FLAG]["key"] == "route.glm_work.quota_alt"
    p, d = _mq_setup(env, monkeypatch, on=False)
    assert modelquota.alternates() == [(1, "alt-a"), (2, "alt-b")]
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="off")
    assert prov == "chat" and note[route.KEY]["model"] == _RT_MODEL and modelquota.KEY not in note[route.KEY]
    modelquota.mark(_RT_MODEL)   # an empty bucket holds the run all the same, but never sends it to an alternate
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="off, empty")
    assert prov != "chat" and note[route.KEY]["fallback"] == "quota" and "to" not in note[route.KEY][modelquota.KEY]


def test_model_quota_empty_bucket_takes_the_first_served_alternate_with_room(env, monkeypatch):
    from ttp import modelpick, modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="room")
    assert prov == "chat" and note[route.KEY]["model"] == _RT_MODEL and modelquota.KEY not in note[route.KEY]
    modelquota.mark(_RT_MODEL)
    modelquota.mark("alt-a")   # the first alternate is empty too: the second one
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="empty", kind="code")
    q = note[route.KEY][modelquota.KEY]
    assert prov == "chat" and note[route.KEY]["model"] == "alt-b" and note[route.KEY]["fallback"] == "none"
    assert (q["from"], q["to"], q["n"]) == (_RT_MODEL, "alt-b", 2) and q["until"] > time.time()
    assert modelpick.run_model(note, "chat", _RT_MODEL, "") == ("alt-b", ""), "the run starts on the alternate"
    assert q["why"].startswith(f"{_RT_MODEL} quota bucket empty until ") and q["why"].endswith(": alternate 2, alt-b")
    # An alternate the endpoint does not serve is skipped; none with room: the core provider, fallback quota.
    route.write_served(p.state, "chat", True, "HTTP 200", [_RT_MODEL, "alt-a"], time.time())
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="none left")
    assert prov != "chat" and note[route.KEY]["fallback"] == "quota" and "quota" in route.REASONS
    assert note[route.KEY][modelquota.KEY]["why"].endswith(": no alternate for its tier has room, fallback to the core provider")
    # An ineligible run's record says so, not that no alternate had room (the cause stays readable in the run note).
    why = modelquota.route(p.db, d.cfg, p.state, _RT_MODEL, {"kind": "work", "spec": "conclusion: x"}, "worker", time.time())["why"]
    assert "takes no alternate" in why and "has room" not in why, why


def test_model_quota_never_puts_judgement_or_person_facing_runs_on_an_alternate(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    modelquota.mark(_RT_MODEL)
    for n, task in enumerate(({"kind": "review"}, {"kind": "plan"}, {"kind": "question"}, {"reply_chat": "c1"},
                              {"spec": "Goal: x\nconclusion: the verdict"})):
        prov, _, note = _route_dispatch(p, d, monkeypatch, title=f"judgement {n}", **task)
        assert prov != "chat" and "to" not in (note.get(route.KEY) or {}).get(modelquota.KEY, {}), (task, note)
    assert not modelquota.eligible({"kind": "work"}, "coordinator") and modelquota.eligible({"kind": "work"}, "worker")


def _mq_paced(env, monkeypatch, **kw):
    """_mq_setup with a short GLM quota on the endpoint: every GLM-eligible run is shed for the host's pace."""
    from ttp import glmquota
    p, d = _mq_setup(env, monkeypatch, **kw)
    _route_config(p, quota={"size": 1000})
    d._load_config()
    glmquota.add("placeholder", 5000)
    return p, d


def test_model_quota_a_paced_run_starts_on_an_alternate_with_room_before_core(env, monkeypatch):
    from ttp import modelpick, modelquota, route
    p, d = _mq_paced(env, monkeypatch)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="paced")
    q = note[route.KEY][modelquota.KEY]
    assert prov == "chat" and note[route.KEY]["fallback"] == "none" and note[route.KEY]["model"] == "alt-a", note
    assert (q["from"], q["to"], q["n"], q["cause"]) == (_RT_MODEL, "alt-a", 1, "paced") and "host pace" in q["why"]
    assert modelpick.run_model(note, "chat", _RT_MODEL, "") == ("alt-a", "")


def test_model_quota_a_paced_run_with_no_alternate_room_still_starts_on_core(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_paced(env, monkeypatch, served=())   # neither alternate is served
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="paced, none served")
    assert prov != "chat" and note[route.KEY]["fallback"] == "paced" and modelquota.KEY not in note[route.KEY], note
    assert modelquota.paced_route(p.db, d.cfg, p.state, _RT_MODEL, {"kind": "work"}, "worker", time.time()) is None
    p, d = _mq_paced(env, monkeypatch)
    for m in ("alt-a", "alt-b"):
        modelquota.mark(m)   # both buckets empty
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="paced, buckets empty")
    assert prov != "chat" and note[route.KEY]["fallback"] == "paced", note
    assert modelquota.paced_route(p.db, d.cfg, p.state, _RT_MODEL, {"kind": "work"}, "worker", time.time()) is None


def test_model_quota_a_paced_alternate_flag_off_leaves_the_run_on_core(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_paced(env, monkeypatch, on=False)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="paced, flag off")
    assert prov != "chat" and note[route.KEY]["fallback"] == "paced" and modelquota.KEY not in note[route.KEY], note
    # The flag is the daemon's gate: the alternate has room all the while.
    assert modelquota.paced_route(p.db, d.cfg, p.state, _RT_MODEL, {"kind": "work"}, "worker", time.time())["to"] == "alt-a"


def test_model_quota_a_paced_judgement_person_facing_or_device_run_never_takes_an_alternate(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_paced(env, monkeypatch)
    now = time.time()
    plain = {"id": 0, "kind": "work", "spec": "Goal: fix the parser."}
    got = d._route_entry(plain, "light", route.TO, _RT_MODEL, now, cls="worker")
    assert got["fallback"] == "none" and got["model"] == "alt-a", "a plain worker run does take it"
    for n, (task, cls) in enumerate(((dict(plain, kind="review"), "worker"), (dict(plain, kind="plan"), "worker"),
                                     (dict(plain, kind="question"), "worker"), (dict(plain, reply_chat="c1"), "worker"),
                                     (dict(plain, spec="Goal: x\nconclusion: the verdict"), "worker"),
                                     (plain, "coordinator"),
                                     (dict(plain, spec="Goal: reset the device with tt-smi and run the test on the board",
                                           resources=["board-device"]), "worker"))):
        got = d._route_entry(task, "light", route.TO, _RT_MODEL, now, cls=cls)
        assert modelquota.KEY not in got and got["model"] == _RT_MODEL and got["fallback"] == "paced", (task, cls, got)


def test_model_quota_a_code_task_with_a_conclusion_line_takes_an_alternate_but_a_work_task_does_not(env, monkeypatch):
    """conclusion-code: the paced path and the empty-bucket path give a code task's `conclusion:` line no weight
    (codearm.py), a work task's still keeps it on core, and a worker wake of the code task is routed the same."""
    from ttp import modelquota, route
    p, d = _mq_paced(env, monkeypatch)
    now = time.time()
    spec = "Goal: fix the parser.\nconclusion: the table of causes"
    code, work = {"id": 0, "kind": "code", "spec": spec, "priority": 5}, {"id": 0, "kind": "work", "spec": spec, "priority": 5}
    for cls in ("worker", "worker_wake"):
        got = d._route_entry(code, "light", route.TO, _RT_MODEL, now, cls=cls)
        assert got["model"] == "alt-a" and got["fallback"] == "none", (cls, got)
        got = d._route_entry(work, "light", route.TO, _RT_MODEL, now, cls=cls)
        assert modelquota.KEY not in got and got["model"] == _RT_MODEL and got["fallback"] == "paced", (cls, got)
    assert modelquota.eligible(code, "worker") and not modelquota.eligible(work, "worker")
    assert not modelquota.eligible(dict(code, reply_chat="c1"), "worker") and not modelquota.eligible(dict(code, kind="review"), "worker")
    # Alternates with no room: the code task starts on core, marked paced.
    p2, d2 = _mq_paced(env, monkeypatch, served=())
    got = d2._route_entry(code, "light", route.TO, _RT_MODEL, now, cls="worker_wake")
    assert modelquota.KEY not in got and got["fallback"] == "paced", got


def test_model_quota_a_planned_check_starts_on_the_check_model_while_it_has_room_and_never_waits_for_glm(env, monkeypatch):
    """check-model: `waiting.check_plan.model` sends a planned check of a covered project's run (a conclusion task's
    included, which the quota alternates skip) to that listed alternate with room, inside the GLM route that decides it
    (a holdout or keep-core run keeps its route); other wakes, device checks and an unset setting change nothing."""
    from ttp import glmwork, modelquota, untrusted
    p, d = _mq_paced(env, monkeypatch)
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True})
    now = time.time()
    concl = "Goal: watch the job.\nconclusion: the table"

    def go(model="alt-a"):
        p.set_config("waiting.check_plan", {"model": model} if model else {})
        d._load_config()

    def routed(wake="plan_check", result=None, **task):
        t = {"id": 7, "kind": "work", "priority": 5, "spec": concl, **task,
             "result": json.dumps({"status": "waiting", **({"wake_reason": wake} if wake else {}), **(result or {})})}
        return d._route(t, "light", None, now, cls="worker_wake")
    go("")
    assert (routed() or {}).get("model") != "alt-a", "setting unset: a conclusion task's check takes no alternate"
    go()
    got = routed()
    assert got["model"] == "alt-a" and got["fallback"] == "none" and glmwork.KEY in got, got   # fallback none: glmwait never holds it
    assert (routed(wake="timer") or {}).get("model") != "alt-a", "only a planned check takes it"
    assert (routed(provider="claude") or {}).get("model") != "alt-a", "a pinned task keeps its provider"
    assert (routed(result={"escalated_wake": True}) or {}).get("model") != "alt-a", "an escalated wake keeps the usual route"
    assert (routed(labels=json.dumps([untrusted.LABEL])) or {}).get("model") != "alt-a", "outside text: no share"
    device = routed(spec="Goal: reset the device with tt-smi and run the test on the board", resources=["board-device"])
    assert (device or {}).get("model") != "alt-a", "a device check stays on its model or core"
    for kw in ({"kind": "question"}, {"kind": "plan"}, {"kind": "review"}):
        assert (routed(**kw) or {}).get("model") != "alt-a", f"a person reads {kw}: no share"
    p.db.set_kv(f"{glmwork.ARM_KV}8", {"arm": "holdout", "why": "coin", "share": 0.1, "ts": 0})
    assert (routed(id=8) or {}).get("model") != "alt-a", "the Claude holdout is decided first: no check model"
    go("unlisted")
    assert (routed() or {}).get("model") != "unlisted", "a model that is no listed alternate with room is not used"
    go()
    modelquota.mark("alt-a")   # no room on it: the usual route decides (a conclusion task: GLM with its minute, never core for it)
    assert (routed() or {}).get("model") != "alt-a"


def test_model_quota_a_planned_check_names_its_model_short_and_user_ordered_tasks_take_it_too(env, monkeypatch):
    """check-model: the setting may give the model's short name while the alternates list holds its vendor id, and a task
    the user ordered or that answers a chat takes it as any other (a device check and a chat reply keep the core)."""
    from ttp import modelquota
    p, d = _mq_paced(env, monkeypatch, alternates=("vendor/alt-a",), served=("vendor/alt-a",))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True})
    p.set_config("waiting.check_plan", {"model": "alt-a"})
    d._load_config()
    now = time.time()

    def routed(**task):
        t = {"id": 7, "kind": "work", "priority": 5, "spec": "Goal: watch the job.\nconclusion: the table", **task,
             "result": json.dumps({"status": "waiting", "wake_reason": "plan_check"})}
        return d._route(t, "light", None, now, cls="worker_wake")
    for kw in ({}, {"origin": "user"}, {"origin": "user", "reply_chat": "c1"}):
        got = routed(**kw)
        assert got["model"] == "vendor/alt-a" and got["fallback"] == "none", (kw, got)
        assert got[modelquota.KEY]["to"] == "vendor/alt-a", got
    assert (routed(spec="Goal: reset the device with tt-smi and run the test", resources=["board-device"]) or {}).get("model") != "vendor/alt-a"
    modelquota.mark("vendor/alt-a")
    assert (routed(origin="user") or {}).get("model") != "vendor/alt-a", "no room: the usual route decides"


def test_model_quota_a_planned_check_of_a_code_arm_task_stays_on_its_arm_and_its_route_reason_says_why(env, monkeypatch):
    """check-model: the code arm owns every run of its code task (the live glm_work arms: GLM, or Claude for a keep-core
    stay or the holdout), so a planned check of a Claude or Opus arm takes no check model; its reason names the arm's why."""
    p, d = _mq_paced(env, monkeypatch, alternates=("vendor/alt-a",), served=("vendor/alt-a",))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True})
    p.set_config("waiting.check_plan", {"model": "alt-a"})
    d._load_config()
    t = {"id": 7, "kind": "code", "priority": 1, "spec": "Goal: fix the parser.",
         "result": json.dumps({"status": "waiting", "wake_reason": "plan_check"})}
    for run, why in (("claude", "device"), ("claude", "holdout: coin"), ("claude", "follows #5 (device)"), ("opus", "needs Opus: design")):
        held = {}
        got = d._route(t, "light", None, time.time(), cls="worker_wake", arm={"arm": "glm", "run": run, "why": why}, held=held)
        assert got is None and held["why"] == f"code arm: {why}", (run, why, got, held)
    got = d._route(t, "light", None, time.time(), cls="worker_wake", arm={"arm": "glm", "run": "glm", "why": "work route"})
    assert got and got["fallback"] == "none" and got["model"] == "vendor/alt-a", got   # the GLM arm's planned check takes the check model


@pytest.mark.parametrize("reason,check_is_base", [
    ("person", False), ("person", True),
    ("switched back", False), ("switched back", True),
    ("forced_claude", False), ("bounced", False), ("device", False),
    ("harness: the run commits in the harness tree", False),
    ("guard: the task needs a refused step", False),
    ("publish: pushes to an outside branch", False),
    ("design", False), ("resources", False), ("tier", False),
])
def test_model_quota_a_planned_check_skips_only_the_person_core_keep(env, monkeypatch, reason, check_is_base):
    """Code and non-code routes apply one rule to the same Claude-stay reason."""
    from ttp import codearm, glmquota, glmwork, modelquota
    setup = _mq_setup if check_is_base else _mq_paced
    p, d = setup(env, monkeypatch, alternates=("vendor/alt-a",), served=("vendor/alt-a",))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True})
    p.set_config("waiting.check_plan", {"model": _RT_MODEL if check_is_base else "alt-a"})
    d._load_config()
    now = time.time()
    monkeypatch.setattr(codearm, "choose", lambda db, cfg, task, *a, **k: (
        {"arm": "glm", "run": "claude", "why": reason} if task["kind"] == "code" else None))
    monkeypatch.setattr(glmwork, "keeps_core", lambda *a, **k: reason)
    p.db.set_kv(f"{glmwork.ARM_KV}7", {"arm": "glm", "why": "coin", "share": 1, "ts": now})

    def routed(kind):
        task = {"id": 7, "kind": kind, "priority": 5, "spec": "Goal: watch the job.",
                "result": json.dumps({"status": "waiting", "wake_reason": "plan_check"})}
        held = {}
        return d._route(task, "light", None, now, cls="worker_wake", held=held), held

    for kind in ("code", "work"):
        got, held = routed(kind)
        if reason == "person":
            want = _RT_MODEL if check_is_base else "vendor/alt-a"
            assert got and got["model"] == want and got["fallback"] == "none", (kind, reason, got, held)
            if not check_is_base:
                assert got[modelquota.KEY]["to"] == want, (kind, got)
        else:
            want_why = f"code arm: {reason}" if kind == "code" else reason
            assert got is None and held["why"] == want_why, (kind, reason, got, held)
    if reason == "person":
        entries = []
        route_entry = d._route_entry

        def capture(*a, **k):
            e = route_entry(*a, **k)
            entries.append(e)
            return e

        monkeypatch.setattr(d, "_route_entry", capture)
        monkeypatch.setattr(glmquota, "paced", lambda *a, **k: "")
        modelquota.mark(want)
        for kind in ("work", "code"):
            entries.clear()
            got, held = routed(kind)
            want_why = f"code arm: {reason}" if kind == "code" else reason
            assert got is None and held["why"] == want_why, (kind, check_is_base, got, held)
            if kind == "work":
                assert entries[-1]["model"] != want and entries[-1]["fallback"] == "none", entries
        monkeypatch.setattr(modelquota, "until", lambda *a, **k: 0.0)
        monkeypatch.setattr(d, "_logged_out", lambda name: True)
        monkeypatch.setattr(d, "_may_probe", lambda name, at: False)
        for kind in ("work", "code"):
            entries.clear()
            got, held = routed(kind)
            if kind == "work":
                assert got is None and held["why"] == reason, (kind, check_is_base, got, held)
                assert entries[-1]["model"] == want and entries[-1]["fallback"] == "auth", entries
            else:
                assert got and got["model"] == want and got["fallback"] == "auth", (kind, got, held)


def test_model_quota_a_person_skipped_planned_check_records_no_glm_work_arm(env, monkeypatch):
    """A planned check that skips the person keep is outside the GLM-work A/B, routed or held."""
    from ttp import glmwork, modelquota
    p, d = _mq_paced(env, monkeypatch, alternates=("vendor/alt-a",), served=("vendor/alt-a",))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True})
    p.set_config("waiting.check_plan", {"model": "alt-a"})
    d._load_config()
    monkeypatch.setattr(glmwork, "keeps_core", lambda *a, **k: "person")
    task = {"id": 9, "kind": "work", "priority": 5, "spec": "Goal: watch the job.",
            "result": json.dumps({"status": "waiting", "wake_reason": "plan_check"})}
    key = f"{glmwork.ARM_KV}9"
    assert p.db.kv(key) is None

    got = d._route(task, "light", None, time.time(), cls="worker_wake")
    assert got and got["model"] == "vendor/alt-a" and got["fallback"] == "none", got
    assert p.db.kv(key) is None

    modelquota.mark("vendor/alt-a")
    held = {}
    got = d._route(task, "light", None, time.time(), cls="worker_wake", held=held)
    assert got is None and held["why"] == "person", (got, held)
    assert p.db.kv(key) is None


def test_model_quota_a_glm_code_arms_person_kept_planned_check_takes_the_check_model(env, monkeypatch):
    """A real chat-linked GLM-arm code task takes the check model only for its mechanical planned check."""
    from ttp import codearm, modelquota
    p, d = _mq_paced(env, monkeypatch, alternates=("vendor/alt-a",), served=("vendor/alt-a",))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True, "person_writeup": False})
    p.set_config("waiting.check_plan", {"model": "alt-a"})
    d._load_config()
    now = time.time()

    def task(tid=7, wake="plan_check"):
        return {"id": tid, "kind": "code", "priority": 5, "spec": "Goal: fix the parser.", "reply_chat": "c1",
                "result": json.dumps({"status": "waiting", "wake_reason": wake})}

    def record(tid, arm, why="coin"):
        p.db.set_kv(f"{codearm.ARM_KV}{tid}", {"arm": arm, "why": why, "seed": "", "ts": now})

    record(7, "glm")
    arm = codearm.choose(p.db, d.cfg, task(), "light")
    assert arm["arm"] == "glm" and arm["run"] == "claude" and arm["why"] == "person", arm
    got = d._route(task(), "light", None, now, cls="worker_wake")
    assert got["model"] == "vendor/alt-a" and got["fallback"] == "none", got
    assert got[modelquota.KEY]["to"] == "vendor/alt-a", got
    assert d._route(task(wake="timer"), "light", None, now, cls="worker_wake") is None, "ordinary wakes keep the arm's route"
    monkeypatch.setattr(d, "_logged_out", lambda name: True)
    monkeypatch.setattr(d, "_may_probe", lambda name, at: False)
    got = d._route(task(), "light", None, now, cls="worker_wake")
    assert got["model"] == "vendor/alt-a" and got["fallback"] == "auth", "the usual route holds still decide"
    monkeypatch.undo()
    modelquota.mark("vendor/alt-a")
    held = {}
    assert d._route(task(), "light", None, now, cls="worker_wake", held=held) is None
    assert held["why"] == "code arm: person", "no check-model room: the core keep still decides and says why"

    record(8, "claude", "holdout: 0.1")
    assert d._route(task(8), "light", None, now, cls="worker_wake") is None, "a holdout or Claude-arm check stays on core"
    record(9, "glm")
    monkeypatch.setattr(codearm, "bounced", lambda db, tid: "needs Opus")
    assert codearm.choose(p.db, d.cfg, task(9), "light")["run"] == "opus"
    assert d._route(task(9), "light", None, now, cls="worker_wake") is None, "a bounced task keeps every check on Opus"


@pytest.mark.parametrize("full", ["", "chat", "arm"])
@pytest.mark.parametrize("check_is_base", [False, True])
def test_model_quota_a_glm_code_checks_note_matches_the_provider_that_actually_started(env, monkeypatch, full, check_is_base):
    from ttp import budget as bud
    from ttp import codearm, coordinator as coord
    setup = _mq_setup if check_is_base else _mq_paced
    p, d = setup(env, monkeypatch, alternates=("vendor/alt-a",), served=("vendor/alt-a",))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True, "person_writeup": False})
    p.set_config("waiting.check_plan", {"model": _RT_MODEL if check_is_base else "alt-a"})
    _route_config(p, quota={"size": 1000}, route_wait_s=0)
    d._load_config()
    if full == "arm":
        monkeypatch.setattr(codearm, "full", lambda db, cfg: True)
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.append((provider, k.get("note") or {})) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    for prov in (d.cfg.get("core_provider", "claude"), "chat"):
        d.gates[prov] = bud.Gate(prov, regime="windows", max_parallel=1 if full == "chat" and prov == "chat" else 6)
    assert coord.apply(p, [{"type": "task_add", "title": "watch", "spec": "Goal: fix the parser.",
                            "tier": "light", "kind": "code", "priority": 5}]) == []
    task = p.db.one("SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
    p.db.x("UPDATE tasks SET result=?, reply_chat=? WHERE id=?", (json.dumps({
        "status": "waiting", "woke": "check", "plan_tier": "light", "wake_reason": "plan_check"}), "c1", task["id"]))
    p.db.set_kv(f"{codearm.ARM_KV}{task['id']}", {"arm": "glm", "why": "coin", "seed": "", "ts": time.time()})
    if full == "chat":
        p.db.x("INSERT INTO runs(role,provider,started,status,boot_id) VALUES('worker','chat',?,'running',?)",
               (time.time(), d.boot))
    d.dispatch()
    assert started, "the planned check started"
    prov, note = started[-1]
    assert note["check_model"]["took"] is (full != "chat"), note
    if full == "chat":
        assert prov == d.cfg.get("core_provider", "claude") and note["check_model"]["why"] == "route busy_wait_expired", note
    else:
        want = _RT_MODEL if check_is_base else "vendor/alt-a"
        assert prov == "chat" and note["route"]["model"] == want, note
        if not check_is_base:
            assert note["check_model"]["why"].startswith("a planned check runs on vendor/alt-a"), note


def test_model_quota_a_planned_check_run_records_the_check_model_it_tried_in_its_note(env, monkeypatch):
    from ttp import budget as bud
    from ttp import coordinator as coord
    from ttp import glmwork
    p, d = _mq_paced(env, monkeypatch, alternates=("vendor/alt-a",), served=("vendor/alt-a",))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True})
    p.set_config("waiting.check_plan", {"model": "alt-a"})
    d._load_config()
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.append((provider, k.get("note") or {})) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    for prov in (d.cfg.get("core_provider", "claude"), "chat"):
        d.gates[prov] = bud.Gate(prov, regime="windows", max_parallel=6)
    assert coord.apply(p, [{"type": "task_add", "title": "watch", "spec": "Goal: watch the job.\nconclusion: the table",
                            "tier": "light", "kind": "work", "priority": 5}]) == []
    task = p.db.one("SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
    p.db.x("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"status": "waiting", "woke": "check", "plan_tier": "light",
                                                                "wake_reason": "plan_check"}), task["id"]))
    d.dispatch()
    assert started, "the planned check started"
    prov, note = started[-1]
    assert prov == "chat" and note["check_model"]["took"] is True and note["check_model"]["model"] == "alt-a", started
    assert note["check_model"]["why"].startswith("a planned check runs on vendor/alt-a"), note["check_model"]
    # A check-model route that fell back to core did not take the check model, whatever held the endpoint.
    monkeypatch.setattr(glmwork, "arm", lambda *a, **k: {"arm": "glm", "why": "coin"})
    orig = d._route
    for fallback in ("auth", "quota", "paced"):
        monkeypatch.setattr(d, "_route", lambda *a, _fallback=fallback, **k: (
            lambda e: e and {**e, "fallback": _fallback})(orig(*a, **k)))
        assert coord.apply(p, [{"type": "task_add", "title": f"watch {fallback}", "spec": "Goal: watch another job.\nconclusion: the table",
                                "tier": "light", "kind": "work", "priority": 5}]) == []
        held_task = p.db.one("SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
        p.db.x("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"status": "waiting", "woke": "check", "plan_tier": "light",
                                                                    "wake_reason": "plan_check"}), held_task["id"]))
        n = len(started)
        d.dispatch()
        monkeypatch.setattr(d, "_route", orig)
        assert len(started) == n + 1 and started[-1][0] == d.cfg.get("core_provider", "claude"), started[n:]
        note = started[-1][1]["check_model"]
        assert note["took"] is False and note["why"] == f"route {fallback}", note
    # a second planned check while the check model has no room: it does not take it, and its note says why
    from ttp import modelquota
    modelquota.mark("vendor/alt-a")
    assert coord.apply(p, [{"type": "task_add", "title": "watch two", "spec": "Goal: watch the other job.\nconclusion: the table",
                            "tier": "light", "kind": "work", "priority": 5}]) == []
    two = p.db.one("SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
    p.db.x("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"status": "waiting", "woke": "check", "plan_tier": "light",
                                                                "wake_reason": "plan_check"}), two["id"]))
    n = len(started)
    d.dispatch()
    assert len(started) == n + 1, ("the planned check started", started[n:])
    assert started[-1][1]["check_model"]["took"] is False and started[-1][1]["check_model"]["why"] == "route paced", started[-1]
    # an escalated check is no planned check on the check model: the note's condition is _check_model's, so it carries no record
    planned = dict(task, result=json.dumps({"status": "waiting", "wake_reason": "plan_check"}))
    esc = dict(task, result=json.dumps({"status": "waiting", "wake_reason": "plan_check", "escalated_wake": True}))
    assert d._check_model(planned) == "alt-a" and d._check_model(esc) == ""


def test_model_quota_a_planned_check_run_does_not_claim_the_check_model_when_another_alternate_is_taken(env, monkeypatch):
    from ttp import budget as bud
    from ttp import coordinator as coord
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch, alternates=("vendor/check-model", "vendor/other"),
                     served=("vendor/check-model", "vendor/other"))
    p.set_config("route.glm_work", {"on": True, "model": _RT_MODEL, "quota_alt": True})
    p.set_config("waiting.check_plan", {"model": "check-model"})
    d._load_config()
    modelquota.mark(_RT_MODEL)
    modelquota.mark("vendor/check-model")
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.append((provider, k.get("note") or {})) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    for prov in (d.cfg.get("core_provider", "claude"), "chat"):
        d.gates[prov] = bud.Gate(prov, regime="windows", max_parallel=6)
    assert coord.apply(p, [{"type": "task_add", "title": "watch", "spec": "Goal: watch the job.",
                            "tier": "light", "kind": "work", "priority": 5}]) == []
    task = p.db.one("SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
    p.db.x("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"status": "waiting", "woke": "check", "plan_tier": "light",
                                                                "wake_reason": "plan_check"}), task["id"]))
    d.dispatch()
    assert started, "the planned check started"
    prov, note = started[-1]
    assert prov == "chat" and note[route.KEY]["model"] == "vendor/other", started
    assert note["check_model"]["model"] == "check-model" and note["check_model"]["took"] is False, note["check_model"]


def test_model_quota_a_device_run_takes_no_alternate_on_the_paced_or_the_empty_bucket_path(env, monkeypatch):
    """One rule (daemon._alt_allowed): device work keeps its model or goes to core; an ordinary run takes the alternate."""
    from ttp import modelquota, route
    p, d = _mq_paced(env, monkeypatch)
    now = time.time()
    plain = {"id": 0, "kind": "work", "spec": "Goal: fix the parser."}
    device = dict(plain, spec="Goal: reset the device with tt-smi and run the test on the board", resources=["board-device"])
    assert d._rank_exempt(device) and not d._rank_exempt(plain)
    for how in ("paced", "empty"):
        if how == "empty":   # the endpoint's pace is fine, the model's own bucket is empty
            p, d = _mq_setup(env, monkeypatch)
            modelquota.mark(_RT_MODEL)
        got = d._route_entry(plain, "light", route.TO, _RT_MODEL, now, cls="worker")
        assert got["fallback"] == "none" and got["model"] == "alt-a" and modelquota.KEY in got, (how, got)
        got = d._route_entry(device, "light", route.TO, _RT_MODEL, now, cls="worker")
        assert got["model"] != "alt-a" and not (got.get(modelquota.KEY) or {}).get("to"), (how, got)
        if how == "empty":
            assert got[modelquota.KEY]["why"].endswith(": this run takes no alternate, fallback to the core provider"), got
    assert d._quota_alt(device, _RT_MODEL, "worker", now, "light").get("to") is None, "its hold stays, with no alternate"
    assert d._quota_alt(plain, _RT_MODEL, "worker", now, "light")["to"] == "alt-a"
    assert d._paced_alt(device, _RT_MODEL, "worker", now, "light") is None
    assert d._paced_alt(plain, _RT_MODEL, "worker", now, "light")["to"] == "alt-a"


def test_model_quota_a_paced_run_sheds_by_priority_ahead_of_an_even_spread_and_takes_the_alternate(env, monkeypatch):
    from ttp import glmquota, modelquota, route
    p, d = _mq_paced(env, monkeypatch)
    now = time.time()
    glmquota._file("placeholder").unlink(missing_ok=True)   # _mq_paced spent it: start the window over
    glmquota.add("placeholder", 1, now=now)
    v = glmquota.view(d.cfg, now)
    budget = v["size"] * (1 - float(glmquota.conf(d.cfg)["reserve"] or 0))
    gone = (now - (v["reset"] - 3600)) / 3600
    glmquota.add("placeholder", int(budget * (gone + 0.04)), now=now)   # about 4% ahead of an even spread: only priority 5 sheds
    v = glmquota.view(d.cfg, now)
    assert v["short"] and not v["exhausted"] and 0.02 < v["ahead"] < 0.05, v
    task = {"id": 0, "kind": "work", "spec": "Goal: fix the parser."}
    got = d._route_entry(dict(task, priority=5), "light", route.TO, _RT_MODEL, now, cls="worker")
    assert got["fallback"] == "none" and got["model"] == "alt-a", got
    assert got[modelquota.KEY]["cause"] == glmquota.REASON
    got = d._route_entry(dict(task, priority=3), "light", route.TO, _RT_MODEL, now, cls="worker")
    assert got["model"] == _RT_MODEL and modelquota.KEY not in got, "a priority that is not shed stays on GLM"


def test_model_quota_takes_a_flash_alternate_only_under_five_percent_refusals(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch, alternates=("x-flash",), served=("x-flash",))
    modelquota.mark(_RT_MODEL)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="unmeasured")
    assert prov != "chat" and note[route.KEY]["fallback"] == "quota", "too few calls to know its refusals"
    modelquota.count("x-flash", 100, 5)   # 5%: not under
    assert modelquota.room(p.db, d.cfg, p.state, _RT_MODEL, time.time()) is None
    modelquota.count("x-flash", 100, 4)   # 9 of 200
    assert modelquota.room(p.db, d.cfg, p.state, _RT_MODEL, time.time()) == (1, "x-flash")
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="measured")
    assert prov == "chat" and note[route.KEY]["model"] == "x-flash"
    # Counts start over after a week.
    modelquota.count("x-flash", 1, 1, now=time.time() + modelquota.COUNT_S + 1)
    assert modelquota._state()["x-flash"]["calls"]["n"] == 1


def test_model_quota_a_chat_model_pin_waits_while_its_bucket_is_empty(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    now = time.time()
    assert d._required_model_down({"model": "pinned-m"}, "chat", now) == ""
    modelquota.mark("pinned-m", now=now)
    assert "pinned-m's quota on chat has no room for it until" in d._required_model_down({"model": "pinned-m"}, "chat", now)
    assert d._required_model_down({"model": "pinned-m"}, "claude", now) == ""
    assert d._required_model_down({"model": "pinned-m"}, "chat", modelquota.until("pinned-m") + 1) == ""
    # An unpinned run on chat starts on its tier's model: it waits while that bucket is empty too.
    assert d._required_model_down({"tier": "light"}, "chat", now) == ""
    modelquota.mark(_RT_MODEL, now=now)
    assert f"{_RT_MODEL}'s quota on chat has no room for it until" in d._required_model_down({"tier": "light"}, "chat", now)


def test_model_quota_a_chat_model_pin_waits_for_room_with_glm_quota_alt_off_too(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch, on=False)
    now = time.time()
    task = {"model": "pinned-m", "kind": "work", "tier": "light"}
    _mq_runs(p, "pinned-m", 4, 1_000_000)
    _mq_reading("pinned-m", 1_500_000)
    assert d._required_model_down(task, "chat", now) == "", "the reading covers the run"
    _mq_reading("pinned-m", 400_000)
    assert "pinned-m's quota on chat has no room for it until" in d._required_model_down(task, "chat", now)
    modelquota.mark("pinned-m", now=now)
    assert "pinned-m's quota on chat has no room for it until" in d._required_model_down(task, "chat", now)


def test_model_quota_stop_with_an_alternate_free_neither_pauses_nor_cools_the_endpoint(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 2400
    modelquota.mark(_RT_MODEL, {"reset": end})   # the bridge marks it on the 429
    run, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "quota_until": end, "upstream": {"status": 429, "code": "quota_exceeded"}}})
    assert run["status"] == "limit" and task["status"] == "queued" and route.of(run["note"])["fallback"] == "quota"
    assert p.db.kv("limited:chat") is None and p.db.kv(route.COOL + "chat") is None
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="next")
    assert prov == "chat" and note[route.KEY]["model"] == "alt-a"
    # No alternate with room: the provider's pause holds chat to the window's end, as before.
    modelquota.mark("alt-a", {"reset": end})
    modelquota.mark("alt-b", {"reset": end})
    tid = p.db.add_task("build 2", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid, {"stopped": "quota", "bridge": {"last_fault": "rate_limit", "quota_until": end}})
    assert p.db.kv("limited:chat")["until"] == end


def _mq_sitter(env, monkeypatch, on=True, **kw):
    """The daemon's watcher (babysit.Babysitter) on a stub endpoint: every call answers skip; `asked` lists the models."""
    from ttp import babysit, modelquota
    p, d = _mq_setup(env, monkeypatch, on=on, **kw)
    asked, lines = [], []

    def post(s, messages, timeout):
        asked.append(s["model"])
        if modelquota.until(s["model"]):   # an empty bucket answers a quota 429, as _post raises it
            raise babysit.QuotaWait("HTTP 429", modelquota.until(s["model"]))
        return {"choices": [{"message": {"content": "skip"}}], "usage": {}}
    assert isinstance(d.jev, babysit.Babysitter)
    d.jev.post, d.jev.jev, d.jev.log, d.jev.lines = post, _BsJev(), lines.append, lines
    return p, d, d.jev, asked


def test_model_quota_an_empty_bucket_moves_a_watcher_call_to_a_listed_alternate_with_room(env, monkeypatch):
    from ttp import modelquota
    p, d, b, asked = _mq_sitter(env, monkeypatch)
    assert b.decide("state", _BS_Q, purpose="wake_gate") == {"needed": {"noul": 0.0}} and asked == [_RT_MODEL]
    modelquota.mark(_RT_MODEL)
    asked.clear()
    assert b.decide("state", _BS_Q, purpose="wake_gate") == {"needed": {"noul": 0.0}}
    assert asked == ["alt-a"] and b.last_decision["model"] == "alt-a" and b.jev.calls == 0, "no call into the empty bucket"
    assert b.decision("state", "wake?", purpose="wake_gate")["model"] == "alt-a" and b.pause.until == 0


def test_model_quota_a_watcher_with_no_alternate_room_waits_for_the_reset_not_a_cool_down(env, monkeypatch, mock_chat):
    from ttp import babysit, endpoint, modelquota
    p, d, b, asked = _mq_sitter(env, monkeypatch)
    end = time.time() + 2400
    for m in (_RT_MODEL, "alt-a", "alt-b"):
        modelquota.mark(m, {"reset": end - (m == "alt-b") * 600})
    assert b.decide("state", _BS_Q, purpose="wake_gate") == {"needed": {"noul": 0.5}}, "Jev decides meanwhile"
    assert asked == [] and b.pause.until == end - 600, "held to the earliest reset, not COOL_S"
    assert b.decision("state", "wake?") is None and asked == [] and b.jev.calls == 1, "no repeated 429s"
    # A real quota 429 marks the asked-for model's bucket and carries the 429's reset.
    up = mock_chat((429, _QUOTA_BODY))
    monkeypatch.setattr(endpoint, "credentials", lambda alias: ("k", up.url))
    s = {"alias": "placeholder", "base_url": "", "model": "q-model"}
    with pytest.raises(babysit.QuotaWait) as e:
        babysit._post(s, [{"role": "user", "content": "hi"}], 5)
    assert str(e.value) == "HTTP 429" and e.value.until == modelquota.until("q-model") > time.time()


def test_model_quota_a_watcher_waits_only_for_the_alternates_it_can_use(env, monkeypatch):
    from ttp import modelquota
    p, d, b, asked = _mq_sitter(env, monkeypatch, alternates=({"model": "light-only", "tiers": ["light"]}, "alt-b"),
                                served=("light-only", "alt-b"))
    assert modelquota.alternates() == [(2, "alt-b")], "the refill list the wait reads holds no tier-limited alternate"
    end = time.time() + 2400
    modelquota.mark(_RT_MODEL, {"reset": end})
    modelquota.mark("alt-b", {"reset": end - 600})
    assert b.decide("state", _BS_Q, purpose="wake_gate") == {"needed": {"noul": 0.5}} and asked == [], \
        "a watcher call never takes a light-only alternate, even with room"
    modelquota.mark("light-only", {"reset": end - 900})
    b.pause.until = 0
    assert b.decide("state", _BS_Q, purpose="wake_gate") == {"needed": {"noul": 0.5}}
    assert asked == [] and b.pause.until == end - 600, "held to the first refill it can use, not the light-only one"


def test_model_quota_watcher_moves_never_reach_person_facing_runs(env, monkeypatch):
    from ttp import modelquota, route
    p, d, b, asked = _mq_sitter(env, monkeypatch)
    modelquota.mark(_RT_MODEL)
    assert b.decision("state", "wake?", purpose="wake_gate")["model"] == "alt-a"
    for n, task in enumerate(({"reply_chat": "c1"}, {"kind": "question"})):
        prov, _, note = _route_dispatch(p, d, monkeypatch, title=f"person {n}", **task)
        assert prov != "chat" and "to" not in (note.get(route.KEY) or {}).get(modelquota.KEY, {}), (task, note)


def test_model_quota_watcher_skips_an_unmeasured_flash_and_asks_the_core_provider_last(env, monkeypatch):
    from ttp import modelquota
    p, d, b, asked = _mq_sitter(env, monkeypatch, alternates=("x-flash", "alt-b"), served=("x-flash", "alt-b"))
    modelquota.mark(_RT_MODEL)
    assert b.decision("state", "wake?")["model"] == "alt-b" and asked == ["alt-b"], "flash only once measured"
    modelquota.mark("alt-b")
    asked.clear()
    assert b.decide("state", _BS_Q) == {"needed": {"noul": 0.5}} and asked == [] and b.jev.calls == 1
    assert "no listed alternate has room" in b.lines[-1] and b.lines[-1].endswith("; Jev decides"), b.lines


def test_model_quota_flag_off_leaves_the_watcher_unchanged(env, monkeypatch):
    from ttp import babysit, modelquota
    p, d, b, asked = _mq_sitter(env, monkeypatch, on=False)
    modelquota.mark(_RT_MODEL, {"reset": time.time() + 2400})
    t0 = time.time()
    assert b.decide("state", _BS_Q) == {"needed": {"noul": 0.5}} and asked == [_RT_MODEL], "asked as before"
    assert t0 + babysit.COOL_S <= b.pause.until <= time.time() + babysit.COOL_S, "the 429 cools down as before"


def test_model_quota_coordinator_wake_triage_skips_an_empty_bucket_while_the_flag_is_on(env, monkeypatch):
    from ttp import babysit, modelquota, waketriage
    p, d = _mq_setup(env, monkeypatch)
    asked = []
    monkeypatch.setattr(babysit, "_post", lambda s, messages, timeout: (asked.append(s["model"]), {
        "choices": [{"message": {"content": "skip"}}], "usage": {}})[1])
    modelquota.mark(_RT_MODEL)
    for n, (buckets, want) in enumerate(((None, _RT_MODEL), (p.state, "alt-a"))):
        now = time.time()
        p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(?,?,?,?,?,?)",
               (now, "test", "observation", "normal", f"routine {n}", "queued"))
        ev = dict(p.db.one("SELECT * FROM events ORDER BY id DESC LIMIT 1"))
        assert waketriage.fold(p.db, d.cfg, [ev], now, buckets=buckets)[0] and asked[-1] == want, asked
    assert d._quota_on(), "the daemon passes the state folder only while the flag is on"


def test_model_quota_records_each_empty_window_and_counts_empty_minutes_per_hour(env, monkeypatch):
    from ttp import glmshare, modelquota
    _mq_home(env, monkeypatch)
    h = 1_800_000_000 // 3600 * 3600
    # An empty llm header (lowest of the hourly, daily and monthly windows, no reset) marks to the hour's end;
    # past it the bucket has room, and the next run's 429 sets the longer window's real reset.
    modelquota.note("w-model", {"x-quota-remaining-llm_tokens": "0"}, now=h + 1800)
    assert modelquota.until("w-model", now=h + 3601) == 0.0
    modelquota.mark("w-model", {"reset": h + 3 * 3600}, now=h + 3600 + 600)
    modelquota.mark("w-model", now=h + 3600 + 900)   # still empty: its window grows, no new one
    assert modelquota._state()["w-model"]["empty"] == [[h + 1800, h + 3600], [h + 4200, h + 3 * 3600]]
    got = modelquota.empty_minutes(h, h + 3 * 3600)
    assert got == {"w-model": {h: 30.0, h + 3600: 50.0, h + 7200: 60.0}}
    assert modelquota.empty_minutes(h + 3600, h + 3600 + 1800) == {"w-model": {h + 3600: 20.0}}, "clipped to the window"
    line = glmshare.empty_lines(got)
    assert line == ["quota bucket of w-model empty (min per UTC hour): 01-15 08h 30, 01-15 09h 50, 01-15 10h 60"], line
    # A window older than EMPTY_S is dropped at the next mark.
    modelquota.mark("w-model", now=h + modelquota.EMPTY_S + 4 * 3600)
    assert [w[0] for w in modelquota._state()["w-model"]["empty"]] == [h + modelquota.EMPTY_S + 4 * 3600]


def _mq_429(resource, window, reset, limit, used):
    return (f'{{"error": {{"code": "quota_exceeded", "message": "Quota exceeded for {resource} on model w-model '
            f'({window} limit: {limit})", "resets_at": "{reset}", "limit": {limit}, "used": {used}}}}}')


def test_model_quota_names_the_limit_that_emptied_the_bucket_and_waits_for_its_own_reset(env, monkeypatch):
    import datetime
    from ttp import glmquota, glmshare, modelquota
    _mq_home(env, monkeypatch)
    h = 1_800_000_000 // 3600 * 3600
    iso = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()   # noqa: E731
    # Made-up 429 bodies: requests an hour, tokens an hour, a daily request limit (reset at the next midnight UTC).
    midnight = (h // 86400 + 1) * 86400
    cases = [("llm_requests", "hourly", h + 3600, 1000, 1000, "hourly request limit"),
             ("llm_tokens", "hourly", h + 3600, 100_000_000, 100_000_000, "hourly token limit"),
             ("llm_requests", "daily", midnight, 5000, 5000, "daily request limit")]
    for i, (res, win, reset, limit, used, name) in enumerate(cases):
        got = glmquota.parse(_mq_429(res, win, iso(reset), limit, used))
        assert got["resource"] == res and got["window_s"] == {"hourly": 3600, "daily": 86400}[win], got
        modelquota.mark("w-model", got, now=h + 600, cut=True)
        assert modelquota.until("w-model", now=h + 900) == reset, "the window's own reset, not the hour's end"
        assert modelquota.empty_why(h, h + 900)["w-model"] == (res, got["window_s"], h + 600, reset, reset)
        assert modelquota.limit_name(res, got["window_s"]) == name
        line = glmshare.empty_lines(modelquota.empty_minutes(h, h + 900), modelquota.empty_why(h, h + 900))
        clock = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%m-%d %H:%M")   # noqa: E731
        assert line[0].endswith(f"; {name} reached {clock(h + 600)} UTC, resets {clock(reset)} UTC"), line
        with glmquota._locked(modelquota.FILE) as path:   # the next case starts from an empty bucket
            glmquota._write(path, {})
    # Status names it while the bucket is empty, and stops at the reset.
    modelquota.mark("w-model", glmquota.parse(_mq_429("llm_requests", "hourly", iso(h + 3600), 25, 25)), now=h + 700, cut=True)
    assert modelquota.empty_now_lines(h + 800, lambda t: f"T{int(t - h)}") == [
        "quota bucket of w-model empty: hourly request limit reached T700, resets T3600"]
    assert modelquota.empty_now_lines(h + 3601, str) == []
    with glmquota._locked(modelquota.FILE) as path:
        glmquota._write(path, {})
    # A header-only mark names no limit: the line stays as it was, and a later 429 names it on the same window.
    modelquota.note("w-model", {"x-quota-remaining-llm_tokens": "0"}, now=h + 1800)
    assert modelquota.empty_why(h, h + 3600) == {}
    assert "reached" not in glmshare.empty_lines(modelquota.empty_minutes(h, h + 3600))[0]
    modelquota.mark("w-model", glmquota.parse(_mq_429("llm_tokens", "daily", iso(midnight), 9, 9)), now=h + 2000, cut=True)
    assert modelquota.empty_why(h, h + 3600)["w-model"] == ("llm_tokens", 86400, h + 1800, midnight, midnight)
    # A later window marked from a header alone is not paired with the older window's name.
    modelquota.note("w-model", {"x-quota-remaining-llm_tokens": "0"}, now=midnight + 100)
    assert modelquota.empty_why(h, midnight + 200) == {}


def test_quota_empty_alert_fires_once_a_day_and_not_on_a_short_dip(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    now = time.time()
    count = lambda: p.db.one("SELECT COUNT(*) n FROM events WHERE kind='quota_bucket_empty'")["n"]   # noqa: E731
    modelquota.mark("dip-model", {"reset": now - 3600 * 2, "window_s": 3600, "resource": "llm_tokens"}, now=now - 3 * 3600)
    d.watch_quota_empty()
    assert count() == 0, "one hour empty is under the default 4 h"
    modelquota.mark("w-model", {"reset": now - 3600, "window_s": 86400, "resource": "llm_requests"}, now=now - 6 * 3600)
    d._quota_empty_checked = 0.0
    d.watch_quota_empty()
    d._quota_empty_checked = 0.0
    d.watch_quota_empty()   # once a day
    assert not modelquota.claim_daily_alert("w-model", now), "the stamp is host-wide: another project's daemon stays quiet too"
    ev = p.db.q("SELECT severity, text FROM events WHERE kind='quota_bucket_empty'")
    assert len(ev) == 1 and ev[0]["severity"] == "normal", ev
    assert "w-model" in ev[0]["text"] and "daily request limit" in ev[0]["text"] and "5.0 h" in ev[0]["text"], ev
    from ttp import timefmt
    assert f"resets {timefmt.long(now - 3600, d.p)}" in ev[0]["text"], "the 429's own reset, not the hold's end"
    from ttp import project
    assert project.unknown_key_hint("coordinator.quota_empty_alert_h") is None, "settable through ttp config"
    d.cfg["coordinator"] = {"quota_empty_alert_h": 0.5}   # its own threshold
    d._quota_empty_checked = 0.0
    d.watch_quota_empty()
    assert count() == 2 and "dip-model" in p.db.q("SELECT text FROM events WHERE kind='quota_bucket_empty' ORDER BY id")[1]["text"]


def _mq_alert(env, monkeypatch, on):
    """(events raised, whether the model's daily stamp was taken) by a project routing to the model or not."""
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch, on=on)
    now = time.time()
    modelquota.mark("r-model", {"reset": now + 3600, "window_s": 86400, "resource": "llm_requests"}, now=now - 6 * 3600)
    d.watch_quota_empty()
    n = p.db.one("SELECT COUNT(*) n FROM events WHERE kind='quota_bucket_empty'")["n"]
    return n, not modelquota.claim_daily_alert("r-model", now)


def test_quota_empty_alert_is_not_raised_and_takes_no_stamp_by_a_project_that_does_not_route_to_the_model(env, monkeypatch):
    assert _mq_alert(env, monkeypatch, on=False) == (0, False)


def test_quota_empty_alert_is_raised_and_stamped_by_a_project_that_routes_to_the_model(env, monkeypatch):
    assert _mq_alert(env, monkeypatch, on=True) == (1, True)


def test_a_stale_429_reset_is_not_stored_and_the_window_end_stands_for_it(env, monkeypatch):
    from ttp import modelquota
    _mq_home(env, monkeypatch)
    now = time.time()
    modelquota.mark("s-model", {"reset": now - 10, "window_s": 3600, "resource": "llm_tokens"}, now=now)
    w = modelquota._state()["s-model"]["empty"][-1]
    assert len(w) == 5 and w[4] == 0, w
    assert modelquota.empty_why(now - 60, now + 1)["s-model"][4] == w[1], "no reset in the past: the hold's end"


def test_model_quota_a_worse_alternate_is_rolled_back_in_its_project_alone(env, monkeypatch):
    from ttp import modelquota, rollout, route
    p, d = _mq_setup(env, monkeypatch)   # on by the project's own setting, the rollout level off
    assert rollout.level(modelquota.FLAG) == "off"
    worse = {"state": "worse", "why": "alternate alt-a: worse than the Claude baseline", "n": 4, "model": "alt-a"}
    recs = rollout.wave_tick(time.time(), lambda *a: worse, {p.name: p})
    assert [(r["op"], r["project"], r["model"]) for r in recs] == [("project_rollback", p.name, "alt-a")]
    assert d._quota_on(), "the flag stays on in the project"
    assert modelquota.rolled_back_models(p.name) == {"alt-a"} and modelquota.rolled_back_models("other") == set()
    # Its coordinator and the change lines name the alternate and the key that restores it alone.
    rollout.project_events(p)
    ev = p.db.q("SELECT text FROM events WHERE kind='rollout_wave'")
    assert len(ev) == 1 and f"`ttp rollout arm {modelquota.FLAG} {p.name}:alt-a`" in ev[0]["text"], ev
    assert any(f"{modelquota.FLAG} rolled back alternate alt-a for this project" in x
               for x in rollout.change_lines(p.name, 0)), rollout.change_lines(p.name, 0)
    modelquota.mark(_RT_MODEL)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="skips alt-a")
    assert prov == "chat" and note[route.KEY]["model"] == "alt-b", note
    said = rollout.arm(modelquota.FLAG, project=f"{p.name}:alt-a")
    assert said == f"{modelquota.FLAG} re-armed in {p.name}: alternate alt-a is used there again", said
    assert rollout.armed_at(f"{p.name}:alt-a", modelquota.FLAG) > 0 == rollout.armed_at(p.name, modelquota.FLAG)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="alt-a again")
    assert note[route.KEY]["model"] == "alt-a", note


def test_model_quota_config_problems_name_an_ignored_entry_and_an_unknown_tier(env, monkeypatch):
    from ttp import modelquota, project, route
    home = _mq_home(env, monkeypatch)
    assert modelquota.problems() == []
    _mq_alternates(home, ["ok", {"model": "m", "tiers": ["light"]}, {"model": "m", "tiers": []}])
    assert route.config_problems({}) == []
    _mq_alternates(home, ["ok", {"model": "x", "tiers": ["lite"]}, {"model": 5}, {"model": "y", "tier": ["light"]},
                          {"model": "z", "tiers": "light"}, 7])
    got = modelquota.problems()
    assert [g.split(":")[0].removeprefix("account setting ") for g in got] == [f"{modelquota.ALT_KEY}[{i}].tiers" if i == 1 else f"{modelquota.ALT_KEY}[{i}]"
                                              for i in (1, 2, 3, 4, 5)]
    assert "lite" in got[0] and route.config_problems({}) == got, "the project's config problems carry them"
    assert modelquota.alternates("light") == [(1, "ok")], "a misspelt tier serves no run; a malformed entry is ignored"
    project.set_account_setting(modelquota.ALT_KEY, "alt-a")
    assert len(modelquota.problems()) == 1 and modelquota.alternates() == []
    for bad in ([{"model": "x", "tiers": ["lite"]}], [{"model": "x", "tier": ["light"]}], "alt-a"):
        assert modelquota.check_setting(modelquota.ALT_KEY, bad), "the account-setting command refuses it"
    assert modelquota.check_setting(modelquota.ALT_KEY, [{"model": "x", "tiers": ["light"]}]) == ""
    from ttp import cli
    with pytest.raises(SystemExit):
        cli.main(["config", "--account", modelquota.ALT_KEY, json.dumps([{"model": "x", "tiers": ["lite"]}])])


def test_model_quota_tier_limited_alternate_serves_only_its_tiers(env, monkeypatch):
    from ttp import modelquota, route
    home = _mq_home(env, monkeypatch)
    entries = ["plain", {"model": "light-only", "tiers": ["light"]}, {"model": 5}, {"tiers": ["light"]},
               {"model": "any-tier", "tiers": []}, {"model": "bad-tiers", "tiers": "light"}, 7, "", {"model": "dict-any"},
               {"model": "typo", "tier": ["light"]}, {"model": "null-tiers", "tiers": None}]
    _mq_alternates(home, entries)
    assert modelquota.alternates("light") == [(1, "plain"), (2, "light-only"), (3, "any-tier"), (4, "dict-any")], \
        "a malformed entry is ignored, a misspelt or null tiers too"
    assert modelquota.alternates("standard") == modelquota.alternates() == [(1, "plain"), (3, "any-tier"), (4, "dict-any")]
    p, d = _mq_setup(env, monkeypatch, alternates=({"model": "light-only", "tiers": ["light"]}, "plain"),
                     served=("light-only", "plain"))
    now = time.time()
    room = lambda tier: modelquota.room(p.db, d.cfg, p.state, _RT_MODEL, now, tier=tier)
    assert room("light") == (1, "light-only")
    assert room("standard") == (2, "plain"), "the light-limited entry is skipped for a standard run"
    assert room(None) == (2, "plain"), "an unknown tier takes only the unlimited entries"
    modelquota.mark("plain")
    assert room("standard") is None and room("light") == (1, "light-only")
    modelquota.mark(_RT_MODEL)   # a routed light run takes it through the dispatcher
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="light run")
    assert prov == "chat" and note[route.KEY]["model"] == "light-only"


def test_model_quota_a_light_only_alternate_with_room_keeps_the_provider_unpaused(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch, alternates=({"model": "light-only", "tiers": ["light"]},), served=("light-only",))
    end = time.time() + 2400
    modelquota.mark(_RT_MODEL, {"reset": end})
    stop = {"stopped": "quota", "bridge": {"last_fault": "rate_limit", "quota_until": end}}
    standard = {"tier": "standard", "to": "chat", "model": _RT_MODEL, "fallback": "none"}
    tid = p.db.add_task("build", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid, stop, routed=standard)
    assert p.db.kv("limited:chat") is None, "light runs keep the light-only alternate after a standard run's 429"
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="light run")
    assert prov == "chat" and note[route.KEY]["model"] == "light-only", note
    modelquota.mark("light-only", {"reset": end})
    tid = p.db.add_task("build 2", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid, stop, routed=standard)
    assert p.db.kv("limited:chat")["until"] == end


def test_model_quota_a_light_run_takes_the_alternate_and_a_standard_run_falls_to_core(env, monkeypatch):
    """alt-fires: the alternate is limited to its listed tiers, so on an empty bucket a light run starts on it
    and a standard run, whose tier no alternate serves, starts on the core provider with fallback quota."""
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch, alternates=({"model": "light-only", "tiers": ["light"]},), served=("light-only",))
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": "https://example.invalid/v1",
                                    "tiers": {"light": {"model": _RT_MODEL, "route": True},
                                              "standard": {"model": _RT_MODEL, "route": True}}})
    d._load_config()
    modelquota.mark(_RT_MODEL)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="light run")
    assert prov == "chat" and note[route.KEY]["model"] == "light-only", note
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="standard run", tier="standard")
    assert prov != "chat" and note[route.KEY]["fallback"] == "quota", note
    assert note[route.KEY][modelquota.KEY]["why"].endswith(": no alternate for its tier has room, fallback to the core provider")


def test_model_quota_a_light_run_refused_midrun_restarts_on_the_alternate(env, monkeypatch):
    """alt-midrun: the chat provider cannot swap a model inside one session, so a quota 429 ends the run, which
    is requeued with no attempt spent and starts again on the alternate, the provider unpaused."""
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch, alternates=({"model": "light-only", "tiers": ["light"]},), served=("light-only",))
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 2400
    modelquota.mark(_RT_MODEL, {"reset": end})
    run, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "quota_until": end, "upstream": {"status": 429, "code": "quota_exceeded"}}})
    assert run["status"] == "limit" and task["status"] == "queued" and p.db.kv("limited:chat") is None
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="again")
    assert prov == "chat" and note[route.KEY]["model"] == "light-only"
    assert note[route.KEY][modelquota.KEY]["from"] == _RT_MODEL


def test_model_quota_a_flash_tier_model_is_used_only_while_its_refusal_rule_passes(env, monkeypatch):
    """flash-tier: a tier whose model id says flash takes the next route (the core provider) until the refusal
    rule passes, as an alternate does."""
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch, alternates=(), served=())
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": "https://example.invalid/v1",
                                    "tiers": {"light": {"model": "x-flash", "route": True}}})
    d._load_config()
    route.write_served(p.state, "chat", True, "HTTP 200", ["x-flash"], time.time())
    assert not modelquota.flash_ok("x-flash") and modelquota.flash_ok("plain-model")
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="unmeasured")
    assert prov != "chat" and note[route.KEY]["fallback"] == "flash" and "flash" in route.REASONS
    modelquota.count("x-flash", 100, 5)   # 5%: not under
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="refused")
    assert prov != "chat" and note[route.KEY]["fallback"] == "flash"
    modelquota.count("x-flash", 100, 4)   # 9 of 200
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="measured")
    assert prov == "chat" and note[route.KEY]["model"] == "x-flash" and note[route.KEY]["fallback"] == "none"


# Admission: a run starts on a model only when its last remaining-tokens reading, less the expected use of the
# runs already in flight there, covers the run's expected size (the p75 of the project's own finished runs of its
# kind and tier); a run the quota cut holds new starts off the model past its reset.

def _mq_runs(p, model, n, tokens, kind="work", tier="light", status="ok"):
    now = time.time()
    for _ in range(n):
        tid = p.db.add_task("h", "", kind=kind, tier=tier, priority=3, budget_usd=1.0, labels=[])
        p.db.x("INSERT INTO runs(task,role,provider,model,started,ended,status,input_tokens,cache_read_tokens,output_tokens) "
               "VALUES(?,?,?,?,?,?,?,?,?,?)", (tid, "worker", "chat", model, now - 100, now - 50,
                                               status, tokens // 2, tokens // 4, tokens - tokens // 2 - tokens // 4))


def _mq_reading(model, remaining, now=None):
    from ttp import modelquota
    modelquota.note(model, {"x-quota-remaining-llm_tokens": str(remaining)}, now)


def test_model_quota_a_run_that_does_not_fit_the_remaining_tokens_does_not_start_on_the_model(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    _mq_runs(p, _RT_MODEL, 4, 1_000_000)
    _mq_runs(p, _RT_MODEL, 4, 9_000_000, kind="plan", tier="standard")   # another kind's runs do not count
    assert modelquota.expected(p.db, _RT_MODEL, "work", "light") == 1_000_000
    assert modelquota.expected(p.db, _RT_MODEL, "work", "heavy") == modelquota.DEFAULT_NEED, "no history: the default"
    _mq_reading(_RT_MODEL, 1_500_000)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="fits", kind="work")
    assert prov == "chat" and note[route.KEY]["model"] == _RT_MODEL and modelquota.KEY not in note[route.KEY]
    _mq_reading(_RT_MODEL, 900_000, now=time.time() + 6)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="too big", kind="work")
    q = note[route.KEY][modelquota.KEY]
    assert prov == "chat" and note[route.KEY]["model"] == "alt-a" and q["to"] == "alt-a", "the alternate takes it"
    assert "do not cover" in q["why"] and q["until"] > time.time()
    # With no alternate with room it starts on the core provider, fallback quota, as for an empty bucket.
    modelquota.mark("alt-a")
    modelquota.mark("alt-b")
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="no alternate", kind="work")
    assert prov != "chat" and note[route.KEY]["fallback"] == "quota"
    # A reading from an earlier hour says nothing of this one: the next answer refreshes it.
    assert modelquota.fit_until(p.db, _RT_MODEL, "work", "light", time.time() + 2 * 3600) == 0.0


def test_model_quota_runs_in_flight_of_every_project_count_against_the_remaining_tokens(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    _mq_runs(p, _RT_MODEL, 4, 1_000_000)
    now = time.time()
    _mq_reading(_RT_MODEL, 2_500_000, now)
    assert modelquota.fit_until(p.db, _RT_MODEL, "work", "light", now) == 0.0
    # Two runs in flight, one of them another project's (the register is account-wide): 2M of the 2.5M is spoken for.
    modelquota.begin(p.db, p.name, 1, _RT_MODEL, "work", "light", now)
    modelquota.begin(p.db, "other-project", 9, _RT_MODEL, "work", "light", now)
    modelquota.begin(p.db, "other-project", 10, "another-model", "work", "light", now)
    assert modelquota.inflight(_RT_MODEL, now) == 2_000_000
    assert modelquota.fit_until(p.db, _RT_MODEL, "work", "light", now) > now
    # A reading of an earlier hour awaits the next answer while one is in flight; with none in flight a start may go.
    late = now + 3700
    assert modelquota.fit_until(p.db, _RT_MODEL, "work", "light", late) > late
    # An entry whose end was never recorded stops counting after RUNNING_S; an unreadable one counts for nothing.
    glmquota_state = modelquota.glmquota._read(modelquota.glmquota._file(modelquota.RUNNING))
    modelquota.glmquota._write(modelquota.glmquota._file(modelquota.RUNNING), {**glmquota_state, "bad:1": {"model": _RT_MODEL, "need": "x"}})
    assert modelquota.inflight(_RT_MODEL, now) == 2_000_000
    assert modelquota.inflight(_RT_MODEL, now + modelquota.RUNNING_S + 1) == 0
    modelquota.finish(p.name, 1)
    modelquota.finish("other-project", 9)
    assert modelquota.inflight(_RT_MODEL, now) == 0 and modelquota.fit_until(p.db, _RT_MODEL, "work", "light", late) == 0.0


def test_model_quota_a_glm_start_registers_as_in_flight_and_its_end_takes_it_off(env, monkeypatch):
    from ttp import modelquota, redact, route

    class Built(Exception):
        pass
    seen = []

    def private_dir(path):   # the run row and its register entry exist; no agent process starts
        seen.append(modelquota.inflight(_RT_MODEL))
        raise Built()
    monkeypatch.setattr(redact, "private_dir", private_dir)
    p, d = _mq_setup(env, monkeypatch)
    tid = p.db.add_task("t", "s", kind="work", tier="light", priority=3)
    with pytest.raises(Built):
        d.start_run("worker", "go", "chat", "light", str(p.root), task=p.db.task(tid),
                    note={route.KEY: {"to": "chat", "model": _RT_MODEL, "fallback": "none"}})
    assert seen == [modelquota.DEFAULT_NEED]
    assert modelquota.inflight(_RT_MODEL) == 0   # a start that launched nothing leaves no entry
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,note) VALUES(?,?,?,?,?,?,?)",
                 (tid, "worker", "chat", _RT_MODEL, time.time() - 30, "running", "{}"))
    modelquota.begin(p.db, p.name, rid, _RT_MODEL, "work", "light")
    assert modelquota.inflight(_RT_MODEL) == modelquota.DEFAULT_NEED
    (p.runs / str(rid)).mkdir(parents=True)
    d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                 {"rc": 1, "started": time.time() - 30, "ended": time.time()})
    assert modelquota.inflight(_RT_MODEL) == 0
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,note) VALUES(?,?,?,?,?,?,?)",
                 (tid, "worker", "chat", _RT_MODEL, time.time() - 30, "running", "{}"))
    modelquota.begin(p.db, p.name, rid, _RT_MODEL, "work", "light")
    d._abandon_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)))   # a run whose end cannot be processed
    assert modelquota.inflight(_RT_MODEL) == 0


def test_model_quota_admission_and_the_cut_hold_apply_with_the_alternate_flag_off(env, monkeypatch):
    """glm_quota_alt only lets a held run take an alternate: a project without it is held off the model all the same,
    goes to the core provider (or the bounded wait) and its limit end marks the bucket."""
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch, on=False)
    assert not d._quota_on()
    _mq_runs(p, _RT_MODEL, 4, 1_000_000)
    _mq_reading(_RT_MODEL, 400_000)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="flag off", kind="work")
    assert prov != "chat" and note[route.KEY]["fallback"] == "quota" and "to" not in note[route.KEY][modelquota.KEY]
    assert " 0 held by admission" not in modelquota.tally_line(p.name)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 3000
    _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "quota_until": end, "quota": {"limit": 25, "used": 25, "reset": end}}})
    assert modelquota.until(_RT_MODEL) >= end


def test_model_quota_a_limit_end_holds_new_starts_to_its_reset_for_every_project_and_backs_off(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    now = time.time()
    # A short window's 429 (reset seconds away): the next start waits longer than that, doubling per limit end in a row.
    modelquota.mark(_RT_MODEL, {"reset": now + 20, "used": 25, "limit": 25}, now, cut=True)
    first = modelquota.until(_RT_MODEL, now)
    assert first >= now + modelquota.BACKOFF_S
    modelquota.mark(_RT_MODEL, {"reset": first + 21, "used": 25, "limit": 25}, first + 1, cut=True)
    second = modelquota.until(_RT_MODEL, first + 1)
    assert second - (first + 1) >= 2 * modelquota.BACKOFF_S
    # The account's file holds it: a second project's dispatcher reads the same bucket and starts no run on the model.
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="after the cut", kind="work")
    assert note[route.KEY][modelquota.KEY]["from"] == _RT_MODEL and note[route.KEY][modelquota.KEY]["until"] >= second
    # A per-minute 429 (a window of a minute) holds the model to that reset only, never as a bucket mark.
    modelquota.mark("minute-model", {"reset": now + 30, "window_s": 60}, now, cut=True)
    assert modelquota.until("minute-model", now) == now + 30
    assert not modelquota._state()["minute-model"].get("until") and not modelquota._state()["minute-model"].get("streak")
    # An answer with tokens left ends the streak.
    _mq_reading(_RT_MODEL, 5_000_000, second + 1)
    assert modelquota._state()[_RT_MODEL]["streak"] == 0


def test_model_quota_the_backoff_doubles_when_the_bridge_marks_the_same_cut_first(env, monkeypatch):
    from ttp import modelquota
    now = time.time()
    got = {"reset": now + 20, "used": 25, "limit": 25}
    modelquota.mark(_RT_MODEL, got, now)   # the bridge's mark at the 429, the run's end then marks it as a cut
    modelquota.mark(_RT_MODEL, got, now + 1, cut=True)
    first = modelquota.until(_RT_MODEL, now + 1)
    assert first >= now + 1 + modelquota.BACKOFF_S
    later = first + 1
    got = {"reset": later + 20, "used": 25, "limit": 25}
    modelquota.mark(_RT_MODEL, got, later)
    modelquota.mark(_RT_MODEL, got, later + 1, cut=True)
    assert modelquota.until(_RT_MODEL, later + 1) - (later + 1) >= 2 * modelquota.BACKOFF_S


def test_model_quota_a_run_cut_by_the_quota_marks_the_bucket_when_the_bridge_missed_it(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 40
    run, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "quota_until": end, "quota": {"limit": 25, "used": 25, "reset": end},
        "upstream": {"status": 429, "code": "quota_exceeded"}}})
    assert run["status"] == "limit" and modelquota.until(_RT_MODEL) >= time.time() + modelquota.BACKOFF_S - 5
    assert "1 ended limit" in modelquota.tally_line(p.name)


def test_model_quota_a_minute_cap_end_waits_out_the_minute_without_an_attempt_or_an_hourly_mark(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    modelquota.mark("alt-a")   # no alternate has room: the start waits the minute
    modelquota.mark("alt-b")
    tid = p.db.add_task("paced", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 40
    run, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "quota_until": end,
        "quota": {"limit": 25, "used": 25, "reset": end, "window_s": 60}}})
    assert run["status"] == "limit" and task["status"] == "queued" and task["attempts"] == 0
    assert task["not_before"] >= end + 3, "it must not be requeued inside the same minute"
    assert modelquota.until(_RT_MODEL) <= end and not modelquota._state()[_RT_MODEL].get("until"), \
        "a minute cap says nothing of the hourly bucket"
    assert "0 ended limit" in modelquota.tally_line(p.name), "its restart after the minute is the same start, not a cut"


def test_model_quota_a_minute_429_marks_the_model_full_only_until_the_minute_resets(env, monkeypatch):
    """minute429-marks-short: a per-minute 429 holds the model to its window's reset (never past a minute), and
    leaves the hourly bucket (until, empty windows, streak) as it was."""
    from ttp import modelquota
    now = time.time()
    modelquota.mark("m-short", {"reset": now + 30, "window_s": 60}, now)
    assert modelquota.until("m-short", now) == now + 30 and modelquota.until("m-short", now + 31) == 0.0
    assert not {"until", "empty", "streak"} & {k for k, v in modelquota._state()["m-short"].items() if v}
    modelquota.mark("m-far", {"reset": now + 3000, "window_s": 60}, now)   # a reset far off is read as a minute at most
    assert modelquota.until("m-far", now) == now + modelquota.MINUTE_S
    modelquota.mark("m-past", {"reset": now - 2, "window_s": 60}, now)   # a minute that has already reset holds nothing
    assert modelquota.until("m-past", now) == 0.0


def test_model_quota_a_minute_429_sends_the_light_task_to_the_alternate_at_once(env, monkeypatch):
    """minute429-next-start-alternate: a light run ended on a per-minute 429 is requeued with no wait, and its
    next start takes the alternate with room, not GLM again."""
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    tid = p.db.add_task("paced", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 40
    run, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "quota_until": end, "quota": {"limit": 25, "used": 25, "reset": end, "window_s": 60}}})
    assert run["status"] == "limit" and task["status"] == "queued" and not task["not_before"]
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="next start")
    assert prov == "chat" and note[route.KEY]["model"] == "alt-a", note
    assert note[route.KEY][modelquota.KEY]["from"] == _RT_MODEL


def test_model_quota_a_minute_429_with_no_alternate_room_waits_the_minute_model_free(env, monkeypatch):
    """minute429-no-room-waits-minute: with no alternate room the task is held to the reset, and the start's
    hold ends at that reset, not at an hour or a Sonnet start."""
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    modelquota.mark("alt-a")
    modelquota.mark("alt-b")
    tid = p.db.add_task("paced", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 40
    _, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "quota_until": end, "quota": {"limit": 25, "used": 25, "reset": end, "window_s": 60}}})
    assert task["not_before"] >= end + 3
    got = modelquota.route(p.db, d.cfg, p.state, _RT_MODEL, {"kind": "work", "tier": "light"}, None, time.time(),
                           lambda t: str(t), p.name, "light", True)
    assert got and "to" not in got and got["minute"] and abs(got["until"] - end) < 1


def test_model_quota_a_minute_hold_with_no_alternate_room_keeps_the_start_on_glm_not_core(env, monkeypatch):
    """A minute cap alone sends no start to core (Sonnet): with no alternate room it stays on GLM,
    whose bridge rides the minute out."""
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    modelquota.mark("alt-a")
    modelquota.mark("alt-b")
    modelquota.mark(_RT_MODEL, {"reset": time.time() + 40, "window_s": 60})
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="no room")
    assert prov == "chat" and note[route.KEY]["model"] == _RT_MODEL and note[route.KEY]["fallback"] == "none", note


def test_model_quota_a_minute_hold_on_a_run_that_does_not_fit_still_takes_the_quota_fallback(env, monkeypatch):
    from ttp import modelquota, route
    real = time.time
    shift = 1800 - real() % 3600   # a clock in mid-hour, still running: the hour's end is never within the minute under test
    monkeypatch.setattr(time, "time", lambda: real() + shift)
    p, d = _mq_setup(env, monkeypatch)
    modelquota.mark("alt-a")
    modelquota.mark("alt-b")
    _mq_reading(_RT_MODEL, 0)
    modelquota.mark(_RT_MODEL, {"reset": time.time() + 40, "window_s": 60})
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="too big now")
    assert prov != "chat" and note[route.KEY]["fallback"] == "quota", note
    assert note[route.KEY][modelquota.KEY]["until"] > time.time() + 60 and "minute" not in note[route.KEY][modelquota.KEY]


def test_model_quota_an_hourly_429_still_marks_the_bucket_to_the_hours_reset(env, monkeypatch):
    """hourly-mark-unchanged: a 429 naming the hour's window marks the bucket as before (until, streak)."""
    from ttp import modelquota
    now = time.time()
    modelquota.mark("m-hour", {"reset": now + 1800, "window_s": 3600}, now, cut=True)
    m = modelquota._state()["m-hour"]
    assert modelquota.until("m-hour", now) >= now + 1800 and m["until"] >= now + 1800 and m["streak"] >= 1
    assert not m.get("minute_until")


def test_model_quota_a_retry_or_requeue_goes_through_admission_and_an_urgent_task_falls_back_at_once(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    _mq_runs(p, _RT_MODEL, 4, 1_000_000)
    _mq_reading(_RT_MODEL, 400_000)
    # A task requeued after a limit end is dispatched again: it meets the same check.
    tid = p.db.add_task("again", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid, {"stopped": "quota", "bridge": {"last_fault": "rate_limit", "quota_until": time.time() + 3000,
                                                             "quota": {"limit": 25, "used": 25, "window_s": 60}}})
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="requeued")
    assert modelquota.KEY in note[route.KEY], "the requeued task did not start on the bucket unchecked"
    # An urgent task is not kept waiting for GLM: it is routed at once (the core provider, or an alternate).
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="urgent one", priority=1, spec="urgent: now")
    assert note[route.KEY].get("fallback") in ("quota", "escalated") and "waited_s" not in note[route.KEY]


def test_model_quota_status_counts_a_projects_glm_runs_started_ok_cut_and_held(env, monkeypatch):
    from ttp import modelquota
    _mq_home(env, monkeypatch)
    now = 1.8e9
    for what in ("started", "started", "started", "ok", "limit", "held"):
        modelquota.tally("proj-a", what, now)
    modelquota.tally("proj-b", "limit", now)
    assert modelquota.tally_line("proj-a", now) == "GLM runs today: 3 started, 1 ok, 1 ended limit, 1 held by admission"
    assert modelquota.tally_line("proj-b", now).startswith("GLM runs today: 0 started")
    assert modelquota.tally_line("proj-a", now + 86400 + 10) == "", "a new UTC day starts over"
    assert modelquota.tally_line("nobody", now) == ""


def test_model_quota_an_ok_run_that_met_a_minute_cap_still_counts_as_ok_and_a_start(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    tid = p.db.add_task("done", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 40
    modelquota.tally(p.name, "started")
    run, task = _route_finish(p, d, tid, {"rc": 0, "bridge": {
        "quota_until": end, "quota": {"limit": 25, "used": 25, "reset": end, "window_s": 60}}},
        result={"status": "done", "summary": "finished before the minute ended"})
    assert run["status"] == "ok", "it handed off: the work is done"
    assert "1 started, 1 ok" in modelquota.tally_line(p.name), modelquota.tally_line(p.name)


def test_model_quota_status_counts_held_by_admission_only_for_a_fit_check_not_an_empty_bucket(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    now = time.time()
    task = {"id": 1, "kind": "work", "tier": "light"}
    modelquota.mark(_RT_MODEL, now=now)
    assert d._quota_alt(task, _RT_MODEL, "worker", now, "light")
    assert "0 held by admission" in modelquota.tally_line(p.name) or not modelquota.tally_line(p.name)
    modelquota.glmquota._write(modelquota.glmquota._file(modelquota.FILE), {})   # the bucket is open again
    _mq_runs(p, _RT_MODEL, 4, 1_000_000)
    _mq_reading(_RT_MODEL, 400_000)
    assert d._quota_alt(task, _RT_MODEL, "worker", now, "light")
    assert d._quota_alt(task, _RT_MODEL, "worker", now, "light")
    assert "1 held by admission" in modelquota.tally_line(p.name), modelquota.tally_line(p.name)


def test_model_quota_an_unchanged_reading_is_not_rewritten_within_half_a_minute(env, monkeypatch):
    from ttp import modelquota
    _mq_home(env, monkeypatch)
    now = 1.8e9
    _mq_reading("m", 900, now)
    path = modelquota.glmquota._file(modelquota.FILE)
    before = path.stat().st_mtime_ns
    _mq_reading("m", 900, now + 10)
    assert path.stat().st_mtime_ns == before and modelquota._state()["m"]["read_at"] == now, "same reading, under 30 s"
    _mq_reading("m", 800, now + 11)
    assert modelquota._state()["m"]["remaining"] == 800 and modelquota._state()["m"]["read_at"] == now + 11
    _mq_reading("m", 800, now + 11 + modelquota.READ_KEEP_S + 1)
    assert modelquota._state()["m"]["read_at"] == now + 11 + modelquota.READ_KEEP_S + 1, "an old one is refreshed"


def _mq_start(p, d, tid, provider, monkeypatch):
    """start_run of task `tid` on `provider`, its process launch refused; returns what that raised."""
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("no launch")))
    with pytest.raises(OSError):
        d.start_run("worker", "go", provider, "light", str(p.root), task=p.db.task(tid), note={})


def test_model_quota_a_hold_is_counted_again_after_the_task_started_on_another_model(env, monkeypatch):
    from ttp import modelquota
    p, d = _mq_setup(env, monkeypatch)
    tid = p.db.add_task("held", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    task = {"id": tid, "kind": "work", "tier": "light"}
    _mq_runs(p, _RT_MODEL, 4, 1_000_000)
    _mq_reading(_RT_MODEL, 400_000)
    assert d._quota_alt(task, _RT_MODEL, "worker", time.time(), "light")
    _mq_start(p, d, tid, d.cfg.get("core_provider", "claude"), monkeypatch)   # it ran on another model
    assert d._quota_alt(task, _RT_MODEL, "worker", time.time(), "light")
    assert "2 held by admission" in modelquota.tally_line(p.name), modelquota.tally_line(p.name)


def test_model_quota_a_glm_start_whose_launch_fails_is_not_counted_as_started(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_setup(env, monkeypatch)
    tid = p.db.add_task("no launch", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    _mq_start(p, d, tid, route.TO, monkeypatch)
    assert "0 started" in modelquota.tally_line(p.name), modelquota.tally_line(p.name)


def test_model_quota_status_shows_the_429s_own_reset_while_the_hold_runs_past_it(env, monkeypatch):
    import datetime
    from ttp import glmquota, glmshare, modelquota
    _mq_home(env, monkeypatch)
    h = 1_800_000_000 // 3600 * 3600
    iso = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()   # noqa: E731
    got = glmquota.parse(_mq_429("llm_tokens", "hourly", iso(h + 650), 100, 100))
    modelquota.mark("w-model", got, now=h + 600, cut=True)   # the reset is 50 s away; the cut hold is longer
    hold = modelquota.until("w-model", now=h + 601)
    assert hold > h + 650, "the hold keeps the cut backoff"
    assert modelquota.empty_why(h, h + 900)["w-model"] == ("llm_tokens", 3600, h + 600, hold, h + 650)
    assert modelquota.empty_now_lines(h + 620, lambda t: f"T{int(t - h)}") == [
        "quota bucket of w-model empty: hourly token limit reached T600, resets T650"]
    assert modelquota.empty_now_lines(h + 700, lambda t: f"T{int(t - h)}") == [
        "quota bucket of w-model empty: hourly token limit reached T600, resets T650"], "still shown while held"
    clock = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%m-%d %H:%M")   # noqa: E731
    line = glmshare.empty_lines(modelquota.empty_minutes(h, h + 900), modelquota.empty_why(h, h + 900))
    assert line[0].endswith(f"reached {clock(h + 600)} UTC, resets {clock(h + 650)} UTC"), line


def test_a_cut_run_names_the_limit_the_429_named_in_its_limit_note(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    _mq_home(env, monkeypatch)
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    seen = {}
    for resource, window_s, name in (("llm_requests", 3600, "hourly request limit"),
                                     ("llm_tokens", 3600, "hourly token limit"), (None, None, "token quota")):
        tid = p.db.add_task(f"cut {name}", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
        end = time.time() + 2400
        hit = {"used": 5, "limit": 5, **({"resource": resource, "window_s": window_s} if resource else {})}
        run, _ = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
            "last_fault": "rate_limit", "faults": {"rate_limit": 3}, "quota_until": end, "quota": hit,
            "upstream": {"status": 429, "code": "quota_exceeded"}}})
        seen[name] = route.of(run["note"])["cause"]
    for name, cause in seen.items():
        assert cause.startswith(f"{name} used up until "), seen


def _mq_split(env, monkeypatch, split=("alt-a", "alt-b"), listed=("alt-a", "alt-b"), on=True):
    """_mq_setup with the `listed` alternates, those in `split` marked to share eligible runs."""
    return _mq_setup(env, monkeypatch, alternates=tuple({"model": m, "split": True} if m in split else m for m in listed),
                     served=listed, on=on)


def _mq_used(model, limit, used, now=None):
    """The minute-429 record glmquota.pace keeps for `model`: its learned limit and the calls this minute."""
    from ttp import glmquota
    now = time.time() if now is None else now
    st = glmquota._read(glmquota._file(glmquota.PACE_KEY))
    st[model] = {"limit": limit, "at": now, "min": {str(int(now - now % 60)): used}}
    glmquota._write(glmquota._file(glmquota.PACE_KEY), st)


def _mq_served_by(p, d, monkeypatch, title="split", **task):
    from ttp import route
    prov, _, note = _route_dispatch(p, d, monkeypatch, title=title, **task)
    return (note[route.KEY]["model"] if prov == "chat" else prov), note


def test_model_quota_split_picks_the_model_with_the_most_free_room_of_its_known_limits(env, monkeypatch):
    """split-pick: both models roomy, the run goes to whichever has the larger free share of its own minute limit."""
    from ttp import modelquota, route
    p, d = _mq_split(env, monkeypatch)
    for glm_used, a_used, b_used, want in ((8, 5, 2, "alt-b"), (8, 5, 9, "alt-a"), (1, 5, 2, _RT_MODEL), (5, 5, 5, _RT_MODEL)):
        _mq_used(_RT_MODEL, 10, glm_used)
        _mq_used("alt-a", 10, a_used)
        _mq_used("alt-b", 10, b_used)
        got, note = _mq_served_by(p, d, monkeypatch, title=f"pick {glm_used} {a_used} {b_used}")
        assert got == want, (glm_used, a_used, b_used, got)
        q = note[route.KEY].get(modelquota.KEY)
        assert bool(q) == (want != _RT_MODEL), q
        if q:
            assert (q["from"], q["to"], q["until"]) == (_RT_MODEL, want, 0.0) and q["why"].endswith("has more free room"), q
    # A limit no 429 has taught yet counts as all free, so it takes the run while the primary's minute is partly used.
    modelquota.glmquota._file(modelquota.glmquota.PACE_KEY).unlink()
    _mq_used(_RT_MODEL, 10, 1)
    assert _mq_served_by(p, d, monkeypatch, title="unlearned")[0] == "alt-a", "the first listed of two unlearned alternates"
    modelquota.mark("alt-a")
    assert _mq_served_by(p, d, monkeypatch, title="unlearned, one empty")[0] == "alt-b"


def test_model_quota_split_off_keeps_todays_routing(env, monkeypatch):
    """split-off: an alternate not marked split takes no run while the primary has room; one marked does."""
    from ttp import modelquota, route
    p, d = _mq_split(env, monkeypatch, split=())
    _mq_used(_RT_MODEL, 10, 9)
    got, note = _mq_served_by(p, d, monkeypatch, title="unmarked")
    assert got == _RT_MODEL and modelquota.KEY not in note[route.KEY] and modelquota.split_models() == set(), note
    p, d = _mq_split(env, monkeypatch, split=("alt-a",))   # only the marked one shares
    assert modelquota.split_models() == {"alt-a"}
    _mq_used("alt-b", 10, 0)
    assert _mq_served_by(p, d, monkeypatch, title="marked only")[0] == "alt-a"
    modelquota.mark(_RT_MODEL)   # an empty primary still takes the first alternate with room, split or not
    assert _mq_served_by(p, d, monkeypatch, title="empty primary")[0] == "alt-a"


def test_model_quota_split_with_the_release_flag_off_keeps_todays_routing(env, monkeypatch):
    from ttp import modelquota, route
    p, d = _mq_split(env, monkeypatch, on=False)
    _mq_used(_RT_MODEL, 10, 9)
    got, note = _mq_served_by(p, d, monkeypatch, title="flag off")
    assert got == _RT_MODEL and modelquota.KEY not in note[route.KEY], note


def test_model_quota_split_never_gives_an_ineligible_class_or_a_device_run_an_alternate(env, monkeypatch):
    """split-ineligible: the classes that never take an alternate stay on the primary however full its minute is."""
    from ttp import modelquota
    p, d = _mq_split(env, monkeypatch)
    _mq_used(_RT_MODEL, 10, 9)
    assert _mq_served_by(p, d, monkeypatch, title="eligible")[0] == "alt-a", "the same state sends an eligible run over"
    for n, task in enumerate(({"kind": "review"}, {"kind": "plan"}, {"kind": "question"}, {"reply_chat": "c1"},
                              {"spec": "Goal: x\nconclusion: the verdict"}, {"needs_device": True})):
        got, _ = _mq_served_by(p, d, monkeypatch, title=f"ineligible {n}", **task)
        assert got != "alt-a" and got != "alt-b", (task, got)
    now = time.time()
    assert modelquota.split_route(p.db, d.cfg, p.state, _RT_MODEL, {"kind": "work"}, "coordinator", now) is None
    assert modelquota.split_route(p.db, d.cfg, p.state, _RT_MODEL, {"kind": "work"}, "worker", now)["to"] == "alt-a"
    # The daemon hook itself: a device run, and each ineligible kind, gets nothing; an ordinary run gets the alternate.
    assert d._quota_alt({"kind": "work", "labels": ["needs_device"]}, _RT_MODEL, "worker", now, "standard") is None, "device run"
    assert (d._quota_alt({"kind": "work"}, _RT_MODEL, "worker", now, "standard") or {}).get("to") == "alt-a"
    for task, cls in (({"kind": "work"}, "coordinator"), ({"kind": "plan"}, "worker"), ({"kind": "question"}, "worker"),
                      ({"kind": "review"}, "worker"), ({"kind": "work", "spec": "conclusion: x"}, "worker"),
                      ({"kind": "work", "reply_chat": "c1"}, "worker")):
        assert d._quota_alt(task, _RT_MODEL, cls, now, "standard") is None, (task, cls)


def test_model_quota_split_free_room_counts_a_fresh_hour_reading_and_ignores_a_stale_or_mismatched_one(env, monkeypatch):
    """split-hour: an alternate's tokens left this hour cap its free room; an old reading or other units do not."""
    from ttp import glmquota, modelquota
    p, d = _mq_split(env, monkeypatch, split=("alt-a",), listed=("alt-a",))
    now = time.time()
    _mq_used(_RT_MODEL, 10, 5)   # GLM: half its minute free
    def reading(**m):
        st = glmquota._read(glmquota._file(modelquota.FILE))
        st["alt-a"] = m
        glmquota._write(glmquota._file(modelquota.FILE), st)
        return modelquota.free_room("alt-a", now, modelquota._state(), d.cfg)
    assert reading(remaining=100, limit=1000, read_at=now) == 0.1
    assert d._quota_alt({"kind": "work"}, _RT_MODEL, "worker", now, "standard") is None, "an hour nearly used stays on GLM"
    assert reading(remaining=100, limit=1000, read_at=now - 7200) == 1.0, "a reading from an earlier hour says nothing"
    assert (d._quota_alt({"kind": "work"}, _RT_MODEL, "worker", now, "standard") or {}).get("to") == "alt-a"
    assert reading(remaining=5000, limit=1000, read_at=now) == 1.0, "left above the size is another unit: ignored"
    assert reading(remaining=500, limit=1000, read_at=now) == 0.5


def test_model_quota_split_skips_an_alternate_that_is_rolled_back_not_served_or_for_other_tiers(env, monkeypatch):
    """split-guards: the split uses rooms(), so a rolled-back, unserved, down or tier-limited alternate is never picked."""
    from ttp import modelquota, route
    p, d = _mq_split(env, monkeypatch, listed=("alt-a", "alt-b"))
    _mq_used(_RT_MODEL, 10, 9)
    route.write_served(p.state, "chat", True, "HTTP 200", [_RT_MODEL, "alt-b"], time.time())
    assert _mq_served_by(p, d, monkeypatch, title="a not served")[0] == "alt-b"
    monkeypatch.setattr(modelquota, "rolled_back_models", lambda project: {"alt-b"})
    assert _mq_served_by(p, d, monkeypatch, title="b rolled back")[0] == _RT_MODEL, "none left with room: stay"


def test_model_quota_split_marker_must_be_a_boolean(env, monkeypatch):
    from ttp import modelquota
    home = _mq_home(env, monkeypatch)
    _mq_alternates(home, [{"model": "a", "split": True}, {"model": "b", "split": False}, {"model": "c", "split": "yes"},
                          {"model": "d", "split": True, "tiers": ["light"]}])
    assert modelquota.split_models() == {"a", "d"}
    assert modelquota.alternates("light") == [(1, "a"), (2, "b"), (3, "d")], "an entry with a bad split is ignored"
    got = modelquota.problems()
    assert len(got) == 1 and f"{modelquota.ALT_KEY}[2]" in got[0] and "split" in got[0], got
    assert modelquota.check_setting(modelquota.ALT_KEY, [{"model": "x", "split": 1}]), "the account-setting command refuses it"
    assert modelquota.check_setting(modelquota.ALT_KEY, [{"model": "x", "split": True}]) == ""


def test_model_quota_a_spec_talking_about_device_runs_is_no_device_work_but_an_ordered_step_is(env, monkeypatch):
    """A spec that describes how device runs are routed takes an alternate; one that orders a device step does not."""
    p, d = _mq_split(env, monkeypatch)
    _mq_used(_RT_MODEL, 10, 9)   # the primary's minute is nearly spent: an eligible run shares to a roomier alternate
    now = time.time()
    talk = {"kind": "code", "spec": "Goal: fix routing.\nRecorded rule: device runs never take an alternate.\n"
                                    "Acceptance: a test shows a device run refused and a device test skipped."}
    assert (d._quota_alt(talk, _RT_MODEL, "worker", now, "standard") or {}).get("to") == "alt-a"
    for prose in ("Paced runs and device runs differ.", "quota runs or device runs never take an alternate.", "It runs as device runs do."):
        assert (d._quota_alt({"kind": "code", "spec": f"Goal: x.\n{prose}"}, _RT_MODEL, "worker", now, "standard") or {}).get("to") == "alt-a", prose
    for step in ("rerun the device tests on the board", "Run the full device tests", "run both device tests", "run the N300 device tests"):
        assert d._quota_alt({"kind": "code", "spec": f"Goal: x.\nThen {step}."}, _RT_MODEL, "worker", now, "standard") is None, step
    for step in ("run the device tests on the box", "Start a device job", "tt-smi -r 0", "power cycle it",
                 "reset the device", "soak overnight", "launch every device run"):
        task = {"kind": "code", "spec": f"Goal: x.\nThen {step}."}
        assert d._quota_alt(task, _RT_MODEL, "worker", now, "standard") is None, step


def test_model_quota_ssh_broker_and_ledger_steps_are_device_work_for_the_shared_exempt_check(env, monkeypatch):
    """deviceplan.device (the exempt check every ranked swap and alternate reads) covers the words keeps_core keeps on core."""
    from ttp import deviceplan, glmwork
    p, d = _mq_split(env, monkeypatch)
    _mq_used(_RT_MODEL, 10, 9)
    now = time.time()
    for step in ("run `ssh bhost1 uptime` there", "submit a broker job for it", "run it through the broker",
                 "`ttp machines change add bhost1 \"x\" --undo none`"):
        task = {"kind": "code", "spec": f"Goal: x.\nThen {step}."}
        assert deviceplan.device(task, d.cfg) and glmwork._device(task, d.cfg) and d._rank_exempt(task), step
        assert d._quota_alt(task, _RT_MODEL, "worker", now, "standard") is None, step
    for talk in ("never run ssh bhost1 by hand", "a read such as `ttp machines list` is fine", "the broker's code is in broker.py"):
        task = {"kind": "code", "spec": f"Goal: x.\n{talk}."}
        assert not deviceplan.device(task, d.cfg) and not d._rank_exempt(task), talk
        assert (d._quota_alt(task, _RT_MODEL, "worker", now, "standard") or {}).get("to") == "alt-a", talk
