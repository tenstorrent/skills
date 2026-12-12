# User-step cases: one standing "needs you" item per task and step only the user can take (userstep.py).
# Run from tests/test_tt_project_runtime.py (see _include_cases there): helpers, fixtures and imports
# come from that file, and pytest collects these tests under it.
from __future__ import annotations

CHECK = "example-cli auth status"   # a model-free check that the step is done


def _notify_run(env, monkeypatch, p, tid, i, *args, result=None):
    """Run `i` of task `tid`: its worker notifies (`args`) and hands off `result` (waiting on the
    user's next message by default); the daemon finishes it."""
    from ttp import cli
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p.db.update_task(tid, status="running")
    run_dir = _note_run(env, monkeypatch, p, task=f"{tid}-{i}")
    monkeypatch.setenv("TTP_TASK", str(tid))
    if args:
        cli.main(["notify", *args])
    (run_dir / "result.json").write_text(json.dumps(result or {
        "status": "waiting", "summary": "waits for the sign-in", "waiting_for": "the user's sign-in",
        "retry_when": "the user's next message", "wait_kind": "user"}))
    Daemon(p.base)._finish_worker({"task": tid, "note": None}, Usage(cost_usd=0.1), "ok", run_dir)
    return run_dir


def _step_posts(p):
    return p.db.q("SELECT id, text, severity FROM messages WHERE direction='out' AND kind='alert' "
                  "AND ref LIKE 'user-step:%' ORDER BY id")


def _open_steps(p):
    return p.db.q("SELECT * FROM alerts WHERE key LIKE 'user-step:%' AND cleared IS NULL")


def test_eight_runs_notifying_one_sign_in_post_once_and_keep_one_open_item(env, monkeypatch):
    from ttp import alerts, userstep
    p = make(env)
    tid = p.db.add_task("connect the tool", "s", kind="work", origin="coordinator")
    for i in range(8):
        _notify_run(env, monkeypatch, p, tid, i, "--step", "sign-in", "--check", CHECK,
                    "--do", "example-cli login", "--expires-in", "30",
                    f"Sign in to the example tool (run {i} still waits)")
    posts, items = _step_posts(p), _open_steps(p)
    assert len(posts) == 1 and len(items) == 1 and items[0]["key"] == f"user-step:{tid}:sign-in"
    assert not p.db.q("SELECT id FROM messages WHERE kind='alert' AND (ref IS NULL OR ref NOT LIKE 'user-step:%')")
    assert posts[0]["severity"] == "normal" and "To do it: example-cli login." in posts[0]["text"]
    assert "Lapses at" in posts[0]["text"] and "run 7 still waits" in posts[0]["text"], "updated in place"
    top = alerts.needs_you(p.db, time.time())
    assert [m["id"] for m in top] == [posts[0]["id"]]
    rec = userstep.for_task(p.db, tid)[0]
    assert rec["notifies"] == 8 and rec["changes"] == 0 and rec["check"] == CHECK
    res = json.loads(p.db.task(tid)["result"])
    assert res["retry_when"] == CHECK and res["retry_when_derived"] == "user-step"
    assert res["retry_when_refused"] == "the user's next message"
    # A run of the task that gives the check itself keeps it; one that notifies without --check keeps
    # the step's check from before.
    _notify_run(env, monkeypatch, p, tid, 8, "--step", "sign-in", "Sign in to the example tool",
                result={"status": "waiting", "summary": "s", "retry_when": CHECK})
    assert json.loads(p.db.task(tid)["result"])["retry_when"] == CHECK
    assert userstep.for_task(p.db, tid)[0]["check"] == CHECK and len(_step_posts(p)) == 1


