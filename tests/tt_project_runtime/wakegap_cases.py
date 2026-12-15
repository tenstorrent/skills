# Wake gap and wake triage tests of tests/test_tt_project_runtime.py (eventhold.gap_until: event-only
# batches that may wait share one coordinator turn per coordinator.wake_gap_s, a free slot included;
# waketriage.py: the watcher model folds a routine batch into the next wake), which runs this file in its
# own namespace (see _include_cases there): helpers, fixtures and imports come from that file.
from __future__ import annotations

_WG_CHAT = {"endpoint": "placeholder", "base_url": "https://chat.example.invalid/v1",
            "tiers": {"light": {"model": "example-org/small-model", "route": True}}}


def _wg_setup(env, monkeypatch, busy=0, chat=False, haiku=False, batch=0):
    """A turn that just ended, batch_s off (`batch` None: the default), a free worker slot by default;
    `chat` turns the watcher on, `haiku` sets the Haiku fallback (coordinator.wake_triage_fallback, on by
    default) explicitly."""
    from ttp import configwho
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=busy)
    if batch is not None:
        p.set_config("coordinator.batch_s", batch)
    if chat:
        p.set_config("providers.chat", _WG_CHAT, by=configwho.by("user", via="cli"))
    if haiku:
        p.set_config("coordinator.wake_triage_fallback", True, by=configwho.by("user", via="cli"))
    d.cfg = p.config()
    p.db.x("INSERT INTO runs(role, started, ended, status) VALUES('coordinator', ?, ?, 'ok')",
           (clock[0] - 60, clock[0]))
    p.db.set_kv("last_coordinator_turn", clock[0] - 60)
    notes = []
    monkeypatch.setattr(d, "start_run", lambda *a, **k: (starts.append(clock[0]),
                                                          notes.append((k.get("note") or {}).get("events"))))
    return p, d, clock, starts, notes


def test_wakegap_routine_events_in_the_gap_share_one_wake_even_with_a_free_slot(env, monkeypatch):
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch, busy=0)
    ended = clock[0]
    assert float(p.config()["coordinator"]["wake_gap_s"]) == 900
    for kind in ("task_done", "task_failed", "blocker_sweep", "urgent_check_wait"):
        clock[0] += 180   # events at +180, +390, +600 and +810 s, each checked for 30 s
        _event(p, clock, kind)
        assert not _turn_within(d, clock, starts, 30, step=10), f"{kind} woke the coordinator inside the wake gap"
    assert _turn_within(d, clock, starts, 120), "the wake gap ran past wake_gap_s"
    assert len(starts) == 1 and starts[0] >= ended + 900


def test_wakegap_user_messages_and_urgent_events_wake_at_once(env, monkeypatch):
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    clock[0] += 10
    _event(p, clock, "task_done")
    p.db.x("INSERT INTO messages(ts,direction,chat,text,handled) VALUES(?,?,?,?,0)", (clock[0], "in", "web", "hi"))
    assert _turn_within(d, clock, starts, 60), "a user message waited on the wake gap"
    for kind, sev in (("task_done", "high"), ("obligation_overdue", "normal"), ("ask_timeout", "normal"),
                      ("machine_condition", "normal"), ("promise_overdue", "normal"), ("queue_wait", "normal"),
                      ("charter_retry", "normal"), ("outside_writes", "normal")):
        p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
        clock[0] += 10
        _event(p, clock, "task_done")
        _event(p, clock, kind, sev)
        assert _turn_within(d, clock, starts, 60), f"{kind}/{sev} waited on the wake gap"


def test_wakegap_defaults_hold_a_plain_task_end_up_to_900s_but_not_a_user_message_or_urgent_end(env, monkeypatch):
    def setup():
        p, d, clock, starts, _ = _wg_setup(env, monkeypatch, batch=None)   # every default, batch_s included
        c = p.config()["coordinator"]
        assert [float(c[k]) for k in ("batch_s", "event_hold_s", "wake_gap_s")] == [900, 900, 900]
        return p, d, clock, starts

    def end(p, clock, spec, **kw):   # a task end with a blocked dependent, so no plain-done hold applies
        tid = p.db.add_task("t", spec, status="done", **kw)
        p.db.add_task("next", "s", status="blocked", depends_on=[tid])
        p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
               (clock[0], f"task:{tid}", "task_done", "normal", "done", "queued", tid))

    p, d, clock, starts = setup()   # routine priority 1 alone is not urgent: it waits for the gap
    ended = clock[0]
    clock[0] += 10
    end(p, clock, "s", priority=1)
    assert not _turn_within(d, clock, starts, 800, step=20), "a plain task end woke inside the 900 s gap"
    assert _turn_within(d, clock, starts, 200, step=10), "a plain task end waited past 900 s"
    assert ended + 900 <= starts[0] <= ended + 960
    p, d, clock, starts = setup()
    clock[0] += 10
    end(p, clock, "urgent: the user is waiting on this\ns", priority=1)
    assert _turn_within(d, clock, starts, 60), "an urgent task's end waited on the wake holds"
    p, d, clock, starts = setup()
    clock[0] += 10
    p.db.x("INSERT INTO messages(ts,direction,chat,text,handled) VALUES(?,?,?,?,0)", (clock[0], "in", "web", "hi"))
    assert _turn_within(d, clock, starts, 60), "a user message waited on the wake holds"


