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