def test_a_new_link_or_code_updates_the_item_without_a_second_alert(env, monkeypatch):
    from ttp import alerts, userstep
    p = make(env)
    tid = p.db.add_task("connect the tool", "s", kind="work", origin="coordinator")
    _notify_run(env, monkeypatch, p, tid, 0, "--step", "device-code", "--check", CHECK,
                "Open https://example.com/device and enter AAAA-BBBB")
    _notify_run(env, monkeypatch, p, tid, 1, "--step", "device-code", "--check", CHECK,
                "Open https://example.com/device and enter CCCC-DDDD")
    posts = _step_posts(p)
    assert len(posts) == 1 and "CCCC-DDDD" in posts[0]["text"] and "AAAA-BBBB" not in posts[0]["text"]
    assert "CCCC-DDDD" in _open_steps(p)[0]["text"]
    assert userstep.for_task(p.db, tid)[0]["changes"] == 1
    assert [m["text"] for m in alerts.needs_you(p.db, time.time())] == [posts[0]["text"]]
    # Another step of the same task is its own item; another task's same step is too.
    _notify_run(env, monkeypatch, p, tid, 2, "--step", "credential", "--check", CHECK, "Store the API key")
    other = p.db.add_task("another tool", "s", kind="work", origin="coordinator")
    _notify_run(env, monkeypatch, p, other, 0, "--step", "device-code", "--check", CHECK, "Enter EEEE-FFFF")
    assert len(_step_posts(p)) == 3 and len(_open_steps(p)) == 3


def test_a_passing_probe_clears_the_item_and_requeues_the_task(env, monkeypatch):
    from ttp import alerts, userstep
    from ttp.daemon import Daemon
    p = make(env)
    tid = p.db.add_task("connect the tool", "s", kind="work", origin="coordinator")
    _notify_run(env, monkeypatch, p, tid, 0, "--step", "sign-in", "--check", CHECK, "Sign in to the example tool")
    t = p.db.task(tid)
    assert t["status"] == "queued" and t["not_before"] > time.time() + 60, "asleep on its probe"
    d = Daemon(p.base)
    d._probe_rc[tid] = (1, time.time(), CHECK)
    d._hold_waiting(t, json.loads(t["result"]), time.time())
    assert len(_open_steps(p)) == 1, "not done yet: the item stays"
    now = time.time()
    d._probe_rc[tid] = (0, now, CHECK)
    d._hold_waiting(p.db.task(tid), json.loads(p.db.task(tid)["result"]), now)
    t = p.db.task(tid)
    assert t["status"] == "queued" and t["not_before"] <= now and "woke" in json.loads(t["result"])
    assert not _open_steps(p) and not userstep.for_task(p.db, tid)
    assert not alerts.needs_you(p.db, time.time())
    cleared = p.db.q("SELECT text, severity FROM messages WHERE kind='resolved' AND ref=?", (f"user-step:{tid}:sign-in",))
    assert len(cleared) == 1 and cleared[0]["severity"] == "low" and "sign-in step is done" in cleared[0]["text"]
    # The step needed again later is a new item, alerted once.
    _notify_run(env, monkeypatch, p, tid, 1, "--step", "sign-in", "--check", CHECK, "Sign in again")
    assert len(_step_posts(p)) == 2 and len(_open_steps(p)) == 1


def test_a_user_step_with_no_check_tells_the_coordinator_and_drops_the_prose_probe(env, monkeypatch):
    p = make(env)
    tid = p.db.add_task("connect the tool", "s", kind="work", origin="coordinator")
    _notify_run(env, monkeypatch, p, tid, 0, "--step", "credential", "Store the API key")
    res = json.loads(p.db.task(tid)["result"])
    assert "retry_when" not in res and res["retry_when_refused"] == "the user's next message"
    ev = p.db.q("SELECT text FROM events WHERE kind='handoff_probe_refused' AND task=?", (tid,))
    assert len(ev) == 1 and "no model-free check" in ev[0]["text"]
    # A real probe of its own is kept, unprefixed and without an event.
    _notify_run(env, monkeypatch, p, tid, 1, "--step", "credential", "Store the API key",
                result={"status": "waiting", "summary": "s", "retry_when": "test -s keyfile"})
    assert json.loads(p.db.task(tid)["result"])["retry_when"] == "test -s keyfile"
    assert len(p.db.q("SELECT id FROM events WHERE kind='handoff_probe_refused' AND task=?", (tid,))) == 1
    for prose in ("the user's reply", "next message", "when the user answers"):
        from ttp import userstep
        assert userstep.handoff(p.db, p.db.task(tid), {"status": "waiting", "retry_when": prose})[1] == "missing"