def test_wakegap_off_wakes_a_free_slot_at_once(env, monkeypatch):
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    p.set_config("coordinator.wake_gap_s", 0)
    d.cfg = p.config()
    clock[0] += 10
    _event(p, clock, "task_done")
    assert _turn_within(d, clock, starts, 60)


def test_waketriage_skip_folds_the_batch_into_the_next_wake(env, monkeypatch):
    from ttp import babysit
    p, d, clock, starts, notes = _wg_setup(env, monkeypatch, chat=True)
    asked = []
    monkeypatch.setattr(babysit, "_post", lambda s, messages, timeout: (asked.append(messages), {
        "choices": [{"message": {"content": "skip"}}], "usage": {"prompt_tokens": 40, "completion_tokens": 1}})[1])
    clock[0] += 1000   # past the wake gap
    _event(p, clock, "observation")
    eid = p.db.one("SELECT MAX(id) n FROM events")["n"]
    assert not _turn_within(d, clock, starts, 300), "a watcher skip still woke the coordinator"
    assert len(asked) == 1, "the same folded batch was asked again"
    assert "observation happened" in asked[0][1]["content"]
    assert p.db.one("SELECT COUNT(*) n FROM ledger WHERE source='babysit:coordinator_wake'")["n"] == 1
    assert p.db.one("SELECT status FROM events WHERE id=?", (eid,))["status"] == "queued"   # kept on disk
    p.db.x("INSERT INTO messages(ts,direction,chat,text,handled) VALUES(?,?,?,?,0)", (clock[0], "in", "web", "hi"))
    assert _turn_within(d, clock, starts, 60)
    assert eid in notes[-1], "the folded event was missing from the next wake's digest"
    # Left folded, the batch is asked again each wake_triage_max_s, and wakes regardless once its oldest
    # event is wake_triage_hold_max_s old.
    p, d, clock, starts, notes = _wg_setup(env, monkeypatch, chat=True)
    p.set_config("coordinator.wake_triage_hold_max_s", 5000)
    d.cfg = p.config()
    asked.clear()
    clock[0] += 1000
    _event(p, clock, "observation")
    assert not _turn_within(d, clock, starts, 1900, step=20), "a batch the watcher skipped woke at max_s"
    assert len(asked) == 2, "the folded batch was not asked again after max_s"
    assert _turn_within(d, clock, starts, 3300, step=20), "a folded batch never woke the coordinator"
    assert len(asked) == 3


def test_waketriage_a_watcher_error_wakes_and_logs_the_model(env, monkeypatch, capsys):
    from ttp import babysit, daemon
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch, chat=True)
    lines = []
    monkeypatch.setattr(daemon, "log", lambda proj, text, *a, **k: lines.append(text))

    def down(s, messages, timeout):
        raise babysit.Unavailable("HTTP 503")
    monkeypatch.setattr(babysit, "_post", down)
    clock[0] += 1000
    _event(p, clock, "observation")
    assert _turn_within(d, clock, starts, 60), "a watcher error held the wake"
    assert any("triage failed" in t and "example-org/small-model" in t and "HTTP 503" in t for t in lines), lines


def _wg_haiku(monkeypatch, answer="wake: no"):
    """No chat provider; Haiku on, answering `answer` at once (no background thread); its calls listed."""
    from ttp import cheapdecide
    monkeypatch.delenv(cheapdecide.OFF_ENV, raising=False)
    real_settings = cheapdecide.settings   # the test project's core provider is fake; Claude's otherwise
    monkeypatch.setattr(cheapdecide, "settings", lambda cfg: real_settings(dict(cfg or {}, core_provider="claude")))
    monkeypatch.setattr(cheapdecide.Haiku, "binary", lambda self: "claude")
    real, calls = cheapdecide.Haiku, []
    monkeypatch.setattr(cheapdecide, "Haiku", lambda cfg, db=None, **k: real(
        cfg, db, run=lambda argv, text, timeout: (calls.append((argv, text)), {
            "result": answer, "usage": {"input_tokens": 300, "output_tokens": 2}})[1], background=False))
    return calls


