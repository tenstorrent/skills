# Reference-link tests (links.repair and links.checked, and the coordinator's reply, notify, ask_user
# and `ttp urgent-reply` that run them) of tests/test_tt_project_runtime.py, which runs this file in its
# own namespace (see _include_cases there). Fixtures use example.com and example-org/example-repo only.
from __future__ import annotations

_RL_REPO = "example-org/example-repo"


def _rl_project(env, repo=_RL_REPO, web=None):
    p = make(env)
    if repo:
        p.set_config("links.repo", repo)
    if web:
        p.set_config("links.web_base", web)
    return p


def _rl_commit(p):
    """A commit in the project's code repo whose short hash has a digit and a letter."""
    import subprocess
    for i in range(40):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                        "--allow-empty", "-m", f"c{i}"], cwd=p.root, check=True)
        sha = subprocess.run(["git", "rev-parse", "--short=9", "HEAD"], cwd=p.root, check=True,
                             capture_output=True, text=True).stdout.strip()
        if any(c.isdigit() for c in sha) and any(c.isalpha() for c in sha):
            return sha
    raise AssertionError("no mixed hash")


def _rl_sent(p, kind="reply"):
    return [m["text"] for m in p.db.q("SELECT text FROM messages WHERE direction='out' AND kind=? ORDER BY id",
                                      (kind,))]


def test_reflinks_repair_links_each_kind_of_reference(env):
    from ttp import links
    p = _rl_project(env, web="https://example.com/app")
    p.set_config("links.jira_base", "https://jira.example.com")
    p.set_config("links.jira_keys", ["EX"])
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))
    sha = _rl_commit(p)
    text = (f"PR #9 and issue 7 landed as {sha}, after other-org/other-repo PR 46; EX-5 waits on task #{task}.")
    out, bad = links.repair(p, text)
    assert bad == [], bad
    assert "](https://github.com/other-org/other-repo/pull/46)" in out
    assert f"](https://github.com/{_RL_REPO}/pull/9)" in out
    assert f"](https://github.com/{_RL_REPO}/issues/7)" in out
    assert f"](https://github.com/{_RL_REPO}/commit/{sha})" in out
    assert "](https://jira.example.com/browse/EX-5)" in out
    assert f"](https://example.com/app/#task={task})" in out
    assert "token" not in out                      # a task link never carries the web token
    assert links.repair(p, out) == (out, [])       # a second pass changes nothing


def test_reflinks_repeats_and_list_items_are_each_linked(env):
    from ttp import links
    p = _rl_project(env)
    out, bad = links.repair(p, "- PR 46 is green\n- PR 46 again, and PR #47\n1. issue 3")
    assert bad == [] and out.count("](https://github.com/") == 4, out
    assert out.count("- [PR 46](") == 2 and "\n1. [issue 3](" in out


def test_reflinks_leave_linked_text_and_code_alone(env):
    from ttp import links
    p = _rl_project(env)
    text = ("[PR 46](https://example.com/x) and `PR 47` and\n```\nPR 48 in a block\n```\n"
            "and https://example.com/pull/49 and `task #12`")
    out, bad = links.repair(p, text)
    assert out == text and bad == [], (out, bad)


def test_reflinks_a_bare_pr_with_no_known_repo_is_rejected_with_the_list(env):
    import pytest
    from ttp import links
    p = _rl_project(env, repo="")
    assert links.repair(p, "PR 46 is green")[1], "a bare PR with no repo must be unresolved"
    with pytest.raises(ValueError) as e:
        links.checked(p, "PR 46 is green and PR #47 too", "reply")
    assert "reply rejected" in str(e.value) and "PR 46" in str(e.value) and "owner/repo PR N" in str(e.value)
    assert links.checked(p, "example-org/example-repo PR 46 is green", "reply").startswith("[example-org/")
    # a repo-like word the project does not know is that repo: never another repo's or the project's own
    p.set_config("links.repo", _RL_REPO)
    with pytest.raises(ValueError, match="PR 270"):
        links.checked(p, "other-tool PR 270 is green", "reply")
    # a hex token git does not know is no commit: left as written
    assert links.checked(p, "landed as abcdef1234", "reply") == "landed as abcdef1234"
    # a commit git knows but no repo to link it to is rejected, and one linked is never another repo's
    sha = _rl_commit(p)
    out = links.checked(p, f"other-org/other-repo PR 46 merged; ours landed as {sha}", "reply")
    assert f"github.com/{_RL_REPO}/commit/{sha})" in out and "other-org/other-repo/commit" not in out
    p.set_config("links.repo", "")
    with pytest.raises(ValueError, match="links.repo"):
        links.checked(p, f"landed as {sha}", "reply")


def test_reflinks_a_count_is_no_pr(env):
    from ttp import links
    p = _rl_project(env)
    text = "Open PRs: 2, merged: 5; found 2 issues: 1 in the parser; 3 issues"
    assert links.repair(p, text) == (text, [])


def test_reflinks_the_coordinator_rejects_a_bare_reference_and_sends_the_repaired_text(env):
    from ttp import coordinator as coord
    p = _rl_project(env, web="https://example.com/app")
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))
    sha = _rl_commit(p)
    p.set_config("links.repo", "")
    for kind, extra in (("reply", {"chat": "c1"}), ("notify", {"severity": "normal"})):
        (why,) = coord.apply(p, [{"type": kind, "text": "PR 46 needs you", **extra}], turn=1)
        assert f"{kind} rejected" in why and "PR 46" in why and "owner/repo PR N" in why, why
    (why,) = coord.apply(p, [{"type": "ask_user", "text": "Merge PR 46?", "severity": "high",
                              "blocking": "merge", "recommendation": "yes"}], turn=2)
    assert "ask_user rejected" in why and "PR 46" in why, why
    assert _rl_sent(p) == [] and _rl_sent(p, "ask") == [] and not _rl_sent(p, "alert")
    p.set_config("links.repo", _RL_REPO)
    assert coord.apply(p, [{"type": "reply", "chat": "c1", "claims": [{"text": "x runs", "expect": "false"}],
                     "text": f"example-org/example-repo PR 46, task #{task} and commit {sha} are in."}], turn=3) == []
    (sent,) = _rl_sent(p)
    assert f"](https://github.com/{_RL_REPO}/pull/46)" in sent and f"#task={task})" in sent
    assert f"/commit/{sha})" in sent
    assert "Unverified" in sent                    # the claim footer still comes after the repair


def test_reflinks_urgent_reply_exits_non_zero_on_a_bare_reference(env, monkeypatch, capsys):
    import time
    import pytest
    from ttp import cli, coordtools, msgurgent
    p = _rl_project(env, repo="")
    monkeypatch.chdir(p.root)
    monkeypatch.setenv(coordtools.ROLE_ENV, "coordinator")
    p.db.post("in", "urgent: is PR 46 merged?", chat="c1", provenance="cli-legacy")
    msgurgent.tick(p, p.config(), now=time.time() + 1)
    with pytest.raises(SystemExit):
        cli.main(["urgent-reply", "c1", "PR 46 is merged"])
    assert "PR 46" in capsys.readouterr().err and _rl_sent(p) == []
    cli.main(["urgent-reply", "c1", "example-org/example-repo PR 46 is merged"])
    assert "](https://github.com/example-org/example-repo/pull/46)" in _rl_sent(p)[-1]