def test_a_notify_naming_a_sign_in_is_a_step_only_in_a_waiting_or_blocked_run(env, monkeypatch):
    from ttp import alerts
    p = make(env)
    tid = p.db.add_task("web page", "s", kind="work", origin="coordinator")
    _notify_run(env, monkeypatch, p, tid, 0, "The login page renders in 1.2 s",
                result={"status": "done", "summary": "measured"})
    assert not _step_posts(p) and len(p.db.q("SELECT id FROM messages WHERE kind='alert'")) == 1
    from ttp import userstep
    for text in ("the login node is down", "sign-in is done", "The login page renders"):
        assert userstep.kind_of({"text": text}) is None, text
    assert [userstep.kind_of({"text": t}) for t in ("Run example-cli login", "enter the device code", "store the API key")] \
        == ["sign-in", "device-code", "credential"]
    other = p.db.add_task("connect the tool", "s", kind="work", origin="coordinator")
    for i in range(3):
        _notify_run(env, monkeypatch, p, other, i, "Please sign in to the example tool",
                    result={"status": "blocked", "summary": "s", "question": "sign in"})
    assert len(_step_posts(p)) == 1 and _open_steps(p)[0]["key"] == f"user-step:{other}:sign-in"
    # A task that ends retires its items on the next sweep, told quietly.
    p.db.update_task(other, status="cancelled")
    closed = alerts.sweep(p.db)
    assert [c["key"] for c in closed] == [f"user-step:{other}:sign-in"] and not _open_steps(p)
    # Its record goes once another step opens; the step of a new task is a new item.
    third = p.db.add_task("third tool", "s", kind="work", origin="coordinator")
    _notify_run(env, monkeypatch, p, third, 0, "--step", "sign-in", "--check", CHECK, "Sign in")
    assert not userstep.for_task(p.db, other) and len(userstep.for_task(p.db, third)) == 1


def test_notify_step_flags_are_checked(env, monkeypatch, capsys):
    from ttp import cli, daemon
    p = make(env)
    tid = p.db.add_task("t", "s", kind="work", origin="coordinator")
    run_dir = _note_run(env, monkeypatch, p, task=str(tid))

    def notify(*args):
        try:
            cli.main(["notify", *args])
        except SystemExit as e:
            return int(e.code or 0)
        return 0
    assert notify("--check", CHECK, "x") == 2, "--check without --step"
    assert notify("--step", "sign-in", "--severity", "high", "x") == 2
    assert notify("--step", "nope", "x") == 2
    assert notify("--step", "sign-in", "x") == 0 and "give one: --check" in capsys.readouterr().out
    line = json.loads((run_dir / daemon.NOTIFY_FILE).read_text().splitlines()[-1])
    assert line["step"] == "sign-in" and "check" not in line and "deadline" not in line


SIGN_IN_WHY = "the user's own sign-in to the example tool (`example-cli login`) shows as logged in"


def _add_deferred(p, title="measure the example tool", why=SIGN_IN_WHY, when=CHECK):
    from ttp import cli
    cli.main(["task", "demo", "add", title, "--start-when", when, "--why", why])
    return p.db.one("SELECT id FROM tasks WHERE title=?", (title,))["id"]