def test_waketriage_without_a_chat_provider_haiku_holds_routine_events_until_max_s(env, monkeypatch):
    from ttp import waketriage
    calls = _wg_haiku(monkeypatch)
    p, d, clock, starts, notes = _wg_setup(env, monkeypatch, haiku=True)
    assert not (d.cfg.get("providers") or {}).get("chat") and waketriage.on(d.cfg)
    clock[0] += 1000   # past the wake gap
    _event(p, clock, "observation")
    _event(p, clock, "observation")
    assert not _turn_within(d, clock, starts, 600), "a Haiku skip still woke the coordinator"
    assert len(calls) == 1 and "--model" in calls[0][0] and "low" in calls[0][0]
    assert "observation happened" in calls[0][1]
    assert p.db.one("SELECT COUNT(*) n FROM ledger WHERE source='haiku:wake_decision'")["n"] == 1
    assert not _turn_within(d, clock, starts, 1300), "a batch Haiku skipped again woke at max_s"
    assert len(calls) == 2, "Haiku was not asked again after max_s"
    # A user message wakes at once, without asking.
    p, d, clock, starts, notes = _wg_setup(env, monkeypatch, haiku=True)
    clock[0] += 1000
    _event(p, clock, "observation")
    assert not _turn_within(d, clock, starts, 60)
    n = len(calls)
    p.db.x("INSERT INTO messages(ts,direction,chat,text,handled) VALUES(?,?,?,?,0)", (clock[0], "in", "web", "hi"))
    assert _turn_within(d, clock, starts, 30) and len(calls) == n
    # A high event or an ask_ kind is never held.
    for kind, sev in (("task_done", "high"), ("ask_timeout", "normal")):
        p, d, clock, starts, _ = _wg_setup(env, monkeypatch, haiku=True)
        clock[0] += 1000
        _event(p, clock, kind, sev)
        n = len(calls)
        assert _turn_within(d, clock, starts, 60) and len(calls) == n, (kind, sev)


def test_waketriage_haiku_wake_answer_wakes_and_the_fallback_switch_turns_it_off(env, monkeypatch):
    from ttp import configwho, waketriage
    calls = _wg_haiku(monkeypatch, answer="wake: yes")
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch, haiku=True)
    clock[0] += 1000
    _event(p, clock, "observation")
    assert _turn_within(d, clock, starts, 60) and len(calls) == 1
    p.set_config("coordinator.wake_triage_fallback", False, by=configwho.by("user", via="cli"))
    assert not waketriage.on(p.config())


def test_waketriage_haiku_fallback_is_on_by_default_and_its_off_switch_wakes_without_asking(env, monkeypatch):
    from ttp import configwho, project, waketriage
    calls = _wg_haiku(monkeypatch)
    assert project.DEFAULT_CONFIG["coordinator"]["wake_triage_fallback"] is True
    # On by default: with no config set, Haiku is asked and folds a routine event-only batch.
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    assert waketriage.fallback_on(d.cfg)
    clock[0] += 1000   # past the wake gap
    _event(p, clock, "observation")
    assert not _turn_within(d, clock, starts, 60) and len(calls) == 1
    # Off-switch: coordinator.wake_triage_fallback false wakes without asking Haiku.
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    p.set_config("coordinator.wake_triage_fallback", False, by=configwho.by("user", via="cli"))
    d.cfg = p.config()
    assert not waketriage.fallback_on(d.cfg)
    n = len(calls)
    clock[0] += 1000
    _event(p, clock, "task_done")
    assert _turn_within(d, clock, starts, 60) and len(calls) == n, "Haiku decided a wake after its off-switch"


@pytest.mark.parametrize("kind", ("upstream_note", "task_done", "task_failed", "task_changes_needed",
                                  "task_cancelled", "cancelled_but_done", "reply_due", "stall"))
