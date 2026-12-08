# Reference-link tests (links.link_repair and links.link_checked, and the coordinator's reply, notify, ask_user
# and `ttp urgent-reply` that run them) of tests/test_tt_project_runtime.py, which runs this file in its
# own namespace (see _include_cases there). Fixtures use example domains and repos only.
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
    out, bad = links.link_repair(p, text)
    assert bad == [], bad
    assert "](https://github.com/other-org/other-repo/pull/46)" in out
    assert f"](https://github.com/{_RL_REPO}/pull/9)" in out
    assert f"](https://github.com/{_RL_REPO}/issues/7)" in out
    assert f"](https://github.com/{_RL_REPO}/commit/{sha})" in out
    assert "](https://jira.example.com/browse/EX-5)" in out
    assert f"](https://example.com/app/#task={task})" in out
    assert "token" not in out                      # a task link never carries the web token
    assert links.link_repair(p, out) == (out, [])       # a second pass changes nothing


def test_reflinks_repeats_and_list_items_are_each_linked(env):
    from ttp import links
    p = _rl_project(env)
    out, bad = links.link_repair(p, "- PR 46 is green\n- PR 46 again, and PR #47\n1. issue 3")
    assert bad == [] and out.count("](https://github.com/") == 4, out
    assert out.count("- [PR 46](") == 2 and "\n1. [issue 3](" in out


def test_reflinks_leave_linked_text_and_code_alone(env):
    from ttp import links
    p = _rl_project(env)
    text = ("[PR 46](https://example.com/x) and `PR 47` and\n```\nPR 48 in a block\n```\n"
            "and https://example.com/pull/49 and `task #12`")
    out, bad = links.link_repair(p, text)
    assert out == text and bad == [], (out, bad)


def test_reflinks_a_bare_pr_with_no_known_repo_is_rejected_with_the_list(env):
    import pytest
    from ttp import links
    p = _rl_project(env, repo="")
    assert links.link_repair(p, "PR 46 is green")[1], "a bare PR with no repo must be unresolved"
    with pytest.raises(ValueError) as e:
        links.link_checked(p, "PR 46 is green and PR #47 too", "reply")
    assert "reply rejected" in str(e.value) and "PR 46" in str(e.value) and "owner/repo PR N" in str(e.value)
    assert links.link_checked(p, "example-org/example-repo PR 46 is green", "reply").startswith("[example-org/")
    p.set_config("links.repo", _RL_REPO)
    # a hex token git does not know is no commit: left as written
    assert links.link_checked(p, "landed as abcdef1234", "reply") == "landed as abcdef1234"
    # a commit git knows but no repo to link it to is rejected, and one linked is never another repo's
    sha = _rl_commit(p)
    out = links.link_checked(p, f"other-org/other-repo PR 46 merged; ours landed as {sha}", "reply")
    assert f"github.com/{_RL_REPO}/commit/{sha})" in out and "other-org/other-repo/commit" not in out
    p.set_config("links.repo", "")
    with pytest.raises(ValueError, match="links.repo"):
        links.link_checked(p, f"landed as {sha}", "reply")


def test_reflinks_a_count_is_no_pr(env):
    from ttp import links
    p = _rl_project(env)
    text = "Open PRs: 2, merged: 5; found 2 issues: 1 in the parser; 3 issues"
    assert links.link_repair(p, text) == (text, [])


def test_reflinks_a_count_with_a_unit_is_no_pr(env):
    from ttp import links
    p = _rl_project(env)
    texts = ("I opened the PR 2 hours ago.", "fixed 1 issue 2 days ago")
    for text in texts:
        assert links.link_repair(p, text) == (text, [])
    assert links.link_repair(p, "PR 46 is green")[0] == f"[PR 46](https://github.com/{_RL_REPO}/pull/46) is green"
    for text in ("PR 46 tests pass", "PR 46 runs green"):   # a count word that is no unit keeps the reference
        assert links.link_repair(p, text)[0].startswith(f"[PR 46](https://github.com/{_RL_REPO}/pull/46) "), text
    p.set_config("links.repo", "")
    for text in texts:   # nor is one reported when no repo is known
        assert links.link_repair(p, text) == (text, [])


def test_reflinks_a_describing_word_before_a_pr_names_no_repo(env):
    from ttp import links
    p = _rl_project(env)
    for text, n in (("the follow-up PR 12 is green", 12), ("a re-run PR 5", 5), ("the v1.2 PR 3", 3)):
        out, bad = links.link_repair(p, text)
        assert bad == [] and f" [PR {n}](https://github.com/{_RL_REPO}/pull/{n})" in out, (out, bad)
    out, bad = links.link_repair(p, "other-org/other-repo PR 46 is green")
    assert bad == [] and out == "[other-org/other-repo PR 46](https://github.com/other-org/other-repo/pull/46) is green"
    assert links.link_repair(p, "some-repo#4 is open")[1] == ["some-repo#4 names no configured repo (links.repos)"]


def test_reflinks_each_pr_of_a_list_is_linked(env):
    from ttp import links
    p = _rl_project(env)
    out, bad = links.link_repair(p, "PRs 46 and 47 are green; PR: 48")
    url = f"https://github.com/{_RL_REPO}/pull/"
    assert bad == [] and out == f"[PRs 46]({url}46) and [47]({url}47) are green; [PR: 48]({url}48)", out
    p.set_config("links.repo", "")
    out, bad = links.link_repair(p, "PRs 46 and 47 are green; PR: 48")
    assert out == "PRs 46 and 47 are green; PR: 48" and bad == [
        "PRs 46 and 47: name its repo (owner/repo PR N)", "PR: 48: name its repo (owner/repo PR N)"], bad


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