def test_a_task_deferred_on_a_user_sign_in_is_one_standing_item_across_set_when(env, monkeypatch):
    from ttp import alerts, cli, userstep
    from ttp.daemon import Daemon
    p = make(env)
    tid = _add_deferred(p)
    posts, items = _step_posts(p), _open_steps(p)
    assert len(posts) == 1 and [i["key"] for i in items] == [f"user-step:{tid}:sign-in"]
    assert f"#{tid} waits on a sign-in only you can do" in posts[0]["text"] and "example-cli login" in posts[0]["text"]
    assert "starts by itself" in posts[0]["text"]
    assert [m["id"] for m in alerts.needs_you(p.db, time.time())] == [posts[0]["id"]]
    rec = userstep.for_task(p.db, tid)[0]
    assert rec["source"] == "deferral" and rec["check"] == CHECK
    # A second set-when, and a coordinator update to a new probe for the same sign-in that the
    # daemon's sweep finds, update it in place.
    cli.main(["task", "demo", "set-when", str(tid), CHECK])
    assert len(_step_posts(p)) == 1 and len(_open_steps(p)) == 1
    from ttp.coordinator import deferral_update
    upd = deferral_update(p.db, p.db.task(tid), {"start_when": "example-cli whoami", "why": SIGN_IN_WHY}, p)[0]
    p.db.update_task(tid, **upd)
    monkeypatch.setattr(Daemon, "_start_probe_due", lambda *a, **k: False)   # no probe runs
    Daemon(p.base).probe_deferred(time.time())
    assert len(_step_posts(p)) == 1 and len(_open_steps(p)) == 1
    assert userstep.for_task(p.db, tid)[0]["check"] == "example-cli whoami"
    # A deferral naming no user step, or a sign-in fix that is no user's step, opens nothing.
    _add_deferred(p, "after the fix", why="the sign-in fix ships", when="test -f fixed")
    _add_deferred(p, "plain", why="the build cache is warm", when="test -d /nonexistent")
    assert len(_step_posts(p)) == 1


def test_a_deferred_user_step_item_clears_when_its_probe_passes_or_the_task_is_cancelled(env, monkeypatch):
    from ttp import alerts, cli, userstep
    from ttp.daemon import Daemon
    p = make(env)
    a = _add_deferred(p, "first")
    b = _add_deferred(p, "second", why="the user pastes the API key into the vault", when="test -s keyfile")
    assert len(_open_steps(p)) == 2 and len(alerts.needs_you(p.db, time.time())) == 2
    d = Daemon(p.base)
    d._start_verdict(p.db.task(a), 0, time.time())   # its start_when passed
    assert [i["key"] for i in _open_steps(p)] == [f"user-step:{b}:credential"]
    assert not userstep.for_task(p.db, a)
    done = p.db.q("SELECT text FROM messages WHERE kind='resolved' AND ref=?", (f"user-step:{a}:sign-in",))
    assert len(done) == 1 and "sign-in step is done" in done[0]["text"]
    cli.main(["task", "demo", "cancel", str(b)])
    assert not alerts.needs_you(p.db, time.time()), "a cancelled task's item leaves the top section at once"
    alerts.sweep(p.db)
    userstep.sync_deferrals(p.db)
    assert not _open_steps(p) and not userstep.for_task(p.db, b)
    # The task started without its probe (its deferral cleared): the item goes too.
    c = _add_deferred(p, "third")
    cli.main(["task", "demo", "set-when", str(c), ""])
    assert not alerts.needs_you(p.db, time.time()) and not userstep.for_task(p.db, c)