def test_waketriage_never_folds_actionable_kinds(env, kind):
    from ttp import coordinator, project, waketriage
    assert set(coordinator.HANDOFF_KINDS) <= set(project.DEFAULT_CONFIG["coordinator"]["wake_triage_never_fold"])
    p = make(env)
    for event_kind in (kind, "observation"):
        p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(100,'watcher:routine',?,"
               "'normal','x','queued')", (event_kind,))
    evs = [dict(r) for r in p.db.q("SELECT * FROM events")]
    ids = sorted(e["id"] for e in evs)
    p.db.set_kv(waketriage.KEY, {"ids": ids, "verb": "skip", "at": 159})
    calls = []
    folded, _ = waketriage.fold(p.db, p.config(), evs, 160,
                                ask=lambda *a, **k: (calls.append(a), {"verb": "skip"})[1])
    assert not folded and not calls, "one actionable event wakes its whole batch before a cached or new skip"


def test_daemon_never_folds_an_actionable_event(env, monkeypatch):
    from ttp import babysit
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch, chat=True)
    asked = []
    monkeypatch.setattr(babysit, "_post", lambda *a: (asked.append(a), {
        "choices": [{"message": {"content": "skip"}}], "usage": {}})[1])
    clock[0] += 1000
    _event(p, clock, "upstream_note")
    clock[0] += 20   # past the new-event debounce
    d.maybe_coordinate()
    assert starts == [clock[0]], "the production wake path folded an upstream note"
    assert not asked, "an actionable event reached the watcher"


def test_waketriage_config_adds_exact_watcher_sources_to_the_defaults(env):
    from ttp import waketriage
    p = make(env)
    p.set_config("coordinator.wake_triage_never_fold", ["watcher:deploy"])
    calls = []
    ask = lambda *a, **k: (calls.append(a), {"verb": "skip"})[1]
    assert waketriage.fold(p.db, p.config(), [], 160, ask=ask) == (False, "")
    for source, kind, want in (("watcher:deploy", "observation", False),
                               ("watcher:other", "observation", True), ("task:1", "task_done", False)):
        p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(100,?,?,'normal','x','queued')",
               (source, kind))
        ev = dict(p.db.one("SELECT * FROM events ORDER BY id DESC LIMIT 1"))
        folded, _ = waketriage.fold(p.db, p.config(), [ev], 160, ask=ask)
        assert folded is want
    assert len(calls) == 1


@pytest.mark.parametrize("at,gap,want", ((1000, 900, False), (1900, 900, False), (1901, 900, True),
                                          (1000, 0, False), (1001, 0, True)))
def test_waketriage_never_folds_a_look_due_within_the_wake_gap(env, at, gap, want):
    from ttp import looks, waketriage
    p = make(env)
    p.set_config("coordinator.wake_gap_s", gap)
    p.set_config("coordinator.look_trim", False)
    looks.add(p.db, at, "check the scheduled work", now=1000)
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(1000,'watcher:routine',"
           "'observation','normal','x','queued')")
    ev = dict(p.db.one("SELECT * FROM events"))
    folded, _ = waketriage.fold(p.db, p.config(), [ev], 1000, ask=lambda *a, **k: {"verb": "skip"})
    assert folded is want

def test_waketriage_haiku_is_asked_yes_or_no_only_and_its_no_folds_the_batch(env, monkeypatch):
    """Haiku's question carries only ASK's yes/no form: the chat provider's skip/wake schema words in it let
    Haiku answer "skip", which ASK cannot read, so the coordinator woke anyway and the call was wasted."""
    from ttp import cheapdecide, waketriage
    ask = waketriage.ASK["wake"]["instructions"]
    assert "yes or no" in ask and not re.search(r"(?i)answer skip|wake coordinator", ask), ask
    assert "skip" in waketriage.QUESTION and "wake coordinator" in waketriage.QUESTION   # babysit's schema
    assert cheapdecide._read(waketriage.ASK, {"result": "skip"}) is None   # why the form must not offer it
    for answer, folded_want in (("no", True), ("wake: no", True), ("No.", True), ("yes", False)):
        with monkeypatch.context() as m:
            calls = _wg_haiku(m, answer=answer)
            p = make(env)
            p.db.x("DELETE FROM kv WHERE key=?", (waketriage.KEY,))
            p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) "
                   "VALUES(100,'watcher:routine','observation','normal','x','queued')")
            evs = [dict(r) for r in p.db.q("SELECT * FROM events")][-1:]
            folded, line = waketriage.fold(p.db, dict(p.config(), providers={}), evs, 160)
        assert len(calls) == 1 and not re.search(r"(?i)answer skip|wake coordinator", calls[0][1]), calls
        assert folded is folded_want and "triage failed" not in line, (answer, line)


