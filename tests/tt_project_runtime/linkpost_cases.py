# Reference-link tests for what the daemon posts and a worker's `ttp notify` (linkpost.py, DB.post, cmd_notify)
# of tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
# Fixtures use example domains and repos only; they use reflinks_cases.py's helpers.
from __future__ import annotations


def _lp_notify(p, monkeypatch, text, *extra):
    from ttp import cli
    run = p.state / "runs" / "1"
    run.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    monkeypatch.setenv("TTP_PROJECT", str(p.root))
    monkeypatch.setenv("TTP_TASK", "1")
    cli.main(["notify", text, *extra])
    return run


def test_linkpost_a_daemon_alert_naming_a_pr_is_linked_and_never_carries_the_web_token(env):
    from ttp import msgparts
    p = _rl_project(env, web="https://example.com/app")
    msgparts.post(p.db, "PR 46 needs a look; `PR 47` stays code and [PR 48](https://example.com/x) stays a link",
                  kind="alert", severity="normal")
    (sent,) = _rl_sent(p, "alert")
    assert f"](https://github.com/{_RL_REPO}/pull/46)" in sent
    assert "`PR 47`" in sent and "[PR 48](https://example.com/x)" in sent and sent.count("pull/") == 1
    assert "token" not in sent.lower() and not (p.state / "link-unresolved.jsonl").exists()
    from ttp import linkpost
    assert linkpost.line(p) == ""


def test_linkpost_an_unresolved_ticket_is_posted_as_written_and_counted_in_the_doctor_line(env, capsys):
    from ttp import cli, linkpost
    p = _rl_project(env)
    p.set_config("links.jira_keys", ["EX"])
    for i in range(2):
        p.db.post("out", f"EX-{i + 1} is blocked", kind="alert", severity="normal")
    assert _rl_sent(p, "alert") == ["EX-1 is blocked", "EX-2 is blocked"]   # nothing dropped, nothing invented
    line = linkpost.line(p)
    assert line.count("tickets") == 1 and "2 tickets in 2 messages" in line and "links.jira_base" in line, line
    assert line in cli.status_text(p)
    cli.main(["doctor", p.name])
    assert line in capsys.readouterr().out
    assert linkpost.line(p, now=__import__("time").time() + 25 * 3600) == ""   # only the last 24 h count


def test_linkpost_a_worker_notify_with_an_unresolved_reference_sends_nothing_and_exits_non_zero(env, monkeypatch, capsys):
    import pytest
    p = _rl_project(env, repo="")
    p.set_config("links.jira_keys", ["EX"])
    for text in ("PR 46 is merged", "EX-7 is blocked"):
        with pytest.raises(SystemExit):
            _lp_notify(p, monkeypatch, text)
        err = capsys.readouterr().err
        assert "ttp notify rejected" in err and text.split()[0] in err, err
    run = p.state / "runs" / "1"
    assert not (run / "notify.jsonl").exists() and not any(run.glob("*notify*"))
    _lp_notify(p, monkeypatch, "example-org/example-repo PR 46 is merged and `PR 47` stays code")
    sent = [x for f in run.glob("*notify*") for x in f.read_text().splitlines()]
    assert len(sent) == 1 and "](https://github.com/example-org/example-repo/pull/46)" in sent[0]
    assert "`PR 47`" in sent[0]


def test_linkpost_a_worker_notify_naming_a_task_of_the_project_passes(env, monkeypatch):
    p = _rl_project(env, web="https://example.com/app")
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))
    run = _lp_notify(p, monkeypatch, f"task #{task} is done")
    (sent,) = [x for f in run.glob("*notify*") for x in f.read_text().splitlines()]
    assert f"#task={task})" in sent, sent   # not refused, and linked to the web app's task page


def test_linkpost_text_the_coordinator_already_linked_is_posted_once_linked(env):
    from ttp import coordinator as coord
    p = _rl_project(env, web="https://example.com/app")
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))
    p.db.post("out", f"task #{task} is in", kind="alert")   # the daemon's own post is linked
    assert f"#task={task})" in _rl_sent(p, "alert")[0]
    assert coord.apply(p, [{"type": "reply", "chat": "c1",
                            "text": f"example-org/example-repo PR 46 and task #{task} are in."}], turn=1) == []
    (sent,) = _rl_sent(p)
    assert sent.count("](") == 2 and "[[" not in sent and f"#task={task})" in sent, sent
    assert p.db.post("out", sent, kind="reply") and _rl_sent(p)[-1] == sent   # a second pass changes nothing