def test_a_deferred_user_step_with_a_long_start_when_writes_nothing_on_later_ticks_and_says_done(env):
    # A start_when past 500 characters (up to START_WHEN_CHARS) is kept whole as the item's check:
    # a later sync matches it and writes nothing, and a passing probe posts that the step is done.
    from ttp import alerts, coordinator, userstep
    from ttp.daemon import Daemon
    p = make(env)
    when = CHECK + " && test -n " + "x" * (600 - len(CHECK) - 12)
    assert len(when) == 600 < coordinator.START_WHEN_CHARS
    tid = _add_deferred(p, when=when)
    assert userstep.for_task(p.db, tid)[0]["check"] == when and len(_open_steps(p)) == 1

    def snap():
        return (p.db.kv_dict(userstep.STEPS)[0], p.db.q("SELECT * FROM alerts"), p.db.q("SELECT * FROM messages"))
    before = snap()
    assert userstep.sync_deferrals(p.db, now=time.time() + 60) == [] and snap() == before
    Daemon(p.base)._start_verdict(p.db.task(tid), 0, time.time())
    assert not _open_steps(p) and not userstep.for_task(p.db, tid)
    done = p.db.q("SELECT text FROM messages WHERE kind='resolved' AND ref=?", (f"user-step:{tid}:sign-in",))
    assert len(done) == 1 and "sign-in step is done" in done[0]["text"]
    assert not alerts.needs_you(p.db, time.time())


def test_a_deferral_or_wait_on_the_users_next_message_is_refused_with_a_hint(env, capsys):
    from ttp import cli, coordinator, userstep
    p = make(env)
    for args in (["--start-when", "waiting for the user's next message"],
                 ["--start-when", CHECK, "--why", "waiting for the user's next message"]):
        with pytest.raises(SystemExit):
            cli.main(["task", "demo", "add", "nope", *args])
        assert "no probe can see" in capsys.readouterr().err
    assert not p.db.q("SELECT id FROM tasks")
    tid = _add_deferred(p)
    with pytest.raises(SystemExit):
        cli.main(["task", "demo", "set-when", str(tid), "the user's reply"])
    assert "model-free check" in capsys.readouterr().err
    for probe in ("next message", "when the user answers", "their response"):
        with pytest.raises(ValueError):
            coordinator.check_probe(probe, "retry_when")
    # A why naming the user's sign-in (or an ask's answer a real probe checks) stays allowed.
    userstep.check_wait_text("after the user signs in", "why")
    userstep.check_wait_text("the user's answer to ask #12", "why")


def test_a_stale_urgent_line_shows_its_age_not_that_the_user_is_present_now(env):
    from ttp import urgent
    p = make(env)
    now = time.time()
    tid = p.db.add_task("sign in now", "urgent: the user is present now, one try only", kind="work",
                        origin="coordinator")
    t = p.db.task(tid)
    assert urgent.shown_why(p.db, t, now) == "the user is present now, one try only", "fresh: as written"
    later = t["created"] + 63 * 3600
    shown = urgent.shown_why(p.db, t, later)
    assert "present now" not in shown and "2d 15h ago" in shown and "no user message since" in shown
    p.db.post("in", "hi", chat="c1")
    assert "no user message since" not in urgent.shown_why(p.db, t, later)
    # A line a task_update adds later is dated by its label, not the task's creation.
    labels = urgent.dated([], later - 3600)
    t2 = {**t, "labels": json.dumps(labels)}
    assert urgent.shown_why(p.db, t2, later) == "the user is present now, one try only"
    assert urgent.new_line("plain", "plain\nurgent: now") and not urgent.new_line("urgent: a", "urgent: a\nmore")


def _step_ask(p, text, ref="blocking:access", ago=600, now=None):
    return p.db.x("INSERT INTO messages(ts,direction,kind,text,ref) VALUES(?,?,?,?,?)",
                  ((time.time() if now is None else now) - ago, "out", "ask", text, ref))


def _step_open_asks(p):
    return {r["id"] for r in p.db.q("SELECT id FROM messages WHERE kind='ask' AND handled=0")}