def test_waketriage_haiku_pending_holds_the_batch_but_never_past_max_s(env):
    from ttp import waketriage
    p = make(env)
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(100,'watcher:routine','observation','normal','x','queued')")
    evs = [dict(r) for r in p.db.q("SELECT * FROM events")]

    class Pending:
        pending = True

        def decide(self, *a, **k):
            return None
    cfg = dict(p.config(), providers={})
    assert waketriage.fold(p.db, cfg, evs, 160, ask=waketriage._haiku_ask(Pending())) == (True, "")
    folded, line = waketriage.fold(p.db, cfg, evs, 100 + waketriage.MAX_S, ask=waketriage._haiku_ask(Pending()))
    assert not folded and "waited" in line
    Pending.pending = False   # no answer and none on its way: wake
    folded, line = waketriage.fold(p.db, cfg, evs, 160, ask=waketriage._haiku_ask(Pending()))
    assert not folded and "triage failed" in line


def _wg_fold_chat(env, cfg_extra=None):
    """A project with the chat watcher set (its endpoint has no key saved in the test home) and one
    queued routine event; returns (p, cfg, a function giving a new event-only batch)."""
    from ttp import configwho, waketriage
    p = make(env)
    p.set_config("providers.chat", _WG_CHAT, by=configwho.by("user", via="cli"))
    for k, v in (cfg_extra or {}).items():
        p.set_config(k, v, by=configwho.by("user", via="cli"))
    p.db.x("DELETE FROM kv WHERE key=?", (waketriage.KEY,))

    def batch():
        p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) "
               "VALUES(100,'watcher:routine','observation','normal','x','queued')")
        return [dict(r) for r in p.db.q("SELECT * FROM events")][-1:]
    return p, p.config(), batch


def test_waketriage_a_missing_chat_key_falls_back_to_haiku_and_stops_asking_the_chat_model(env, monkeypatch):
    """On a host whose chat model's endpoint has no key saved, every wake logged "coordinator wake triage
    failed, waking" and woke the coordinator: Haiku covered only a missing chat provider, not a missing key."""
    from ttp import babysit, waketriage
    calls = _wg_haiku(monkeypatch)
    real, posts = babysit._post, []
    monkeypatch.setattr(babysit, "_post", lambda s, m, t: (posts.append(s["model"]), real(s, m, t))[1])
    p, cfg, batch = _wg_fold_chat(env)
    folded, line = waketriage.fold(p.db, cfg, batch(), 160)
    assert folded and "triage failed" not in line and len(calls) == 1, line
    assert "no key saved" in line and len(posts) == 1   # the one call that found it: no network, no model
    assert "no key saved" in babysit.key_problem(cfg) and waketriage.fallback_on(cfg)
    folded, line = waketriage.fold(p.db, cfg, batch(), 170)   # known now: Haiku at once, no chat call
    assert folded and len(calls) == 2 and len(posts) == 1, (line, posts)
    # A saved key brings the chat model back on the next wake, with no restart.
    monkeypatch.setattr(babysit, "_fingerprint", lambda alias: "a-saved-key")
    monkeypatch.setattr(babysit, "_post", lambda s, m, t: (posts.append(s["model"]), {
        "choices": [{"message": {"content": "skip"}}]})[1])
    assert not babysit.key_problem(cfg) and not waketriage.fallback_on(cfg)
    folded, line = waketriage.fold(p.db, cfg, batch(), 180)
    assert folded and len(posts) == 2 and len(calls) == 2 and "example-org/small-model" in line, line


def test_waketriage_a_logged_out_chat_provider_falls_back_to_haiku_until_a_new_key(env, monkeypatch):
    from ttp import babysit, waketriage
    calls = _wg_haiku(monkeypatch, answer="wake: yes")
    posts, key = [], ["old-key"]
    monkeypatch.setattr(babysit, "_fingerprint", lambda alias: key[0])

    def refused(s, m, t):
        posts.append(s["model"])
        raise babysit.Unavailable("HTTP 401")
    monkeypatch.setattr(babysit, "_post", refused)
    p, cfg, batch = _wg_fold_chat(env)
    folded, line = waketriage.fold(p.db, cfg, batch(), 160)
    assert not folded and "triage failed" not in line and "HTTP 401" in line and len(calls) == 1, line
    assert "logged out" in babysit.key_problem(cfg) and len(posts) == 1   # no stand-in tried on a refused key
    waketriage.fold(p.db, cfg, batch(), 170)
    assert len(posts) == 1 and len(calls) == 2
    key[0] = "new-key"   # the user saved a new key: the chat model is asked again
    assert not babysit.key_problem(cfg)
    waketriage.fold(p.db, cfg, batch(), 180)
    assert len(posts) == 2