def test_linkpost_a_repeat_check_finds_the_linked_copy_of_a_posted_alert(env):
    from ttp import linkpost
    p = _rl_project(env)
    text = "PR 46 needs a look, see #99991"
    p.db.post("out", text, kind="alert", severity="normal")
    assert p.db.stored(text) != text
    assert p.db.one("SELECT id FROM messages WHERE kind='alert' AND text=?", (p.db.stored(text),))
    assert linkpost.line(p).count("ids") == 1   # #99991 names no record: counted as an unknown id, not a repo


def test_linkpost_an_in_place_deploy_update_naming_a_pr_is_stored_linked(env):
    from ttp import alerts, deploy
    p = _rl_project(env)
    now = __import__("time").time()
    deploy._post_pending(p, "alpha", "alpha will switch soon", now)
    deploy._post_pending(p, "alpha", "alpha waits on PR 46", now + 1)   # the update of the open line, in place
    (row,) = p.db.q("SELECT text FROM messages WHERE direction='out' AND kind='info'")
    assert f"](https://github.com/{_RL_REPO}/pull/46)" in row["text"], row["text"]
    key = deploy.behind_key("alpha")
    mid = p.db.post("out", "Deploy failed: alpha", kind="alert", severity="normal", ref=key)
    alerts.open_episode(p.db, key, now, mid, "normal", "Deploy failed: alpha")
    deploy._alert(p, {"name": "alpha", "target": "0.5.0", "since": now}, "failed", "blocked by PR 46", now + 2)
    assert p.db.one("SELECT text FROM messages WHERE id=?", (mid,))["text"].count(f"/pull/46)") == 1


def test_linkpost_a_database_handle_opened_outside_the_project_object_runs_the_linker(env):
    import pathlib
    import re
    import ttp
    p = _rl_project(env)
    db = p.open_db()
    try:
        assert db is not p.db and db.linker is not None
        db.post("out", "PR 46 needs a look", kind="alert", severity="normal")
        assert f"](https://github.com/{_RL_REPO}/pull/46)" in _rl_sent(p, "alert")[0]
    finally:
        db.close()
    # No module opens the project's database itself: the web app, the notifier and the daemon's
    # metering thread all take their handle from open_db, so none can post unlinked text.
    own = {"project.py", "db.py"}
    bare = [f.name for f in pathlib.Path(ttp.__file__).parent.glob("*.py")
            if f.name not in own and re.search(r"\bDB\(.*project\.db", f.read_text())]
    assert bare == [], bare


def test_linkpost_a_post_from_another_thread_looks_its_ids_up_on_its_own_connection(env):
    import threading
    from ttp import linkpost
    p = _rl_project(env, web="https://example.com/app")
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))

    def post():   # the web app's handlers, the notifier and the daemon's metering thread post like this
        db = p.open_db()
        try:
            db.post("out", f"metering: task #{task} is over its budget", kind="alert", severity="normal")
        finally:
            db.close()
    t = threading.Thread(target=post)
    t.start()
    t.join()
    (sent,) = _rl_sent(p, "alert")
    assert f"[task #{task}](https://example.com/app/#task={task})" in sent, sent
    assert not (p.state / linkpost.LOG).exists() and linkpost.line(p) == ""


def test_linkpost_an_in_place_update_naming_an_unknown_ticket_is_counted_once(env):
    import time
    from ttp import deploy, linkpost, userstep
    p = _rl_project(env)
    p.set_config("links.jira_keys", ["EX"])   # with no links.jira_base, so a ticket stays text
    now = time.time()
    deploy._post_pending(p, "alpha", "alpha will switch soon", now)
    for i in (1, 2):   # the open line's later wording, updated in place: the same reference counts once
        deploy._post_pending(p, "alpha", f"alpha waits on EX-12 ({i})", now + i)
    assert "1 tickets in 1 message:" in linkpost.line(p), linkpost.line(p)
    tid = p.db.add_task("connect the tool", "s", kind="work", origin="coordinator")
    assert userstep.relay(p.db, p.db.task(tid), "sign-in", {}, "Sign in to the example tool.", now)
    assert not userstep.relay(p.db, p.db.task(tid), "sign-in", {}, "Sign in for EX-12.", now + 1)
    assert "2 tickets in 2 messages:" in linkpost.line(p), linkpost.line(p)