def test_an_access_ask_stays_open_when_only_a_task_it_names_lands_and_closes_once_the_step_is_done(env, monkeypatch):
    """A sign-in ask names the install (X, context) and the measurement waiting on the sign-in (Y). X
    landing leaves it open and in 'Needs you'; Y's sign-in check passing closes it."""
    from ttp import alerts, unblock
    from ttp.daemon import Daemon
    p = make(env)
    x = p.db.add_task("install the example tool", "s", kind="code", origin="coordinator")
    y = _add_deferred(p)
    a = _step_ask(p, f"Please sign in to the example tool: #{x} installed it and #{y} waits on the sign-in.")
    p.db.update_task(x, status="done")
    assert unblock.close_landed(p.db, [x]) == [] and a in _step_open_asks(p)
    assert a in {m["id"] for m in alerts.needs_you(p.db, time.time())}
    Daemon(p.base)._start_verdict(p.db.task(y), 0, time.time())   # its sign-in check passed
    assert a not in _step_open_asks(p) and not _open_steps(p)
    assert (p.db.kv(unblock.RESOLVED_KEY, {}) or {})[str(a)]["step"] == y


def test_a_user_only_ask_naming_only_the_landed_task_stays_open_until_its_continuation_signs_in(env, monkeypatch):
    """The ask names only X; Y continues X and waits on the sign-in (its standing item). X landing closes
    none of the user-only asks: access, funds, and one whose text names a credential. Y's check passing
    closes each."""
    from ttp import alerts, unblock
    from ttp.daemon import Daemon
    p = make(env)
    x = p.db.add_task("install the example tool", "s", kind="code", origin="coordinator")
    y = _add_deferred(p)
    p.db.update_task(y, labels=[*json.loads(p.db.task(y)["labels"] or "[]"), f"continues:{x}"])
    a = _step_ask(p, f"Sign in to the example tool so the measurement after #{x} can run?")
    funds = _step_ask(p, f"Raise the budget for #{x}?", ref="blocking:funds")
    cred = _step_ask(p, f"Paste the API key for #{x}?", ref="blocking:review")
    p.db.update_task(x, status="done")
    assert unblock.close_landed(p.db, [x]) == []
    assert {a, funds, cred} <= _step_open_asks(p)
    top = {m["id"] for m in alerts.needs_you(p.db, time.time())}
    assert a in top and len(_open_steps(p)) == 1, "the ask and the task's standing item both show"
    Daemon(p.base)._start_verdict(p.db.task(y), 0, time.time())
    assert not {a, funds, cred} & _step_open_asks(p), "Y carries X on: its step done answers each"


def test_a_non_access_ask_still_closes_when_the_task_it_names_lands(env):
    from ttp import unblock
    p = make(env)
    x = p.db.add_task("ship it", "s", kind="code", origin="coordinator")
    a = _step_ask(p, f"May #{x} ship to the branch?", ref="blocking:review")
    p.db.update_task(x, status="done")
    assert unblock.close_landed(p.db, [x]) == [a] and a not in _step_open_asks(p)