def test_waketriage_a_chat_model_error_still_wakes_without_haiku_and_is_settled_by_haiku_with_it(env, monkeypatch):
    from ttp import babysit, waketriage

    def down(s, m, t):
        raise babysit.Unavailable("HTTP 503")
    monkeypatch.setattr(babysit, "_post", down)
    monkeypatch.setattr(babysit, "_fingerprint", lambda alias: "a-saved-key")
    p, cfg, batch = _wg_fold_chat(env)
    folded, line = waketriage.fold(p.db, cfg, batch(), 160)   # no Haiku (a fake core provider): as before
    assert not folded and "triage failed" in line and "HTTP 503" in line, line
    assert not babysit.key_problem(cfg), "a model error marked the key bad"
    calls = _wg_haiku(monkeypatch)
    folded, line = waketriage.fold(p.db, cfg, batch(), 170)
    assert folded and len(calls) == 1 and "HTTP 503" in line and "triage failed" not in line, line
    # Off-switches: coordinator.wake_triage_fallback false wakes on the error, without Haiku.
    p, cfg, batch = _wg_fold_chat(env, {"coordinator.wake_triage_fallback": False})
    folded, line = waketriage.fold(p.db, cfg, batch(), 180)
    assert not folded and "triage failed" in line and len(calls) == 1, line
    p.set_config("coordinator.wake_triage", False)
    assert not waketriage.on(p.config())


def test_babysitter_with_a_known_missing_key_asks_no_chat_model_and_sets_no_cool_down(env, monkeypatch):
    """wake_gate and wake_tier logged a failed chat call per decision and cooled down; a key known
    missing is read model-free and goes straight to the fallback (Jev, with Haiku behind it)."""
    from ttp import babysit
    p, cfg, _ = _wg_fold_chat(env)
    real, posts, lines = babysit._post, [], []
    monkeypatch.setattr(babysit, "_post", lambda s, m, t: (posts.append(1), real(s, m, t))[1])
    b = babysit.Babysitter(cfg, log=lines.append)
    assert b.decision("state", "q?", purpose="wake_gate") is None and len(posts) == 1   # the call that learns it
    b.pause.until = 0.0
    assert b.decision("state", "q?", purpose="wake_tier") is None and len(posts) == 1
    assert b.pause.until == 0.0 and not b._chat_on()
    assert "no key saved" in lines[-1] and "wake_tier" in lines[-1], lines


def _wg_msg(p, clock, text, provenance="cli-peer", context=None):
    p.db.x("INSERT INTO messages(ts,direction,chat,text,handled,provenance,context) VALUES(?,?,?,?,0,?,?)",
           (clock[0], "in", "web", text, provenance, context))


def test_wakegap_a_burst_of_relayed_status_messages_is_one_wake(env, monkeypatch):
    """#7778 part A: relayed messages with no order or question share one turn within relay_window_s."""
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    assert float(p.config()["coordinator"]["relay_window_s"]) == 90
    first = clock[0]
    for text, ctx in (("status: the train is green, 3 changes landed", None), ("ok, thanks", None),
                      ("", "finding: the box is reachable again")):
        _wg_msg(p, clock, text, context=ctx)
        assert not _turn_within(d, clock, starts, 25), f"{text or ctx!r} woke a turn inside the relay window"
    assert _turn_within(d, clock, starts, 60), "the relay window ran past relay_window_s"
    assert len(starts) == 1 and first + 90 <= starts[0] < first + 100
    # Off (0): the same burst wakes at the debounce, one turn per spaced message as before.
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    p.set_config("coordinator.relay_window_s", 0)
    d.cfg = p.config()
    _wg_msg(p, clock, "status: the train is green")
    assert _turn_within(d, clock, starts, 25)


def test_wakegap_a_relayed_order_or_question_or_the_users_own_message_still_wakes_within_the_window(env, monkeypatch):
    from ttp import msgwake
    for text, prov, ctx in (("Please stop task 12 now", "cli-peer", None), ("is the train green?", "cli-legacy", None),
                            ("thanks. Deploy the release to the box", "cli-peer", None),
                            ("as said", "cli-peer", "the user asks: why did 7 fail?"),
                            ("status: all green", "slack", None), ("ok", "web", None)):
        p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
        _wg_msg(p, clock, "status: the train is green")   # a waiting status message comes first
        clock[0] += 10
        _wg_msg(p, clock, text, prov, ctx)
        assert _turn_within(d, clock, starts, 25), f"{text!r} via {prov} waited on the relay window"
    m = lambda text, ctx=None: {"provenance": "cli-peer", "text": text, "context": ctx}   # noqa: E731
    assert not any(msgwake.urgent(m(t)) for t in ("ok, thanks", "noted", "status: 3 landed, train green",
                                                  "landed the fix; all checks pass"))
    assert all(msgwake.urgent(m(t)) for t in ("you must keep it under $300", "run the smoke suite",
                                              "check #7 and then fix it", "Never push to main", "why?"))