def test_linkpost_a_slack_outbound_post_goes_out_as_slack_links_without_the_web_token(env, monkeypatch):
    import time
    from ttp.daemon import SLACK_SENDING_KEY
    fake = FakeSlackHTTP(lambda text: None)
    p, d = slack_daemon(env, monkeypatch, fake)
    p.set_config("links.repo", _RL_REPO)
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))
    # the web app answers as this project on this host's loopback, which a Slack reader cannot open
    srv = _web_app(p)
    try:
        p.set_config("links.web_base", f"http://127.0.0.1:{srv.server_address[1]}")
        mid = p.db.post("out", f"task #{task} waits on PR 46", kind="alert", severity="high")
        d.deliver_outbound()
    finally:
        _stop_web_apps(srv)
    (sent,) = fake.delivered
    assert "127.0.0.1" not in sent and f"task #{task} waits on <https://github.com/{_RL_REPO}/pull/46|PR 46>" in sent, sent
    # an earlier try that died before recording its post, looked for once the web app is gone: the same
    # text, so no second post
    p.db.x("UPDATE messages SET ext_id=NULL WHERE id=?", (mid,))
    p.db.set_kv("slack_last_out", mid - 1)
    p.db.set_kv(SLACK_SENDING_KEY, {"id": mid, "t": time.time()})
    monkeypatch.setattr(d._slack, "bot_id", lambda: "B1")
    monkeypatch.setattr(d._slack, "_pages", lambda *a, **k: [{"ts": "7.0", "bot_id": "B1", "text": sent}])
    d.deliver_outbound()
    assert len(fake.delivered) == 1 and p.db.one("SELECT ext_id FROM messages WHERE id=?", (mid,))["ext_id"] == "7.0"
    # a private address: the id goes as its plain label too
    p.set_config("links.web_base", "http://10.0.0.5:8123")
    p.db.post("out", f"task #{task} is next", kind="alert", severity="high")
    d.deliver_outbound()
    assert f"task #{task} is next" in fake.delivered[1] and "10.0.0.5" not in fake.delivered[1], fake.delivered[1]
    # a link whose address does not parse goes as its label, and the post after it still goes out
    p.db.post("out", "see [the guide](https://[your-host]/docs)", kind="alert", severity="high")
    p.db.post("out", "and the next post", kind="alert", severity="high")
    d.deliver_outbound()
    d.deliver_outbound()
    assert [s.split("] ", 1)[1] for s in fake.delivered[2:]] == ["see the guide", "and the next post"], fake.delivered
    # a public address the user declared: the id links there, and the web token never goes out
    base = "https://example.com/app/"
    p.set_config("links.web_base", base.rstrip("/"))
    p.db.post("out", f"[the plan](https://example.com/plan#token=abc123) and task #{task}", kind="alert",
              severity="high")
    d.deliver_outbound()
    sent = fake.delivered[4]
    assert "<https://example.com/plan|the plan>" in sent and "](" not in sent, sent
    assert f"<{base}#task={task}|task #{task}>" in sent and "token" not in sent.lower(), sent


def test_linkpost_an_ask_sent_to_slack_with_links_still_backs_a_pr_approval():
    from ttp import prguard

    class Stub:
        def message(self, ts):
            return {"ts": ts, "bot_id": "B1", "text": "[demo] Mark acme/widgets#7 ready? See <https://example.com/x|the PR>"}

        def bot_id(self):
            return "B1"
    ask = {"id": 5, "ext_id": "1.0", "text": "Mark acme/widgets#7 ready? See [the PR](https://example.com/x)"}
    assert prguard._check_ask(ask, "acme/widgets#7", "demo", Stub()) == "1.0"
