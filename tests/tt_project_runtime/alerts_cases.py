# Alerts tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects
# these tests under its name. Add new alerts tests here, not there.
from __future__ import annotations


def test_unreadable_config_starts_no_model_work_and_alerts_once(env, monkeypatch):
    """Neither project.json nor a last good copy: no coordinator turn or worker run starts on the
    defaults; one alert says so and clears once the file reads again."""
    from ttp import alerts
    from ttp.daemon import Daemon
    p = make(env)
    saved = p.config_path.read_text()
    p.config_path.write_text("{ broken")
    (p.state / "project.last-good.json").unlink(missing_ok=True)
    p.db.add_task("user work", "s", kind="work", tier="light", origin="user")
    p.db.post("in", "hello", chat="web")
    d = Daemon(p.base)
    assert d.cfg_status == "unavailable"
    started = []
    monkeypatch.setattr(d, "start_run", lambda *a, **k: started.append(a[0]) or 0)
    for _ in range(2):
        d._last_cfg = 0
        d.tick()
    assert started == [], "no turn or run routes on the defaults"
    eps = p.db.q("SELECT * FROM alerts WHERE key='config' AND cleared IS NULL")
    assert len(eps) == 1 and p.db.one("SELECT COUNT(*) n FROM messages WHERE ref='config'")["n"] == 1
    assert alerts.active(p.db, "config", eps[0]["raised"], time.time())
    with pytest.raises(RuntimeError):
        Daemon.start_run(d, "worker", "x", "fake", "light", str(p.root))
    p.config_path.write_text(saved)
    d._load_config()
    d.sweep_alerts()
    assert d.cfg_status == "ok"
    assert p.db.one("SELECT cleared FROM alerts WHERE key='config'")["cleared"]
    assert p.db.one("SELECT id FROM messages WHERE ref='config' AND kind='resolved'")



def test_a_machine_wide_alert_is_broadcast_by_one_project_and_shown_quietly_by_the_others(env, monkeypatch):
    p = make(env)
    from ttp import alerts, notifier
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: True)   # no daemon runs in the test
    from ttp.cli import bootstrap
    from ttp.daemon import Daemon
    from ttp.web import attention
    repo2 = env["tmp"] / "repo2"
    subprocess.run(["git", "clone", "-q", str(env["repo"]), str(repo2)], check=True)
    q = bootstrap(repo2, "second", "Another project.", "fake")
    for x in (p, q):
        x.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('c1',?,?,?,0)",
               (time.time(), "t", time.time()))
    Daemon(p.base).alert("auth:fake", "fake is logged out", "high")
    Daemon(q.base).alert("auth:fake", "fake is logged out", "high")
    assert [m["text"] for m in p.db.unread_for_chat("c1", 0)] == ["fake is logged out"]
    assert q.db.unread_for_chat("c1", 0) == [], "the second project told the chat again"
    assert [a["cleared"] for a in notifier.alerts_since(q, 0)] == [True], "the desktop would show it twice"
    assert [m["text"] for m in attention(q.db, time.time())] == ["fake is logged out"], "web and status show it"
    # A condition only one project has (its own schedule) is not machine-wide.
    Daemon(q.base).alert("coordinator", "The coordinator failed", "high")
    q.db.set_kv("coordinator_failures", 1)
    assert [m["text"] for m in q.db.unread_for_chat("c1", 0)] == ["The coordinator failed"]
    # Once the claimer's episode clears, the claim is released: the other project may broadcast.
    p.db.x("INSERT INTO runs(role,provider,started,ended,status) VALUES('worker','fake',?,?,'ok')",
           (time.time() + 1, time.time() + 1))
    Daemon(p.base).sweep_alerts()
    q.db.x("INSERT INTO runs(role,provider,started,ended,status) VALUES('worker','fake',?,?,'ok')",
           (time.time() + 1, time.time() + 1))
    Daemon(q.base).sweep_alerts()
    assert [m["text"] for m in q.db.unread_for_chat("c1", 0)] == ["The coordinator failed"], \
        "a quiet episode clears quietly"
    Daemon(q.base).alert("auth:fake", "fake is logged out again", "high")
    Daemon(p.base).alert("auth:fake", "fake is logged out again", "high")
    assert [m["text"] for m in q.db.unread_for_chat("c1", 0)][-1] == "fake is logged out again"
    assert [m["text"] for m in p.db.unread_for_chat("c1", 0)][-1] == "Cleared: fake is logged in again; its queued work starts."



def _two_projects(env):
    from ttp.cli import bootstrap
    p = make(env)
    repo2 = env["tmp"] / "repo2"
    subprocess.run(["git", "clone", "-q", str(env["repo"]), str(repo2)], check=True)
    q = bootstrap(repo2, "second", "Another project.", "fake")
    for x in (p, q):
        x.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('c1',?,?,?,0)",
               (time.time(), "t", time.time()))
    return p, q



def test_a_claim_from_an_earlier_logout_does_not_silence_the_next_one(env, monkeypatch):
    # p broadcast the first logout and stays idle (its episode and claim stay open); q posted it
    # quietly. The user logs in again and only q runs, so only q's episode clears.
    from ttp import alerts
    from ttp.daemon import Daemon
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: True)
    p, q = _two_projects(env)
    Daemon(p.base).alert("auth:fake", "fake is logged out", "high")
    Daemon(q.base).alert("auth:fake", "fake is logged out", "high")
    assert q.db.unread_for_chat("c1", 0) == []
    stale = json.loads(alerts.claims_path().read_text())
    q.db.x("INSERT INTO runs(role,provider,started,ended,status) VALUES('worker','fake',?,?,'ok')",
           (time.time() + 1, time.time() + 1))
    Daemon(q.base).sweep_alerts()
    assert _episodes(p, "auth:fake")[0]["cleared"] is None and _episodes(q, "auth:fake")[0]["cleared"]
    assert json.loads(alerts.claims_path().read_text()) == {}, "the clear drops the idle project's claim"
    Daemon(q.base).alert("auth:fake", "fake is logged out again", "high")
    assert [m["text"] for m in q.db.unread_for_chat("c1", 0)] == ["fake is logged out again"], \
        "a new logout reached no chat"
    # Even a claim the clear could not drop (an older runtime, a failed write) is stale for a
    # project whose own episode cleared after it was taken.
    q.db.x("INSERT INTO runs(role,provider,started,ended,status) VALUES('worker','fake',?,?,'ok')",
           (time.time() + 2, time.time() + 2))
    Daemon(q.base).sweep_alerts()
    alerts.claims_path().write_text(json.dumps(stale))
    Daemon(q.base).alert("auth:fake", "fake is logged out a third time", "high")
    assert [m["text"] for m in q.db.unread_for_chat("c1", 0)][-1] == "fake is logged out a third time"



def test_a_stopped_claimers_claim_does_not_silence_the_others(env, monkeypatch):
    from ttp import alerts
    from ttp.daemon import Daemon
    p, q = _two_projects(env)
    running = {str(p.base), str(q.base)}
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: owner in running)
    start = time.time()
    clock = {"t": start}
    monkeypatch.setattr(time, "time", lambda: clock["t"])
    Daemon(p.base).alert("auth:fake", "fake is logged out", "high")
    dq = Daemon(q.base)
    dq.open_breaker("fake", "logged out")
    dq.alert("auth:fake", "fake is logged out", "high")
    assert q.db.unread_for_chat("c1", 0) == []
    running.discard(str(p.base))   # p's daemon stops for good, still holding the claim
    clock["t"] = start + alerts.REMIND_S + 1800   # before the claim's TTL runs out
    assert clock["t"] - start < alerts.CLAIM_TTL
    dq.remind_logouts()
    assert [m["text"] for m in q.db.unread_for_chat("c1", 0)][0].startswith("fake on testhost is still logged out"), \
        "the reminder was left to a stopped project"
    from ttp.project import hostname
    assert json.loads(alerts.claims_path().read_text())[f"{hostname()}|auth:fake"]["owner"] == str(q.base)



def test_a_logout_is_reminded_to_each_waiting_project_at_15_minutes_1_4_and_12_hours_with_what_waits(env, monkeypatch):
    from ttp import alerts
    from ttp.daemon import Daemon
    p, q = _two_projects(env)
    running = {str(p.base), str(q.base)}
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: owner in running)
    start = time.time()
    clock = {"t": start}
    monkeypatch.setattr(time, "time", lambda: clock["t"])
    dp, dq = Daemon(p.base), Daemon(q.base)
    for d in (dp, dq):
        d.open_breaker("fake", "logged out")
        d.alert("auth:fake", "fake is logged out", "high")
    q.db.add_task("queued work", "")
    q.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(?,?,?,?,?,?)",
           (start, "watch", "obs", "high", "a box is down", "queued"))
    told = lambda x: [m["text"] for m in x.db.unread_for_chat("c1", 0)]
    seen = []
    for hours in (0.2, 0.26, 0.5, 1.01, 2, 3.9, 4.01, 8, 11.9, 12.01, 20, 35.9, 36.01):
        clock["t"] = start + hours * 3600
        for d in (dq, dp):   # each project reports every few minutes; here the claimer goes last
            d._logout_round = 0.0
            d.remind_logouts()
        seen.append((hours, len(told(p))))
    assert len(told(q)) == 5 and "2 project(s) wait on it (demo, second)" in told(q)[0], "the second project was not reminded"
    sent = told(p)
    assert sent[0] == "fake is logged out" and len(sent) == 6, sent
    assert [h for (h, n), (_, m) in zip(seen[1:], seen) if n > m] == [0.26, 1.01, 4.01, 12.01, 36.01]
    assert all("still logged out" in t and "2 project(s) wait on it (demo, second)" in t
               and "1 task(s) no other provider can run and 1 high event(s)" in t for t in sent[1:]), sent[1]
    rows = p.db.q("SELECT channel, severity FROM messages WHERE ref='auth:fake'")
    assert {(r["channel"], r["severity"]) for r in rows} == {("chat", "high")}, "a reminder went out quietly"
    assert len(_episodes(p, "auth:fake")) == 1, "a reminder opened a second episode"
    # The claimer stops: the other project keeps the cadence without repeating a reminder.
    running.discard(str(p.base))
    clock["t"] = start + 36.5 * 3600
    dq._logout_round = 0.0
    dq.remind_logouts()
    assert len(told(q)) == 5
    clock["t"] = start + 60.01 * 3600
    dq._logout_round = 0.0
    dq.remind_logouts()
    assert len(told(q)) == 6 and "1 project(s) wait on it (second)" in told(q)[-1]
    # Logged in again: no more reminders.
    dq._close_breaker("fake", alerts.breaker(q.db, "fake"), "login check passed")
    clock["t"] = start + 90 * 3600
    dq._logout_round = 0.0
    dq.remind_logouts()
    assert len(told(q)) == 6


def test_a_project_that_does_not_hold_the_claim_gets_its_own_logout_reminder_once_across_a_restart(env, monkeypatch):
    from ttp import alerts
    from ttp.daemon import Daemon
    from ttp.project import hostname
    p, q = _two_projects(env)
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: True)
    start = time.time()
    clock = {"t": start}
    monkeypatch.setattr(time, "time", lambda: clock["t"])
    dp, dq = Daemon(p.base), Daemon(q.base)
    for d in (dp, dq):
        d.open_breaker("fake", "logged out")
        d.alert("auth:fake", "fake is logged out", "high")
    q.db.x("INSERT INTO chats(id,created,label,last_active,last_read,min_severity) VALUES('say-x',?,?,?,0,'replies')",
           (start, "t", start))
    q.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('web',?,?,?,0)", (start, "w", start))
    told = lambda x: [m["text"] for m in x.db.unread_for_chat("c1", 0) if "still logged out" in m["text"]]

    def round_at(minutes, *daemons):
        clock["t"] = start + minutes * 60
        for d in daemons:
            d._logout_round = 0.0
            d.remind_logouts()
    round_at(14, dp, dq)
    assert told(q) == [], "reminded before the hold was 15 minutes old"
    round_at(16, dp, dq)   # p reported first and holds the claim
    assert json.loads(alerts.claims_path().read_text())[f"{hostname()}|auth:fake"]["owner"] == str(p.base)
    assert len(told(q)) == 1 and "log in to the agent CLI there" in told(q)[0], told(q)
    assert len(told(p)) == 1
    assert q.db.q("SELECT id FROM messages WHERE chat IN ('say-x','web')") == [], "a reply-only chat or the web feed got the reminder"
    # Slack and the desktop read the messages addressed to no chat: only the claimer's is there.
    broadcast = lambda x: x.db.q("SELECT id FROM messages WHERE direction='out' AND chat IS NULL AND text LIKE '%still logged out%'")
    assert (len(broadcast(p)), len(broadcast(q))) == (1, 0), "the second project sent it to Slack and the desktop too"
    round_at(20, Daemon(q.base), Daemon(p.base))   # both restarted
    assert len(told(q)) == 1, "a restart sent the reminder again"
    round_at(61, dp, dq)
    assert len(told(q)) == 2, "the next reminder did not come"



def test_a_logout_with_work_waiting_alerts_once_at_15_minutes_with_the_step_across_a_restart(env, monkeypatch):
    from ttp import alerts, cli
    from ttp.daemon import Daemon
    p = make(env)
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: True)
    start = time.time()
    clock = {"t": start}
    monkeypatch.setattr(time, "time", lambda: clock["t"])
    p.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('c1',?,?,?,0)", (start, "t", start))
    d = Daemon(p.base)
    d.open_breaker("fake", "logged out")
    d.alert("auth:fake", "fake is logged out", "high")
    p.db.add_task("queued work", "")
    told = lambda: [m["text"] for m in p.db.unread_for_chat("c1", 0) if "still logged out" in m["text"]]
    clock["t"] = start + 14 * 60
    d._logout_round = 0.0
    d.remind_logouts()
    assert told() == [], "alerted before the hold was 15 minutes old"
    clock["t"] = start + 16 * 60
    d._logout_round = 0.0
    d.remind_logouts()
    assert len(told()) == 1 and "log in to the agent CLI there" in told()[0], told()
    rows = p.db.q("SELECT severity FROM messages WHERE ref='auth:fake' AND text LIKE '%still logged out%'")
    assert [r["severity"] for r in rows] == ["high"]
    restarted = Daemon(p.base)   # a restart in the middle of the hold
    for minutes in (17, 30, 59):
        clock["t"] = start + minutes * 60
        restarted._logout_round = 0.0
        restarted.remind_logouts()
    assert len(told()) == 1, "a restart sent the alert again"
    # Logged in again: the hold clears and no later reminder comes.
    p.db.x("UPDATE tasks SET blocked_reason='held: logged out (fake); it starts once a login check passes'")
    assert "held: logged out" in cli.status_text(p)
    restarted._close_breaker("fake", alerts.breaker(p.db, "fake"), "login check passed")
    restarted.sweep_alerts()
    assert "held: logged out" not in cli.status_text(p), "the hold line stayed after the login came back"
    clock["t"] = start + 2 * 3600
    restarted._logout_round = 0.0
    restarted.remind_logouts()
    assert len(told()) == 1


def test_the_claimer_reminds_for_a_waiting_project_while_a_project_with_nothing_waiting_sends_none(env, monkeypatch):
    from ttp import alerts
    alive = {"a", "b"}
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: owner in alive)
    key, now = "host|auth:fake", time.time()
    round_ = lambda owner, need, at: alerts.machine_round(key, "auth:fake", owner, now + at, 0.0, now,
                                                          {"name": owner, "queued": 1, "events": 0, "need": need})
    assert round_("a", False, 1000) is None, "nothing waits yet and a reminder was spent"
    assert round_("b", True, 1001)["claimer"] is False
    got = round_("a", False, 1002)   # the claimer's own work runs elsewhere, but b's waits on the login
    assert got["claimer"] is True and [w["name"] for w in got["waiting"]] == ["b"]
    old = alerts.claims_path()   # an older runtime's claimer rewrites the record keeping only the fields it knows
    claim = json.loads(old.read_text())
    old.write_text(json.dumps({k: {f: v[f] for f in ("owner", "alert", "ts", "since", "reminded", "waiting")}
                               for k, v in claim.items()}))
    assert round_("a", False, 1003) is None and round_("b", True, 1004) is None, "a project reminded its own chats twice"
    alive.discard("a")   # the claimer stops; b takes the claim and must not send what already went out
    assert round_("b", True, 1005) is None, "Slack and the desktop got the reminder again after a take-over"
    assert round_("b", True, 1000 + alerts.LOGOUT_REMIND_S[1])["claimer"] is True


def test_account_mismatch_then_match_keeps_caps_meanwhile_and_alerts_once(env, monkeypatch):
    """A login on another account than the plan readings, its kind unknown: the dollar caps hold it
    (the stricter side), one self-clearing status line says so (never 'needs you'), and once a run of
    the logged-in account reports its windows, the plan windows gate it again with no manual step and
    the line clears itself."""
    p = make(env)
    from ttp import alerts, budget as bud
    from ttp.daemon import Daemon
    now = time.time()
    _old_plan(p, now)
    from ttp.providers.claude import Claude
    monkeypatch.setattr(Claude, "account", lambda self: "acct-b | plan")
    bud.note_account(p.db, "claude", "acct-b | plan")     # the login switched
    g = bud.evaluate(p.db, p.config(), "claude", bud.plan_windows(p.db, now), now)
    assert g.regime == "caps" and g.numbers.get("account_mismatch") and any(
        "no plan readings of its own yet" in r for r in g.reasons), g.reasons
    assert not any("check the login" in r or "another account" in r for r in g.reasons), g.reasons
    p.set_config("core_provider", "claude")
    d = Daemon(p.base)
    d.update_gates()
    d.update_gates()                                      # a repeat does not post again
    sent = p.db.q("SELECT * FROM messages WHERE ref='account-mismatch:claude'")
    assert len(sent) == 1 and sent[0]["severity"] == "low", [dict(m) for m in sent]
    assert "log in" not in sent[0]["text"] and "clears by itself" in sent[0]["text"]
    assert alerts.holds(p.db, "account-mismatch:claude", now, now)
    assert not alerts.needs_you(p.db, time.time()), "a status line, never 'needs you'"
    assert any(m["state"] == "status" and "no plan readings" in m["text"] for m in alerts.feed(p.db, time.time()))
    # the next run on the logged-in account reports its windows
    _run(p, "acct-b | plan", now - 120, now - 30, 0.5)
    _reading(p, time.time(), "acct-b | plan", "five_hour", 7.0, now + 3600)
    g = bud.evaluate(p.db, p.config(), "claude", bud.plan_windows(p.db), time.time())
    assert g.regime == "windows" and not g.numbers.get("account_mismatch"), g.reasons
    d.update_gates()
    assert not alerts.holds(p.db, "account-mismatch:claude", now, time.time())
    alerts.sweep(p.db)
    assert p.db.one("SELECT cleared FROM alerts WHERE key='account-mismatch:claude'")["cleared"]



def _billed_switch(p, account="acct-b | contracted"):
    """The login moved off the plan account to `account`, and the budget fingerprint recorded the
    plan -> billed change for it (budgetkind.apply's event; it reflects the gate, so it is no evidence)."""
    from ttp import budget as bud, budgetkind
    bud.note_account(p.db, "claude", account)
    ts = time.time() - 300
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,data) VALUES(?,?,?,?,?,?,?)",
           (ts, "daemon", budgetkind.KIND, "normal", "claude budget changed", "handled",
            json.dumps({"provider": "claude", "old": {"account": budgetkind.account_hash("acct-a | plan"), "kind": "plan"},
                        "new": {"account": budgetkind.account_hash(account), "kind": "billed"}})))
    return ts



def test_switch_to_usage_billed_account_is_a_neutral_line_not_needs_you(env, monkeypatch):
    """The reported case: plan readings of account A, claude deliberately switched to a usage-billed
    account B, whose paid runs since report no plan windows (the lapse rule). The old readings are history: no 'another
    account' reason and no alert or 'needs you', a neutral 'billed by use since' line in the gate's
    reasons (status, web app, coordinator digest), and the dollar caps still gate it. An alert raised
    for the condition before clears itself."""
    p = make(env)
    from ttp import alerts, budget as bud, timefmt
    from ttp.daemon import Daemon
    from ttp.providers.claude import Claude
    now = time.time()
    _old_plan(p, now)
    monkeypatch.setattr(Claude, "account", lambda self: "acct-b | contracted")
    # an alert raised for the condition by an earlier version (normal, 'needs you' then)
    p.db.post("out", "claude is logged in to another account than its plan readings", chat=None, kind="alert",
              severity="normal", ref="account-mismatch:claude")
    bud.note_account(p.db, "claude", "acct-b | contracted")
    since = now - 500
    _run(p, "acct-b | contracted", since, now - 400, 0.3)
    _run(p, "acct-b | contracted", now - 300, now - 200, 0.3)
    p.set_config("budget.daily_usd", 5)
    p.db.spend("claude", 9.0, "task:2", account="acct-b | contracted", ts=now - 60)
    g = bud.evaluate(p.db, p.config(), "claude", bud.plan_windows(p.db, now), now)
    assert g.regime == "caps" and not g.numbers.get("account_mismatch"), g.reasons
    assert not any("another account" in r or "plan readings" in r or "login" in r for r in g.reasons), g.reasons
    line = f"claude billed by use since {timefmt.short(since, p.config(), now)}"
    assert line in g.reasons and g.numbers["billed_by_use_since"] == since, g.reasons
    assert g.level == "red" and any("cap reached" in r for r in g.reasons), g.reasons   # the dollar cap still applies
    p.set_config("core_provider", "claude")
    Daemon(p.base).update_gates()
    assert len(p.db.q("SELECT * FROM messages WHERE ref='account-mismatch:claude'")) == 1, "no new alert"
    assert not alerts.holds(p.db, "account-mismatch:claude", now, time.time())
    alerts.sweep(p.db)
    assert p.db.one("SELECT cleared FROM alerts WHERE key='account-mismatch:claude'")["cleared"]
    assert not [m for m in alerts.needs_you(p.db, time.time()) if "account" in (m.get("ref") or "")]
    assert line in p.db.kv("gates")["claude"]["reasons"]



@pytest.mark.parametrize("stale", [False, True])
def test_usage_billed_account_on_day_one_is_never_told_to_log_in(env, monkeypatch, stale):
    """A usage-billed account before its first run: no plan readings at all (a new project), or only an
    old plan account's (stale). Neither is a login problem: no gate reason, alert, feed line or
    'needs you' item says log in or names the login."""
    p = make(env)
    from ttp import alerts, budget as bud
    from ttp.daemon import Daemon
    from ttp.providers.claude import Claude
    now = time.time()
    if stale:
        _old_plan(p, now)
    monkeypatch.setattr(Claude, "account", lambda self: "acct-b | contracted")
    bud.note_account(p.db, "claude", "acct-b | contracted")
    p.set_config("core_provider", "claude")
    Daemon(p.base).update_gates()
    said = list(p.db.kv("gates")["claude"]["reasons"]) + [m["text"] for m in p.db.q("SELECT text FROM messages")]
    said += [m["text"] for m in alerts.feed(p.db, time.time())]
    assert not [t for t in said if re.search(r"\blog(?:ged)?[ -]?(?:in|out)\b|\blogin\b", t, re.I)], said
    assert not alerts.needs_you(p.db, time.time())



@pytest.mark.parametrize("text", [
    "claude is logged in to another account than its plan readings. Please log in again to the plan account.",
    "Plan readings for claude are missing since the switch; please check which account claude is logged in as.",
    "claude may be logged out: no plan windows reported for 2 days. Run claude there and use /login.",
])
def test_a_login_ask_or_notify_needs_a_real_auth_failure(env, text):
    """The coordinator cannot tell the user to log an agent CLI in again from plan metering alone:
    with no open auth breaker or auth alert the ask and the notify are refused. A real auth failure
    (a run refused at the login opens the breaker) lets the same ask through, and a login ask about
    something that is not an agent CLI is not this gate's."""
    from ttp import alerts, coordinator as coord
    from ttp.daemon import Daemon
    p = make(env)
    problems, ask = _ask(p, text, blocking="access", recommendation="log in once")
    assert problems and "no agent CLI here is logged out" in problems[0] and ask is None, problems
    assert p.db.one("SELECT 1 FROM events WHERE kind=? AND text LIKE 'false login:%'", (coord.ASK_REFUSED_KIND,))
    problems = coord.apply(p, [{"type": "notify", "text": text, "severity": "normal"}])
    assert problems and "notify rejected" in problems[0], problems
    assert not p.db.one("SELECT 1 FROM messages WHERE kind='alert' AND text=?", (text,))
    other = "The VPN portal session expired; please sign in again to the VPN."
    assert coord._false_login_ask(p.db, other) == ""
    Daemon(p.base).open_breaker("claude", "Failed to authenticate: OAuth session expired")
    assert alerts.breaker(p.db, "claude")
    assert coord._false_login_ask(p.db, text) == ""
    problems, ask = _ask(p, text, blocking="access", recommendation="log in once")
    assert problems == [] and ask is not None, problems



@pytest.mark.parametrize("text", [
    "The Slurm account token expired; please re-authenticate with kinit so the claude workers can submit jobs.",
    "The build server's SSO session expired, so codex runs cannot fetch artifacts; please log in again there.",
    "Claude cannot reach the device box: the host is logged out after the reboot. Please log in again on the console.",
    "The fake data server is logged out; please log in again.",
    # review #2354: a provider before a clause break, after the phrase, or generic 'subscription'/'metering'
    "Claude needs the NAS share: please log in again on the file server.",
    "The license portal session expired, so claude cannot use the subscription seat; please log in again there.",
    "Please log in again to the dashboard so claude can read the device metering data.",
    "The license server logged out the claude runs; please log in again on the license portal.",
    "The claude build server is logged out; please log in again on it.",
    "Claude logged out of the NAS share; please log in again on the file server.",
    "The claude session on the jump host ended; please log in again on the jump host.",
    "Codex's login to the artifact store failed; please log in again there.",
])
def test_a_login_ask_about_another_credential_is_never_refused(env, text):
    """Reviews #2338 and #2354: the gate refuses only a login of the agent CLI itself (the provider is
    grammatically what is logged in) or one citing a plan-metering cue. An ask
    about another credential or tool (Slurm, kinit, SSO, a host) that only names a provider in
    passing is a real ask, sent with no auth breaker open. The test-only fake provider is no name to
    match unless the project's config uses it."""
    from ttp import alerts, coordinator as coord
    p = make(env)
    p.set_config("core_provider", "claude")
    assert not any(alerts.breaker(p.db, n) for n in ("claude", "codex", "cursor", "fake"))
    assert coord._false_login_ask(p.db, text, p.config()) == ""
    problems, ask = _ask(p, text, blocking="access", recommendation="log in once")
    assert problems == [] and ask is not None, problems
    problems = coord.apply(p, [{"type": "notify", "text": text, "severity": "normal"}])
    assert problems == [], problems



def test_recorded_billed_change_from_the_mismatch_gate_is_no_evidence(env, monkeypatch):
    """Review #2298: budgetkind classifies the mismatch gate (dollar caps) as 'billed', so a switch
    to an account of unknown kind records a plan -> billed change after the debounce. That change
    reflects the gate itself: the warning stays a low status line until the account's own runs say
    which it is."""
    p = make(env)
    from ttp import alerts, budget as bud, budgetkind
    from ttp.daemon import Daemon
    from ttp.providers.claude import Claude
    now = time.time()
    _old_plan(p, now)
    p.set_config("core_provider", "claude")
    monkeypatch.setattr(Claude, "account", lambda self: "acct-a | plan")
    bud.note_account(p.db, "claude", "acct-a | plan")
    d = Daemon(p.base)
    d.update_gates()                                       # the baseline
    monkeypatch.setattr(Claude, "account", lambda self: "acct-b | plan")
    bud.note_account(p.db, "claude", "acct-b | plan")
    monkeypatch.setattr(budgetkind, "DEBOUNCE_S", 0.0)
    for _ in range(3):
        d.update_gates()
    ev = p.db.q("SELECT data FROM events WHERE kind=?", (budgetkind.KIND,))
    assert ev and json.loads(ev[-1]["data"])["new"]["kind"] == "billed", "the circular event is recorded"
    g = bud.evaluate(p.db, p.config(), "claude", bud.plan_windows(p.db), time.time())
    assert g.numbers.get("account_mismatch") and "billed_by_use_since" not in g.numbers, g.reasons
    assert not any("billed by use since" in r for r in g.reasons), g.reasons
    sent = p.db.q("SELECT * FROM messages WHERE ref='account-mismatch:claude'")
    assert len(sent) == 1 and sent[0]["severity"] == "low", [dict(m) for m in sent]
    assert not alerts.needs_you(p.db, time.time())
    # real evidence: two paid runs of its own that reported no plan windows
    _run(p, "acct-b | plan", now - 500, now - 400, 0.3)
    _run(p, "acct-b | plan", now - 300, now - 200, 0.3)
    g = bud.evaluate(p.db, p.config(), "claude", bud.plan_windows(p.db), time.time())
    assert not g.numbers.get("account_mismatch") and g.numbers["billed_by_use_since"] == now - 500, g.reasons



def test_plan_account_missing_its_readings_still_warns_as_status_line(env):
    """A plan account (it reported plan windows before) whose own readings are missing still warns,
    as a self-clearing status line, even with a plan -> billed change recorded for it."""
    p = make(env)
    from ttp import alerts, budget as bud
    from ttp.daemon import Daemon
    now = time.time()
    _old_plan(p, now)
    _reading(p, now - 10 * 86400, "acct-b | plan", "seven_day", 40.0, now - 9 * 86400)
    _billed_switch(p, "acct-b | plan")
    g = bud.evaluate(p.db, p.config(), "claude", bud.plan_windows(p.db, now), now)
    assert g.numbers.get("account_mismatch") and "billed_by_use_since" not in g.numbers, g.reasons
    p.set_config("core_provider", "claude")
    Daemon(p.base).update_gates()
    sent = p.db.q("SELECT * FROM messages WHERE ref='account-mismatch:claude'")
    assert len(sent) == 1 and sent[0]["severity"] == "low"
    assert alerts.tracked("alert", "low", "account-mismatch:claude") and not alerts._top("low", "account-mismatch:claude")
    assert not alerts.needs_you(p.db, time.time())



def test_a_broken_command_schedule_can_be_turned_off_without_a_command(env):
    p = make(env)
    from ttp import alerts
    from ttp import coordinator as coord
    from ttp import schedule as sched
    from ttp.daemon import Daemon
    # A legacy command schedule that stored an llm-style payload and so has no command.
    sched.upsert(p.db, "probe", "command", "30m", payload={"spec": "python3 check.py", "tier": "light"})
    d = Daemon(p.base)
    d.gates = {}
    for _ in range(3):
        p.db.x("UPDATE schedules SET next_run=? WHERE name='probe'", (time.time() - 1,))
        _settle(d, "probe")
        d.sweep_alerts()
        if fix := p.db.one("SELECT id FROM tasks WHERE labels LIKE '%schedule_fix:probe%'"):
            p.db.update_task(fix["id"], status="failed")   # its fix task could not fix it: now the alert
    assert [m for m in alerts.needs_you(p.db, time.time()) if "probe" in m["text"]]
    # Enabling it without a command is still rejected.
    out = coord.apply(p, [{"type": "schedule_set", "name": "probe", "enabled": True}])
    assert len(out) == 1 and "needs `command`" in out[0], out
    assert coord.apply(p, [{"type": "schedule_set", "name": "probe", "enabled": False}]) == []
    s = p.db.one("SELECT * FROM schedules WHERE name='probe'")
    assert not s["enabled"] and s["every_s"] == 1800
    d.sweep_alerts()
    assert not [m for m in alerts.needs_you(p.db, time.time()) if "probe" in m["text"]]
    assert p.db.one("SELECT cleared FROM alerts WHERE key='schedule:probe'")["cleared"]
    # Switching it back on still needs the command.
    out = coord.apply(p, [{"type": "schedule_set", "name": "probe", "enabled": True}])
    assert len(out) == 1 and "needs `command`" in out[0], out



def test_a_schedule_failing_twice_raises_one_alert_that_clears_on_an_ok_run(env):
    p = make(env)
    from ttp import alerts
    from ttp import schedule as sched
    from ttp.cli import status_text
    from ttp.daemon import Daemon
    sched.upsert(p.db, "probe", "command", "30m", payload={})
    d = Daemon(p.base)
    d.gates = {}

    def tick():   # its run is recorded before the sweep, however long the command takes to start
        p.db.x("UPDATE schedules SET next_run=? WHERE name='probe'", (time.time() - 1,))
        _settle(d, "probe")
        d.sweep_alerts()

    def live():
        return [m for m in alerts.needs_you(p.db, time.time()) if "probe" in m["text"]]

    tick()
    assert not live()   # one failure may be a fluke
    assert "schedules failing: probe (no command)" in status_text(p)
    tick()
    # Two failures queue one harness task to fix it, with its errors; no alert yet.
    fixes = p.db.q("SELECT * FROM tasks WHERE labels LIKE '%schedule_fix:probe%'")
    assert len(fixes) == 1 and fixes[0]["kind"] == "harness" and "no command" in fixes[0]["spec"]
    assert "harness/schedules.json" in fixes[0]["spec"]
    tick()
    assert not live() and len(p.db.q("SELECT id FROM tasks WHERE labels LIKE '%schedule_fix:probe%'")) == 1
    # Its fix task done while the schedule still fails: now the alert, naming the task.
    p.db.update_task(fixes[0]["id"], status="done")
    tick()
    tick()
    assert len(live()) == 1 and f"#{fixes[0]['id']} ended done" in live()[0]["text"]
    assert p.db.one("SELECT COUNT(*) n FROM messages WHERE ref='schedule:probe' AND kind='alert'")["n"] == 1
    p.db.x("UPDATE schedules SET payload=? WHERE name='probe'", (json.dumps({"command": "true"}),))
    tick()
    assert not live()
    assert p.db.one("SELECT cleared FROM alerts WHERE key='schedule:probe'")["cleared"]
    assert "schedules failing" not in status_text(p)
    # A new failure stint after the ok run queues a new fix task.
    p.db.x("UPDATE schedules SET payload=? WHERE name='probe'", (json.dumps({}),))
    tick()
    tick()
    assert len(p.db.q("SELECT id FROM tasks WHERE labels LIKE '%schedule_fix:probe%'")) == 2 and not live()



_HUNG_TICK = """import sys
sys.path.insert(0, sys.argv[2])
from pathlib import Path
from ttp.daemon import register_stack_dump
state = Path(sys.argv[1])
assert register_stack_dump(state)
(state / "stub.ready").write_text("1")


def tick():
    while True:
        pass


tick()
"""



def test_a_daemon_hung_inside_a_tick_is_dumped_restarted_alerted_once_and_cleared(env, monkeypatch, tmp_path):
    from ttp import alerts, service, watchdog
    p = make(env)
    stub = tmp_path / "stubs" / "hung_daemon.py"
    stub.parent.mkdir()
    stub.write_text(_HUNG_TICK)
    proc = subprocess.Popen([sys.executable, "-I", str(stub), str(p.state), str(RUNTIME)])
    live = {proc.pid}
    monkeypatch.setattr(watchdog, "_is_daemon", lambda pid: pid in live and _alive_child(pid, proc))
    monkeypatch.setattr(watchdog, "_alive", lambda pid: pid in live and _alive_child(pid, proc))
    monkeypatch.setattr(service, "installed", lambda p: {"kind": "systemd", "watchdog": True})
    calls = []

    def systemctl(*args, timeout):
        calls.append(args)
        if args[0] == "restart":   # systemd ends the hung daemon and starts a new one (this test process)
            proc.kill()
            proc.wait()
            (p.state / "daemon.pid").write_text(str(os.getpid()))
            live.add(os.getpid())
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(watchdog, "_systemctl", systemctl)
    try:
        deadline = time.time() + 30
        while not (p.state / "stub.ready").exists() and time.time() < deadline:
            time.sleep(0.1)
        assert (p.state / "stub.ready").exists(), "the stub daemon never started"
        (p.state / "daemon.pid").write_text(str(proc.pid))
        (p.state / "daemon.start").write_text(json.dumps({"pid": proc.pid, "started": time.time() - 3600,
                                                          "stacks": True}))
        hb = p.state / "heartbeat"
        hb.write_text(json.dumps({"pid": proc.pid, "started": time.time() - 3600}))
        old = time.time() - watchdog.HANG_S - 100
        os.utime(hb, (old, old))
        now = time.time()
        assert watchdog.check(p, now=now) == "stale"
        assert proc.poll() is None and not calls
        assert watchdog.check(p, now=now + watchdog.CONFIRM_S) == "restarted"
    finally:
        proc.kill()
        proc.wait()
    assert calls == [("restart", f"{service.unit_name(p)}.service")]
    rec = p.db.kv("daemon_hang")
    dump = pathlib.Path(rec["dump"])
    assert dump.parent == p.state / "incidents" and rec["restarted"] and rec["pid"] == proc.pid
    text = dump.read_text()
    assert "most recent call first" in text and "in tick" in text and "hung_daemon.py" in text, text
    alerts_sent = p.db.q("SELECT severity, text FROM messages WHERE ref='daemon-hang' AND kind='alert'")
    assert len(alerts_sent) == 1 and alerts_sent[0]["severity"] == "low"
    assert "demo" in alerts_sent[0]["text"] and str(dump) in alerts_sent[0]["text"]
    assert "restarted it" in alerts_sent[0]["text"]
    assert alerts.holds(p.db, "daemon-hang", now, now)
    # The new daemon is in its first tick: the incident stays open, nothing is sent again.
    (p.state / "daemon.start").write_text(json.dumps({"pid": os.getpid(), "started": time.time()}))
    assert watchdog.check(p) == "ok" and p.db.kv("daemon_hang")
    # It completes one: the incident ends and the alert clears itself.
    (p.state / "heartbeat").write_text(json.dumps({"pid": os.getpid(), "started": time.time()}))
    assert watchdog.check(p) == "ok" and not p.db.kv("daemon_hang")
    closed = alerts.sweep(p.db)
    assert [ep["key"] for ep in closed] == ["daemon-hang"]
    assert len(p.db.q("SELECT id FROM messages WHERE ref='daemon-hang' AND kind='alert'")) == 1



def _alive_child(pid, proc):
    return pid != proc.pid or proc.poll() is None



def test_an_auth_failure_opens_a_breaker_that_survives_a_restart_and_holds_only_its_provider(env, monkeypatch):
    err = "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY.\n"
    p, run, task, _, _ = _cli_run(env, monkeypatch, "cursor", "", stderr=err, rc=1)
    from ttp import alerts, cli
    from ttp import budget as bud
    from ttp.daemon import LOGGED_OUT_NOTE, Daemon
    from ttp.providers import get_provider
    assert run["status"] == "auth" and alerts.breaker(p.db, "cursor"), "the first auth failure opens the breaker"
    p.db.update_task(task["id"], provider="cursor")
    other = p.db.add_task("other", "s", kind="work", tier="light", origin="user")   # the core provider
    d = Daemon(p.base)   # a restart: the breaker is read back from the project's state
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, *a, **k: started.append(k["task"]["id"]) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda task: (str(p.root), None))
    for prov in ("fake", "cursor"):
        d.gates[prov] = bud.Gate(prov, regime="windows", max_parallel=6)
    monkeypatch.setattr(type(get_provider("cursor")), "login_check", lambda self: False)
    for _ in range(3):
        d.sweep_alerts()
        d.dispatch()
    assert started == [other], "a run started on the logged-out provider, or the other provider stopped"
    held = p.db.task(task["id"])
    assert held["status"] == "queued" and held["attempts"] == 0 and held["blocked_reason"].startswith(LOGGED_OUT_NOTE)
    assert p.db.one("SELECT COUNT(*) n FROM runs")["n"] == 1, "a run checked the login"
    line = [ln for ln in cli.status_text(p).splitlines() if ln.startswith("cursor is logged out")]
    assert len(line) == 1 and "next login check" in line[0] and "`" not in line[0], line



def test_the_login_check_backs_off_and_closes_the_breaker_and_its_alert(env, monkeypatch):
    p = make(env)
    from ttp import alerts
    from ttp.daemon import AUTH_CHECK_S, Daemon
    from ttp.providers import get_provider
    from ttp.web import attention
    d = Daemon(p.base)
    login = env["tmp"] / "logged-in"
    monkeypatch.setenv("TTP_FAKE_LOGIN", str(login))
    d.open_breaker("fake", "401")
    d.alert("auth:fake", "fake is logged out", "high")
    checks = []
    real = type(get_provider("fake")).login_check
    monkeypatch.setattr(type(get_provider("fake")), "login_check", lambda self: checks.append(1) or real(self))
    d.sweep_alerts()
    assert checks == [], "checked before the first backoff step"
    gaps = []
    for _ in range(len(AUTH_CHECK_S) + 1):
        b = alerts.breaker(p.db, "fake")
        p.db.set_kv("auth_breaker:fake", {**b, "next_check": time.time() - 1})
        d.sweep_alerts()
        b = alerts.breaker(p.db, "fake")   # the step from the check's own clock, not from a later wall read
        gaps.append(round(b["next_check"] - b["last_check"]))
    assert gaps == [s for s in AUTH_CHECK_S[1:]] + [AUTH_CHECK_S[-1]] * 2, gaps
    assert len(checks) == len(AUTH_CHECK_S) + 1 and attention(p.db, time.time())
    login.write_text("")
    p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
    d.sweep_alerts()
    assert alerts.breaker(p.db, "fake") is None and not d._logged_out("fake")
    assert p.db.one("SELECT cleared FROM alerts WHERE key='auth:fake'")["cleared"], "the alert outlived the breaker"
    assert attention(p.db, time.time()) == []
    assert p.db.one("SELECT COUNT(*) n FROM runs")["n"] == 0, "the login was checked with a model run"



@pytest.mark.parametrize("switch", [False, True])
def test_a_login_back_on_another_account_holds_one_check_then_starts_and_says_so(env, monkeypatch, switch):
    """A login that comes back as another account than before the logout may be a user mid-switch:
    nothing starts until one more check; still another account then, work starts, the chat hears
    the change (account kind only) and an event records it. The same account starts at once."""
    p = make(env)
    from ttp import alerts
    from ttp.daemon import ACCOUNT_SWITCH_EVENT, AUTH_CHECK_S, Daemon
    from ttp.providers import get_provider
    cls = type(get_provider("fake"))
    who = {"account": "one@example.com | plan_a", "kind": "plan_a"}
    monkeypatch.setattr(cls, "account", lambda self: who["account"])
    monkeypatch.setattr(cls, "account_kind", lambda self: who["kind"])
    login = env["tmp"] / "logged-in"
    monkeypatch.setenv("TTP_FAKE_LOGIN", str(login))
    p.db.x("INSERT INTO runs(role,provider,account,started,ended,status) VALUES('worker','fake',?,?,?,'ok')",
           (who["account"], time.time() - 60, time.time() - 50))
    d = Daemon(p.base)
    d.open_breaker("fake", "401")
    d.alert("auth:fake", "fake is logged out", "high")
    if switch:
        who.update(account="two@example.com | plan_b", kind="plan_b")
    login.write_text("")
    p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
    d.sweep_alerts()
    events = lambda: p.db.q("SELECT * FROM events WHERE kind=?", (ACCOUNT_SWITCH_EVENT,))
    cleared = lambda: p.db.q("SELECT text FROM messages WHERE text LIKE 'Cleared: fake is logged in again%'")
    if not switch:
        assert alerts.breaker(p.db, "fake") is None, "the same account waited"
        assert not events() and len(cleared()) == 1 and "another account" not in cleared()[0]["text"]
        return
    b = alerts.breaker(p.db, "fake")
    assert b and b["account_hold"] and d._logged_out("fake"), "another account started at once"
    assert round(b["next_check"] - b["last_check"]) == AUTH_CHECK_S[0] and not events() and not cleared()
    d.sweep_alerts()
    assert alerts.breaker(p.db, "fake"), "the hold ended before its check was due"
    p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
    d.sweep_alerts()
    assert alerts.breaker(p.db, "fake") is None and not d._logged_out("fake")
    ev = events()
    assert len(ev) == 1 and ev[0]["status"] == "handled" and "plan_a before, plan_b now" in ev[0]["text"]
    text = cleared()[0]["text"]
    assert len(cleared()) == 1 and "another account than before the logout (plan_a before, plan_b now)" in text
    assert "@" not in text + ev[0]["text"] + ev[0]["data"], "an email address was shown or kept"



def test_a_login_back_on_the_old_account_after_its_hold_starts_without_a_note(env, monkeypatch):
    """A user who switches back within the hold's check gets the plain 'logged in again'."""
    p = make(env)
    from ttp import alerts
    from ttp.daemon import ACCOUNT_SWITCH_EVENT, Daemon
    from ttp.providers import get_provider
    cls = type(get_provider("fake"))
    who = {"account": "a | plan_a"}
    monkeypatch.setattr(cls, "account", lambda self: who["account"])
    login = env["tmp"] / "logged-in"
    monkeypatch.setenv("TTP_FAKE_LOGIN", str(login))
    d = Daemon(p.base)
    from ttp import budget as bud
    bud.note_account(p.db, "fake", who["account"])
    d.open_breaker("fake", "401")
    who["account"] = "b | plan_b"
    login.write_text("")
    for _ in range(2):
        p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
        d.check_logins()
        if alerts.breaker(p.db, "fake"):
            who["account"] = "a | plan_a"   # switched back during the hold
    assert alerts.breaker(p.db, "fake") is None
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (ACCOUNT_SWITCH_EVENT,))
    assert not (p.db.kv("auth_breaker:fake") or {}).get("switched")



def test_a_refusal_right_after_a_passed_login_check_falls_back_to_one_probe_run(env, monkeypatch):
    """A CLI whose status says logged in while the service still refuses it must not release the
    whole queue to fail again after every check."""
    p = make(env)
    from ttp import alerts
    from ttp.daemon import Daemon
    d = Daemon(p.base)
    login = env["tmp"] / "logged-in"
    login.write_text("")
    monkeypatch.setenv("TTP_FAKE_LOGIN", str(login))
    d.open_breaker("fake", "401")
    p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
    d.sweep_alerts()
    assert alerts.breaker(p.db, "fake") is None
    d.open_breaker("fake", "401 again")   # the next run was refused all the same
    for _ in range(2):
        p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
        d.sweep_alerts()
    b = alerts.breaker(p.db, "fake")
    assert b and b["distrust"] and b["probe"] and d._may_probe("fake", time.time())
    # A run that gets through ends it, and the check is trusted again next time.
    p.db.x("INSERT INTO runs(role,provider,started,ended,status) VALUES('worker','fake',?,?,'ok')",
           (time.time(), time.time()))
    d.sweep_alerts()
    assert alerts.breaker(p.db, "fake") is None
    d.open_breaker("fake", "logged out")
    assert not alerts.breaker(p.db, "fake").get("distrust")



def test_a_logged_out_alert_from_before_the_breaker_opens_it(env):
    p = make(env)
    from ttp import alerts
    from ttp.daemon import Daemon
    d = Daemon(p.base)
    d.alert("auth:fake", "fake is logged out", "high")
    assert alerts.breaker(p.db, "fake") is None
    d.sweep_alerts()
    assert alerts.breaker(p.db, "fake"), "an upgrade dropped the logout"
    assert p.db.one("SELECT cleared FROM alerts WHERE key='auth:fake'")["cleared"] is None



def test_only_the_three_push_queue_alerts_reach_the_top_section_and_only_while_active(env):
    from ttp import alerts
    from ttp.daemon import Daemon
    from ttp.web import state_payload
    p, rid = _pq_rows(env)
    d = Daemon(p.base)
    now = time.time()
    for key in ("push_rejected", "after_push_failed", "push_queue_dying"):
        d.alert(key, f"{key} text", severity="high")
    # The rest is news for the coordinator or the feed, never the top section.
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(?,?,?,?,?,?)",
           (now, "daemon", "push_tip_failed", "high", "the tip fails", "queued"))
    p.db.post("out", "push batch b0 ended nothing", chat=None, kind="info", severity="normal")
    top = lambda: sorted(m["text"] for m in state_payload(p, p.db)["attention"])  # noqa: E731
    assert top() == ["after_push_failed text", "push_queue_dying text", "push_rejected text"]
    later = time.time() + 1
    _pq_batch_row(p, "b1", later, age=0, outcome="pushed", pushed_sha="cd" * 20, ended=later, finalized=later,
                  after_push="ok", after_finalized=later)
    assert top() == [], "a pushed and deployed batch clears all three"
    assert sorted(ep["key"] for ep in alerts.sweep(p.db, later + 1)) == [
        "after_push_failed", "push_queue_dying", "push_rejected"]
    feed = [m for m in state_payload(p, p.db)["feed"] if m["state"] == "cleared"]
    assert sorted(m["text"] for m in feed) == ["after_push_failed text", "push_queue_dying text", "push_rejected text"]



def test_a_long_project_pause_alerts_once_after_the_threshold_and_clears_on_resume(env):
    p = make(env)
    from ttp import alerts, projpause
    from ttp.daemon import Daemon

    def alerts_out():
        return p.db.q("SELECT * FROM messages WHERE direction='out' AND ref LIKE 'paused:%' ORDER BY id")
    p.db.set_paused(True, by="coordinator", reason="board firmware update")
    Daemon(p.base).tick()
    assert alerts_out() == []   # not before the threshold
    since = time.time() - projpause.DEFAULT_ALERT_S - 60
    p.db.set_kv(projpause.INFO_KEY, {**p.db.kv(projpause.INFO_KEY), "since": since})
    Daemon(p.base).tick()
    Daemon(p.base).tick()
    out = alerts_out()
    assert len(out) == 1 and out[0]["kind"] == "alert" and out[0]["severity"] == "normal", out
    assert "demo" in out[0]["text"] and "the coordinator" in out[0]["text"] and "board firmware update" in out[0]["text"]
    assert any(m["id"] == out[0]["id"] for m in alerts.needs_you(p.db, time.time()))
    # Resuming clears it at once, and says so once.
    p.db.set_paused(False, by="user", via="CLI")
    ep = p.db.one("SELECT * FROM alerts WHERE key=?", (out[0]["ref"],))
    assert ep["cleared"] and "resumed by the user" in ep["cleared_why"], ep
    assert not any(m["id"] == out[0]["id"] for m in alerts.needs_you(p.db, time.time()))
    Daemon(p.base).tick()
    assert [m["kind"] for m in alerts_out()] == ["alert", "resolved"]



def test_alerts_ack_of_a_live_condition_keeps_it_quiet_in_the_feed_until_it_clears(env, capsys):
    # Acking a condition that still holds must not close it: callers re-report every tick, and a
    # closed episode would page the user again at once.
    from ttp import alerts, cli
    from ttp.daemon import Daemon
    from ttp.web import attention
    p = make(env)
    d = Daemon(p.base)
    p.db.set_kv("coordinator_failures", 3)
    d.alert("coordinator", "The coordinator keeps failing", "high")
    mid = p.db.one("SELECT id FROM messages WHERE kind='alert'")["id"]
    cli.main(["alerts", "demo", "--ack", str(mid), "--why", "known; fixing the provider"])
    assert "kept in the feed" in capsys.readouterr().out
    ep = _episodes(p, "coordinator")[0]
    assert ep["cleared"] is None and alerts.acked(p.db, ep)["why"] == "known; fixing the provider"
    for every_s in (6 * 3600, 0):
        d.alert("coordinator", "The coordinator keeps failing", "high", every_s=every_s)
    assert len(p.db.q("SELECT id FROM messages WHERE kind='alert'")) == 1, "the ack paged the user again"
    assert attention(p.db, time.time()) == []
    feed = [m for m in alerts.feed(p.db, time.time()) if m["id"] == mid]
    assert feed and feed[0]["state"] == "acked" and feed[0]["acked_why"] == "known; fixing the provider"
    cli.main(["alerts", "demo", "--ack", str(mid), "--why", "a retry"])   # keeps the first receipt
    assert alerts.acked(p.db, _episodes(p, "coordinator")[0])["why"] == "known; fixing the provider"
    d.alert("coordinator", "The coordinator is down", "critical")   # a raised severity is new
    assert len(p.db.q("SELECT id FROM messages WHERE kind='alert'")) == 2
    p.db.set_kv("coordinator_failures", 0)
    [closed] = alerts.sweep(p.db)
    assert closed["cleared"] and "acknowledged: known; fixing the provider" in closed["cleared_why"]
    assert p.db.kv(alerts.ACKS) == {}
    p.db.set_kv("coordinator_failures", 1)
    d.alert("coordinator", "The coordinator fails again", "high")
    assert len(p.db.q("SELECT id FROM messages WHERE kind='alert'")) == 3, "a new occurrence alerts again"
    assert [m["text"] for m in attention(p.db, time.time())] == ["The coordinator fails again"]



def test_alerts_ack_covers_only_its_severity_and_a_raise_surfaces_again(env, monkeypatch):
    # An ack of a high alert must not hide the same episode once it escalates to critical.
    from ttp import alerts, cli
    from ttp.daemon import Daemon
    from ttp.web import attention
    p = make(env)
    d = Daemon(p.base)
    p.db.set_kv("coordinator_failures", 3)
    d.alert("coordinator", "x", "high")
    mid = p.db.one("SELECT id FROM messages WHERE kind='alert'")["id"]
    cli.main(["alerts", "demo", "--ack", str(mid), "--why", "known"])
    assert alerts.acked(p.db, _episodes(p, "coordinator")[0])["severity"] == "high"
    d.alert("coordinator", "DOWN", "critical")
    assert [m["text"] for m in attention(p.db, time.time())] == ["DOWN"]
    assert alerts.acked(p.db, _episodes(p, "coordinator")[0]) is None
    down = p.db.one("SELECT id FROM messages WHERE kind='alert' AND text='DOWN'")["id"]
    assert [m["state"] for m in alerts.feed(p.db, time.time()) if m["id"] == down] != ["acked"]
    d.alert("coordinator", "DOWN", "critical")   # a repeat dedups as usual, nothing quietly dropped
    assert len(p.db.q("SELECT id FROM messages WHERE kind='alert'")) == 2
    later = time.time() + alerts.REMIND_S + 60
    monkeypatch.setattr(time, "time", lambda: later)
    d.alert("coordinator", "DOWN", "critical")   # and reminds once REMIND_S has passed
    assert len(p.db.q("SELECT id FROM messages WHERE kind='alert'")) == 3
    cli.main(["alerts", "demo", "--ack", str(down), "--why", "on it"])   # a fresh ack covers the raise
    assert alerts.acked(p.db, _episodes(p, "coordinator")[0])["severity"] == "critical"
    assert attention(p.db, later) == []



def test_alerts_ack_of_an_outage_that_is_over_closes_it_and_releases_its_claim(env):
    from ttp import alerts, cli
    from ttp.daemon import Daemon
    from ttp.project import hostname
    p = make(env)
    Daemon(p.base).alert("auth:fake", "fake is logged out", "high")
    claim = f"{hostname()}|auth:fake"
    assert claim in json.loads(alerts.claims_path().read_text())
    p.db.x("INSERT INTO runs(role,provider,started,ended,status) VALUES('worker','fake',?,?,'ok')",
           (time.time() + 1, time.time() + 1))   # logged in again, before any sweep
    mid = p.db.one("SELECT id FROM messages WHERE kind='alert'")["id"]
    cli.main(["alerts", "demo", "--ack", str(mid), "--why", "logged back in"])
    assert _episodes(p, "auth:fake")[0]["cleared"]
    assert claim not in json.loads(alerts.claims_path().read_text()), "the ack leaked the machine-wide claim"



def test_top_section_keeps_old_open_asks_and_drops_keyless_alerts_after_an_hour(env):
    p = make(env)
    from ttp.alerts import needs_you
    now = time.time()
    old = p.db.post("out", "Old question?", kind="ask", severity="high")
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now - 30 * 86400, old))
    for i in range(310):   # many alerts must not push the ask out
        p.db.post("out", f"noise {i}", kind="alert", severity="low")
    stale = p.db.post("out", "Keyless old", kind="alert", severity="high")
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now - 2 * 3600, stale))
    p.db.post("out", "Relabelled", kind="alert_old", severity="high")
    p.db.post("out", "Keyless fresh", kind="alert", severity="high")
    texts = [m["text"] for m in needs_you(p.db, now)]
    assert texts == ["Old question?", "Keyless fresh"], texts
    from ttp.web import health
    assert [a["text"] for a in health(p, p.db, now=now)["asks"]] == ["Old question?"]



def test_a_working_logged_out_probe_releases_the_coordinator_and_queue_before_it_ends(env, monkeypatch):
    """The user logged in and the probe runs for real: waiting for it to end would hold every other
    run (and unanswered messages) for up to the probe's whole run timeout."""
    p = make(env)
    from ttp import alerts
    d, started = _logged_out_daemon(p, monkeypatch)
    d.dispatch()
    assert started == ["small"]
    now = time.time()
    p.db.x("UPDATE alerts SET raised=raised-3600 WHERE key='auth:fake'")   # the logout came first
    # A run from before the logout, still spending, says nothing about the login now.
    p.db.x("INSERT INTO runs(role,provider,started,status,cost_usd) VALUES('worker','fake',?,'running',1.0)",
           (now - 7200,))
    p.db.set_kv("auth_probe:fake", now - 30)
    run = p.db.x("INSERT INTO runs(role,provider,started,status,cost_usd) VALUES('worker','fake',?,'running',0)",
                 (now - 30,))
    p.db.post("in", "I logged in, status?", chat="cli")
    p.db.x("UPDATE messages SET ts=ts-60")
    # Seconds in and nothing spent yet: still the one probe.
    d.sweep_alerts(); d.maybe_coordinate(); d.dispatch()
    assert started == ["small"], started
    # It spends tokens: the login works, everything starts on the same tick.
    p.db.x("UPDATE runs SET cost_usd=0.4 WHERE id=?", (run,))
    d.sweep_alerts(); d.maybe_coordinate(); d.dispatch()
    assert started[:2] == ["small", "coordinator"] and sorted(started[2:]) == ["big", "other"], started
    # Output tokens count too, priced or not; age alone does not.
    p.db.x("UPDATE runs SET cost_usd=0, started=? WHERE id=?", (time.time() + 1, run))
    assert alerts.holds(p.db, "auth:fake", time.time(), time.time() + 3600)
    p.db.x("UPDATE runs SET output_tokens=12 WHERE id=?", (run,))
    assert not alerts.holds(p.db, "auth:fake", time.time(), time.time() + 5)



def test_a_hung_logged_out_probe_holds_the_queue_until_it_shows_spend(env, monkeypatch, tmp_path):
    """A provider CLI that hangs or retries while still logged out must not release the queue just
    by running long: every queued run would then fail once on the logout. Through full ticks."""
    p = make(env)
    from ttp import alerts
    d, started = _logged_out_daemon(p, monkeypatch)
    d.dispatch()
    assert started == ["small"]
    now = time.time()
    p.db.x("UPDATE alerts SET raised=raised-3600 WHERE key='auth:fake'")
    p.db.set_kv("auth_breaker:fake", {**p.db.kv("auth_breaker:fake"), "opened": now - 3600})
    p.db.set_kv("auth_probe:fake", now - 600)
    run_dir = tmp_path / "probe"
    run_dir.mkdir()
    (run_dir / "lease").touch()
    (run_dir / "output.jsonl").write_text(json.dumps({"error": "retrying"}))   # output, but nothing spent
    run = p.db.x("INSERT INTO runs(role,provider,started,status,dir,boot_id) VALUES('worker','fake',?,'running',?,?)",
                 (now - 600, str(run_dir), d.boot))
    p.db.post("in", "status?", chat="cli")
    p.db.x("UPDATE messages SET ts=ts-60")
    for _ in range(3):
        d.tick()
    assert started == ["small"], "a probe hung past the old grace released the queue"
    assert alerts.holds(p.db, "auth:fake", now - 3600, time.time() + 3600)
    assert p.db.one("SELECT cleared FROM alerts WHERE key='auth:fake' ORDER BY id DESC")["cleared"] is None
    # It starts spending: the login works and everything starts on the next tick.
    (run_dir / "output.jsonl").write_text(json.dumps({"_cost": 0.3, "_output_tokens": 40}))
    (run_dir / "lease").touch()
    d._metered.clear()
    d.tick()
    row = p.db.one("SELECT cost_usd, output_tokens FROM runs WHERE id=?", (run,))
    assert (row["cost_usd"], row["output_tokens"]) == (0.3, 40), row
    assert p.db.one("SELECT cleared FROM alerts WHERE key='auth:fake' ORDER BY id DESC")["cleared"]
    assert "coordinator" in started and {"big", "other"} <= set(started), started



def test_boot_check_restores_an_empty_memory_file_and_a_truncated_index(env):
    p = make(env)
    from ttp import alerts
    from ttp.daemon import Daemon, KV_INTEGRITY
    a = p.add_memory("The build needs the release toolchain.", kind="fact")
    p.add_memory("Reviews go before every push.", kind="decision")
    good_entry, good_index = a.read_bytes(), p.memory_index.read_bytes()
    a.write_bytes(b"")                                        # what a cut write leaves
    p.memory_index.write_bytes(good_index[:len(good_index) // 2])
    stray = p.memory_dir / "fact-never-committed.md"
    stray.write_bytes(b"\0" * 64)
    d = Daemon(p.base)
    import resource

    def cpu_s() -> float:
        # CPU time of this process and its reaped children (the check's git calls): a slow check costs
        # more of it, a loaded host only stretches the wall clock.
        return sum(r.ru_utime + r.ru_stime for r in (resource.getrusage(resource.RUSAGE_SELF),
                                                     resource.getrusage(resource.RUSAGE_CHILDREN)))
    t0 = cpu_s()
    d.check_integrity(start=True)
    took = cpu_s() - t0
    assert a.read_bytes() == good_entry
    assert p.memory_index.read_bytes() == good_index
    assert not stray.exists() and (p.state / "damaged" / stray.name).exists()
    res = p.db.kv(KV_INTEGRITY)
    assert res["fsck"] == "ok" and not res["bad"] and len(res["restored"]) == 3, res
    assert took < 1, f"boot check used {took:.2f} s of CPU"   # about 0.07 s on an idle host
    assert p.db.one("SELECT id FROM messages WHERE kind='info' AND text LIKE '%repaired%'")
    assert not p.db.one("SELECT id FROM messages WHERE kind='alert'")
    clean = subprocess.run(["git", "-C", str(p.harness), "status", "--porcelain"], capture_output=True, text=True)
    assert clean.stdout == "", clean.stdout
    # The same boot is not checked again; nothing was left broken.
    at = res["at"]
    d.check_integrity(start=True)
    d.check_integrity()
    assert p.db.kv(KV_INTEGRITY)["at"] == at
    assert not alerts.holds(p.db, "integrity", at, time.time())



def test_boot_check_alerts_once_on_a_change_of_machine_and_clears(env, monkeypatch):
    p = make(env)
    from ttp import alerts
    from ttp.daemon import Daemon, KV_INTEGRITY_HOST
    assert p.raw_config().get("host") == "testhost"
    d = Daemon(p.base)
    d.check_integrity(start=True)
    assert not p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='integrity-host'")
    # The project folder now runs on another machine: one alert, not repeated by a restart.
    monkeypatch.setenv("TTP_HOST", "otherhost")
    d.check_integrity(start=True)
    Daemon(p.base).check_integrity(start=True)
    al = p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='integrity-host'")
    assert len(al) == 1 and "'testhost'" in al[0]["text"] and "'otherhost'" in al[0]["text"], al
    # It tells the coordinator a move re-points no task: open tasks' machine labels are its to fix.
    assert "changes no task labels" in al[0]["text"] and "task_update `resources`" in al[0]["text"], al[0]["text"]
    assert "`continues`" in al[0]["text"], al[0]["text"]
    assert p.db.kv(KV_INTEGRITY_HOST)["now"] == "otherhost"
    assert alerts.holds(p.db, "integrity-host", al[0]["ts"], time.time())
    # Confirmed by setting project.json's host: the hourly re-check clears it.
    p.set_config("host", "otherhost")
    d.check_integrity()   # not an hour yet
    assert p.db.kv(KV_INTEGRITY_HOST)
    monkeypatch.setattr(time, "time", lambda real=time.time: real() + 2 * 3600)
    d.check_integrity()
    assert p.db.kv(KV_INTEGRITY_HOST) is None
    assert not alerts.holds(p.db, "integrity-host", al[0]["ts"], time.time())



def _fake_ssh_g(env, monkeypatch, script: str) -> None:
    """An `ssh` on PATH that runs `script` (sh), so `ssh -G` never reads the user's own config."""
    bindir = env["tmp"] / "fakebin"
    bindir.mkdir(exist_ok=True)
    (bindir / "ssh").write_text("#!/bin/sh\n" + script)
    (bindir / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")


def _host_alerts(p) -> list:
    return p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='integrity-host'")


def test_host_check_takes_a_machines_list_alias_for_this_machine_as_no_move(env, monkeypatch):
    """project.json names a machines-list alias whose hostname is this machine: no alert, and the
    alias is rewritten to this machine's short name."""
    p = make(env)
    from ttp import machines as mm
    from ttp.daemon import Daemon
    _fake_ssh_g(env, monkeypatch, 'echo "hostname $2"\n')   # no ssh config: an alias resolves to itself
    mm.add("box-a", hostname="testhost")
    p.set_config("host", "box-a")
    Daemon(p.base).check_integrity(start=True)
    assert not _host_alerts(p)
    assert p.raw_config()["host"] == "testhost"
    # An alias of the list for another machine is a move.
    mm.add("box-b", hostname="box-b.example")
    p.set_config("host", "box-b")
    Daemon(p.base).check_integrity(start=True)
    assert len(_host_alerts(p)) == 1 and p.raw_config()["host"] == "box-b"


def test_host_check_takes_the_fqdn_for_the_short_name(env, monkeypatch):
    p = make(env)
    from ttp import integrity
    monkeypatch.delenv("TTP_HOST")
    monkeypatch.setattr(socket, "gethostname", lambda: "box-a")
    monkeypatch.setattr(socket, "getfqdn", lambda *a: "box-a.example")
    _fake_ssh_g(env, monkeypatch, 'echo "hostname $2"\n')
    for stored in ("box-a.example", "BOX-A", "box-a"):
        p.set_config("host", stored)
        assert integrity.host_change(p) is None, stored
        assert p.raw_config()["host"] == "box-a"
    p.set_config("host", "box-b.example")
    assert integrity.host_change(p) == {"was": "box-b.example", "now": "box-a"}


def test_host_check_follows_ssh_aliases_and_falls_back_when_ssh_cannot_say(env, monkeypatch):
    p = make(env)
    from ttp import integrity, machines as mm
    from ttp.daemon import Daemon
    # `ssh -G` resolves the workstation's alias for this box to this machine: no move.
    _fake_ssh_g(env, monkeypatch, '[ "$2" = box-a-alias ] && echo "hostname testhost" || echo "hostname $2"\n')
    p.set_config("host", "box-a-alias")
    assert integrity.host_change(p) is None and p.raw_config()["host"] == "testhost"
    # An ssh alias for another machine still alerts.
    p.set_config("host", "box-b-alias")
    _fake_ssh_g(env, monkeypatch, 'echo "hostname box-b.example"\n')
    Daemon(p.base).check_integrity(start=True)
    assert len(_host_alerts(p)) == 1
    # ssh fails or times out: the plain compare decides (another name alerts, this one does not).
    _fake_ssh_g(env, monkeypatch, 'exit 255\n')
    p.set_config("host", "box-a-alias")
    assert integrity.host_change(p) == {"was": "box-a-alias", "now": "testhost"}

    def timeout(alias):
        raise subprocess.TimeoutExpired(["ssh", "-G", alias], 10)
    monkeypatch.setattr(mm, "ssh_hostname", timeout)
    assert integrity.host_change(p) == {"was": "box-a-alias", "now": "testhost"}
    p.set_config("host", "testhost")
    assert integrity.host_change(p) is None


def test_adopt_stores_this_machines_name_for_a_local_alias(env, monkeypatch):
    from ttp import cli, machines as mm
    from ttp.project import load_registry
    _fake_ssh_g(env, monkeypatch, '[ "$2" = box-a-alias ] && echo "hostname testhost" || echo "hostname $2"\n')
    mm.add("box-a", hostname="testhost")
    for given in ("box-a", "box-a-alias", "testhost"):
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["adopt", "demo", "--host", given, "--dir", "/srv/demo"])
        assert load_registry()["projects"]["demo"]["host"] == "testhost", given
    # Another machine keeps the name it was given.
    with contextlib.redirect_stdout(io.StringIO()):
        cli.main(["adopt", "demo", "--host", "box-b", "--dir", "/srv/demo"])
    assert load_registry()["projects"]["demo"]["host"] == "box-b"


def test_boot_check_flags_an_empty_clone_under_a_kept_worktree(env):
    p = make(env)
    from ttp import alerts, integrity
    from ttp.daemon import Daemon, KV_INTEGRITY
    repo = env["tmp"] / "code"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@x"})
    done = p.db.add_task("old", "s", kind="code", tier="light", origin="user")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (done,))
    wt = p.worktrees / f"t{done}"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(wt)], check=True)
    d = Daemon(p.base)
    d.check_integrity(start=True)
    assert p.db.kv(KV_INTEGRITY)["clones"] == []
    # The clone comes back without its .git (a copy that left it out): a finished task's kept worktree flags it.
    (repo / ".git").rename(env["tmp"] / "saved-git")
    p.db.set_kv(KV_INTEGRITY, {**p.db.kv(KV_INTEGRITY), "boot": "an earlier boot"})   # the start after a reboot
    d.check_integrity(start=True)
    res = p.db.kv(KV_INTEGRITY)
    assert res["clones"] == [{"repo": str(repo.resolve()), "tasks": [done], "empty": True}], res
    al = p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='integrity'")
    assert len(al) == 1 and "no .git directory" in al[0]["text"] and f"#{done}" in al[0]["text"], al
    assert alerts.holds(p.db, "integrity", al[0]["ts"], time.time())
    assert "no .git" in integrity.problem_text(res)
    # Restored: the next start checks again and the alert clears.
    (env["tmp"] / "saved-git").rename(repo / ".git")
    d.check_integrity(start=True)
    assert p.db.kv(KV_INTEGRITY)["clones"] == []
    assert not alerts.holds(p.db, "integrity", al[0]["ts"], time.time())



def test_boot_check_alerts_once_on_what_it_cannot_repair_and_clears(env, monkeypatch):
    p = make(env)
    from ttp import alerts, integrity
    from ttp.daemon import Daemon, KV_INTEGRITY
    p.add_memory("A fact.")
    blob = subprocess.run(["git", "-C", str(p.harness), "rev-parse", "HEAD:MEMORY.md"], capture_output=True,
                          text=True).stdout.strip()
    obj = p.harness / ".git" / "objects" / blob[:2] / blob[2:]
    obj.rename(obj.with_name("gone"))
    tid = p.db.add_task("code", "s", kind="code", tier="light", origin="user")
    wt = p.worktrees / f"t{tid}"
    wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {env['tmp'] / 'nowhere'}\n")
    fscked = []
    real = integrity._git
    monkeypatch.setattr(integrity, "_git", lambda cwd, *a, **kw: (fscked.append(cwd) if a[0] == "fsck" else None)
                        or real(cwd, *a, **kw))
    d = Daemon(p.base)
    d.check_integrity(start=True)
    res = p.db.kv(KV_INTEGRITY)
    assert res["fsck"] == "failed" and res["bad"] and res["worktrees"][0]["task"] == tid, res
    assert fscked == [p.harness], "only the harness is fsck'd, never a code repository"
    al = p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='integrity'")
    assert len(al) == 1 and f"task #{tid}" in al[0]["text"]
    assert alerts.holds(p.db, "integrity", al[0]["ts"], time.time())
    # Repaired by hand: the next start checks again and the alert clears.
    obj.with_name("gone").rename(obj)
    (wt / ".git").unlink()
    wt.rmdir()
    d.check_integrity(start=True)
    assert not alerts.holds(p.db, "integrity", al[0]["ts"], time.time())
    assert len(p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='integrity'")) == 1



def test_pr_watch_records_a_pr_the_user_took_out_of_draft_as_their_approval(env, monkeypatch):
    """The user and the harness share one GitHub account. A PR that leaves draft with no run's gh call
    behind it was the user's own doing: it is recorded as their approval, with one low feed line and
    no high alert, and nothing on the PR is changed."""
    from ttp import alerts, coordinator as coord, prguard, watchers
    from ttp.daemon import Daemon
    p = make(env)
    old, new = "https://github.com/acme/widgets/pull/3", "https://github.com/acme/widgets/pull/7"
    for n, url in ((1, old), (2, new)):
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               (f"t{n}", "code", "done", url, time.time()))
    state = {old: {"isDraft": False}, new: {"isDraft": True}}
    monkeypatch.setattr(watchers, "_gh", lambda args, cwd: None if args[0] == "api" else
                        {"url": args[2], "state": "OPEN", "title": "t", "headRefOid": HEAD, **state[args[2]]})
    # PRs out of draft before this check existed are not flagged.
    p.db.set_kv("pr_signatures", {old: {"state": "OPEN", "draft": False}})
    d = Daemon(p.base)

    def alerting():
        return [m["text"] for m in p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref LIKE 'pr-ready:%'")
                if alerts.active(p.db, m["ref"], m["ts"], time.time())]

    watchers.watch_prs(d)
    assert alerting() == [] and not p.db.q("SELECT id FROM events WHERE kind LIKE 'pr_%ready%'")
    # A run's call on another PR long before #7 was last seen in draft says nothing about #7.
    _run_tried(p, "acme/widgets#8")
    _run_tried(p, "acme/widgets#7", ago=watchers.DAY)
    state[new]["isDraft"] = False      # the user took #7 out of draft on GitHub
    watchers.watch_prs(d)
    watchers.watch_prs(d)
    assert alerting() == [] and p.db.kv(prguard.UNAPPROVED_KEY) == {}
    assert not p.db.q("SELECT id FROM events WHERE kind='pr_unapproved_ready'")
    ev = p.db.q("SELECT text, severity, status FROM events WHERE kind='pr_ready_by_user'")
    assert len(ev) == 1 and new in ev[0]["text"] and ev[0]["severity"] == "low" and ev[0]["status"] == "handled"
    rec = p.db.kv(prguard.APPROVALS_KEY)["acme/widgets#7"]
    assert rec["channel"] == prguard.GITHUB and rec["head"] == HEAD and rec["spent"], rec
    # It is the user's approval for that time only: a run still may not mark it ready with it...
    assert prguard.approved(p.db, "acme/widgets#7") and not prguard.may_ready(p.db, "acme/widgets#7")
    # ...and back in draft it is gone, so leaving draft again is judged afresh.
    state[new]["isDraft"] = True
    watchers.watch_prs(d)
    assert "acme/widgets#7" not in (p.db.kv(prguard.APPROVALS_KEY) or {})
    state[old]["isDraft"] = True
    watchers.watch_prs(d)
    state[old]["isDraft"] = False      # #3 was grandfathered only until it went back to draft
    _run_tried(p, "acme/widgets#3")
    watchers.watch_prs(d)
    assert set(p.db.kv(prguard.UNAPPROVED_KEY)) == {"acme/widgets#3"}



def test_pr_watch_blames_no_run_for_a_refused_call_and_the_read_guard_names_no_draft_rule(env, monkeypatch):
    """A refused gh call never wrote: a PR that left draft with only refused calls behind it is the user's
    approval. The refusal of a gh call not by its name says every call, reads included, goes through the
    harness's gh, not that the call would take a PR out of draft."""
    from ttp import hook, prguard, watchers
    from ttp.daemon import Daemon
    p = make(env)
    url = "https://github.com/acme/widgets/pull/7"
    p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)", ("t", "code", "done", url, time.time()))
    draft = {url: True}
    monkeypatch.setattr(watchers, "_gh", lambda args, cwd: None if args[0] == "api" else
                        {"url": args[2], "state": "OPEN", "title": "t", "headRefOid": HEAD, "isDraft": draft[args[2]]})
    p.db.set_kv("pr_signatures", {})
    d = Daemon(p.base)
    watchers.watch_prs(d)
    _run_tried(p, "acme/widgets#7", refused=True)
    draft[url] = False
    watchers.watch_prs(d)
    assert p.db.kv(prguard.UNAPPROVED_KEY) == {} and not p.db.q("SELECT id FROM events WHERE kind='pr_unapproved_ready'")
    assert len(p.db.q("SELECT id FROM events WHERE kind='pr_ready_by_user'")) == 1
    why = hook.draft_bypass("/usr/bin/gh api repos/acme/widgets/pulls/7")   # a read, by a path
    assert why and "reads included" in why and "leaves draft" not in why


def test_pr_watch_alerts_when_a_run_took_a_pr_out_of_draft(env, monkeypatch):
    """A PR left draft without approval and the runs' gh log shows a run marking it ready (or
    requesting reviewers, or a call whose PR it could not tell): a high alert names the run, the
    coordinator hears it once, and the PR is not put back in draft."""
    from ttp import alerts, coordinator as coord, prguard, watchers
    from ttp.daemon import Daemon
    p = make(env)
    urls = {n: f"https://github.com/acme/widgets/pull/{n}" for n in (7, 8, 9)}
    for url in urls.values():
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    draft = {url: True for url in urls.values()}
    monkeypatch.setattr(watchers, "_gh", lambda args, cwd: None if args[0] == "api" else
                        {"url": args[2], "state": "OPEN", "title": "t", "headRefOid": HEAD, "isDraft": draft[args[2]]})
    p.db.set_kv("pr_signatures", {})
    d = Daemon(p.base)

    def alerting():
        return sorted((m["ref"], m["text"]) for m in p.db.q("SELECT * FROM messages WHERE kind='alert' "
                                                           "AND ref LIKE 'pr-ready:%'")
                      if alerts.active(p.db, m["ref"], m["ts"], time.time()))

    watchers.watch_prs(d)
    _run_tried(p, "acme/widgets#7", run="41", task="5")                       # a call that ran
    _run_tried(p, "acme/widgets#8", action="reviewers", refused=False, run="42", task="6")
    _run_tried(p, None, run="43", task="6")                                   # its PR could not be identified
    for url in urls.values():
        draft[url] = False
    watchers.watch_prs(d)
    watchers.watch_prs(d)
    shown = alerting()
    assert [r for r, _ in shown] == [f"pr-ready:acme/widgets#{n}" for n in (7, 8, 9)]
    assert "run 41 of task #5 marked it ready" in shown[0][1] and "gh exited 0" in shown[0][1]
    assert "run 42 of task #6 requested reviewers" in shown[1][1] and "run 43" in shown[2][1]
    assert all("Nothing on the PR was changed" in t for _, t in shown)
    ev = p.db.q("SELECT text, severity, status FROM events WHERE kind='pr_unapproved_ready' ORDER BY id")
    assert len(ev) == 3 and all(e["severity"] == "high" and e["status"] == "queued" for e in ev), "told once each"
    assert "run 41" in ev[0]["text"] and "never will" in ev[0]["text"]
    assert not p.db.q("SELECT id FROM events WHERE kind='pr_ready_by_user'")
    assert not (p.db.kv(prguard.APPROVALS_KEY) or {}), "a run's doing is never the user's approval"
    # The user approves #7 after the fact: its alert clears at once.
    said = p.db.post("in", f"yes, {urls[7]} can stay ready", chat="web", provenance="web-session")
    assert coord.apply(p, [{"type": "pr_approve", "id": said, "text": urls[7], "quote": "can stay ready"}]) == []
    assert [r for r, _ in alerting()] == ["pr-ready:acme/widgets#8", "pr-ready:acme/widgets#9"]
    alerts.sweep(p.db)
    assert p.db.one("SELECT cleared FROM alerts WHERE key='pr-ready:acme/widgets#7'")["cleared"]
    # The user puts #8 back in draft themselves: its flag goes.
    draft[urls[8]] = True
    watchers.watch_prs(d)
    assert set(p.db.kv(prguard.UNAPPROVED_KEY)) == {"acme/widgets#9"}



def test_pr_watch_drops_flags_for_cancelled_tasks_and_prs_it_cannot_read(env, monkeypatch):
    """A flagged PR whose task was cancelled, or that gh has not been able to read for a day, no longer
    holds its high alert."""
    from ttp import alerts, prguard, watchers
    from ttp.daemon import Daemon
    p = make(env)
    a, b = "https://github.com/acme/widgets/pull/7", "https://github.com/acme/widgets/pull/8"
    ids = [p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
                  ("t", "code", "done", url, time.time())) for url in (a, b)]
    readable = {a: True, b: True}
    monkeypatch.setattr(watchers, "_gh", lambda args, cwd: None if args[0] == "api" or not readable[args[2]] else
                        {"url": args[2], "state": "OPEN", "title": "t", "isDraft": False})
    p.db.set_kv("pr_signatures", {})
    _run_tried(p, "acme/widgets#7")
    _run_tried(p, "acme/widgets#8")
    d = Daemon(p.base)

    def alerting():
        return sorted(m["ref"] for m in p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref LIKE 'pr-ready:%'")
                      if alerts.active(p.db, m["ref"], m["ts"], time.time()))

    watchers.watch_prs(d)
    assert alerting() == ["pr-ready:acme/widgets#7", "pr-ready:acme/widgets#8"]
    # #7's task is cancelled: its flag goes on the next pass.
    p.db.x("UPDATE tasks SET status='cancelled' WHERE id=?", (ids[0],))
    # gh cannot read #8: the flag stays for a day, then goes.
    readable[b] = False
    watchers.watch_prs(d)
    assert set(p.db.kv(prguard.UNAPPROVED_KEY)) == {"acme/widgets#8"}
    assert alerting() == ["pr-ready:acme/widgets#8"]
    flags = p.db.kv(prguard.UNAPPROVED_KEY)
    flags["acme/widgets#8"]["seen"] -= watchers.DAY + 1
    p.db.set_kv(prguard.UNAPPROVED_KEY, flags)
    watchers.watch_prs(d)
    assert p.db.kv(prguard.UNAPPROVED_KEY) == {} and alerting() == []



def test_health_counts_a_command_watcher_naming_a_pr_or_its_repo_as_pr_coverage(env):
    """A project that may keep no gh login on its host watches its open PRs with its own command watcher:
    one naming the PR, or its repo beside a PR word, covers it (report-only), so health never lists those
    PRs as missing forever. A watcher naming only another repo, or the repo without any PR word, does not."""
    from ttp import responsibilities
    p = make(env)
    p.db.x("DELETE FROM schedules WHERE kind='watcher'")
    urls = ["https://github.com/example-org/widgets/pull/7", "https://github.com/example-org/gadgets/pull/3",
            "https://github.com/example-org/other/pull/5"]
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))

    def pr_items():
        return {i["name"]: i for i in responsibilities.inventory(p) if i["kind"] == "pr"}
    assert all(not i["covered_by"] for i in pr_items().values())
    for name, cmd in (("one-pr", "bin/pr_state.sh example-org/widgets#7"),
                      ("repo-prs", "curl -s https://api.github.com/repos/example-org/gadgets/pulls"),
                      ("repo-ci", "bin/ci_state.sh example-org/other/actions"),
                      ("near-miss", "gh pr list -R example-org/other-fork")):
        p.db.x("INSERT INTO schedules(name,kind,every_s,enabled,payload) VALUES(?,'command',600,1,?)",
               (name, json.dumps({"command": cmd})))
    items = pr_items()
    assert items[urls[0]]["covered_by"] == ["one-pr"] and items[urls[0]].get("report_only")
    assert items[urls[1]]["covered_by"] == ["repo-prs"] and items[urls[1]].get("report_only")
    assert items[urls[2]]["covered_by"] == [], items[urls[2]]
    p.db.x("INSERT INTO schedules(name,kind,every_s,enabled,payload) VALUES('prs','watcher',600,1,'{}')")
    assert all(i["covered_by"] == ["builtin: PR watcher prs"] for i in pr_items().values())


def test_health_counts_a_heal_check_naming_a_pr_or_its_repo_as_pr_coverage(env):
    """A heal check covers an open PR by the same match as a command watcher (the PR, or its repo beside a
    PR word), and is no report-only cover; a heal check naming only another repo leaves its PR missing, and
    the digest's coverage line then says how to name a PR."""
    from ttp import responsibilities
    p = make(env)
    p.db.x("DELETE FROM schedules WHERE kind='watcher'")
    urls = ["https://github.com/example-org/widgets/pull/7", "https://github.com/example-org/gadgets/pull/3"]
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    for name, heal in (("widgets-pr", {"check": "bin/pr_ok.sh example-org/widgets#7", "fix": "bin/pr_fix.sh"}),
                       ("other-ci", {"check": "bin/ci_ok.sh example-org/gadgets/actions", "fix": "true"})):
        p.db.x("INSERT INTO schedules(name,kind,every_s,enabled,payload) VALUES(?,'command',600,1,?)",
               (name, json.dumps({"heal": heal})))
    items = {i["name"]: i for i in responsibilities.inventory(p) if i["kind"] == "pr"}
    assert items[urls[0]]["covered_by"] == ["widgets-pr"] and not items[urls[0]].get("report_only"), items
    assert items[urls[1]]["covered_by"] == [], items[urls[1]]
    responsibilities.refresh(p)
    told = responsibilities.digest_lines(p.db)
    assert told and "pr " + urls[1] in told[0] and responsibilities.PR_HINT in told[0], told


def test_pr_watch_reads_only_real_pr_urls_and_a_hand_off_stores_no_other(env, monkeypatch):
    """Only a /pull/<n> URL or owner/repo#N is watched and counted as a PR: 'none', a branch tree URL or
    an empty value never gets a signature, so it is skipped before any gh call, not re-read every run.
    A hand-off's `pr` that is no PR URL leaves pr_url empty; its text stays in the hand-off record."""
    from ttp import prguard, responsibilities, watchers
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    good = ["https://github.com/example-org/example-repo/pull/7", "example-org/example-repo#8"]
    bad = ["none", "https://github.com/example-org/example-repo/tree/feature-x", "", " ",
           "see https://github.com/example-org/example-repo/pull/9", "example-org/example-repo#9 and more"]
    for url in good + bad:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    assert not [u for u in bad if prguard.is_pr(u)] and all(prguard.is_pr(u) for u in good)
    viewed = []

    def gh(args, cwd):
        if args[0] == "api":
            return None
        viewed.append(args[2])
        return {"url": args[2], "state": "OPEN", "title": "t", "isDraft": True, "headRefOid": HEAD}
    monkeypatch.setattr(watchers, "_gh", gh)
    p.db.set_kv("pr_signatures", {})
    rows = watchers._pr_rows(p.db)
    assert sorted(t["pr_url"] for t in watchers._one_per_pr(rows, {})) == sorted(good)
    d = Daemon(p.base)
    for _ in range(2):
        watchers.watch_prs(d)
    assert viewed and set(viewed) <= set(good), viewed
    assert sorted(i["name"] for i in responsibilities.inventory(p) if i["kind"] == "pr") == sorted(good)
    for pr in ("none", "https://github.com/example-org/example-repo/tree/feature-x"):
        tid = p.db.add_task("h", "spec", kind="code", tier="light", origin="coordinator")
        p.db.update_task(tid, status="running")
        run_dir = env["tmp"] / f"run-nonpr-{tid}"
        run_dir.mkdir()
        (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "ok", "pr": pr}))
        d._finish_worker({"task": tid}, Usage(cost_usd=0.1), "ok", run_dir)
        task = p.db.task(tid)
        assert not task["pr_url"] and json.loads(task["result"])["pr"] == pr
    assert len(watchers._pr_rows(p.db)) == len(good)


def test_pr_watch_stops_at_its_deadline_keeps_what_it_read_and_resumes_there(env, monkeypatch):
    """Slow gh calls: a builtin run stops at its total deadline, keeps the PRs it read, reports one error
    that it was cut short (one issue however many runs are cut), and the next run starts at the PR it
    did not reach. A whole run closes the error."""
    from ttp import screen as scr, watchers
    from ttp.daemon import Daemon
    p = make(env)
    urls = [f"https://github.com/acme/widgets/pull/{n}" for n in range(1, 6)]
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    clock, step, viewed = [1000.0], [30.0], []
    monkeypatch.setattr(watchers, "_now", lambda: clock[0])

    def slow_gh(args, cwd):
        clock[0] += step[0]   # each call takes `step` seconds
        if args[0] == "api":
            return None
        viewed.append(args[2])
        return {"url": args[2], "state": "OPEN", "title": "t", "isDraft": True, "headRefOid": HEAD}
    monkeypatch.setattr(watchers, "_gh", slow_gh)
    d = Daemon(p.base)
    errors = lambda: p.db.q("SELECT status, count FROM issues WHERE source=?",
                            (scr.error_source("watcher:prs"),))
    one = {"deadline_s": 90, "pr_workers": 1}   # one PR at a time: the fake clock is shared
    status = watchers.run_builtin(d, "prs", one)
    # Two PRs (a view and a GraphQL read each) take 120 s: the third is not started.
    assert status.startswith("cut short (2 of 5 PRs read"), status
    assert viewed == urls[:2] and set(p.db.kv("pr_signatures")) == set(urls[:2])
    assert [e["status"] for e in errors()] == ["open"]
    status = watchers.run_builtin(d, "prs", one)
    assert status.startswith("cut short") and viewed[2:] == urls[2:4]
    assert [e["status"] for e in errors()] == ["open"], "a second cut run is the same error"
    step[0] = 0.0
    assert watchers.run_builtin(d, "prs", one).startswith("ok (5 PRs")
    assert viewed[4:] == [urls[4], *urls[:4]], "it starts at the PR the cut run did not reach"
    assert [e["status"] for e in errors()] == ["fixed"]


def test_a_blind_pr_watch_run_does_not_close_its_cut_short_error(env, monkeypatch):
    """A run that read no PR (each answered with an error) is no whole run: an open cut-short error stays
    open until a run reads them all."""
    from ttp import screen as scr, watchers
    from ttp.daemon import Daemon
    p = make(env)
    for n in (1, 2):
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", f"https://github.com/acme/widgets/pull/{n}", time.time()))
    clock, step, blind = [1000.0], [30.0], [False]
    monkeypatch.setattr(watchers, "_now", lambda: clock[0])

    def slow_gh(args, cwd):
        clock[0] += step[0]
        if args[0] == "api" or blind[0]:
            return None
        return {"url": args[2], "state": "OPEN", "title": "t", "isDraft": True, "headRefOid": HEAD}
    monkeypatch.setattr(watchers, "_gh", slow_gh)
    d = Daemon(p.base)
    errors = lambda: [e["status"] for e in p.db.q("SELECT status FROM issues WHERE source=?",
                                                  (scr.error_source("watcher:prs"),))]
    one = {"deadline_s": 50, "pr_workers": 1}
    assert watchers.run_builtin(d, "prs", one).startswith("cut short (1 of 2") and errors() == ["open"]
    step[0], blind[0] = 0.0, True
    assert watchers.run_builtin(d, "prs", one).startswith("error: blind: none of 2 PRs read")
    assert errors() == ["open"]
    blind[0] = False
    assert watchers.run_builtin(d, "prs", one).startswith("ok (2 PRs") and errors() == ["fixed"]


def test_a_hanging_gh_call_is_killed_at_the_watchers_deadline(env, monkeypatch, tmp_path):
    """A gh that never answers holds a builtin run no longer than its deadline, whatever its per-call
    timeout, and a run that read none reports itself blind (an error), never ok."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p = make(env)
    for n in (1, 2, 3):
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", f"https://github.com/acme/widgets/pull/{n}", time.time()))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "gh").write_text("#!/bin/sh\nexec sleep 30\n")
    (bindir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    d = Daemon(p.base)
    t0 = time.monotonic()
    status = watchers.run_builtin(d, "prs", {"deadline_s": 1.5, "gh_timeout_s": 20})
    assert time.monotonic() - t0 < 6, "the tick stays bounded by the deadline"
    assert status.startswith("error: blind: none of 3 PRs read"), status


def test_builtin_watcher_bounds_come_from_the_payload_then_the_config_and_are_capped(env):
    from ttp import watchers
    from ttp.daemon import Daemon
    d = Daemon(make(env).base)
    assert watchers.bounds(d, {}) == (watchers.DEADLINE_S, watchers.GH_TIMEOUT_S)
    d.cfg = {**d.cfg, "watchers": {"deadline_s": 50, "gh_timeout_s": 10}}
    assert watchers.bounds(d, {}) == (50, 10)
    assert watchers.bounds(d, {"deadline_s": 5}) == (5, 5), "a call never outlasts the deadline"
    assert watchers.bounds(d, {"deadline_s": 10_000, "gh_timeout_s": "x"}) == (watchers.DEADLINE_MAX_S, 10)


HANGING_GH = r'''#!/bin/sh
# Fake gh: PR numbers listed in $HANG hang (a child of their own too), the rest answer at once with
# failing CI and no review comments.
for n in $HANG; do
  case "$*" in
    *"pull/$n "*|*"pull/$n") sleep 60 & echo $! >> "$PIDS"; echo $$ >> "$PIDS"; wait; exit 1 ;;
  esac
done
case "$1" in
  api) echo '{"data":{"repository":{"pullRequest":{"comments":{"nodes":[]},"reviews":{"nodes":[]},"reviewThreads":{"nodes":[]}}}}}' ;;
  pr) printf '{"url":"%s","state":"OPEN","isDraft":true,"title":"t","headRefOid":"abc","statusCheckRollup":[{"name":"build","conclusion":"FAILURE","status":"COMPLETED"}]}\n' "$3" ;;
  *) exit 1 ;;
esac
'''


def _fake_gh_prs(env, monkeypatch, tmp_path, n: int, hang: str):
    """n PR tasks on a made-up repo, and the fake gh on PATH; returns (project, urls, pids file)."""
    p = make(env)
    urls = [f"https://github.com/acme/widgets/pull/{i}" for i in range(1, n + 1)]
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "gh").write_text(HANGING_GH)
    (bindir / "gh").chmod(0o755)
    pids = tmp_path / "pids"
    pids.write_text("")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HANG", hang)
    monkeypatch.setenv("PIDS", str(pids))
    return p, urls, pids


def _all_gone(pids) -> bool:
    """Every pid the fake gh wrote is gone (a zombie waiting for its reaper counts as gone)."""
    for _ in range(40):
        left = []
        for pid in {int(x) for x in pids.read_text().split()}:
            try:
                with open(f"/proc/{pid}/stat") as f:
                    state = f.read().rsplit(")", 1)[1].split()[0]
            except OSError:
                continue
            if state != "Z":
                left.append(pid)
        if not left:
            return True
        time.sleep(0.05)
    return False


def test_pr_watch_reads_prs_in_parallel_and_a_hung_one_times_out_alone(env, monkeypatch, tmp_path):
    """Each PR's gh reads run in their own process groups, several at once, within a per-PR timeout:
    a hung PR times out, is reported not checked, and leaves no process; the others still report."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p, urls, pids = _fake_gh_prs(env, monkeypatch, tmp_path, 3, "2")
    d = Daemon(p.base)
    t0 = time.monotonic()
    status = watchers.run_builtin(d, "prs", {"deadline_s": 30, "gh_timeout_s": 20, "pr_timeout_s": 1.5,
                                             "pr_workers": 2})
    assert time.monotonic() - t0 < 6, "the hung PR is cut at its own timeout, not the deadline"
    assert "acme/widgets#2 (1.5 s per-PR timeout)" in status and status.startswith("cut short (2 of 3"), status
    found = {r["task"] for r in p.db.q("SELECT task FROM events WHERE kind='pr_findings'")}
    ids = {r["pr_url"]: r["id"] for r in p.db.q("SELECT id, pr_url FROM tasks")}
    assert found == {ids[urls[0]], ids[urls[2]]}
    assert pids.read_text().split(), "the fake gh hung"
    assert _all_gone(pids), "the hung gh and its child were killed with their group"


def test_pr_watch_honours_the_schedules_deadline_up_to_its_ceiling(env):
    from ttp import watchers
    from ttp.daemon import Daemon, SCHEDULE_GRACE_S
    d = Daemon(make(env).base)
    assert watchers.bounds(d, {"deadline_s": 1000}) == (1000, watchers.GH_TIMEOUT_S)
    assert watchers.bounds(d, {"deadline_s": 10_000})[0] == watchers.DEADLINE_MAX_S == 1800
    s = {"name": "prs", "kind": "watcher"}
    assert d._schedule_timeout(s, {"builtin": "prs", "deadline_s": 1000}) == 1000 + SCHEDULE_GRACE_S
    assert watchers.pr_bounds(d, {}) == (watchers.PR_WORKERS, watchers.PR_TIMEOUT_S)
    assert watchers.pr_bounds(d, {"pr_workers": 999, "pr_timeout_s": 5}) == (watchers.PR_WORKERS_MAX, 5)


def test_pr_watch_rotates_so_a_hung_pr_cannot_starve_the_rest(env, monkeypatch):
    """A PR that outlasts the whole deadline does not hold the next runs: it counts as checked (timed
    out) and waits behind the others, so every PR is read within a bounded number of runs, from the
    durable record a new daemon reads too."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p = make(env)
    urls = [f"https://github.com/acme/widgets/pull/{n}" for n in range(1, 7)]
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    clock, viewed = [1000.0], []
    monkeypatch.setattr(watchers, "_now", lambda: clock[0])

    def gh(args, cwd):
        if args[0] == "api":
            clock[0] += 10
            return None
        viewed.append(args[2])
        if args[2] == urls[0]:
            clock[0] += 100   # hangs past its own timeout and the run's deadline
            return None
        clock[0] += 10
        return {"url": args[2], "state": "OPEN", "title": "t", "isDraft": True, "headRefOid": HEAD}
    monkeypatch.setattr(watchers, "_gh", gh)
    one = {"deadline_s": 90, "pr_workers": 1, "pr_timeout_s": 40}
    for _ in range(3):
        watchers.run_builtin(Daemon(p.base), "prs", one)
    assert viewed[0] == urls[0] and viewed[1] != urls[0], "the hung PR does not go first again"
    assert set(viewed[:viewed.index(urls[0], 1)]) == set(urls), "every PR read before the hung one's next turn"
    assert set(p.db.kv(watchers.PR_TRIED_KEY)) == set(urls)


def test_pr_watch_stops_reading_merged_and_closed_prs(env, monkeypatch):
    from ttp import watchers
    from ttp.daemon import Daemon
    p = make(env)
    urls = [f"https://github.com/acme/widgets/pull/{n}" for n in (1, 2, 3)]
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    state = {u: "OPEN" for u in urls}
    calls = []

    def gh(args, cwd):
        calls.append(args[2] if args[0] == "pr" else args[-1])
        if args[0] == "api":
            return None
        return {"url": args[2], "state": state[args[2]], "title": "t", "isDraft": True, "headRefOid": HEAD}
    monkeypatch.setattr(watchers, "_gh", gh)
    d = Daemon(p.base)
    watchers.watch_prs(d)
    state[urls[1]], state[urls[2]] = "MERGED", "CLOSED"
    watchers.watch_prs(d)
    assert p.db.one("SELECT COUNT(*) n FROM events WHERE kind='pr_changed' AND text LIKE '%MERGED%'")["n"] == 1
    calls.clear()
    assert watchers.watch_prs(d).startswith("ok (1 PRs")
    assert [c for c in calls if "/contents/" not in c and "/files?" not in c] == \
        [urls[0], "number=1"], "merged and closed PRs are not read again"
    assert not [c for c in calls if "/pull/2" in c or "/pull/3" in c]


def test_pr_watch_logs_each_gh_calls_duration_and_what_a_cut_run_skipped(env, monkeypatch):
    from ttp import screen as scr, watchers
    from ttp.daemon import Daemon
    p = make(env)
    urls = [f"https://github.com/acme/widgets/pull/{n}" for n in (1, 2, 3)]
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))
    clock = [1000.0]
    monkeypatch.setattr(watchers, "_now", lambda: clock[0])

    def gh(args, cwd):
        clock[0] += 7 if args[0] == "pr" else 3
        return None if args[0] == "api" else {"url": args[2], "state": "OPEN", "title": "t", "isDraft": True}
    monkeypatch.setattr(watchers, "_gh", gh)
    d = Daemon(p.base)
    status = watchers.run_builtin(d, "prs", {"deadline_s": 15, "pr_workers": 1})
    assert status.startswith("cut short (2 of 3 PRs read"), status
    assert "acme/widgets#2 (deadline: findings not read)" in status
    assert "acme/widgets#3 (deadline: not started)" in status
    line = [x for x in (p.logs / "daemon.log").read_text().splitlines() if "pr-watch:" in x][-1]
    assert "acme/widgets#1 view 7.0 s, graphql 3.0 s (no answer)" in line and "acme/widgets#2 view 7.0 s" in line
    assert "not checked: acme/widgets#2 (deadline: findings not read); acme/widgets#3 (deadline: not started)" in line
    issue = p.db.one("SELECT * FROM issues WHERE source=?", (scr.error_source("watcher:prs"),))
    assert issue is not None and issue["status"] == "open" and "cut short" in issue["title"], "never silent"


def _pr_tasks(p, urls):
    for url in urls:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", url, time.time()))


EMPTY_BOT_DATA = {"data": {"repository": {"pullRequest": {"comments": {"nodes": []}, "reviews": {"nodes": []},
                                                          "reviewThreads": {"nodes": []}}}}}


def test_pr_watch_reads_and_lists_a_pr_several_tasks_name_once(env, monkeypatch):
    """A PR named by many tasks (a hand-off's `pr` sets each one's pr_url) is read once per run, and a
    run cut short names it once in its not-checked list, with the count of PRs left unchecked."""
    from ttp import prguard, watchers
    from ttp.daemon import Daemon
    p = make(env)
    base = "https://github.com/example-org/example-repo/pull/"
    _pr_tasks(p, [base + "1", *[base + "2"] * 10, base + "2/files", base + "2#issuecomment-1", base + "3"])
    clock, step, viewed = [1000.0], [10.0], []
    monkeypatch.setattr(watchers, "_now", lambda: clock[0])

    def gh(args, cwd):
        if args[0] == "api":
            return EMPTY_BOT_DATA
        clock[0] += step[0]
        viewed.append(prguard.pr_key(args[2]))
        return {"url": base + args[2].split("/pull/")[1][:1], "state": "OPEN", "title": "t", "isDraft": True,
                "headRefOid": HEAD}
    monkeypatch.setattr(watchers, "_gh", gh)
    one = {"deadline_s": 15, "pr_workers": 1}
    status = watchers.run_builtin(Daemon(p.base), "prs", one)
    assert status.startswith("cut short (2 of 3 PRs read") and "2 not checked:" in status, status
    assert status.count("example-org/example-repo#2 ") == 1 and status.count("example-org/example-repo#3 ") == 1
    assert viewed == ["example-org/example-repo#1", "example-org/example-repo#2"]
    step[0], viewed[:] = 0.0, []
    assert watchers.run_builtin(Daemon(p.base), "prs", one).startswith("ok (3 PRs"), "three PRs, not 13"
    assert sorted(viewed) == [f"example-org/example-repo#{n}" for n in (1, 2, 3)], "each PR fetched once"


def test_pr_watch_two_runs_check_every_pr_when_one_run_cannot(env, monkeypatch):
    """More PRs than one run's deadline fits, one of them named by several tasks: the next run starts
    where the cut one stopped, so two runs together read every PR."""
    from ttp import prguard, watchers
    from ttp.daemon import Daemon
    p = make(env)
    urls = [f"https://github.com/example-org/example-repo/pull/{n}" for n in range(1, 7)]
    _pr_tasks(p, [urls[0]] * 6 + urls[1:])
    clock, viewed = [1000.0], []
    monkeypatch.setattr(watchers, "_now", lambda: clock[0])

    def gh(args, cwd):
        if args[0] == "api":
            return EMPTY_BOT_DATA
        clock[0] += 10
        viewed.append(prguard.pr_key(args[2]))
        return {"url": args[2], "state": "OPEN", "title": "t", "isDraft": True, "headRefOid": HEAD}
    monkeypatch.setattr(watchers, "_gh", gh)
    one = {"deadline_s": 25, "pr_workers": 1}   # three reads a run
    for _ in range(2):
        assert watchers.run_builtin(Daemon(p.base), "prs", one).startswith("cut short (3 of 6")
    assert sorted(viewed) == sorted(prguard.pr_key(u) for u in urls), viewed


MIXED_PRS = {   # number: (view answer extras, BOT_QUERY pullRequest)
    1: ({"isDraft": True, "statusCheckRollup": [{"name": "build", "conclusion": "FAILURE", "status": "COMPLETED"}]},
        {}),
    2: ({"isDraft": False, "statusCheckRollup": [{"name": "build", "conclusion": "SUCCESS", "status": "COMPLETED"}]},
        {"reviewThreads": {"nodes": [{"isResolved": False, "isOutdated": False, "path": "a.py", "comments": {"nodes": [
            {"author": {"login": "lint[bot]"}, "body": "unused import", "url": "u2", "createdAt": "2026-01-01"}]}}]}}),
    3: ({"isDraft": False, "statusCheckRollup": [{"name": "build", "conclusion": "SUCCESS", "status": "COMPLETED"}]},
        {}),
    4: ({"isDraft": True, "statusCheckRollup": [{"name": "build", "conclusion": "SUCCESS", "status": "COMPLETED"}]},
        {"comments": {"nodes": [
            {"author": {"login": "lint[bot]"}, "body": "style nit", "url": "u4", "createdAt": "2026-01-01"},
            {"author": {"login": "someone"}, "body": "> style nit\n\ndone", "url": "u4b", "createdAt": "2026-01-02"}]}}),
}


def test_pr_watch_parallel_reads_find_what_one_by_one_reads_find(env, monkeypatch):
    """A mixed set of PRs (draft or not, CI failing or green, bot comments open or answered), one named by
    two tasks: reading them several at once records the same signatures, findings and events as reading
    them one by one, and each PR is fetched once either way."""
    from ttp import prguard, watchers
    from ttp.daemon import Daemon
    urls = {n: f"https://github.com/example-org/example-repo/pull/{n}" for n in MIXED_PRS}
    views: list = []

    def gh(args, cwd):
        time.sleep(0.01)
        if args[0] == "api" and "/contents/" in args[1]:
            return None
        if args[0] == "api" and not any(a.startswith("number=") for a in args):
            return None   # the overlap check's changed-files read
        if args[0] == "api":
            n = int(next(a for a in args if a.startswith("number=")).split("=")[1])
            pr = {"comments": {"nodes": []}, "reviews": {"nodes": []}, "reviewThreads": {"nodes": []}}
            return {"data": {"repository": {"pullRequest": {**pr, **MIXED_PRS[n][1]}}}}
        views.append(prguard.pr_key(args[2]))
        n = int(args[2].rsplit("/", 1)[1])
        return {"url": urls[n], "state": "OPEN", "title": "t", "headRefOid": HEAD, **MIXED_PRS[n][0]}
    monkeypatch.setattr(watchers, "_gh", gh)
    p = make(env)
    _pr_tasks(p, [urls[1], urls[2], urls[2], urls[3], urls[4]])
    top = p.db.one("SELECT MAX(id) AS n FROM tasks")["n"]
    keys = ("pr_signatures", prguard.UNAPPROVED_KEY, prguard.FINDINGS_KEY, prguard.HEADS_KEY,
            prguard.DRAFT_SEEN_KEY, watchers.PR_TRIED_KEY)
    got = []
    for workers in (1, 8):
        # The same start for both: no state from the other run, nor the fix tasks it queued.
        p.db.x(f"DELETE FROM kv WHERE key IN ({','.join('?' * len(keys))})", keys)
        p.db.x("DELETE FROM events")
        p.db.x("DELETE FROM tasks WHERE id > ?", (top,))
        p.db.set_kv(prguard.PREDATES_KEY, [urls[2], urls[3]])   # out of draft before the guard: not an approval
        views.clear()
        assert watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 60, "pr_workers": workers}) \
            .startswith("ok (4 PRs")
        assert sorted(views) == sorted(prguard.pr_key(u) for u in urls.values()), "each PR fetched once"
        new = lambda m: "#new" if int(m.group(1)) > top else m.group(0)   # a fix task each run queued
        events = sorted((e["kind"], e["task"], re.sub(r"#(\d+)", new, e["text"]))
                        for e in p.db.q("SELECT * FROM events WHERE source='pr'"))
        findings = {k: {**r, "owner": r["owner"] and re.sub(r"#(\d+)", new, f"#{r['owner']}")}
                    for k, r in p.db.kv(prguard.FINDINGS_KEY).items()}
        got.append((p.db.kv("pr_signatures"), findings, events))
    assert got[0] == got[1]
    sigs, findings, events = got[0]
    assert [sigs[urls[n]]["draft"] for n in MIXED_PRS] == [True, False, False, True]
    assert [findings[prguard.pr_key(urls[n])]["bot_open"] for n in MIXED_PRS] == [0, 1, 0, 0], "an answered one is not open"
    assert findings[prguard.pr_key(urls[1])]["failing"] == ["build"]
    assert sorted(t for _, t, _ in events) == [1, 2], events


def test_pr_watch_deadline_grows_with_the_pr_count_up_to_its_cap(env, monkeypatch, tmp_path):
    """With no deadline in its payload, a prs run gets the time its PR count needs, each PR counted once,
    never past PR_DEADLINE_AUTO_MAX_S; the schedule's kill timeout follows it. A payload's deadline_s wins,
    and a run whose reads all stall still ends at its deadline."""
    from ttp import watchers
    from ttp.daemon import Daemon, SCHEDULE_GRACE_S
    p = make(env)
    d = Daemon(p.base)
    floor = d.cfg["watchers"]["deadline_s"]
    _pr_tasks(p, ["https://github.com/example-org/example-repo/pull/1"] * 1000)
    assert watchers.bounds(d, {"builtin": "prs"})[0] == floor, "one PR however many tasks name it"
    _pr_tasks(p, [f"https://github.com/example-org/example-repo/pull/{n}" for n in range(2, 1001)])
    assert watchers.bounds(d, {"builtin": "prs"})[0] == watchers.PR_DEADLINE_AUTO_MAX_S
    assert watchers.bounds(d, {}, "prs")[0] == watchers.PR_DEADLINE_AUTO_MAX_S
    assert watchers.bounds(d, {})[0] == floor, "other builtins keep the configured deadline"
    assert watchers.bounds(d, {"builtin": "prs", "deadline_s": 60})[0] == 60
    assert d._schedule_timeout({"name": "prs", "kind": "watcher"}, {}) \
        == watchers.PR_DEADLINE_AUTO_MAX_S + SCHEDULE_GRACE_S
    n = 200 // watchers.PR_WORKERS * watchers.PR_WORKERS
    keep = [f"https://github.com/example-org/example-repo/pull/{k}" for k in range(1, n + 1)]
    p.db.x(f"DELETE FROM tasks WHERE pr_url NOT IN ({','.join('?' * n)})", tuple(keep))
    assert watchers.bounds(d, {"builtin": "prs"})[0] == max(floor, n / watchers.PR_WORKERS * watchers.PR_READ_EST_S)
    # Every read stalls: the run still ends at its (sized, capped) deadline and leaves no gh behind.
    p.db.x("DELETE FROM tasks")
    q, urls, pids = _fake_gh_prs(env, monkeypatch, tmp_path, 3, "1 2 3")
    monkeypatch.setattr(watchers, "PR_DEADLINE_AUTO_MAX_S", 1.5)
    monkeypatch.setattr(watchers, "PR_READ_EST_S", 100.0)
    dq = Daemon(q.base)
    dq.cfg = {**dq.cfg, "watchers": {**dq.cfg["watchers"], "deadline_s": 0.5}}
    assert watchers.bounds(dq, {"builtin": "prs"})[0] == 1.5
    t0 = time.monotonic()
    status = watchers.run_builtin(dq, "prs", {"builtin": "prs", "pr_timeout_s": 30})
    assert time.monotonic() - t0 < 6 and status.startswith("error: blind: none of 3"), status
    assert _all_gone(pids)


def test_pr_watch_leaves_no_gh_process_behind_at_its_deadline(env, monkeypatch, tmp_path):
    """Every PR hangs past the run's deadline: the run ends near it, reports them not checked, and
    each gh's whole group (its children too) is killed."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p, urls, pids = _fake_gh_prs(env, monkeypatch, tmp_path, 2, "1 2")
    t0 = time.monotonic()
    status = watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 1.5, "pr_timeout_s": 30})
    assert time.monotonic() - t0 < 6
    assert status.startswith("error: blind: none of 2 PRs read") and "#1 (deadline)" in status, status
    assert len(pids.read_text().split()) == 4 and _all_gone(pids)


def test_pr_watch_runs_gh_through_boundedchild_and_a_hung_one_hits_its_deadline_unread(env, monkeypatch, tmp_path):
    """Each gh call goes through boundedchild, so a hung gh is cut at the run's deadline with its whole
    group: that PR is reported not checked and nothing of it is recorded as read; the other PR is."""
    from ttp import boundedchild, watchers
    from ttp.daemon import Daemon
    p, urls, pids = _fake_gh_prs(env, monkeypatch, tmp_path, 2, "2")
    calls, real = [], boundedchild.run

    def spy(argv, timeout, **kw):
        res = real(argv, timeout, **kw)
        calls.append((argv[3] if argv[:3] == ["gh", "pr", "view"] else argv[1], res))
        return res
    monkeypatch.setattr(boundedchild, "run", spy)
    t0 = time.monotonic()
    status = watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 1.5, "gh_timeout_s": 20,
                                                          "pr_timeout_s": 30, "pr_workers": 2})
    assert time.monotonic() - t0 < 6
    assert status.startswith("cut short (1 of 2") and "acme/widgets#2 (deadline)" in status, status
    hung = [res for what, res in calls if what == urls[1]]
    assert len(hung) == 1 and hung[0].timed_out and hung[0].rc is None, calls
    assert any(what == urls[0] and res.rc == 0 for what, res in calls)
    seen = p.db.kv("pr_signatures", {})
    assert urls[0] in seen and urls[1] not in seen, "the hung PR is unchecked, never read"
    assert _all_gone(pids), "the hung gh and its child were killed with their group"


@pytest.mark.parametrize("where", ["payload", "config"])
def test_pr_watch_reports_a_pr_whose_gh_call_timed_out_before_its_per_pr_timeout(env, monkeypatch, tmp_path, where):
    """The default ratio (a gh call's timeout below the PR's): a hung call times out on its own, the
    PR is reported not checked and goes to the back of the rotation; the others still report."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p, urls, pids = _fake_gh_prs(env, monkeypatch, tmp_path, 3, "2")
    d, payload = Daemon(p.base), {"deadline_s": 30, "pr_workers": 2}
    if where == "payload":
        payload.update(gh_timeout_s=1, pr_timeout_s=3)
    else:   # no overrides: the config's watchers defaults, scaled down
        assert d.cfg["watchers"]["gh_timeout_s"] < d.cfg["watchers"]["pr_timeout_s"]
        d.cfg = {**d.cfg, "watchers": {**d.cfg["watchers"], "gh_timeout_s": 1, "pr_timeout_s": 3}}
    t0 = time.monotonic()
    status = watchers.run_builtin(d, "prs", payload)
    assert time.monotonic() - t0 < 6
    assert status.startswith("cut short (2 of 3") and "acme/widgets#2 (1 s gh call timeout)" in status, status
    found = {r["task"] for r in p.db.q("SELECT task FROM events WHERE kind='pr_findings'")}
    ids = {r["pr_url"]: r["id"] for r in p.db.q("SELECT id, pr_url FROM tasks")}
    assert found == {ids[urls[0]], ids[urls[2]]}
    tried = p.db.kv(watchers.PR_TRIED_KEY)
    assert tried[urls[1]] == max(tried.values()), "the timed-out PR waits behind the others"
    assert _all_gone(pids)


def test_a_daemon_stop_mid_pass_kills_pr_watchs_gh_and_starts_no_more(env, monkeypatch, tmp_path):
    """gh runs in sessions of its own on the pass's pool threads: a daemon stop kills them (the hung
    one and its child), the pass starts no further read and the run unwinds recording nothing."""
    from ttp import daemon as dm, schedrun, schedule as sched
    p, urls, pids = _fake_gh_prs(env, monkeypatch, tmp_path, 3, "1 2 3")
    sched.upsert(p.db, "prs", "watcher", "5m", payload={"builtin": "prs", "deadline_s": 60, "gh_timeout_s": 50,
                                                        "pr_timeout_s": 50, "pr_workers": 1})
    _due(p, "prs")
    d = dm.Daemon(p.base)
    d.run_schedules()
    run = d._sched_runs["prs"]
    assert _wait_for(lambda: len(pids.read_text().split()) == 2, 10), "the first gh hung"
    schedrun.stop(p.db, list(d._sched_runs.values()))
    assert run.done.wait(5) and run.stopped, "the run unwound on the stop"
    time.sleep(0.5)
    assert len(pids.read_text().split()) == 2, "a gh started after the stop"
    assert _all_gone(pids), "the stop killed the hung gh and its child"
    assert p.db.one("SELECT last_run FROM schedules WHERE name='prs'")["last_run"] is None
    assert not p.db.kv("pr_signatures"), "the killed reads saved no result"


def _gql_node(n: int, *, state="OPEN", draft=True, decision=None, checks=(("build", "COMPLETED", "SUCCESS"),),
              comments=(), reviews=(), threads=()) -> dict:
    """One PR as GitHub's GraphQL holds it, for the fake gh below (whole connections, unpaged)."""
    who = lambda login: {"__typename": "Bot" if login.endswith("[bot]") else "User", "login": login}
    return {"state": state, "isDraft": draft, "mergeable": "MERGEABLE", "reviewDecision": decision,
            "url": f"https://github.com/acme/widgets/pull/{n}", "title": f"t{n}", "headRefOid": HEAD,
            "headRefName": f"b{n}", "author": who("dev"), "baseRefName": "main", "body": f"Change {n}.",
            "createdAt": "2026-01-01T00:00:00Z", "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "reviewRequests": [],
            "comments": [{"author": who(a), "body": b, "createdAt": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
                          "url": f"c{n}-{i}"} for i, (a, b) in enumerate(comments)],
            "reviews": [{"id": f"R{n}-{i}", "author": who(a), "state": st, "body": b, "submittedAt": "2026-01-02",
                         "url": f"r{n}-{i}", "comments": {"totalCount": len(inl), "nodes": [
                             {"author": who(x), "body": y} for x, y in inl]}}
                        for i, (a, st, b, inl) in enumerate(reviews)],
            "reviewThreads": {"nodes": [{"isResolved": res, "isOutdated": False, "path": "f.py", "comments": {
                "nodes": [{"author": who(a), "body": b, "url": f"t{n}-{i}"}]}} for i, (a, b, res) in enumerate(threads)]},
            "checks": [{"__typename": "CheckRun", "name": c, "status": s, "conclusion": k} for c, s, k in checks]}


class _BatchGh:
    """A fake gh (boundedchild.run) over _gql_node PRs that records each invocation. It answers `gh pr view
    --json` as gh does (a null review decision as "", reviews without inline comments), BOT_QUERY, and the
    batched query, 100 nodes a page, a PR it lacks as NOT_FOUND. `fail` answers each GraphQL query: None, "hang",
    or (rc, stderr); a `hidden` PR is null in the batched answer with a FORBIDDEN error, yet gh pr view reads it;
    with `repo_gone` the batched answer says the repository is NOT_FOUND."""

    def __init__(self, prs: dict):
        self.prs, self.calls, self.fail, self.hidden, self.base_failing = prs, [], None, set(), []
        self.repo_gone = False

    def reads(self) -> list:
        """The calls a poll makes, without the sweep's files and base-rules reads that sit beside them."""
        return [c for c in self.calls if not any("/files?" in x or "/branches/" in x for x in c)]

    def _page(self, items: list, after: str | None) -> dict:
        start = int(after or 0)
        return {"pageInfo": {"hasNextPage": start + 100 < len(items), "endCursor": str(start + 100)},
                "nodes": items[start:start + 100]}

    def _gql(self, pr: dict, after: str | None = None, only: str | None = None) -> dict:
        out = {k: v for k, v in pr.items() if k not in ("comments", "reviews", "checks")}
        for k in ("comments", "reviews"):
            out[k] = self._page(pr[k], after if only == k else None)
        out["commits"] = {"nodes": [{"commit": {"committedDate": pr.get("headDate"), "statusCheckRollup": {"contexts": self._page(
            pr["checks"], after if only == "contexts" else None)}}}]}
        return out

    def __call__(self, argv, timeout, **kw):
        from ttp import boundedchild, watchers
        a = argv[1:]
        if a[0] == "api" and "/contents/" in a[1]:  # the babysit sweep's workflow files: not a PR read
            return boundedchild.Result(1, "", "gh: Not Found (HTTP 404)")
        self.calls.append(a)
        ok = lambda body: boundedchild.Result(0, json.dumps(body), "")
        if a[:2] == ["pr", "view"]:
            pr = self.prs.get(int(a[2].rsplit("/", 1)[1]))
            if pr is None:
                return boundedchild.Result(1, "", "GraphQL: Could not resolve to a PullRequest")
            view = {"state": pr["state"], "isDraft": pr["isDraft"], "mergeable": pr["mergeable"],
                    "reviewDecision": pr["reviewDecision"] or "", "statusCheckRollup": pr["checks"],
                    "comments": [{"author": {"login": c["author"]["login"]}, "body": c["body"], "url": c["url"]}
                                 for c in pr["comments"]],
                    "reviews": [{k: v for k, v in r.items() if k != "comments"} for r in pr["reviews"]],
                    **{k: pr[k] for k in ("url", "title", "author", "headRefOid", "headRefName", "baseRefName", "body",
                                          "createdAt", "updatedAt", "reviewRequests")}}
            return ok({k: view[k] for k in a[4].split(",")})
        if a[:2] == ["pr", "list"]:
            return ok([{"url": pr["url"], "headRefName": pr["headRefName"], "author": pr["author"],
                        "isDraft": pr["isDraft"]} for pr in self.prs.values()])
        if a[0] == "api" and "/check-runs" in a[1]:
            return ok(self.base_failing)
        if self.fail == "hang":
            return boundedchild.Result(None, "", "", timed_out=True, error=f"timed out after {timeout} s")
        if self.fail:
            return boundedchild.Result(self.fail[0], "", self.fail[1])
        q = next((x for x in a if x.startswith("query=")), "")[6:]   # a REST read: no answer
        vals = dict(x.split("=", 1) for x in a if "=" in x and not x.startswith("query="))
        if q == watchers.BOT_QUERY:
            pr = self.prs[int(vals["number"])]
            return ok({"data": {"repository": {"pullRequest": {
                "comments": {"nodes": pr["comments"][-100:]}, "reviews": {"nodes": pr["reviews"][-100:]},
                "reviewThreads": pr["reviewThreads"]}}}})
        if "$after" in q:
            only = re.search(r"(comments|reviews|contexts)\(first:100,after", q).group(1)
            return ok({"data": {"repository": {"pullRequest": self._gql(self.prs[int(vals["number"])],
                                                                         vals["after"], only)}}})
        if self.repo_gone:
            return boundedchild.Result(1, json.dumps({"data": {"repository": None},
                                                      "errors": [{"type": "NOT_FOUND", "path": ["repository"]}]}), "")
        aliases = re.findall(r"p(\d+):pullRequest\(number:(\d+)\)", q)
        repo = {f"p{i}": self._gql(self.prs[int(n)]) if int(n) in self.prs and int(n) not in self.hidden else None
                for i, n in aliases}
        errors = [{"type": "FORBIDDEN" if int(n) in self.hidden else "NOT_FOUND", "path": ["repository", f"p{i}"]}
                  for i, n in aliases if repo[f"p{i}"] is None]
        return boundedchild.Result(1 if errors else 0, json.dumps({"data": {"repository": repo}, "errors": errors}), "")


def _purview_setup(env, monkeypatch, prs: dict, **cfg):
    """A project with a done code task on branch b9 that opened no PR, and a fake gh listing `prs` in acme/widgets
    (named by watchers.purview_extra): PR 9 on b9 is in the project's purview though no task names it."""
    from ttp import boundedchild
    from ttp.daemon import Daemon
    p = make(env)
    p.db.x("INSERT INTO tasks(title,kind,status,branch,created) VALUES(?,?,?,?,?)",
           ("t", "code", "done", "b9", time.time()))
    gh = _BatchGh(prs)
    monkeypatch.setattr(boundedchild, "run", gh)
    d = Daemon(p.base)
    d.cfg = {**d.cfg, "watchers": {**d.cfg["watchers"], "purview_extra": ["acme/widgets"]}, **cfg}
    return p, gh, d


def _pr_fixes(p, n=9):
    return p.db.q("SELECT * FROM tasks WHERE labels LIKE ?", (f'%"pr_fix:acme/widgets#{n}"%',))


def test_a_person_opened_draft_short_of_ready_gets_one_finishing_task(env, monkeypatch):
    """A draft a person opened on a branch the project works on, CI failing, is found from the project's
    records (no task names it) and gets exactly one finishing task over repeated polls; PRs on other branches
    are not the project's."""
    from ttp import prguard, watchers
    p, gh, d = _purview_setup(env, monkeypatch, {
        9: _gql_node(9, checks=(("build", "COMPLETED", "FAILURE"),)),
        5: _gql_node(5, checks=(("build", "COMPLETED", "FAILURE"),))})
    for _ in range(3):
        watchers.watch_prs(d)
    fix = _pr_fixes(p)
    assert len(fix) == 1 and fix[0]["title"].startswith("Finish PR: ") and fix[0]["kind"] == "code"
    assert "<!-- ttp:purview -->" in fix[0]["spec"] and '"pr_branch:b9"' in fix[0]["labels"]
    assert "Never mark it ready" in fix[0]["spec"] and "[Authored by AI]" in fix[0]["spec"]
    assert not _pr_fixes(p, 5), "PR 5's head is no branch of the project"
    rec = p.db.kv(prguard.FINDINGS_KEY)["acme/widgets#9"]
    assert rec["purview"] and rec["finish"] == "finishing" and rec["owner"] == fix[0]["id"]
    assert sum(c[:2] == ["pr", "list"] for c in gh.calls) == 1, "discovery is hourly, not every poll"
    assert not any(c[:2] in (["pr", "ready"], ["pr", "merge"], ["pr", "edit"]) for c in gh.calls)


def test_a_purview_draft_on_the_push_branch_lands_its_fix_through_the_push_queue(env, monkeypatch):
    from ttp import watchers
    p, gh, d = _purview_setup(env, monkeypatch, {9: _gql_node(9, checks=(("build", "COMPLETED", "FAILURE"),))})
    d.cfg = {**d.cfg, "delivery": {**d.cfg["delivery"], "push_branch": "b9"}}
    watchers.watch_prs(d)
    (fix,) = _pr_fixes(p)
    assert fix["branch"] is None and "pr_branch:" not in fix["labels"] and "push queue" in fix["spec"]


def test_a_stale_description_holds_a_green_draft_short_of_ready(env, monkeypatch):
    """CI green and no comments, but commits newer than the description's last edit: one finding names the
    description until it is edited; an unanswered person's review thread counts the same way."""
    from ttp import prguard, watchers
    pr = {**_gql_node(9), "createdAt": "2026-01-01T00:00:00Z", "lastEditedAt": None, "headDate": "2026-01-03T00:00:00Z"}
    p, gh, d = _purview_setup(env, monkeypatch, {9: pr})
    watchers.watch_prs(d)
    rec = p.db.kv(prguard.FINDINGS_KEY)["acme/widgets#9"]
    assert rec["stale"] and rec["finish"] == "finishing" and len(_pr_fixes(p)) == 1
    assert "description" in _pr_fixes(p)[0]["spec"]
    watchers.watch_prs(d)
    assert p.db.kv(prguard.FINDINGS_KEY)["acme/widgets#9"]["stale"], "unedited, it stays stale"
    gh.prs[9] = {**_gql_node(9, threads=[("dev2", "why this?", False)]), "body": "Change 9, tested."}   # edited
    watchers.watch_prs(d)
    rec = p.db.kv(prguard.FINDINGS_KEY)["acme/widgets#9"]
    assert rec["human"] and not rec["stale"] and len(_pr_fixes(p)) == 1, "still one owner"


def test_a_draft_stalled_a_day_pages_once_at_high_and_a_ready_one_is_told_once_per_head(env, monkeypatch):
    """No finishing task can be queued (its rounds are spent): the draft is stalled, paged once at high after
    a day; once ready it raises pr_clean once for its head, again only for a new head."""
    from ttp import prguard, watchers
    p, gh, d = _purview_setup(env, monkeypatch, {9: _gql_node(9, checks=(("build", "COMPLETED", "FAILURE"),))})
    for _ in range(2):
        p.db.x("INSERT INTO tasks(title,kind,status,labels,created) VALUES(?,?,?,?,?)",
               ("old fix", "code", "done", '["pr_fix:acme/widgets#9"]', time.time()))
    watchers.watch_prs(d)
    rec = p.db.kv(prguard.FINDINGS_KEY)["acme/widgets#9"]
    assert rec["finish"] == "stalled" and not rec["paged"] and len(_pr_fixes(p)) == 2
    high = lambda: p.db.q("SELECT * FROM events WHERE source='pr' AND severity='high'")
    assert not high()
    p.db.set_kv(prguard.FINDINGS_KEY, {"acme/widgets#9": {**rec, "stalled_since": time.time() - 25 * 3600}})
    for _ in range(2):
        watchers.watch_prs(d)
    assert len(high()) == 1 and "stalled" in high()[0]["text"] and "a day" in high()[0]["text"]
    assert "GitHub purview: 1 open draft PRs: 0 ready (0 review asked), 0 finishing, 1 stalled (oldest 25 h)" \
        in watchers.purview_line(p.db)
    clean = lambda: p.db.q("SELECT * FROM events WHERE source='pr' AND kind='pr_clean'")
    gh.prs[9] = _gql_node(9)
    for _ in range(2):
        watchers.watch_prs(d)
    rec = p.db.kv(prguard.FINDINGS_KEY)["acme/widgets#9"]
    assert rec["finish"] == "ready" and len(clean()) == 1 and "never take it out of draft" in clean()[0]["text"]
    assert "1 ready (1 review asked)" in watchers.purview_line(p.db)
    gh.prs[9] = {**_gql_node(9), "headRefOid": "f" * 40}
    watchers.watch_prs(d)
    assert len(clean()) == 2, "a new head that is clean is news again"


def test_a_check_failing_on_the_base_too_does_not_hold_a_draft(env, monkeypatch):
    from ttp import prguard, watchers
    p, gh, d = _purview_setup(env, monkeypatch, {9: _gql_node(9, checks=(("build", "COMPLETED", "FAILURE"),))})
    gh.base_failing = ["build"]
    watchers.watch_prs(d)
    rec = p.db.kv(prguard.FINDINGS_KEY)["acme/widgets#9"]
    assert rec["finish"] == "ready" and rec["base_failing"] == ["build"] and not _pr_fixes(p)
    (ev,) = p.db.q("SELECT * FROM events WHERE source='pr' AND kind='pr_clean'")
    assert "failing on its base too: build" in ev["text"]


def test_an_idle_purview_pr_is_read_daily_and_an_active_one_every_poll(env, monkeypatch):
    from ttp import watchers
    p, gh, d = _purview_setup(env, monkeypatch, {9: _gql_node(9)}, pr_babysit={"enabled": False})
    now = [time.time()]
    monkeypatch.setattr(watchers.time, "time", lambda: now[0])
    reads = lambda: sum(c[:2] == ["api", "graphql"] or c[:2] == ["pr", "view"] for c in gh.calls)
    watchers.watch_prs(d)
    first = reads()
    assert first >= 1
    now[0] += 7 * 3600   # its head unmoved for over 6 h and no open task on its branch: idle
    watchers.watch_prs(d)
    assert reads() == first, "an idle purview PR waits a day"
    now[0] += 18 * 3600
    watchers.watch_prs(d)
    assert reads() > first, "read again after a day"
    p.db.x("INSERT INTO tasks(title,kind,status,branch,created) VALUES(?,?,?,?,?)",
           ("busy", "code", "running", "b9", now[0]))
    n = reads()
    now[0] += 600
    watchers.watch_prs(d)
    assert reads() > n, "active (an open task on its branch): every poll"


def _pr_batch_setup(env, monkeypatch, prs: dict):
    from ttp import boundedchild
    p = make(env)
    for n in prs:
        p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
               ("t", "code", "done", f"https://github.com/acme/widgets/pull/{n}", time.time()))
    gh = _BatchGh(prs)
    monkeypatch.setattr(boundedchild, "run", gh)
    return p, gh


@pytest.mark.parametrize("n", [5, 12])
def test_pr_watch_makes_one_gh_call_per_repo_per_poll_and_the_cycle_reuses_it(env, monkeypatch, n):
    """A poll over N open PRs of one repo runs gh once (a batched GraphQL query), not twice per PR (view,
    then findings) as per-PR reads do; a second consumer in the same cycle runs gh no more."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p, gh = _pr_batch_setup(env, monkeypatch, {i: _gql_node(i) for i in range(1, n + 1)})
    d = Daemon(p.base)
    with monkeypatch.context() as m:   # per-PR reads, as before batching: 2 gh calls a PR
        m.setattr(watchers.PrCycle, "plan", lambda self, urls: None)
        assert watchers.watch_prs(d).startswith(f"ok ({n} PRs")
    reads = gh.reads()
    assert len(reads) == 2 * n, gh.calls
    gh.calls.clear()
    with watchers.pr_cycle():
        assert watchers.watch_prs(d).startswith(f"ok ({n} PRs")
        reads = gh.reads()
        assert len(reads) == 1 and reads[0][:2] == ["api", "graphql"], gh.calls
        url = "https://github.com/acme/widgets/pull/3"
        assert watchers._gh(["pr", "view", url, "--json", "state,isDraft,headRefOid"], str(p.root)) == \
            {"state": "OPEN", "isDraft": True, "headRefOid": HEAD}
        assert watchers.watch_prs(d).startswith(f"ok ({n} PRs")
        assert len(gh.reads()) == 1, \
            "a second consumer in the cycle reads the cached answers"
    assert watchers.watch_prs(d).startswith(f"ok ({n} PRs")
    reads = gh.reads()
    assert len(reads) == 2, "the next poll reads afresh"


def test_pr_watch_batched_reads_find_what_per_pr_reads_find(env, monkeypatch):
    """Mixed PRs over two polls (draft or ready, CI failing, bot findings open or resolved, an inline-only
    wrapper review, a null review decision, a merge, a PR gone, over 100 comments): the batched read records
    the same signatures, findings and events as per-PR gh reads."""
    from ttp import prbabysit, prguard, watchers
    from ttp.daemon import Daemon
    many = [("dev2", f"note {i}") for i in range(130)]
    first = {1: _gql_node(1),
             2: _gql_node(2, draft=False, checks=(("build", "COMPLETED", "FAILURE"), ("lint", "IN_PROGRESS", None))),
             3: _gql_node(3, threads=[("rev[bot]", "nit: rename x", False)]),
             4: _gql_node(4, decision="CHANGES_REQUESTED", comments=[("dev2", "why?"), ("ci[bot]", "coverage down")],
                          reviews=[("dev2", "COMMENTED", "", [("lint[bot]", "style")]),
                                   ("dev3", "CHANGES_REQUESTED", "please fix", [])]),
             5: _gql_node(5, checks=[(f"job{i}", "COMPLETED", "SUCCESS") for i in range(105)]),
             6: _gql_node(6, comments=many)}
    second = {**first, 1: _gql_node(1, draft=False), 3: _gql_node(3, threads=[("rev[bot]", "nit: rename x", True)]),
              5: _gql_node(5, state="MERGED"), 6: _gql_node(6, comments=many + [("dev3", "lgtm")])}
    p, gh = _pr_batch_setup(env, monkeypatch, dict(first))
    top = p.db.one("SELECT MAX(id) AS n FROM tasks")["n"]
    p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
           ("t", "code", "done", "https://github.com/acme/widgets/pull/7", time.time()))   # gone on GitHub
    top += 1
    keys = ("pr_signatures", prguard.UNAPPROVED_KEY, prguard.FINDINGS_KEY, prguard.HEADS_KEY,
            prguard.DRAFT_SEEN_KEY, watchers.PR_TRIED_KEY, prguard.PREDATES_KEY, prguard.APPROVALS_KEY, prbabysit.KEY)
    got = []
    for batched in (False, True):
        p.db.x(f"DELETE FROM kv WHERE key IN ({','.join('?' * len(keys))})", keys)
        p.db.x("DELETE FROM events")
        p.db.x("DELETE FROM tasks WHERE id > ?", (top,))
        gh.calls.clear()
        with monkeypatch.context() as m:
            if not batched:
                m.setattr(watchers.PrCycle, "plan", lambda self, urls: None)
            for prs in (first, second):
                gh.prs.clear()
                gh.prs.update(prs)
                watchers.watch_prs(Daemon(p.base))
        new = lambda mt: "#new" if int(mt.group(1)) > top else mt.group(0)
        events = sorted((e["kind"], e["task"], e["severity"], re.sub(r"#(\d+)", new, e["text"]))
                        for e in p.db.q("SELECT * FROM events WHERE source='pr'"))
        findings = {k: {**r, "owner": r["owner"] and "#new"} for k, r in p.db.kv(prguard.FINDINGS_KEY).items()}
        got.append((p.db.kv("pr_signatures"), findings, events, p.db.kv(prguard.HEADS_KEY).keys()))
        if batched:
            assert len(gh.reads()) == 2 + 2 * 2 + 2, gh.calls   # a query a poll; per PR: 130 comments twice, 105 checks once
    assert got[0] == got[1]
    sigs, findings, events, _ = got[1]
    kinds = {k for k, *_ in events}
    assert {"pr_findings", "pr_changed", "pr_ready_by_user"} <= kinds, events
    assert sigs["https://github.com/acme/widgets/pull/6"]["n_human"] == 131
    assert sigs["https://github.com/acme/widgets/pull/2"]["checks"] == "pending"
    assert sigs["https://github.com/acme/widgets/pull/5"]["state"] == "MERGED"
    assert sigs["https://github.com/acme/widgets/pull/4"]["decision"] == "CHANGES_REQUESTED"
    assert sigs["https://github.com/acme/widgets/pull/1"]["decision"] == ""
    assert "https://github.com/acme/widgets/pull/7" not in sigs


@pytest.mark.parametrize("fail, per_pr", [("hang", False), ((1, "gh: API rate limit exceeded"), False),
                                           ((1, "HTTP 401: Bad credentials"), False), ((1, "gh: boom"), True)])
def test_a_failed_batched_read_fails_its_prs_or_lets_each_ask_gh(env, monkeypatch, fail, per_pr):
    """A batched read that times out, or is refused (rate limit, auth), fails each of its PRs as per-PR
    calls would, with no gh call per PR: a timeout reports them cut by the call timeout, a refusal reports
    them answered with an error; either way the run read none, so it reports blind (an error), never ok.
    Any other failure lets each PR ask gh itself, as before batching."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p, gh = _pr_batch_setup(env, monkeypatch, {i: _gql_node(i) for i in range(1, 6)})
    gh.fail = fail
    status = watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 60, "gh_timeout_s": 5})
    if per_pr:
        assert status == "ok (5 PRs, 5 changed)" and len(gh.reads()) == 1 + 5 * 2, (status, gh.calls)
        assert set(p.db.kv("pr_signatures")) == {f"https://github.com/acme/widgets/pull/{i}" for i in range(1, 6)}
        return
    assert len(gh.calls) == 1, gh.calls
    assert not p.db.kv("pr_signatures")
    if fail == "hang":
        assert status.startswith("error: blind: none of 5") and "acme/widgets#1 (5 s gh call timeout)" in status, status
    elif "401" in fail[1]:   # a logged-out gh is an error, never ok
        assert status.startswith("error: degraded: gh has no login") and "delivery.gh_route" in status, status
    else:
        assert status.startswith("error: blind: none of 5 PRs read (5 answered with an error: acme/widgets#1 (view"), status


def _slow_gh(monkeypatch, gh, step=3.0) -> list:
    """Each gh call takes `step` seconds (or step(argv)) on the watcher's clock, or times out at its timeout
    if that is shorter. Returns the list of (start, timeout, end) of each call."""
    from ttp import boundedchild, watchers
    clock, spans = [1000.0], []

    def slow(argv, timeout, **kw):
        took = step(argv) if callable(step) else step
        start = clock[0]
        clock[0] += min(took, timeout)
        spans.append((start, timeout, clock[0]))
        if took > timeout:
            gh.calls.append(argv[1:])
            return boundedchild.Result(None, "", "", timed_out=True, error=f"timed out after {timeout} s")
        return gh(argv, timeout, **kw)
    monkeypatch.setattr(watchers, "_now", lambda: clock[0])
    monkeypatch.setattr(boundedchild, "run", slow)
    return spans


def test_batched_prs_with_more_pages_each_read_them_in_their_own_time(env, monkeypatch):
    """PRs over 100 checks are read per PR, each in its own gh call time: with 3 s a gh call, 8 such PRs
    all get signatures (as per-PR reads do), none spends another's time."""
    from ttp import watchers
    from ttp.daemon import Daemon
    many = [(f"job{i}", "COMPLETED", "FAILURE" if i == 7 else "SUCCESS") for i in range(250)]
    p, gh = _pr_batch_setup(env, monkeypatch, {i: _gql_node(i, checks=many) for i in range(1, 9)})
    _slow_gh(monkeypatch, gh)
    sigs = []
    for batched in (False, True):
        p.db.x("DELETE FROM kv WHERE key='pr_signatures'")
        with monkeypatch.context() as m:
            if not batched:
                m.setattr(watchers.PrCycle, "plan", lambda self, urls: None)
            assert watchers.watch_prs(Daemon(p.base), {"pr_workers": 1}).startswith("ok (8 PRs, 8 changed)")
        sigs.append(p.db.kv("pr_signatures"))
    assert len(sigs[1]) == 8 and sigs[0] == sigs[1]
    assert all(s["failing"] == ["job7"] for s in sigs[1].values())
    assert len(gh.reads()) == 8 * 2 + 1 + 8 * 2 + 1, "per-PR: view and findings; batched: one query, then each PR's; the base's checks once"


def test_a_batched_pr_whose_pages_outlast_its_time_shows_as_not_checked(env, monkeypatch):
    """A PR with more pages whose per-PR read does not fit its gh call time is reported cut by that timeout,
    never read as answered with nothing to report; the PR batched with it is read."""
    from ttp import watchers
    from ttp.daemon import Daemon
    many = [(f"job{i}", "COMPLETED", "SUCCESS") for i in range(400)]
    p, gh = _pr_batch_setup(env, monkeypatch, {1: _gql_node(1, checks=many), 2: _gql_node(2)})
    _slow_gh(monkeypatch, gh, lambda argv: 8.0 if argv[1:3] == ["pr", "view"] else 3.0)
    status = watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 60, "gh_timeout_s": 5, "pr_workers": 1})
    assert status.startswith("cut short (1 of 2") and "acme/widgets#1 (5 s gh call timeout)" in status, status
    assert set(p.db.kv("pr_signatures")) == {"https://github.com/acme/widgets/pull/2"}


def test_no_gh_call_of_a_multi_page_batched_pr_outlasts_the_run_deadline(env, monkeypatch):
    """#4017: one PR of 250 checks and one plain PR, each gh call 15 s (timed out past its timeout), a 25 s
    run with 20 s calls. No gh call ends past the run's deadline, and the multi-page PR is either read whole
    in time or listed as not checked, never read as nothing to report."""
    from ttp import watchers
    from ttp.daemon import Daemon
    many = [(f"job{i}", "COMPLETED", "FAILURE" if i == 210 else "SUCCESS") for i in range(250)]
    p, gh = _pr_batch_setup(env, monkeypatch, {1: _gql_node(1, checks=many), 2: _gql_node(2)})
    spans = _slow_gh(monkeypatch, gh, 15.0)
    status = watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 25, "gh_timeout_s": 20, "pr_workers": 1})
    assert spans and all(end <= 1000.0 + 25 for _, _, end in spans), spans
    sigs = p.db.kv("pr_signatures") or {}
    url = "https://github.com/acme/widgets/pull/1"
    assert (url in sigs and sigs[url]["failing"] == ["job210"]) or "acme/widgets#1 (" in status, (status, sigs)
    assert not any("$after" in x for c in gh.calls for x in c), "the batch never pages"


def test_a_worker_that_waited_on_the_batch_lock_times_its_call_from_its_start(env, monkeypatch):
    """Two workers ask PRs of one batch; one reads it (15 s) while the other waits on its lock. Both PRs need
    a per-PR read after: each call's timeout is the time left when it starts, so none ends past the run's
    deadline (the timeout was once taken before the wait)."""
    import threading
    from ttp import watchers
    from ttp.daemon import Daemon
    many = [(f"job{i}", "COMPLETED", "SUCCESS") for i in range(150)]
    p, gh = _pr_batch_setup(env, monkeypatch, {1: _gql_node(1, checks=many), 2: _gql_node(2, checks=many)})
    waiting, plan = threading.Event(), watchers.PrCycle.plan

    class Lock:   # the batch's lock, telling when a second asker waits on it
        def __init__(self):
            self.lock, self.n = threading.Lock(), 0

        def __enter__(self):
            self.n += 1
            if self.n > 1:
                waiting.set()
            self.lock.acquire()

        def __exit__(self, *exc):
            self.lock.release()

    def planned(self, urls):
        plan(self, urls)
        for batch in self.where.values():
            batch["lock"] = Lock()
    monkeypatch.setattr(watchers.PrCycle, "plan", planned)

    def took(argv):   # the per-PR reads after it take no time: the two run at once in real time, but the
        # shared fake clock adds their times one after the other, so one would seem to start late
        if any("p0:pullRequest(number:" in x for x in argv):   # the batched query
            assert waiting.wait(10), "the other worker waits on the batch's lock"
            return 15.0
        return 0.0
    spans = _slow_gh(monkeypatch, gh, took)
    watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 25, "gh_timeout_s": 20, "pr_workers": 2})
    assert waiting.is_set() and len(spans) >= 2, spans
    assert all(start + timeout <= 1000.0 + 25 for start, timeout, _ in spans), spans


def test_a_multi_page_batched_pr_is_read_per_pr_with_no_paging_in_the_batch(env, monkeypatch):
    """A PR whose checks need a second page makes no paging call in the batch: it is read whole by gh pr
    view and its findings query, its PR-mates from the one batched query."""
    from ttp import watchers
    from ttp.daemon import Daemon
    many = [(f"job{i}", "COMPLETED", "FAILURE" if i == 120 else "SUCCESS") for i in range(130)]
    p, gh = _pr_batch_setup(env, monkeypatch, {1: _gql_node(1), 2: _gql_node(2, checks=many), 3: _gql_node(3)})
    assert watchers.watch_prs(Daemon(p.base)).startswith("ok (3 PRs, 3 changed)")
    assert not any("$after" in x for c in gh.calls for x in c), gh.calls
    assert len(gh.reads()) == 4, gh.calls   # the batched query, PR 2's view and findings, its base's checks
    assert gh.calls[1][:3] == ["pr", "view", "https://github.com/acme/widgets/pull/2"] and "number=2" in gh.calls[2]
    assert p.db.kv("pr_signatures")["https://github.com/acme/widgets/pull/2"]["failing"] == ["job120"]


def test_a_batched_pr_null_for_a_reason_other_than_not_found_asks_gh_itself(env, monkeypatch):
    """A null alias counts as a PR gone only when the answer says NOT_FOUND for it; any other error lets
    the PR ask gh per PR."""
    from ttp import watchers
    from ttp.daemon import Daemon
    p, gh = _pr_batch_setup(env, monkeypatch, {i: _gql_node(i) for i in range(1, 4)})
    p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
           ("t", "code", "done", "https://github.com/acme/widgets/pull/9", time.time()))   # gone on GitHub
    gh.hidden = {2}
    assert watchers.watch_prs(Daemon(p.base)).startswith("ok (4 PRs, 3 changed)")   # gone is an answer, not an error
    assert set(p.db.kv("pr_signatures")) == {f"https://github.com/acme/widgets/pull/{i}" for i in range(1, 4)}
    reads = gh.reads()
    assert len(reads) == 3, gh.calls   # the query, then PR 2's view and findings; PR 9 asks nothing more
    assert "acme/widgets/pull/2" in reads[1][2] and "number=2" in reads[2]


@pytest.mark.parametrize("errors, want", [
    ({1, 2, 3}, "error: blind: none of 3 PRs read (3 answered with an error: acme/widgets#1 (view"),
    ({2}, "partial (2 of 3 PRs read, 2 changed; 1 answered with an error: acme/widgets#2 (view"),
    ("gone", "ok (3 PRs, 0 changed)"),   # every PR gone on GitHub: an answer, not blind
    ("repo gone", "ok (3 PRs, 0 changed)"),
    ("gone+error", "partial (2 of 3 PRs read, 1 changed; 1 answered with an error: acme/widgets#3 (view"),
    (set(), "ok (3 PRs, 3 changed)")])
def test_pr_watch_never_says_ok_when_its_reads_answered_with_errors(env, monkeypatch, errors, want):
    """A PR read gh answers with an error (no timeout, no PR) learned nothing: a run whose every read
    errored reports blind, a failing schedule run so its alerts fire; a mixed run says how many it read
    and which errored, with each one's calls; a run that read them all, or was told they are gone, stays ok."""
    from ttp import schedule, watchers
    from ttp.daemon import Daemon
    p, gh = _pr_batch_setup(env, monkeypatch, {i: _gql_node(i) for i in range(1, 4)})
    if errors == "gone":
        gh.prs = {}   # the batched answer says NOT_FOUND for each
    elif errors == "repo gone":
        gh.prs, gh.repo_gone = {}, True
    elif errors == "gone+error":
        gh.prs, gh.hidden = {1: gh.prs[1]}, {1, 3}   # 2 is gone; 1 and 3 ask gh, and 3's view errors
    else:
        gh.fail = (1, "gh: boom")   # the batch fails otherwise: each PR asks gh itself
        gh.prs = {i: pr for i, pr in gh.prs.items() if i not in errors}   # its view answers with an error
    status = watchers.run_builtin(Daemon(p.base), "prs", {"deadline_s": 60})
    assert status.startswith(want), status
    assert schedule.failing(status) == (errors == {1, 2, 3}), status
    assert set(p.db.kv("pr_signatures")) == {f"https://github.com/acme/widgets/pull/{i}"
                                             for i in gh.prs}


def test_pr_watch_batches_per_repo_in_chunks(env, monkeypatch):
    """PRs of two repos are read one query per repo, PR_BATCH PRs a query."""
    from ttp import boundedchild, watchers
    from ttp.daemon import Daemon
    monkeypatch.setattr(watchers, "PR_BATCH", 3)
    p, gh = _pr_batch_setup(env, monkeypatch, {i: _gql_node(i) for i in range(1, 8)})
    p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
           ("t", "code", "done", "https://github.com/acme/gadgets/pull/1", time.time()))
    assert watchers.watch_prs(Daemon(p.base)).startswith("ok (8 PRs")
    repos = sorted(next(x for x in c if x.startswith("name=")) for c in gh.calls
                    if c[:2] == ["api", "graphql"])
    assert repos == ["name=gadgets"] + ["name=widgets"] * 3, gh.calls



def test_the_global_cap_alert_clears_by_itself_at_the_day_reset(env, tmp_path, monkeypatch):
    p, other = _global_cap_setup(env, tmp_path)
    from ttp import alerts
    from ttp import globalcap as gcap
    from ttp.daemon import Daemon
    # An hour into the budget day: a step of LOCAL_CACHE_S from a real clock near the reset crossed it.
    clock = [gcap.day_bounds(p.config()["budget"], time.time())[0] + 3600]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    d = Daemon(p.base)
    d.update_gates()
    other.spend("fake", 12.0, "task:1")
    clock[0] += gcap.LOCAL_CACHE_S + 1      # the other projects' totals are read again
    d.update_gates()
    alert = p.db.one("SELECT ts, text FROM messages WHERE ref='budget:fake'")
    assert alert and "starts again by itself when the budget day resets" in alert["text"], alert
    assert alerts.holds(p.db, "budget:fake", alert["ts"], clock[0])
    clock[0] = gcap.day_bounds(p.config()["budget"], clock[0])[1] + 60
    d.update_gates()
    assert d.gates["fake"].level != "red"
    assert not alerts.holds(p.db, "budget:fake", alert["ts"], clock[0])



NOISY_STDERR = {"401": "MCP server tools: HTTP 401 Unauthorized\n", "400": "MCP server tools: HTTP 400 Bad Request\n"}



REJECTED_LIMIT_EVENT = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour"}}



NOISE_CASES = {**{f"{prov}-{code}": (prov, OK_RUNS[prov], line) for prov in OK_RUNS for code, line in NOISY_STDERR.items()},
               "claude-rejected-limit-event": ("claude", [REJECTED_LIMIT_EVENT, *OK_RUNS["claude"]], "")}



@pytest.mark.parametrize("case", list(NOISE_CASES))
def test_a_successful_priced_run_with_noisy_stderr_or_a_rejected_limit_event_stays_ok(env, case, tmp_path):
    # Replays the probe cases of a review that found a shared classifier marking these runs auth,
    # limit or a request error: the parse, then the run's status, the breaker and the limit hold.
    provider, lines, stderr = NOISE_CASES[case]
    u = _parsed(provider, tmp_path, lines, stderr)
    assert not (u.auth_failed or u.limited or u.request_error) and (u.cost_usd or u.output_tokens), u
    p = make(env)
    from ttp import alerts
    from ttp.daemon import Daemon
    d = Daemon(p.base)
    run, _ = _finished_run(d, lines, provider=provider, stderr=stderr, rc=0)
    assert run["status"] == "ok", run["status"]
    assert not alerts.breaker(p.db, provider) and p.db.kv(f"limited:{provider}") is None
    assert not p.db.q("SELECT id FROM messages WHERE ref IN (?, ?)", (f"auth:{provider}", f"limit:{provider}"))



@pytest.mark.parametrize("provider", list(REJECTED_RUNS))
def test_a_failed_run_with_a_typed_schema_400_fails_its_task_at_once_without_a_raised_retry(env, provider):
    p = make(env)
    from ttp import alerts, effort
    from ttp.daemon import Daemon
    d = Daemon(p.base)
    run, task = _finished_run(d, REJECTED_RUNS[provider], provider=provider, tier="light")
    assert run["status"] == "request_error", run["status"]
    assert task["status"] == "failed" and task["attempts"] == 1, "a schema rejection was queued for a retry"
    result = json.loads(task["result"])
    assert result["status"] == "request_error" and "400" in result["summary"], result
    assert effort.retry_tier(p.db, task) is None, "a requeued schema rejection would retry at a raised tier"
    assert not alerts.breaker(p.db, provider) and p.db.kv(f"limited:{provider}") is None



def test_a_machine_outage_alert_holds_while_reported_and_clears_with_its_condition(env):
    from ttp import alerts
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    from ttp.daemon import Daemon
    alpha = make(env, "alpha")
    mm.add("box-a", tags="device")
    now = time.time()
    ml.report("gamma", "box-a", "down", now=now)
    d = Daemon(alpha.base)
    d._machine_page({"target": ml.USER, "kind": "machine_condition", "key": "machine:box-a:down",
                     "alias": "box-a", "text": "Machine box-a down."}, now)
    late = now + alerts.DAY + 3600
    ml.report("gamma", "box-a", "down", now=late)
    assert alerts.sweep(alpha.db, late) == [], "still reported past a day: it holds"
    ml.report("gamma", "box-a", "down", cleared=True)
    closed = alerts.sweep(alpha.db, late)
    assert [(c["key"], c["cleared_why"]) for c in closed] == [("machine:box-a:down", "condition cleared")]
    assert alpha.db.one("SELECT text FROM messages WHERE kind='resolved' AND ref='machine:box-a:down'")
    # Nobody reporting it for CONDITION_GONE_S ends it too.
    ml.report("gamma", "box-a", "held", now=now)
    d.alert("machine:box-a:held", "Outage: Machine box-a held.", severity="high")
    assert alerts.sweep(alpha.db, now + 60) == []
    assert [c["key"] for c in alerts.sweep(alpha.db, now + ml.CONDITION_GONE_S)] == ["machine:box-a:held"]
    # An overdue change no project can decide (the only change alert the user still gets): holds while it
    # is open and overdue, clears once it is closed.
    c = ml.add_change("box-a", "drop-in", "rm it", "gamma", expires="1h", now=now - 7200)
    key = f"machine-change:{c['id']}"
    d.alert(key, f"Outage: An expired machine change {alerts.MACHINE_CHANGE_ORPHAN}: #{c['id']} on box-a.",
            severity="high")
    assert alerts.sweep(alpha.db, late) == []
    ml.close_change(c["id"], "undone")
    assert [x["key"] for x in alerts.sweep(alpha.db, late)] == [key]



def test_a_los_angeles_project_on_a_utc_box_shows_pdt_or_pst_in_every_surface(env, utc_box):
    """The process runs on UTC, the project's home zone is America/Los_Angeles: ttp status, the web
    app's JSON and its client-side clock, alert and wait texts and the coordinator's digest (what its
    chat replies are written from) all show Pacific time with its abbreviation, never UTC."""
    import shutil
    from ttp import alerts, anchors, waits, web
    from ttp import coordinator as coord
    from ttp.cli import status_text
    from ttp.db import host_line
    p = make(env)
    p.set_config("home_timezone", "America/Los_Angeles")
    db, now = p.db, time.time()
    pac = re.compile(r"\d\d:\d\d P[DS]T")
    db.set_kv("coordinator_failures", 2)
    db.set_kv("coordinator_backoff_until", now + 600)
    db.set_kv("limited:fake", {"until": now + 900, "note": "logged out"})
    tid = db.add_task("measure on a board", "needs a board", kind="work", tier="light", origin="user",
                      not_before=now + 1200)
    # ttp status: the clock in the head line, retry and pause times.
    out = status_text(p)
    for need in ("retry at", "fake paused until", "next try"):
        line = next(ln for ln in out.splitlines() if need in ln)
        assert pac.search(line.split(need, 1)[1]) and " UTC" not in line, line
    # The web app's JSON: the zone it formats in, and the lines the daemon writes for it.
    h = web.health(p, db, now=now)
    assert h["zone"] == "America/Los_Angeles" and web.state_payload(p, db)["project"]["zone"] == h["zone"]
    assert pac.search(h["why_idle"].split("next try", 1)[1]), h["why_idle"]
    assert pac.search(web.gate_detail({"regime": "windows", "numbers": {"window": "5h", "utilization": 4,
                                       "resets_at": now + 3600, "limit": 90}}, now, p))
    db.set_kv(alerts.BREAKER + "fake", {"open": True, "opened": now - 600, "next_check": now + 600})
    line = web.breaker_lines(db, now, p)[0]["line"]
    assert len(pac.findall(line)) == 2 and " UTC" not in line, line
    assert web.at(now + 60, now).endswith("UTC")    # no zone given: UTC, never the box's or a guess
    assert pac.search(host_line([{"ts": now - 60, "lost": []}], p))
    # Alert and wait texts with clock times.
    w = waits.wait_kind({"id": tid, "status": "blocked", "labels": json.dumps([f"waits:time:{now + 900:.0f}"]),
                         "blocked_reason": "", "updated": now}, [], now, p)
    assert re.search(r"P[DS]T$", w["text"]), w
    assert re.search(r"P[DS]T$", anchors.describe("until", str(now + 900), p))
    db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps(coord.defer_labels(now + 3600, None)), tid))
    db.x("UPDATE tasks SET not_before=? WHERE id=?", (now + 3600, tid))
    assert pac.search(coord.starts_text(db.task(tid), now, plain=True, where=p))
    # The coordinator's digest, which its chat replies are written from, is stamped in the home zone.
    head = coord.digest(p, {}, [], []).splitlines()[0]
    assert re.match(r"# STATE at \d{4}-\d\d-\d\d \d\d:\d\d P[DS]T ", head), head
    # The web app formats on the client in the zone the daemon sends, not the browser's.
    js = (RUNTIME / "ttp" / "web" / "app.js").read_text()
    assert "toLocaleTimeString" not in js and "toLocaleString" not in js
    assert "ZONE = (st.project && st.project.zone)" in js
    node = shutil.which("node")
    if node:
        block = js[js.index("let ZONE"):js.index("\n", js.index("const at = "))]
        r = subprocess.run([node, "-e", block + "\nZONE = 'America/Los_Angeles';"
                            f"console.log(at({now + 60}), '|', at({now + 3 * 86400}))"],
                           capture_output=True, text=True, timeout=60, env={**os.environ, "TZ": "UTC"})
        assert r.returncode == 0, r.stderr
        assert re.fullmatch(r"\d\d:\d\d P[DS]T \| \w{3},? \d\d:\d\d P[DS]T\n", r.stdout), r.stdout



def test_network_outage_alerts_once_after_the_grace_in_the_home_zone_and_shows_in_the_top_section(env, monkeypatch):
    from ttp import alerts, timefmt
    from ttp.cli import status_text
    p, d, tids, now, check = _net_setup(env, monkeypatch)
    assert check(now) == [], "the grace starts at the first check that sees the outage"
    assert check(now + 600) == [], "within the grace (15 min by default) nothing is said"
    sent = check(now + 900)
    assert len(sent) == 1, "every task that could start waits on an unreachable host: one alert"
    m = sent[0]
    assert m["severity"] == "normal" and m["chat"] is None and m["channel"] == "chat", m
    assert "jump.example" in m["text"] and "2 queued task(s)" in m["text"], m["text"]
    assert "VPN or network sign-in" in m["text"] and "resumes by itself" in m["text"], m["text"]
    assert timefmt.long(now, "America/Los_Angeles") in m["text"] and ("PDT" in m["text"] or "PST" in m["text"])
    assert "ttp " not in m["text"], "no command the harness could run itself"
    assert [x["id"] for x in alerts.needs_you(p.db, now + 900)] == [m["id"]], "a normal alert, yet in the top section"
    assert "needs you (alert" in status_text(p) and "VPN" in status_text(p)
    for at in (now + 1800, now + 3600, now + 6 * 3600, now + 30 * 3600):
        assert len(check(at)) == 1, "no repeat while the outage lasts, not even a daily reminder"
    assert not p.db.q("SELECT id FROM events WHERE status IN ('new','queued')"), "the coordinator is not woken"
    assert p.db.one("SELECT COUNT(*) n FROM alerts WHERE key='network:unreachable'")["n"] == 1



def test_network_outage_clears_once_hosts_answer_with_a_low_feed_line_and_a_brief_reconnect_stays_one(env, monkeypatch):
    from ttp import alerts
    p, d, tids, now, check = _net_setup(env, monkeypatch)
    check(now)
    assert len(check(now + 900)) == 1
    since = p.db.kv("network_outage")["since"]
    # A brief reconnect: the probes pass, then fail again within the debounce (600 s by default).
    assert len(check(now + 960, rc=None)) == 1
    assert alerts.needs_you(p.db, now + 960), "the alert stays through the debounce"
    assert len(check(now + 1300)) == 1 and p.db.kv("network_outage")["since"] == since, "the same outage"
    # Reachability is back for good: the probes passed and the tasks started.
    t0 = now + 1400
    assert len(check(t0, rc=None)) == 1
    assert len(check(t0 + 300, rc=None)) == 1 and alerts.needs_you(p.db, t0 + 300)
    assert len(check(t0 + 660, rc=None)) == 1, "clearing posts no new alert"
    assert not alerts.needs_you(p.db, t0 + 660), "cleared once the hosts answered for the debounce"
    done = p.db.q("SELECT * FROM messages WHERE kind='resolved' AND ref='network:unreachable'")
    assert len(done) == 1 and done[0]["severity"] == "low", "one low feed line, not a notification"
    assert not p.db.kv("network_outage")
    assert [x for x in alerts.feed(p.db, t0 + 660) if x.get("state") == "cleared"]
    # A later outage is a new one: alerted once more after its own grace.
    t1 = t0 + 3600
    assert len(check(t1)) == 1 and len(check(t1 + 600)) == 1
    assert len(check(t1 + 900)) == 2



TUNNEL_PROBE = "ssh -o ConnectTimeout=5 box-a true"



TUNNEL_OUT = "ssh: connect to host 127.0.0.1 port 2222: Connection refused"



def test_network_outage_on_a_tunnel_route_is_a_low_feed_line_raised_once_after_an_hour_then_clears(env, monkeypatch):
    import re
    from ttp import alerts
    from ttp.cli import status_text
    p, d, tids, now, check = _net_setup(env, monkeypatch, probe=TUNNEL_PROBE, out=TUNNEL_OUT,
                                        ssh_config={"box-a": {"hostname": "127.0.0.1", "port": "2222"}})
    check(now)
    sent = check(now + 900)
    assert len(sent) == 1, "one line per outage, after the same grace"
    m = sent[0]
    assert m["severity"] == "low", "a tunnel that reconnects by itself pages nobody at first"
    assert "box-a" in m["text"] and "tunnel from the user's workstation" in m["text"], m["text"]
    assert "reconnects by itself" in m["text"] and "VPN" not in m["text"] and "sign-in" not in m["text"], m["text"]
    assert not re.search(r"127\.\d+\.\d+\.\d+|::1|localhost", m["text"]), m["text"]
    assert "nothing else can start" not in m["text"] and "the project keeps running" in m["text"], m["text"]
    assert not alerts.needs_you(p.db, now + 900) and "needs you" not in status_text(p)
    assert [x["state"] for x in alerts.feed(p.db, now + 900) if x["id"] == m["id"]] == ["status"]
    assert p.db.one("SELECT severity FROM alerts WHERE key='network:unreachable'")["severity"] == "low"
    assert not p.db.unread_for_chat("c", 0), "no chat page for a low line"
    assert len(check(now + 3000)) == 1, "quiet before the threshold (60 min into the outage)"
    sent = check(now + 3600)
    assert len(sent) == 2, "raised once at the threshold"
    r = sent[1]
    assert r["severity"] == "normal" and "box-a" in r["text"] and "(1.0 h so far)" in r["text"], r["text"]
    assert "VPN" not in r["text"] and not re.search(r"127\.\d+\.\d+\.\d+", r["text"]), r["text"]
    assert [x["id"] for x in alerts.needs_you(p.db, now + 3600)] == [r["id"]]
    assert m["id"] not in [x["id"] for x in alerts.feed(p.db, now + 3600)], "the raised line replaces the low one"
    for at in (now + 7200, now + 6 * 3600):
        assert len(check(at)) == 2, "no repeat after the one raise"
    assert p.db.one("SELECT COUNT(*) n FROM alerts WHERE key='network:unreachable'")["n"] == 1, "one issue"
    # The tunnel is back: the outage clears under the same key.
    t0 = now + 6 * 3600 + 300
    check(t0, rc=None)
    assert len(check(t0 + 660, rc=None)) == 2 and not alerts.needs_you(p.db, t0 + 660)
    done = p.db.q("SELECT * FROM messages WHERE kind='resolved' AND ref='network:unreachable'")
    assert len(done) == 1 and done[0]["severity"] == "low"
    assert not p.db.kv("network_outage")



@pytest.mark.parametrize("out, blames_tunnel", [
    ("ssh: connect to host 127.0.0.1 port 2222: Connection refused", True),           # the port refuses
    ("ssh: connect to host 127.0.0.1 port 2222: Connection timed out", True),         # nothing answers on it
    ("Connection closed by 127.0.0.1 port 2222", False),                              # accepted, then closed
    ("kex_exchange_identification: read: Connection reset by peer", False),           # accepted, then reset
    ("Connection reset by 127.0.0.1 port 2222", False),
    ("Connection timed out during banner exchange", False),                           # accepted, then silent
])
def test_an_outage_names_the_tunnel_only_when_its_port_refuses_else_the_far_host(env, monkeypatch, out, blames_tunnel):
    p, d, tids, now, check = _net_setup(env, monkeypatch, probe=TUNNEL_PROBE, out=out,
                                        ssh_config={"box-a": {"hostname": "127.0.0.1", "port": "2222"}})
    check(now)
    (m,) = check(now + 900)
    assert ("tunnel from the user's workstation" in m["text"]) is blames_tunnel, m["text"]
    assert (m["severity"] == "low") is blames_tunnel
    if not blames_tunnel:
        assert "box-a" in m["text"] and "appears down" in m["text"] and "VPN" not in m["text"], m["text"]


def test_a_remote_command_saying_connection_reset_by_peer_is_not_an_ssh_failure():
    from ttp import netwait
    assert not netwait.ssh_failed("curl: (56) Connection reset by peer")
    assert netwait.ssh_failed("Connection reset by 127.0.0.1 port 2222")


def test_network_outage_on_a_tunnel_route_that_comes_back_before_the_threshold_never_pages(env, monkeypatch):
    from ttp import alerts
    p, d, tids, now, check = _net_setup(env, monkeypatch, probe=TUNNEL_PROBE, out=TUNNEL_OUT,
                                        ssh_config={"box-a": {"hostname": "127.0.0.1", "port": "2222"}})
    check(now)
    assert [m["severity"] for m in check(now + 900)] == ["low"]
    check(now + 1020, rc=None)   # back 17 min into the outage
    assert [m["severity"] for m in check(now + 1700, rc=None)] == ["low"], "never raised"
    assert not p.db.kv("network_outage") and not alerts.needs_you(p.db, now + 1700)
    assert [x["state"] for x in alerts.feed(p.db, now + 1700) if x["kind"] == "alert"] == ["cleared"]
    # 0: page at once.
    d.cfg = {**d.cfg, "waiting": {**(d.cfg.get("waiting") or {}), "tunnel_outage_page_after_s": 0}}
    t1 = now + 7200
    check(t1)
    sent = check(t1 + 900)
    assert [m["severity"] for m in sent] == ["low", "normal"] and "tunnel" in sent[1]["text"]
    assert len(check(t1 + 4 * 3600)) == 2



def test_network_outage_sees_real_start_when_probe_verdicts_and_clears_once_they_pass(env, monkeypatch):
    """No verdict written by hand: two tasks deferred on a start_when probe that, like ssh to a host
    out of reach, prints ssh's error and exits 255. The daemon's own probe cycles feed the check."""
    from ttp import alerts
    from ttp import coordinator as coord
    from ttp import daemon as dmod
    from ttp.daemon import Daemon
    from ttp.db import deferral
    p = make(env)
    _no_events(p)
    _ssh_255(p)   # the check that the named host is out of reach gets ssh's own 255 too
    stub = p.root / "reach.sh"
    stub.write_text("echo 'ssh: connect to host gw.example port 22: Connection timed out' >&2; exit 255\n")
    probe = f"sh {stub}"
    from ttp import netwait
    monkeypatch.setattr(netwait, "_ssh_config", lambda alias, env=None, p=None: {})
    d = Daemon(p.base)
    for i in range(2):
        assert coord.apply(p, [{"type": "task_add", "title": f"device job {i}", "spec": "s",
                                "start_when": probe}]) == []
    tids = [t["id"] for t in p.db.q("SELECT id FROM tasks WHERE status='queued' ORDER BY id")]
    clock = {"now": time.time()}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    start = clock["now"]

    def cycle(at):
        clock["now"] = at
        d.probe_waiting()   # starts the probe once its last run is PROBE_EVERY_S old
        for proc, _, _ in list(d._probes.values()):
            proc.wait(timeout=30)
        d.probe_waiting()   # reads its verdict
        d._net_checked = 0.0
        d.check_unreachable()
        alerts.sweep(p.db, at)
        return p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='network:unreachable' ORDER BY id")

    step = dmod.PROBE_EVERY_S + 20
    at = start
    while at < start + 900:
        assert cycle(at) == [], "within the grace nothing is said"
        at += step
    sent = cycle(at)
    assert len(sent) == 1 and "gw.example" in sent[0]["text"] and "2 queued task(s)" in sent[0]["text"], sent
    assert all(p.db.task(t)["status"] == "queued" and deferral(p.db.task(t)).get("when") for t in tids)
    # The network is back: the probe passes and the tasks are free to start.
    stub.write_text("exit 0\n")
    at += step
    assert len(cycle(at)) == 1 and alerts.needs_you(p.db, at), "the alert holds through the debounce"
    assert all(not deferral(p.db.task(t)).get("when") for t in tids), "start_when passed"
    assert not d._start_rc, "a passed start_when leaves no verdict behind"
    for t in tids:
        p.db.update_task(t, status="running")
        p.db.x("INSERT INTO runs(task,role,started,status) VALUES(?,'worker',?,'running')", (t, at))
    at += 660
    assert len(cycle(at)) == 1, "clearing posts no new alert"
    assert not alerts.needs_you(p.db, at) and not p.db.kv("network_outage"), "the outage ended after the debounce"
    assert len(p.db.q("SELECT id FROM messages WHERE kind='resolved' AND ref='network:unreachable'")) == 1


def test_a_script_file_probe_255_names_the_hosts_of_its_ssh_calls(env, monkeypatch):
    """A `bash <file>` probe that exits 255 from its script's ssh calls names those hosts in the network alert."""
    from ttp import alerts, coordinator as coord, daemon as dmod, netwait
    p = make(env)
    _no_events(p)
    _ssh_255(p)
    monkeypatch.setattr(netwait, "_ssh_config", lambda alias, env=None, p=None: {})
    (p.root / "probe.sh").write_text("for h in box-a; do\n  ssh -o BatchMode=yes $h stat /x 2>/dev/null || exit 255\ndone\n")
    d = dmod.Daemon(p.base)
    assert coord.apply(p, [{"type": "task_add", "title": "device job", "spec": "s", "start_when": "bash probe.sh"}]) == []
    tid = _added(p, "device job")
    clock = {"now": time.time()}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    at = start = clock["now"]
    while at < start + 1200:
        clock["now"] = at
        d.probe_waiting()
        for proc, _, _ in list(d._probes.values()):
            proc.wait(timeout=30)
        d.probe_waiting()
        d._net_checked = 0.0
        d.check_unreachable()
        alerts.sweep(p.db, at)
        at += dmod.PROBE_EVERY_S + 20
    sent = p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='network:unreachable'")
    assert len(sent) == 1 and "box-a" in sent[0]["text"] and not _events(p, tid, "deferral_probe_broken"), sent


@pytest.mark.parametrize("up", [True, False])
def test_a_probe_255_is_a_network_outage_only_when_its_host_does_not_answer(env, monkeypatch, up):
    """A start_when that exits 255 through its own `|| exit 255` after its remote command failed, while
    the host answers ssh, is a broken probe against its task, never a network outage. With the host
    really out of reach (ssh stubbed to 255) the outage is alerted, naming the alias."""
    from ttp import alerts, netwait
    from ttp import coordinator as coord
    from ttp import daemon as dmod
    p = make(env)
    _no_events(p)
    _ssh_255(p, up=up)
    monkeypatch.setattr(netwait, "_ssh_config", lambda alias, env=None, p=None: {})
    probe = "m=$(ssh -o BatchMode=yes box-a stat /x) || exit 255"
    d = dmod.Daemon(p.base)
    assert coord.apply(p, [{"type": "task_add", "title": "device job", "spec": "s", "start_when": probe}]) == []
    tid = _added(p, "device job")
    clock = {"now": time.time()}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    at = start = clock["now"]
    while at < start + 1200:
        clock["now"] = at
        d.probe_waiting()
        for proc, _, _ in list(d._probes.values()):
            proc.wait(timeout=30)
        d.probe_waiting()
        d._net_checked = 0.0
        d.check_unreachable()
        alerts.sweep(p.db, at)
        at += dmod.PROBE_EVERY_S + 20
    sent = p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref='network:unreachable'")
    broken = _events(p, tid, "deferral_probe_broken")
    if up:
        assert sent == [] and not p.db.kv("network_outage"), "the host answers: no network outage"
        assert len(broken) == 1 and f"#{tid}" in broken[0]["text"] and "ssh reaches box-a" in broken[0]["text"], broken
        assert "task %d probe is broken" % tid in (p.logs / "daemon.log").read_text()
    else:
        assert len(sent) == 1 and "box-a" in sent[0]["text"], sent
        assert p.db.kv("network_outage")["hosts"] and not broken
    assert p.db.task(tid)["status"] == "queued"



def test_failover_moves_off_a_logged_out_provider_only_to_a_usable_target(env):
    p, d, now = _failover_setup(env, util=10.0)
    tid = _codex_task(p)
    d.update_gates()
    d.failover_pinned()
    assert p.db.task(tid)["provider"] == "codex", "moved off a green provider"
    d.open_breaker("codex", "401")
    d.open_breaker("fake", "401")
    d._failover_checked = 0
    d.failover_pinned()
    assert p.db.task(tid)["provider"] == "codex", "moved to a logged-out target"
    from ttp import alerts
    p.db.set_kv(alerts.BREAKER + "fake", {})
    d._failover_checked = 0
    d.failover_pinned()
    assert p.db.task(tid)["provider"] == "codex", "moved before the logout lasted provider_logout_failover_s"
    rec = p.db.kv(alerts.BREAKER + "codex")
    p.db.set_kv(alerts.BREAKER + "codex", {**rec, "opened": time.time() - 901})
    d._failover_checked = 0
    d.failover_pinned()
    t = p.db.task(tid)
    assert (t["provider"], t["model"], t["effort"]) == ("fake", None, "xhigh")
    assert "logged out" in t["spec"] and "no known end" in t["spec"]



def test_a_provider_limit_needs_the_user_only_when_the_account_is_out_of_funds(env, capsys):
    """A usage or rate limit lifts by itself: a low status line in the feed that clears itself, never
    "needs you", a chat alert or the desktop. An account out of credits only the user can fix: high,
    on top, even after a status line for the same provider."""
    p = make(env)
    from types import SimpleNamespace
    from ttp import alerts
    from ttp.cli import _listen_loop, status_text
    from ttp.daemon import Daemon
    from ttp.web import attention, fix_for, state_payload
    d = Daemon(p.base)
    now = time.time()
    p.db.set_kv("limited:fake", {"until": now + 3600, "note": "usage limit reached"})
    d.alert("limit:fake", "fake hit a limit: usage limit reached.", "low")
    assert attention(p.db, now) == [] and "needs you" not in status_text(p)
    feed = [m for m in state_payload(p, p.db)["feed"] if m["text"].startswith("fake hit a limit")]
    assert [m["state"] for m in feed] == ["status"], feed
    assert fix_for("fake", "usage limit reached") == "resumes by itself when the limit resets"
    p.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('c1',?,?,?,0)",
           (now, "t", now))
    _listen_loop(p, p.db, SimpleNamespace(chat="c1", timeout=3, once=True, ack=None), 0, "low")
    assert "fake hit a limit" in capsys.readouterr().out, "a live status line reaches a chat that asked for low"
    # The same provider then refuses for funds: news at once, on top, though its status episode is open.
    d.alert("limit:fake", "fake refused work: out of credits. The account needs more credits.", "high")
    assert [m["text"] for m in attention(p.db, now)] == [
        "fake refused work: out of credits. The account needs more credits."]
    assert fix_for("fake", "out of credits") == "the account needs more credits or a higher spend limit"
    assert len(p.db.q("SELECT id FROM alerts WHERE key='limit:fake'")) == 1
    p.db.set_kv("limited:fake", {"until": now - 1, "note": "out of credits"})
    d.sweep_alerts()
    assert attention(p.db, time.time()) == []
    told = p.db.q("SELECT severity FROM messages WHERE kind='resolved' AND ref='limit:fake'")
    assert told == [{"severity": "normal"}], told   # a cleared high alert is told as before
    # A status line that cleared before a chat read it is not delivered late.
    p.db.set_kv("limited:other", {"until": time.time() - 1, "note": "rate limit"})
    p.db.post("out", "other hit a limit: rate limit.", chat=None, kind="alert", severity="low", ref="limit:other")
    _listen_loop(p, p.db, SimpleNamespace(chat="c1", timeout=3, once=True, ack=None), 0, "low")
    assert "other hit a limit" not in capsys.readouterr().out
    assert alerts.cleared(p.db, {"kind": "alert", "severity": "low", "ref": "limit:other",
                                 "ts": time.time()}, time.time())



@pytest.mark.parametrize('caught_up', [False, '0.5.0', '0.5.1'])
def test_after_push_deploy_followup_after_takeover(env, tmp_path, caught_up):
    from ttp import alerts, deploy, overview, release
    p = make(env)
    p.set_config('home_timezone', 'America/Los_Angeles')
    _deploy_lib('0.5.0')
    base, db = _deploy_project(tmp_path, 'alpha', '0.4.9')
    db.add_task(release.UPGRADE_TASK_TITLE, 'merge', kind='harness')
    now = time.time()
    report = overview.deployed(names=['alpha'])
    report['projects'][0]['takeover_at'] = now + 1
    assert deploy.record(p, report, now)['rc'] == 0
    due = now + 1 + deploy.GRACE_S
    pages = []
    def page(key, text, severity, **_):
        pages.append((key, text, severity))
        p.db.post('out', text, kind='alert', ref=key, severity=severity)
    deploy.tick(p, page, due - 1)
    assert not pages
    if caught_up:
        hb = base / 'state' / 'heartbeat'
        data = json.loads(hb.read_text())
        data['receipt'].update(version=caught_up, commit=DEPLOY_C if caught_up == '0.5.0' else '123456789abcd')
        hb.write_text(json.dumps(data))
        os.utime(base / 'state' / 'tick_done', (due - 1, due - 1))
    deploy.tick(p, page, due + deploy.PROBE_S)
    deploy.tick(p, page, due + deploy.PROBE_S * 2)
    rec = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
    if caught_up:
        assert rec['closed'] and not pages
    else:
        assert len(pages) == 1 and pages[0][0] == 'deploy-behind:alpha' and pages[0][2] == 'normal'
        assert 'missed takeover' in pages[0][1] and ('PDT' in pages[0][1] or 'PST' in pages[0][1])
        assert alerts.holds(p.db, pages[0][0], now, due)
        hb = base / 'state' / 'heartbeat'
        data = json.loads(hb.read_text())
        data['receipt']['version'] = '0.5.0'
        hb.write_text(json.dumps(data))
        os.utime(base / 'state' / 'tick_done', (due, due))
        assert sorted(e['key'] for e in alerts.sweep(p.db, now=due)) == ['deploy-behind:alpha', 'deploy-pending:alpha']
        assert not alerts.active(p.db, pages[0][0], now, due)



@pytest.mark.parametrize('caught_up', [True, False])
@pytest.mark.parametrize('merge_task', [False, True])
def test_after_push_deploy_restart_pending_is_owned_and_rechecked_after_its_wait(env, tmp_path, caught_up, merge_task):
    """Files at the release, daemon still on the old one: its own daemon restarts onto them, so it is
    pending (one low note) until delivery.deploy_restart_wait_s, then alerts once if still behind."""
    from ttp import alerts, deploy, overview, release
    p = make(env)
    p.set_config('home_timezone', 'America/Los_Angeles')
    p.set_config('delivery.deploy_restart_wait_s', 600)
    _deploy_lib('0.5.0')
    base, db = _deploy_project(tmp_path, 'alpha', '0.5.0', running='0.4.9')
    if merge_task:   # a harness task still open from the merge: the restart is still the daemon's step
        db.add_task(release.UPGRADE_TASK_TITLE, 'merge', kind='harness')
    now = time.time()
    result = deploy.record(p, overview.deployed(names=['alpha']), now)
    assert result['rc'] == 0 and result['projects'][0]['outcome'] == 'pending'
    rec = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
    assert rec['owner'] == "this project's daemon" and rec['due'] == now + 600
    notes = p.db.q("SELECT severity,text FROM messages WHERE direction='out'")
    assert [n['severity'] for n in notes] == ['low'] and 'alpha will switch to tt-project 0.5.0 by' in notes[0]['text']
    assert 'its daemon restarts onto the new files' in notes[0]['text']
    assert not p.db.q("SELECT * FROM alerts WHERE key NOT LIKE 'deploy-pending:%'")
    pages, page = _deploy_pager(p)
    deploy.tick(p, page, now + 599)
    assert not pages
    if caught_up:
        hb = base / 'state' / 'heartbeat'
        data = json.loads(hb.read_text())
        data['receipt']['version'] = '0.5.0'
        hb.write_text(json.dumps(data))
        os.utime(base / 'state' / 'tick_done', (now + 590, now + 590))
    for t in (now + 601, now + 601 + deploy.PROBE_S, now + 601 + deploy.PROBE_S * 2):
        deploy.tick(p, page, t)
    rec = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
    if caught_up:
        assert rec['closed'] and not pages
    else:
        assert len(pages) == 1 and pages[0][0] == 'deploy-behind:alpha' and pages[0][2] == 'normal'
        assert 'still behind at its re-check' in pages[0][1] and ('PDT' in pages[0][1] or 'PST' in pages[0][1])
        assert alerts.holds(p.db, 'deploy-behind:alpha', now, now + 700)



@pytest.mark.parametrize('case', ['held_in_grace', 'held_past_grace', 'files_behind', 'daemon_dead'])
def test_after_push_deploy_restart_held_by_a_live_stream_pages_only_past_its_grace(env, tmp_path, monkeypatch, case):
    """Files at the release, daemon alive on the old one, its restart held by a live realtime stream on
    this host: pending past delivery.deploy_restart_wait_s, up to delivery.deploy_restart_held_s; past
    that one page, worded as a pending restart. Files not upgraded (its upgrade failed), or a dead daemon,
    page at once."""
    from ttp import deploy, occupancy, overview, release
    p = make(env)
    p.set_config('delivery.deploy_restart_wait_s', 600)
    p.set_config('delivery.deploy_restart_held_s', 3600)
    monkeypatch.setattr(occupancy, 'blocks', lambda target, step='test', now=None:
                        'stay off for restart: box: a live realtime stream holds it' if step == 'restart' else '')
    _deploy_lib('0.5.0')
    files = '0.4.9' if case == 'files_behind' else '0.5.0'
    base, db = _deploy_project(tmp_path, 'alpha', files, running='0.4.9')
    now = time.time()
    deploy.record(p, overview.deployed(names=['alpha']), now)
    pages, page = _deploy_pager(p)
    if case == 'daemon_dead':
        db.set_kv('daemon', {'pid': 0, 'host': 'testhost'})
    if case == 'files_behind':
        db.set_kv(release.KV_AUTO, {'key': f'0.5.0 {DEPLOY_C[:12]}', 'outcome': 'failed', 'why': 'merge conflict'})
    ticks = [now + 1 + deploy.PROBE_S * i for i in range(int(4000 / deploy.PROBE_S))]
    for t in ticks[:2] if case in ('files_behind', 'daemon_dead') else ticks:
        deploy.tick(p, page, t)
        if case == 'held_in_grace' and t > now + 3500:
            break
    sent = p.db.q("SELECT text,severity FROM messages WHERE direction='out' AND kind='alert' AND ref='deploy-behind:alpha'")
    if case == 'held_in_grace':
        assert not sent and p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']['outcome'] == 'pending'
        _deploy_lib('0.5.1')   # a newer release while the restart is still held keeps it pending
        (base / 'harness' / 'runtime' / 'ttp' / '__init__.py').write_text('__version__ = "0.5.1"\n')
        result = deploy.record(p, overview.deployed(names=['alpha']), t + 1)
        assert result['rc'] == 0 and result['projects'][0]['outcome'] == 'pending', result['text']
    elif case == 'held_past_grace':
        assert len(sent) == 1 and sent[0]['severity'] == 'normal', sent
        assert sent[0]['text'].startswith('Restart pending: alpha has tt-project 0.5.0 on disk'), sent
        assert 'its restart is still held: stay off for restart' in sent[0]['text'] and 'Deploy failed' not in sent[0]['text']
    else:
        assert len(sent) == 1 and sent[0]['text'].startswith('Deploy failed:'), sent
        assert 'held' not in p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
        assert sent[0]['severity'] == ('high' if case == 'daemon_dead' else 'normal')


@pytest.mark.parametrize('case', ['hold_ends', 'restarted_not_ticked'])
def test_after_push_deploy_restart_grace_covers_only_a_restart_still_held(env, tmp_path, monkeypatch, case):
    """Once the stream's hold ends the daemon gets delivery.deploy_restart_wait_s to restart, a newer
    release meanwhile keeping that deadline; a daemon already on the release that has not ticked on it
    is no held restart. Either one late pages as a failed deploy, never as a held restart."""
    from ttp import deploy, occupancy, overview
    p = make(env)
    p.set_config('delivery.deploy_restart_wait_s', 600)
    p.set_config('delivery.deploy_restart_held_s', 3600)
    stream = {'live': True}
    monkeypatch.setattr(occupancy, 'blocks', lambda target, step='test', now=None:
                        'stay off for restart: box: a live realtime stream holds it'
                        if step == 'restart' and stream['live'] else '')
    _deploy_lib('0.5.0')
    if case == 'restarted_not_ticked':
        base, db = _deploy_project(tmp_path, 'alpha', '0.5.0', tick_age=7200)
    else:
        base, db = _deploy_project(tmp_path, 'alpha', '0.5.0', running='0.4.9')
    now = time.time()
    deploy.record(p, overview.deployed(names=['alpha']), now)
    pages, page = _deploy_pager(p)
    t = now + 1
    if case == 'hold_ends':
        while t < now + 1800:
            deploy.tick(p, page, t)
            t += deploy.PROBE_S
        stream['live'] = False
        deploy.tick(p, page, t)
        _deploy_lib('0.5.1')
        (base / 'harness' / 'runtime' / 'ttp' / '__init__.py').write_text('__version__ = "0.5.1"\n')
        result = deploy.record(p, overview.deployed(names=['alpha']), t + 300)
        assert result['rc'] == 0 and result['projects'][0]['outcome'] == 'pending', result['text']
        t += 300
    end = t + 600 + 3 * deploy.PROBE_S
    while t < end:
        deploy.tick(p, page, t)
        t += deploy.PROBE_S
    sent = p.db.q("SELECT text FROM messages WHERE direction='out' AND kind='alert' AND ref='deploy-behind:alpha'")
    assert len(sent) == 1 and sent[0]['text'].startswith('Deploy failed:'), sent


def test_deploy_pending_is_one_live_line_per_project_that_a_newer_release_updates_and_catching_up_clears(env, tmp_path):
    """Three releases in a row while a project waits on its merge: one live status line, naming the
    newest release in plain words, never one feed line per release. It clears with a short line once
    the project runs that release."""
    from ttp import alerts, deploy, overview, release
    p = make(env)
    p.set_config('home_timezone', 'America/Los_Angeles')
    _deploy_lib('0.5.0')
    base, db = _deploy_project(tmp_path, 'alpha', '0.4.9')
    tid = db.add_task(release.UPGRADE_TASK_TITLE, 'merge', kind='harness')
    now = time.time()
    for i, v in enumerate(('0.5.0', '0.5.1', '0.5.2')):
        _deploy_lib(v)
        result = deploy.record(p, overview.deployed(names=['alpha']), now + i)
        assert result['rc'] == 0 and result['projects'][0]['outcome'] == 'pending', result
    out = p.db.q("SELECT kind,severity,ref,text FROM messages WHERE direction='out'")
    assert [(m['kind'], m['severity'], m['ref']) for m in out] == [('info', 'low', 'deploy-pending:alpha')]
    assert out[0]['text'].startswith('alpha will switch to tt-project 0.5.2 by ')
    assert f'(it waits for harness task #{tid} to finish).' in out[0]['text'] and '0.5.1' not in out[0]['text']
    eps = p.db.q('SELECT key,severity,cleared FROM alerts')
    assert [(e['key'], e['severity'], e['cleared']) for e in eps] == [('deploy-pending:alpha', 'low', None)]
    assert alerts.active(p.db, 'deploy-pending:alpha', now, now + 5) and not alerts.sweep(p.db, now=now + 5)
    (base / 'harness' / 'runtime' / 'ttp' / '__init__.py').write_text('__version__ = "0.5.2"\n')
    hb = base / 'state' / 'heartbeat'
    data = json.loads(hb.read_text())
    data['receipt']['version'] = '0.5.2'
    hb.write_text(json.dumps(data))
    ticked = time.time() + 1      # its daemon ticked on the new files
    os.utime(base / 'state' / 'tick_done', (ticked, ticked))
    pages, page = _deploy_pager(p)
    t = now + deploy.PROBE_S + 10
    deploy.tick(p, page, t)
    rec = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.2']
    assert not pages and rec.get('closed'), (rec, overview.deployed(names=['alpha'])['projects'])
    assert [e['key'] for e in alerts.sweep(p.db, now=t + 1)] == ['deploy-pending:alpha']
    done = p.db.q("SELECT kind,severity,text FROM messages WHERE direction='out' ORDER BY id")[-1]
    assert (done['kind'], done['severity'], done['text']) == ('resolved', 'low', 'Cleared: alpha runs tt-project 0.5.2 now.')
    assert not alerts.active(p.db, 'deploy-pending:alpha', now, t + 2)


@pytest.mark.parametrize('fault', ['stopped', 'upgrade_error'])
def test_after_push_deploy_fault_while_pending_alerts_at_next_probe(env, tmp_path, fault):
    from ttp import alerts, deploy, overview, release
    from ttp.project import Project
    p = make(env)
    _deploy_lib('0.5.0')
    _, db = _deploy_project(tmp_path, 'alpha', '0.4.9')
    db.add_task(release.UPGRADE_TASK_TITLE, 'merge', kind='harness')
    now = time.time()
    assert deploy.record(p, overview.deployed(names=['alpha']), now)['rc'] == 0
    due = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']['due']
    pages, page = _deploy_pager(p)
    deploy.tick(p, page, now + 1)
    assert not pages
    if fault == 'stopped':
        db.set_kv('daemon', {'pid': 0, 'host': 'testhost'})
    else:
        db.set_kv(release.KV_AUTO, {'key': f'0.5.0 {DEPLOY_C[:12]}', 'outcome': 'failed',
                                    'why': 'runtime import failed'})
    t = now + 1 + deploy.PROBE_S
    p = Project(p.base)                          # the reporting daemon restarted meanwhile
    pages, page = _deploy_pager(p, pages)
    deploy.tick(p, page, t)
    assert t < due and len(pages) == 1 and pages[0][0] == 'deploy-behind:alpha'
    assert ('daemon stopped' if fault == 'stopped' else 'runtime import failed') in pages[0][1]
    p = Project(p.base)
    pages, page = _deploy_pager(p, pages)
    for i in (2, 3):
        deploy.tick(p, page, now + 1 + deploy.PROBE_S * i)
    assert len(pages) == 1, 'one alert per condition, also across restarts'
    assert alerts.holds(p.db, 'deploy-behind:alpha', now, t)
    if fault == 'stopped':
        db.set_kv('daemon', {'pid': os.getpid(), 'host': 'testhost'})
    else:
        db.set_kv(release.KV_AUTO, {})
    t = now + 1 + deploy.PROBE_S * 4
    deploy.tick(p, page, t)
    assert [e['key'] for e in alerts.sweep(p.db, now=t)] == ['deploy-behind:alpha']
    rec = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
    assert rec['due'] == due and rec['outcome'] == 'pending' and len(rec['history']) == 1
    deploy.tick(p, page, due + 1)
    assert len(pages) == 2 and 'missed takeover' in pages[1][1], 'the merge deadline is still watched'



def test_a_daemon_that_never_restarts_onto_new_releases_is_one_alert(env, tmp_path):
    """Files reach each release but the daemon keeps running the old code: each release set a fresh restart
    deadline, the failed check was superseded, its alert cleared and a new one opened after the wait. The
    earlier restart deadline is kept, so it is one alert, updated in place, never cleared in between."""
    from ttp import alerts, deploy, overview
    p = make(env)
    base, _ = _deploy_project(tmp_path, 'alpha', '0.5.0', running='0.4.9')
    pages, page = _deploy_pager(p)
    now = time.time()
    versions = [f'0.5.{i}' for i in range(5)]
    for i, v in enumerate(versions):
        t = now + 3600 * i
        (base / 'harness' / 'runtime' / 'ttp' / '__init__.py').write_text(f'__version__ = "{v}"\n')
        _deploy_lib(v)
        deploy.record(p, overview.deployed(names=['alpha']), t)
        alerts.sweep(p.db, now=t)
        deploy.tick(p, page, t + deploy.RESTART_WAIT_S + 400)
        alerts.sweep(p.db, now=t + deploy.RESTART_WAIT_S + 400)
    rows = p.db.q("SELECT key,text,cleared FROM alerts WHERE key='deploy-behind:alpha'")
    assert len(rows) == 1 and rows[0]['cleared'] is None, rows
    assert f'tt-project {versions[-1]} ' in rows[0]['text']
    assert not p.db.q("SELECT text FROM messages WHERE text LIKE '%Cleared%'")
    assert len(pages) == 1



def test_after_push_deploy_new_commit_of_same_version_retargets_the_check(env, tmp_path):
    from ttp import alerts, deploy, overview, release
    from ttp.project import Project
    p = make(env)
    _deploy_lib('0.5.0')
    base, db = _deploy_project(tmp_path, 'alpha', '0.4.9')
    db.add_task(release.UPGRADE_TASK_TITLE, 'merge', kind='harness')
    now = time.time()
    assert deploy.record(p, overview.deployed('0.5.0', DEPLOY_C, names=['alpha']), now)['rc'] == 0
    pages, page = _deploy_pager(p)
    db.set_kv('daemon', {'pid': 0, 'host': 'testhost'})
    deploy.tick(p, page, now + 1)
    assert len(pages) == 1
    db.set_kv('daemon', {'pid': os.getpid(), 'host': 'testhost'})
    newer = '123456789abcdef01234'
    again = Project(p.base)
    assert deploy.record(again, overview.deployed('0.5.0', newer, names=['alpha']), now + 10)['rc'] == 0
    rec = again.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
    assert rec['commit'] == newer and rec['outcome'] == 'pending' and len(rec['history']) == 1
    assert not alerts.holds(p.db, 'deploy:alpha:0.5.0', now, now + 10)
    deploy.record(again, overview.deployed('0.5.0', newer, names=['alpha']), now + 20)
    assert again.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0'] == rec, 'a true retry keeps its deadline'
    _deploy_catch_up(base, db, '0.5.0', newer, now + 30)
    deploy.tick(Project(p.base), page, now + 30)
    rec = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
    assert rec['closed'] and len(pages) == 1
    assert not alerts.holds(p.db, 'deploy:alpha:0.5.0', now, rec['due'] + 1)
    deploy.tick(p, page, rec['due'] + 1)
    assert len(pages) == 1, 'no missed-takeover alert for a release that arrived'



def test_after_push_deploy_recovered_daemon_returns_to_owned_pending(env, tmp_path):
    from ttp import alerts, deploy, overview, release
    from ttp.project import Project
    p = make(env)
    _deploy_lib('0.5.0')
    _, db = _deploy_project(tmp_path, 'alpha', '0.4.9')
    db.add_task(release.UPGRADE_TASK_TITLE, 'merge', kind='harness')
    db.set_kv('daemon', {'pid': 0, 'host': 'testhost'})
    now = time.time()
    assert deploy.record(p, overview.deployed(names=['alpha']), now)['rc'] == 1
    due = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']['due']
    assert due > now + 3600
    db.set_kv('daemon', {'pid': os.getpid(), 'host': 'testhost'})
    again = Project(p.base)
    for t in (now + 60, now + 120):         # the coordinator's retry, after a restart
        result = deploy.record(again, overview.deployed(names=['alpha']), t)
        assert result['rc'] == 0 and result['projects'][0]['outcome'] == 'pending'
    assert len(p.db.q("SELECT * FROM messages WHERE kind='alert' AND ref NOT LIKE 'deploy-pending:%'")) == 1
    assert [e['key'] for e in alerts.sweep(p.db, now=now + 120)] == ['deploy-behind:alpha']
    rec = p.db.kv(deploy.CHECKS)['deploy:alpha:0.5.0']
    assert rec['due'] == due and len(rec['history']) == 1 and not rec.get('alerted')
    pages, page = _deploy_pager(again)
    deploy.tick(again, page, now + 180)
    assert not pages
    deploy.tick(again, page, due + 1)
    assert len(pages) == 1 and 'missed takeover' in pages[0][1]



def test_failover_review_lines_say_when_a_logout_ended(env):
    """A logged-out cause whose breaker closed since shows its end and the task's status; an open one keeps 'no known end'."""
    from ttp import alerts, failover
    p = make(env)
    now = time.time()
    tid = p.db.add_task("long job", "Run it.", kind="work", tier="standard", provider="claude")
    line = (f"#{tid} long job: left running on claude, which cannot start new work (logged out) with no known end; "
            "a later run of it moves unless its pin is required")
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
           (now - 5 * 3600, "daemon", failover.KIND, "low", line, "handled", tid))
    p.db.set_kv(alerts.BREAKER + "claude", {"open": True, "opened": now - 6 * 3600})
    assert failover.review_lines(p.db, now, where="America/Los_Angeles") == [line]
    p.db.set_kv(alerts.BREAKER + "claude", {"open": False, "opened": now - 6 * 3600, "closed": now - 3.5 * 3600})
    p.db.update_task(tid, status="done")
    got = failover.review_lines(p.db, now, where="America/Los_Angeles")[0]
    assert "no known end" not in got and "(ended " in got and "lasted 2.5 h)" in got, got
    assert got.endswith(f"#{tid} is now done") and (" PDT, " in got or " PST, " in got), got


def test_headline_label_prefix_and_word_clip_in_chain_audit():
    from ttp import headline
    assert headline.restates("triage: box-a hold", "box-a hold now cleared", False)
    assert headline.join("triage: box-a hold", "box-a hold", 80) == "box-a hold"
    out = headline.clip("alpha beta gamma delta " * 5, 50)
    assert out.endswith("…") and len(out) <= 50 and out[:-1].split()[-1] in {"alpha", "beta", "gamma", "delta"}


def test_a_worker_high_notify_reaches_the_coordinator_while_its_run_lives(env, monkeypatch, capsys):
    """`ttp notify --severity high`: synced to the run's escalation file, which the daemon reads each
    tick while the run lives. Each distinct text becomes one high coordinator observation, never a
    user alert; repeats and rereads add nothing, past ESCALATIONS_PER_RUN texts are counted in the
    hand-off, and a run killed before any tick still delivers its lines when it is finished."""
    from ttp import cli, daemon
    from ttp.daemon import Daemon
    from ttp.db import load_result
    from ttp.providers.base import RunUsage as Usage

    def notify(*args) -> int:
        try:
            cli.main(["notify", *args])
        except SystemExit as e:
            return int(e.code or 0)
        return 0

    def escalations(tid: int) -> list:
        return p.db.q("SELECT text, severity, status, kind FROM events WHERE task=? AND fingerprint LIKE 'escalate:%' "
                      "ORDER BY id", (tid,))
    p = make(env)
    d = Daemon(p.base)
    tid = p.db.add_task("probe", "spec", kind="work", tier="standard", origin="coordinator")
    p.db.update_task(tid, status="running")
    run_dir = _note_run(env, monkeypatch, p, task=str(tid))
    rid = p.db.x("INSERT INTO runs(task,role,provider,status,started,dir) VALUES(?,'worker','claude','running',?,?)",
                 (tid, time.time(), str(run_dir)))
    assert notify("--severity", "critical", "x") == 2, "critical is refused"
    assert not (run_dir / daemon.ESCALATE_FILE).exists()
    assert notify("--severity", "high", "device lost mid-run:\n  results at risk") == 0
    assert "coordinator" in capsys.readouterr().out
    assert "escalate: device lost" in (run_dir / "progress.md").read_text()
    assert not (run_dir / daemon.NOTIFY_FILE).exists(), "high never takes the user's notify path"
    d.relay_escalations()
    got = escalations(tid)
    assert len(got) == 1 and got[0]["severity"] == "high" and got[0]["status"] == "queued", got
    assert got[0]["kind"] == "observation" and "device lost mid-run: results at risk" in got[0]["text"]
    # The same text again, an unchanged file, and a reread from scratch (a daemon restart) add nothing.
    assert notify("--severity", "high", "device lost mid-run: results at risk") == 0
    d.relay_escalations()
    d.relay_escalations()
    d._escalated.clear()
    d.relay_escalations()
    assert len(escalations(tid)) == 1
    # The cap: two distinct texts per run; the rest are counted, never queued.
    for i in range(3):
        assert notify("--severity", "high", f"another finding {i}") == 0
    d.relay_escalations()
    assert len(escalations(tid)) == daemon.ESCALATIONS_PER_RUN == 2
    assert not p.db.one("SELECT id FROM messages WHERE kind='alert'"), "the user is never paged directly"
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "probed"}))
    d._finish_worker(dict(p.db.one("SELECT * FROM runs WHERE id=?", (rid,))), Usage(cost_usd=0.1), "ok", run_dir)
    assert len(escalations(tid)) == 2
    assert load_result(p.db.task(tid)["result"])["escalations_dropped"] == 2

    # A run killed before the daemon ever read its file: its run end (here after a reboot) delivers it.
    t2 = p.db.add_task("probe two", "spec", kind="work", tier="standard", origin="coordinator")
    p.db.update_task(t2, status="running")
    run2 = _note_run(env, monkeypatch, p, task=str(t2))
    r2 = p.db.x("INSERT INTO runs(task,role,provider,status,started,dir) VALUES(?,'worker','claude','running',?,?)",
                (t2, time.time(), str(run2)))
    assert notify("--severity", "high", "found corrupt output") == 0
    (run2 / "result.json").write_text(json.dumps({"status": "failed", "summary": "cut short"}))
    d._finish_worker(dict(p.db.one("SELECT * FROM runs WHERE id=?", (r2,))), Usage(cost_usd=0.1), "ok", run2,
                     rebooted=True)
    assert [e["text"].endswith("found corrupt output") for e in escalations(t2)] == [True]
    assert "escalations_dropped" not in load_result(p.db.task(t2)["result"])


def test_worker_low_and_normal_notify_are_unchanged_by_the_escalation_path(env, monkeypatch, capsys):
    """Low and normal stay user alerts posted when the run ends; no escalation file, no event."""
    from ttp import cli, daemon
    p = make(env)
    tid = p.db.add_task("probe", "spec", kind="work", tier="standard", origin="coordinator")
    run_dir = _note_run(env, monkeypatch, p, task=str(tid))
    for sev in ("low", "normal"):
        cli.main(["notify", "--severity", sev, f"{sev} news"])
    assert "sent when this run ends" in capsys.readouterr().out
    assert not (run_dir / daemon.ESCALATE_FILE).exists()
    assert daemon.relay_worker_escalations(p, p.db.task(tid), 9, run_dir) == (0, 0)
    assert daemon.relay_worker_notifies(p, p.db.task(tid), run_dir) == 2
    assert not p.db.one("SELECT id FROM events WHERE fingerprint LIKE 'escalate:%'")


def test_a_long_worker_notify_keeps_whole_sentences_and_names_where_the_full_text_is(env, monkeypatch, capsys):
    """An alert over NOTIFY_CHARS ends after a whole sentence with a pointer to the run's notify file, and
    `ttp notify` warns the worker; a short one is posted as written with no warning."""
    from ttp import cli, daemon
    p = make(env)
    tid = p.db.add_task("probe", "spec", kind="work", tier="standard", origin="coordinator")
    run_dir = _note_run(env, monkeypatch, p, task=str(tid))
    sentence = "The build host needs the new driver before the next run can start. "
    long_text = sentence * 60
    cli.main(["notify", "--severity", "low", long_text])
    assert f"over {daemon.NOTIFY_CHARS} characters" in capsys.readouterr().out
    cli.main(["notify", "--severity", "low", "short news"])
    assert "over" not in capsys.readouterr().out
    assert daemon.relay_worker_notifies(p, p.db.task(tid), run_dir) == 2
    texts = [r["text"] for r in p.db.q("SELECT text FROM messages WHERE direction='out' AND kind='alert'")]
    cut = next(t for t in texts if "The build host" in t)
    assert "[cut: full text in run " in cut and cut.endswith(".sent]")
    body = cut.split(" [cut:")[0].removeprefix(f"#{tid} probe: ")
    assert len(body) + len(" [cut: full text in run run-demo-1, notify.jsonl.sent]") <= daemon.NOTIFY_CHARS
    assert body.endswith("start.") and len(body) % len(sentence.strip() + " ") == len(sentence.strip()), body[-80:]
    assert daemon.clip_notify("one two three " * 400, "7").split(" [cut:")[0].split()[-1] in ("one", "two", "three")
    assert daemon.clip_notify("a  b\nc", "7") == "a b c"


def _held_notify_run(env, monkeypatch, p, title="sign in", status="blocked", sev="normal", kind="work",
                     priority=3, **extra):
    """A task whose run left one `ttp notify` and then handed off with `status` (plus `extra`); the run
    ended (_finish_worker, inside a transaction as every daemon call site runs it)."""
    from ttp import cli
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    tid = p.db.add_task(title, "spec", kind=kind, tier="standard", origin="coordinator")
    p.db.update_task(tid, status="running", priority=priority)
    run_dir = _note_run(env, monkeypatch, p, task=str(tid))
    cli.main(["notify", "--severity", sev, "need the tag moved or the guard lifted"])
    (run_dir / "result.json").write_text(json.dumps({"status": status, "summary": "needs a sign-in",
                                                     "question": "sign in?", "retry_when": "true", **extra}))
    d = Daemon(p.base)
    with d.p.db.tx():
        d._finish_worker({"task": tid, "note": None}, Usage(cost_usd=0.1), "ok", run_dir)
    return tid, run_dir


def test_a_blocked_runs_normal_notify_goes_to_the_coordinator_first(env, monkeypatch, capsys):
    """A normal notify from a blocked run makes one ride-along coordinator item and no user message; an
    ask naming its task within the hold leaves only the ask; the notify is never posted after."""
    from ttp import coordinator as coord, daemon, alerts, workernotify
    p = make(env)
    tid, run_dir = _held_notify_run(env, monkeypatch, p)
    assert "goes to the coordinator first" in capsys.readouterr().out
    assert not p.db.one("SELECT id FROM messages WHERE direction='out'")
    evs = p.db.q("SELECT * FROM events WHERE kind=?", (workernotify.KIND,))
    assert len(evs) == 1 and evs[0]["status"] == "queued" and evs[0]["task"] == tid
    assert alerts.rides_along(dict(evs[0])), "it rides on the hand-off's turn, never one of its own"
    data = json.loads(evs[0]["data"])
    assert data["task"] == tid and data["text"] == f"#{tid} sign in: need the tag moved or the guard lifted"
    assert (run_dir / (daemon.NOTIFY_FILE + ".sent")).exists()
    assert daemon.relay_worker_notifies(p, p.db.task(tid), run_dir) == 0, "a second finish holds nothing new"
    assert coord.apply(p, [{"type": "ask_user", "text": f"#{tid} needs a sign-in: sign in now?",
                            "blocking": "access", "recommendation": "yes"}]) == []
    assert workernotify.post_due(p.db, time.time() + 10 * workernotify.HOLD_S) == 0
    assert [m["kind"] for m in p.db.q("SELECT kind FROM messages WHERE direction='out'")] == ["ask"]
    assert p.db.one("SELECT status FROM events WHERE id=?", (evs[0]["id"],))["status"] == "handled"


def test_a_worker_notify_from_a_hand_off_that_starts_no_turn_is_posted_at_once(env, monkeypatch):
    """A waiting hand-off (wait_kind user: a sign-in link or device code) and a routine needs_review one
    (the daemon queues the review) record their event 'handled' and start no coordinator turn: their
    normal notify reaches the user when the run ends, not 15 min later, and nothing stays held."""
    from ttp import workernotify
    from ttp.daemon import Daemon
    p = make(env)
    tid, _ = _held_notify_run(env, monkeypatch, p, status="waiting", wait_kind="user", waiting_for="a sign-in")
    assert p.db.one("SELECT status FROM events WHERE kind='task_waiting' AND task=?", (tid,))["status"] == "handled"
    rid = p.db.add_task("Review", "spec", kind="review", tier="standard", origin="daemon")
    monkeypatch.setattr(Daemon, "_auto_review", lambda self, task, summary, add=True: (rid, True))
    monkeypatch.setattr(Daemon, "_fix_without_commits", lambda self, task: [])
    code, _ = _held_notify_run(env, monkeypatch, p, title="code one", status="needs_review", kind="code", priority=1)
    assert p.db.one("SELECT status FROM events WHERE kind='task_review' AND task=?", (code,))["status"] == "handled"
    got = sorted(m["text"] for m in p.db.q("SELECT text FROM messages WHERE direction='out' AND kind='alert'"))
    assert got == [f"#{tid} sign in: need the tag moved or the guard lifted", f"#{code} code one: need the tag moved or the guard lifted"]
    assert p.db.kv(workernotify.KV) == []
    assert not p.db.one("SELECT id FROM events WHERE kind=? AND status='queued'", (workernotify.KIND,))
    assert workernotify.post_due(p.db, time.time() + 10 * workernotify.HOLD_S) == 0
    assert len(p.db.q("SELECT id FROM messages WHERE kind='alert'")) == 2, "posted once"


def test_a_held_worker_notify_is_posted_once_after_the_hold_across_a_restart(env, monkeypatch):
    """No coordinator action: posted unchanged exactly once after notify.hold_s, even when the daemon
    restarts during the hold (the hold is in kv); an ask on another task does not count."""
    from ttp import coordinator as coord, workernotify
    from ttp.daemon import Daemon
    p = make(env)
    tid, _ = _held_notify_run(env, monkeypatch, p, status="failed")
    other = p.db.add_task("other", "spec", kind="work", tier="standard", origin="coordinator")
    coord.apply(p, [{"type": "reply", "text": f"#{other} is done"}])
    Daemon(p.base).post_held_notifies()   # a restarted daemon, inside the hold: nothing yet, nothing lost
    assert not p.db.one("SELECT id FROM messages WHERE kind='alert'")
    assert len(p.db.kv(workernotify.KV)) == 1
    later = time.time() + workernotify.HOLD_S + 1
    assert workernotify.post_due(Daemon(p.base).p.db, later) == 1
    assert workernotify.post_due(Daemon(p.base).p.db, later + 60) == 0
    got = p.db.q("SELECT text, severity FROM messages WHERE kind='alert'")
    assert [(m["text"], m["severity"]) for m in got] == [(f"#{tid} sign in: need the tag moved or the guard lifted", "normal")]
    assert not p.db.one("SELECT id FROM events WHERE kind=? AND status='queued'", (workernotify.KIND,))
    # A damaged hold list never stops the tick step: a bad entry is posted, junk is skipped.
    p.db.set_kv(workernotify.KV, [{"task": tid, "text": f"#{tid} damaged", "due": "soon"}, "junk"])
    assert workernotify.post_due(p.db) == 1 and p.db.kv(workernotify.KV) == []


def test_a_held_worker_notify_dropped_by_task_update_keeps_the_tasks_reason(env, monkeypatch):
    """`task_update` text 'notify dropped: ...' drops the held notify and touches neither the blocked
    reason nor the spec; a done run's and a low notify keep the run-end post."""
    from ttp import coordinator as coord, workernotify
    p = make(env)
    tid, _ = _held_notify_run(env, monkeypatch, p, status="needs_review")
    before = p.db.task(tid)
    assert coord.apply(p, [{"type": "task_update", "id": tid, "text": "Notify dropped: the review settles it"}]) == []
    after = p.db.task(tid)
    assert (after["spec"], after["blocked_reason"]) == (before["spec"], before["blocked_reason"])
    assert p.db.kv(workernotify.KV) == []
    assert workernotify.post_due(p.db, time.time() + 10 * workernotify.HOLD_S) == 0
    assert not p.db.one("SELECT id FROM messages WHERE kind='alert'")
    done, _ = _held_notify_run(env, monkeypatch, p, title="done one", status="done")
    low, _ = _held_notify_run(env, monkeypatch, p, title="low one", status="blocked", sev="low")
    assert sorted(m["text"] for m in p.db.q("SELECT text FROM messages WHERE kind='alert'")) == [
        f"#{done} done one: need the tag moved or the guard lifted", f"#{low} low one: need the tag moved or the guard lifted"]
    assert len(p.db.q("SELECT id FROM events WHERE kind=?", (workernotify.KIND,))) == 1


def _blocked_on(env, p, question, *, target_status="queued", extra="", target=None):
    """A running task hands off `blocked` with `question`; a second task (`target`, made in
    `target_status` unless given) is the one it names as {t}; {me} is the task itself."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    if not (p.config().get("delivery") or {}).get("push_branch"):
        p.set_config("delivery.push_branch", "origin/proj")
    if target is None:
        target = p.db.add_task("the change it needs", "s", origin="coordinator")
        p.db.update_task(target, status=target_status)
    tid = p.db.add_task("needs it", "s", origin="coordinator")
    p.db.update_task(tid, status="running")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(
        {"status": "blocked", "summary": "stuck", "question": question.format(t=target, u=target + 50, me=tid)}))
    Daemon(p.base)._finish_worker({"task": tid, "note": None}, Usage(cost_usd=1.0), "ok", run_dir)
    return tid, target


def test_a_hand_off_blocked_only_on_one_task_landing_becomes_a_landed_wait(env):
    p = make(env)
    tid, target = _blocked_on(env, p, "Re-queue me after #{t} lands on the push branch")
    row = p.db.task(tid)
    result = json.loads(row["result"])
    assert row["status"] == "queued" and result["status"] == "waiting"
    assert result["retry_when"] == f"landed:#{target}" and "Re-queue me after" in result["summary"]
    ev = p.db.one("SELECT * FROM events WHERE kind='task_wait_landed' AND task=?", (tid,))
    assert ev["severity"] == "low" and ev["status"] == "handled"
    assert not p.db.q("SELECT * FROM events WHERE task=? AND kind='task_blocked'", (tid,))


def test_a_branch_name_counts_as_the_named_task(env):
    p = make(env)
    tid, target = _blocked_on(env, p, "waiting for ttp/t{t}-fix to be merged")
    assert json.loads(p.db.task(tid)["result"])["retry_when"] == f"landed:#{target}"


@pytest.mark.parametrize("question", ["Is #{t} really landed, or #{u}?", "Need a decision about #{t}",
                                      "Need credentials for the box", "Is the thing landed?",
                                      "Need ssh credentials for the box; also #{t} must land first",
                                      "Blocked until the user merges PR #{t}",
                                      "Ask #{t} must be answered before this can be pushed",
                                      "Should I wait for #{t} to land or revert it?",
                                      "owner/repo#{t} must be merged upstream",
                                      "Which approach do you prefer? Also #{t} must land first.",
                                      "Can you re-queue me once #{t} lands?",
                                      "Re-queue me after #{t} lands, then #{u} too",
                                      "Re-queue me after #{me} lands",
                                      "Re-queue me after #{u} lands"])
def test_a_blocked_hand_off_that_is_not_one_task_landing_stays_blocked(env, question):
    p = make(env)
    tid, _ = _blocked_on(env, p, question)
    assert p.db.task(tid)["status"] == "blocked"
    assert json.loads(p.db.task(tid)["result"])["status"] == "blocked"


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_a_blocked_hand_off_on_a_failed_or_cancelled_task_stays_blocked(env, state):
    p = make(env)
    tid, _ = _blocked_on(env, p, "Re-queue me after #{t} lands", target_status=state)
    assert p.db.task(tid)["status"] == "blocked"


def _no_network(monkeypatch):
    """Every git fetch, ls-remote, pull or push started while handling the result, recorded."""
    calls, real = [], subprocess.run

    def run(cmd, *a, **k):
        if isinstance(cmd, (list, tuple)) and {"fetch", "ls-remote", "pull", "push"} & {str(c) for c in cmd}:
            calls.append(cmd)
        return real(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_a_blocked_hand_off_on_an_already_landed_task_stays_blocked(env, monkeypatch):
    """Its landing is on the local push-branch ref: a wait would pass at once, so no wait is made."""
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    target, path, branch = _code_task(p, "feature")
    _commit(path, "feature.txt", "feature\n")
    _git_out(path, "push", "-q", "origin", "HEAD:proj")
    _git_out(repo, "fetch", "-q", "origin")
    calls = _no_network(monkeypatch)
    tid, _ = _blocked_on(env, p, "Re-queue me after #{t} lands", target=target)
    assert p.db.task(tid)["status"] == "blocked" and not calls, calls


def test_a_blocked_hand_off_stays_blocked_when_the_push_branch_is_unknown(env, monkeypatch):
    """No push branch: its `landed:#<id>` probe could never pass, so no wait is made."""
    from ttp import landed
    monkeypatch.setattr(landed, "_push_ref", lambda p, repo: (_ for _ in ()).throw(ValueError("no target")))
    p = make(env)
    tid, _ = _blocked_on(env, p, "Re-queue me after #{t} lands")
    assert p.db.task(tid)["status"] == "blocked"


def test_the_landed_check_on_a_blocked_hand_off_reads_local_refs_only(env, monkeypatch):
    """A done target not on the local push-branch ref converts with no fetch: the wait's probe fetches."""
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    target, path, branch = _code_task(p, "feature")
    _commit(path, "feature.txt", "feature\n")
    calls = _no_network(monkeypatch)
    tid, _ = _blocked_on(env, p, "Re-queue me after #{t} lands", target=target)
    assert json.loads(p.db.task(tid)["result"])["retry_when"] == f"landed:#{target}"
    assert not calls, calls


def test_outage_facts_state_the_start_duration_actor_task_and_what_was_tried(env):
    """outagemsg.facts: one wording for every outage message, for the owner acting, the owner paused
    with the fallback holding a tracked task, and nobody acting."""
    from ttp import outagemsg
    t0 = 1_790_000_000.0
    owner = outagemsg.facts(t0, t0 + 4 * 3600, outagemsg.actor("alpha", "owner"), "UTC",
                            tried=["recovery page 1 to alpha"], next_step="alpha recovers it")
    assert owner.startswith(f"Since {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t0))} UTC (4.0 h so far).")
    assert "Acting now: alpha (owner)." in owner and "Tracked task: none." in owner
    assert "Tried: recovery page 1 to alpha." in owner and owner.endswith("Next: alpha recovers it.")
    fallback = outagemsg.facts(t0, t0 + 1500, outagemsg.actor("beta", "fallback", "alpha cannot act: it is paused"),
                               "UTC", task="#42", due=t0 + 3 * 3600)
    assert "(25 min so far)" in fallback and "Acting now: beta (fallback; alpha cannot act: it is paused)." in fallback
    assert f"Tracked task: #42, due {time.strftime('%H:%M', time.gmtime(t0 + 3 * 3600))} UTC." in fallback
    assert "Tried: nothing yet." in fallback
    for acting in (outagemsg.actor(None), outagemsg.actor("the user"), ""):
        nobody = outagemsg.facts(t0, t0 + 2 * 86400, acting, "UTC", task="not a task", due="soon")
        assert "(2.0 d so far)" in nobody and "Acting now: nobody: escalating" in nobody, nobody
        assert "Tracked task: none." in nobody, "a task id or due time that is not one is left out"


def test_a_bare_nothing_was_changed_outage_message_never_goes_out_without_an_actor(env):
    from ttp import outagemsg
    from ttp.daemon import Daemon
    bare = ("Device held for 4 h on box-a. Nothing was changed: the owner is paused and the fallback "
            "was sent a note.")
    assert outagemsg.bare(bare) and outagemsg.bare("box-a down; sent the fallback a note.")
    assert not outagemsg.bare(bare + " Acting now: beta (fallback).")
    assert outagemsg.ensure_actor(bare).endswith("Acting now: nobody: escalating to the user.")
    p = make(env)
    d = Daemon(p.base)
    for key in ("outage:box-a", "machine:box-a:held", "heal:dev", "heal-hold:dev", "network:unreachable"):
        d.alert(key, bare, "high")
        got = p.db.one("SELECT text FROM messages WHERE kind='alert' AND ref=?", (key,))["text"]
        assert got.startswith(bare) and "Acting now: nobody: escalating" in got, (key, got)
    d.alert("box-a-gone", bare, "high", outage=True)
    assert "Acting now:" in p.db.one("SELECT text FROM messages WHERE kind='alert' AND ref='box-a-gone'")["text"]


def test_an_alert_off_the_outage_paths_is_never_tagged_with_an_actor_by_its_words(env):
    """Only outage paths opt in (a key prefix or outage=True): 'held', 'down', 'owner', 'recovery' in a
    task title or a push message do not make an alert about an outage."""
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    texts = {
        "root-checkout:7": ("The project root's checkout (/repo) was left with uncommitted changes to 1 tracked "
                            "path it did not have before: a.py after run 3 of task #7 (Fix held device recovery "
                            "when the owner is down), which worked in the project root. Nothing was changed; this "
                            "clears once the checkout is back and those paths are clean."),
        "push-held": "Push held: nothing was changed.",
        "hold-stale:3": "Run 3 has held box-a for 5.0 h; nothing was changed, as a job may still use it.",
    }
    for key, text in texts.items():
        d.alert(key, text, "low", every_s=0)
        got = p.db.one("SELECT text FROM messages WHERE kind='alert' AND ref=?", (key,))["text"]
        assert got == text, (key, got)
    d.alert("outage:box-b", texts["push-held"], "high", outage=False)
    assert p.db.one("SELECT text FROM messages WHERE kind='alert' AND ref='outage:box-b'")["text"] == texts["push-held"]


def test_machine_pages_and_status_say_how_long_and_who_acts_now(env):
    """A machine condition's page names its start, duration so far and the actor at each step: the owner,
    the fallback once the owner cannot act (naming the outage task queued in it), then nobody."""
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    from ttp import responsibilities
    from ttp.daemon import Daemon
    alpha = make(env, "alpha")
    mm.add("box-a", tags="device")
    mm.set_recovery("box-a", owner="alpha", fallback="beta")
    t0 = time.time() - 6 * 3600
    ml.report("gamma", "box-a", "held", "device held, no holder", now=t0)
    able = {"alpha": (False, "it is paused"), "beta": (True, "")}
    first = t0 + ml.GRACE_S

    def recovery(at):   # every page goes out; the recovery pages are returned
        got = ml.route(at, able=able.get, healthy=lambda *a: [])
        for x in got:
            ml.delivered(x)
        return [x for x in got if x["kind"] == "machine_condition"]
    pages = recovery(first)
    assert [x["target"] for x in pages] == ["alpha"]
    text = pages[0]["text"]
    assert "Machine box-a held" in text and "(30 min so far)" in text and "Acting now: alpha (owner)." in text, text
    assert "Tried: nothing yet." in text and "Tracked task: none." in text and "Next: alpha checks" in text, text
    # The owner cannot act: the outage task (outagetask.py) is queued in the fallback; later pages name it.
    ml.report("gamma", "box-a", "held", "device held, no holder", now=first + 60)
    recovery(first + 60)
    later = first + 60 + ml.UNAVAILABLE_S
    pages = recovery(later)
    assert [x["target"] for x in pages] == ["beta"]
    text = pages[0]["text"]
    assert "Acting now: beta (fallback; alpha cannot act: it is paused)." in text, text
    assert f"Tracked task: outage:box-a:held@{int(t0)} in beta, due " in text, text
    assert "Tried: recovery page 1 to alpha." in text and "(1.0 h so far)" in text, text
    line = responsibilities.machine_lines(next(r for r in responsibilities.machine_status("box-a")
                                               if r["alias"] == "box-a"))
    cond = next(x for x in line if x.startswith("  condition: "))
    assert "so far; seen by gamma" in cond and "Acting now: beta (fallback)" in cond, cond
    assert f"Tracked task: outage:box-a:held@{int(t0)} in beta" in cond, cond
    able["beta"] = (False, "its daemon is stopped")
    ml.report("gamma", "box-a", "held", now=later + 60)
    recovery(later + 60)
    pages = recovery(later + 60 + ml.UNAVAILABLE_S)
    assert [x["target"] for x in pages] == [ml.USER]
    text = pages[0]["text"]
    assert "Acting now: nobody: escalating to the user (beta cannot act: its daemon is stopped)." in text, text
    assert "recovery page 1 to alpha; recovery page 2 to beta" in text, text
    Daemon(alpha.base)._machine_page(pages[0], later)
    got = alpha.db.one("SELECT text FROM messages WHERE kind='alert' AND ref=?", (pages[0]["key"],))["text"]
    assert got.startswith("Outage: Machine box-a held") and got.count("Acting now:") == 1, got
    # A page recorded before this wording still names the actor.
    Daemon(alpha.base)._machine_page({**pages[0], "key": "machine:old", "text": "Machine box-a held."}, later)
    old = alpha.db.one("SELECT text FROM messages WHERE kind='alert' AND ref='machine:old'")["text"]
    assert old == "Outage: Machine box-a held. Acting now: nobody: escalating to the user.", old

def _due(p, name):
    p.db.x("UPDATE schedules SET next_run=? WHERE name=?", (time.time() - 1, name))


def _settle(d, name, within=20.0):
    """Tick the schedules until `name`'s run is recorded; its row."""
    end = time.monotonic() + within
    d.run_schedules()
    while name in d._sched_runs and time.monotonic() < end:
        d.run_schedules()
    assert name not in d._sched_runs, f"schedule {name} still running after {within} s"
    return d.p.db.one("SELECT * FROM schedules WHERE name=?", (name,))


def _proc_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat = f"/proc/{pid}/stat"
    return not os.path.exists(stat) or open(stat).read().rsplit(") ", 1)[1][0] != "Z"


def test_a_slow_command_schedule_never_holds_the_tick(env, monkeypatch):
    """A command that runs far longer than a tick goes on off the tick: the tick's later steps (message
    handling, dispatch) still run within seconds, and its result is recorded on a later tick."""
    from ttp import daemon as dm, schedule as sched
    p = make(env)
    sched.upsert(p.db, "slow", "command", "1h", payload={"command": "sleep 4; echo '{\"text\": \"done\"}'",
                                                        "timeout_s": 60})
    _due(p, "slow")
    d = dm.Daemon(p.base)
    later = []
    monkeypatch.setattr(d, "maybe_coordinate", lambda: later.append("coordinate"))
    monkeypatch.setattr(d, "dispatch", lambda: later.append("dispatch"))
    t0 = time.monotonic()
    d.tick()
    assert time.monotonic() - t0 < dm.SCHEDULE_WAIT_S + 3, "the tick waited for the slow schedule"
    assert later == ["coordinate", "dispatch"] and "slow" in d._sched_runs
    assert p.db.one("SELECT last_run FROM schedules WHERE name='slow'")["last_run"] is None
    row = _settle(d, "slow")
    assert row["last_status"] == "ok (1 observations)" and row["last_run"]


def test_a_command_schedule_past_its_timeout_has_its_group_killed_and_counts_as_failed(env, tmp_path):
    """Its whole process group is killed (the shell's background child too) and the run is a failed
    one: an error observation, and two in a row queue the usual fix task."""
    from ttp import daemon as dm, schedrun, schedule as sched, screen as scr
    p = make(env)
    pidfile = tmp_path / "child.pid"
    sched.upsert(p.db, "hangs", "command", "1h", payload={
        "command": f"sleep 60 & echo $! > {pidfile}; wait", "timeout_s": 1})
    d = dm.Daemon(p.base)
    for n in (1, 2):
        _due(p, "hangs")
        row = _settle(d, "hangs")
        assert row["last_status"] == "error: timed out after 1 s", row["last_status"]
        child = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while _proc_alive(child) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _proc_alive(child), "the command's background child outlived its timeout"
    assert p.db.q("SELECT id FROM issues WHERE source=? AND status='open'", (scr.error_source("watcher:hangs"),))
    assert "hangs" in (p.db.kv(d.SCHEDULE_FIXES_KEY) or {}), "two failed runs in a row queue the fix task"
    assert not p.db.kv(schedrun.GROUPS_KEY), "an ended group is no longer kept"


def test_a_schedule_still_running_at_its_next_due_time_is_not_started_twice(env, tmp_path):
    from ttp import daemon as dm, schedule as sched
    p = make(env)
    count = tmp_path / "starts"
    sched.upsert(p.db, "busy", "command", "1m", payload={"command": f"echo x >> {count}; test $(wc -l < {count}) -gt 1 || sleep 5",
                                                        "timeout_s": 60})
    d = dm.Daemon(p.base)
    for _ in range(2):   # 4 s at most: the first run takes 5
        _due(p, "busy")
        d.run_schedules()
    assert count.read_text().count("x") == 1 and "busy" in d._sched_runs
    _settle(d, "busy")
    _due(p, "busy")
    _settle(d, "busy")
    assert count.read_text().count("x") == 2, "once it ended it runs again when due"


def test_replay_a_hanging_gh_in_the_pr_watcher_does_not_stall_the_tick(env, monkeypatch):
    """Replay of a tick stalled in run_schedules: the builtin prs watcher sat in a gh call (subprocess
    communicate) that did not answer. The tick now goes on; a run past its timeout is recorded failed
    and its late result dropped, and no second run starts while the hung one still goes."""
    from ttp import daemon as dm, schedule as sched, watchers
    p = make(env)
    p.db.x("INSERT INTO tasks(title,kind,status,pr_url,created) VALUES(?,?,?,?,?)",
           ("t", "code", "done", "https://github.com/acme/widgets/pull/1", time.time()))
    gate, calls, answered = threading.Event(), [], []

    def hung_gh(args, cwd):
        calls.append(args[0])
        gate.wait(120)
        answered.append(1)
        return None
    monkeypatch.setattr(watchers, "_gh", hung_gh)
    monkeypatch.setattr(dm, "SCHEDULE_GRACE_S", 0)
    sched.upsert(p.db, "prs", "watcher", "5m", payload={"builtin": "prs", "deadline_s": 1})
    _due(p, "prs")
    d = dm.Daemon(p.base)
    later = []
    monkeypatch.setattr(d, "dispatch", lambda: later.append("dispatch"))
    try:
        d.tick()
        assert later == ["dispatch"] and not answered, "the tick went on while the gh call still hung"
        assert _wait_for(lambda: calls, 60), "the run reaches its gh call"
        assert _wait_for(lambda: d.run_schedules() or d._sched_runs["prs"].timed_out, 60), "its deadline passes"
        row = p.db.one("SELECT * FROM schedules WHERE name='prs'")
        assert row["last_status"] == "error: timed out after 1 s", row["last_status"]
        _due(p, "prs")
        d.run_schedules()
        assert len(calls) == 1 and not answered, "the hung run is not started again while it still goes"
    finally:
        gate.set()
    _settle(d, "prs")
    assert p.db.one("SELECT last_status FROM schedules WHERE name='prs'")["last_status"].startswith("error: timed out")


def test_a_command_schedule_killed_by_a_daemon_stop_records_nothing_and_stays_due(env):
    """The stop kills the run's group; the command then ends -9, which is not its result: no error
    issue, no event to wake the coordinator, no last_run. The next daemon runs it again."""
    from ttp import daemon as dm, schedrun, schedule as sched, screen as scr
    p = make(env)
    sched.upsert(p.db, "long", "command", "1h", payload={"command": "sleep 60", "timeout_s": 120})
    _due(p, "long")
    d = dm.Daemon(p.base)
    d.run_schedules()
    run = d._sched_runs["long"]
    assert _wait_for(lambda: p.db.kv(schedrun.GROUPS_KEY), 10)
    events = p.db.one("SELECT COUNT(*) n FROM events")["n"]
    assert schedrun.stop(p.db, list(d._sched_runs.values())), "the stop killed its group"
    assert run.done.wait(5)
    time.sleep(1)
    d.run_schedules()
    assert "long" not in d._sched_runs
    assert not p.db.q("SELECT id FROM issues WHERE source=?", (scr.error_source("watcher:long"),))
    assert p.db.one("SELECT COUNT(*) n FROM events")["n"] == events, "the kill queued an event"
    row = p.db.one("SELECT last_run, next_run FROM schedules WHERE name='long'")
    assert row["last_run"] is None and row["next_run"] <= time.time(), "it stays due"


def test_a_heal_fix_killed_by_a_daemon_stop_does_not_escalate_and_rechecks_next_start(env):
    from ttp import daemon as dm, heal, schedrun, schedule as sched
    p = make(env)
    sched.upsert(p.db, "svc", "command", "5m", payload={"heal": {
        "check": "false", "fix": "sleep 60", "grace_s": 0, "settle_s": 600}})
    _due(p, "svc")
    d1 = dm.Daemon(p.base)
    d1.run_schedules()
    run = d1._sched_runs["svc"]
    assert _wait_for(lambda: heal.state(p.db, "svc").get("phase") == "fixing" and p.db.kv(schedrun.GROUPS_KEY), 10)
    assert schedrun.stop(p.db, list(d1._sched_runs.values()))
    assert run.done.wait(5)
    d1.run_schedules()
    st = heal.state(p.db, "svc")
    assert st.get("phase") == "fixing" and "fix_rc" not in st and not st.get("task"), st
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Self-fix%'"), "the killed fix escalated"
    assert p.db.one("SELECT last_run FROM schedules WHERE name='svc'")["last_run"] is None
    row = _settle(dm.Daemon(p.base), "svc")
    assert row["last_status"] == "unhealthy (fix interrupted; rechecking)", row["last_status"]
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Self-fix%'")


def test_a_run_killed_at_the_ticks_backstop_is_recorded_once_as_timed_out(env):
    """The tick's backstop (past the run's own bounds) records the timeout and kills the group; the
    command then ends -9 in its thread, which is not a second failure to record."""
    from ttp import daemon as dm, schedrun, schedule as sched, screen as scr
    p = make(env)
    sched.upsert(p.db, "long", "command", "1h", payload={"command": "sleep 60", "timeout_s": 120})
    _due(p, "long")
    d = dm.Daemon(p.base)
    d.run_schedules()
    run = d._sched_runs["long"]
    assert _wait_for(lambda: p.db.kv(schedrun.GROUPS_KEY), 10)
    run.deadline = time.monotonic()
    d.run_schedules()
    assert run.done.wait(5)
    time.sleep(0.5)
    d.run_schedules()
    assert "long" not in d._sched_runs
    titles = [r["title"] for r in p.db.q("SELECT title FROM issues WHERE source=?", (scr.error_source("watcher:long"),))]
    assert titles and not any("rc=-9" in t for t in titles), titles
    assert p.db.one("SELECT last_status FROM schedules WHERE name='long'")["last_status"].startswith("error: timed out")


def test_a_timed_out_run_whose_thread_never_ends_is_observed_once_more_as_stuck(env, monkeypatch):
    """A builtin watcher stuck in Python ignores the backstop's kill, so its schedule cannot run again:
    once it is still going STUCK_FACTOR x its timeout after the kill, a second, keyed issue says so, once."""
    import threading
    from ttp import daemon as dm, schedrun, schedule as sched, screen as scr, watchers
    p = make(env)
    release, calls = threading.Event(), []

    def stuck(host, name, payload):
        calls.append(name)
        release.wait(30)
        return "ok"
    monkeypatch.setattr(watchers, "run_builtin", stuck)
    sched.upsert(p.db, "spin", "watcher", "1h", payload={"deadline_s": 5})
    _due(p, "spin")
    d = dm.Daemon(p.base)
    try:
        d.run_schedules()
        run = d._sched_runs["spin"]
        assert _wait_for(lambda: calls, 5)
        source = scr.error_source("watcher:spin")
        issues = lambda: p.db.q("SELECT title, count, watch_key FROM issues WHERE source=?", (source,))
        run.deadline = time.monotonic()
        d.run_schedules()
        assert run.timed_out and not run.done.is_set() and len(issues()) == 1, issues()
        d.run_schedules()
        assert len(issues()) == 1 and not run.stuck, "stuck reported before STUCK_FACTOR x its timeout"
        run.killed_at -= schedrun.STUCK_FACTOR * run.timeout
        d.run_schedules()
        d.run_schedules()
        keys = sorted(r["watch_key"] for r in issues())
        assert run.stuck and keys == ["schedule-stuck:spin", "schedule-timeout:spin"], issues()
        stuck_rows = [r for r in issues() if r["watch_key"] == "schedule-stuck:spin"]
        assert stuck_rows[0]["count"] == 1 and "still going" in stuck_rows[0]["title"], stuck_rows
        _due(p, "spin")
        d.run_schedules()
        assert calls == ["spin"], "a second run started while the stuck one goes on"
    finally:
        release.set()
    assert run.done.wait(5)
    d.run_schedules()
    assert "spin" not in d._sched_runs


def test_a_heal_fix_killed_at_the_ticks_backstop_does_not_escalate_its_kill(env):
    from ttp import daemon as dm, heal, schedrun, schedule as sched
    p = make(env)
    sched.upsert(p.db, "svc", "command", "5m", payload={"heal": {
        "check": "false", "fix": "sleep 60", "grace_s": 0, "settle_s": 600}})
    _due(p, "svc")
    d = dm.Daemon(p.base)
    d.run_schedules()
    run = d._sched_runs["svc"]
    assert _wait_for(lambda: heal.state(p.db, "svc").get("phase") == "fixing" and p.db.kv(schedrun.GROUPS_KEY), 10)
    run.deadline = time.monotonic()
    d.run_schedules()
    assert run.done.wait(5)
    d.run_schedules()
    st = heal.state(p.db, "svc")
    assert "fix_rc" not in st and not st.get("task"), st
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE 'Self-fix%'"), "the backstop's kill escalated"
    assert p.db.one("SELECT last_status FROM schedules WHERE name='svc'")["last_status"].startswith("error: timed out")


def test_a_restarted_daemon_kills_the_groups_its_predecessors_runs_left_and_runs_them_once_more(env, tmp_path):
    from ttp import daemon as dm, schedrun, schedule as sched
    p = make(env)
    first = tmp_path / "first"
    sched.upsert(p.db, "long", "command", "1h", payload={
        "command": f"test -f {first} || {{ touch {first}; exec sleep 60; }}", "timeout_s": 120})
    _due(p, "long")
    d1 = dm.Daemon(p.base)
    d1.run_schedules()
    groups = p.db.kv(schedrun.GROUPS_KEY) or {}
    assert len(groups) == 1 and "long" in d1._sched_runs
    pid = int(next(iter(groups)))
    assert p.db.one("SELECT last_run FROM schedules WHERE name='long'")["last_run"] is None
    d2 = dm.Daemon(p.base)   # d1 is gone: its tick never records that run
    row = _settle(d2, "long")
    # SIGKILL lands asynchronously: on a loaded host the process can outlive the kill call briefly.
    assert _wait_for(lambda: not _proc_alive(pid), 10), "the earlier daemon's command was killed"
    assert row["last_status"] == "ok (0 observations)", "the schedule ran once more, recorded once"


def test_the_desktop_notifier_alarms_once_when_a_remote_host_stays_unreachable_and_once_on_recovery(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from ttp import notifier, timefmt
    monkeypatch.setattr(notifier, "load_registry", lambda: {"projects": {
        "a1": {"dir": "/w/a1", "host": "host-a"}, "a2": {"dir": "/w/a2", "host": "host-a"},
        "b1": {"dir": "/w/b1", "host": "host-b"}}})
    up = {"host-a": True, "host-b": True}
    monkeypatch.setattr(notifier, "_remote_alerts",
                        lambda entry, name, after, floor, *a: ([], True, None) if up[entry["host"]] else (None, False, None))
    monkeypatch.setattr(timefmt, "ambient", lambda: "Europe/Berlin")
    shown = []
    monkeypatch.setattr(notifier, "show", lambda title, body, url=None, **kw: shown.append(body))
    t0, state = 1_800_000_000, {}

    def poll(t, st=None):
        return notifier.run_once(json.loads(json.dumps(st if st is not None else state)), "high", 1200, now=t0 + t)

    def polls(a, b):   # one poll a minute, as the notifier does
        st = state
        for t in [*range(a, b, 60), b]:
            st = poll(t, st)
        return st

    state = poll(0)
    up["host-a"] = False
    state = polls(60, 60 + 1199)
    assert shown == [], "a failure under the threshold alarmed"
    up["host-a"] = True
    state = poll(1300)
    assert shown == [], "a short blip alarmed or announced a recovery"
    up["host-a"] = False
    state = polls(1400, 1400 + 1200)
    since = datetime.fromtimestamp(t0 + 1400, ZoneInfo("Europe/Berlin")).strftime("%H:%M %Z")
    assert shown == [f"host-a unreachable since {since}; its projects cannot page"], shown
    for t in (2700, 2800, 5000):
        state = poll(t)
    # A restart reloads the state file: still one alarm.
    state = poll(5100, json.loads(json.dumps(state)))
    assert len(shown) == 1, shown
    up["host-a"] = True
    state = poll(5200)
    state = poll(5300)
    assert shown[1:] == ["host-a answers again; its projects can page again"], shown
    # Hosts are tracked apart: host-b going down does not touch host-a, and back.
    up["host-b"] = False
    state = polls(6000, 7200)
    assert len(shown) == 3 and shown[2].startswith("host-b unreachable since"), shown
    assert state["_hosts"]["host-a"].get("alarmed") is None and state["_hosts"]["host-b"]["alarmed"]


def test_the_desktop_notifier_starts_a_host_down_streak_anew_after_a_gap_between_polls(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from ttp import notifier, timefmt
    monkeypatch.setattr(timefmt, "ambient", lambda: "Europe/Berlin")
    shown = []
    monkeypatch.setattr(notifier, "show", lambda title, body, url=None, **kw: shown.append(body))
    t0, st = 1_800_000_000, {}
    notifier._track_hosts(st, {"h": True}, t0, 1200)
    notifier._track_hosts(st, {"h": False}, t0 + 60, 1200)
    # The laptop sleeps for hours; on wake the network is not up yet for one poll.
    wake = t0 + 60 + 15 * 3600
    notifier._track_hosts(st, {"h": False}, wake, 1200)
    assert shown == [], "a failure before and after a long gap alarmed at once"
    notifier._track_hosts(st, {"h": True}, wake + 60, 1200)
    assert shown == [], "a recovery was announced with no alarm before it"
    # Down again after a gap, then failing every minute for the threshold: one alarm, since after the gap.
    notifier._track_hosts(st, {"h": False}, wake + 120, 1200)
    later = wake + 120 + 6 * 3600
    for t in range(later, later + 1201, 60):
        notifier._track_hosts(st, {"h": False}, t, 1200)
    since = datetime.fromtimestamp(later, ZoneInfo("Europe/Berlin")).strftime("%H:%M %Z")
    assert shown == [f"h unreachable since {since}; its projects cannot page"], shown
    # An alarmed host stays alarmed across a gap (no second alarm), and an empty registry read keeps it.
    notifier._track_hosts(st, {"h": False}, later + 9 * 3600, 1200)
    notifier._track_hosts(st, {}, later + 9 * 3600 + 60, 1200)
    notifier._track_hosts(st, {"h": False}, later + 9 * 3600 + 120, 1200)
    assert len(shown) == 1, shown
    notifier._track_hosts(st, {"h": True}, later + 9 * 3600 + 180, 1200)
    assert shown[1:] == ["h answers again; its projects can page again"], shown


def _slow_ssh_notifier(monkeypatch, n_projects=9, ssh_s=40):
    """A notifier whose every remote poll takes `ssh_s` of a fake clock, with `n_projects` on one
    down host: one run takes longer than HOST_POLL_GAP_S. Returns (clock, poll, shown)."""
    from ttp import notifier, timefmt
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(notifier.time, "time", lambda: clock["t"])
    monkeypatch.setattr(notifier, "load_registry", lambda: {"projects": {
        f"p{i}": {"dir": f"/w/p{i}", "host": "host-a"} for i in range(n_projects)}})
    up = {"host-a": True}

    def remote(entry, name, after, floor, *a):
        clock["t"] += ssh_s
        return ([], True, None) if up["host-a"] else (None, False, None)
    monkeypatch.setattr(notifier, "_remote_alerts", remote)
    monkeypatch.setattr(timefmt, "ambient", lambda: "Europe/Berlin")
    shown = []
    monkeypatch.setattr(notifier, "show", lambda title, body, url=None, **kw: shown.append(body))
    state = {}

    def poll(sleep_s=60):   # one run, then the notifier's sleep
        nonlocal state
        state = notifier.run_once(json.loads(json.dumps(state)), "high", 1200)
        clock["t"] += sleep_s
        return state
    poll()
    up["host-a"] = False
    return clock, poll, shown


def test_the_desktop_notifier_alarms_a_down_host_when_slow_ssh_makes_each_poll_outlast_the_gap(monkeypatch):
    from ttp import notifier
    clock, poll, shown = _slow_ssh_notifier(monkeypatch)
    first = clock["t"]
    while clock["t"] - first < 1200 + 2 * 420:
        poll()
    run_s = 9 * 40 + 60
    assert run_s > notifier.HOST_POLL_GAP_S, "the case must have runs land further apart than the gap"
    assert len(shown) == 1 and shown[0].startswith("host-a unreachable since"), shown
    for _ in range(5):
        poll()
    assert len(shown) == 1, shown


def test_the_desktop_notifier_still_restarts_a_down_streak_after_a_sleep_with_slow_ssh(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    clock, poll, shown = _slow_ssh_notifier(monkeypatch)
    poll(sleep_s=6 * 3600)   # one failed run, then the laptop sleeps for hours
    since = clock["t"] + 9 * 40   # the end of the first run after the sleep starts the new streak
    for _ in range(3):
        poll()
    assert shown == [], "the streak counted the sleep"
    while not shown and clock["t"] < since + 3 * 3600:
        poll()
    expect = datetime.fromtimestamp(since, ZoneInfo("Europe/Berlin")).strftime("%H:%M %Z")
    assert shown == [f"host-a unreachable since {expect}; its projects cannot page"], shown


def test_the_desktop_notifier_counts_only_an_ssh_connect_failure_as_a_host_down(monkeypatch):
    from types import SimpleNamespace
    from ttp import notifier
    rc = {"code": 255}
    monkeypatch.setattr(notifier.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=rc["code"], stdout="", stderr=""))
    entry = {"dir": "/w/a1", "host": "host-a"}
    assert notifier._remote_alerts(entry, "a1", 0, "high") == (None, False, None)
    rc["code"] = 1   # the host answered; the remote command failed
    assert notifier._remote_alerts(entry, "a1", 0, "high") == (None, True, None)
    rc["code"] = 0
    assert notifier._remote_alerts(entry, "a1", 0, "high") == ([], True, None)


def test_the_alert_poll_passes_the_viewer_s_checked_link_base_to_the_project_host(monkeypatch):
    """The notifier's machine tells the project host which local address answers as this project,
    so an alert's links open this project's pages there and never another app on that port."""
    from types import SimpleNamespace
    from ttp import notifier, tunnel, weblink
    seen = []
    monkeypatch.setattr(notifier.subprocess, "run",
                        lambda argv, **k: seen.append(argv) or SimpleNamespace(returncode=0, stdout="[]", stderr=""))
    entry = {"dir": "/w/a1", "host": "host-a"}

    def installed(name):
        return {"local": 18800} if name == "a1" else None
    monkeypatch.setattr(tunnel, "installed", installed)
    monkeypatch.setattr(weblink, "checked_base", lambda base, name: base)   # the tunnel answers
    assert notifier._remote_alerts(entry, "a1", 0, "high") == ([], True, None)
    cmd = " ".join(seen[-1][4:])
    assert "--link-base" in cmd and "http://127.0.0.1:18800/" in cmd, cmd

    seen.clear()   # an older host there: asked again without the passed base
    monkeypatch.setattr(notifier.subprocess, "run", _older_host(seen))
    assert notifier._remote_alerts(entry, "a1", 0, "high") == ([], True, None)
    assert " --link-base" not in " ".join(seen[-1][4:])


def _older_host(seen):
    """A host whose older ttp rejects --link-base: the poll asks again without the passed base."""
    from types import SimpleNamespace
    runs = [SimpleNamespace(returncode=2, stdout="",
                            stderr="unrecognized arguments: --link-base http://127.0.0.1:18800/ --link-as a1"),
            SimpleNamespace(returncode=0, stdout="[]", stderr="")]

    def run(argv, **k):
        seen.append(argv)
        return runs.pop(0)
    return run


def _daemon_notifier(monkeypatch, projects):
    """A notifier over remote `projects` {name: host} whose answers come from `up` {host: bool} and
    `hb` {name: health dict or None}. Returns (poll(t, state), up, hb, shown, reg)."""
    from ttp import notifier, timefmt
    reg = {n: {"dir": f"/w/{n}", "host": h} for n, h in projects.items()}
    monkeypatch.setattr(notifier, "load_registry", lambda: {"projects": dict(reg)})
    up = {h: True for h in projects.values()}
    hb = {n: {"heartbeat_age_s": 10.0, "service": "systemd", "paused": False} for n in projects}

    def remote(entry, name, after, floor, *a):
        return ([], True, hb[name]) if up[entry["host"]] else (None, False, None)
    monkeypatch.setattr(notifier, "_remote_alerts", remote)
    monkeypatch.setattr(timefmt, "ambient", lambda: "Europe/Berlin")
    shown = []
    monkeypatch.setattr(notifier, "show", lambda title, body, url=None, **kw: shown.append(body))

    def poll(t, st):   # a round trip through the state file, as the notifier keeps it
        return json.loads(json.dumps(notifier.run_once(st, "high", 1200, now=1_800_000_000 + t,
                                                         daemon_down_after_s=3 * 3600)))
    return poll, up, hb, shown, reg


def _down(hb, name, age):
    hb[name] = {**hb[name], "heartbeat_age_s": float(age)}


def test_the_desktop_notifier_alarms_once_when_a_daemon_stays_down_on_an_answering_host_and_once_on_recovery(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    poll, up, hb, shown, reg = _daemon_notifier(monkeypatch, {"proj-a": "host-a", "proj-b": "host-a"})
    st = poll(0, {})
    _down(hb, "proj-a", 3 * 3600 - 1)
    st = poll(60, st)
    assert shown == [], "a daemon under the threshold alarmed"
    _down(hb, "proj-a", 3 * 3600)
    st = poll(120, st)
    since = datetime.fromtimestamp(1_800_000_000 + 120 - 3 * 3600, ZoneInfo("Europe/Berlin")).strftime("%H:%M %Z")
    assert shown == [f"proj-a daemon down since {since} (no heartbeat for 3.0 h); its host host-a answers. "
                     "`ttp restart proj-a` on that host."], shown
    for t in range(180, 1800, 60):
        _down(hb, "proj-a", 3 * 3600 + t)
        st = poll(t, st)
    assert len(shown) == 1, "repeated polls of a down daemon alarmed again"
    # Projects are tracked apart: proj-b going down alarms once on its own.
    _down(hb, "proj-b", 4 * 3600)
    st = poll(1800, st)
    st = poll(1860, st)
    assert len(shown) == 2 and shown[1].startswith("proj-b daemon down since"), shown
    _down(hb, "proj-a", 5)
    st = poll(1920, st)
    st = poll(1980, st)
    assert shown[2:] == ["proj-a daemon runs again; it can page again"], shown
    assert "proj-a" not in st["_daemons"] and st["_daemons"]["proj-b"]
    # A project that leaves the registry goes from the state with no notice; an empty read keeps it.
    reg.clear()
    st = poll(2040, st)
    assert st["_daemons"].get("proj-b"), "an empty registry read dropped an alarmed project"
    reg["proj-a"] = {"dir": "/w/proj-a", "host": "host-a"}
    st = poll(2100, st)
    assert "proj-b" not in st["_daemons"] and len(shown) == 3, shown


def test_the_desktop_notifier_never_alarms_a_daemon_with_no_service_or_unknown_health(monkeypatch):
    poll, up, hb, shown, reg = _daemon_notifier(monkeypatch, {"proj-a": "host-a", "proj-b": "host-b"})
    st = poll(0, {})
    hb["proj-a"] = {"heartbeat_age_s": 9 * 3600.0, "service": None, "paused": False}   # stopped on purpose
    hb["proj-b"] = None   # an older ttp: health unknown
    for t in range(60, 600, 60):
        st = poll(t, st)
    assert shown == [], shown
    # An alarmed daemon whose health turns unknown stays alarmed; its service going away ends it quietly.
    hb["proj-b"] = {"heartbeat_age_s": 9 * 3600.0, "service": "cron", "paused": False}
    st = poll(660, st)
    assert len(shown) == 1 and shown[0].startswith("proj-b daemon down since"), shown
    hb["proj-b"] = None
    st = poll(720, st)
    assert st["_daemons"].get("proj-b"), "unknown health cleared the alarm"
    hb["proj-b"] = {"heartbeat_age_s": 9 * 3600.0, "service": None, "paused": False}
    st = poll(780, st)
    assert "proj-b" not in st["_daemons"] and len(shown) == 1, shown


def test_the_desktop_notifier_sends_only_the_host_alarm_while_a_host_is_unreachable(monkeypatch):
    poll, up, hb, shown, reg = _daemon_notifier(monkeypatch, {"proj-a": "host-a", "proj-b": "host-a"})
    st = poll(0, {})
    _down(hb, "proj-a", 4 * 3600)   # down before the host goes away: alarmed
    st = poll(60, st)
    assert len(shown) == 1 and shown[0].startswith("proj-a daemon down"), shown
    up["host-a"] = False
    for t in range(120, 120 + 1300, 60):
        st = poll(t, st)
    assert shown[1:] and shown[1].startswith("host-a unreachable since") and len(shown) == 2, shown
    # It answers again: proj-a is fine now (the host's notice covers it), proj-b's daemon is stale.
    up["host-a"] = True
    _down(hb, "proj-a", 5)
    _down(hb, "proj-b", 4 * 3600)
    st = poll(1500, st)
    st = poll(1560, st)
    assert shown[2] == "host-a answers again; its projects can page again", shown
    assert len(shown) == 4 and shown[3].startswith("proj-b daemon down since"), shown
    assert "proj-a" not in st["_daemons"]


def test_the_desktop_notifier_alarms_a_down_local_daemon_from_its_own_health(env, monkeypatch):
    import os
    from ttp import notifier, service, timefmt
    p = make(env)
    monkeypatch.setattr(service, "installed", lambda p: {"kind": "systemd", "watchdog": True})
    monkeypatch.setattr(timefmt, "ambient", lambda: "UTC")
    shown = []
    monkeypatch.setattr(notifier, "show", lambda title, body, url=None, **kw: shown.append(body))
    hb = p.state / "heartbeat"
    hb.write_text("{}")
    now = time.time()
    os.utime(hb, (now - 4 * 3600, now - 4 * 3600))
    h = notifier.health(p, now)
    assert h["service"] == "systemd" and h["paused"] is False and abs(h["heartbeat_age_s"] - 4 * 3600) < 1
    st = notifier.run_once({}, "high", 1200, now=now)
    assert len(shown) == 1 and shown[0].endswith("`ttp restart demo` on this machine."), shown
    st = notifier.run_once(json.loads(json.dumps(st)), "high", 1200, now=now + 60)
    assert len(shown) == 1, shown
    os.utime(hb, None)
    notifier.run_once(st, "high", 1200, now=time.time())
    assert shown[1:] == ["demo daemon runs again; it can page again"], shown


def test_alerts_health_flag_adds_the_daemon_health_and_leaves_the_default_output_alone(env, monkeypatch, capsys):
    import os
    from ttp import cli, service
    from ttp.daemon import Daemon
    p = make(env)
    Daemon(p.base).alert("coordinator", "The coordinator keeps failing", "high")
    monkeypatch.setattr(service, "installed", lambda p: None)
    cli.main(["alerts", "demo", "--json"])
    plain = json.loads(capsys.readouterr().out)
    assert isinstance(plain, list) and plain and plain[0]["text"] == "The coordinator keeps failing"
    hb = p.state / "heartbeat"
    hb.write_text("{}")
    os.utime(hb, (time.time() - 600, time.time() - 600))
    p.db.set_kv("paused", True)
    cli.main(["alerts", "demo", "--json", "--health"])
    got = json.loads(capsys.readouterr().out)
    assert got["alerts"] == plain
    assert got["health"]["service"] is None and got["health"]["paused"] is True
    assert 600 <= got["health"]["heartbeat_age_s"] < 660


def test_the_desktop_notifier_still_gets_alerts_from_an_older_remote_without_health(monkeypatch):
    from types import SimpleNamespace
    from ttp import notifier
    calls = []
    new = {"on": False}

    def run(argv, **k):
        calls.append(argv[-1])
        if "--health" in argv[-1]:
            if new["on"]:
                return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                    {"alerts": [{"id": 7, "text": "x"}], "health": {"heartbeat_age_s": 3.0, "service": "systemd",
                                                                     "paused": False}}))
            return SimpleNamespace(returncode=2, stdout="", stderr="ttp: error: unrecognized arguments: --health")
        return SimpleNamespace(returncode=0, stderr="", stdout='[{"id": 7, "text": "x"}]')
    monkeypatch.setattr(notifier.subprocess, "run", run)
    entry, st, t0 = {"dir": "/w/proj-a", "host": "host-a"}, {}, 1_800_000_000
    assert notifier._remote_alerts(entry, "proj-a", 0, "high", st, t0) == ([{"id": 7, "text": "x"}], True, None)
    assert len(calls) == 2 and "--health" in calls[0] and "--health" not in calls[1]
    assert st["_no_health"] == {"host-a": t0}
    calls.clear()
    assert notifier._remote_alerts(entry, "proj-a", 0, "high", st, t0 + 3599)[0] == [{"id": 7, "text": "x"}]
    assert len(calls) == 1 and "--health" not in calls[0], "the flag was retried within the hour"
    calls.clear()
    new["on"] = True   # upgraded: an hour on, the flag is asked again and the memory goes
    rows, ok, h = notifier._remote_alerts(entry, "proj-a", 0, "high", st, t0 + 3600)
    assert rows == [{"id": 7, "text": "x"}] and ok and h["service"] == "systemd"
    assert len(calls) == 1 and st["_no_health"] == {}


def _linger_daemon(env, monkeypatch, kind="systemd", answer="Linger=no"):
    """A daemon whose service is `kind` and whose loginctl answers `answer`; returns it and the calls."""
    from ttp import downtime, service
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    calls, said = [], {"out": answer}

    def loginctl(*argv):
        calls.append(argv)
        return subprocess.CompletedProcess(list(argv), 0, said["out"] + "\n", "")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(service, "installed", lambda _p: {"kind": kind, "watchdog": True} if kind else None)
    monkeypatch.setattr(downtime, "_run", loginctl)
    return p, d, calls, said


def _linger_alerts(p):
    return p.db.q("SELECT text, severity FROM messages WHERE direction='out' AND ref='linger-off' "
                  "AND text NOT LIKE 'Cleared:%'")


def test_linger_off_under_systemd_raises_one_normal_alert_that_clears_once_linger_is_on(env, monkeypatch):
    """The incident: linger was off, so after a reboot the systemd user service waited for a login (about
    6 h down). The daemon looks at start and once a day; one alert names the fix and clears by itself."""
    from ttp import alerts, downtime
    p, d, calls, said = _linger_daemon(env, monkeypatch)
    d.check_linger()
    d.check_linger()   # within the recheck window: not looked at again
    assert len(calls) == 1 and calls[0][:2] == ("loginctl", "show-user")
    for _ in range(2):   # looked at again later, still off: still the one alert
        d._linger_at -= downtime.RECHECK_OFF_S + 1
        d.check_linger()
    assert len(calls) == 3
    (msg,) = _linger_alerts(p)
    assert msg["severity"] == "normal" and "loginctl enable-linger" in msg["text"], msg
    assert "start only at the user's next login" in msg["text"]
    assert alerts.tracked("alert", "normal", downtime.LINGER_KEY)
    assert not alerts.sweep(p.db), "cleared while linger was still off"
    said["out"] = "Linger=yes"
    d._linger_at -= downtime.RECHECK_OFF_S + 1
    d.check_linger()
    (ep,) = alerts.sweep(p.db)
    assert ep["key"] == downtime.LINGER_KEY
    assert not p.db.one("SELECT id FROM alerts WHERE cleared IS NULL")
    assert p.db.one("SELECT severity FROM messages WHERE text LIKE 'Cleared: Linger is on again%'")["severity"] == "low"
    # On, it is looked at once a day only.
    d._linger_at -= downtime.RECHECK_OFF_S + 1
    d.check_linger()
    assert len(calls) == 4
    d._linger_at -= downtime.CHECK_EVERY_S
    d.check_linger()
    assert len(calls) == 5 and len(_linger_alerts(p)) == 1


def test_a_user_neither_logged_in_nor_lingering_counts_as_linger_off_and_an_unclear_answer_changes_nothing(env, monkeypatch):
    from ttp import downtime
    fail = lambda err: (lambda *a: subprocess.CompletedProcess(list(a), 1, "", err))
    assert downtime.lingers("u", fail("Failed to get user: User ID 1000 is not logged in or lingering")) is False
    assert downtime.lingers("u", fail("Failed to connect to bus")) is None
    p, d, calls, said = _linger_daemon(env, monkeypatch, answer="")
    d.check_linger()
    assert calls and not _linger_alerts(p) and not p.db.kv(downtime.LINGER_KV)


@pytest.mark.parametrize("kind", ["launchd", "cron", None])
def test_launchd_cron_and_no_service_are_not_checked_for_linger(env, monkeypatch, kind):
    p, d, calls, _ = _linger_daemon(env, monkeypatch, kind=kind)
    d.check_linger()
    assert calls == [] and not _linger_alerts(p)


def test_macos_is_not_checked_for_linger(env, monkeypatch):
    p, d, calls, _ = _linger_daemon(env, monkeypatch)
    monkeypatch.setattr(sys, "platform", "darwin")
    d.check_linger()
    assert calls == [] and not _linger_alerts(p)


def _failing_step_daemon(base, calls):
    """A Daemon whose dispatch and deliver_outbound only record that they ran, and whose
    sweep_alerts (first step loop) and retry_rejected (second loop) raise while `calls` holds 'fail'."""
    from ttp.daemon import Daemon
    d = Daemon(base)
    d.dispatch = lambda: calls.append("dispatch")
    real_deliver = d.deliver_outbound
    d.deliver_outbound = lambda: calls.append("deliver") or real_deliver()
    real_sweep = d.sweep_alerts

    def sweep_alerts():
        if "fail" in calls:
            raise RuntimeError("sweep broke")
        return real_sweep()

    def retry_rejected():
        if "fail" in calls:
            raise ValueError("bad row 7\nsecond line")
    d.sweep_alerts, d.retry_rejected = sweep_alerts, retry_rejected
    return d


def test_a_failing_tick_step_does_not_stop_dispatch_or_delivery(env):
    """A step that raises is logged with its name and the tick goes on: later steps in both loops
    (dispatch, deliver_outbound) still run in that tick."""
    p = make(env)
    calls: list[str] = ["fail"]
    d = _failing_step_daemon(p.base, calls)
    d.tick()
    assert "dispatch" in calls and "deliver" in calls
    logged = (p.logs / "daemon.log").read_text()
    assert "tick step sweep_alerts error:" in logged and "RuntimeError: sweep broke" in logged
    assert "tick step retry_rejected error:" in logged
    assert d._step_fails["sweep_alerts"][0] == 1 and d._step_fails["retry_rejected"][0] == 1
    assert not p.db.one("SELECT id FROM messages WHERE ref LIKE 'tick-step:%'"), "one failure is not alerted"


def test_a_tick_step_failing_every_tick_logs_its_error_once_an_hour_and_the_tick_goes_on(env):
    """The same error from one step every tick is logged with its traceback once per STEP_ERROR_LOG_S,
    still counted each tick; a different error, or the hour passing, logs again; later steps still run."""
    from ttp import daemon as dm
    p = make(env)
    calls: list[str] = ["fail"]
    d = _failing_step_daemon(p.base, calls)
    for _ in range(3):
        d.tick()
    log_text = lambda: (p.logs / "daemon.log").read_text()
    assert log_text().count("tick step sweep_alerts error:") == 1, "the same error logs once, not per tick"
    assert d._step_fails["sweep_alerts"][0] == 3 and calls.count("dispatch") == 3 and calls.count("deliver") == 3
    real_retry = d.retry_rejected

    def retry_rejected():
        raise KeyError("other row")
    d.retry_rejected = retry_rejected
    d.tick()
    assert log_text().count("tick step retry_rejected error:") == 2 and "KeyError: 'other row'" in log_text()
    d.retry_rejected = real_retry
    d._step_logged = {k: t - dm.STEP_ERROR_LOG_S for k, t in d._step_logged.items()}   # an hour later
    d.tick()
    assert log_text().count("tick step sweep_alerts error:") == 2


def test_a_raising_schedule_cap_warning_logs_once_and_schedules_and_dispatch_still_run(env):
    """run_schedules' own guarded steps (schedule gaps, the cap warning) log a repeating error once an
    hour too, and the rest of run_schedules and of the tick still run."""
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    ran: list[str] = []
    d.dispatch = lambda: ran.append("dispatch")
    d._schedule_cap_warn = lambda: {}["boom"]
    for _ in range(3):
        d.tick()
    assert ran == ["dispatch"] * 3
    assert (p.logs / "daemon.log").read_text().count("schedule cap warning error:") == 1
    assert "run_schedules" not in d._step_fails


def test_a_tick_step_failing_three_ticks_in_a_row_is_alerted_then_cleared_by_a_success(env):
    """STEP_FAILS_ALERT failing ticks raise tick-step:<name> at normal severity naming the step and
    the error's first line; past STEP_FAILS_HIGH_S it rises to high; the next success clears it
    and the count."""
    from ttp import alerts
    from ttp import daemon as dm
    p = make(env)
    calls: list[str] = ["fail"]
    d = _failing_step_daemon(p.base, calls)
    for _ in range(dm.STEP_FAILS_ALERT - 1):
        d.tick()
    assert not p.db.one("SELECT id FROM alerts WHERE key='tick-step:retry_rejected'")
    d.tick()
    ep = p.db.one("SELECT * FROM alerts WHERE key='tick-step:retry_rejected' AND cleared IS NULL")
    assert ep and ep["severity"] == "normal"
    assert "retry_rejected" in ep["text"] and "ValueError: bad row 7" in ep["text"] and "second line" not in ep["text"]
    assert alerts.active(p.db, "tick-step:retry_rejected", ep["raised"], time.time())
    n, since = d._step_fails["retry_rejected"]
    d._step_fails["retry_rejected"] = (n, since - dm.STEP_FAILS_HIGH_S)   # failing for half an hour
    d.tick()
    ep = p.db.one("SELECT * FROM alerts WHERE key='tick-step:retry_rejected' AND cleared IS NULL")
    assert ep["severity"] == "high"
    assert p.db.one("SELECT COUNT(*) n FROM messages WHERE kind='alert' AND ref='tick-step:retry_rejected'")["n"] == 2
    calls.remove("fail")
    d.tick()
    assert "retry_rejected" not in d._step_fails and "sweep_alerts" not in d._step_fails
    assert not p.db.one("SELECT id FROM alerts WHERE key LIKE 'tick-step:%' AND cleared IS NULL")
    told = p.db.one("SELECT * FROM messages WHERE kind='resolved' AND ref='tick-step:retry_rejected'")
    assert told and "retry_rejected runs again" in told["text"]
    assert not alerts.holds(p.db, "tick-step:retry_rejected", ep["raised"], time.time())


@pytest.mark.parametrize("step", ["check_mute_ends", "retire_ended", "start_pushes", "lint_worker_prompt",
                                  "tend_mitigations"])
def test_a_step_that_used_to_catch_its_own_error_now_reaches_the_step_failure_alert(env, monkeypatch, step):
    """These steps no longer swallow their own exceptions: _run_step counts each failure and alerts
    tick-step:<name> after STEP_FAILS_ALERT ticks in a row."""
    from ttp import daemon as dm, promptdrift
    p = make(env)
    d = dm.Daemon(p.base)

    def boom(*a, **k):
        raise RuntimeError(f"{step} broke")
    target = {"check_mute_ends": (d._mute_ends, "tick"), "retire_ended": (d._ends, "tick"),
              "start_pushes": (dm.pushq, "schedule"), "lint_worker_prompt": (promptdrift, "check"),
              "tend_mitigations": (dm.mitigate, "tend")}[step]
    monkeypatch.setattr(*target, boom)
    for n in range(1, dm.STEP_FAILS_ALERT + 1):
        assert d._run_step(getattr(d, step), default="x") == "x"
        assert d._step_fails[step][0] == n
    ep = p.db.one(f"SELECT * FROM alerts WHERE key='tick-step:{step}' AND cleared IS NULL")
    assert ep and f"RuntimeError: {step} broke" in ep["text"]


def _notifier_stubs(monkeypatch, tmp_path, names, rc=0):
    """Stub notifier commands on an otherwise empty PATH; each records its argv NUL-separated."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name in names:
        stub = bindir / name
        stub.write_text(f"#!/bin/sh\nprintf '%s\\0' \"$@\" > \"{tmp_path}/{name}.argv\"\n"
                        f"echo 'stub refused' >&2\nexit {rc}\n")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    _notifier_files(monkeypatch, tmp_path)
    return lambda name: (tmp_path / f"{name}.argv").read_bytes().split(b"\0")[:-1]


def _notifier_files(monkeypatch, tmp_path):
    """The notifier's delivery record, start record and log in the test folder, never the account's."""
    from ttp import notifier
    for attr in ("DELIVERY", "RUNNING", "LOG"):
        monkeypatch.setattr(notifier, attr, tmp_path / pathlib.Path(getattr(notifier, attr)).name)


def test_the_desktop_notifier_passes_non_ascii_text_to_osascript_byte_for_byte(monkeypatch, tmp_path, capsys):
    from ttp import notifier
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    argv = _notifier_stubs(monkeypatch, tmp_path, ["osascript"])
    body, title = "build → done, “quoted” — \"plain\" \\ end", "tt-project · proj‑a"
    notifier.show(title, body)
    got = argv("osascript")
    assert got[-2:] == [body.encode(), title.encode()], "text arrives as arguments, unchanged"
    assert not any(body.encode() in a for a in got[:-2]), "the text is never spliced into the script"
    assert b"item 1 of argv" in b" ".join(got) and capsys.readouterr().err == ""


_LOG_LINE = r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \S* ?notifier: "


@pytest.mark.parametrize("platform,cmd", [("darwin", "osascript"), ("darwin", "terminal-notifier"),
                                          ("linux", "notify-send")])
def test_the_desktop_notifier_logs_and_records_a_refused_notification(monkeypatch, tmp_path, platform, cmd):
    """A non-zero exit (macOS refusing it, no notification server) is logged with a timestamp and the
    backend, and recorded as failing from the first failure until a delivery succeeds."""
    from ttp import notifier
    monkeypatch.setattr(notifier.sys, "platform", platform)
    monkeypatch.setenv("DISPLAY", ":0")
    argv = _notifier_stubs(monkeypatch, tmp_path, [cmd], rc=3)
    _agent(monkeypatch, tmp_path)
    res = notifier.show("tt-project · a", "alert one")
    assert argv(cmd), "the stub ran"
    assert res["ok"] is False and res["backend"] == cmd and res["error"] == "exited 3: stub refused"
    (line,) = notifier.LOG.read_text().splitlines()
    assert re.match(_LOG_LINE + f"{cmd} delivery failed: exited 3: stub refused$", line), line
    first = notifier.failing()
    assert first and first["failing_since"] == res["ts"]
    notifier.show("tt-project · a", "alert two")
    assert notifier.failing()["failing_since"] == first["failing_since"], "one failing stretch, not one per alert"
    _notifier_stubs(monkeypatch, tmp_path, [cmd], rc=0)
    assert notifier.show("tt-project · a", "alert three")["ok"]
    assert notifier.failing() is None and "failing_since" not in notifier.delivery()
    assert len(notifier.LOG.read_text().splitlines()) == 2, "a success logs nothing"


def test_the_desktop_notifier_logs_a_timeout_and_a_missing_backend(monkeypatch, tmp_path):
    from ttp import notifier
    _notifier_stubs(monkeypatch, tmp_path, ["osascript"])
    monkeypatch.setattr(notifier.sys, "platform", "darwin")

    def hang(args, **kw):
        raise subprocess.TimeoutExpired(args, kw["timeout"])
    monkeypatch.setattr(notifier.subprocess, "run", hang)
    res = notifier.show("t", "b")
    assert not res["ok"] and res["error"] == f"timed out after {notifier.TIMEOUT_S}s"
    monkeypatch.setattr(notifier.sys, "platform", "linux")
    res = notifier.show("t", "b")   # PATH holds no notify-send
    assert not res["ok"] and res["backend"] == "notify-send" and res["error"] == "notify-send is not installed"
    _notifier_stubs(monkeypatch, tmp_path, ["notify-send"])
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        monkeypatch.delenv(var, raising=False)
    res = notifier.show("t", "b")
    assert not res["ok"] and res["error"].startswith("no desktop session")
    monkeypatch.setattr(notifier.sys, "platform", "win32")
    assert notifier.show("t", "b")["error"] == "no desktop notification backend on win32"
    lines = notifier.LOG.read_text().splitlines()
    assert len(lines) == 4 and all(re.match(_LOG_LINE, ln) for ln in lines)
    assert "osascript delivery failed: timed out" in lines[0] and "notify-send delivery failed: notify-send is not" in lines[1]


def test_every_desktop_notification_plays_a_sound(monkeypatch, tmp_path):
    from ttp import notifier
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    argv = _notifier_stubs(monkeypatch, tmp_path, ["osascript"])
    notifier.show("t", "b")
    assert any(b'sound name "' in a for a in argv("osascript")), "the macOS command includes the sound clause"
    argv = _notifier_stubs(monkeypatch, tmp_path, ["terminal-notifier"])
    notifier.show("t", "b")
    got = argv("terminal-notifier")
    assert got[got.index(b"-sound") + 1] == b"default"
    monkeypatch.setattr(notifier.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    argv = _notifier_stubs(monkeypatch, tmp_path, ["notify-send"])
    notifier.show("t", "b", severity="normal")
    got = argv("notify-send")
    assert b"string:sound-name:message-new-instant" in got and got[got.index(b"-u") + 1] == b"critical"


@pytest.mark.parametrize("platform,cmd,rc,answer,exit_code,says", [
    ("darwin", "osascript", 0, None, 0, "test notification sent (osascript); macOS does not say whether it was shown"),
    ("darwin", "osascript", 0, "y", 0, "test notification delivered (osascript), seen by you"),
    ("darwin", "osascript", 0, "n", 1, "test notification not shown (osascript)"),
    ("darwin", "osascript", 1, None, 1, "test notification failed (osascript): exited 1: stub refused"),
    ("darwin", "terminal-notifier", 1, None, 1, "test notification failed (terminal-notifier)"),
    ("linux", "notify-send", 0, None, 0, "test notification delivered (notify-send)"),
    ("linux", "notify-send", 1, None, 1, "test notification failed (notify-send)"),
])
def test_ttp_notifier_test_reports_the_backend_the_result_and_the_fix(env, monkeypatch, tmp_path, capsys, platform,
                                                                     cmd, rc, answer, exit_code, says):
    from ttp import cli, notifier
    monkeypatch.setattr(notifier.sys, "platform", platform)
    monkeypatch.setenv("DISPLAY", ":0")
    _notifier_stubs(monkeypatch, tmp_path, [cmd], rc=rc)
    _agent(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: answer is not None, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: answer is not None, raising=False)
    monkeypatch.setattr("builtins.input", lambda q: answer)
    with pytest.raises(SystemExit) as e:
        cli.main(["notifier", "test"])
        raise SystemExit(0)
    out = capsys.readouterr().out
    assert e.value.code == exit_code and says in out, out
    fix = {"osascript": "System Settings > Notifications > Script Editor:", "terminal-notifier":
           "System Settings > Notifications > terminal-notifier", "notify-send": "No notification server answered"}[cmd]
    assert (fix in out) == (exit_code == 1 or answer is None and platform == "darwin"), out
    if cmd == "osascript" and exit_code:
        assert "brew install terminal-notifier" in out
    assert bool(notifier.failing()) == bool(exit_code)


def _agent(monkeypatch, tmp_path, on=True):
    """This user's notifier agent installed (a systemd unit and a launchd plist in a test HOME), enabled
    while `state["on"]` (systemctl is-enabled, launchctl print)."""
    from ttp import notifier
    monkeypatch.delenv("TTP_TEST_NO_NOTIFIER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    for f in (tmp_path / "userhome" / ".config" / "systemd" / "user" / notifier.UNIT,
              tmp_path / "userhome" / "Library" / "LaunchAgents" / f"{notifier.LABEL}.plist"):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("[Unit]\n")
    state = {"on": on}
    monkeypatch.setattr(notifier, "_service_on", lambda: state["on"])
    monkeypatch.setattr(notifier, "_enabled_cache", {})
    monkeypatch.setattr(notifier, "ENABLED_CACHE_S", 0)
    return state


def _fake_agent(monkeypatch, tmp_path, running_code, on=True):
    """An installed notifier agent whose running process reports `running_code` (None: no start record)."""
    from ttp import notifier
    _notifier_files(monkeypatch, tmp_path)
    monkeypatch.setattr(notifier.sys, "platform", "linux")
    _agent(monkeypatch, tmp_path, on)
    if running_code:
        notifier.write_json(notifier.RUNNING, {"pid": os.getpid(), "code": running_code})
    calls = []
    monkeypatch.setattr(notifier, "install", lambda: calls.append("restart") or "installed and started (test)")
    monkeypatch.setattr(notifier, "test", lambda ask=None: calls.append("test") or (True, ["test notification sent (x)"]))
    return calls


@pytest.mark.parametrize("running", ["old", "current", None])
def test_setup_restarts_the_notifier_and_sends_one_test_per_code_version(env, monkeypatch, tmp_path, running):
    from ttp import notifier
    calls = _fake_agent(monkeypatch, tmp_path, {"old": "0.0.1 (abc)", "current": None, None: None}[running])
    want = notifier.installed_code()
    if running == "current":
        notifier.write_json(notifier.RUNNING, {"pid": os.getpid(), "code": want})
    out = notifier.refresh(send_test=True, always=True)   # `ttp setup`
    assert calls == ["restart", "test"] and out[0].startswith("desktop notifier: installed and started"), out
    assert out[1] == "desktop notifier: test notification sent (x)"
    calls.clear()
    out = notifier.refresh(send_test=True, always=True)   # again on the same code: restart, no second test
    assert calls == ["restart"] and "already went out on ttp " + want in out[1]


def test_upgrade_restarts_only_a_notifier_on_other_code_and_auto_sends_no_test(env, monkeypatch, tmp_path):
    from ttp import notifier
    calls = _fake_agent(monkeypatch, tmp_path, "0.0.1 (abc)")
    assert notifier.status_lines() == [f"desktop notifier runs ttp 0.0.1 (abc), not the installed "
                                       f"{notifier.installed_code()}: `ttp notifier restart`"]
    notifier.refresh(send_test=False)   # `ttp upgrade --auto`
    assert calls == ["restart"]
    notifier.write_json(notifier.RUNNING, {"pid": os.getpid(), "code": notifier.installed_code()})
    calls.clear()
    notifier.refresh(send_test=False)
    assert calls == [] and notifier.status_lines() == []
    notifier.refresh(send_test=True)   # `ttp upgrade` by hand: the test once on this code
    notifier.refresh(send_test=True)
    assert calls == ["test"]
    monkeypatch.setenv("TTP_TEST_NO_NOTIFIER", "1")
    assert notifier.refresh(send_test=True, always=True) == [] and calls == ["test"]


@pytest.mark.parametrize("argv,auto", [(["upgrade", "demo"], False), (["upgrade", "demo", "--auto"], True)])
def test_ttp_upgrade_refreshes_the_notifier_and_only_a_hand_upgrade_tests_it(env, monkeypatch, argv, auto):
    from ttp import cli, notifier
    make(env)
    got = []

    class Stop(Exception):
        pass

    def refresh(send_test, always=False):
        got.append((send_test, always))
        raise Stop
    monkeypatch.setattr(notifier, "refresh", refresh)
    with pytest.raises(Stop):
        cli.main(argv)
    assert got == [(not auto, False)]


def test_ttp_setup_restarts_the_installed_notifier(env, tmp_path, monkeypatch, capsys):
    from ttp import cli, notifier
    got = []
    monkeypatch.setattr(notifier, "refresh", lambda send_test, always=False: got.append((send_test, always))
                        or ["desktop notifier: restarted (test)"])
    cli.main(["setup", "--bin-dir", str(tmp_path / "bin"), "--force"])
    assert got == [(True, True)] and "desktop notifier: restarted (test)" in capsys.readouterr().out


def test_the_notifier_unit_runs_the_installed_runtime_path_and_is_restarted(env, monkeypatch, tmp_path):
    """The agent runs from lib/current, not the release folder it resolves to, so a restart picks up new
    code; a running systemd unit is restarted, as `enable --now` would leave it on the old code."""
    from ttp import notifier, release
    _install_template(env)
    _notifier_files(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.setattr(notifier.sys, "platform", "linux")
    ran = []
    monkeypatch.setattr(notifier.subprocess, "run", lambda args, **kw: ran.append(args[2:]) or
                        subprocess.CompletedProcess(args, 0, "", ""))
    assert notifier.install() == "installed and started (systemd user unit)"
    unit = (tmp_path / "userhome" / ".config" / "systemd" / "user" / notifier.UNIT).read_text()
    assert f"Environment=PYTHONPATH={release.installed() / 'runtime'}\n" in unit
    assert ran == [["daemon-reload"], ["enable", notifier.UNIT], ["restart", notifier.UNIT]]


def test_the_notifier_logs_its_code_at_start_and_exits_once_the_installed_code_changes(env, monkeypatch, tmp_path):
    from ttp import notifier, release
    _install_template(env)
    _notifier_files(monkeypatch, tmp_path)
    rt = release.installed() / "runtime"
    monkeypatch.setattr(notifier, "own_runtime", lambda: rt)
    monkeypatch.setattr(notifier, "run_once", lambda state, *a, **kw: state)
    monkeypatch.setattr(notifier, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(notifier, "CONF", tmp_path / "conf.json")
    mine = notifier.code(rt)
    sleeps = []

    def sleep(s):   # one minute later, `ttp setup` installed other code
        sleeps.append(s)
        init = rt / "ttp" / "__init__.py"
        init.write_text(init.read_text().replace(f'"{notifier.code(rt).split()[0]}"', '"9.9.9"'))
    monkeypatch.setattr(notifier.time, "sleep", sleep)
    assert notifier.main() == 0 and len(sleeps) == 1
    rec = json.loads(notifier.RUNNING.read_text())
    assert rec["code"] == mine and rec["pid"] == os.getpid() and rec["python"]
    lines = notifier.LOG.read_text().splitlines()
    assert re.match(_LOG_LINE + re.escape(f"started: ttp {mine} under Python "), lines[0]), lines
    assert "installed code is now ttp 9.9.9" in lines[1]
    monkeypatch.setattr(notifier, "own_runtime", lambda: tmp_path)   # run from elsewhere: never exits for it
    assert not notifier.outdated("0.0.1 (abc)")


def test_a_failing_desktop_notifier_raises_one_chat_alert_that_clears_once_a_delivery_succeeds(env, monkeypatch, tmp_path):
    from ttp import alerts, notifier
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    d.check_notifier()
    assert not p.db.one("SELECT id FROM messages WHERE ref='notifier'"), "nothing failed yet"
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    _notifier_stubs(monkeypatch, tmp_path, ["osascript"], rc=1)
    _agent(monkeypatch, tmp_path)
    for _ in range(3):   # three alerts fail to show: one chat alert, not three
        notifier.show("tt-project · demo", "an alert")
        d.check_notifier()
    (msg,) = p.db.q("SELECT * FROM messages WHERE ref='notifier'")
    assert msg["severity"] == "normal" and msg["channel"] == "chat" and msg["chat"] is None
    assert "Desktop notifications on" in msg["text"] and "osascript: exited 1: stub refused" in msg["text"]
    assert "`ttp notifier test`" in msg["text"]
    assert alerts.tracked("alert", "normal", notifier.ALERT_KEY) and not alerts.sweep(p.db)
    _notifier_stubs(monkeypatch, tmp_path, ["osascript"], rc=0)
    notifier.show("tt-project · demo", "another alert")
    (ep,) = alerts.sweep(p.db)
    assert ep["key"] == notifier.ALERT_KEY
    told = p.db.one("SELECT * FROM messages WHERE text LIKE 'Cleared: Desktop notifications deliver again%'")
    assert told and told["severity"] == "low"
    d.check_notifier()
    assert len(p.db.q("SELECT id FROM messages WHERE ref='notifier' AND kind='alert'")) == 1


def test_a_failed_notifier_test_alerts_only_while_an_enabled_agent_is_installed(env, monkeypatch, tmp_path):
    """A failed `ttp notifier test` on a box with no agent (headless, no notify-send) raises no alert; an
    enabled agent's failure does, and disabling or removing the agent clears it."""
    from ttp import alerts, notifier
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    monkeypatch.setattr(notifier.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    _notifier_stubs(monkeypatch, tmp_path, [])   # no notify-send
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.delenv("TTP_TEST_NO_NOTIFIER", raising=False)
    ok, lines = notifier.test()
    assert not ok and notifier.delivery()["ok"] is False
    assert notifier.failing() is None and notifier.status_lines() == []
    d.check_notifier()
    assert not p.db.one("SELECT id FROM messages WHERE ref='notifier'"), "no agent here: nothing to alert"
    state = _agent(monkeypatch, tmp_path)
    d.check_notifier()
    assert p.db.one("SELECT id FROM messages WHERE ref='notifier'"), "an enabled agent that cannot deliver alerts"
    state["on"] = False   # `systemctl --user disable --now` or `launchctl bootout` by hand
    assert notifier.failing() is None and notifier.status_lines() == []
    (ep,) = alerts.sweep(p.db)
    assert ep["key"] == notifier.ALERT_KEY
    state["on"] = True
    assert notifier.uninstall() == "removed"
    assert notifier.agent_file() is None and notifier.delivery() == {} and notifier.failing() is None


def test_the_no_desktop_session_fix_points_at_ttp_notifier_uninstall(monkeypatch, tmp_path):
    from ttp import notifier
    steps = " ".join(notifier.fix_steps({"backend": "notify-send", "error": "no desktop session (no DISPLAY)"}))
    assert "`ttp notifier uninstall`" in steps and "systemctl" not in steps


@pytest.mark.parametrize("always", [False, True])
def test_setup_and_upgrade_never_restart_a_disabled_or_removed_notifier(env, monkeypatch, tmp_path, always):
    """refresh() restarts only an agent the user keeps enabled: install() would enable a disabled one."""
    from ttp import notifier
    calls = _fake_agent(monkeypatch, tmp_path, None, on=False)
    assert notifier.refresh(send_test=False, always=always) == [] and calls == []
    assert notifier.status_lines() == []
    assert notifier.refresh(send_test=True, always=always) == [] and calls == []
    notifier.uninstall()
    assert notifier.refresh(send_test=False, always=always) == [] and calls == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_ttp_notifier_uninstall_stops_and_removes_the_agent_and_its_records(env, monkeypatch, tmp_path, capsys,
                                                                            platform):
    from ttp import cli, notifier
    argv = _notifier_stubs(monkeypatch, tmp_path, ["systemctl", "launchctl"])
    monkeypatch.setattr(notifier.sys, "platform", platform)
    _agent(monkeypatch, tmp_path)
    notifier.write_json(notifier.DELIVERY, {"ok": False, "backend": "notify-send", "error": "x", "ts": 1})
    notifier.write_json(notifier.RUNNING, {"pid": os.getpid(), "code": "0.0.1 (abc)"})
    assert notifier.status_lines()
    cli.main(["notifier", "uninstall"])
    assert capsys.readouterr().out.strip() == "removed"
    if platform == "linux":
        assert argv("systemctl") == [b"--user", b"daemon-reload"]   # the last call, after `disable --now`
    else:
        assert argv("launchctl")[0] == b"bootout"
    assert notifier.agent_file() is None
    assert not notifier.DELIVERY.exists() and not notifier.RUNNING.exists()
    assert notifier.status_lines() == [] and notifier.failing() is None
    cli.main(["notifier", "uninstall"])
    assert "no desktop notifier installed here" in capsys.readouterr().out


def test_the_notifier_module_stays_python_3_9_syntax():
    """The agent may run under macOS's system Python 3.9."""
    import ast
    src = (RUNTIME / "ttp" / "notifier.py").read_text()
    ast.parse(src, feature_version=(3, 9))
    assert "from __future__ import annotations" in src, "X | None annotations need it before 3.10"


def test_the_desktop_notifier_never_lets_a_later_alert_replace_an_earlier_one(monkeypatch, tmp_path):
    from ttp import notifier
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    argv = _notifier_stubs(monkeypatch, tmp_path, ["terminal-notifier"])
    notifier.show("tt-project · a", "alert one", url="https://example.invalid/x")
    got = argv("terminal-notifier")
    assert b"-group" not in got and got[got.index(b"-message") + 1] == b"alert one"


@pytest.mark.parametrize("bare", ["_refresh_meters", "update_gates", "coord.expire_asks", "check_ask_timer", "scr.expire_mutes",
                                  "scr.end_task_mutes", "check_mute_ends", "sweep_watcher_issues", "review_jev", "settling"])
def test_a_failing_call_between_the_tick_step_loops_does_not_stop_dispatch_or_delivery(env, monkeypatch, bare):
    """The calls between the two step loops run guarded like the steps: one that raises is logged
    with its name and the second loop (dispatch, deliver_outbound) still runs in that tick."""
    from ttp import daemon as dm
    p = make(env)
    calls: list[str] = []
    d = _failing_step_daemon(p.base, calls)

    def broken(*a, **k):
        raise RuntimeError(f"{bare} broke")
    mod, _, attr = bare.rpartition(".")
    broken.__name__ = attr   # as the daemon's own method would be named
    if mod:
        monkeypatch.setattr(getattr(dm, mod), attr, broken)
    else:
        setattr(d, attr, broken)
    d.tick()
    assert "dispatch" in calls and "deliver" in calls
    logged = (p.logs / "daemon.log").read_text()
    assert f"tick step {attr} error:" in logged
    assert f"RuntimeError: {bare} broke" in logged


@pytest.mark.parametrize("bare", ["net_held", "host_cycle_held"])
def test_a_failing_hold_check_does_not_stop_dispatch_or_delivery(env, bare):
    """net_held and host_cycle_held run guarded with a False default: one that raises
    is logged and dispatch and deliver_outbound still run in that tick."""
    p = make(env)
    calls: list[str] = []
    d = _failing_step_daemon(p.base, calls)

    def broken(*a, **k):
        raise RuntimeError(f"{bare} broke")
    setattr(d, bare, broken)
    d.tick()
    assert "dispatch" in calls and "deliver" in calls
    assert f"RuntimeError: {bare} broke" in (p.logs / "daemon.log").read_text()


def test_a_failing_update_gates_still_lets_dispatch_and_delivery_run_and_is_alerted(env):
    """update_gates raising every tick: dispatch and deliver_outbound still run each tick, and after
    STEP_FAILS_ALERT ticks it is alerted as tick-step:update_gates like any step."""
    from ttp import daemon as dm
    p = make(env)
    calls: list[str] = []
    d = _failing_step_daemon(p.base, calls)

    def update_gates():
        raise RuntimeError("gates broke")
    d.update_gates = update_gates
    for _ in range(dm.STEP_FAILS_ALERT):
        calls.clear()
        d.tick()
        assert "dispatch" in calls and "deliver" in calls
    assert "tick step update_gates error:" in (p.logs / "daemon.log").read_text()
    assert p.db.one("SELECT id FROM alerts WHERE key='tick-step:update_gates' AND cleared IS NULL")


def test_a_failing_delivery_while_paused_is_logged_not_raised(env):
    """While the project is paused the tick only delivers outbound messages: a delivery that raises
    is logged and counted as the step, not thrown out of the tick."""
    from ttp.daemon import Daemon
    p = make(env)
    p.db.set_kv("paused", True)
    d = Daemon(p.base)

    def deliver_outbound():
        raise RuntimeError("slack down")
    d.deliver_outbound = deliver_outbound
    d.tick()
    assert "tick step deliver_outbound error:" in (p.logs / "daemon.log").read_text()
    assert d._step_fails["deliver_outbound"][0] == 1


def test_a_pinned_watcher_line_keeps_its_severity_through_jev_and_mutes(env, monkeypatch):
    """"pin_severity": true keeps a command watcher line's severity: Jev is not asked (it could only
    lower it) and no mute covers it; an unpinned line is still lowered and muted as before."""
    p = make(env)
    from ttp import daemon as dm
    from ttp import screen as scr
    p.set_config("jev.uses.screen", "on")
    out = {"stdout": ""}
    monkeypatch.setattr(dm.schedrun, "run_group", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, out["stdout"], ""))
    d = dm.Daemon(p.base)
    d.jev = quiet = _FakeJev(0.1, 0.0)   # rates everything routine: would lower any line to info

    def run(text, severity, key, pin):
        out["stdout"] = json.dumps({"text": text, "severity": severity, "key": key,
                                    **({"pin_severity": True} if pin else {})})
        d._run_command_watcher({"name": "hw"}, {"command": "x"})

    def wake(key):
        fp = scr.key_fingerprint("watcher:hw", key)
        return p.db.one("SELECT severity FROM events WHERE kind='observation' AND fingerprint=?", (fp,))

    def issue(key):
        return p.db.one("SELECT severity, status, screen FROM issues WHERE fingerprint=?",
                        (scr.key_fingerprint("watcher:hw", key),))

    run("box-a: down for 2.5h", "critical", "box-a down", pin=False)
    assert quiet.calls == 1 and issue("box-a down")["severity"] == "info" and wake("box-a down") is None
    run("box-b: down for 2.5h", "critical", "box-b down", pin=True)
    assert quiet.calls == 1, "a pinned line costs no Jev call"
    i = issue("box-b down")
    assert (i["severity"], i["status"]) == ("critical", "open") and "pinned severity critical" in i["screen"]
    assert wake("box-b down")["severity"] == "critical"
    # A mute that covers the line silences the unpinned one only.
    scr.mute(p.db, "watcher:hw", "link flapping", 4, "critical")
    run("box-c: link flapping", "high", "box-c link", pin=False)
    assert quiet.calls == 2 and wake("box-c link") is None
    d.jev = None
    run("box-d: link flapping", "high", "box-d link", pin=False)
    assert wake("box-d link") is None and issue("box-d link")["severity"] == "high", "muted, not lowered"
    run("box-e: link flapping", "high", "box-e link", pin=True)
    assert wake("box-e link")["severity"] == "high"
    # An issue Jev lowered before the line was pinned is raised back to the pinned severity and wakes.
    d.jev = quiet
    run("box-a: down for 3h", "critical", "box-a down", pin=True)
    assert issue("box-a down")["severity"] == "critical" and wake("box-a down")["severity"] == "critical"
    # pin_severity needs a severity: without one it changes nothing (Jev judges as before).
    calls = quiet.calls
    out["stdout"] = json.dumps({"text": "box-f: odd output", "key": "box-f odd", "pin_severity": True})
    d._run_command_watcher({"name": "hw"}, {"command": "x"})
    assert quiet.calls == calls + 1 and issue("box-f odd")["severity"] == "info"


def test_a_stepped_alert_re_raises_by_severity_or_by_episode_as_documented(env, monkeypatch):
    """A keyed alert that steps up after quiet runs (references/watchers.md, stepped alerts): a raised
    severity reopens and wakes; a step at the same severity wakes only with an episode of its own."""
    p = make(env)
    from ttp import daemon as dm
    from ttp import screen as scr
    out = {"stdout": ""}
    monkeypatch.setattr(dm.schedrun, "run_group", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, out["stdout"], ""))
    d = dm.Daemon(p.base)

    def run(text="", severity="high", key="box-a down", episode=None):
        obs = {"text": text, "severity": severity, "key": key, **({"episode": episode} if episode else {})}
        out["stdout"] = json.dumps(obs) if text else ""
        d._run_command_watcher({"name": "hw"}, {"command": "x"})

    def wakes():
        return p.db.one("SELECT COUNT(*) AS n FROM events WHERE kind='observation'")["n"]

    run("box-a: down for 0.5h", "normal")
    assert wakes() == 1
    run()   # a quiet run closes it
    run("box-a: down for 1h", "high")   # a higher step: reopens and wakes
    assert wakes() == 2
    run()
    run("box-a: down for 2h", "high")   # the same severity within the reraise window: counted only
    assert wakes() == 2
    # The documented pattern: one episode per step (here the step's threshold), so each step wakes once.
    for step in ("1h", "2h", "4h"):
        run()
        run(f"box-a: down for over {step}", "high", key="box-b down", episode=f"down>{step}")
        run(f"box-a: down for over {step}", "high", key="box-b down", episode=f"down>{step}")
    assert wakes() == 5
    assert len(p.db.q("SELECT id FROM issues WHERE fingerprint LIKE ?",
                      (scr.key_fingerprint("watcher:hw", "box-b down") + "%",))) == 3


def _mac_app_stubs(monkeypatch, tmp_path, tools=("osacompile", "codesign", "open", "osascript")):
    """macOS on Linux: a temp HOME and stub osacompile (writes an applet's Info.plist, or like the real one a
    script file when the output name does not end in .app), codesign, open and
    osascript, each logging its argv as one JSON line to <tool>.calls."""
    from ttp import notifier
    _notifier_stubs(monkeypatch, tmp_path, [])
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    monkeypatch.setattr(notifier, "LOG_SETTLE_S", 0.3)   # the usernoted poll after a first post
    monkeypatch.setattr(notifier, "LOG_POLL_S", 0.05)
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.setattr(notifier, "CONF", tmp_path / "notifier.json")
    monkeypatch.setattr(notifier, "CLICK_URL", tmp_path / "notifier-click-url")
    for tool in tools:
        stub = tmp_path / "bin" / tool
        stub.write_text(f"#!{sys.executable}\nimport json, plistlib, sys, pathlib\n"
                        f"open({str(tmp_path / (tool + '.calls'))!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                        "if pathlib.Path(sys.argv[0]).name == 'osacompile' and not sys.argv[2].endswith('.app'):\n"
                        "    pathlib.Path(sys.argv[2]).write_bytes(b'compiled script')  # like osacompile: no .app, no applet\n"
                        "elif pathlib.Path(sys.argv[0]).name == 'osacompile':\n"
                        "    c = pathlib.Path(sys.argv[2]) / 'Contents'\n"
                        "    c.mkdir(parents=True)\n"
                        "    (c / 'Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier': 'com.apple.ScriptEditor.id.x',"
                        " 'CFBundleExecutable': 'applet'}))\n")
        stub.chmod(0o755)
    return lambda tool: [json.loads(ln) for ln in (tmp_path / f"{tool}.calls").read_text().splitlines()] \
        if (tmp_path / f"{tool}.calls").exists() else []


def test_the_macos_notifier_app_asks_for_persistent_alerts_is_ad_hoc_signed_and_built_once(monkeypatch, tmp_path):
    import plistlib
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    stray = tmp_path / "userhome" / "Applications" / ".tt-project.app.new"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"compiled script")   # what an older build left: a script file, not an app
    app, line = notifier.ensure_app()
    assert app == tmp_path / "userhome" / "Applications" / "tt-project.app" and "persistent alerts requested" in line
    info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == "com.tt-project.notifier" and info["CFBundleName"] == "tt-project"
    assert info["NSUserNotificationAlertStyle"] == "alert", "macOS's default style for the app: stays until closed"
    assert info["LSBackgroundOnly"] is True and "LSUIElement" not in info and info["CFBundleExecutable"] == "applet"
    assert (app / "Contents" / "Resources" / "applet.icns").read_bytes()[:4] == b"icns"
    (compiled,) = calls("osacompile")
    assert compiled[0] == "-o" and compiled[1].endswith("/.new-tt-project.app")
    (signed,) = calls("codesign")
    assert signed[:4] == ["--force", "--deep", "--sign", "-"] and signed[4] == compiled[1], "signed after the plist edit"
    assert notifier.ensure_app() == (app, ""), "a rerun leaves the same app alone"
    assert len(calls("osacompile")) == 1 and len(calls("codesign")) == 1
    assert [p.name for p in app.parent.iterdir()] == ["tt-project.app"], "no build leftovers"
    notifier.CONF.write_text('{"persistent": false}')
    assert "banner alerts requested" in notifier.ensure_app()[1], "the one switch rebuilds it"
    assert plistlib.loads((app / "Contents" / "Info.plist").read_bytes())["NSUserNotificationAlertStyle"] == "banner"


def _ncprefs(tmp_path, flags=None):
    """macOS's Notifications settings as the app reads them; flags None: the app is not listed."""
    import plistlib
    prefs = tmp_path / "userhome" / "Library" / "Preferences" / "com.apple.ncprefs.plist"
    prefs.parent.mkdir(parents=True, exist_ok=True)
    apps = [{"bundle-id": "com.example.other", "flags": 16}]
    if flags is not None:
        apps.append({"bundle-id": "com.tt-project.notifier", "flags": flags})
    prefs.write_bytes(plistlib.dumps({"apps": apps}, fmt=plistlib.FMT_BINARY))
    return prefs


def test_macos_alerts_keep_their_sender_until_macos_lists_the_app_and_with_the_opt_out(monkeypatch, tmp_path):
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    assert notifier.ensure_app()[0], "the app is built"
    for prefs in (None, "unreadable", "not listed"):   # never proven registered: the sender of today
        if prefs == "not listed":
            _ncprefs(tmp_path)
        elif prefs == "unreadable":
            p = tmp_path / "userhome" / "Library" / "Preferences" / "com.apple.ncprefs.plist"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"not a plist")
        assert notifier.show("t", "b")["backend"] == "osascript" and not calls("open"), prefs
    _ncprefs(tmp_path, 16)
    assert notifier.show("t", "b")["backend"] == "tt-project"
    notifier.CONF.write_text('{"app": false}')
    n = len(calls("open"))
    assert notifier.show("t", "b")["backend"] == "osascript" and len(calls("open")) == n, "opted out: never the app"
    shutil.rmtree(notifier.app_path())
    assert notifier.ensure_app() == (None, "") and not notifier.app_path().exists(), "opted out: never built again"
    assert notifier.register_app() == []


def test_an_app_test_that_shows_nothing_names_the_opt_out_and_the_other_senders(monkeypatch, tmp_path):
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    notifier.ensure_app()
    _ncprefs(tmp_path, 16)
    ok, lines = notifier.test(ask=lambda q: False)
    assert not ok and lines[0] == "test notification not shown (tt-project): macOS took it but did not show it"
    text = "\n".join(lines)
    assert '"app": false in ~/.tt-project/notifier.json' in text and "terminal-notifier" in text and "osascript" in text
    assert len(calls("open")) == 1, "a listed app gets no first-notification ping"


def test_macos_alerts_go_through_the_tt_project_app_and_a_click_opens_the_link(monkeypatch, tmp_path):
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    app = notifier.ensure_app()[0]
    _ncprefs(tmp_path, 16)   # macOS lists it: only then do alerts go through it
    res = notifier.show("tt-project · a", "build → done", url="http://127.0.0.1:8765/?t=x")
    assert res["ok"] and res["backend"] == "tt-project" and not res["confirmed"]
    assert calls("open") == [["-g", "-n", "-a", str(app), "--args", "--ttp-notify", "tt-project · a", "build → done",
                              "Glass"]] and not calls("osascript"), "not Script Editor's osascript"
    assert notifier.CLICK_URL.read_text() == "http://127.0.0.1:8765/?t=x"
    script = notifier.APP_SCRIPT
    assert "display notification (item (i + 2) of argv)" in script and "open location u" in script


def test_macos_falls_back_to_osascript_and_names_the_setting_when_the_app_cannot_be_built(monkeypatch, tmp_path):
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path, tools=("osascript", "open"))   # no osacompile, no codesign
    ok, lines = notifier.test()
    assert ok and calls("osascript") and not calls("open")
    assert lines[0] == "notifier app not built: osacompile and codesign not found"
    assert ("alerts come from Script Editor and may go away by themselves: System Settings > Notifications > "
            "Script Editor > alert style Persistent (older macOS: Alerts)") in lines
    notifier.CONF.write_text('{"persistent": false}')
    assert not [ln for ln in notifier.test()[1] if "alert style Persistent" in ln], "no hint once persistence is off"


@pytest.mark.parametrize("flags,says,hint", [
    (16 | 0x2000000, "alert style: persistent (stays until closed)", False),
    (8, "alert style: banners;", True),
    (0, "alert style: none;", True),
    (None, "The tt-project app is not in System Settings > Notifications yet, so alerts come from osascript", True),
])
def test_ttp_notifier_test_reads_the_macos_alert_style_and_hints_only_when_alerts_go_away(
        monkeypatch, tmp_path, capsys, flags, says, hint):
    import plistlib
    from ttp import cli, notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    prefs = _ncprefs(tmp_path, flags)
    before = prefs.read_bytes()
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    cli.main(["notifier", "test"])
    out = capsys.readouterr().out
    sender = "osascript" if flags is None else "tt-project"
    assert f"test notification sent ({sender})" in out and says in out, out
    if flags is None:   # not listed yet: one ping through the app brings macOS's Allow prompt
        assert "the tt-project app posted its first notification" in out and '"app": false' in out
        assert [c[-4:-1] for c in calls("open")] == [["--ttp-notify", "tt-project",
                                                      "tt-project alerts come from this app once you allow it."]]
    assert ("System Settings > Notifications > tt-project > Allow notifications on, alert style Persistent" in out) == hint
    assert prefs.read_bytes() == before, "macOS's notification settings are only read"
    assert "self-check: " in notifier.LOG.read_text() and says.rstrip(";") in notifier.LOG.read_text(), \
        "the log keeps what the check found"


@pytest.mark.parametrize("persist,urgency,expiry", [(None, b"critical", True), (False, b"normal", False)])
def test_linux_desktop_alerts_stay_until_dismissed_by_default(monkeypatch, tmp_path, persist, urgency, expiry):
    from ttp import notifier
    monkeypatch.setattr(notifier.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    argv = _notifier_stubs(monkeypatch, tmp_path, ["notify-send"])
    monkeypatch.setattr(notifier, "CONF", tmp_path / "notifier.json")
    if persist is not None:
        notifier.CONF.write_text(json.dumps({"persistent": persist}))
    notifier.show("t", "b", severity="high")
    got = argv("notify-send")
    assert got[got.index(b"-u") + 1] == urgency and ((b"-t" in got and got[got.index(b"-t") + 1] == b"0") == expiry)
    notifier.show("t", "b", severity="critical")
    assert argv("notify-send")[argv("notify-send").index(b"-u") + 1] == b"critical", "critical stays critical"


def test_setup_builds_the_macos_app_and_sends_its_first_test_even_on_a_tested_code_version(env, monkeypatch, tmp_path):
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    monkeypatch.delenv("TTP_TEST_NO_NOTIFIER")
    agent = tmp_path / "userhome" / "Library" / "LaunchAgents" / f"{notifier.LABEL}.plist"
    agent.parent.mkdir(parents=True)
    agent.write_text("<plist/>")
    monkeypatch.setattr(notifier, "install", lambda: "installed and started (test)")
    notifier.write_json(notifier.DELIVERY, {"tested": notifier.installed_code()})
    monkeypatch.setattr(notifier, "_service_on", lambda: False)
    assert notifier.refresh(send_test=True) == [] and not calls("osacompile"), "an agent turned off: no app, no test"
    monkeypatch.setattr(notifier, "_service_on", lambda: True)
    out = notifier.refresh(send_test=True)   # current macOS: no ncprefs file, `defaults` gives nothing either
    assert out[0].startswith("desktop notifier: notifier app ") and len(calls("open")) == 1, out
    assert any("the tt-project app posted its first notification" in ln for ln in out), "the Allow prompt"
    assert any("test notification sent (osascript)" in ln for ln in out) and len(calls("osascript")) == 1, \
        "unreadable settings never prove the app registered: the test keeps the sender"
    step = [ln for ln in out if "System Settings > Notifications > tt-project > Allow notifications on, alert style "
            "Persistent" in ln]
    assert len(step) == 1 and step[0].startswith("The tt-project app is not in System Settings") and \
        "macOS lets no program set another app's alert style" in step[0], "the one line naming what only the user can set"
    out = notifier.refresh(send_test=True)
    assert len(calls("open")) == 1 and len(calls("osacompile")) == 1 and "already went out" in out[-1], \
        "a rerun builds and sends nothing more"
    assert not [ln for ln in out if "alerts still come from" in ln], "the line prints once per setup run"
    assert notifier.show("t", "b")["backend"] == "osascript" and len(calls("open")) == 1, "alerts keep the sender"


def test_macos_notification_settings_are_read_through_defaults_when_the_plist_file_is_gone(monkeypatch, tmp_path):
    import plistlib
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    notifier.ensure_app()
    prefs = tmp_path / "ncprefs.out"
    stub = tmp_path / "bin" / "defaults"
    stub.write_text(f"#!{sys.executable}\nimport sys\nopen({str(tmp_path / 'defaults.calls')!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                    f"sys.stdout.buffer.write(open({str(prefs)!r}, 'rb').read())\n")
    stub.chmod(0o755)
    for flags, style, sender in ((None, "not registered", "osascript"), (8, "banners", "tt-project"),
                                 (16, "persistent", "tt-project")):
        apps = [{"bundle-id": "com.example.other", "flags": 16}] if flags is None else \
            [{"bundle-id": "com.tt-project.notifier", "flags": flags}]
        prefs.write_bytes(plistlib.dumps({"apps": apps}))
        assert notifier.alert_style() == style and notifier.show("t", "b")["backend"] == sender, flags
    assert set((tmp_path / "defaults.calls").read_text().splitlines()) == {"export com.apple.ncprefs -"}, "read only"
    prefs.write_bytes(plistlib.dumps({"apps": []}))
    assert notifier.register_app()[0].startswith("the tt-project app posted its first notification")
    assert len(calls("open")) == 3 and notifier.show("t", "b")["backend"] == "osascript", \
        "readable settings that do not list the app keep the sender, even after its first post"
    prefs.write_bytes(plistlib.dumps({}))   # an export with no apps key at all (current macOS): says nothing
    assert notifier.alert_style() == "unknown" and notifier.show("t", "b")["backend"] == "osascript"
    assert notifier.register_app()[0].startswith("the tt-project app posted its first notification")
    assert len(calls("open")) == 4 and notifier.show("t", "b")["backend"] == "osascript", "never switches senders"


@pytest.mark.parametrize("answer", ["fails", "times out", "empty"])
def test_a_failed_timed_out_or_empty_defaults_export_never_switches_senders(monkeypatch, tmp_path, answer):
    import subprocess
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    assert notifier.ensure_app()[0]
    stub = tmp_path / "bin" / "defaults"
    stub.write_text(f"#!{sys.executable}\nimport sys\nsys.exit({1 if answer == 'fails' else 0})\n")
    stub.chmod(0o755)
    run = subprocess.run

    def fake_run(args, *a, **kw):
        if answer == "times out" and args[0] == "defaults":
            raise subprocess.TimeoutExpired(args, kw.get("timeout"))
        return run(args, *a, **kw)
    monkeypatch.setattr(notifier.subprocess, "run", fake_run)
    for _ in range(2):   # before and after the app's first post
        assert notifier.alert_style() == "unknown" and not notifier.app_registered()
        assert notifier.show("t", "b")["backend"] == "osascript", answer
        notifier.register_app()
    assert len(calls("open")) == 2 and len(calls("osascript")) == 2 and not notifier.delivery().get("app_allowed")


def _usernoted_log(tmp_path, text=None, rc=0, after=0):
    """A stub `log` that prints `text` (usernoted's lines) from its read number `after` + 1 on (nothing before:
    the record is not there yet) and logs its argv to log.calls; None: no `log`."""
    stub = tmp_path / "bin" / "log"
    if text is None:
        stub.unlink(missing_ok=True)
        return
    calls = str(tmp_path / 'log.calls')
    stub.write_text(f"#!{sys.executable}\nimport json, sys\n"
                    f"open({calls!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                    f"if len(open({calls!r}).read().splitlines()) > {after}:\n    sys.stdout.write({text!r})\n"
                    f"sys.exit({rc})\n")
    stub.chmod(0o755)


_TS = "2026-01-01 09:00:00.123 Df usernoted[512:1a2b] [com.apple.unc:application]"   # `log show --style compact`


@pytest.mark.parametrize("text,rc,switches", [
    ('usernoted: Delivering <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n', 0, True),
    ('usernoted: Presenting <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n', 0, True),
    ('usernoted: Delivering <NotificationRecord app:"com.tt-project.notifier">\n'
     'usernoted: com.tt-project.notifier: authorization denied\n', 0, False),
    ("", 0, False),   # nothing in the log
    # real compact records, one spanning lines: the bundle is on a continuation line
    (f'Timestamp               Ty Process[PID:TID]\n{_TS} Delivering <NotificationRecord app:"com.tt-project.notifier" '
     'ident:"1" req:"A1" uuid:"B2" priority:2(high) interrupt:1 actions:0>\n', 0, True),
    (f'Timestamp               Ty Process[PID:TID]\n{_TS} Presenting <NotificationRecord\n'
     '    app:"com.tt-project.notifier" ident:"1" req:"A1" uuid:"B2"\n    priority:2(high) interrupt:1 actions:0>\n', 0, True),
    # held back or off: never allowed, whatever else the log says
    (f'{_TS} Not presenting <NotificationRecord app:"com.tt-project.notifier" ident:"1">: muted by display state\n',
     0, False),
    (f'{_TS} Not presenting <NotificationRecord app:"com.tt-project.notifier" ident:"1">: suppressed by Focus\n',
     0, False),
    (f'{_TS} Not delivering <NotificationRecord app:"com.tt-project.notifier" ident:"1">: notifications disabled\n',
     0, False),
    (f'{_TS} Not delivering <NotificationRecord\n    app:"com.tt-project.notifier" ident:"1">: notifications disabled\n',
     0, False),
    (f'{_TS} Delivering <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n'
     f'{_TS} Not presenting <NotificationRecord app:"com.tt-project.notifier" ident:"1">: suppressed by Focus\n', 0, False),
    (f'{_TS} Withdrawing <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n', 0, False),   # unknown
    ('usernoted: Delivering <NotificationRecord app:"com.tt-project.notifier">\n', 1, False),   # log show fails
    (f'{_TS} Error delivering <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n', 0, False),
    (f'{_TS} Will not be delivering <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n', 0, False),
    (None, 0, False),   # no `log` at all
])
def test_where_macos_settings_list_no_apps_usernoted_log_decides_the_app_is_allowed(monkeypatch, tmp_path,
                                                                                      text, rc, switches):
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)   # no ncprefs file and no `defaults`: settings say nothing
    _usernoted_log(tmp_path, text, rc)
    ok, lines = notifier.test()
    sender = "tt-project" if switches else "osascript"
    assert ok and calls("open")[0][-2] == "tt-project alerts come from this app once you allow it.", "its first post"
    assert f"test notification sent ({sender}); macOS does not say whether it was shown" in lines, lines
    assert len(calls("open")) == (2 if switches else 1) and bool(calls("osascript")) != switches
    step = [ln for ln in lines if ln.startswith("alerts still come from Script Editor")]
    assert not step, "the pending app's step prints once, from fix_steps"
    pend = [ln for ln in lines if "is not in System Settings > Notifications yet" in ln]
    assert len(pend) == (0 if switches else 1), lines
    assert any(ln.startswith("alert style: macOS does not say here") for ln in lines) == switches
    assert notifier.show("t", "b")["backend"] == ("tt-project" if switches else "osascript")
    if text is not None:
        argv = json.loads((tmp_path / "log.calls").read_text().splitlines()[0])
        assert argv[:2] == ["show", "--style"] and "--start" in argv and \
            argv[-1] == 'process == "usernoted" AND eventMessage CONTAINS "com.tt-project.notifier"', "read only"
    n = len((tmp_path / "log.calls").read_text().splitlines()) if text is not None else 0
    notifier.show("t", "b")
    m = len((tmp_path / "log.calls").read_text().splitlines()) if text is not None else 0
    assert m == n, "an alert re-reads the log at most every LOG_CHECK_S, and never once it showed the app allowed"


@pytest.mark.parametrize("text,switches", [
    (f'{_TS} Delivering <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n', True),
    ("", False),
])
def test_setup_polls_usernoted_log_after_the_first_post_and_never_backs_off_on_an_early_read(monkeypatch, tmp_path,
                                                                                            text, switches):
    from ttp import notifier
    _mac_app_stubs(monkeypatch, tmp_path)
    monkeypatch.setattr(notifier, "LOG_SETTLE_S", 1.5)
    monkeypatch.setattr(notifier, "LOG_POLL_S", 0.5)
    # A test clock only the notifier reads, moved only by its sleeps: the read count decides, not load.
    clock = {"t": float(int(time.time()))}

    class _Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        def time(self):
            return clock["t"]

        def sleep(self, s):
            clock["t"] += s
    monkeypatch.setattr(notifier, "time", _Clock())
    _usernoted_log(tmp_path, text, after=2)   # the record shows only from the third read on (usernoted is slower)
    t0 = notifier.time.time()
    ok, lines = notifier.test()
    reads = len((tmp_path / "log.calls").read_text().splitlines())
    assert ok and "test notification sent (osascript); macOS does not say whether it was shown" in lines, lines
    assert ("macOS shows the tt-project app allowed: alerts come from it from now on" in lines) == switches
    d = notifier.delivery()
    assert reads >= 3 and bool(d.get("app_allowed")) == switches
    assert notifier.show("t", "b")["backend"] == ("tt-project" if switches else "osascript")
    if switches:
        assert notifier.time.time() - t0 < notifier.LOG_SETTLE_S, "a decisive record ends the poll early"
    else:
        assert d["app_log_checked"] >= d["app_posted"] + notifier.LOG_SETTLE_S, "only a read after the window backs off"


def test_an_alert_read_of_usernoted_log_before_the_window_ends_sets_no_back_off(monkeypatch, tmp_path):
    from ttp import notifier
    _mac_app_stubs(monkeypatch, tmp_path)
    monkeypatch.setattr(notifier, "LOG_SETTLE_S", 3600)
    notifier.ensure_app()
    _usernoted_log(tmp_path, f'{_TS} Delivering <NotificationRecord app:"com.tt-project.notifier" ident:"1">\n', after=1)
    notifier.register_app()
    assert notifier.show("t", "b")["backend"] == "osascript" and not notifier.delivery().get("app_log_checked")
    assert notifier.show("t", "b")["backend"] == "tt-project", "the next alert reads again, no LOG_CHECK_S back-off"


def test_the_app_allowance_in_the_log_is_looked_for_only_after_its_post_and_listed_apps_decide_first(
        monkeypatch, tmp_path):
    from ttp import notifier
    calls = _mac_app_stubs(monkeypatch, tmp_path)
    notifier.ensure_app()
    _usernoted_log(tmp_path, 'usernoted: Delivering <NotificationRecord app:"com.tt-project.notifier">\n')
    assert notifier.show("t", "b")["backend"] == "osascript" and not (tmp_path / "log.calls").exists(), \
        "no post through the app yet: nothing to look for"
    _ncprefs(tmp_path)   # settings list apps, not this one: they decide, the log is not read
    notifier.register_app()
    assert notifier.show("t", "b")["backend"] == "osascript" and not (tmp_path / "log.calls").exists()
    (tmp_path / "userhome" / "Library" / "Preferences" / "com.apple.ncprefs.plist").unlink()
    d = notifier.delivery()
    notifier.write_json(notifier.DELIVERY, dict(d, app_posted=d["app_posted"] - notifier.LOG_WINDOW_S - 1))
    assert notifier.show("t", "b")["backend"] == "osascript" and not (tmp_path / "log.calls").exists(), \
        "a post older than LOG_WINDOW_S is not looked for"
    assert len(calls("open")) == 1


@pytest.mark.parametrize("line,says", [
    ("Not presenting <NotificationRecord app:\"com.apple.ScriptEditor2\">: muted by display state",
     "macOS muted the test notification while the screen is shared or mirrored"),
    ("Not presenting <NotificationRecord app:\"com.apple.ScriptEditor2\">: suppressed by Focus",
     "macOS held the test notification back for a Focus mode"),
    ("Presenting <NotificationRecord app:\"com.apple.ScriptEditor2\">", None),
])
def test_ttp_notifier_test_says_when_macos_muted_the_test_for_screen_sharing_or_focus(monkeypatch, tmp_path, line, says):
    from ttp import notifier
    _mac_app_stubs(monkeypatch, tmp_path, tools=("osascript",))   # no app: the test goes through osascript
    _usernoted_log(tmp_path, f"usernoted: {line}\n")
    ok, lines = notifier.test()
    assert ok and [ln for ln in lines if ln.startswith("macOS muted") or ln.startswith("macOS held")] == \
        ([] if says is None else [next(ln for ln in lines if ln.startswith(says))])
    assert json.loads((tmp_path / "log.calls").read_text().splitlines()[0])[-1].endswith(
        'CONTAINS "com.apple.ScriptEditor2"'), "only the test sender's lines"


def _task_with_id(p, tid):
    p.db.x("UPDATE tasks SET id=? WHERE id=?", (tid, p.db.add_task(f"task {tid}")))
    return tid


def _task_mute(p, match, source="daemon:wait_stale"):
    """A mute of `source` on `match`, written as screen.mute writes one (it refuses a match under 3 characters)."""
    from ttp import screen
    m = screen.mute(p.db, source, "placeholder", 48, why="known")
    p.db.set_kv(screen.MUTES_KEY, [x for x in p.db.kv(screen.MUTES_KEY) if x["match"] != "placeholder"]
                + [{**m, "match": match}])


@pytest.mark.parametrize("finish", ["done", "failed", "cancelled"])
def test_a_mute_keyed_to_a_task_ends_when_that_task_finishes_and_no_other_mute_does(env, finish):
    """A coordinator mute of daemon:wait_stale '#<id>' outlived its task by a day, so status kept showing it and
    the daily audit listed it as an override held past its premise. Once the task is done, failed or cancelled,
    its '#<id>' and 'probe:#<id>' mutes (any source) end; another task's, a prefix's and free text's stay."""
    from ttp import screen
    p = make(env)
    for tid in (4, 7, 41):
        _task_with_id(p, tid)
    _task_mute(p, "#7")
    _task_mute(p, "probe:#7", source="daemon:probe")
    _task_mute(p, "#4")
    _task_mute(p, "#41")
    _task_mute(p, "probe:#71")
    _task_mute(p, "task #7 is slow")
    active = lambda: sorted(m["match"] for m in screen.mutes(p.db))
    every = sorted(["#7", "probe:#7", "#4", "#41", "probe:#71", "task #7 is slow"])
    assert screen.end_task_mutes(p.db) == [] and active() == every, "a running task keeps its mutes"

    if finish == "cancelled":
        assert p.db.cancel(7) == ""
    else:
        p.db.update_task(7, status=finish)
    ended = screen.end_task_mutes(p.db, where=p)
    assert sorted(m["match"] for m in ended) == ["#7", "probe:#7"]
    assert active() == sorted(["#4", "#41", "probe:#71", "task #7 is slow"])
    events = p.db.q("SELECT status, text FROM events WHERE text LIKE 'mute ended:%'")
    assert len(events) == 2 and all("(task #7 ended)" in e["text"] and e["status"] == "handled" for e in events)
    assert screen.end_task_mutes(p.db) == [] and len(p.db.q("SELECT 1 FROM events WHERE text LIKE 'mute ended:%'")) == 2, \
        "ending again is a no-op"

    p.db.update_task(41, status=finish)   # the whole key: '#4' is not '#41'
    assert [m["match"] for m in screen.end_task_mutes(p.db)] == ["#41"] and "#4" in active()
    p.db.update_task(41, status="queued")
    _task_mute(p, "#41")
    p.db.update_task(4, status=finish)    # and '#41' is not '#4'
    assert [m["match"] for m in screen.end_task_mutes(p.db)] == ["#4"]
    assert active() == sorted(["#41", "probe:#71", "task #7 is slow"])


def test_the_daemon_tick_ends_the_mutes_of_a_finished_task(env):
    """The tick's sweep covers every way a task finishes: a status written by any path ends its mutes."""
    from ttp import screen
    p = make(env)
    _task_with_id(p, 12)
    _task_mute(p, "#12")
    _task_mute(p, "#13")
    p.db.x("UPDATE tasks SET status='done' WHERE id=12")   # as the push queue and landing checks close a task
    _failing_step_daemon(p.base, []).tick()
    assert [m["match"] for m in screen.mutes(p.db)] == ["#13"]
    assert p.db.q("SELECT 1 FROM events WHERE text LIKE 'mute ended:%#12%(task #12 ended)%'")


def _codex_auth(home, account_id=None, mode="chatgpt", key=None, id_claims=None):
    """A CODEX_HOME holding an auth.json like Codex writes (fake tokens only)."""
    import base64
    home.mkdir(parents=True, exist_ok=True)
    tokens = {"access_token": "at-SECRET-access", "refresh_token": "rt-SECRET-refresh"}
    if account_id:
        tokens["account_id"] = account_id
    if id_claims is not None:
        body = base64.urlsafe_b64encode(json.dumps(id_claims).encode()).decode().rstrip("=")
        tokens["id_token"] = f"eyJhbGciOiJub25lIn0.{body}.c2lnLVNFQ1JFVA"
    auth = {"auth_mode": mode, "OPENAI_API_KEY": key, "tokens": None if mode == "api_key" else tokens}
    (home / "auth.json").write_text(json.dumps(auth))
    return home


def test_codex_account_reads_codex_home_and_tells_accounts_apart_without_secrets(env, monkeypatch):
    """The Codex label follows CODEX_HOME, differs per account id, repeats for the same one, and
    carries neither the email nor a token: only the mode and a short opaque hash."""
    from ttp.providers import get_provider
    codex, tmp = get_provider("codex"), env["tmp"]
    monkeypatch.setenv("HOME", str(tmp / "home"))   # a ~/.codex here must not be read
    _codex_auth(tmp / "home" / ".codex", "acct-home-default")
    labels = {}
    for name, kw in (("a", {"account_id": "acct-1111"}), ("a2", {"account_id": "acct-1111"}),
                     ("b", {"account_id": "acct-2222"}),
                     ("jwt", {"id_claims": {"email": "someone@example.com", "sub": "user-x",
                                            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-3333"}}}),
                     ("key1", {"mode": "api_key", "key": "sk-SECRET-one"}),
                     ("key2", {"mode": "api_key", "key": "sk-SECRET-two"})):
        monkeypatch.setenv("CODEX_HOME", str(_codex_auth(tmp / name, **kw)))
        labels[name] = (codex.account(), codex.account_kind())
    monkeypatch.setenv("CODEX_HOME", str(tmp / "home" / ".codex"))
    labels["home"] = (codex.account(), codex.account_kind())
    assert labels["a"] == labels["a2"] and labels["a"][0] != labels["b"][0], labels
    assert len({v[0] for k, v in labels.items() if k != "a2"}) == 6, "two accounts share a label"
    assert labels["a"][1] == labels["b"][1] == "codex (chatgpt)" and labels["key1"][1] == "codex (api_key)"
    assert all(re.fullmatch(r"codex \((chatgpt|api_key)\) [0-9a-f]{10}", v[0]) for v in labels.values()), labels
    text = json.dumps(labels)
    assert not re.search(r"SECRET|@|acct-|sk-|user-x", text), text
    monkeypatch.setenv("CODEX_HOME", str(tmp / "missing"))
    assert codex.account() == codex.account_kind() == ""
    (tmp / "bad").mkdir()
    (tmp / "bad" / "auth.json").write_text("[1, 2]")
    monkeypatch.setenv("CODEX_HOME", str(tmp / "bad"))
    assert codex.account() == codex.account_kind() == ""


def test_a_codex_login_back_on_another_chatgpt_account_is_an_account_switch(env, monkeypatch):
    """Two ChatGPT logins used to share one label, so the breaker's account-switch hold missed the
    switch: now the login back under another account id is held, the same one is not."""
    p = make(env)
    from ttp import alerts
    from ttp.daemon import Daemon
    from ttp.providers import get_provider
    tmp = env["tmp"]
    monkeypatch.setenv("CODEX_HOME", str(_codex_auth(tmp / "one", "acct-1111")))
    p.db.x("INSERT INTO runs(role,provider,account,started,ended,status) VALUES('worker','codex',?,?,?,'ok')",
           (get_provider("codex").account(), time.time() - 60, time.time() - 50))
    d = Daemon(p.base)
    d.open_breaker("codex", "401")
    rec = alerts.breaker(p.db, "codex")
    assert rec["account"] and rec["account_kind"] == "codex (chatgpt)"
    assert d._account_switched("codex", rec) is None, "the same account was taken for a switch"
    monkeypatch.setenv("CODEX_HOME", str(_codex_auth(tmp / "two", "acct-2222")))
    assert d._account_switched("codex", rec) == {"from": "codex (chatgpt)", "to": "codex (chatgpt)"}
    assert "acct-" not in json.dumps(alerts.breaker(p.db, "codex"))


def _run_start_flaps(env, monkeypatch):
    """A daemon whose run starts fail and succeed in turn, on a clock the test moves."""
    from ttp import alerts
    from ttp.daemon import Daemon
    monkeypatch.delenv("TTP_TEST_CLEAR_HOLD_S")   # the real healthy window
    p = make(env)
    d = Daemon(p.base)
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    tid = p.db.add_task("queued work")

    def fail():
        p.db.update_task(tid, status="queued", not_before=clock[0] + 60, blocked_reason=alerts.START_FAILED + "OSError")
        d.alert("run-start", "Runs cannot start (OSError). Tasks stay queued and retry every minute.", "high")
        d.sweep_alerts()

    def ok():
        p.db.update_task(tid, status="queued", not_before=None, blocked_reason=None)
        d.sweep_alerts()

    def said(kind):
        return p.db.one("SELECT COUNT(*) n FROM messages WHERE ref='run-start' AND kind=?", (kind,))["n"]

    return p, d, clock, fail, ok, said


def test_a_flapping_run_start_fault_sends_one_alert_and_clears_once_after_the_healthy_window(env, monkeypatch):
    from ttp import alerts
    p, d, clock, fail, ok, said = _run_start_flaps(env, monkeypatch)
    start = clock[0]
    for _ in range(20):   # fail, then a good start, every 14 s: 20 toggles inside 10 minutes
        fail()
        clock[0] += 7
        ok()
        clock[0] += 7
    assert said("alert") == 1 and said("resolved") == 0
    assert clock[0] - start < alerts.CLEAR_HOLD_S
    ep = p.db.one("SELECT * FROM alerts WHERE key='run-start'")
    assert ep["cleared"] is None and ep["last"] > ep["raised"]   # repeats only moved its last-seen time
    last_fail = ep["last"]
    clock[0] = last_fail + alerts.CLEAR_HOLD_S - 1
    ok()
    assert said("resolved") == 0   # healthy, but not yet for the whole window
    clock[0] = last_fail + alerts.CLEAR_HOLD_S + 60
    ok()
    assert said("alert") == 1 and said("resolved") == 1
    assert p.db.one("SELECT cleared FROM alerts WHERE key='run-start'")["cleared"] >= last_fail + alerts.CLEAR_HOLD_S
    assert not (p.db.kv(alerts.HEALTHY) or {})


def test_a_fault_that_recurs_after_staying_cleared_past_the_window_alerts_again(env, monkeypatch):
    from ttp import alerts
    p, d, clock, fail, ok, said = _run_start_flaps(env, monkeypatch)
    fail()
    clock[0] += 30
    ok()
    clock[0] += alerts.CLEAR_HOLD_S + 30
    ok()
    assert said("alert") == 1 and said("resolved") == 1
    clock[0] += 60
    fail()
    assert said("alert") == 2
    assert len(p.db.q("SELECT id FROM alerts WHERE key='run-start'")) == 2
    # A status condition without a clear message keeps closing at once.
    p.db.post("out", "an unchecked report", chat=None, kind="alert", severity="high", ref="unknown-kind")
    clock[0] += alerts.DAY + 1
    assert any(ep["key"] == "unknown-kind" for ep in alerts.sweep(p.db, clock[0]))


def _redeploy_setup(env, tmp_path, alone=True):
    """Project p holds a rollback alert about 'alpha', the one project on this host, which the rollback
    left on 0.4.9 while the installed release is 0.5.0; plus an unrelated keyed and an unkeyed alert.
    `alone`: p is registered elsewhere, so alpha is the only project on this host."""
    from ttp import deploy, project
    p = make(env)
    if alone:
        project.register(p.name, {"host": "elsewhere", "dir": str(p.root)})
    _deploy_lib("0.5.0")
    base, _ = _deploy_project(tmp_path, "alpha", "0.4.9")
    ids = {"rb": p.db.post("out", "The daemon did not start after a runtime change, so the harness runtime was "
                           "rolled back to abc", kind="alert", severity="high", ref=deploy.redeploy_key("alpha")),
           "keyed": p.db.post("out", "Unrelated condition", kind="alert", severity="high", ref="unrelated:x"),
           "plain": p.db.post("out", "Unrelated note with no condition", kind="alert", severity="high")}
    return p, base, ids


def _deploy_alpha(base, version, started):
    """alpha's later deploy: its files and the release at `version`, its daemon started at `started`
    and ticked on the files since."""
    rt = base / "harness" / "runtime" / "ttp"
    (rt / "__init__.py").write_text(f'__version__ = "{version}"\n')
    os.utime(rt / "__init__.py", (started - 1, started - 1))
    _deploy_lib(version)
    hb = base / "state" / "heartbeat"
    data = json.loads(hb.read_text())
    data["receipt"].update(version=version, started=started)
    hb.write_text(json.dumps(data))
    os.utime(base / "state" / "tick_done", (started + 1, started + 1))


@pytest.mark.parametrize("version", ["0.5.0", "0.5.1"])
def test_a_rollback_alert_clears_once_a_later_deploy_on_the_host_is_verified_running(env, tmp_path, version):
    """The rollback alert leaves 'needs you', status and late chat delivery once every project here runs
    the installed release on a daemon started after the alert: the rolled-back version or any later one.
    A daemon that only ran on since before the alert, or a project still behind, keeps it. Unrelated
    alerts stay."""
    from ttp import alerts, overview
    from ttp.cli import status_text
    p, base, ids = _redeploy_setup(env, tmp_path)
    now = time.time()
    shown = lambda t: {m["id"] for m in alerts.needs_you(p.db, t)}   # noqa: E731
    assert shown(now + 1) == set(ids.values())
    assert f"needs you (alert {ids['rb']}, " in status_text(p)
    assert overview.deployed()["rc"] == overview.PENDING and alerts.sweep(p.db, now + 1) == []
    # Every project runs the installed release, but on the daemon from before the alert: no later deploy.
    _deploy_alpha(base, "0.4.9", now - 60)
    assert overview.deployed()["rc"] == overview.OK and shown(now + 2) == set(ids.values())
    _deploy_alpha(base, version, now + 5)
    assert overview.deployed(now=now + 10)["rc"] == overview.OK
    assert shown(now + 10) == {ids["keyed"], ids["plain"]}
    st = status_text(p)
    assert f"alert {ids['rb']}," not in st and f"alert {ids['keyed']}," in st and f"alert {ids['plain']}," in st, st
    rb = p.db.one("SELECT * FROM messages WHERE id=?", (ids["rb"],))
    assert alerts.cleared(p.db, rb, now + 10), "a chat that has not read it yet never gets it late"
    assert [e["key"] for e in alerts.sweep(p.db, now + 10)] == ["redeploy:alpha"]
    told = p.db.q("SELECT text FROM messages WHERE kind='resolved' AND ref='redeploy:alpha'")
    assert [m["text"] for m in told] == ["Cleared: A later deploy runs on this host: alpha and every other project "
                                         "here run the installed release."]
    feed = {m["id"]: m["state"] for m in alerts.feed(p.db, now + 11)}
    assert feed[ids["rb"]] == "cleared" and ids["keyed"] not in feed


def test_ack_closes_an_alert_with_no_condition_key_by_the_id_status_shows(env, tmp_path, capsys):
    """`ttp alerts <project> --ack <id>` takes the id status and the web app show: an unkeyed alert closes
    at once (no hour in 'needs you', no late chat delivery), told once; a repeat is a no-op. Other alerts
    stay, and an id that is no alert names the command that lists them."""
    from ttp import alerts
    from ttp.cli import main
    from ttp.notifier import alerts_since
    p, _, ids = _redeploy_setup(env, tmp_path, alone=False)
    now = time.time()
    assert main(["alerts", p.name, "--ack", str(ids["plain"]), "--why", "seen, handled by hand"]) in (None, 0)
    assert f"Acknowledged alert #{ids['plain']}: seen, handled by hand" in capsys.readouterr().out
    assert {m["id"] for m in alerts.needs_you(p.db, now + 1)} == {ids["rb"], ids["keyed"]}
    row = p.db.one("SELECT * FROM messages WHERE id=?", (ids["plain"],))
    assert alerts.cleared(p.db, row, now + 1)
    assert [r["cleared"] for r in alerts_since(p, 0) if r["id"] == ids["plain"]] == [True]
    feed = {m["id"]: m["state"] for m in alerts.feed(p.db, now + 1)}
    assert feed[ids["plain"]] == "cleared"
    again = alerts.ack(p.db, ids["plain"], "again", now + 2)
    assert again["cleared"] and again["message"] == ids["plain"]
    told = p.db.q("SELECT text FROM messages WHERE kind='resolved' AND text LIKE 'Acknowledged alert%'")
    assert [m["text"] for m in told] == [f"Acknowledged alert #{ids['plain']}: seen, handled by hand"]
    ask = p.db.post("out", "Which board?", kind="ask", severity="high")
    with pytest.raises(ValueError, match=r"no alert with message id #\d+: `ttp alerts <project>` lists"):
        alerts.ack(p.db, ask, "x", now + 3)


def test_a_machine_change_left_past_its_chain_is_repaged_to_its_maker_never_a_chat(env):
    """Once its chain is used up, an expired change goes back to the last project in it once a day as a
    coordinator event (claimed only by that project's daemon); no chat on the host gets an alert."""
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    from ttp.daemon import Daemon
    a, b = make(env, "proj-a"), _second_project(env, "proj-b")
    mm.add("box-1", tags="device")
    mm.set_recovery("box-1", owner="proj-a")
    now = time.time()
    ml.add_change("box-1", "stopped the recovery watchdog", "systemctl start watchdog", "proj-a", expires="1h", now=now - 3 * 86400)
    ok = lambda n: (True, "")   # noqa: E731
    t1 = now - ml.REPAGE_S - 60
    assert ml.route(t1, able=ok, claimer="proj-b") == [], "proj-a's own page"
    first = ml.route(t1, able=ok, claimer="proj-a")
    assert [x["target"] for x in first] == ["proj-a"]
    ml.delivered(first[0])
    assert ml.route(now - 30, able=ok, claimer="proj-b") == [], "proj-a's repeat"
    Daemon(b.base).route_machines(every_s=0)   # the co-tenant's own tick: nothing reaches its chat
    pages = ml.route(now - 30 + ml.CLAIM_S, able=ok, claimer="proj-a")
    assert [x["target"] for x in pages] == ["proj-a"] and pages[0]["fp"].endswith("/r1"), pages
    assert pages[0]["severity"] == "high"   # risky and left a day
    assert Daemon(a.base)._machine_page(pages[0], now)
    ml.delivered(pages[0])
    ev = a.db.q("SELECT fingerprint, severity FROM events WHERE kind='machine_change_overdue' ORDER BY id")
    assert [e["fingerprint"] for e in ev][-1].endswith("/r1") and ev[-1]["severity"] == "high", ev
    for proj in (a, b):
        assert not proj.db.one("SELECT id FROM messages WHERE kind IN ('alert','ask') AND text LIKE '%machine change%'")


def test_a_machine_change_whose_projects_are_elsewhere_alerts_no_chat_here(env):
    """An expired change whose maker, recovery owner and fallback are none of this host's projects keeps
    being relayed to them, once a day at most; no chat here gets an alert, a listing project's neither."""
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    from ttp.daemon import Daemon
    b, c = make(env, "proj-b"), _second_project(env, "proj-c")
    mm.add("box-1", tags="device")
    mm.set_recovery("box-1", owner="proj-y")
    now = time.time()
    ml.add_change("box-1", "stopped the recovery watchdog", "systemctl start watchdog", "proj-x", expires="1h", now=now - 5 * 86400)
    ok = lambda n: (True, "")   # noqa: E731
    for i, who in enumerate(("proj-x", "proj-y")):   # pages to projects not on this host are relayed, as before
        got = ml.route(now - (3 - i) * (ml.REPAGE_S + 60), able=ok, claimer="proj-b")
        assert [x["target"] for x in got] == [who]
        ml.delivered(got[0])
    got = ml.route(now - 60, able=ok, claimer="proj-b")
    assert [x["target"] for x in got] == ["proj-y"], "the last project again, not the user"
    ml.delivered(got[0])
    assert ml.route(now, able=ok, claimer="proj-b") == [], "at most once a day"
    c.set_config("machines.allowed", ["box-1"])
    for proj in (b, c):
        Daemon(proj.base).route_machines(every_s=0)
        assert not proj.db.one("SELECT id FROM messages WHERE kind='alert' AND text LIKE '%machine change%'")
    assert ml.orphan_lines() == []


def test_a_user_stage_machine_condition_page_reaches_only_its_owners_chat(env):
    """A machine condition's user page goes to the recovery owner's daemon, not to the reporting co-tenant."""
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    a, b = make(env, "proj-a"), _second_project(env, "proj-b")
    mm.add("box-1", tags="device")
    mm.set_recovery("box-1", owner="proj-a")
    t0 = time.time() - 6 * 3600
    ml.report("proj-b", "box-1", "held", "device held, no holder", now=t0)
    able = {"proj-a": (False, "its daemon is stopped"), "proj-b": (True, "")}.get
    first = t0 + ml.GRACE_S

    def tick(at, who):
        got = ml.route(at, able=able, claimer=who, healthy=lambda *x: [], quiet=lambda *x: ("", False))
        for x in got:
            ml.delivered(x)
        return [x for x in got if x["kind"] == "machine_condition"]
    assert tick(first, "proj-b") == [] and [x["target"] for x in tick(first, "proj-a")] == ["proj-a"]
    ml.report("proj-b", "box-1", "held", now=first + 60)
    tick(first + 60, "proj-a")
    later = first + 60 + ml.UNAVAILABLE_S
    ml.report("proj-b", "box-1", "held", now=later)
    assert tick(later, "proj-b") == [], "the reporter does not get the owner's user page"
    assert [x["target"] for x in tick(later + ml.CLAIM_S, "proj-a")] == [ml.USER]


def test_a_provider_whose_runs_make_no_model_call_stops_the_coordinator_until_a_model_free_check_passes(
        env, monkeypatch):
    """The case: a CLI logged out on a box with no internet fails with 0 tokens and no login
    refusal the daemon can read, so the coordinator retried every ~41 min. NO_CALL_STREAK such runs open
    the breaker and raise one alert; nothing starts on it while the login or HTTPS check fails; it
    resumes by itself once both pass."""
    p = make(env)
    from ttp import alerts
    from ttp import budget as bud
    from ttp import daemon as dm
    from ttp.daemon import NO_CALL_STREAK, Daemon
    from ttp.providers import get_provider
    d = Daemon(p.base)
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, *a, **k: started.append(role) or 0)
    d.gates["fake"] = bud.Gate("fake", regime="windows", max_parallel=6)
    login = env["tmp"] / "logged-in"
    login.write_text("")
    monkeypatch.setenv("TTP_FAKE_LOGIN", str(login))   # its CLI says logged in: the network is what fails
    monkeypatch.setattr(type(get_provider("fake")), "reach_host", lambda self, env=None: "api.example.com")
    up, probes = {"v": False}, []
    monkeypatch.setattr(dm, "_https_reaches", lambda host, timeout=5.0: probes.append(host) or up["v"])
    no_call = [{"type": "turn.started"}, {"type": "error", "message": "stream disconnected before completion"}]
    for i in range(NO_CALL_STREAK):
        assert not d._logged_out("fake"), f"the breaker opened after {i} runs"
        run, _ = _finished_run(d, no_call, provider="fake")
        assert run["status"] == "failed" and run["cost_usd"] == 0, dict(run)
    assert d._logged_out("fake") and alerts.breaker(p.db, "fake").get("reach")
    for _ in range(NO_CALL_STREAK):   # more of them while it is open raise nothing new
        _finished_run(d, no_call, provider="fake")
    texts = [a["text"] for a in p.db.q("SELECT text FROM alerts WHERE key='auth:fake'")]
    assert len(texts) == 1, texts
    assert "log in" in texts[0] and "restore its network" in texts[0] and "user's decision" in texts[0]
    assert "No worker logs in" in texts[0] and "coordinator" in texts[0]
    p.db.post("in", "status?", chat="cli")
    p.db.x("UPDATE messages SET ts=ts-60")
    for _ in range(3):   # the HTTPS check fails: the coordinator stays stopped, no run checks it
        p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
        d.sweep_alerts(); d.maybe_coordinate()
    assert started == [] and probes == ["api.example.com"] * 3, (started, probes)
    up["v"] = True
    p.db.set_kv("auth_breaker:fake", {**alerts.breaker(p.db, "fake"), "next_check": time.time() - 1})
    d.sweep_alerts()
    assert alerts.breaker(p.db, "fake") is None and not d._logged_out("fake")
    d.maybe_coordinate()
    assert started == ["coordinator"], started
    # A run that answers ends a streak.
    for _ in range(NO_CALL_STREAK - 1):
        _finished_run(d, no_call, provider="fake")
    _finished_run(d, [{"type": "assistant", "message": {"id": "m1", "model": "x"}}], provider="fake")
    _finished_run(d, no_call, provider="fake")
    assert not d._logged_out("fake")


@pytest.mark.parametrize("exit_extra", [{"launched": False}, {"launch_error": "exec failed: no such file"},
                                        {"stopped": "hung"}])
def test_runs_that_never_tried_the_model_leave_the_no_call_streak_alone(env, monkeypatch, exit_extra):
    """Review #110: a run refused before launch, one the runner could not exec and a supervisor stall
    never asked the model, so NO_CALL_STREAK of them in a row open no breaker and raise no alert, and
    they do not end a streak either."""
    p = make(env)
    from ttp.daemon import NO_CALL_KEY, NO_CALL_STREAK, Daemon
    d = Daemon(p.base)
    db = d.p.db

    def finish(extra):
        tid = db.add_task("build", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
        db.update_task(tid, status="running")
        rid = db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                   "VALUES(?,'worker','fake','opus',?,'running',?,'{}')", (tid, time.time() - 600, d.boot))
        run_dir = d.p.runs / str(rid)
        run_dir.mkdir(parents=True)
        db.x("UPDATE runs SET dir=? WHERE id=?", (str(run_dir), rid))
        (run_dir / "output.jsonl").write_text("")
        (run_dir / "stderr.log").write_text("")
        d.finish_run(db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": 1, "started": time.time() - 600, "ended": time.time(), "stopped": None, **extra})

    for _ in range(NO_CALL_STREAK + 1):
        finish(exit_extra)
    assert not d._logged_out("fake") and db.kv(NO_CALL_KEY + "fake") is None
    assert not db.q("SELECT text FROM alerts WHERE key='auth:fake'")
    finish({})   # a launched run with no call starts a streak; an untried one keeps it as it is
    finish(exit_extra)
    assert len((db.kv(NO_CALL_KEY + "fake") or {}).get("runs") or []) == 1


def test_the_https_check_fails_fast_when_the_host_does_not_resolve(monkeypatch):
    """Review #110: urlopen's timeout does not bound the DNS lookup, so a dead resolver is checked
    first with the bounded _resolves and no HTTPS request is made."""
    import urllib.request
    from ttp import daemon as dm
    opened = []
    monkeypatch.setattr(dm, "_resolves", lambda host: False)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: opened.append(a))
    assert dm._https_reaches("api.example.com") is False and opened == []


def test_the_notifier_agent_runs_at_standard_priority_and_an_old_background_one_is_reinstalled(
        env, monkeypatch, tmp_path):
    import plistlib
    from ttp import notifier
    _install_template(env)
    _notifier_files(monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.delenv("TTP_TEST_NO_NOTIFIER", raising=False)
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    monkeypatch.setattr(notifier.subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(
        args, 113 if args[:2] == ["launchctl", "print"] else 0, "", ""))   # a bootout unloads it
    assert notifier.install() == "installed and started (launchd)"
    plist = notifier.agent_file()
    assert plistlib.loads(plist.read_bytes())["ProcessType"] == "Standard"
    # An agent an older tt-project installed at Background priority is reinstalled though it runs this code.
    monkeypatch.setattr(notifier, "enabled", lambda max_age_s=0: True)
    monkeypatch.setattr(notifier, "running", lambda: {"code": notifier.installed_code()})
    monkeypatch.setattr(notifier, "ensure_app", lambda: (None, ""))
    assert notifier.refresh(send_test=False) == []
    plist.write_bytes(plistlib.dumps({**plistlib.loads(plist.read_bytes()), "ProcessType": "Background"}))
    assert notifier.refresh(send_test=False)[0].startswith("desktop notifier: installed and started (launchd)")
    assert plistlib.loads(plist.read_bytes())["ProcessType"] == "Standard"


def test_a_dns_failure_holds_coordinator_turns_across_daemons_and_one_turn_starts_once_it_resolves(
        env, monkeypatch):
    """The field case: the API host did not resolve and a coordinator turn started every few minutes,
    each lost after retrying EAI_AGAIN, while a user message waited. The hold stops every turn, the
    overseer's wake (a Daemon of its own) too, and the turn after the host resolves answers the message."""
    from ttp import daemon as dm
    p = make(env)
    monkeypatch.setattr(dm, "_proxied", lambda: False)
    monkeypatch.setattr(dm, "_background", lambda fn: fn())
    monkeypatch.setattr(dm, "REACH_EVERY_S", 0)   # each call looks the host up again
    up = [False]
    monkeypatch.setattr(dm, "_resolves", lambda host: up[0])
    d = dm.Daemon(p.base)
    core = d.cfg.get("core_provider") or "claude"
    monkeypatch.setattr(type(dm.get_provider(core)), "reach_host", lambda self, env=None: "api.example.com")
    started = []

    def start_run(role, prompt, *a, **k):
        started.append(role)
        return p.db.x("INSERT INTO runs(role,started,status) VALUES('coordinator',?,'ok')", (time.time(),))
    d.hold_offline(core, "Can't reach the API server (EAI_AGAIN)")
    p.db.x("INSERT INTO messages(ts,direction,chat,text,handled) VALUES(?,?,?,?,0)", (time.time() - 600, "in", "web", "hi"))
    wake = dm.Daemon(p.base)
    for daemon in (d, wake):
        monkeypatch.setattr(daemon, "start_run", start_run)
        for _ in range(3):
            daemon.maybe_coordinate()
    assert started == [] and p.db.kv(dm.NET_HOLDS_KEY)[core]["host"] == "api.example.com"
    up[0] = True
    d.maybe_coordinate()
    assert started == ["coordinator"] and p.db.kv(dm.NET_HOLDS_KEY) is None


def test_a_net_hold_whose_lookup_never_passes_still_lets_one_coordinator_turn_try_every_net_hold_max_s(
        env, monkeypatch):
    """Review #8135: the CLI reaches the API through a proxy only it knows, so the API host never resolves
    here; a host sleep held the core provider and no worker task runs on it. A user message must still be
    answered: one coordinator turn starts once the hold is NET_HOLD_MAX_S old, none before, and the next
    only NET_HOLD_MAX_S after that try, through tick too and after a restart (the hold is kept in kv)."""
    from ttp import daemon as dm
    p = make(env)
    monkeypatch.setattr(dm, "_proxied", lambda: False)
    monkeypatch.setattr(dm, "_background", lambda fn: fn())
    monkeypatch.setattr(dm, "REACH_EVERY_S", 0)
    monkeypatch.setattr(dm, "_resolves", lambda host: False)
    clock = [10_000.0]
    monkeypatch.setattr(dm.time, "monotonic", lambda: clock[0])
    d = dm.Daemon(p.base)
    core = d.cfg.get("core_provider") or "claude"
    monkeypatch.setattr(type(dm.get_provider(core)), "reach_host", lambda self, env=None: "api.example.com")
    started = []

    def start_run(role, prompt, *a, **k):
        started.append(role)
        p.db.x("UPDATE messages SET handled=1")
        return p.db.x("INSERT INTO runs(role,started,status) VALUES('coordinator',?,'ok')", (time.time(),))

    def ask(text):
        p.db.x("INSERT INTO messages(ts,direction,chat,text,handled) VALUES(?,?,?,?,0)",
               (time.time() - 600, "in", "web", text))
    d.hold_offline(core, "the host slept")
    ask("hi")
    monkeypatch.setattr(d, "start_run", start_run)
    for _ in range(3):
        d.maybe_coordinate()
    clock[0] += dm.NET_HOLD_MAX_S - 1
    d.maybe_coordinate()
    assert started == []
    clock[0] += 1
    d.maybe_coordinate()
    d.maybe_coordinate()
    assert started == ["coordinator"] and p.db.kv(dm.NET_HOLDS_KEY)[core]["host"] == "api.example.com"
    ask("still there?")
    clock[0] += dm.NET_HOLD_MAX_S - 1
    d.maybe_coordinate()
    assert started == ["coordinator"]
    # A restart (or the overseer's wake) keeps a young saved hold but drops one NET_HOLD_MAX_S old,
    # so it checks the network afresh: one turn starts.
    saved = p.db.kv(dm.NET_HOLDS_KEY)   # the fake monotonic clock moved; wall time did not: age it as it would
    p.db.set_kv(dm.NET_HOLDS_KEY, {core: {**saved[core], "at": time.time() - 60}})
    assert core in dm.Daemon(p.base)._net_holds
    p.db.set_kv(dm.NET_HOLDS_KEY, {core: {**saved[core], "at": time.time() - 2 * dm.NET_HOLD_MAX_S}})
    wake = dm.Daemon(p.base)
    monkeypatch.setattr(wake, "start_run", start_run)
    assert not wake.net_held(core)
    wake.maybe_coordinate()
    assert started == ["coordinator"] * 2


def _logged_out_for(p, prov, s):
    from ttp import alerts
    p.db.set_kv(alerts.BREAKER + prov, {**p.db.kv(alerts.BREAKER + prov), "opened": time.time() - s})


def test_a_logout_counts_only_the_work_that_waits_on_it(env):
    """Codex logged out on a fake-core project: only tasks queued or waiting on codex count, and only
    those no other provider may run (a required pin) are stuck on the user's login."""
    p, d, now = _failover_setup(env, util=10.0)
    p.db.add_task("routed", "x", kind="work", tier="standard")   # unpinned: runs on the core provider
    moved = _codex_task(p)
    running = _codex_task(p, "running")
    p.db.update_task(running, status="running")
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status) VALUES(?,?,?,?,?,?)",
           (now, "watch", "obs", "high", "a box is down", "queued"))
    d.open_breaker("codex", "401")
    d.update_gates()
    w = d.logout_waits("codex")
    assert (w["queued"], w["stuck"], w["events"], w["to"], w["need"]) == (1, 0, 0, ["fake"], False), w
    req = _codex_task(p, "required", labels=["pin:required"])
    w = d.logout_waits("codex")
    assert (w["queued"], w["stuck"], w["need"]) == (2, 1, True), w
    assert moved and req


def test_a_logout_moves_work_after_provider_logout_failover_s_but_never_a_required_pin(env):
    p, d, now = _failover_setup(env, util=10.0)
    tid = _codex_task(p)
    req = _codex_task(p, "required", labels=["pin:required"])
    d.open_breaker("codex", "401")
    d.update_gates()
    d.failover_pinned()
    assert p.db.task(tid)["provider"] == "codex", "moved before the logout lasted 15 minutes"
    _logged_out_for(p, "codex", 901)
    d._failover_checked = 0
    d.failover_pinned()
    t, r = p.db.task(tid), p.db.task(req)
    assert (t["provider"], t["model"]) == ("fake", None) and "[provider failover" in t["spec"], t
    assert "logged out" in t["spec"]
    assert p.db.q("SELECT id FROM events WHERE kind='provider_failover' AND task=?", (tid,))
    assert (r["provider"], r["status"]) == ("codex", "queued"), "a pin the user's words require waits"
    # The threshold is a setting; a negative one is refused.
    from ttp import cli
    with pytest.raises(SystemExit):
        cli.main(["config", "demo", "coordinator.provider_logout_failover_s", "-1"])


def test_routing_to_a_logged_out_provider_falls_back_and_returns_after_login(env):
    p, d, now = _failover_setup(env, util=10.0)
    task = {"id": None, "title": "t", "spec": ""}
    assert d._route_entry(task, "light", "codex", "m", now)["fallback"] == "none"
    d.open_breaker("codex", "401")
    assert d._route_entry(task, "light", "codex", "m", now)["fallback"] == "auth", "routed to a logged-out provider"
    from ttp import alerts
    d._close_breaker("codex", alerts.breaker(p.db, "codex"), "login check passed")
    assert d._route_entry(task, "light", "codex", "m", time.time())["fallback"] == "none", "routing did not come back"


def test_a_logout_is_a_low_status_line_while_its_work_runs_elsewhere_and_high_when_none_can(env, monkeypatch):
    from ttp import alerts
    p, d, now = _failover_setup(env, util=10.0)
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: True)
    p.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('c1',?,?,?,0)", (now, "t", now))
    _codex_task(p)
    d.open_breaker("codex", "401")
    d.update_gates()
    d.logout_alert("codex", "codex is logged out. Log in once on that machine.")
    m = p.db.q("SELECT severity, text FROM messages WHERE ref='auth:codex'")
    assert [x["severity"] for x in m] == ["low"] and "its work runs on fake" in m[0]["text"], m
    assert "nothing waits on it" in m[0]["text"] and "Log in once" not in m[0]["text"]
    assert alerts._status("auth:codex", "low") and not alerts._status("auth:codex", "high"), "not a status line"
    d._logout_round = 0.0
    d.remind_logouts()
    assert not p.db.q("SELECT id FROM messages WHERE ref='auth:codex' AND severity='high'"), "asked for a login"
    # No provider can run it: the core provider is logged out too.
    d.open_breaker("fake", "401")
    d.logout_alert("codex", "codex is logged out. Log in once on that machine.")
    assert d.logout_waits("codex")["need"]
    assert p.db.q("SELECT id FROM messages WHERE ref='auth:codex' AND severity='high'"), "no alert with nothing left"


def test_alerts_ack_quiets_a_logout_until_its_state_changes(env, monkeypatch):
    from ttp import alerts, cli
    from ttp.daemon import Daemon
    p = make(env)
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: True)
    start = time.time()
    clock = {"t": start}
    monkeypatch.setattr(time, "time", lambda: clock["t"])
    p.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('c1',?,?,?,0)", (start, "t", start))
    d = Daemon(p.base)
    d.open_breaker("fake", "logged out")
    d.alert("auth:fake", "fake is logged out", "high")
    p.db.add_task("queued work", "")
    mid = p.db.one("SELECT id FROM messages WHERE kind='alert' AND ref='auth:fake'")["id"]
    try:
        cli.main(["alerts", "demo", "--ack", str(mid), "--why", "known"])
    except SystemExit as e:
        assert e.code in (0, None), e.code
    ep = alerts.episode(p.db, "auth:fake", clock["t"])
    assert alerts.acked(p.db, ep), "the ack did not hold"
    sent = len(p.db.unread_for_chat("c1", 0))
    for hours in (1.01, 4.01, 12.01):
        clock["t"] = start + hours * 3600
        d._logout_round = 0.0
        d.remind_logouts()
    assert len(p.db.unread_for_chat("c1", 0)) == sent, "an acknowledged logout was reminded"


CHALLENGE_403 = "Failed to authenticate. API Error: 403 Attention Required! | Cloudflare"


def _claude_out(tmp_path, text, typed=True):
    out = tmp_path / "o.jsonl"
    out.write_text("\n".join(json.dumps(x) for x in [
        {"type": "assistant", **({"error": "authentication_failed"} if typed else {}),
         "message": {"content": [{"type": "text", "text": text}]}},
        {"type": "result", "subtype": "success", "is_error": True, "total_cost_usd": 0, "result": text, "usage": {}},
    ]) + "\n")
    return out


def test_a_gateway_challenge_page_is_a_network_fault_on_every_provider_and_a_real_auth_error_is_not(env, tmp_path):
    from ttp.providers import get_provider
    from ttp.providers.base import auth_error, challenged
    # The exact text a CDN challenge produced, typed by the CLI as an auth failure: not a logout.
    u = get_provider("claude").parse(_claude_out(tmp_path, CHALLENGE_403))
    assert u.challenged and not u.auth_failed and not u.limited and not u.request_error
    for text in ("API Error: 403 <!DOCTYPE html><html><head><title>Just a moment...</title>",
                 "Failed to authenticate (403, cf-mitigated: challenge)"):
        assert challenged(text) and not auth_error(text)
        u = get_provider("claude").parse(_claude_out(tmp_path, text, typed=False))
        assert u.challenged and not u.auth_failed, text
    # Real auth failures stay auth: an expired OAuth session, a 401 authentication_error, an invalid key.
    for text in ("Failed to authenticate: OAuth session expired and could not be refreshed",
                 'API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}',
                 "Invalid API key · Please run /login"):
        assert auth_error(text) and not challenged(text), text
        u = get_provider("claude").parse(_claude_out(tmp_path, text))
        assert u.auth_failed and not u.challenged, text
    # Codex and Cursor read their stderr the same way (Provider parity).
    err = tmp_path / "err.log"
    for name in ("codex", "cursor"):
        empty = tmp_path / f"{name}.jsonl"
        empty.write_text("")
        err.write_text(CHALLENGE_403 + "\n")
        u = get_provider(name).parse(empty, err)
        assert u.challenged and not u.auth_failed, name
        err.write_text("Error: Authentication required. Please run 'agent login' first.\n")
        u = get_provider(name).parse(empty, err)
        assert u.auth_failed and not u.challenged, name


def test_the_chat_bridge_maps_an_upstream_challenge_page_to_a_retryable_error_not_auth():
    from ttp.chatbridge import error_for, fault_of
    from ttp.providers.base import AUTH_RE
    page = "<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title></head></html>"
    code, body = error_for(403, page)
    assert code == 529 and body["error"]["type"] == "overloaded_error" and fault_of(403, page) == "error"
    assert error_for(403, "forbidden")[0] == 401 and fault_of(403, "forbidden") == "auth"
    assert not AUTH_RE.search(f"API Error: {code} {json.dumps(body)}")


def test_a_challenged_run_is_lost_to_the_network_with_a_backoff_and_opens_no_breaker(env, monkeypatch):
    from ttp import alerts
    p, run, task, _, _ = _cli_run(env, monkeypatch, "cursor", "", stderr=CHALLENGE_403 + "\n", rc=1)
    from ttp.daemon import NET_HOLD_MAX_S, REFUSED_BACKOFF_S, Daemon
    assert run["status"] == "lost" and json.loads(run["note"])["refused_net"], run["status"]
    assert alerts.breaker(p.db, "cursor") is None, "a challenge page opened the auth breaker"
    assert not p.db.q("SELECT key FROM alerts WHERE key LIKE 'auth:%'"), "the user was told it is logged out"
    assert p.db.task(task["id"])["attempts"] == 0
    # The backoff: doubling per refusal in a row, capped, ended by its time or a run that gets through.
    d = Daemon(p.base)
    assert d.hold_refused("fake", "x") == REFUSED_BACKOFF_S and d.hold_refused("fake", "x") == 2 * REFUSED_BACKOFF_S
    assert d.net_held("fake") and "fake" not in (p.db.kv("net_holds") or {}), "a backoff is never kept on disk"
    for _ in range(9):
        d.hold_refused("fake", "x")
    # The cap, compared exactly: until - since in floats is off by an ulp once the monotonic clock is large.
    assert d.hold_refused("fake", "x") == NET_HOLD_MAX_S == 900
    assert d._net_holds["fake"]["until"] == d._net_holds["fake"]["since"] + NET_HOLD_MAX_S
    d._net_holds["fake"]["until"] = 0
    assert not d.net_held("fake") and "fake" not in d._net_holds



def test_a_challenge_page_whose_cli_says_logged_out_is_a_logout(env, monkeypatch):
    from ttp import alerts
    from ttp.providers import get_provider
    monkeypatch.setattr(type(get_provider("cursor")), "login_check", lambda self: False)
    p, run, _, _, _ = _cli_run(env, monkeypatch, "cursor", "", stderr=CHALLENGE_403 + "\n", rc=1)
    assert run["status"] == "auth" and alerts.breaker(p.db, "cursor"), run["status"]


def test_auth_text_while_the_login_check_passes_opens_no_breaker_until_it_repeats(env, monkeypatch):
    from ttp import alerts
    from ttp.providers import get_provider
    err = "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY.\n"
    monkeypatch.setattr(type(get_provider("cursor")), "login_check", lambda self: True)
    p, run, task, _, _ = _cli_run(env, monkeypatch, "cursor", "", stderr=err, rc=1)
    from ttp.daemon import AUTH_CONFIRM_MAX, Daemon
    assert run["status"] == "lost" and alerts.breaker(p.db, "cursor") is None, run["status"]
    # Repeats in a row: the check is not trusted past AUTH_CONFIRM_MAX, and the breaker opens.
    d = Daemon(p.base)
    assert d._login_says_in("cursor")
    d._refusals["cursor"] = AUTH_CONFIRM_MAX
    assert not d._login_says_in("cursor")
    # A login check that says logged out, or none, leaves the breaker path as it was.
    d._refusals.clear()
    monkeypatch.setattr(type(get_provider("cursor")), "login_check", lambda self: False)
    assert not d._login_says_in("cursor")
    monkeypatch.setattr(type(get_provider("cursor")), "login_check", lambda self: None)
    assert not d._login_says_in("cursor")
    # An open breaker, or one a passed check closed before a refusal came back (distrust), is not overruled.
    monkeypatch.setattr(type(get_provider("cursor")), "login_check", lambda self: True)
    d.open_breaker("cursor", "401")
    assert not d._login_says_in("cursor")


# Page severity (continue_unqueued, task_blocked and machine_change_overdue).
def _sev_task(p, how):
    """A task that is plain, priority 1, has an `urgent:` line, owns an open obligation or waits on an ask."""
    from ttp import anchors, obligations
    spec = "urgent: the release waits on it\ndo it" if how == "urgent_line" else "do it"
    tid = p.db.add_task(f"task {how}", spec, priority=1 if how == "priority1" else 3, status="blocked",
                        labels=[anchors.label("ask", "7")] if how == "ask" else [])   # an anchor lives while blocked
    if how == "owner":
        obligations.add(p, "a promised report", owners=[tid])
    return p.db.task(tid)


def test_pagesev_continue_unqueued_is_normal_unless_the_task_is_urgent(env):
    from ttp import alerts
    p = make(env)
    want = {"plain": "normal", "priority1": "high", "urgent_line": "high", "owner": "high",
            "ask": "normal"}   # a waits:ask hold makes a block high, not a forgotten follow-up
    assert {how: alerts.continue_severity(p.db, _sev_task(p, how)) for how in want} == want
    assert alerts.urgent(p.db, None) is False


def test_pagesev_rides_along_reads_only_the_data_flag_of_a_routine_event():
    from ttp import alerts
    flag = json.dumps({alerts.RIDE_ALONG: True})
    cases = [({"severity": "normal", "data": flag}, True), ({"severity": "low", "data": flag}, True),
             ({"severity": "normal", "data": {alerts.RIDE_ALONG: True}}, True),
             ({"severity": "high", "data": flag}, False), ({"severity": "normal", "data": None}, False),
             ({"severity": "normal", "data": "not json"}, False), ({"severity": "normal", "data": "[1]"}, False),
             ({"severity": "normal", "data": json.dumps({alerts.RIDE_ALONG: "yes"})}, False)]
    assert [alerts.rides_along(e) for e, _ in cases] == [want for _, want in cases]


def _ride(p, ts, kind="continue_unqueued"):
    from ttp import alerts
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?)",
           (ts, "task:1", kind, "normal", f"{kind} happened", json.dumps({alerts.RIDE_ALONG: True}), "queued", 1))


def test_pagesev_a_ride_along_event_starts_no_turn_alone_before_its_hour(env, monkeypatch):
    from ttp import alerts
    from ttp.daemon import Daemon
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.idle_wake_s", 6 * 3600)
    p.set_config("coordinator.starve_wake_s", 6 * 3600)
    d.cfg = p.config()
    p.db.set_kv("last_coordinator_turn", clock[0])
    _ride(p, clock[0])
    assert not _turn_within(d, clock, starts, alerts.RIDE_ALONG_MAX_S - 120, step=60), "it woke a turn by itself"
    # A daemon restart keeps it queued and keeps its clock: the event's own time, not the new daemon's.
    d = Daemon(p.base)
    d.cfg = p.config()
    d.update_gates()
    monkeypatch.setattr(d, "start_run", lambda *a, **k: starts.append(clock[0]))
    assert p.db.one("SELECT status FROM events WHERE kind='continue_unqueued'")["status"] == "queued"
    assert _turn_within(d, clock, starts, 600, step=30), "it waited past RIDE_ALONG_MAX_S"
    assert len(starts) == 1


def test_pagesev_a_ride_along_event_joins_the_turn_another_event_starts(env, monkeypatch):
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=0)
    p.set_config("coordinator.idle_wake_s", 6 * 3600)
    p.set_config("coordinator.starve_wake_s", 6 * 3600)
    d.cfg = p.config()
    p.db.set_kv("last_coordinator_turn", clock[0])
    _ride(p, clock[0])
    assert not _turn_within(d, clock, starts, 600, step=30)
    _event(p, clock, "task_failed", "high")
    assert _turn_within(d, clock, starts, 300), "a high event did not start its turn"
    assert len(starts) == 1


def test_pagesev_a_ride_along_event_does_not_shorten_a_batch_hold(env, monkeypatch):
    """A young routine (batchable) event is held for coordinator.batch_s even while an older
    ride-along event is queued; the mutation `_batch_hold(queued, now)` breaks this: the ride-along's
    old ts would age the batch past batch_s and start a turn early."""
    from ttp import alerts
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=2)
    batch = float(p.config()["coordinator"]["batch_s"])
    p.db.set_kv("last_coordinator_turn", clock[0])
    _ride(p, clock[0])                       # an old ride-along event, queued long before its turn
    clock[0] += alerts.RIDE_ALONG_MAX_S + 600   # past RIDE_ALONG_MAX_S, so it may start a turn itself
    _event(p, clock, "task_notes")            # a young, batchable routine event
    assert not _turn_within(d, clock, starts, batch - 120, step=30), \
        "the turn started before the batchable event's own batch_s window elapsed"
    # Aged past batch_s (the ride-along is due its turn anyway), both go together.
    clock[0] += batch + 120
    d.maybe_coordinate()
    assert len(starts) == 1, "the turn did not take both queued events"


def test_pagesev_raise_blocked_counts_repeats_and_keeps_urgent_blocks_high(env):
    from ttp import alerts
    p = make(env)
    t = _sev_task(p, "plain")
    now = time.time()

    def rows():
        return p.db.q("SELECT id, severity, status, text, data FROM events WHERE kind='task_blocked' AND task=? "
                      "ORDER BY id", (t["id"],))
    assert alerts.raise_blocked(p.db, t, "push refused: 3 checks failed", "#1 x → blocked", now) == "normal"
    # Again within 6 h while the first is queued (numbers in the reason do not make it new): counted on it.
    assert alerts.raise_blocked(p.db, t, "push refused: 5 checks failed", "#1 x → blocked", now + 600) == "counted"
    assert alerts.raise_blocked(p.db, t, "push refused: 7 checks failed", "#1 x → blocked", now + 1200) == "counted"
    (ev,) = rows()
    assert ev["severity"] == "normal" and "blocked again 2x" in ev["text"] and json.loads(ev["data"])["repeats"] == 2
    # Once a turn read it, a repeat is one ride-along event, itself counted on while queued.
    p.db.x("UPDATE events SET status='handled' WHERE id=?", (ev["id"],))
    assert alerts.raise_blocked(p.db, t, "push refused: 1 checks failed", "#1 x → blocked", now + 1800) == "ride"
    assert alerts.raise_blocked(p.db, t, "push refused: 2 checks failed", "#1 x → blocked", now + 2400) == "counted"
    first, ride = rows()
    assert alerts.rides_along(ride) and ride["status"] == "queued" and json.loads(ride["data"])["repeats"] == 2
    # Another reason, or the same one after 6 h, is new.
    assert alerts.raise_blocked(p.db, t, "rebooted mid-job", "#1 x → blocked", now + 2400) == "normal"
    p.db.x("UPDATE events SET status='handled' WHERE kind='task_blocked'")
    assert alerts.raise_blocked(p.db, t, "push refused: 1 checks failed", "#1 x → blocked",
                                 now + 2400 + alerts.REPEAT_WINDOW_S + 1) == "normal"
    # Urgent tasks and blocks on an ask are high every time, never folded.
    for how in ("priority1", "urgent_line", "owner", "ask"):
        u = _sev_task(p, how)
        assert [alerts.raise_blocked(p.db, u, "x", "y", now + i) for i in range(2)] == ["high", "high"], how


def test_pagesev_push_refused_block_uses_raise_blocked(env):
    """pushq's refused branch and the daemon's boot block both go through alerts.raise_blocked."""
    import inspect
    from ttp import daemon, pushq
    assert "alerts.raise_blocked(" in inspect.getsource(pushq._settle_batch)
    assert "alerts.raise_blocked(" in inspect.getsource(daemon.Daemon._block_after_reboot)
    assert '"task_blocked", "high"' not in inspect.getsource(daemon.Daemon._block_after_reboot)


def test_pagesev_change_severity_is_high_only_for_a_live_machine_past_its_end_unconfirmed():
    from ttp import alerts
    now = 1_000_000.0
    past, future = now - 1, now + 3600
    cases = [  # (change, serving, want)
        ({"expires": past}, True, "high"),
        ({"expires": past}, False, "normal"),
        ({"expires": future}, True, "normal"),
        ({"expires": future, "task_ended": True}, True, "high"),
        ({"expires": past, "probe": "test -e /x", "probe_passed": True}, True, "normal"),
        ({"expires": past, "probe": "test -e /x"}, True, "high"),
        ({"expires": past, "probe": "test -e /x", "probe_passed": True, "probe_job_failed": True}, True, "high"),
        ({}, True, "normal"),
    ]
    assert [alerts.change_severity(c, now, s) for c, s, _ in cases] == [w for _, _, w in cases]
    tagged = [({"tags": ["device", "serving"]}, True), ({"tags": "device, live"}, True), ({"tags": "Server"}, True),
              ({"tags": ["device"]}, False), ({"tags": ["preserving"]}, False), ({}, False), (None, False)]
    assert [alerts.serving_machine(e) for e, _ in tagged] == [w for _, w in tagged]
    assert alerts.change_fingerprint("machine-change:3", 12.7) == "machine-change:3@12"


def test_pagesev_overdue_change_pages_carry_severity_and_one_fingerprint_per_episode(env):
    from ttp import machine_ledger as ml
    from ttp import machines as mm
    from ttp import alerts
    from ttp.daemon import Daemon
    alpha = make(env, "alpha")
    mm.add("box-a", tags="device")
    mm.add("box-b", tags="device,serving")
    now = time.time()
    ml.add_change("box-a", "drop-in", "rm it", "alpha", expires="1h", now=now - 7200)
    ml.add_change("box-b", "drop-in", "rm it", "alpha", expires="1h", now=now - 7200)
    pages = sorted(ml.route(now, able=lambda n: (True, ""), claimer="alpha"), key=lambda x: x["alias"])
    assert [(x["alias"], x["severity"]) for x in pages] == [("box-a", "normal"), ("box-b", "high")]
    assert [x["fp"] for x in pages] == [alerts.change_fingerprint(f"machine-change:{i}", now - 7200) for i in (1, 2)]
    d = Daemon(alpha.base)
    for x in pages + pages:   # a resend of the same page, or of a later step's, files nothing new
        assert d._machine_page(x, now)
    assert d._machine_page({**pages[0], "id": pages[0]["id"] + "-step2", "stage": 1}, now)
    rows = alpha.db.q("SELECT fingerprint, severity, status FROM events WHERE kind='machine_change_overdue' ORDER BY id")
    assert [(r["fingerprint"], r["severity"], r["status"]) for r in rows] == \
        [(pages[0]["fp"], "normal", "queued"), (pages[1]["fp"], "high", "queued")]


def test_pagesev_a_relayed_copy_of_a_page_this_project_has_is_filed_handled(env):
    from ttp import upstream
    p = make(env)
    p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
           (time.time(), "daemon", "machine_change_overdue", "machine-change:4@100", "normal", "change 4 overdue", "queued"))
    for fp in ("machine-change:4@100", "machine-change:5@100"):
        assert upstream.send("peer", None, p.name, f"Machine change overdue ({fp})", "high", sender="daemon",
                             extra={"page_fp": fp}) == "sent"
    # A worker's note cannot claim a page fingerprint: send keeps it for daemon pages only.
    assert upstream.send("peer", 1, p.name, "a worker note", "high", extra={"page_fp": "machine-change:4@100"}) == "sent"
    upstream.ingest(p, p.config())
    rows = {r["text"]: r for r in p.db.q("SELECT fingerprint, severity, status, text FROM events WHERE source='upstream'")}
    dup = next(r for t, r in rows.items() if "machine-change:4@100" in t)
    new = next(r for t, r in rows.items() if "machine-change:5@100" in t)
    worker = next(r for t, r in rows.items() if "a worker note" in t)
    assert (dup["severity"], dup["status"], dup["fingerprint"]) == ("low", "handled", None)
    assert new["status"] == "queued" and new["fingerprint"] == "machine-change:5@100" and new["severity"] != "low"
    assert worker["status"] == "queued" and worker["fingerprint"] is None
    # A second relayed copy of the new one is then a duplicate too.
    assert upstream.send("other", None, p.name, "Machine change overdue (machine-change:5@100) again", "high",
                         sender="daemon", extra={"page_fp": "machine-change:5@100"}) == "sent"
    upstream.ingest(p, p.config())
    again = p.db.one("SELECT severity, status FROM events WHERE source='upstream' AND text LIKE '%again%'")
    assert (again["severity"], again["status"]) == ("low", "handled")


def test_pagesev_a_ride_along_must_act_item_does_not_skip_the_batch_hold(env, monkeypatch):
    """A host-held queue wait is a must-act kind that rides along: next to a young routine event it holds
    like any ride-along (batch_s), never as an urgent item; the mutation `urgent = any(e['kind'] in
    mustact.KINDS ...)` starts the turn at once. A high queue wait still starts one at once."""
    from ttp import mustact
    p, d, clock, starts = _batch_setup(env, monkeypatch, busy=2)
    batch = float(p.config()["coordinator"]["batch_s"])
    p.db.set_kv("last_coordinator_turn", clock[0])
    _ride(p, clock[0], kind=mustact.QUEUE_KIND)
    _event(p, clock, "task_notes")
    assert not _turn_within(d, clock, starts, batch - 120, step=30), "the ride-along wait skipped the hold"
    clock[0] += batch + 120
    d.maybe_coordinate()
    assert len(starts) == 1
    p.db.x("UPDATE events SET status='handled'")
    clock[0] += 3600
    p.db.set_kv("last_coordinator_turn", clock[0])
    _event(p, clock, "task_notes")
    _event(p, clock, mustact.QUEUE_KIND, "high")
    assert _turn_within(d, clock, starts, 120, step=5), "a high queue wait did not start its turn"


def test_schedule_fix_task_says_whether_a_twice_failed_schedule_still_runs(env):
    import json
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    for enabled in (1, 0):
        name = f"watch-{enabled}"
        payload = json.dumps({"command": "run-check"})
        p.db.x("INSERT INTO schedules(name, kind, every_s, enabled, payload) VALUES(?,?,?,?,?)",
               (name, "command", 300, enabled, payload))
        d._schedule_broken({"name": name, "kind": "command", "every_s": 300, "enabled": enabled,
                         "payload": payload, "last_status": "error: previous"},
                        "error: timed out after 240 s")
        spec = p.db.task(p.db.one("SELECT id FROM tasks WHERE title=?", (f"Fix schedule {name}: it failed twice in a row",))["id"])["spec"]
        if enabled:
            assert "still running" in spec and "error: timed out after 240 s" in spec, spec
        else:
            assert "switched off" in spec, spec
        assert "does nothing until fixed" not in spec, spec


def _broken_schedule(p, d, name):
    import json
    payload = json.dumps({"command": "run-check"})
    if not p.db.one("SELECT name FROM schedules WHERE name=?", (name,)):
        p.db.x("INSERT INTO schedules(name, kind, every_s, enabled, payload) VALUES(?,?,?,?,?)",
               (name, "command", 300, 1, payload))
    d._schedule_broken({"name": name, "kind": "command", "every_s": 300, "enabled": 1, "payload": payload,
                        "last_status": "error: previous"}, "error: exit 2")
    return [t["id"] for t in p.db.q("SELECT id FROM tasks WHERE title=? ORDER BY id",
                                    (f"Fix schedule {name}: it failed twice in a row",))]


def test_a_new_failure_stint_attaches_to_the_schedules_open_recovery_task(env):
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    [owner] = _broken_schedule(p, d, "probe-a")
    d._schedule_mended("probe-a")                    # an ok run ends the stint; its repair is still open
    assert _broken_schedule(p, d, "probe-a") == [owner]
    spec = p.db.task(owner)["spec"]
    assert "failed twice in a row again" in spec and "no other fix task was queued" in spec, spec
    assert p.db.kv(d.SCHEDULE_FIXES_KEY)["probe-a"]["task"] == owner
    d._schedule_mended("probe-a")
    _broken_schedule(p, d, "probe-a")
    assert p.db.task(owner)["spec"].count("failed twice in a row again") == 1   # the same failure: one note
    assert len(_broken_schedule(p, d, "probe-b")) == 1   # another schedule is its own incident


def test_a_failure_after_the_recovery_task_closed_queues_a_new_one(env):
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    [owner] = _broken_schedule(p, d, "probe-a")
    d._schedule_mended("probe-a")
    p.db.update_task(owner, status="done")
    assert len(_broken_schedule(p, d, "probe-a")) == 2


def test_a_blocked_recovery_task_keeps_the_schedule_but_one_handed_off_for_review_does_not(env):
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    [owner] = _broken_schedule(p, d, "probe-a")
    d._schedule_mended("probe-a")
    p.db.update_task(owner, status="blocked", blocked_reason="waits on ask 7")   # a request is pending
    assert _broken_schedule(p, d, "probe-a") == [owner]
    d._schedule_mended("probe-a")
    p.db.update_task(owner, status="review")   # its work is handed off: a new failure is new work
    [_, fresh] = _broken_schedule(p, d, "probe-a")
    assert f"task #{owner} (review)" in p.db.task(fresh)["spec"]


def test_a_dispatched_schedule_fix_names_blocked_work_and_open_asks_on_that_schedule(env):
    import time
    from ttp import daemon as dm
    p = make(env)
    d = dm.Daemon(p.base)
    held = p.db.add_task("Rework probe-a's retry", "x", kind="harness", status="blocked")
    p.db.update_task(held, blocked_reason="waits on ask 7")
    other = p.db.add_task("Rework probe-ab's retry", "x", kind="harness", status="blocked")
    p.db.x("INSERT INTO messages(ts, direction, kind, text, handled) VALUES(?,?,?,?,0)",
           (time.time(), "out", "ask", "Let the spare host run probe-a."))
    [tid] = _broken_schedule(p, d, "probe-a")
    spec = p.db.task(tid)["spec"]
    assert f"task #{held} (blocked)" in spec and "waits on ask 7" in spec, spec
    assert "Let the spare host run probe-a." in spec and f"task #{other}" not in spec, spec