def test_wakegap_a_slow_tick_step_never_forces_a_coordinator_turn(env, monkeypatch):
    """#7778: a slow tick step's reports (slow, degraded, incident) ride along and never age into a turn."""
    from ttp import alerts
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    for kind, status in (("tick_step_slow", "handled"), ("tick_step_degraded", "queued"),
                         ("tick_step_incident", "queued")):
        p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,data) VALUES(?,?,?,?,?,?,?)",
               (clock[0] - alerts.RIDE_ALONG_MAX_S - 600, "daemon", kind, "low", "slow", status,
                json.dumps({alerts.RIDE_ALONG: True})))
    assert not _turn_within(d, clock, starts, 120), "a slow tick step's report started a turn"
    # Another ride-along that old still starts its own turn, as before.
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,data) VALUES(?,?,?,?,?,?,?)",
           (clock[0] - alerts.RIDE_ALONG_MAX_S - 600, "daemon", "note", "low", "x", "queued",
            json.dumps({alerts.RIDE_ALONG: True})))
    assert _turn_within(d, clock, starts, 120)


def test_a_tick_step_incident_rides_along(env, monkeypatch):
    from ttp import alerts
    from ttp.daemon import Daemon
    d = Daemon(make(env).base)
    from ttp import daemon as dmod
    d._step_worst = (90.0, "item x", None)
    for i in range(dmod.STEP_INCIDENT_N):
        d._step_incident("probe", time.time() + i)
    (ev,) = d.p.db.q("SELECT severity, data FROM events WHERE kind='tick_step_incident'")
    assert alerts.rides_along(dict(ev)) and json.loads(ev["data"])["step"] == "probe"


def test_look_default_check_skips_an_unchanged_look_and_fires_a_changed_one(env):
    """A look with no check of its own snapshots the tasks it names (status, last note), the open asks and,
    when it names landing, the push tip; at its due time an unchanged state skips it (listed next turn)."""
    from ttp import coordinator as coord, looks
    p = make(env)
    tid = p.db.add_task("soak", "s")
    now = time.time()
    assert coord.apply(p, [{"type": "look", "at": "10m", "text": f"Look at #{tid}'s result"}]) == []
    assert looks.pending(p.db)[0]["state"]["tasks"][str(tid)][0] == "queued"
    assert looks.screen(p.db, p.root, looks.pending(p.db), now + 3600, p) == []
    assert p.db.kv(looks.DONE_KEY)[-1]["status"] == "unchanged" and not looks.pending(p.db)
    assert f"skipped, its tasks, asks and push tip unchanged: Look at #{tid}" in \
        looks.digest([], None, now, looks.unchanged_since(p.db, now - 1))
    # A changed status, a new note in its run, or a new open ask fires it.
    for change in ("status", "note", "ask"):
        assert coord.apply(p, [{"type": "look", "at": "10m", "text": f"Look at #{tid}'s result"}]) == []
        if change == "status":
            p.db.x("UPDATE tasks SET status='running' WHERE id=?", (tid,))
        elif change == "note":
            d = p.runs / "note-run"
            d.mkdir(parents=True, exist_ok=True)
            (d / "progress.md").write_text("old\n")
            p.db.x("INSERT INTO runs(task, role, started, status, dir) VALUES(?,?,?,?,?)",
                   (tid, "worker", now, "running", str(d)))
            assert coord.apply(p, [{"type": "look", "at": "10m", "text": f"Look at #{tid}'s result"}]) == []
            p.db.set_kv(looks.KEY, looks.pending(p.db)[-1:])
            (d / "progress.md").write_text("old\nnew step\n")
        else:
            p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,0)",
                   (now, "out", "web", "ask", "which?"))
        fired = looks.screen(p.db, p.root, looks.pending(p.db), now + 3600, p)
        assert len(fired) == 1, change
        looks.settle(p.db, [fired[0]["id"]], "woken")
    # Wording that makes an unchanged state the reason to act, or names state outside the records: no default.
    for text in (f"if #{tid} is still queued, cancel it", f"o3: check #{tid}", f"#{tid} deadline 15:00",
                 f"read #{tid}'s log on the host", f"#{tid}: tail state/runs/1/out", "check the soak"):
        assert looks.snapshot(p, text, None) is None, text


