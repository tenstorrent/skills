# Urgent messages never go silent (msgurgent.py, ttp say/note --urgent, ttp urgent-reply, the daemon step)
# of tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases
# there): helpers, fixtures and imports come from that file. Add new msgurgent tests here.
from __future__ import annotations


def _urgent_project(env, tag="[authored by AI]"):
    p = make(env)
    p.db.ai_tag = tag
    return p


def _urg_inbound(p, text, chat="c1", ts=None, **kw):
    mid = p.db.post("in", text, chat=chat, provenance="cli-legacy", **kw)
    if ts is not None:
        p.db.x("UPDATE messages SET ts=? WHERE id=?", (ts, mid))
    return mid


def _urg_outs(p, kind=None):
    rows = p.db.q("SELECT * FROM messages WHERE direction='out' ORDER BY id")
    return [r for r in rows if kind is None or r["kind"] == kind]


def test_an_urgent_message_is_acked_within_a_minute_naming_the_owner_and_the_first_finding_time(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    tid = p.db.add_task("stream fix", "s", kind="code", origin="user")
    now = time.time()
    _urg_inbound(p, f"urgent: the live stream is down, see #{tid}", ts=now)
    out = msgurgent.tick(p, p.config(), now=now + 5)
    assert out and out[0].startswith("ack")
    ack = _urg_outs(p, "urgent_ack")
    assert len(ack) == 1 and ack[0]["chat"] == "c1"
    t = ack[0]["text"]
    assert "coordinator" in t and f"#{tid}" in t, t
    due = msgurgent.timefmt.short(now + 300, p, now)
    assert due in t and "UTC" in t, t
    assert t.endswith("[authored by AI]"), t
    assert ack[0]["ts"] - now < 60
    assert msgurgent.tick(p, p.config(), now=now + 10) == [], "the ack is posted once"
    assert len(_urg_outs(p, "urgent_ack")) == 1


def test_a_late_notice_fires_once_reaches_the_senders_chat_and_wakes_the_coordinator(env):
    from ttp import msgurgent, mustact
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: nothing works", ts=now)
    seen = []
    msgurgent.tick(p, p.config(), now=now + 1, steer=lambda t, k: seen.append((t, k)))
    assert not seen and not _urg_outs(p, "urgent_late")
    out = msgurgent.tick(p, p.config(), now=now + 301, steer=lambda t, k: seen.append((t, k)))
    assert f"late {mid}" in out
    late = _urg_outs(p, "urgent_late")
    assert len(late) == 1 and late[0]["chat"] == "c1" and late[0]["severity"] == "high"
    assert "Next check" in late[0]["text"] and late[0]["text"].endswith("[authored by AI]")
    assert len(seen) == 1 and seen[0][1] == f"urgent-late-{mid}" and "first finding" in seen[0][0]
    ev = p.db.q("SELECT * FROM events WHERE kind=?", (msgurgent.EVENT_KIND,))
    assert len(ev) == 1 and ev[0]["severity"] == "high"
    assert mustact.item(ev[0])["chat"] == "c1" and msgurgent.EVENT_KIND in mustact.KINDS
    assert msgurgent.tick(p, p.config(), now=now + 302, steer=lambda t, k: seen.append((t, k))) == []
    assert len(_urg_outs(p, "urgent_late")) == 1 and len(seen) == 1


def test_a_second_miss_notifies_the_user_at_high_once(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: help", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    msgurgent.tick(p, p.config(), now=now + 301)
    assert not _urg_outs(p, "alert")
    out = msgurgent.tick(p, p.config(), now=now + 601)
    assert f"escalated {mid}" in out
    al = _urg_outs(p, "alert")
    assert len(al) == 1 and al[0]["severity"] == "high" and al[0]["chat"] is None
    assert msgurgent.tick(p, p.config(), now=now + 900) == []
    assert len(_urg_outs(p, "alert")) == 1


def test_the_deadlines_survive_a_daemon_restart_and_fire_once(env):
    from ttp import msgurgent
    from ttp.project import Project
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 2)
    assert len(_urg_outs(p, "urgent_ack")) == 1
    p2 = Project(p.base)
    p2.db.ai_tag = "[authored by AI]"
    rec = msgurgent.records(p2.db)[str(mid)]
    assert rec["acked"] and rec["find_due"] == pytest.approx(now + 300)
    assert msgurgent.tick(p2, p2.config(), now=now + 30) == [], "no second ack after a restart"
    assert f"late {mid}" in msgurgent.tick(p2, p2.config(), now=now + 301)
    p3 = Project(p.base)
    assert msgurgent.tick(p3, p3.config(), now=now + 302) == [], "no second late notice after a restart"
    assert len(_urg_outs(p3, "urgent_ack")) == 1 and len(_urg_outs(p3, "urgent_late")) == 1


def test_the_coordinators_first_reply_closes_the_deadline(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    _urg_inbound(p, "urgent: broken", ts=now)
    _urg_inbound(p, "urgent: also broken", chat="c2", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    p.db.post("out", "digest line", chat="c1", kind="digest")
    p.db.post("out", "On it.", chat="c1", kind="reply")
    p.db.post("out", "it is fixed", chat="c2", kind="reply")
    c1 = msgurgent.open_for_chat(p.db, 'c1')[0]['mid']
    assert msgurgent.tick(p, p.config(), now=now + 302) == [f"hold {c1}", f"late {c1}"]
    assert [r["chat"] for r in msgurgent.open_for_chat(p.db, None)] == ["c1"], "only c2 was answered"
    p.db.post("out", "first finding", chat="c1", kind="reply")
    assert msgurgent.tick(p, p.config(), now=now + 900) == []
    assert not msgurgent.pending(p.db) and len(_urg_outs(p, "alert")) == 0


def test_a_non_urgent_message_behaves_as_before(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    for text in ("please add a docs page about caching", "this is not urgent, whenever you can",
                 "the build is failing for a branch nobody uses"):
        _urg_inbound(p, text, ts=now)
    assert msgurgent.tick(p, p.config(), now=now + 1) == []
    assert msgurgent.tick(p, p.config(), now=now + 400) == []
    assert not _urg_outs(p) and not msgurgent.records(p.db)
    assert not p.db.q("SELECT 1 FROM events WHERE kind=?", (msgurgent.EVENT_KIND,))


def test_a_classifier_false_positive_gives_only_an_ack(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    _urg_inbound(p, "the users page of the web app crashed in a test, I think", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    assert len(_urg_outs(p)) == 1 and _urg_outs(p)[0]["kind"] == "urgent_ack"
    p.db.post("out", "looked: a test fixture, nothing live", chat="c1", kind="reply")
    assert msgurgent.tick(p, p.config(), now=now + 600) == []
    assert [r["kind"] for r in _urg_outs(p)] == ["urgent_ack", "reply"] and not msgurgent.pending(p.db)


@pytest.mark.parametrize("text,urgent", [
    ("urgent: look at this", True), ("[URGENT] build", True), ("**urgent** build", True),
    ("the live stream is down for our viewers", True), ("customers report the site is broken", True),
    ("sev0 right now", True), ("ASAP please", True),
    ("not urgent", False), ("no rush on the stream docs", False), ("the stream docs mention down-scaling", False),
    ("a test is broken", False), ("", False)])
def test_the_classifier_is_conservative(env, text, urgent):
    from ttp import msgurgent
    assert msgurgent.classify({}, text)[0] is urgent


def test_the_classifier_is_configurable(env):
    from ttp import msgurgent
    assert msgurgent.classify({"urgent_msg": {"markers": ["code red"]}}, "this is code red")[0]
    assert not msgurgent.classify({}, "this is code red")[0]
    assert not msgurgent.classify({"urgent_msg": {"enabled": False}}, "urgent: the live stream is down")[0]
    assert msgurgent.classify({}, "", "urgent: relayed")[0], "the sender's mark may sit in the context"
    from ttp.project import DEFAULT_CONFIG as DEFAULTS
    assert DEFAULTS["urgent_msg"]["enabled"] and DEFAULTS["urgent_msg"]["ack_s"] == 60
    assert DEFAULTS["urgent_msg"]["first_s"] == 300


def test_a_backlog_older_than_the_stale_window_is_not_acked(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    _urg_inbound(p, "urgent: old news", ts=now - 3600)
    assert msgurgent.tick(p, p.config(), now=now) == [] and not _urg_outs(p)
    assert not msgurgent.awaiting_turn(p.db, p.config())
    assert not msgurgent.next_turn_due(p.db, p.config())


def test_ttp_say_urgent_marks_the_message(env, monkeypatch, capsys):
    from ttp import cli, msgurgent
    p = _urgent_project(env)
    monkeypatch.chdir(p.root)
    cli.main(["say", "--urgent", "the thing is on fire"])
    row = p.db.one("SELECT * FROM messages WHERE direction='in' ORDER BY id DESC LIMIT 1")
    assert row["text"].lower().startswith("urgent:") and msgurgent.classify({}, row["text"])[0]


def test_urgent_reply_is_the_coordinators_and_needs_an_open_urgent_message(env, monkeypatch, capsys):
    from ttp import cli, coordtools, msgurgent, timefmt
    p = _urgent_project(env)
    monkeypatch.chdir(p.root)
    monkeypatch.setenv(coordtools.ROLE_ENV, "worker")
    with pytest.raises(SystemExit):
        cli.main(["urgent-reply", "c1", "finding"])
    monkeypatch.setenv(coordtools.ROLE_ENV, "coordinator")
    with pytest.raises(SystemExit):
        cli.main(["urgent-reply", "c1", "finding"])   # nothing urgent is open
    now = time.time()
    _urg_inbound(p, "urgent: down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    p.set_config("home_timezone", "America/Los_Angeles")
    ahead = timefmt.short(time.time() + 600, timefmt.home(p), now=time.time())   # 'HH:MM PST', ten minutes ahead
    cli.main(["urgent-reply", "c1", f"{ahead}: the encoder died; restarting it now, next check 14:40 PST."])
    out = _urg_outs(p)[-1]
    assert out["kind"] == "reply" and not out["text"].startswith(ahead) and "next check 14:40 PST" in out["text"]
    assert "leading stamp" in capsys.readouterr().err
    assert msgurgent.tick(p, p.config(), now=now + 400) == [] and not msgurgent.pending(p.db)


def test_the_must_act_block_names_the_late_urgent_message(env):
    from ttp import msgurgent, mustact
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    msgurgent.tick(p, p.config(), now=now + 301)
    ids = [r["id"] for r in p.db.q("SELECT id FROM events WHERE kind=?", (msgurgent.EVENT_KIND,))]
    text = mustact.block(p.db, ids)
    assert f"urgent#{mid}" in text and "urgent-reply" in text, text


def test_the_daemon_step_acks_and_reaches_a_running_coordinator_turn(env):
    from ttp import daemon as dm
    p = _urgent_project(env)
    run = env["tmp"] / "coord-run"
    run.mkdir()
    p.db.x("INSERT INTO runs(task,role,provider,status,started,dir) VALUES(NULL,'coordinator','claude','running',?,?)",
           (time.time(), str(run)))
    d = dm.Daemon(p.base)
    d.p.db.ai_tag = "[authored by AI]"
    now = time.time()
    _urg_inbound(d.p, "urgent: the live stream is down", ts=now - 400)
    p.db.set_kv("urgent_msg_cursor", 0)
    d.cfg = {**d.cfg, "urgent_msg": {"stale_s": 10_000}}
    d.watch_urgent_messages()
    assert len(_urg_outs(d.p, "urgent_ack")) == 1
    assert len(_urg_outs(d.p, "urgent_late")) == 1, "past its first-finding deadline on arrival of the scan"
    assert "first finding" in (run / "steer.md").read_text()


def _urg_turn(p, tmp, provider="claude", started=None, messages=(), hooked=False):
    """A running coordinator turn row with its own run dir (the marker file when `hooked`)."""
    run = tmp / f"coord-run-{provider}-{len(list(tmp.glob('coord-run-*')))}"
    run.mkdir()
    if hooked:
        (run / "steer.hooked").write_text("1")
    p.db.x("INSERT INTO runs(task,role,provider,status,started,dir,note) VALUES(NULL,'coordinator',?,'running',?,?,?)",
           (provider, started if started is not None else time.time(), str(run), json.dumps({"messages": list(messages)})))
    return run


def _urg_rec(p, mid, now, **kw):
    from ttp import msgurgent
    rec = msgurgent.records(p.db)[str(mid)]
    rec.update(kw)
    return rec


def test_urgent_messages_are_read_first_by_the_coordinator_wake_and_the_digest(env):
    from ttp import msgurgent, coordinator as coord
    p = _urgent_project(env)
    a = _urg_inbound(p, "status: all green")
    b = _urg_inbound(p, "urgent: the live stream is down")
    c = _urg_inbound(p, "ok thanks")
    rows = [r for r in p.db.q("SELECT * FROM messages WHERE direction='in' ORDER BY id") if r["id"] in (a, b, c)]
    ordered, ids = msgurgent.first(p.db, p.config(), rows)
    assert [m["id"] for m in ordered] == [b, a, c] and ids == {b}
    plain, none = msgurgent.first(p.db, p.config(), [r for r in rows if r["id"] != b])
    assert [m["id"] for m in plain] == [a, c] and none == set()
    parts = dict(coord.digest_parts(p, {}, [], [a, b, c])[0])
    text = next(v for v in parts.values() if f"user message #{b}" in v)
    assert text.index(f"user message #{b}") < text.index(f"user message #{a}")
    assert "[URGENT:" in text.split(f"user message #{a}")[0] and "[URGENT:" not in text.split(f"user message #{a}")[1]
    off = {**p.config(), "urgent_msg": {"enabled": False}}
    assert msgurgent.first(p.db, off, rows)[1] == set()


def test_urgent_message_skips_the_debounce_and_the_relay_window_but_a_status_message_does_not(env, monkeypatch):
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    _wg_msg(p, clock, "status: the train is green, 3 changes landed")
    assert not _turn_within(d, clock, starts, 25), "a status message woke a turn inside the relay window"
    _wg_msg(p, clock, "urgent: the live stream is down for a customer")
    assert _turn_within(d, clock, starts, 10), "an urgent message waited on the debounce or relay window"
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    _wg_msg(p, clock, "urgent: the live stream is down for a customer", provenance="slack")
    assert _turn_within(d, clock, starts, 4, step=1), "an urgent message waited out the 15 s debounce"


def test_reach_a_hooked_running_turn_gets_the_urgent_update_and_is_cut_only_when_it_never_reads(env):
    from ttp import hook, msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    run = _urg_turn(p, env["tmp"], provider="claude", started=now - 600)
    rec = _urg_rec(p, mid, now)
    c = msgurgent.config(p.config())
    assert msgurgent.reach(p, rec, c, now + 2) == "steer"
    body = (run / "steer.md").read_text()
    assert f"URGENT message #{mid}" in body and "ttp urgent-reply" in body and "live stream is down" in body
    rec["reached"] = "steer"
    assert msgurgent.reach(p, rec, c, now + 2 + c["read_s"] - 1) == "steer", "cut before read_s"
    assert not (run / "STOP").exists()
    # The hook reads it (a tool call): the turn keeps the update and is never cut for it.
    text, off = hook.unread_update(run)
    hook.mark_seen(run, off)
    assert msgurgent.reach(p, rec, c, now + 2 + c["read_s"] + 60) == "steer"
    assert not (run / "STOP").exists()
    # Unread past read_s (a long reasoning step with no tool call): the turn is cut and resumes later.
    p.db.x("UPDATE runs SET status='ok'")
    run2 = _urg_turn(p, env["tmp"], provider="claude", started=now - 600)
    rec2 = _urg_rec(p, mid, now, reached=None)
    assert msgurgent.reach(p, rec2, c, now + 10) == "steer"
    rec2["reached"] = "steer"
    assert msgurgent.reach(p, rec2, c, now + 10 + c["read_s"] + 1) == "cut"
    assert (run2 / "STOP").exists() and "preempt" in (run2 / "STOP").read_text()


def test_reach_an_unhooked_provider_turn_is_cut_only_after_read_s_and_a_marker_makes_it_a_steer(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    c = msgurgent.config(p.config())
    young = _urg_turn(p, env["tmp"], provider="cursor", started=now - 5)
    rec = _urg_rec(p, mid, now)
    assert msgurgent.reach(p, rec, c, now) is None, "a young turn that cannot read updates is retried, not cut"
    assert not (young / "STOP").exists() and not (young / "steer.md").exists()
    import os
    (young / "output.jsonl").write_text("{}\n")   # a turn that wrote output within read_s is working: not cut
    os.utime(young / "output.jsonl", (now + c["read_s"], now + c["read_s"]))
    assert msgurgent.reach(p, rec, c, now + c["read_s"] + 1) is None and not (young / "STOP").exists()
    assert msgurgent.reach(p, rec, c, now + 2 * c["read_s"] + 2) == "cut"
    assert "preempt" in (young / "STOP").read_text()
    assert msgurgent.reach(p, rec, c, now + 2 * c["read_s"] + 3) == "next", "already ending: the next turn reads it"
    p.db.x("UPDATE runs SET status='ok'")
    marked = _urg_turn(p, env["tmp"], provider="cursor", started=now - 300, hooked=True)
    assert msgurgent.reach(p, rec, c, now + 5) == "steer" and f"URGENT message #{mid}" in (marked / "steer.md").read_text()


def test_reach_a_chat_mini_swe_agent_turn_has_no_hook_so_it_is_cut_not_steered(env):
    """A chat provider turn whose run.json names a harness (mini-swe-agent) has no update hook even
    though the chat class inherits Claude Code's steer_hook flag: the urgent message is never
    written to its steer.md; the turn is cut once it is old enough, like any unhooked provider's."""
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    c = msgurgent.config(p.config())
    run = _urg_turn(p, env["tmp"], provider="chat", started=now - 5)
    (run / "run.json").write_text(json.dumps({"harness": {"kind": "mini-swe-agent", "version": "2.4.6"}}))
    rec = _urg_rec(p, mid, now)
    assert msgurgent.reach(p, rec, c, now) is None, "a young turn without a hook is retried, not steered"
    assert not (run / "steer.md").exists(), "the chat class's inherited steer_hook must not steer a mini run"
    assert msgurgent.reach(p, rec, c, now + c["read_s"] + 1) == "cut"
    assert "preempt" in (run / "STOP").read_text() and not (run / "steer.md").exists()


def test_reach_with_no_turn_running_or_the_message_in_the_turn_cuts_nothing(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    c = msgurgent.config(p.config())
    rec = _urg_rec(p, mid, now)
    assert msgurgent.reach(p, rec, c, now + 2) == "next"
    run = _urg_turn(p, env["tmp"], provider="cursor", started=now - 600, messages=[mid])
    assert msgurgent.reach(p, rec, c, now + 2) == "in_turn"
    assert not (run / "STOP").exists() and not (run / "steer.md").exists()
    p.db.x("UPDATE runs SET note=NULL")
    p.db.x("UPDATE messages SET handled=1 WHERE id=?", (mid,))
    assert msgurgent.reach(p, rec, c, now + 2) == "in_turn"
    assert not (run / "STOP").exists()


def test_tick_records_where_the_urgent_message_reached_and_logs_it_once(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    run = _urg_turn(p, env["tmp"], provider="claude", started=now - 600)
    out = msgurgent.tick(p, p.config(), now=now + 1)
    assert f"reach {mid} steer" in out
    assert msgurgent.records(p.db)[str(mid)]["reached"] == "steer"
    assert not any(o.startswith("reach") for o in msgurgent.tick(p, p.config(), now=now + 2))
    assert (run / "steer.md").read_text().count(f"URGENT message #{mid}") == 1, "the update is appended once"
    out = msgurgent.tick(p, p.config(), now=now + 1 + msgurgent.config(p.config())["read_s"] + 2)
    assert f"reach {mid} cut" in out and (run / "STOP").exists()
    assert not any(o.startswith("reach") for o in msgurgent.tick(p, p.config(), now=now + 200))


def _urg_hung(p, tmp, now, mid, **kw):
    """A hooked coordinator turn that was steered at `now` and has read nothing since."""
    from ttp import msgurgent
    run = _urg_turn(p, tmp, provider="claude", started=now - 600, hooked=True, **kw)
    rec = _urg_rec(p, mid, now, reached=None)
    assert msgurgent.reach(p, rec, msgurgent.config(p.config()), now) == "steer"
    rec["reached"] = "steer"
    return run, rec


def test_urgent_a_hung_turn_that_never_reads_the_update_is_still_cut_after_read_s(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    assert c["read_s"] == 300 and c["cut_window_s"] == 1800 and "cut_after_s" not in c and "answer_s" not in c
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    run, rec = _urg_hung(p, env["tmp"], now, mid)
    assert msgurgent.reach(p, rec, c, now + 22) == "steer", "a 22 s wait is not a hung turn"
    assert msgurgent.reach(p, rec, c, now + c["read_s"] - 1) == "steer" and not (run / "STOP").exists()
    assert msgurgent.reach(p, rec, c, now + c["read_s"] + 1) == "cut"
    assert "preempt" in (run / "STOP").read_text()


def test_urgent_a_turn_compacting_in_place_is_never_cut(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    run, rec = _urg_hung(p, env["tmp"], now, mid)
    status = lambda v: json.dumps({"type": "system", "subtype": "status", "status": v})
    (run / "output.jsonl").write_text("\n".join([json.dumps({"type": "assistant"}), status("compacting"),
                                                 status("compacting")]) + "\n")
    assert msgurgent.reach(p, rec, c, now + 3 * c["read_s"]) == "steer"
    assert not (run / "STOP").exists(), "cut mid-compaction"
    with open(run / "output.jsonl", "a") as f:   # the compaction ended, the turn went on without a tool call
        f.write(status(None) + "\n" + json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
        f.write(json.dumps({"type": "assistant"}) + "\n")
    assert msgurgent.reach(p, rec, c, now + 3 * c["read_s"]) == "cut"


def test_urgent_a_turn_that_made_a_tool_call_since_the_steer_or_holds_an_urgent_message_is_never_cut(env):
    from ttp import hook, msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    other = _urg_inbound(p, "urgent: the checkout is down too", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    run, rec = _urg_hung(p, env["tmp"], now, mid)
    _, off = hook.unread_update(run)
    hook.mark_seen(run, off)   # a tool call carried the update
    assert msgurgent.reach(p, rec, c, now + 10 * c["read_s"]) == "steer" and not (run / "STOP").exists()
    with open(run / "steer.md", "a") as f:   # a later update the turn has not read yet changes nothing
        f.write("\n(turn later-update)\nlook at the checkout too\n")
    assert msgurgent.reach(p, rec, c, now + 10 * c["read_s"]) == "steer" and not (run / "STOP").exists()
    p.db.x("UPDATE runs SET status='ok'")
    started, rec = _urg_hung(p, env["tmp"], now, mid, messages=[other])   # a turn started for another urgent one
    assert msgurgent.reach(p, rec, c, now + 10 * c["read_s"]) == "steer" and not (started / "STOP").exists()
    recs = msgurgent.records(p.db)
    recs[str(other)]["closed"] = now   # answered meanwhile: the turn still works that message's turn
    p.db.set_kv(msgurgent.KV, recs)
    assert msgurgent.reach(p, rec, c, now + 10 * c["read_s"]) == "steer" and not (started / "STOP").exists()


def test_urgent_at_most_one_cut_per_window(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    first, rec = _urg_hung(p, env["tmp"], now, mid)
    assert msgurgent.reach(p, rec, c, now + c["read_s"] + 1) == "cut"
    p.db.x("UPDATE runs SET status='ok'")
    second, rec = _urg_hung(p, env["tmp"], now + 400, mid)
    assert msgurgent.reach(p, rec, c, now + 400 + c["read_s"] + 1) == "steer", "a second cut inside the window"
    assert not (second / "STOP").exists()
    assert msgurgent.reach(p, rec, c, now + c["read_s"] + 1 + c["cut_window_s"] + 1) == "cut"


def test_urgent_a_burst_of_messages_13_min_apart_with_10_min_turns_is_all_answered_with_at_most_one_cut(env):
    """A turn starts 5 min after its message and works 10 min with a tool call every 30 s (which also reads a
    steered update), so the second and fourth messages arrive while a turn works: that turn answers them."""
    from ttp import hook, msgurgent
    p = _urgent_project(env)
    t0, step, turn_s = time.time() - 20000, 10, 600
    arrivals = [t0 + i * 780 for i in range(4)]
    mids, run, cuts = [], None, 0
    for t in (t0 + k * step for k in range(int(5 * 780 / step))):
        if arrivals and t >= arrivals[0]:
            arrivals.pop(0)
            mids.append(_urg_inbound(p, "urgent: the live stream is down", ts=t))
        msgurgent.tick(p, p.config(), now=t, steer=lambda x, k: msgurgent.deliver_running(p, x, k))
        if run and (run[0] / "STOP").exists():
            cuts += 1
            p.db.x("UPDATE runs SET status='ok' WHERE dir=?", (str(run[0]),))
            run = None
        elif run and t >= run[1] + turn_s:   # the turn ends having answered every message it was told of
            p.db.x("UPDATE runs SET status='ok' WHERE dir=?", (str(run[0]),))
            p.db.post("out", "first finding", chat="c1", kind="reply")
            run = None
        elif run and int(t - run[1]) % 30 == 0:   # a tool call
            hook.mark_seen(run[0], hook.unread_update(run[0])[1])
        if run is None and msgurgent.next_turn_due(p.db, p.config()):
            open_ = [m for m in mids if not msgurgent.records(p.db)[str(m)].get("closed")]
            if t < t0 + (mids.index(open_[0])) * 780 + 300:   # a turn starts 5 min after its message
                continue
            p.db.x("UPDATE messages SET handled=1 WHERE id IN (%s)" % ",".join(map(str, open_)))
            run = (_urg_turn(p, env["tmp"], started=t, messages=open_, hooked=True), t)
    recs = msgurgent.records(p.db)
    assert len(mids) == 4 and all(recs[str(m)].get("closed") for m in mids), "an urgent message went unanswered"
    assert cuts <= 1, cuts


def test_urgent_the_escalated_alert_says_what_happened_to_the_turn_not_that_it_was_woken(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    p.set_config("urgent_msg.owner_task", False)   # H's alert path under a running turn
    c = msgurgent.config(p.config())
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    run = _urg_turn(p, env["tmp"], provider="claude", started=now - 600, hooked=True)
    msgurgent.tick(p, p.config(), now=now + 2)
    msgurgent.tick(p, p.config(), now=now + c["read_s"] + 5)
    assert (run / "STOP").exists()
    p.db.x("UPDATE runs SET status='ok'")   # the cut turn ended
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + c["second_s"] + 1)
    text = _urg_outs(p, "alert")[0]["text"]
    assert "woken" not in text and "was cut" in text, text


def test_urgent_the_alert_sees_a_session_turn_that_has_no_run_row(env):
    """A coordinator turn that starts right after the previous run ended can be the session's own compaction or
    cache-refresh turn: it has no run row, so the alert read 'No coordinator turn is running' beside it."""
    from ttp import cacherefresh, msgurgent, timefmt
    p = _urgent_project(env)
    now = time.time()
    rec = {"reached": "next", "late": now}
    p.db.x("INSERT INTO runs(role, started, ended, status) VALUES('coordinator', ?, ?, 'ok')", (now - 500, now - 96))
    assert "No coordinator turn is running" in msgurgent._reached_text(rec, p, now)
    cacherefresh._inflight["a-run-dir"] = now - 92   # the compaction began 4 s after that run ended
    try:
        text = msgurgent._reached_text(rec, p, now)
    finally:
        cacherefresh._inflight.pop("a-run-dir", None)
    assert f"A coordinator turn has been running since {timefmt.short(now - 92, p, now)}" in text, text
    assert "No coordinator turn is running" not in text, text
    assert "No coordinator turn is running" in msgurgent._reached_text(rec, p, now), "the ended turn still counts"
    # The new turn begins before the previous run's end is recorded: its row still reads running, then closes.
    p.db.x("UPDATE runs SET ended=NULL, status='running'")
    cacherefresh._inflight["a-run-dir"] = now - 99
    try:
        assert f"since {timefmt.short(now - 500, p, now)}" in msgurgent._reached_text(rec, p, now)
        p.db.x("UPDATE runs SET ended=?, status='ok'", (now - 96,))
        assert f"since {timefmt.short(now - 99, p, now)}" in msgurgent._reached_text(rec, p, now)
    finally:
        cacherefresh._inflight.pop("a-run-dir", None)


def test_urgent_the_escalated_alert_names_a_session_compaction_turn_that_has_no_run_row(env):
    from ttp import cacherefresh, msgurgent, timefmt
    p = _urgent_project(env)
    p.set_config("urgent_msg.owner_task", False)   # H's alert path under a running turn
    c = msgurgent.config(p.config())
    now = time.time()
    _urg_inbound(p, "urgent: the live stream is down", ts=now)
    cacherefresh._inflight["a-run-dir"] = now + 1   # the compaction that follows a coordinator run
    try:
        msgurgent.tick(p, p.config(), now=now + 2)
        msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
        msgurgent.tick(p, p.config(), now=now + c["first_s"] + c["second_s"] + 1)
    finally:
        cacherefresh._inflight.pop("a-run-dir", None)
    text = _urg_outs(p, "alert")[0]["text"]
    assert f"A coordinator turn has been running since {timefmt.short(now + 1, p, now)}" in text, text
    assert "No coordinator turn is running" not in text, text


def test_urgent_every_caller_treats_a_session_turn_with_no_run_row_as_a_running_turn(env):
    """The shared check, not only the alert text: no next turn is due and a reached record is not reached
    again while a session compaction or refresh runs."""
    from ttp import cacherefresh, msgurgent
    p = _urgent_project(env)
    now = time.time()
    _urg_inbound(p, "urgent: the stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 2)
    assert msgurgent.next_turn_due(p.db, p.config()) and not msgurgent.turn_running(p.db)
    cacherefresh._inflight["a-run-dir"] = now
    try:
        assert msgurgent.turn_running(p.db)
        assert not msgurgent.next_turn_due(p.db, p.config())
    finally:
        cacherefresh._inflight.pop("a-run-dir", None)
    assert msgurgent.next_turn_due(p.db, p.config())


def test_urgent_the_alert_prefers_the_running_runs_start_over_a_session_turn(env):
    from ttp import cacherefresh, msgurgent, timefmt
    p = _urgent_project(env)
    now = time.time()
    p.db.x("INSERT INTO runs(role, started, status) VALUES('coordinator', ?, 'running')", (now - 30,))
    cacherefresh._inflight["a-run-dir"] = now - 900
    try:
        text = msgurgent._reached_text({"reached": "in_turn", "late": now}, p, now)
    finally:
        cacherefresh._inflight.pop("a-run-dir", None)
    assert timefmt.short(now - 30, p, now) in text, text


def test_a_session_compaction_and_a_cache_refresh_each_log_a_coordinator_turn_start(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    import ttp.providers as providers
    p = make(env)
    lines = []
    seen = []
    run_dir, cwd = Path(env["tmp"]) / "a-run-dir", Path(env["tmp"])
    spec = (["agent", "--resume", "s"], {}, run_dir, str(cwd))

    class Prov:
        compact_prompt = ""
        session_append_only = True
        def compact_turn(self, argv, sid):
            return argv, "compact"
        def session_state_files(self, sid, cwd, env):
            return []

    def run(*a, **k):
        seen.append(cacherefresh.in_flight_since())   # tracked while the turn runs
        raise OSError("no agent here")
    monkeypatch.setattr(providers, "get_provider", lambda name: Prov())
    monkeypatch.setattr(compactturn, "_run_compaction", run)
    monkeypatch.setattr(cacherefresh, "replay_spec", lambda *a, **k: spec)
    monkeypatch.setattr(cacherefresh, "last_run", lambda db: spec)
    monkeypatch.setattr(cacherefresh, "_session_base", lambda *a, **k: 0)
    monkeypatch.setattr(cacherefresh, "_argv_for", lambda argv, db: argv)
    monkeypatch.setattr(cacherefresh, "_refresh_env", lambda cfg, e: {})
    monkeypatch.setattr(compactturn, "_record", lambda *a, **k: None)
    monkeypatch.setattr(compactturn.subprocess, "Popen", run)
    assert compactturn.start(p, p.config(), lines.append, run_dir, background=False)
    assert cacherefresh.refresh(p, p.config(), lines.append, background=False)
    starts = [ln for ln in lines if " start role=coordinator" in ln]
    assert len(starts) == 2 and all("role=coordinator" in ln for ln in starts), lines
    assert "kind=compaction" in starts[0] and "kind=cache-refresh" in starts[1], starts
    assert seen and all(t is not None for t in seen), seen
    assert cacherefresh.in_flight_since() is None


def test_urgent_a_cut_or_failed_turn_is_followed_by_the_next_turn_in_the_same_daemon_pass(env, monkeypatch):
    """Seen in a project: after the cut the next turn started about 30 s later, one full daemon pass. Now the
    urgent step starts it itself once no turn runs, and a record whose turn ended unanswered is reached
    again."""
    from ttp import msgurgent
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    _wg_msg(p, clock, "urgent: the live stream is down for a customer")
    mid = p.db.one("SELECT id FROM messages WHERE direction='in' ORDER BY id DESC LIMIT 1")["id"]
    run = _urg_turn(p, env["tmp"], provider="claude", started=clock[0] - 600, messages=(mid,))
    msgurgent.tick(p, d.cfg, now=clock[0])
    assert msgurgent.records(p.db)[str(mid)]["reached"] == "in_turn"
    assert not msgurgent.next_turn_due(p.db, d.cfg), "a turn runs: nothing to start"
    p.db.x("UPDATE runs SET status='failed' WHERE dir=?", (str(run),))   # the turn died with no reply
    assert msgurgent.next_turn_due(p.db, d.cfg)
    d.watch_urgent_messages()
    assert len(starts) == 1, "the next turn waited for the end of the daemon pass"
    assert msgurgent.records(p.db)[str(mid)]["reached"] == "next"


def test_urgent_a_failed_coordinator_turn_holding_an_urgent_is_retried_past_the_failure_backoff(env, monkeypatch):
    """A turn that failed with an urgent queued waited out coordinator_backoff_until (60 s and up). Now it is
    retried at once for URGENT_RETRY_FAILS failures in a row; then the backoff holds (no spend loop)."""
    from ttp import daemon as dm, msgurgent
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    _wg_msg(p, clock, "urgent: the live stream is down for a customer")
    msgurgent.tick(p, d.cfg, now=clock[0])
    p.db.set_kv("coordinator_failures", 1)
    p.db.set_kv("coordinator_backoff_until", clock[0] + 600)
    assert _turn_within(d, clock, starts, 4, step=1), "the failed urgent turn waited out the backoff"
    p2, d2, clock2, starts2, _ = _wg_setup(env, monkeypatch)
    _wg_msg(p2, clock2, "urgent: the live stream is down for a customer")
    msgurgent.tick(p2, d2.cfg, now=clock2[0])
    p2.db.set_kv("coordinator_failures", dm.URGENT_RETRY_FAILS + 1)
    p2.db.set_kv("coordinator_backoff_until", clock2[0] + 600)
    assert not _turn_within(d2, clock2, starts2, 10, step=1), "past URGENT_RETRY_FAILS the backoff holds"


def test_urgent_a_paused_project_starts_no_turn_for_an_urgent_message(env, monkeypatch):
    """The urgent step runs before the tick's paused return and bypasses the failure backoff: a paused
    project with an open urgent message and no turn running must still start no coordinator turn."""
    from ttp import daemon as dm, msgurgent
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    _wg_msg(p, clock, "urgent: the live stream is down for a customer")
    msgurgent.tick(p, d.cfg, now=clock[0])
    p.db.set_kv("paused", True)
    p.db.set_kv("coordinator_failures", 1)
    p.db.set_kv("coordinator_backoff_until", clock[0] + 600)
    assert not msgurgent.next_turn_due(p.db, d.cfg)
    d.watch_urgent_messages()
    d._maybe_coordinate()
    assert not starts, "a paused project started a coordinator turn"
    p.db.set_kv("paused", False)
    assert msgurgent.next_turn_due(p.db, d.cfg)


def _urg_replay(env, turn_at=None, has_it=True, posts_at=None):
    """One urgent message replayed on a 10 s daemon pass to 330 s after receipt: a coordinator turn from
    `turn_at` (holding it in its prompt when `has_it`) that posts its own reply at `posts_at` (None:
    never). Returns (project, run dir, message id, the first chat post after the ack as (s, kind))."""
    from ttp import msgurgent
    p = _urgent_project(env)
    t0 = time.time() - 1000
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=t0)
    run, first = None, None
    for s in range(0, 331, 10):
        if turn_at is not None and s >= turn_at and run is None:
            run = _urg_turn(p, env["tmp"], started=t0 + s, messages=(mid,) if has_it else (), hooked=True)
        if posts_at is not None and s >= posts_at and not _urg_outs(p, "reply"):
            p.db.post("out", "first finding", chat="c1", kind="reply")
        msgurgent.tick(p, p.config(), now=t0 + s, steer=lambda t, k: msgurgent.deliver_running(p, t, k))
        if first is None:
            got = [o for o in _urg_outs(p) if o["kind"] != "urgent_ack"]
            first = (s, got[0]["kind"]) if got else None
    return p, run, mid, first


@pytest.mark.parametrize("miss,turn_at", [
    ("cold turn after a reboot thinks 4.4 min before its first command", 10),
    ("turn reads build logs for 5 min before posting", 0),
    ("turn with no tool calls answers only at its end, 5.5 min in", 0),
])
def test_urgent_replay_of_the_recorded_misses_gets_a_first_post_into_the_chat_by_4_5_min(env, miss, turn_at):
    p, run, mid, first = _urg_replay(env, turn_at=turn_at, posts_at=None)
    assert first and first[0] <= 270 and first[1] == "urgent_late", (miss, first)
    hold = _urg_outs(p, "urgent_late")[0]["text"]
    assert hold.startswith("Holding note, not a finding") and "Next check" in hold, hold
    # The turn holding it was told at 2.5 min to post now: its hook hands that over at its next tool call.
    body = (run / "steer.md").read_text()
    assert f"(turn urgent-nudge-{mid})" in body and "ttp urgent-reply c1" in body, body
    assert body.count("urgent-nudge") == 1, "one nudge per message"


def test_urgent_a_turn_that_posts_early_gets_no_nudge_no_holding_note_and_no_late_wake(env):
    p, run, mid, first = _urg_replay(env, turn_at=0, posts_at=60)
    assert first == (60, "reply")
    assert [o["kind"] for o in _urg_outs(p)] == ["urgent_ack", "reply"]
    assert not (run / "steer.md").exists()
    assert not p.db.q("SELECT 1 FROM events WHERE kind='urgent_msg_late'")


def test_urgent_no_nudge_to_a_turn_without_the_message_and_none_without_a_turn(env):
    p, run, mid, first = _urg_replay(env, turn_at=None)
    assert first and first[0] <= 270
    from ttp import msgurgent
    rec = msgurgent.records(p.db)[str(mid)]
    assert rec["nudged"] is None and rec["held"] is not None
    p.db.post("out", "answered", chat="c1", kind="reply")   # the next message starts a new episode
    p, run, mid, first = _urg_replay(env, turn_at=0, has_it=False)
    rec = msgurgent.records(p.db)[str(mid)]
    assert rec["nudged"] is None and rec["held"] is not None
    assert "urgent-nudge" not in (run / "steer.md").read_text()


def test_urgent_the_wake_prompt_leads_with_the_post_first_command_for_open_urgent_messages(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    other = _urg_inbound(p, "urgent: also down", chat="c2", ts=now)
    calm = _urg_inbound(p, "status: all green", ts=now)
    rows = lambda: p.db.q("SELECT * FROM messages WHERE direction='in' ORDER BY id")
    # Before the daemon's scan made a record (the message came in after this pass's watch step).
    msgs, ids = msgurgent.first(p.db, p.config(), rows())
    text = msgurgent.lead(p, p.config(), msgs, ids)
    assert text.startswith("## Urgent: post first") and "before you read" in text.lower(), text
    assert 'ttp urgent-reply c1 "' in text and 'ttp urgent-reply c2 "' in text and f"#{calm}" not in text, text
    assert msgurgent.timefmt.short(now + 300, p, now) in text, text
    msgurgent.tick(p, p.config(), now=now + 1)
    p.db.post("out", "it is fixed", chat="c2", kind="reply")
    msgurgent.tick(p, p.config(), now=now + 2)
    msgs, ids = msgurgent.first(p.db, p.config(), rows())
    assert ids == {mid} and "c2" not in msgurgent.lead(p, p.config(), msgs, ids)
    assert msgurgent.lead(p, p.config(), msgs, set()) == ""


def test_urgent_a_short_first_finding_window_still_gets_the_holding_note_with_a_future_next_check(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    cfg = {**p.config(), "urgent_msg": {"first_s": 180}}
    now = time.time()
    mid = _urg_inbound(p, "urgent: help", ts=now)
    msgurgent.tick(p, cfg, now=now + 1)
    out = msgurgent.tick(p, cfg, now=now + 181)
    assert out == [f"hold {mid}", f"late {mid}"], out
    held = _urg_outs(p, "urgent_late")
    assert len(held) == 1 and msgurgent.timefmt.short(now + 241, p, now) in held[0]["text"], held[0]["text"]


def test_urgent_follow_ups_in_one_chat_fold_into_one_ack_one_holding_note_and_one_alert(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    a = _urg_inbound(p, "urgent: the stream is down", ts=now)
    b = _urg_inbound(p, "urgent: more findings, same order", ts=now + 20)
    d = _urg_inbound(p, "urgent: and one more", ts=now + 40)
    other = _urg_inbound(p, "urgent: a different chat", chat="c2", ts=now + 45)
    msgurgent.tick(p, p.config(), now=now + 50)
    msgurgent.tick(p, p.config(), now=now + c["hold_s"] + 1)
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + c["second_s"] + 1)
    c1 = [r for r in _urg_outs(p) if r["chat"] == "c1" or r["kind"] == "alert" and "#" + str(a) in r["text"]]
    assert [r["kind"] for r in c1].count("urgent_ack") == 1, [r["text"] for r in c1]
    assert [r["kind"] for r in c1].count("urgent_late") == 1
    alerts = [r for r in _urg_outs(p, "alert") if f"#{a}" in r["text"]]
    assert len(alerts) == 1 and all(f"#{m}" in alerts[0]["text"] for m in (a, b, d)), alerts
    assert f"#{other}" not in alerts[0]["text"]
    assert all(f"#{m}" in _urg_outs(p, "urgent_late")[0]["text"] for m in (a, b, d))
    recs = msgurgent.records(p.db)
    assert recs[str(a)]["covers"] == [b, d] and recs[str(b)]["fold"] == a
    assert len(_urg_outs(p, "urgent_ack")) == 2, "one for the chat's episode, one for the other chat"
    # The episode is answered: its messages close, and a later one starts a new episode with its own ack.
    p.db.post("out", "first finding", chat="c1", kind="reply")
    later = _urg_inbound(p, "urgent: new trouble", ts=now + 700)
    msgurgent.tick(p, p.config(), now=now + 710)
    recs = msgurgent.records(p.db)
    assert all(recs[str(m)]["closed"] for m in (a, b, d)) and not recs[str(later)].get("fold")
    assert len(_urg_outs(p, "urgent_ack")) == 3


def test_urgent_the_alert_states_the_live_turn_state(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    p.set_config("urgent_msg.owner_task", False)   # H's alert path under a running turn
    c = msgurgent.config(p.config())
    now = time.time()
    _urg_inbound(p, "urgent: the stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 2)   # no turn: reached "next"
    _urg_turn(p, env["tmp"], started=now + 100)   # a turn starts afterwards, still running at the alert
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + c["second_s"] + 1)
    text = _urg_outs(p, "alert")[0]["text"]
    assert "A coordinator turn has been running since" in text and "No coordinator turn" not in text, text
    p.db.x("UPDATE runs SET status='ok'")   # the turn ended; a fresh episode with no turn at all
    p.db.post("out", "first finding", chat="c1", kind="reply")
    now2 = time.time()
    _urg_inbound(p, "urgent: down again", ts=now2)
    for at in (2, c["first_s"] + 1, c["first_s"] + c["second_s"] + 1):
        msgurgent.tick(p, p.config(), now=now2 + at)
    text = _urg_outs(p, "alert")[1]["text"]
    assert "No coordinator turn is running" in text and "has been running" not in text, text


def test_urgent_a_message_after_an_old_unanswered_episode_starts_a_new_one(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    a = _urg_inbound(p, "urgent: the stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    later = now + c["fold_s"] + 10
    b = _urg_inbound(p, "urgent: still down", ts=later)
    msgurgent.tick(p, p.config(), now=later + 1)
    assert not msgurgent.records(p.db)[str(b)].get("fold") and msgurgent.records(p.db)[str(a)].get("covers") is None
    assert len(_urg_outs(p, "urgent_ack")) == 2


def _big_charter(n):
    """A charter whose Restrictions section has 2n items that share no words (the pair lint's worst case:
    every item pair is looked at, none is flagged)."""
    items = []
    for i in range(n):
        items.append(f"- Never push to branch zq{i}x of org/repo{i} or open pull requests against service-q{i}y (user msg #{i}).")
        items.append(f"- Machine host{i}z may run checks for project p{i}w, each one at a time (user msg #{i + 1000}).")
    return "# demo\n\n## Restrictions\n" + "\n".join(items) + "\n"


def test_urgent_a_large_charter_does_not_hold_the_urgent_turn_behind_the_pair_lint(env, monkeypatch):
    """The charter pair lint ran several times per coordinator pass and cost minutes on a charter with
    about a thousand Restrictions items, so an urgent message waited for the whole pass. The pass is now
    seconds on 800 items: the urgent step starts the turn at once (fake clock) and within 10 s of real time."""
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    p.charter_path.write_text(_big_charter(400))
    _wg_msg(p, clock, "urgent: the live stream is down for a customer")
    began = time.perf_counter()
    d.watch_urgent_messages()
    assert len(starts) == 1 and starts[0] - clock[0] < 10, "the urgent turn did not start within seconds"
    assert time.perf_counter() - began < 10, "the routine pass over a large charter held the urgent turn"


def _urgent_during(d, p, clock, text, at_s):
    """On another thread, as the daemon's urgent watch: post `text` once the fake clock is `at_s` on, then
    let the watch read it. Returns the thread and the fake time the message came in at."""
    import sqlite3
    import threading
    t0, came = clock[0], []
    conn0 = sqlite3.connect(p.db.path)
    d.urgent_arrived(conn0)   # the watch's first look sets its mark
    conn0.close()

    def run():
        while clock[0] - t0 < at_s:
            time.sleep(0.01)
        conn = sqlite3.connect(p.db.path, timeout=5)
        conn.execute("INSERT INTO messages(ts,direction,chat,text,handled,provenance) VALUES(?,?,?,?,0,?)",
                     (clock[0], "in", "web", text, "cli-peer"))
        conn.commit()
        came.append(clock[0])
        d.urgent_arrived(conn, now=clock[0])
        conn.close()
    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, came


def test_urgent_message_cuts_a_slow_routine_step_and_its_turn_starts_within_seconds(env, monkeypatch):
    """An urgent order waited 5 minutes for a turn: the tick ran one step at a time and a routine pass (a
    pure Python loop in the charter lint, inside a 300 s long pass) held the urgent step behind it. Now
    the urgent watch cuts the running step, which has no safe point to stop at, and the urgent turn starts
    right after it: under 10 s from the message on the fake clock (one fake second per real second)."""
    from ttp import daemon as dmod
    monkeypatch.setattr(dmod, "URGENT_CUT_GRACE_S", 0.5)
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    monkeypatch.setattr(d, "_step_allowance", lambda name: 300.0)   # the long pass of the report
    r0, t0 = time.perf_counter(), clock[0]

    def slow_pass():   # a stand-in for _stem over a large charter: no item, no budget check
        while time.perf_counter() - r0 < 20:
            clock[0] = t0 + (time.perf_counter() - r0)
    d._step_long["maybe_coordinate"] = {"charter lint"}   # it was on its one long pass
    th, came = _urgent_during(d, p, clock, "urgent: the live stream is down for a customer", at_s=0.3)
    d._run_step(slow_pass, "maybe_coordinate")
    th.join(5)
    assert came and len(starts) == 1, "the urgent turn did not start after the cut step"
    assert starts[0] - came[0] < 10, f"the urgent turn started {starts[0] - came[0]:.1f} s after the message"
    assert time.perf_counter() - r0 < 10, "the slow routine step was not cut"
    assert "maybe_coordinate" not in d._step_stuck, "a cut for an urgent message counted as a stuck step"
    assert "maybe_coordinate" not in d._step_long, "a cut long pass is not granted again"
    assert not d._cut_step and not d._urgent_due
    log_text = (p.state / "logs" / "daemon.log").read_text()
    assert "cut for an urgent message" in log_text and "stopped at its budget" not in log_text


def test_urgent_message_cuts_the_running_step_and_is_acked_once(env, monkeypatch):
    """An urgent message cuts the running step first, then posts its one ack at once (the ack may wait for
    the urgent lock, and the cut must not wait with it); the tick's own pass finds it acked."""
    import sqlite3
    from ttp import daemon as dmod
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    cuts = []

    def cut(step, grace_s):
        cuts.append((step, len(p.db.q("SELECT id FROM messages WHERE kind='urgent_ack'"))))
        return True
    monkeypatch.setattr(dmod.stepclock, "cut_step", cut)
    d._step_name, d._step_began = "maybe_coordinate", time.monotonic()
    conn = sqlite3.connect(p.db.path)
    d.urgent_arrived(conn)   # the watch's first look sets its mark
    _wg_msg(p, clock, "urgent: the live stream is down for a customer")
    assert d.urgent_arrived(conn, now=clock[0])
    conn.close()
    assert cuts == [("maybe_coordinate", 0)], "the step was not cut before the ack"
    assert "cutting tick step maybe_coordinate" in (p.state / "logs" / "daemon.log").read_text()
    assert len(p.db.q("SELECT id FROM messages WHERE kind='urgent_ack'")) == 1
    d._step_began = None
    d.watch_urgent_messages()
    assert len(p.db.q("SELECT id FROM messages WHERE kind='urgent_ack'")) == 1, "the tick posted a second ack"
    assert msgurgent_records_acked(p)


def msgurgent_records_acked(p):
    from ttp import msgurgent
    recs = msgurgent.records(p.db)
    return bool(recs) and all(r.get("acked") for r in recs.values())


def test_urgent_message_stops_a_looping_step_before_its_next_item(env, monkeypatch):
    """A step that loops over items stops before the next one once cut (_step_over), keeps its place for
    the next tick, and the urgent turn starts right after; a routine message cuts nothing."""
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    done = []
    th, came = _urgent_during(d, p, clock, "hi, how is it going?", at_s=2)

    def items(n=60):
        for i in range(n):
            if d._step_over(f"item {i}"):
                return
            clock[0] += 1
            time.sleep(0.02)
            done.append(i)
    d._run_step(items, "sweep_reviews")
    th.join(5)
    assert len(done) == 60 and not starts and not d._urgent_due, "a routine message cut the step"
    done.clear()
    th, came = _urgent_during(d, p, clock, "urgent: the live stream is down for a customer", at_s=2)
    d._run_step(items, "sweep_reviews")
    th.join(5)
    assert came and len(done) < 60, "the looping step ran on past the urgent message"
    assert len(starts) == 1 and starts[0] - came[0] < 10


def test_urgent_ack_now_leaves_the_ack_to_the_tick_while_a_tick_pass_holds_the_records(env, monkeypatch):
    """ack_now waits ACK_LOCK_WAIT_S for a tick pass, then gives up with nothing posted; the tick's own pass
    acks once."""
    import threading
    from ttp import msgurgent
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    monkeypatch.setattr(msgurgent, "ACK_LOCK_WAIT_S", 0.2)
    _wg_msg(p, clock, "urgent: the live stream is down for a customer")
    held, free = threading.Event(), threading.Event()

    def hold():
        with msgurgent.LOCK:
            held.set()
            free.wait(10)
    th = threading.Thread(target=hold)
    th.start()
    held.wait(5)
    try:
        assert msgurgent.ack_now(p, d.cfg, p.open_db(), clock[0]) == []
    finally:
        free.set()
        th.join(5)
    assert not p.db.q("SELECT id FROM messages WHERE kind='urgent_ack'")
    d.watch_urgent_messages()
    assert len(p.db.q("SELECT id FROM messages WHERE kind='urgent_ack'")) == 1


def _hold_compaction_thread(monkeypatch):
    """Capture the compaction thread so a test controls where cancellation interleaves."""
    from ttp import compactturn
    held = []

    class HeldThread:
        def __init__(self, target, **_kwargs):
            self.target = target

        def start(self):
            held.append(self)

    monkeypatch.setattr(compactturn.threading, "Thread", HeldThread)
    return held


def _urg_compaction(env, monkeypatch, p, wakes, child="import time; time.sleep(60)",
                    background=True, record=None, run=None, lines=None):
    """A session compaction after an answer under way: its turn is a child process running `child`,
    which defaults to sleeping until killed. Returns the list `compactturn._record` is called with."""
    import sys
    from ttp import cacherefresh, compactturn
    import ttp.providers as providers
    run_dir, cwd = Path(env["tmp"]) / "a-run-dir", Path(env["tmp"])
    spec = (["agent", "--resume", "s"], {}, run_dir, str(cwd))
    recorded = []

    prov = type(providers.get_provider(p.config().get("core_provider") or "claude"))   # get_provider builds a new object per call: patch the class
    monkeypatch.setattr(prov, "compact_prompt", "", raising=False)
    monkeypatch.setattr(prov, "compact_turn",
                        lambda self, argv, sid: ([sys.executable, "-c", child], "compact"), raising=False)
    if run:
        monkeypatch.setattr(compactturn, "_run_compaction", run)
    monkeypatch.setattr(cacherefresh, "replay_spec", lambda *a, **k: spec)
    monkeypatch.setattr(cacherefresh, "_session_base", lambda *a, **k: 0)
    monkeypatch.setattr(cacherefresh, "_refresh_env", lambda cfg, e: dict(os.environ))
    monkeypatch.setattr(compactturn, "_record", record or (lambda *a, **k: recorded.append(a[2])))
    lines = [] if lines is None else lines
    assert compactturn.start(p, p.config(), lines.append, run_dir, background=background, context_tokens=1000,
                             wake=lambda: wakes.append(time.time()))
    assert cacherefresh.in_flight() == background, lines
    return recorded


def test_urgent_a_compaction_finishing_as_it_is_cancelled_records_its_boundary(env, monkeypatch):
    """A cancel after a successful child exits must not discard the boundary it already wrote."""
    from ttp import cacherefresh, compactturn
    p = _urgent_project(env)
    cancelled = []
    real_popen = compactturn.subprocess.Popen

    class FinishRace(real_popen):
        def communicate(self, *args, **kwargs):
            out, err = super().communicate(*args, **kwargs)
            assert self.returncode == 0
            cancelled.append(compactturn.cancel_running())
            return out, err

    monkeypatch.setattr(compactturn.subprocess, "Popen", FinishRace)
    monkeypatch.setattr(compactturn, "CANCEL_WAIT_S", 0)
    wakes = []
    child = ('import json; print(json.dumps({"type": "system", "subtype": "compact_boundary", '
             '"compact_metadata": {"post_tokens": 12}}))')
    recorded = _urg_compaction(env, monkeypatch, p, wakes, child=child)
    deadline = time.monotonic() + 5
    while cacherefresh.in_flight() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(cancelled) == 1
    assert recorded == [True], "the successful boundary was discarded by its concurrent cancellation"
    assert wakes and not cacherefresh.in_flight()


def test_urgent_a_compaction_cancelled_after_a_clean_exit_without_a_boundary_books_its_spend(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    p = _urgent_project(env)
    real_popen = compactturn.subprocess.Popen

    class FinishRace(real_popen):
        def communicate(self, *args, **kwargs):
            out, err = super().communicate(*args, **kwargs)
            compactturn.cancel_running()
            return out, err

    booked = []
    monkeypatch.setattr(compactturn.subprocess, "Popen", FinishRace)
    monkeypatch.setattr(compactturn, "CANCEL_WAIT_S", 0)
    monkeypatch.setattr(compactturn, "_book", lambda *a, **k: booked.append(a[1].returncode))
    recorded = _urg_compaction(env, monkeypatch, p, [], child="pass")
    deadline = time.monotonic() + 5
    while cacherefresh.in_flight() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert booked == [0] and recorded == []


def test_urgent_a_compaction_killed_after_writing_its_boundary_records_it(env, monkeypatch):
    """A boundary already written is a successful compaction even when cancellation kills the child."""
    from ttp import compactturn
    p = _urgent_project(env)
    marker = Path(env["tmp"]) / "boundary-written"
    child = ('import json, time; from pathlib import Path; '
             'print(json.dumps({"type": "system", "subtype": "compact_boundary", '
             '"compact_metadata": {"post_tokens": 12}}), flush=True); '
             f'Path({str(marker)!r}).touch(); time.sleep(60)')
    recorded = _urg_compaction(env, monkeypatch, p, [], child=child)
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), "the child did not write its boundary"
    assert compactturn.cancel_running()
    assert recorded == [True], "the boundary written before the kill was discarded"


def test_urgent_a_compaction_cancelled_before_its_child_starts_spawns_none(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    p = _urgent_project(env)
    held = _hold_compaction_thread(monkeypatch)
    monkeypatch.setattr(compactturn, "CANCEL_WAIT_S", 0)

    def no_child(*_args, **_kwargs):
        raise AssertionError("a cancelled compaction spawned a child")

    monkeypatch.setattr(compactturn.subprocess, "Popen", no_child)
    wakes = []
    recorded = _urg_compaction(env, monkeypatch, p, wakes)
    compactturn.cancel_running()
    held[0].target()
    assert recorded == [] and not cacherefresh.in_flight() and wakes


def test_urgent_a_compaction_cancelled_before_its_child_is_published_kills_it(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    p = _urgent_project(env)
    held = _hold_compaction_thread(monkeypatch)
    monkeypatch.setattr(compactturn, "CANCEL_WAIT_S", 0)
    real_popen = compactturn.subprocess.Popen
    children = []

    def spawn_then_cancel(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        children.append(proc)
        compactturn.cancel_running()
        return proc

    monkeypatch.setattr(compactturn.subprocess, "Popen", spawn_then_cancel)
    recorded = _urg_compaction(env, monkeypatch, p, [])
    held[0].target()
    assert len(children) == 1 and children[0].poll() is not None
    assert recorded == [] and not cacherefresh.in_flight()


def test_urgent_a_cache_refresh_is_not_cancelled_as_a_compaction(env, monkeypatch):
    from ttp import cacherefresh, compactturn, msgurgent
    p = _urgent_project(env)
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    monkeypatch.setitem(cacherefresh._inflight, "a-cache-refresh", now)
    cancelled = []
    monkeypatch.setattr(compactturn, "cancel_running", lambda: cancelled.append(True) or True)
    rec = {"mid": mid, "ts": now}
    assert msgurgent.reach(p, rec, msgurgent.config(p.config()), now) == "next"
    assert not cancelled and not p.db.kv(msgurgent.CUT_KV)


def test_urgent_cancellation_does_not_report_success_before_a_compaction_is_recorded(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    p = _urgent_project(env)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(compactturn, "CANCEL_WAIT_S", 0.01)

    def blocking_record(*args):
        entered.set()
        assert release.wait(5)
        recorded.append(args[2])

    child = ('import json; print(json.dumps({"type": "system", "subtype": "compact_boundary", '
             '"compact_metadata": {"post_tokens": 12}}))')
    recorded = _urg_compaction(env, monkeypatch, p, [], child=child, record=blocking_record)
    assert entered.wait(5)
    try:
        assert not compactturn.cancel_running(), "cancellation reported success while recording still held the session"
        assert cacherefresh.in_flight()
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while cacherefresh.in_flight() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert recorded == [True] and not cacherefresh.in_flight()


_REPORTED_USAGE = {
    "claude": [{"type": "result", "session_id": "s", "total_cost_usd": 1.25,
                "usage": {"input_tokens": 70, "output_tokens": 3}}],
    "codex": [{"type": "thread.started", "thread_id": "s"},
              {"type": "turn.completed", "usage": {"input_tokens": 70, "cached_input_tokens": 0,
                                                    "output_tokens": 3}}],
    "cursor": [{"type": "result", "subtype": "success", "session_id": "s", "result": "done",
                "usage": {"inputTokens": 70, "outputTokens": 3}}],
}


def _cursor_store(env, monkeypatch, content):
    """A Cursor chat is a SQLite store.db (and its -wal) the CLI rewrites in place."""
    import hashlib
    monkeypatch.setenv("CURSOR_CONFIG_DIR", str(Path(env["tmp"]) / "cursor-config"))
    store = (Path(env["tmp"]) / "cursor-config" / "chats"
             / hashlib.md5(os.path.abspath(env["tmp"]).encode(), usedforsecurity=False).hexdigest()
             / "s" / "store.db")
    store.parent.mkdir(parents=True)
    store.write_text(content)
    return store


@pytest.mark.parametrize("provider", ["claude", "codex", "cursor"])
@pytest.mark.parametrize("reported", [False, True])
def test_urgent_message_cancels_a_running_compaction_and_its_turn_starts_in_the_same_pass(
        env, monkeypatch, provider, reported):

    """An urgent message that arrives while a compaction after an answer runs (it has no run row and no
    stop handle) stops it on every provider with a persistent session. The next turn starts in the same
    urgent pass; the original session is kept (nothing recorded), and the killed turn's spend is booked."""
    from ttp import budget, cacherefresh, compactturn, coordsession, msgurgent
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    p.set_config("core_provider", provider)
    p.db.set_kv(coordsession.KEY, {"id": "s", "context_tokens": 1000})
    prompts = []
    start_run = d.start_run

    def next_turn(role, prompt, *args, **kwargs):
        prompts.append(prompt)
        return start_run(role, prompt, *args, **kwargs)
    monkeypatch.setattr(d, "start_run", next_turn)
    wakes = []
    transcript = Path(env["tmp"]) / f"{provider}-session.jsonl"
    original = "ordinary user\nordinary assistant\n"
    transcript.write_text(original)
    wal = None
    if provider == "cursor":
        transcript = _cursor_store(env, monkeypatch, original)
        wal = transcript.with_name("store.db-wal")
    output = "".join(json.dumps(row) + "\n" for row in _REPORTED_USAGE[provider]) if reported else ""
    import ttp.providers as providers
    prov = type(providers.get_provider(provider))
    # Each provider's session stub durably records the interrupted compact turn before the kill.
    if provider != "cursor":
        monkeypatch.setattr(prov, "session_paths", lambda self, sid, cwd, env: [transcript])
    write = f"from pathlib import Path; p = Path({str(transcript)!r}); p.write_text(p.read_text() + 'compact prompt\\n'); "
    if wal:
        write += f"Path({str(wal)!r}).write_text('half-done compact'); "
    emit = f"import sys; sys.stdout.write({output!r}); sys.stdout.flush(); " if output else ""
    started = Path(env["tmp"]) / "compaction-started"
    script = f"{write}{emit}from pathlib import Path; Path({str(started)!r}).touch(); import time; time.sleep(60)"
    recorded = _urg_compaction(env, monkeypatch, p, wakes, child=script)
    end = time.time() + 5
    while not started.exists() and time.time() < end:
        time.sleep(0.01)
    assert started.exists(), "the stub compaction did not start"
    try:
        _wg_msg(p, clock, "urgent: the live stream is down for a customer")
        mid = p.db.one("SELECT id FROM messages WHERE direction='in' ORDER BY id DESC LIMIT 1")["id"]
        assert not msgurgent.next_turn_due(p.db, d.cfg), "a compaction runs: no turn is due"
        d.watch_urgent_messages()
        assert not cacherefresh.in_flight() and recorded == [], "the compaction was cancelled, not recorded as done or failed"
        row = p.db.one("SELECT * FROM ledger WHERE source=?", (compactturn.SOURCE,))
        if reported:
            usage_path = Path(env["tmp"]) / "usage.jsonl"
            usage_path.write_text(output)
            usage = providers.get_provider(provider).parse(usage_path)
            expected, estimated, tokens = float(usage.cost_usd or 0), int(usage.estimated), (
                usage.input_tokens, usage.output_tokens)
        else:
            expected = budget.estimate_cost(p.db, p.config(), provider, "", {"input": 1000})
            estimated, tokens = 1, (1000, 0)
        assert row and row["provider"] == provider and row["usd"] == expected, dict(row or {})
        assert row["estimated"] == estimated
        assert (row["tokens_in"], row["tokens_out"]) == tokens, "the killed process's reported or estimated usage is booked"
        assert transcript.read_text() == original, "the next resume sees no partial compaction prompt"
        assert wal is None or not wal.exists(), "a write-ahead file the compaction created is removed"
        assert len(starts) == 1, "the turn waited for the end of the compaction"
        assert len(prompts) == 1 and "urgent: the live stream is down for a customer" in prompts[0]
        assert prompts[0] != "compact", "the next turn is the urgent request, not another compaction prompt"
        assert p.db.kv(coordsession.KEY) == {"id": "s", "context_tokens": 1000}, "the same session remains resumable"
        assert wakes, "the daemon loop was not woken when the compaction ended"
        assert msgurgent.records(p.db)[str(mid)]["reached"] == "next"
        assert p.db.kv(msgurgent.CUT_KV)
    finally:
        compactturn.cancel_running()


def test_urgent_a_cancelled_compaction_process_error_is_not_a_failed_try(env, monkeypatch):
    from ttp import cacherefresh, compactturn, coordsession
    p = _urgent_project(env)
    p.db.set_kv(coordsession.KEY, {"id": "s", "context_tokens": 1000})
    transcript = Path(env["tmp"]) / "session.jsonl"
    original = "ordinary turn\n"
    transcript.write_text(original)
    import ttp.providers as providers
    prov = type(providers.get_provider("fake"))
    monkeypatch.setattr(prov, "session_paths", lambda self, sid, cwd, env: [transcript])
    monkeypatch.setattr(compactturn, "CANCEL_WAIT_S", 0)

    def stopped(h, *_args):
        transcript.write_text(original + "compact prompt\n")
        assert not compactturn.cancel_running(), "the cancelling thread still holds the session"
        raise OSError("the stopped process could not be read")

    wakes = []
    recorded = _urg_compaction(env, monkeypatch, p, wakes, background=False, run=stopped)
    assert recorded == [] and transcript.read_text() == original
    assert wakes and not cacherefresh.in_flight()


def test_urgent_a_rollback_error_still_releases_the_compaction(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    p = _urgent_project(env)
    restores = []

    def failing_restore(snapshot):
        restores.append(snapshot)
        raise OSError("read-only transcript")

    monkeypatch.setattr(compactturn, "_restore_session", failing_restore)

    def stopped(h, argv, *_args):
        h["cancelled"] = True
        return subprocess.CompletedProcess(argv, -9, b"", b"killed")

    wakes, lines = [], []
    with pytest.raises(OSError, match="read-only transcript"):
        _urg_compaction(env, monkeypatch, p, wakes, background=False, run=stopped, lines=lines)
    assert len(restores) == 1, "a failing restore is not run again as a process error"
    assert any("read-only transcript" in line for line in lines), lines
    assert wakes and not cacherefresh.in_flight()
    assert p.db.one("SELECT * FROM ledger WHERE source=?", (compactturn.SOURCE,)), "the spend is booked before the rollback"


def test_urgent_a_session_state_that_cannot_be_read_skips_the_compaction_and_registers_nothing(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    import ttp.providers as providers
    p = _urgent_project(env)
    state = Path(env["tmp"]) / "store.db"
    state.mkdir()   # reading it raises IsADirectoryError
    prov = type(providers.get_provider(p.config().get("core_provider") or "claude"))
    monkeypatch.setattr(prov, "session_append_only", False, raising=False)
    monkeypatch.setattr(prov, "session_state_files", lambda self, sid, cwd, env_: [state], raising=False)

    def never(*_args):
        raise AssertionError("a compaction that cannot be rolled back must not start")

    wakes = []
    recorded = _urg_compaction(env, monkeypatch, p, wakes, background=False, run=never)
    assert recorded == [] and wakes
    assert not cacherefresh.in_flight() and not compactturn._live


def test_urgent_cancellation_is_a_noop_for_a_chat_without_a_session(env, monkeypatch):
    from ttp import cacherefresh, compactturn
    p = _urgent_project(env)
    p.set_config("core_provider", "chat")
    run_dir = Path(env["tmp"]) / "chat-run"
    monkeypatch.setattr(cacherefresh, "replay_spec", lambda *a, **k: (["chat"], {}, run_dir, env["tmp"]))
    assert not compactturn.start(p, p.config(), lambda m: None, run_dir, background=False)
    assert not compactturn.cancel_running()
    assert not p.db.q("SELECT * FROM ledger WHERE source=?", (compactturn.SOURCE,))


def test_urgent_a_compaction_that_finished_as_it_was_cancelled_is_recorded_as_done(env, monkeypatch):
    """A compact boundary followed by exit 0 is a success even when cancel_running() sets the cancelled flag
    after communicate() returns: its session state advances, with no failed try, and its spend is booked as
    a finished compaction's is (what it reported; no estimate)."""
    from ttp import compactturn
    p = _urgent_project(env)
    monkeypatch.setattr(compactturn, "CANCEL_WAIT_S", 0)
    real_popen = compactturn.subprocess.Popen

    def popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        communicate = proc.communicate

        def finished(*args, **kwargs):
            out = communicate(*args, **kwargs)
            assert proc.returncode == 0
            assert not compactturn.cancel_running(), "the cancelling thread still holds the session"
            return out
        monkeypatch.setattr(proc, "communicate", finished)
        return proc

    monkeypatch.setattr(compactturn.subprocess, "Popen", popen)
    boundary = 'import json; print(json.dumps({"type": "system", "subtype": "compact_boundary", "compact_metadata": {"post_tokens": 123}}))'
    wakes = []
    recorded = _urg_compaction(env, monkeypatch, p, wakes, child=boundary, background=False)
    assert recorded == [True] and wakes, "the finished compaction was mistaken for a cancelled one"
    assert not p.db.q("SELECT * FROM ledger WHERE source=?", (compactturn.SOURCE,))


def test_urgent_a_compaction_is_cancelled_at_most_once_per_cut_window(env, monkeypatch):
    from ttp import cacherefresh, compactturn, msgurgent
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    recorded = _urg_compaction(env, monkeypatch, p, [])
    try:
        p.db.set_kv(msgurgent.CUT_KV, time.time() - 60)   # a turn was cut a minute ago
        _wg_msg(p, clock, "urgent: the live stream is down for a customer")
        d.watch_urgent_messages()
        assert cacherefresh.in_flight() and not starts, "a second cut inside the window livelocks the coordinator"
        p.db.set_kv(msgurgent.CUT_KV, time.time() - msgurgent.DEFAULTS["cut_window_s"] - 1)
        d.watch_urgent_messages()   # the record waiting for the next turn is looked at again
        assert not cacherefresh.in_flight() and len(starts) == 1
    finally:
        compactturn.cancel_running()


def test_urgent_a_message_a_turn_read_but_kept_still_cancels_the_compaction_after_that_answer(env, monkeypatch):
    """A turn read the message and its order was refused: the message stays unhandled for the next turn.
    The compaction after that answer holds the session, so it is cancelled like for any open urgent message."""
    from ttp import cacherefresh, compactturn, msgurgent
    p, d, clock, starts, _ = _wg_setup(env, monkeypatch)
    recorded = _urg_compaction(env, monkeypatch, p, [])
    try:
        p.db.set_kv(msgurgent.CUT_KV, time.time())   # a cut just now: the first pass leaves the compaction be
        _wg_msg(p, clock, "urgent: the live stream is down for a customer")
        mid = p.db.one("SELECT id FROM messages WHERE direction='in' ORDER BY id DESC LIMIT 1")["id"]
        msgurgent.tick(p, d.cfg)
        recs = msgurgent.records(p.db)
        recs[str(mid)]["reached"] = "in_turn"   # the turn that ended had it
        p.db.set_kv(msgurgent.KV, recs)
        p.db.set_kv(msgurgent.CUT_KV, 0)
        d.watch_urgent_messages()
        assert not cacherefresh.in_flight() and len(starts) == 1, "the urgent turn waited for the compaction"
    finally:
        compactturn.cancel_running()


def test_urgent_a_compaction_after_an_answer_is_delayed_while_an_urgent_message_waits(env, monkeypatch):
    """The answer that ended over the limit compacts at once; with an urgent message waiting for a turn it
    does not (the turn would wait for it), and the next answer compacts."""
    from ttp import coordsession, msgurgent
    p, d, sessions, wake = _cs_session_project(env, monkeypatch)
    monkeypatch.setenv("TTP_FAKE_AGENT_COMPACTS", "turn")
    wake("first order")
    sid = p.db.kv(coordsession.KEY)["id"]
    monkeypatch.setenv("TTP_FAKE_USAGE_CONTEXT", str(int(coordsession.limit(p.config(), p.db.kv(coordsession.KEY))) + 1000))
    real, posted = coordsession.record, []

    def record_with_an_urgent_message_arriving(*a, **k):   # it came in while the turn ran: no turn has read it
        if not posted:
            posted.append(d.p.db.post("in", "urgent: the live stream is down for a customer", chat="c1"))
            assert msgurgent.awaiting_turn(d.p.db, p.config())
        return real(*a, **k)
    monkeypatch.setattr(coordsession, "record", record_with_an_urgent_message_arriving)
    wake("second order")
    assert posted and "compaction after the answer delayed" in (p.state / "logs" / "daemon.log").read_text(), (p.state / "logs" / "daemon.log").read_text()[-1500:]
    assert _cs_compactions_asked(sessions, sid) == 0, "the compaction started with an urgent message waiting"
    wake("third order")   # the turn that reads the message, or one after it
    assert not msgurgent.awaiting_turn(p.db, p.config())
    assert _cs_compactions_asked(sessions, sid) == 1, (p.state / "logs" / "daemon.log").read_text()[-2500:]


def test_urgent_a_record_waiting_for_the_next_turn_is_looked_at_again_and_the_alert_text_follows(env):
    """A record marked "next" stayed so for good: a turn that started since (for another reason) and has the
    message was still reported as waiting for the next turn."""
    from ttp import msgurgent
    p = _urgent_project(env)
    p.set_config("urgent_msg.owner_task", False)   # H's alert path under a running turn
    c = msgurgent.config(p.config())
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 2)
    assert msgurgent.records(p.db)[str(mid)]["reached"] == "next"
    _urg_turn(p, env["tmp"], started=now + 3, messages=(mid,))
    msgurgent.tick(p, p.config(), now=now + 5)
    assert msgurgent.records(p.db)[str(mid)]["reached"] == "in_turn"
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + c["second_s"] + 1)
    text = _urg_outs(p, "alert")[0]["text"]
    assert "a turn has it in its prompt" in text and "waits for the next turn" not in text, text


def test_urgent_only_the_coordinators_reply_or_an_owner_task_settles_it_never_a_daemon_line(env):
    from ttp import chatdigest, msgurgent, obligations as ob
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + c["second_s"] + 1)
    assert [m["kind"] for m in _urg_outs(p)] == ["urgent_ack", "urgent_late", "alert"]
    p.db.post("out", "task 7 finished: tests pass", chat="c1", kind="reply", ref=chatdigest.FALLBACK_REF)
    p.db.post("out", "digest line", chat="c1", kind="digest")
    msgurgent.tick(p, p.config(), now=now + 2 * c["first_s"] + c["second_s"])
    assert [r["mid"] for r in msgurgent.pending(p.db)] == [mid], "an alert, a holding note, a fallback line or a digest line settled it"
    assert len(_urg_outs(p, "alert")) == 1, "a repeated tick raised the alert again"
    ob.add_order(p, "fix the stream", mid, [], action_class="change", now=now)
    msgurgent.tick(p, p.config(), now=now + 2 * c["first_s"] + c["second_s"])
    assert msgurgent.pending(p.db), "an order with no owner settled it"
    ob.attach(p, ob.items(p.db)[0]["id"], [p.db.add_task("fix", "s", kind="work", tier="light", origin="user")], now=now + 1)
    msgurgent.tick(p, p.config(), now=now + 2 * c["first_s"] + c["second_s"])
    assert not msgurgent.pending(p.db), "an owner task attached to its order did not settle it"


def test_urgent_a_message_linked_to_an_order_with_an_owner_is_settled(env):
    from ttp import msgurgent, obligations as ob
    p = _urgent_project(env)
    now = time.time()
    first = p.db.post("in", "build the encoder", chat="c1")
    tid = p.db.add_task("build", "s", kind="work", tier="light", origin="user")
    oid = ob.add_order(p, "build the encoder", first, [tid], action_class="change", now=now).split()[1]
    mid = _urg_inbound(p, "urgent: the encoder build is the blocker now", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    assert [r["mid"] for r in msgurgent.pending(p.db)] == [mid]
    ob.link_order(p, oid, mid)
    msgurgent.tick(p, p.config(), now=now + 2)
    assert not msgurgent.pending(p.db), "a message linked to an order with an owner task stayed open"


def test_urgent_a_long_turn_on_other_work_is_not_cut_and_the_sender_hears_the_facts_before_the_deadline(env):
    from ttp import hook, msgurgent
    p = _urgent_project(env)
    p.set_config("urgent_msg.owner_task", False)   # the watchdog's own path; the owner task has its own tests
    c = msgurgent.config(p.config())
    now = time.time()
    sibling = _urg_inbound(p, "urgent: the other stream is down", chat="c2", ts=now - 60)
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    run = _urg_turn(p, env["tmp"], provider="claude", started=now - 60, hooked=True, messages=[sibling])
    out = msgurgent.tick(p, p.config(), now=now + 1)
    assert f"reach {mid} steer" in out and not (run / "STOP").exists()
    mine = lambda out, what: [o for o in out if o == f"{what} {mid}"]
    for t in range(2, int(c["first_s"] + c["second_s"] + c["read_s"] + 200), 30):
        out += msgurgent.tick(p, p.config(), now=now + t)
        text, off = hook.unread_update(run)   # the turn keeps working: it reads each update at a tool call
        if text:
            hook.mark_seen(run, off)
    assert not (run / "STOP").exists(), "the working turn was cut for it"
    assert [len(mine(out, w)) for w in ("hold", "late", "escalated")] == [1, 1, 1], out
    notes = [m for m in _urg_outs(p, "urgent_late") if m["chat"] == "c1" and "Holding note" in m["text"]]
    assert len(notes) == 1 and "A coordinator turn has been running since" in notes[0]["text"]
    assert len([m for m in _urg_outs(p, "alert") if m["text"].startswith(f"Urgent message #{mid} in chat c1 still has no reply")]) == 1
    assert mid in [r["mid"] for r in msgurgent.pending(p.db)], "the alert counted as progress"
    p.db.x("UPDATE runs SET status='ok'")   # the turn ends with it unanswered: the next turn starts at once
    assert msgurgent.next_turn_due(p.db, p.config())
    p.db.post("out", "the stream is back at 10:05", chat="c1", kind="reply")
    msgurgent.tick(p, p.config(), now=now + 2 * c["first_s"] + c["second_s"])
    assert mid not in [r["mid"] for r in msgurgent.pending(p.db)]


@pytest.mark.parametrize("reply", ["OK, I started task 12 to fix the stream; next step is a restart at 10:20.",
                                   "Thanks, the stream is live again since 10:05 after a restart.",
                                   "Yes, the encoder crashed; restarting it now."])
def test_urgent_a_reply_that_opens_with_an_ack_word_but_carries_facts_settles_it_and_a_bare_ack_never(env, reply):
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    mid = _urg_inbound(p, "urgent: the live stream is down", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    for ack in ("Got it.", "On it.", "Thanks, looking into it now.", "Roger that.", "I've got it, looking at it now."):
        p.db.post("out", ack, chat="c1", kind="reply")
    p.db.post("out", "Which branch should task 9 land on?", kind="ask")   # an ask to every chat, about other work
    p.db.post("out", "The checks queue runs 8 at a time again.", chat="c2", kind="reply")
    assert msgurgent.tick(p, p.config(), now=now + c["first_s"] - 30) == [f"hold {mid}"], "an ack or another chat's post settled it"
    p.db.post("out", reply, chat="c1", kind="reply")
    assert msgurgent.tick(p, p.config(), now=now + c["first_s"] + c["second_s"] + 1) == []
    assert not msgurgent.pending(p.db) and not _urg_outs(p, "alert"), "a real answer left it open"



def _urg_owner_setup(env, text="urgent: the live stream is down"):
    """A hooked long turn on a sibling urgent message, and this chat's urgent message with no answer yet."""
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    sibling = _urg_inbound(p, "urgent: the other stream is down", chat="c2", ts=now - 60)
    mid = _urg_inbound(p, text, ts=now)
    _urg_turn(p, env["tmp"], started=now - 60, hooked=True, messages=[sibling])
    return p, c, now, mid


def _urg_owner_tasks(p):
    return p.db.q("SELECT * FROM tasks WHERE origin='daemon' AND reply_chat='c1'")


def test_urgent_a_turn_that_ignores_the_message_past_find_due_gets_one_owner_task_attached_as_its_owner(env):
    from ttp import msgurgent, mustact, obligations as ob
    p, c, now, mid = _urg_owner_setup(env)
    out, seen = [], []
    for t in (1, 100, int(c["first_s"]) + 1, int(c["first_s"]) + 40, int(c["first_s"]) + 90):
        out += msgurgent.tick(p, p.config(), now=now + t, steer=lambda text, k: seen.append(text))
    tasks = _urg_owner_tasks(p)
    assert len(tasks) == 1 and sum(o.startswith(f"owner {mid}") for o in out) == 1, out
    tid = tasks[0]["id"]
    assert msgurgent.records(p.db)[str(mid)]["owner_task"] == tid
    assert tasks[0]["kind"] == "question" and tasks[0]["tier"] == "light" and f"#{mid}" in tasks[0]["title"]
    assert not ob.open_order(p.db, mid), "recording the message's order stays the coordinator's"
    assert not msgurgent.pending(p.db), "the owner task did not settle the record"
    assert [s for s in seen if f"Task #{tid} reads the facts" in s], seen
    ev = [r["id"] for r in p.db.q("SELECT id, data FROM events WHERE kind=?", (msgurgent.EVENT_KIND,))
          if f"urgent#{mid}" in (r["data"] or "")]
    block = mustact.block(p.db, ev)
    assert f"urgent#{mid} in chat c1; owners #{tid}:" in block and "post the first finding in its chat now" not in block, block


def test_urgent_a_turn_that_replies_before_find_due_gets_no_owner_task(env):
    from ttp import msgurgent
    p, c, now, mid = _urg_owner_setup(env)
    msgurgent.tick(p, p.config(), now=now + 1)
    p.db.post("out", "The stream encoder died; restarting it, next check in ten minutes.", chat="c1", kind="reply")
    out = msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    assert not _urg_owner_tasks(p) and not any(o.startswith(f"owner {mid} ") for o in out), out
    assert len(p.db.q("SELECT id FROM tasks WHERE origin='daemon' AND reply_chat='c2'")) == 1, "the unanswered one gets its owner"


def test_urgent_a_turn_that_adds_an_owner_before_find_due_gets_no_owner_task(env):
    from ttp import msgurgent, obligations as ob
    p, c, now, mid = _urg_owner_setup(env)
    msgurgent.tick(p, p.config(), now=now + 1)
    fix = p.db.add_task("restart the stream", "s", kind="work", tier="light", origin="user")
    ob.add_order(p, "restart the live stream", mid, [fix], action_class="change", now=now + 2)
    out = msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    assert not _urg_owner_tasks(p) and not any(o.startswith(f"owner {mid} ") for o in out), out
    assert len(p.db.q("SELECT id FROM tasks WHERE origin='daemon' AND reply_chat='c2'")) == 1, "the unanswered one gets its owner"


def test_urgent_no_owner_task_without_a_running_turn_or_for_a_non_urgent_message(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    c = msgurgent.config(p.config())
    now = time.time()
    _urg_inbound(p, "urgent: the live stream is down", ts=now)
    for t in (1, c["first_s"] + 1, c["first_s"] + 60):
        msgurgent.tick(p, p.config(), now=now + t)
    assert not p.db.q("SELECT id FROM tasks WHERE origin='daemon'")
    later = now + c["first_s"] + 120
    _urg_inbound(p, "when you get a minute, rename the stage", chat="c3", ts=later)
    _urg_inbound(p, "urgent: the backup stream is down", chat="c4", ts=later)
    _urg_turn(p, env["tmp"], started=later, hooked=True)
    for t in (1, c["first_s"] + 1, c["first_s"] + 60):
        msgurgent.tick(p, p.config(), now=later + t)
    assert [r["reply_chat"] for r in p.db.q("SELECT reply_chat FROM tasks WHERE origin='daemon'")] == ["c4"]


def test_urgent_the_owner_task_of_a_folded_episode_quotes_every_message_it_covers(env):
    from ttp import msgurgent
    p, c, now, mid = _urg_owner_setup(env)
    msgurgent.tick(p, p.config(), now=now + 1)
    more = _urg_inbound(p, "urgent: also the backup is failing", ts=now + 30)
    msgurgent.tick(p, p.config(), now=now + 31)
    assert msgurgent.records(p.db)[str(mid)].get("covers") == [more]
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    tasks = _urg_owner_tasks(p)
    assert len(tasks) == 1 and f"#{mid} and #{more}" in tasks[0]["title"], tasks
    assert "the live stream is down" in tasks[0]["spec"] and "the backup is failing" in tasks[0]["spec"]


def test_urgent_the_owner_tasks_post_settles_the_record_once_and_only_for_that_task(env, monkeypatch):
    from ttp import cli, coordtools, msgurgent
    p, c, now, mid = _urg_owner_setup(env)
    msgurgent.tick(p, p.config(), now=now + 1)
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + 1)
    tid = _urg_owner_tasks(p)[0]["id"]
    monkeypatch.chdir(p.root)
    monkeypatch.setenv(coordtools.ROLE_ENV, "worker")
    monkeypatch.setenv("TTP_TASK", str(tid + 1))
    with pytest.raises(SystemExit):
        cli.main(["urgent-reply", "c1", "a stranger's finding"])
    monkeypatch.delenv("TTP_TASK")
    with pytest.raises(SystemExit):
        cli.main(["urgent-reply", "c1", "no task at all"])
    assert not [o for o in _urg_outs(p, "reply")]
    monkeypatch.setenv("TTP_TASK", str(tid))
    assert msgurgent.owner_may_post(p.db, "c1", tid)
    cli.main(["urgent-reply", "c1", "The encoder died at 14:02; restarting it now, next check 14:40."])
    replies = _urg_outs(p, "reply")
    assert len(replies) == 1 and replies[0]["chat"] == "c1" and "next check 14:40" in replies[0]["text"]
    with pytest.raises(SystemExit):
        cli.main(["urgent-reply", "c1", "a second finding"])
    assert len(_urg_outs(p, "reply")) == 1 and not msgurgent.owner_may_post(p.db, "c1", tid)
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    rec = msgurgent.records(p.db)[str(mid)]
    assert msgurgent._answered(p.db, {**rec, "owner_task": None}), "the post is a real reply, apart from the owner"
    msgurgent.tick(p, p.config(), now=now + c["first_s"] + 5)
    assert not msgurgent.pending(p.db)
    assert not [o for o in msgurgent.tick(p, p.config(), now=now + 2 * c["first_s"] + c["second_s"]) if f" {mid}" in o]
    assert not [m for m in _urg_outs(p, "alert") if f"#{mid} " in m["text"]]
    # The urgent must-act item has no settle step of its own (mustact.settle leaves it to this watchdog): the post
    # closes it through the record (owner_may_post and _answered above); this only guards against a second item.
    assert len([r for r in p.db.q("SELECT data FROM events WHERE kind=?", (msgurgent.EVENT_KIND,))
                if f"urgent#{mid}" in (r["data"] or "")]) == 1


def test_urgent_with_the_owner_task_switch_off_no_task_starts_and_the_alert_path_is_unchanged(env):
    from ttp import msgurgent
    p, c, now, mid = _urg_owner_setup(env)
    assert c["owner_task"] is True, "the switch is on by default"
    p.set_config("urgent_msg.owner_task", False)
    assert msgurgent.config(p.config())["owner_task"] is False
    out, seen = [], []
    for t in (1, c["first_s"] + 1, c["first_s"] + 40, c["first_s"] + c["second_s"] + 1):
        out += msgurgent.tick(p, p.config(), now=now + t, steer=lambda text, k: seen.append((k, text)))
    assert not p.db.q("SELECT id FROM tasks WHERE origin='daemon'") and not any(o.startswith("owner") for o in out), out
    assert f"late {mid}" in out and f"escalated {mid}" in out
    assert [m["kind"] for m in _urg_outs(p) if m["chat"] == "c1"] == ["urgent_ack", "urgent_late"]
    assert [m for m in _urg_outs(p, "alert") if f"#{mid} " in m["text"]]
    late = [text for k, text in seen if k == f"urgent-late-{mid}"]
    assert len(late) == 1 and "Post the first finding in that chat now" in late[0] and "Task #" not in late[0]
    assert mid in [r["mid"] for r in msgurgent.pending(p.db)]


def test_an_ack_word_answers_an_urgent_message_that_asked_a_question_but_not_one_that_did_not(env):
    from ttp import chatdigest, msgurgent
    p = _urgent_project(env)
    now = time.time()
    asked = _urg_inbound(p, "urgent: is the stream back up?", chat="c1", ts=now)
    plain = _urg_inbound(p, "urgent: the stream is down", chat="c2", ts=now)
    working = _urg_inbound(p, "urgent: why did the run stop?", chat="c3", ts=now)
    p.db.post("out", "Yes, do it now.", chat="c1", kind="reply")
    p.db.post("out", "Got it.", chat="c2", kind="reply")
    p.db.post("out", "Looking into it now.", chat="c3", kind="reply")
    assert chatdigest.answered_since(p.db, "c1", asked)
    assert not chatdigest.answered_since(p.db, "c2", plain)
    assert not chatdigest.answered_since(p.db, "c3", working), "a working-on-it ack is no answer to a question"
    msgurgent.tick(p, p.config(), now=now + 1)
    assert [r["mid"] for r in msgurgent.pending(p.db)] == [plain, working]


def test_an_ack_word_answers_a_folded_episode_when_a_later_message_asked_the_question(env):
    from ttp import msgurgent
    p = _urgent_project(env)
    now = time.time()
    lead = _urg_inbound(p, "urgent: the stream is down", chat="c1", ts=now)
    msgurgent.tick(p, p.config(), now=now + 1)
    p.db.post("out", "Yes.", chat="c1", kind="reply")
    more = _urg_inbound(p, "urgent: can you restart it?", chat="c1", ts=now + 30)
    msgurgent.tick(p, p.config(), now=now + 31)
    rec = msgurgent.records(p.db)[str(lead)]
    assert rec["covers"] == [more]
    assert not msgurgent._answered(p.db, rec), "a yes sent before the question was asked answers nothing"
    p.db.post("out", "Yes.", chat="c1", kind="reply")
    assert msgurgent._answered(p.db, msgurgent.records(p.db)[str(lead)])
    msgurgent.tick(p, p.config(), now=now + 32)
    assert not msgurgent.pending(p.db)