def test_reflinks_a_repo_name_ends_before_a_full_stop(env):
    from ttp import links
    p = _rl_project(env)
    out, bad = links.link_repair(p, "Merged into other-org/other-repo. PR 46 is next.")
    assert bad == [] and out == f"Merged into other-org/other-repo. [PR 46](https://github.com/{_RL_REPO}/pull/46) is next."


def test_reflinks_problems_read_the_text_as_written(env):
    from ttp import links
    p = _rl_project(env, repo="")
    p.set_config("links.repos", {"tools": "example-org/tools"})
    out, bad = links.link_repair(p, "tools PR 5 and PR 46")   # the URL written for PR 5 names no repo for PR 46
    assert out == "[tools PR 5](https://github.com/example-org/tools/pull/5) and PR 46", out
    assert bad == ["PR 46: name its repo (owner/repo PR N)"], bad
    text = "PR 46 (https://github.com/example-org/example-repo/pull/46) is green"   # linked already
    assert links.link_repair(p, text) == (text, [])
    url = "(https://github.com/example-org/example-repo/pull/47)"   # a list's unlinked first item is still reported
    for text, first in ((f"PR #6 and #7 {url}", "PR #6 and #7"), (f"PRs 46 and 47 {url}", "PRs 46 and 47")):
        assert links.link_repair(p, text)[1] == [f"{first}: name its repo (owner/repo PR N)"], text
    assert links.link_repair(p, f"see #4 and #5 {url}")[1], "an unlinked first id is reported"
    assert links.link_repair(p, f"PR 47 {url}") == (f"PR 47 {url}", [])
    one = _rl_project(env)   # with one repo the first item stays bare (the link splits the list), so it is reported
    assert links.link_repair(one, f"PRs 46 and 47 {url}")[1] == ["PRs 46 and 47: name its repo (owner/repo PR N)"]


def test_reflinks_a_times_count_is_no_pr(env):
    from ttp import links
    p = _rl_project(env)
    for text in ("Hit the same issue 3 times today.", "closed 1 issue 1 time"):
        assert links.link_repair(p, text) == (text, [])
    assert links.link_repair(p, "PR 3 times out")[0] == f"[PR 3](https://github.com/{_RL_REPO}/pull/3) times out"


def test_reflinks_a_hyphen_word_links_to_the_one_repo_in_view(env):
    from ttp import links
    p = _rl_project(env)
    for text, n in (("the long-running PR 12 is green", 12), ("cherry-pick PR 12 now", 12), ("one-line PR 5 merged", 5),
                    ("example-org/example-repo PR 3, then the long-running PR 12", 12),
                    ("see github.com/example-org/example-repo/pull/3; the long-running PR 12", 12)):
        out, bad = links.link_repair(p, text)
        assert f"(https://github.com/example-org/example-repo/pull/{n})" in out and bad == [], (text, out, bad)
    p.set_config("links.repos", {"example-repo": _RL_REPO, "unset": None})
    out, bad = links.link_repair(p, "the long-running PR 12 is green")
    assert "/pull/12)" in out and bad == [], (out, bad)
    out, bad = links.link_repair(p, "example-org/tool-a PR 5, then example-tool PR 7")
    assert "tool-a/pull/7" not in out and bad == ["PR 7: name its repo (owner/repo PR N)"], (out, bad)


def test_reflinks_an_unknown_repo_word_never_links_to_another_repo(env):
    from ttp import links
    p = _rl_project(env)
    p.set_config("links.repos", {"tool-c": "example-org/tool-c"})
    out, bad = links.link_repair(p, "example-tool PR #9 is green")
    assert out == "example-tool PR #9 is green" and bad == ["PR #9: name its repo (owner/repo PR N)"], (out, bad)
    out, bad = links.link_repair(p, "- example-org/tool-a PR 5\n- tool-b PR 7\n- tool-a PR 9\n- tool-c issue 2")
    assert out == ("- [example-org/tool-a PR 5](https://github.com/example-org/tool-a/pull/5)\n- tool-b PR 7\n"
                   "- tool-a [PR 9](https://github.com/example-org/tool-a/pull/9)\n"
                   "- [tool-c issue 2](https://github.com/example-org/tool-c/issues/2)"), out
    assert bad == ["PR 7: name its repo (owner/repo PR N)"], bad


def test_reflinks_a_reply_links_a_bare_run_id_only_when_it_cites_it(env):
    from ttp import coordinator as coord
    p = _rl_project(env, web="https://example.com/app")
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))
    for rid in (777, 778):
        p.db.x("INSERT INTO runs(id,task,role) VALUES(?,?,?)", (rid, task, "worker"))
    assert coord.apply(p, [{"type": "reply", "chat": "c1", "cites": [777],
                            "text": "run 777 passed, run 778 is older; the boards run 777 W."}], turn=1) == []
    (sent,) = _rl_sent(p)
    assert sent.count("[run 777](") == 1 and "#run=777)" in sent, sent   # cited, but not before a unit
    assert "run 778 is older" in sent and "#run=778" not in sent, sent   # not cited
    assert sent.endswith("the boards run 777 W."), sent