def test_the_daily_audit_shows_an_ask_closed_by_a_done_user_step_as_resolved_with_a_fixed_open_time(
        env, monkeypatch):
    """An access ask that close_step_done closed shows 'resolved: #<task>'s user step was done', its open
    time ending at the close, a day later too. A landed ask and an answered one keep their lines."""
    from ttp import audit, unblock
    p = make(env)
    now = time.time()
    # A loaded host: the clock moves on (a second here) before the asks are written. Each is stamped from
    # `now`, the time every expected open time below counts from, never from a later clock read.
    monkeypatch.setattr(time, "time", lambda real=time.time: real() + 1.0)
    y = _add_deferred(p)
    x = p.db.add_task("ship it", "s", kind="code", origin="coordinator")
    step = _step_ask(p, f"Please sign in to the example tool so #{y} can run?", ago=3 * 3600, now=now)
    landed = _step_ask(p, f"May #{x} ship to the branch?", ref="blocking:review", ago=3 * 3600, now=now)
    answered = _step_ask(p, "Which example model should the run use?", ref="blocking:choice", ago=3 * 3600, now=now)
    plain = _step_ask(p, "Grant the token the workflow scope?", ref="blocking:review", ago=3 * 3600, now=now)
    p.db.x("INSERT INTO messages(ts,direction,kind,text) VALUES(?,?,?,?)",
           (now - 3600, "in", "user", f"ask {answered}: the small one"))
    p.db.update_task(y, status="done")
    unblock.record_resolve(p.db, step, [], step=y)
    p.db.update_task(x, status="done")
    assert unblock.close_landed(p.db, [x]) == [landed]
    resolved = p.db.kv(unblock.RESOLVED_KEY, {})
    for aid in (step, landed):   # closed two hours after it was asked
        resolved[str(aid)]["ts"] = now - 3600
    p.db.set_kv(unblock.RESOLVED_KEY, resolved)
    rows = {r["id"]: r for r in unblock.asks(p.db, now - 86400, now)}
    assert rows[step]["step"] == {"task": y, "ts": now - 3600} and rows[step]["landed"] is None
    assert rows[landed]["step"] is None and rows[answered]["step"] is None and rows[plain]["step"] is None
    for later in (now, now + 6 * 3600):   # the open time stops at the close
        a = {r["id"]: r for r in audit.asks(p.db, now - 86400, later)}
        assert round(a[step]["open_s"]) == 7200 and round(a[landed]["open_s"]) == 7200
        assert round(a[plain]["open_s"]) == round(later - now + 3 * 3600)
        out = "\n".join(audit.lines(p.db, now=later, window_s=86400 + 6 * 3600))
        assert f"ask {step} (access): \"Please sign in to the example tool so #{y} can run?\"; " \
               f"resolved: #{y}'s user step was done, after 2.0 h" in out
        assert "no answer yet" not in out.split(f"ask {step} (access)", 1)[1].split("\n", 1)[0]
        assert f"ask {landed} (review): \"May #{x} ship to the branch?\"; " \
               f"resolved: its work landed (#{x}), after 2.0 h with no answer" in out
        assert f"ask {answered} (choice): \"Which example model should the run use?\"; " \
               f"answered after 2.0 h: \"ask {answered}: the small one\"" in out
        assert f"ask {plain} (review): \"Grant the token the workflow scope?\"; no answer yet, open" in out
        assert "asks: 4 sent, 1 answered, 0 handed back, 1 resolved as their work landed, " \
               "1 resolved as their user step was done" in out
    resolved[str(step)]["step"] = "not a task"   # a broken record reads as no step, never a crash
    p.db.set_kv(unblock.RESOLVED_KEY, resolved)
    assert {r["id"]: r for r in unblock.asks(p.db, now - 86400, now)}[step]["step"] is None


NAMED_LOGIN = ("the route through the user's workstation answered: demo-cluster-login, user@demo-cluster-login, "
               "head-login.example and the login node rc 0")


def test_a_login_word_inside_a_host_or_alias_is_not_a_sign_in_step():
    from ttp import userstep
    assert userstep.kind_of({"text": NAMED_LOGIN}) is None
    for text in ("ssh demo-login", "demo_login ok", "login@demo", "login.example is up", "demo-login2 rc 0"):
        assert userstep.kind_of({"text": text}) is None, text
    for text in ("needs the user to log in to the provider", "needs your sign-in", "login required",
                 "waits for a sign in.", "the user's login."):
        assert userstep.kind_of({"text": text}) == "sign-in", text


def test_a_deferral_naming_a_login_alias_and_the_users_workstation_opens_no_item(env):
    from ttp import userstep
    p = make(env)
    why = "needs its own lanes; " + NAMED_LOGIN
    tid = _add_deferred(p, title="measure the login alias", why=why)
    assert userstep.deferral_kind(p.db.one("SELECT * FROM tasks WHERE id=?", (tid,))) is None
    assert _step_posts(p) == [] and _open_steps(p) == []
    tid = _add_deferred(p, title="measure after provider login", why="waits for the user to log in to the provider")
    assert [i["key"] for i in _open_steps(p)] == [f"user-step:{tid}:sign-in"]
    tid = _add_deferred(p, title="measure after your sign-in", why="needs your sign-in")
    assert f"user-step:{tid}:sign-in" in [i["key"] for i in _open_steps(p)]