def test_look_explicit_precheck_still_decides_and_look_trim_turns_it_off(env):
    from ttp import coordinator as coord, looks
    p = make(env)
    tid = p.db.add_task("soak", "s")
    now = time.time()
    for rc, fires in ((1, True), (0, False)):
        assert coord.apply(p, [{"type": "look", "at": "10m", "text": f"#{tid}", "precheck": f"exit {rc}"}]) == []
        assert "state" not in looks.pending(p.db)[0]
        assert bool(looks.screen(p.db, p.root, looks.pending(p.db), now + 3600, p)) is fires
        looks.clear(p.db)
    assert p.config()["coordinator"]["look_trim"] is True
    p.set_config("coordinator.look_trim", False)
    assert looks.snapshot(p, f"#{tid}", None) is None
    looks.add(p.db, now, f"#{tid}", state=looks.fingerprint(p.db, f"#{tid}"))   # set while it was on
    assert len(looks.screen(p.db, p.root, looks.pending(p.db), now + 3600, p)) == 1, "off: the look fires"
    assert looks.ahead(p.db, p.config(), now, set()) == []


@pytest.mark.parametrize("kind", ("observation", "upstream_note"))
def test_waketriage_a_due_soon_look_joins_its_early_turn_with_look_trim_off(env, monkeypatch, kind):
    from ttp import babysit, looks
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch, chat=True)
    p.set_config("coordinator.look_trim", False)
    d.cfg = p.config()
    asked = []
    monkeypatch.setattr(babysit, "_post", lambda *a: (asked.append(a), {
        "choices": [{"message": {"content": "skip"}}], "usage": {}})[1])
    clock[0] += 1000
    looks.add(p.db, clock[0] + 600, "check the scheduled work")
    _event(p, clock, kind)
    assert _turn_within(d, clock, starts, 60), "an event folded despite the look inside the wake gap"
    woke = [x for x in p.db.kv(looks.DONE_KEY) or [] if x["status"] == "woken"]
    assert [x["text"] for x in woke] == ["check the scheduled work"] and not looks.pending(p.db)
    assert not asked, "the due-soon look wakes before the watcher"

def test_waketriage_a_due_soon_look_ends_the_current_wake_gap(env, monkeypatch):
    from ttp import babysit, looks
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch, chat=True)
    p.set_config("coordinator.look_trim", False)
    d.cfg = p.config()
    asked = []
    monkeypatch.setattr(babysit, "_post", lambda *a: (asked.append(a), {
        "choices": [{"message": {"content": "skip"}}], "usage": {}})[1])
    looks.add(p.db, clock[0] + 600, "check the scheduled work")
    clock[0] += 10
    _event(p, clock, "observation")
    assert _turn_within(d, clock, starts, 60), "the wake gap held an event while a look was due inside it"
    assert not looks.pending(p.db) and not asked


def test_waketriage_protection_covers_events_beyond_the_turn_batch(env, monkeypatch):
    from ttp import babysit
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch, chat=True)
    p.set_config("coordinator.max_events_per_turn", 1)
    d.cfg = p.config()
    asked = []
    monkeypatch.setattr(babysit, "_post", lambda *a: (asked.append(a), {
        "choices": [{"message": {"content": "skip"}}], "usage": {}})[1])
    clock[0] += 1000
    _event(p, clock, "observation")
    _event(p, clock, "upstream_note")
    assert _turn_within(d, clock, starts, 60), "an overflow upstream note was left folded with the visible batch"
    assert not asked

def test_looks_due_within_the_wake_gap_share_one_wake(env, monkeypatch):
    """Two looks 9 minutes apart start one turn, which reads both; with look_trim off each wakes."""
    from ttp import looks
    for on in (True, False):
        p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
        p.set_config("coordinator.look_trim", on)
        d.cfg = p.config()
        p.db.set_kv(looks.DONE_KEY, [])
        looks.add(p.db, clock[0] + 60, "check the soak")
        looks.add(p.db, clock[0] + 600, "check the second soak")
        assert _turn_within(d, clock, starts, 120), "the first look did not wake"
        woke = [x for x in p.db.kv(looks.DONE_KEY) or [] if x["status"] == "woken"]
        if on:
            assert len(woke) == 2 and not looks.pending(p.db)
            assert not _turn_within(d, clock, starts, 700), "a merged look woke again"
        else:
            assert len(woke) == 1 and len(looks.pending(p.db)) == 1
            assert _turn_within(d, clock, starts, 700), "with look_trim off the second look wakes"
