# Landed-claim tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file.
from __future__ import annotations


def _claim_replay_setup(env, monkeypatch, landed):
    """A project whose repo pushes to a bare origin, and a code task whose branch holds one commit
    (`landed`: that commit is also on the push branch). Returns (p, repo, head)."""
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    _commit(repo, "change.txt", "change\n")
    head = _git_out(repo, "rev-parse", "HEAD")
    if landed:
        _git_out(repo, "push", "-q", "origin", f"{head}:refs/heads/proj")
    return p, repo, head


def _claim_text(style, head=""):
    """A hand-off summary shaped like the replayed one: a landed-claim with a sha, without one, or
    a plain claim word."""
    return {
        "sha": f"Hardening landed at {head[:10]} (4 commits on a base). Checks passed.",
        "head": "Hardening landed (4 commits on a base). Checks passed.",
        "none": "Hardening done; checks passed.",
    }[style]


def _claimcheck_setup(env, monkeypatch, landed=True, running=True):
    """A pushing task, a temporary push branch and a running receipt at the claimed commit or its parent."""
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=landed)
    tid = p.db.add_task("harden the runtime", "s", kind="code", origin="coordinator")
    p.db.update_task(tid, status="pushing", branch="ttp/t1")
    commit = head if running else _git_out(repo, "rev-parse", f"{head}^")
    (p.state / "heartbeat").write_text(json.dumps({
        "pid": os.getpid(), "receipt": {"pid": os.getpid(), "version": "1.2.3", "commit": commit}}))
    return p, repo, head, tid


def _superseded_claim_setup(env, monkeypatch):
    """A landed replacement for an off-branch commit, with the running release at the replacement."""
    from ttp import identity
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    other = env["tmp"] / "other"
    _commit(other, "old.txt", "old\n")
    old = _git_out(other, "rev-parse", "HEAD")
    _git_out(p.root, "fetch", "-q", str(other), f"{old}:refs/heads/old")
    p.db.x("INSERT INTO task_superseded(task, head, sha, ts) VALUES(?,?,?,?)",
           (tid, old, head, time.time()))
    return p, repo, head, old, tid, identity.running(p.state, os.getpid())


def test_a_named_commit_is_landed_and_live_while_its_task_is_still_pushing(env, monkeypatch):
    from ttp import claimcheck
    p, _repo, head, tid = _claimcheck_setup(env, monkeypatch)
    p.set_config("links.repo", "example-org/example-repo")
    for text in (f"Task #{tid}'s fix landed as commit {head[:10]}.",
                 f"Task #{tid}'s fix is now live on 1.2.3 (landed as commit {head[:10]})."):
        assert claimcheck.check(p, text) == (text, [], 0), text
    text = f"Task #{tid}'s fix landed as commit {head[:10]} (other repository 1a2b3c4)."
    assert claimcheck.check(p, text) == (text, [], 0)
    # With no commit named, the existing task-status fallback still applies.
    text = f"Task #{tid}'s fix landed."
    assert claimcheck.check(p, text)[1] == [(text, f"#{tid} is pushing")]
    for text in (f"Task #{tid}'s fix landed as {head[:10]}, but is not live yet.",
                 f"Task #{tid}'s fix landed as {head[:10]} and will be live soon."):
        assert claimcheck.check(p, text) == (text, [], 0), text
    from ttp import coordinator as coord
    coord.apply(p, [{"type": "reply", "text": "The service is live.", "chat": "c1"}], turn=1)
    assert p.db.one("SELECT text FROM messages WHERE direction='out'")["text"] == "The service is live."
    both = f"Task #{tid} is running and commit {head[:10]} is live."
    assert claimcheck.check(p, both)[1] == [(both, f"#{tid} is pushing")]
    coord.apply(p, [{"type": "reply", "text": both, "chat": "c1"}], turn=2)
    false = p.db.one("SELECT text FROM events WHERE kind=?", (claimcheck.KIND,))
    assert false and f"#{tid} is pushing" in false["text"], false


def test_a_named_commit_off_the_push_branch_is_false_even_when_the_task_is_done(env, monkeypatch):
    from ttp import claimcheck
    p, _repo, head, tid = _claimcheck_setup(env, monkeypatch, landed=False)
    p.db.update_task(tid, status="done")
    text = f"Task #{tid}'s fix landed as commit {head[:10]}."
    assert claimcheck.check(p, text) == (
        text, [(text, f"{head[:10]} not on origin/proj")], 0)


def test_a_landed_commit_must_also_be_in_the_running_version_for_a_live_claim(env, monkeypatch):
    from ttp import claimcheck
    p, _repo, head, tid = _claimcheck_setup(env, monkeypatch, running=False)
    landed_text = f"Task #{tid}'s fix landed as commit {head[:10]}."
    assert claimcheck.check(p, landed_text) == (landed_text, [], 0)
    live_text = f"Task #{tid}'s fix is now live on 1.2.3 (commit {head[:10]})."
    assert claimcheck.check(p, live_text) == (
        live_text, [(live_text, f"{head[:10]} not in running 1.2.3")], 0)
    (p.state / "heartbeat").unlink()
    assert claimcheck.check(p, live_text) == (live_text, [], 1)


def test_a_task_landing_record_can_supersede_the_named_commit(env, monkeypatch):
    from ttp import claimcheck
    p, _repo, head, old, tid, _running = _superseded_claim_setup(env, monkeypatch)
    other = env["tmp"] / "other"
    text = f"Task #{tid}'s fix is live on 1.2.3 (landed as commit {old[:10]})."
    assert claimcheck.check(p, text) == (text, [], 0)
    _commit(other, "unrelated.txt", "unrelated\n")
    unrelated = _git_out(other, "rev-parse", "HEAD")
    _git_out(p.root, "fetch", "-q", str(other), f"{unrelated}:refs/heads/unrelated")
    text = f"Task #{tid}'s fix landed as commit {unrelated[:10]}."
    assert claimcheck.check(p, text)[1] == [(
        text, f"{unrelated[:10]} not on origin/proj")]


def test_prerun_uses_the_superseding_commit_before_deciding_to_fetch(env, monkeypatch):
    from ttp import claimcheck, pushclaim
    p, _repo, _head, old, _tid, _running = _superseded_claim_setup(env, monkeypatch)
    fetches = []
    monkeypatch.setattr(pushclaim, "_fetch_cached", lambda *a: fetches.append(a) or "")
    text = f"Commit {old[:10]} landed."
    act = {"type": "reply", "text": text}
    fetched = claimcheck.prerun(p, [act])
    assert fetches == [] and fetched is None and "_fetched" not in act
    with p.db.tx():
        assert claimcheck.check(p, text, fetched=fetched) == (text, [], 0)


def test_an_unknown_superseding_commit_makes_a_reverted_alternative_unverified(env, monkeypatch):
    from ttp import claimcheck, pushclaim
    p, repo, head, old, _tid, running = _superseded_claim_setup(env, monkeypatch)
    monkeypatch.setattr(pushclaim, "_in_running",
                        lambda _repo, sha, _known: head if sha == old else None)
    text = f"Commit {old[:10]} is live."
    assert claimcheck.check(p, text)[1:] == ([], 1)
    assert pushclaim.reply_footer(p, text, repo, running) == (
        text + f"\n\nUnverified: {old[:10]} not checked")


def test_a_reverted_commit_is_false_for_a_live_claim_naming_its_revert(env, monkeypatch):
    from ttp import claimcheck
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    _git_out(repo, "revert", "--no-edit", head)
    tip = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:proj")
    (p.state / "heartbeat").write_text(json.dumps({
        "pid": os.getpid(), "receipt": {"pid": os.getpid(), "version": "1.2.3", "commit": tip}}))
    text = f"Task #{tid}'s fix is now live on 1.2.3 (commit {head[:10]})."
    assert claimcheck.check(p, text) == (
        text, [(text, f"{head[:10]} reverted by {tip[:10]}, not in running 1.2.3")], 0)


def test_a_remote_landing_is_refreshed_before_a_named_commit_is_judged(env, monkeypatch):
    from ttp import claimcheck, coordinator as coord, pushclaim
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    p.set_config("links.repo", "example-org/example-repo")
    _commit(repo, "remote.txt", "remote\n")
    remote = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:proj")
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", head)
    assert _git_out(repo, "rev-parse", "origin/proj") != remote
    text = f"Task #{tid}'s fix landed as commit {remote[:10]}."
    assert claimcheck.check(p, text) == (text, [], 0)
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", head)
    act = {"type": "reply", "text": text}
    acts = [act, {"type": "notify", "text": text}, {"type": "noop", "why": "no model prefetch evidence"}]
    fetched = claimcheck.prerun(p, acts)   # before the finish transaction
    assert all("_fetched" not in a for a in acts)
    with p.db.tx():
        coord.apply(p, [act], fetched=fetched)
    assert p.db.one("SELECT text FROM messages WHERE direction='out'")
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (claimcheck.KIND,))
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", head)
    monkeypatch.setattr(pushclaim, "_fetch_cached", lambda *a: "")
    fetched = claimcheck.prerun(p, [act])   # its fetch fails: the stale local ref cannot call the landing false
    assert fetched == ""
    with p.db.tx():
        assert claimcheck.check(p, text, fetched=fetched) == (text, [], 1)


def test_a_model_fetched_key_cannot_supply_prefetch_evidence(env, monkeypatch):
    """Only prerun's return feeds apply: an action's own `_fetched` string is ignored."""
    from ttp import claimcheck, coordinator as coord
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    p.set_config("links.repo", "example-org/example-repo")
    text = f"Task #{tid}'s fix landed as commit {head[:10]}."
    act = {"type": "reply", "text": text, "chat": "c1", "_fetched": head}
    assert claimcheck.prerun(p, [act]) is None   # the named commit is already on the local ref
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", f"{head}^")
    with p.db.tx():
        coord.apply(p, [act])
    assert p.db.one("SELECT text FROM messages WHERE direction='out'")
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (claimcheck.KIND,))


def test_a_tracking_ref_that_moves_after_the_prefetch_is_unverified(env, monkeypatch):
    from ttp import claimcheck
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    _commit(repo, "remote.txt", "remote\n")
    remote = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:proj")
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", head)
    text = f"Task #{tid}'s fix landed as commit {remote[:10]}."
    fetched = claimcheck.prerun(p, [{"type": "reply", "text": text}])
    assert fetched == remote
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", head)
    with p.db.tx():
        assert claimcheck.check(p, text, fetched=fetched) == (text, [], 1)


def test_a_named_landed_commit_without_a_push_branch_is_unverified(env, monkeypatch):
    from ttp import claimcheck
    p, _repo, head, tid = _claimcheck_setup(env, monkeypatch, landed=False)
    p.set_config("delivery.push_branch", "")
    text = f"Task #{tid}'s fix landed as commit {head[:10]}."
    assert claimcheck.check(p, text) == (text, [], 1)


def test_the_adjective_live_before_a_task_id_keeps_the_claim_about_it_checked(env, monkeypatch):
    from ttp import claimcheck
    p, _repo, _head, tid = _claimcheck_setup(env, monkeypatch)
    for status, text in (("running", f"The live run task #{tid} landed."),
                         ("done", f"On the live host task #{tid} is running.")):
        p.db.update_task(tid, status=status)
        assert claimcheck._bound(text) == [("task", tid, "done" if status == "running" else "run")], text
        assert len(claimcheck.check(p, text)[1]) == 1, text


def test_the_reply_footer_and_the_claim_check_judge_a_commit_alike(env, monkeypatch):
    from ttp import claimcheck, identity, pushclaim
    p, repo, head, old, tid, running = _superseded_claim_setup(env, monkeypatch)
    for text in (f"Task #{tid}'s fix is live on 1.2.3 (commit {old[:10]}).", f"Task #{tid}'s fix landed as {old[:10]}."):
        assert claimcheck.check(p, text) == (text, [], 0), text
        assert pushclaim.reply_footer(p, text, p.root, running) == text, text
    _git_out(repo, "revert", "--no-edit", head)
    tip = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:proj")
    _git_out(repo, "fetch", "-q", "origin")
    for text, running in ((f"Task #{tid}'s fix is live on 1.2.3 (commit {head[:10]}).", {"version": "1.2.3", "commit": tip}),
                          (f"Task #{tid}'s fix landed as {head[:10]}.", None)):
        (p.state / "heartbeat").write_text(json.dumps({"pid": os.getpid(), "receipt": {"pid": os.getpid(), **(running or {})}}))
        footer = pushclaim.reply_footer(p, text, p.root, running)[len(text):]
        assert footer.startswith(f"\n\nUnverified: {head[:10]} reverted by {tip[:10]}, not "), (text, footer)
        assert claimcheck.check(p, text)[1] == [(text, footer[len("\n\nUnverified: "):])], text


def test_a_text_naming_several_off_branch_commits_fetches_the_push_branch_once(env, monkeypatch):
    from ttp import claimcheck, landed, pushclaim
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch, landed=False)
    shas = [head]
    for k in range(2):
        _commit(repo, f"more{k}.txt", "more\n")
        shas.append(_git_out(repo, "rev-parse", "HEAD"))
    fetches, net, tip = [], pushclaim._net, landed._tip
    monkeypatch.setattr(pushclaim, "_net", lambda r, c, *a, **k: fetches.append(a[0]) or net(r, c, *a, **k))
    monkeypatch.setattr(landed, "_tip", lambda r, onto, fetch: fetches.append("landed") if fetch else tip(r, onto, fetch))
    text = " ".join(f"Task #{tid}'s part {k} landed as commit {sha[:10]}." for k, sha in enumerate(shas))
    assert len(claimcheck.check(p, text)[1]) == 3
    assert fetches == ["fetch"]
    monkeypatch.setattr(pushclaim, "_fetch_cached", lambda *a: "")
    assert claimcheck.check(p, text)[1:] == ([], 3), "a fetch that cannot run is unverified, never false"
    with p.db.tx():   # the daemon's finish round: no fetch under the write lock, prerun's stands in
        assert claimcheck.check(p, text)[1:] == ([], 3), "no fetch before the transaction: unverified"
        tracking = _git_out(repo, "rev-parse", "origin/proj")
        got = claimcheck.check(p, text, fetched=tracking)[1]
        footer = pushclaim.reply_footer(p, text, p.root)[len(text) + len("\n\nUnverified: "):]
    assert [why for _s, why in got] == footer.split(", ") == [f"{sha[:10]} not on origin/proj" for sha in shas]


def test_prerun_fetches_only_for_a_commit_claim_the_local_ref_lacks_and_within_a_budget(env, monkeypatch):
    from ttp import claimcheck, pushclaim
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    _commit(repo, "off.txt", "off\n")
    off = _git_out(repo, "rev-parse", "HEAD")
    budgets = []
    monkeypatch.setattr(pushclaim, "_fetch_cached",
                        lambda _r, _remote, _ref, cache: budgets.append(cache.get(pushclaim.Budget.KEY)) or "")
    for text in (f"See commit {off[:10]} for the diff.", f"Task #{tid}'s fix landed as {head[:10]}."):
        claimcheck.prerun(p, [{"type": "reply", "text": text}])
    assert budgets == [], "no claim, or a commit the local ref holds: no fetch"
    claimcheck.prerun(p, [{"type": "reply", "text": f"Task #{tid}'s fix landed as {off[:10]}."},
                          {"type": "notify", "text": f"Commit {off[:10]} landed."}])
    assert len(budgets) == 1 and isinstance(budgets[0], pushclaim.Budget)


def test_a_landed_and_live_line_under_another_repository_s_release_is_judged_on_the_push_branch(env, monkeypatch):
    from ttp import claimcheck, identity, pushclaim
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    (p.state / "heartbeat").write_text(json.dumps({"pid": os.getpid(), "receipt": {
        "pid": os.getpid(), "version": "9.9.9", "commit": "0123456789abcdef0123456789abcdef01234567"}}))
    running = identity.running(p.state, os.getpid())
    text = f"Task #{tid}'s fix landed and is live as {head[:10]}."
    assert claimcheck.check(p, text) == (text, [], 0)
    assert pushclaim.reply_footer(p, text, p.root, running) == text
    _commit(repo, "off.txt", "off\n")
    off = _git_out(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(pushclaim, "_fetch_cached", lambda *a: _git_out(repo, "rev-parse", "origin/proj"))
    for verb in ("landed", "deployed", "pushed", "merged"):
        text = f"Task #{tid}'s fix {verb} and is live as {off[:10]}."
        assert len(claimcheck.check(p, text)[1]) == 1
        assert pushclaim.reply_footer(p, text, p.root, running) == (
            text + f"\n\nUnverified: {off[:10]} not on origin/proj")
    live_only = f"Task #{tid}'s fix is live as {off[:10]}."
    assert claimcheck.check(p, live_only) == (live_only, [], 0)


def test_a_summary_claiming_a_landing_the_push_branch_lacks_reads_not_landed(env, monkeypatch):
    """Replay of a hand-off that says its change landed while nothing was pushed: the stored text
    reads 'not landed' naming the push branch, and the task goes to its review, not failed."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    tid = p.db.add_task("harden the runtime", "s", kind="code", origin="coordinator")
    p.db.update_task(tid, status="running", branch="ttp/t1")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": _claim_text("sha", head)}))
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    res = json.loads(p.db.task(tid)["result"])
    assert "not landed" in res["summary"] and f"{head[:12]} is not on origin/proj" in res["summary"], res
    assert "landed at" not in res["summary"]
    # the false word costs the run nothing beyond the correction: its work goes on as usual
    assert p.db.task(tid)["status"] == "done", p.db.task(tid)["status"]
    assert not p.db.q("SELECT id FROM events WHERE kind='task_failed' AND task=?", (tid,))


def test_a_summary_claim_whose_commit_is_on_the_push_branch_stays_landed(env, monkeypatch):
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    from ttp import pushclaim
    text = _claim_text("sha", head)
    assert pushclaim.correct_landed_claims(p, text, p.root) == text


def test_a_claim_naming_no_sha_is_checked_against_the_task_head(env, monkeypatch):
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    from ttp import pushclaim
    fixed = pushclaim.correct_landed_claims(p, _claim_text("head"), p.root, head)
    assert "not landed" in fixed and head[:12] in fixed and "origin/proj" in fixed, fixed
    _git_out(repo, "push", "-q", "origin", f"{head}:refs/heads/proj")   # the landing makes the claim true
    assert "not landed" not in pushclaim.correct_landed_claims(p, _claim_text("head"), p.root, head)


def test_a_claim_this_project_cannot_check_is_marked_unverified(env, monkeypatch):
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    p.set_config("delivery.push_branch", "")
    from ttp import pushclaim
    fixed = pushclaim.correct_landed_claims(p, _claim_text("sha", head), p.root, head)
    assert "(unverified)" in fixed and "not landed" not in fixed, fixed


def test_a_receipt_holds_a_claim_only_when_it_holds_its_commit(env, monkeypatch):
    """A claim naming no sha stands only when a push receipt holds the task head; a receipt for
    another commit does not make the claim true."""
    from ttp import landed, pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    monkeypatch.setattr(landed, "recorded", lambda *a: (["f" * 40],))
    fixed = pushclaim.correct_landed_claims(p, _claim_text("head"), p.root, head, tid=7)
    assert "not landed" in fixed, fixed
    monkeypatch.setattr(landed, "recorded", lambda *a: ([head],))
    assert "not landed" not in pushclaim.correct_landed_claims(p, _claim_text("head"), p.root, head, tid=7)


def test_a_push_of_something_else_is_no_landing_claim(env, monkeypatch):
    """A push verb whose subject is not the run's own work ("pushed the logs to a folder",
    "pushed everything to a cache", "it was pushed to the cache") is no claim of a landing, and
    neither is a push or merge naming another destination: those sentences stay as written, a
    sha-less claim being checked only against the push branch it names or a plain 'landed'."""
    from ttp import pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    for text in ("pushed the log files to the results folder.",
                 "pushed everything to the results folder.",
                 "it was pushed to the artifacts cache.",
                 "Pushed the fix to my branch for review.",
                 "Merged main into the work branch and reran the tests.",
                 "Pushed branch ttp/t12-x and opened a draft PR.",
                 "The change landed in the upstream repository.",
                 "The change landed onto my/repo."):
        assert pushclaim.correct_landed_claims(p, text, p.root, head) == text, text


def test_a_plain_landed_sentence_that_names_no_destination_is_checked(env, monkeypatch):
    """A plain 'landed' sentence whose remainder merely mentions a report, a 'main'-prefixed word, a
    count, a file path, 'and/or', 'forked' or 'the branch' names no other destination, so the claim
    is checked against the task head and corrected when nothing landed."""
    from ttp import pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    for text in ("The change landed and the report is attached.",
                 "The change landed, mainly in the parser.",
                 "The change landed and maintains the old API.",
                 "The change landed: smoke 682/682 passed.",
                 "The change landed in plugins/tt-project/runtime/ttp/pushclaim.py.",
                 "The fix landed and/or was deployed.",
                 "The fix landed in the forked worktree.",
                 "The fix landed on the branch."):
        fixed = pushclaim.correct_landed_claims(p, text, p.root, head)
        assert "not landed" in fixed and head[:12] in fixed, (text, fixed)


def test_a_landed_claim_s_sentence_ends_at_its_nearest_stop(env, monkeypatch):
    """The next sentence's words (a branch, a PR, an upstream note) never change the claim's
    destination: each plain claim is checked against the task head."""
    from ttp import pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    for text in ("The fix landed. Next: rebase on main.",
                 "The fix landed. I opened a PR for the docs.",
                 "The fix landed\nSee the upstream note later."):
        fixed = pushclaim.correct_landed_claims(p, text, p.root, head)
        assert "not landed" in fixed and head[:12] in fixed, (text, fixed)


def test_a_claim_naming_a_sha_this_repo_does_not_have_stays_as_written(env, monkeypatch):
    """A sentence naming a sha the sha-phrase parse drops (a sha this repository does not hold)
    is no sha-less claim checked against the task head: the claim is about another repository's
    commit, which no check here can read, so the sentence stays as written."""
    from ttp import pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    for text in ("Sent the fix to the push queue; it landed as 1a2b3c4.",
                 "The fix landed as 1a2b3c4 and the checks passed."):
        assert pushclaim.correct_landed_claims(p, text, p.root, head) == text, text


def test_the_foreign_sha_rule_follows_the_one_sha_phrase_parse(env, monkeypatch):
    """The sha a sentence names is read by the one sha-phrase parse, so its case,
    negation and word rules hold here too: an uppercase foreign sha leaves the claim as written; a
    negated phrase ('never pushed as <sha>') or an all-hex word ('defaced') names no commit, so the
    sentence's bare claim is still checked against the task head."""
    from ttp import pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    text = "The fix landed as 1A2B3C4 and the checks passed."
    assert pushclaim.correct_landed_claims(p, text, p.root, head) == text
    for text in ("The change landed; the draft was never pushed as 1a2b3c4.",
                 "The fix landed as defaced."):
        fixed = pushclaim.correct_landed_claims(p, text, p.root, head)
        assert "not landed" in fixed and head[:12] in fixed, (text, fixed)


def test_a_sha_less_claim_naming_the_push_branch_is_checked(env, monkeypatch):
    """A sha-less claim whose sentence names the push branch is checked against the task head even
    when its verb is a push or a merge: the correction still reads 'not landed' when the branch
    does not hold the head."""
    from ttp import pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    for text in ("The change landed on the push branch.",
                 "Pushed the fix to the push branch.",
                 "Merged the change into origin/proj."):
        fixed = pushclaim.correct_landed_claims(p, text, p.root, head)
        assert "not landed" in fixed and head[:12] in fixed, (text, fixed)


def _in_flight_finish(env, monkeypatch, handoff_status: str):
    """The daemon's finish of a hand-off (`handoff_status`) claiming 'landed at <head>' while its
    run's detached push is still running. Returns (task, result, head)."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    from ttp import push
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    tid = p.db.add_task("harden the runtime", "s", kind="code", origin="coordinator")
    p.db.update_task(tid, status="running", branch="ttp/t1")
    (p.state / push.DETACHED).mkdir(parents=True, exist_ok=True)
    (p.state / push.DETACHED / f"t{tid}-x.json").write_text(json.dumps(
        {"run": 9, "status": "running", "target": "origin/proj", "head": head}))
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(
        {"status": handoff_status, "summary": f"Hardening landed at {head[:10]}."}))
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    task = p.db.task(tid)
    return task, json.loads(task["result"]), head


def test_a_hand_off_with_a_push_still_in_flight_is_not_locally_corrected(env, monkeypatch, tmp_path):
    """A hand-off whose run started a push that is still running is settled by the remote check:
    the local landed-claim check must not write 'not landed' about a push that has not happened
    yet, into the pushing record that the remote check then verifies."""
    task, res, head = _in_flight_finish(env, monkeypatch, "done")
    assert task["status"] == "pushing", (task["status"], res)   # its push is checked on the remote
    assert res["summary"] == f"Hardening landed at {head[:10]}.", res   # as written, not 'not landed'


@pytest.mark.parametrize("handoff_status", ["blocked", "failed", "needs_review"])
def test_a_hand_off_not_deferred_to_the_remote_check_is_corrected_despite_a_push_in_flight(
        env, monkeypatch, handoff_status):
    """Only a hand-off the remote check will settle skips the local correction. A blocked,
    failed or approval-needing one is never deferred, so its false 'landed at <sha>' still
    reads 'not landed'."""
    task, res, head = _in_flight_finish(env, monkeypatch, handoff_status)
    assert task["status"] != "pushing", task["status"]
    assert "not landed" in res["summary"] and head[:12] in res["summary"], res


def test_a_text_claim_the_local_check_cannot_settle_is_corrected_by_the_remote_check(env, monkeypatch, tmp_path):
    """Replay of a code task whose hand-off claims a push that never happened: the local check
    cannot read the branch, so the claim waits for the remote one; when the remote says the push is
    missing the text is corrected and the task goes to its normal review, never failed for it."""
    from ttp import daemon as dmod, landed, pushclaim
    p, d, tid, path, head, _ = _claim_setup(env, monkeypatch, tmp_path,
                                             {"status": "done", "summary": "pushed {head} to origin/proj"})
    monkeypatch.setattr(landed, "check", lambda *a, **k: (landed.CANNOT, "cannot read the ref"))
    _settle_probe(d, tid)
    task = p.db.task(tid)
    assert task["status"] == "pushing", (task["status"], task["result"])
    assert "(unverified)" in json.loads(task["result"])["summary"]   # never a plain 'pushed'
    d.verify_pushes()
    task = p.db.task(tid)
    res = json.loads(task["result"])
    assert task["status"] not in ("failed", "pushing"), (task["status"], res)
    assert "not landed" in res["summary"] and head[:12] in res["summary"], res
    assert not p.db.q("SELECT id FROM events WHERE kind='task_failed' AND task=?", (tid,))
    assert "not landed" in _digest_result(p, tid)


def _digest_result(p, tid):
    """The task's stored summary as the digest reads it."""
    return json.loads(p.db.task(tid)["result"])["summary"]


def test_a_landing_the_tracking_ref_lags_is_refreshed_before_not_landed(env, monkeypatch):
    """Replay of a hand-off whose push another route landed: the local tracking ref still lags
    behind the remote, and the landing is real. The claim is refreshed from the remote before it
    is called 'not landed', so the stored summary keeps the landing as a landing."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    old = _git_out(repo, "rev-parse", "refs/remotes/origin/proj")
    _commit(repo, "change.txt", "change\n")
    head = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", f"{head}:refs/heads/proj")
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", old)   # the tracking ref lags the push
    tid = p.db.add_task("harden the runtime", "s", kind="code", origin="coordinator")
    p.db.update_task(tid, status="running", branch="ttp/t1")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done",
        "summary": f"Hardening landed at {head[:10]}.",
        "push": [{"branch": "origin/proj", "head": head}]}))
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    res = json.loads(p.db.task(tid)["result"])
    assert "not landed" not in res["summary"], res["summary"]


def test_a_refresh_that_cannot_run_marks_the_claim_unverified(env, monkeypatch):
    """A claim the local ref cannot confirm is refreshed from the remote; a refresh that cannot
    run leaves the claim marked '(unverified)', never 'not landed' on the stale local ref."""
    from ttp import pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    _git_out(repo, "remote", "set-url", "origin", str(env["tmp"] / "gone.git"))
    fixed = pushclaim.correct_landed_claims(p, _claim_text("sha", head), p.root)
    assert "(unverified)" in fixed and "not landed" not in fixed, fixed


def test_a_remote_confirmed_hand_off_keeps_its_landed_claim(env, monkeypatch):
    """A hand-off the remote check already confirmed is left as written: its verdict outranks the
    local tracking ref, which may lag the pushes it confirmed."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    _commit(repo, "change.txt", "change\n")
    head = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", f"{head}:refs/heads/proj")
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", _git_out(repo, "rev-parse", "HEAD~1"))
    tid = p.db.add_task("harden the runtime", "s", kind="code", origin="coordinator")
    p.db.update_task(tid, status="running", branch="ttp/t1")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done",
        "summary": f"Hardening landed at {head[:10]}."}))
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir,
                                  push_verified=True)
    res = json.loads(p.db.task(tid)["result"])
    assert "not landed" not in res["summary"] and head[:10] in res["summary"], res["summary"]


def _daemon_finish(env, monkeypatch, fetchable: bool):
    """The daemon's real finish of a hand-off that claims a landing that never happened: the claim's
    one refresh fetch runs in the pre-transaction prefetch (_prefetch_lint), so inside the finish
    transaction the check only reads the fetched ref. Returns (project, result)."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    monkeypatch.setenv("TTP_TX_GUARD", "1")   # a fetch left inside the transaction is refused
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    if not fetchable:
        _git_out(repo, "remote", "set-url", "origin", str(env["tmp"] / "gone.git"))
    tid = p.db.add_task("harden the runtime", "s", kind="code", origin="coordinator")
    p.db.update_task(tid, status="running", branch="ttp/t1")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    handoff = {"status": "done", "summary": _claim_text("sha", head)}
    (run_dir / "result.json").write_text(json.dumps(handoff))
    d = Daemon(p.base)
    d._prefetch_lint(tid, handoff, run_dir)   # the daemon asks before the transaction opens
    with d._finish_tx(tid):
        d._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    return p, json.loads(p.db.task(tid)["result"])


def test_the_daemon_s_finish_transaction_corrects_a_false_landed_claim(env, monkeypatch):
    """Replay of the daemon's finish path under the transaction guard: the claim's refresh fetch
    runs before the write transaction opens, so a hand-off claiming a landing that never happened
    still reads 'not landed' once the finish is recorded."""
    p, res = _daemon_finish(env, monkeypatch, fetchable=True)
    assert "not landed" in res["summary"] and "landed at" not in res["summary"], res["summary"]


def test_the_daemon_s_finish_transaction_marks_a_claim_it_cannot_check(env, monkeypatch):
    """The same finish with a push branch that cannot be fetched: the claim is marked
    '(unverified)', never left reading a plain 'landed'."""
    p, res = _daemon_finish(env, monkeypatch, fetchable=False)
    assert "(unverified)" in res["summary"] and "not landed" not in res["summary"], res["summary"]


# The reply footer: a coordinator reply, notify or ask goes out exactly as written;
# when it says 'live' or 'landed', each commit it names is checked once, and those that fail add
# one 'Unverified: ...' footer line at the end. No inline tags, no sentence parsing.

_REPLY_4368 = (
    "The check you asked for is live: commit {sha}, running here in ttp 0.1.1. "
    "Every 'live' or 'landed' line, mine included, must now name its commit. Before a "
    "message goes out, the reply path checks that the commit is in the running version. "
    "A line that fails is marked unverified instead of being sent as fact.\n\n"
    "One gap on a held machine: our own machine-reach check still tried an ssh to it "
    "despite the hold. The fix is queued at top priority. I'll tell you when it is live. "
    "Nothing for you to do.")


def _footer(p, text, running):
    """reply_footer of `text`, asserting the message itself comes back byte-exact."""
    from ttp import pushclaim
    out = pushclaim.reply_footer(p, text, p.root, running)
    assert out.startswith(text), (out, text)
    return out


def _side(repo, head, name="side"):
    """A commit off `head` that neither the running release nor the push branch holds."""
    _commit(repo, f"{name}.txt", f"{name}\n")
    side = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "reset", "-q", "--hard", head)
    return side


def test_true_live_replies_go_out_byte_identical(env, monkeypatch):
    """Replayed replies: every commit they name is in the
    running release, so each goes out exactly as written, with no footer."""
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    text = _REPLY_4368.format(sha=head)
    assert _footer(p, text, {"version": "0.1.1", "commit": head}) == text
    shas = []
    for name in ("box-order", "reply-crash", "held-machine"):
        _commit(repo, f"{name}.txt", f"{name}\n")
        shas.append(_git_out(repo, "rev-parse", "HEAD"))
    running = {"version": "0.1.1", "commit": shas[-1]}
    for sha, name in zip(shas, ("box-order", "reply-crash", "held-machine")):
        text = f"The {name} fix is live in the running release 0.1.1 ({shas[-1]}), commit {sha[:10]}."
        assert _footer(p, text, running) == text


def test_a_live_reply_naming_a_commit_the_running_release_lacks_gets_one_footer(env, monkeypatch):
    """A live line naming a side commit: the body stays byte-identical and one footer names the side commit;
    two failing commits share that one line."""
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    side, other = _side(repo, head), _side(repo, head, "other")
    running = {"version": "0.2.1550", "commit": head}
    text = f"The fix is live in 0.2.1550 ({head[:12]}). Next: commit {side[:10]} waits for its review."
    assert _footer(p, text, running) == f"{text}\n\nUnverified: {side[:10]} not in running 0.2.1550"
    text = f"Both are live: {side[:10]} and {other[:10]} (and {side[:10]} again)."
    out = _footer(p, text, running)
    assert out == (f"{text}\n\nUnverified: {side[:10]} not in running 0.2.1550, "
                   f"{other[:10]} not in running 0.2.1550"), out
    assert out.count("Unverified:") == 1


def test_a_commit_the_check_cannot_run_on_reads_not_checked(env, monkeypatch):
    """A named commit the running-release check cannot settle reads 'not checked'; a running
    commit this repository does not hold (another project's) checks nothing."""
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    text = f"The fix is live (commit {head[:10]})."
    assert _footer(p, text, None) == f"{text}\n\nUnverified: {head[:10]} not checked"
    assert _footer(p, text, {"version": "0.1.1", "commit": "f1d0" * 10}) == text
    # a sha this repository does not hold is another repository's commit: not checked here
    assert _footer(p, "The fix is live (commit 9aa4c1f88ea7).", {"commit": head}) == \
        "The fix is live (commit 9aa4c1f88ea7)."


def test_a_commit_named_by_a_prefix_without_a_letter_is_never_checked(env, monkeypatch):
    """A 10-character prefix of digits only (about 1 in 110 commits) reads as no commit, so the tests'
    commit helper re-dates such a commit until its prefix is checked."""
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    tree = _git_out(repo, "rev-parse", "HEAD^{tree}")
    for n in range(100_000):   # re-dated per try until the prefix has no letter
        env_dates = {**os.environ, "GIT_AUTHOR_DATE": f"{1_700_000_000 + n} +0000",
                     "GIT_COMMITTER_DATE": f"{1_700_000_000 + n} +0000"}
        bare = subprocess.run(["git", "-C", str(repo), "commit-tree", tree, "-p", head, "-m", "x"],
                              capture_output=True, text=True, check=True, env=env_dates).stdout.strip()
        if bare[:10].isdigit():
            break
    _git_out(repo, "reset", "-q", "--hard", bare)
    text = f"The fix is live (commit {bare[:10]})."
    assert _footer(p, text, None) == text   # the claim check does not see a commit in it
    assert _sha_like(repo) != bare
    text = f"The fix is live (commit {_git_out(repo, 'rev-parse', 'HEAD')[:10]})."
    assert _footer(p, text, None).endswith("not checked")


def test_a_message_with_no_live_or_landed_word_is_never_checked(env, monkeypatch):
    """No live/landed word: nothing is checked, even a commit the running release lacks; a
    negated word is no claim either."""
    from ttp import claimcheck
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    side = _side(repo, head)
    running = {"version": "0.1.1", "commit": head}
    for text in (f"Commit {side[:10]} waits for its review.",
                 f"The fix ({side[:10]}) is not live yet.",
                 f"The fix ({side[:10]}) is not deployed yet.",
                 f"It will be live after the restart ({side[:10]}).",
                 f"Commit {side[:10]} should be live soon.",
                 f"If commit {side[:10]} is live, restart it.",
                 "The project's GLM code route is back on since 10:30 PST."):
        assert _footer(p, text, running) == text, text
        assert claimcheck.check(p, text) == (text, [], 0), text


def test_a_landed_reply_is_checked_against_the_push_branch(env, monkeypatch):
    """With only a 'landed' word, each named commit is checked on the push branch's local ref (no
    fetch); a project with no push branch checks nothing."""
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    off = _side(repo, head, "off")
    assert _footer(p, f"Hardening landed at {head[:10]}.", None) == f"Hardening landed at {head[:10]}."
    text = f"Hardening landed at {off[:10]}."
    assert _footer(p, text, None) == f"{text}\n\nUnverified: {off[:10]} not on origin/proj"
    q = make(env)
    assert _footer(q, "The change landed.", None) == "The change landed."


def test_a_coordinator_reply_and_ask_carry_the_footer_and_never_an_inline_tag(env, monkeypatch):
    """The send path: a reply and an ask go out as written plus at most one footer line, which
    also counts a failed `claims` item; a reply with nothing to flag goes out unchanged."""
    from ttp import claimcheck, coordinator as coord
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    p.set_config("links.repo", "example-org/example-repo")
    side = _side(repo, head)
    receipt = {"pid": os.getpid(), "commit": head, "version": "0.1.1"}
    (p.state / "heartbeat").write_text(json.dumps({"pid": os.getpid(), "receipt": receipt}))
    text = f"The fix is live (commit {side[:10]})."
    linked = text.replace(side[:10], f"[{side[:10]}](https://github.com/example-org/example-repo/commit/{side[:10]})")
    acts = [{"type": "reply", "chat": "c1", "text": text,
             "claims": [{"text": "the fix is live", "expect": "false"}]}]
    claimcheck.prerun(p, acts)   # the daemon runs the probes before the batch
    coord.apply(p, acts)
    (sent,) = p.db.q("SELECT text FROM messages WHERE direction='out' AND kind='reply'")
    assert sent["text"] == (f"{linked}\n\nUnverified: 1 status claim did not hold, "
                            f"{side[:10]} not in running 0.1.1"), sent["text"]
    coord.apply(p, [{"type": "ask_user", "text": f"{text} May I close the task?", "blocking": "spend",
                     "recommendation": "yes"}])
    ask = p.db.one("SELECT text FROM messages WHERE kind='ask'")["text"]
    assert ask.startswith(f"{linked} May I close the task?"), ask
    assert ask.endswith(f"\n\nUnverified: {side[:10]} not in running 0.1.1") and ask.count("Unverified:") == 1, ask
    coord.apply(p, [{"type": "reply", "chat": "c1", "text": "I'll tell you when the fix is live here."}])
    last = p.db.q("SELECT text FROM messages WHERE direction='out' AND kind='reply' ORDER BY id DESC LIMIT 1")
    assert last[0]["text"] == "I'll tell you when the fix is live here.", last


def _reverted_setup(env, monkeypatch):
    """A push branch holding X (lines a file did not have) and then R, git's revert of X.
    Returns (p, repo, x, r)."""
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    _commit(repo, "fix.txt", "".join(f"the fix, line {i}\n" for i in range(4)))
    x = _git_out(repo, "rev-parse", "HEAD")
    _commit(repo, "other.txt", "unrelated\n")
    _git_out(repo, "revert", "--no-edit", x)
    r = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    return p, repo, x, r


def test_a_commit_a_later_revert_took_out_is_neither_landed_nor_live(env, monkeypatch):
    """An ancestor whose change a later revert took out reads not landed, naming the revert,
    and a live line naming it gets one footer item 'reverted by <R>, not in running'; a plain ancestor
    stays landed and a commit off the branch is not."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.reverted_by(repo, x, tip) == r
    assert not landed.on_branch(repo, x, tip)
    assert landed.check(p, repo, x, fetch=False) == (landed.NOT_YET, f"{x[:10]} reverted by {r[:10]} on origin/proj")
    other = _git_out(repo, "rev-parse", "HEAD~1")
    assert landed.check(p, repo, other, fetch=False)[0] == 0, "a plain ancestor is landed"
    off = _side(repo, tip, "off")
    assert landed.check(p, repo, off, fetch=False)[0] == landed.NOT_YET, "a non-ancestor is not"
    text = f"The fix is live in 0.2.9 (commit {x[:10]})."
    assert _footer(p, text, {"version": "0.2.9", "commit": tip}) == \
        f"{text}\n\nUnverified: {x[:10]} reverted by {r[:10]}, not in running 0.2.9"
    text = f"The fix landed at {x[:10]}."
    assert _footer(p, text, None) == f"{text}\n\nUnverified: {x[:10]} reverted by {r[:10]}, not on origin/proj"


def test_a_reverted_change_applied_again_reads_landed_again(env, monkeypatch):
    """Reverting the revert puts X's change back: X is landed and live again."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    _git_out(repo, "revert", "--no-edit", r)
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.reverted_by(repo, x, tip) == "" and landed.on_branch(repo, x, tip)
    assert landed.check(p, repo, x, fetch=False)[0] == 0
    text = f"The fix is live (commit {x[:10]})."
    assert _footer(p, text, {"version": "0.2.9", "commit": tip}) == text


def test_a_later_edit_of_the_same_lines_with_no_revert_keeps_a_commit_landed(env, monkeypatch):
    """A later commit rewrote X's lines but no revert names X: ancestry's answer stands."""
    from ttp import landed
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=True)
    _commit(repo, "fix.txt", "first\n")
    x = _git_out(repo, "rev-parse", "HEAD")
    _commit(repo, "fix.txt", "rewritten\n")
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.reverted_by(repo, x, tip) == "" and landed.check(p, repo, x, fetch=False)[0] == 0


def test_an_unresolvable_reverts_range_poisons_no_landed_check_at_its_tip(env, monkeypatch):
    """A "Reverts A..B" whose range this repo cannot resolve (shas a rewrite, another fork or a typo left
    behind) names no commit we can know: an untouched ancestor stays landed, and a real revert elsewhere in
    the same history still reads as reverted."""
    from ttp import landed
    p, repo, a = _claim_replay_setup(env, monkeypatch, landed=True)
    _commit(repo, "one.txt", "one\n")
    one = _git_out(repo, "rev-parse", "HEAD")
    _commit(repo, "two.txt", "two\n")
    two = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "revert", "--no-edit", one)   # a real revert elsewhere in the same history
    rev = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "commit", "--allow-empty", "-qm", "Reverts deadbeef1..deadbeef2")
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.holds(repo, two, tip) is True, "nothing reverts 'two', whatever the tip's other messages"
    assert landed.reverted_by(repo, two, tip) == ""
    assert landed.reverted_by(repo, one, tip) == rev
    assert landed.check(p, repo, two, fetch=False)[0] == 0
    assert landed.check(p, repo, one, fetch=False)[0] == landed.NOT_YET


def test_a_push_queue_range_revert_takes_out_each_commit_of_its_range(env, monkeypatch):
    """The push queue's post-landing revert ('Reverts A..B', A left out): each commit in the range reads
    reverted by it; A and commits before it stay landed."""
    from ttp import landed
    p, repo, a = _claim_replay_setup(env, monkeypatch, landed=True)
    _commit(repo, "one.txt", "one\n")
    one = _git_out(repo, "rev-parse", "HEAD")
    _commit(repo, "two.txt", "two\n")
    two = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "revert", "--no-commit", f"{a}..{two}")
    _git_out(repo, "commit", "-qm", f"Revert b: post-landing tests fail\n\nReverts {a[:10]}..{two[:10]}; failing: t")
    rev = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.reverted_by(repo, one, tip) == rev == landed.reverted_by(repo, two, tip)
    assert landed.reverted_by(repo, a, tip) == "" and landed.check(p, repo, a, fetch=False)[0] == 0


def test_a_landed_wait_on_a_task_whose_landing_was_reverted_does_not_pass(env, monkeypatch):
    """start_when landed:#<id> runs `ttp landed --task <id>`: a task whose recorded landing a later revert
    took out is not landed, and the words name the revert."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    tid = p.db.add_task("the fix", "spec", kind="code")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, 'b', ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, x, x, now, now))
    assert landed.probe_command(f"landed:#{tid}") == f"ttp landed --task {tid}"
    rc, why = landed.check(p, repo, tid=tid, fetch=False)
    assert rc == landed.NOT_YET and f"reverted by {r[:10]}" in why, why


def test_a_revert_test_that_cannot_run_reads_cannot_tell_never_not_landed(env, monkeypatch):
    """A git failure inside the revert test leaves the claim unverified (CANNOT), never 'not landed'."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    monkeypatch.setattr(landed, "_present", lambda *a: None)
    landed._reverted.clear()
    rc, why = landed.check(p, repo, x, fetch=False)
    assert rc == landed.CANNOT and "cannot tell whether" in why, why
    landed._reverted.clear()


def test_a_revert_the_local_ref_still_shows_is_rechecked_on_the_remote_that_landed_the_change_again(env, monkeypatch):
    """The local tracking ref still ends at the revert while the remote already put X's change back: the
    fetched tip decides, so X reads landed, not 'reverted'."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    _git_out(repo, "revert", "--no-edit", r)
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", r)   # the tracking ref lags the re-landing
    assert landed.check(p, repo, x, fetch=False)[0] == landed.NOT_YET
    assert landed.check(p, repo, x)[0] == 0


def test_a_task_whose_recorded_landing_a_later_revert_took_out_reads_dropped(env, monkeypatch):
    """The daemon's dropped-landing sweep (drops/carried) names a done task whose landed commit a later
    revert took off the push branch, naming the revert; with the change applied again it is carried."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    tid = p.db.add_task("the fix", "spec", kind="code")
    p.db.update_task(tid, status="done")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, 'b', ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, x, x, now, now))
    ((got, why),) = landed.drops(p, record=False)
    assert got == tid and f"reverted by {r[:10]}" in why, why
    _git_out(repo, "revert", "--no-edit", r)
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    assert landed.drops(p, record=False) == []


def _edit_fix(repo):
    """A later batch commit that rewrites the first line X added: X's own diff no longer reverse-applies."""
    f = repo / "fix.txt"
    f.write_text(f.read_text().replace("the fix, line 0\n", "the fix, line 0, edited later\n"))
    _git_out(repo, "commit", "-qam", "a later batch edits the fix")


@pytest.mark.parametrize("how", ["revert", "reapply", "pick"])
def test_a_revert_a_later_commit_undid_no_longer_takes_a_commit_off_the_branch(env, monkeypatch, how):
    """X was reverted (R), then put back by a revert of R, a 'Re-apply A..B' naming X's range, or a
    cherry-pick with X's patch-id; a later batch edited X's lines. X is landed: R no longer stands."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    if how == "revert":
        _git_out(repo, "revert", "--no-edit", r)
    elif how == "pick":
        _git_out(repo, "cherry-pick", x)
    else:   # the change and an extra file in one commit: no patch-id twin, only the message names X
        _git_out(repo, "cherry-pick", "--no-commit", x)
        _commit(repo, "extra.txt", "extra\n")
        base = _git_out(repo, "rev-parse", f"{x}~1")
        _git_out(repo, "commit", "--amend", "-qm", f"Re-apply {base[:10]}..{x[:10]} (the fix)")
    _edit_fix(repo)
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.reverted_by(repo, x, tip) == "" and landed.on_branch(repo, x, tip)
    assert landed.check(p, repo, x, fetch=False)[0] == 0


def test_a_revert_that_still_stands_keeps_a_commit_off_the_branch(env, monkeypatch):
    """A revert alone takes X out; so does reverting X's revert and then reverting that again."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.reverted_by(repo, x, tip) == r and not landed.on_branch(repo, x, tip)
    _git_out(repo, "revert", "--no-edit", r)
    _git_out(repo, "revert", "--no-edit", "HEAD")   # the revert of the revert, reverted again
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    tip = _git_out(repo, "rev-parse", "origin/proj")
    assert landed.reverted_by(repo, x, tip) == r and not landed.on_branch(repo, x, tip)
    assert landed.check(p, repo, x, fetch=False)[0] == landed.NOT_YET


def test_a_task_whose_superseding_commit_is_on_the_branch_raises_no_landing_dropped(env, monkeypatch):
    """The push queue landed X, a revert took it out, and the change landed again as S (recorded with
    `ttp task superseded`): the dropped-landing sweep raises no landing_dropped and `ttp landed --task`
    reads it landed, both by the same rule."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    _git_out(repo, "cherry-pick", "--no-commit", x)
    _commit(repo, "extra.txt", "extra\n")
    s = _git_out(repo, "rev-parse", "HEAD")
    _edit_fix(repo)
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/proj")
    tid = p.db.add_task("the fix", "spec", kind="code")
    p.db.update_task(tid, status="done")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, 'b', ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, x, x, now, now))
    p.db.x("INSERT INTO task_superseded(task, head, sha, ts) VALUES(?,?,?,?)", (tid, x, s, now))
    assert landed.drops(p) == []
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (landed.DROP_EVENT,))
    assert landed.check(p, repo, tid=tid, fetch=False)[0] == 0


def test_a_task_whose_branch_a_review_rebased_and_landed_raises_no_landing_dropped(env, monkeypatch):
    """A review rebased the task's branch to settle a push conflict and the push queue landed the
    rebased tip, so the branch ref points at the landed commit while the recorded landing holds none
    of the head the task handed off: the sweep raises no landing_dropped, records that head as the
    task's landing, and `ttp landed --task` reads it landed."""
    from ttp import landed
    p, repo, tid, hand, branch, rebased = _rebased_setup(env, monkeypatch)
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, ?, ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, branch, hand, rebased, now, now))
    assert landed.drops(p) == []
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (landed.DROP_EVENT,))
    assert p.db.q("SELECT head, sha FROM task_superseded WHERE task=?", (tid,)) == \
        [{"head": hand, "sha": rebased}]
    assert landed.check(p, repo, tid=tid, fetch=False)[0] == 0


def test_a_task_whose_recorded_landing_holds_no_branch_head_still_drops(env, monkeypatch):
    """The task's branch was never rebased onto the push branch (its head is on no push-branch tip
    and no push-queue entry landed it), and its recorded landing holds none of its handed-off head:
    the sweep still records the drop and raises landing_dropped."""
    from ttp import integrate, landed
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    tid, path, branch = _code_task(p, "the fix")
    _commit(path, "fix.txt", "a change with a line long enough to hold\n")
    hand = _git_out(path, "rev-parse", "HEAD")
    integrate.record_member_head(repo, tid, hand)
    _commit(other, "elsewhere.txt", "another batch lands on the push branch\n")
    batch = _git_out(other, "rev-parse", "HEAD")
    _git_out(other, "push", "-q", "origin", "HEAD:proj")
    _git_out(repo, "fetch", "-q", "origin")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, ?, ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, branch, hand, batch, now, now))
    assert [t for t, _ in landed.drops(p)] == [tid]
    assert p.db.q("SELECT task FROM events WHERE kind=?", (landed.DROP_EVENT,)) == [{"task": tid}]
    assert p.db.q("SELECT * FROM task_superseded WHERE task=?", (tid,)) == []
    assert landed.check(p, repo, tid=tid, fetch=False)[0] == landed.NOT_YET


def test_a_revert_checked_again_on_the_same_tip_reads_no_patch_ids_again(env, monkeypatch):
    """The cherry-pick check of a revert runs git patch-id once per revert and tip; a second check answers
    the same from what it read."""
    import subprocess
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    tip = _git_out(repo, "rev-parse", "origin/proj")
    log, calls, run = landed._revert_log(repo, tip), [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: (calls.append(cmd), run(cmd, *a, **k))[1])
    first = landed._undone(repo, log, r, x, tip)
    n = sum("patch-id" in c for c in calls)
    assert n and landed._undone(repo, log, r, x, tip) == first is False
    assert sum("patch-id" in c for c in calls) == n


def test_a_landed_word_in_code_a_name_or_an_adjective_is_no_claim(env, monkeypatch):
    """'landed' as a dotted identifier, an adjective after a determiner, inside a code span, a branch
    name or a command line claims no landing: the sentence stays as written, and the claim check
    finds no claim verb in it. A plain claim beside them is still checked."""
    from ttp import claimcheck, pushclaim
    p, repo, head = _claim_replay_setup(env, monkeypatch, landed=False)
    for text in ("The change reads the landed module's own commits_sha.",
                 "The fix applies the same on_branch rule landed.check uses.",
                 "The fix keeps the overlap path apart: landed.check(tid) is not used.",
                 "The fix calls `landed` and `ttp push --landed` there.",
                 "The change is on ttp/t1-landed-x now.",
                 "The fix is checked with ttp landed --task 5.",
                 "$ git commit -m 'the change landed'"):
        assert pushclaim.correct_landed_claims(p, text, p.root, head) == text, text
        assert claimcheck.detect(text) == [], text
    fixed = pushclaim.correct_landed_claims(p, "The fix uses landed.check. The fix landed.", p.root, head)
    assert fixed.startswith("The fix uses landed.check. The fix not landed") and head[:12] in fixed, fixed


def _review_pair_setup(env, monkeypatch):
    """One review landed two done code tasks as separate commits (A then B): both push-queue rows carry the
    review's one landed sha (B's commit). Returns (p, repo, other, a, b, a_sha, b_sha)."""
    from ttp import integrate, worktree
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    base, now, ids, shas = _git_out(repo, "rev-parse", "origin/proj"), time.time(), [], []
    for name in ("a", "b"):
        tid = p.db.add_task(f"task {name}", "spec", kind="code")
        p.db.update_task(tid, status="done")
        _commit(other, f"{name}.txt", f"{name}: a change with a line long enough to hold\n")
        ids.append(tid)
        shas.append(_git_out(other, "rev-parse", "HEAD"))
    _git_out(other, "push", "-q", "origin", "HEAD:proj")
    _git_out(repo, "fetch", "-q", "origin")
    for tid, sha, fork in zip(ids, shas, (base, shas[0])):
        integrate.record_member_head(repo, tid, sha)
        worktree.record_fork_point(repo, tid, fork)
        p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
               "VALUES(?, 'b', ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, sha, shas[1], now, now))
    return p, repo, other, ids[0], ids[1], shas[0], shas[1]


def _push_from(other, repo):
    _git_out(other, "push", "-q", "origin", "HEAD:proj")
    _git_out(repo, "fetch", "-q", "origin")
    return _git_out(other, "rev-parse", "HEAD")


def _reland(p, other, repo, tid, sha):
    """The change of `sha` lands again as a commit of its own with an extra file (no patch-id twin, as a
    squashed re-land is), and a push-queue row records it for task `tid`."""
    _git_out(other, "cherry-pick", "--no-commit", sha)
    _commit(other, "extra.txt", "extra\n")
    new = _push_from(other, repo)
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, 'b', ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, new, new, now, now))
    return new


def test_a_revert_of_one_tasks_commit_raises_landing_dropped_for_that_task_only(env, monkeypatch):
    """One review landed A and B as separate commits and a revert took out only B's: the revert is blamed on
    B, never on A, whose own commit is on the push branch all along."""
    from ttp import landed
    p, repo, other, a, b, a_sha, b_sha = _review_pair_setup(env, monkeypatch)
    _git_out(other, "revert", "--no-edit", b_sha)
    r = _push_from(other, repo)
    ((got, why),) = landed.drops(p)
    assert got == b and f"reverted by {r[:10]}" in why, (got, why)
    assert p.db.q("SELECT task FROM events WHERE kind=?", (landed.DROP_EVENT,)) == [{"task": b}]
    assert landed.check(p, repo, tid=a, fetch=False)[0] == 0


def test_a_task_whose_reverted_change_landed_again_clears_its_landing_dropped_and_raises_no_new_one(env, monkeypatch):
    """B's landing was reverted and dropped, then B landed again as a new commit: B reads landed, the
    sweep finds nothing and raises no second event."""
    from ttp import landed
    p, repo, other, a, b, a_sha, b_sha = _review_pair_setup(env, monkeypatch)
    _git_out(other, "revert", "--no-edit", b_sha)
    _push_from(other, repo)
    assert [t for t, _ in landed.drops(p)] == [b]
    assert landed.check(p, repo, tid=b, fetch=False)[0] == landed.NOT_YET
    _reland(p, other, repo, b, b_sha)
    assert landed.drops(p) == []
    assert landed.check(p, repo, tid=b, fetch=False)[0] == 0
    assert p.db.q("SELECT task FROM events WHERE kind=?", (landed.DROP_EVENT,)) == [{"task": b}]


def test_a_revert_that_predates_a_tasks_later_landing_is_ignored(env, monkeypatch):
    """B's first landing was reverted, then the push queue landed B again before the sweep ever ran: the
    revert is older than B's last landing, which stands, so nothing is raised."""
    from ttp import landed
    p, repo, other, a, b, a_sha, b_sha = _review_pair_setup(env, monkeypatch)
    _git_out(other, "revert", "--no-edit", b_sha)
    _push_from(other, repo)
    _reland(p, other, repo, b, b_sha)
    assert landed.drops(p) == []
    assert not p.db.q("SELECT id FROM events WHERE kind=?", (landed.DROP_EVENT,))
    assert landed.check(p, repo, tid=b, fetch=False)[0] == 0


def test_a_task_whose_own_commits_are_unknown_is_still_blamed_for_a_revert_of_its_landing(env, monkeypatch):
    """With no head or fork point recorded the revert cannot be told apart from the task's own: as before,
    it counts against the task."""
    from ttp import landed
    p, repo, x, r = _reverted_setup(env, monkeypatch)
    tid = p.db.add_task("the fix", "spec", kind="code")
    p.db.update_task(tid, status="done")
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, 'b', ?, 'origin/proj', 'landed', ?, ?, ?)", (tid, x, x, now, now))
    assert [t for t, _ in landed.drops(p, record=False)] == [tid]


def test_a_revert_of_another_tasks_commit_is_not_blamed_when_the_tasks_head_was_rebased_by_the_push_queue(env, monkeypatch):
    """A's recorded head is a rebased copy of its commit (same patch, not an ancestor of the push branch
    tip): a revert that takes out only B's commit is blamed on B alone."""
    from ttp import integrate, landed
    p, repo, other, a, b, a_sha, b_sha = _review_pair_setup(env, monkeypatch)
    base = _git_out(other, "rev-parse", f"{a_sha}~1")
    _git_out(other, "checkout", "-q", "-b", "side", base)
    _git_out(other, "cherry-pick", "--no-commit", a_sha)
    _git_out(other, "commit", "-q", "-m", "a copy of the change")
    copy = _git_out(other, "rev-parse", "HEAD")
    _git_out(other, "push", "-q", "origin", "side")
    _git_out(other, "checkout", "-q", "-")
    _git_out(repo, "fetch", "-q", "origin")
    integrate.record_member_head(repo, a, copy)
    _git_out(other, "revert", "--no-edit", b_sha)
    r = _push_from(other, repo)
    ((got, why),) = landed.drops(p)
    assert got == b and f"reverted by {r[:10]}" in why, (got, why)
    assert landed.check(p, repo, tid=a, fetch=False)[0] == 0


@pytest.mark.parametrize("replayed", [False, True])
def test_a_revert_of_a_rebased_commit_is_blamed_on_its_own_task(env, monkeypatch, replayed):
    """A's head was rebased by the push queue onto a commit landed meanwhile (so the commit on the push
    branch is a copy, with another commit in front of it; a conflict settled in the rebase changes the
    copy's patch and leaves a replay trailer), and that copy was reverted: the revert took out A's own
    change, so the landing is dropped."""
    from ttp import integrate, landed, worktree
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    base = _git_out(repo, "rev-parse", "origin/proj")
    a = p.db.add_task("task a", "spec", kind="code")
    p.db.update_task(a, status="done")
    _git_out(other, "checkout", "-q", "-b", "side")
    _commit(other, "a.txt", "a: a change with a line long enough to hold\n")
    a_head = _git_out(other, "rev-parse", "HEAD")
    _git_out(other, "push", "-q", "origin", "side")
    _git_out(other, "checkout", "-q", "proj")
    _commit(other, "x.txt", "x: a change another task landed first\n")
    _git_out(other, "cherry-pick", "--no-commit", a_head)
    if replayed:
        (other / "a.txt").write_text("a: the change as a settled conflict left it\n")
    _git_out(other, "add", ".")
    _git_out(other, "commit", "-q", "-m", f"a: change\n\n{landed.REPLAYED}: {a_head}" if replayed else "a: change")
    copy = _git_out(other, "rev-parse", "HEAD")
    _push_from(other, repo)
    integrate.record_member_head(repo, a, a_head)
    worktree.record_fork_point(repo, a, base)
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?, 'b', ?, 'origin/proj', 'landed', ?, ?, ?)", (a, a_head, copy, now, now))
    assert landed.drops(p, record=False) == []
    _git_out(other, "revert", "--no-edit", copy)
    r = _push_from(other, repo)
    ((got, why),) = landed.drops(p)
    assert got == a and f"reverted by {r[:10]}" in why, (got, why)


def _url_claim_setup(env, monkeypatch, landed):
    """`_claim_replay_setup` plus a notes-only commit on top: the task head that is never on the
    push branch. Returns (p, repo, named, head): `named` is the commit a claim's URL names."""
    p, repo, named = _claim_replay_setup(env, monkeypatch, landed)
    _commit(repo, "notes.md", "notes\n")
    return p, repo, named, _git_out(repo, "rev-parse", "HEAD")


def _url_claim(sha):
    return (f"The fix landed a second commit on proj: https://github.com/example-org/example-repo/commit/{sha}"
            " with the docs. Checks passed.")


def test_a_claim_naming_a_landed_commit_by_url_is_checked_against_that_commit(env, monkeypatch):
    """A sentence naming its commit by a commit URL is checked against that commit, not the task's
    notes-only head: the commit is on the push branch, so the claim stays as written. With no URL
    the same claim still falls back to the head; a URL whose commit this repository lacks is
    another repository's claim and stays as written."""
    from ttp import pushclaim
    p, repo, named, head = _url_claim_setup(env, monkeypatch, landed=True)
    assert pushclaim.correct_landed_claims(p, _url_claim(named), p.root, head) == _url_claim(named)
    fixed = pushclaim.correct_landed_claims(p, "The fix landed a second commit on proj.", p.root, head)
    assert "not landed" in fixed and head[:12] in fixed, fixed
    other = _url_claim("1234567890abcdef1234567890abcdef12345678")
    assert pushclaim.correct_landed_claims(p, other, p.root, head) == other


def test_a_claim_naming_an_unlanded_commit_by_url_is_flagged(env, monkeypatch):
    from ttp import pushclaim
    p, repo, named, head = _url_claim_setup(env, monkeypatch, landed=False)
    fixed = pushclaim.correct_landed_claims(p, _url_claim(named), p.root, head)
    assert f"not landed: {named[:12]} is not on origin/proj" in fixed and head[:12] not in fixed, fixed


@pytest.mark.parametrize("landed", [True, False])
def test_a_claim_naming_its_commit_by_a_bare_hash_is_checked_against_that_commit(env, monkeypatch, landed):
    """A bare hash elsewhere in a sha-less claim's sentence is that claim's commit, as a URL's is."""
    from ttp import pushclaim
    p, repo, named, head = _url_claim_setup(env, monkeypatch, landed=landed)
    text = f"The fix landed on proj ({named[:10]}). Checks passed."
    fixed = pushclaim.correct_landed_claims(p, text, p.root, head)
    assert fixed == text if landed else f"not landed: {named[:12]}" in fixed, fixed


def test_a_note_whose_landed_claim_was_changed_says_so(env, monkeypatch, capsys):
    """`ttp note` prints one line naming the claim the check changed and why, so the sender does
    not see only the stored size."""
    from ttp import cli
    p, repo, named, head = _url_claim_setup(env, monkeypatch, landed=False)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.delenv("TTP_TASK", raising=False)
    fixed = cli._landed_claims_checked(_url_claim(named))
    err = capsys.readouterr().err.strip().splitlines()
    assert "not landed" in fixed and len(err) == 1, (fixed, err)
    assert "The fix landed" in err[0] and f"not landed: {named[:12]} is not on origin/proj" in err[0], err
    assert cli._landed_claims_checked("Checks passed.") == "Checks passed." and not capsys.readouterr().err
    p.set_config("delivery.push_branch", "")   # no push branch: the claim is marked, and that is said too
    assert "(unverified)" in cli._landed_claims_checked(_url_claim(named))
    assert "marked (unverified): this project cannot check it" in capsys.readouterr().err


def _note_task(env, monkeypatch, tmp_path, landed):
    """`_url_claim_setup` plus a running task on the repo's branch (its notes-only head) whose note
    `ttp note --to other` would send; the notes it sends land in the returned list."""
    from ttp import cli
    p, repo, named, head = _url_claim_setup(env, monkeypatch, landed=landed)
    tid = p.db.add_task("send a note", "spec", kind="code")
    p.db.update_task(tid, branch=_git_out(repo, "rev-parse", "--abbrev-ref", "HEAD"))
    monkeypatch.setenv("TTP_TASK", str(tid))
    monkeypatch.setenv("TTP_RUN_DIR", str(tmp_path))
    sent: list = []
    monkeypatch.setattr(cli, "_note_to", lambda a, run_dir: sent.append(a.text))
    return p, tid, named, head, sent


def test_a_note_to_another_project_reads_the_tasks_own_push_before_its_notes_only_head(env, monkeypatch, tmp_path):
    """The task pushed `named` from another worktree; its branch head adds only notes. A note to
    another project saying the change landed goes as written."""
    from ttp import cli
    p, tid, named, head, sent = _note_task(env, monkeypatch, tmp_path, landed=True)
    folder = p.state / "pushes"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"t{tid}-land.json").write_text(json.dumps({
        "task": str(tid), "status": "pushed", "sha": named, "head": named,
        "remote": "origin", "branch": "proj", "target": "origin/proj"}))
    text = f"The fix landed as {named[:10]}. The change landed on proj too."
    cli.main(["note", "--to", "other", text])
    assert sent == [text]


def test_a_note_to_another_project_whose_landed_claim_does_not_check_out_is_refused(env, monkeypatch, tmp_path, capsys):
    """No push of the task's and no commit on the push branch backs the claim: the note is refused
    with the reason and the commit checked, and nothing is rewritten, filed or logged."""
    from ttp import cli
    p, tid, named, head, sent = _note_task(env, monkeypatch, tmp_path, landed=False)
    text = "The fix landed on proj."
    with pytest.raises(SystemExit) as e:
        cli.main(["note", "--to", "other", text])
    err = capsys.readouterr().err
    assert e.value.code == cli.REFUSED_RC and not sent, err
    assert "not sent" in err and f"not landed: {head[:12]} is not on origin/proj" in err, err
    with pytest.raises(SystemExit) as e:
        cli.main(["note", "--reply", "0123456789abcdef", text])
    assert e.value.code == cli.REFUSED_RC and not sent and "not sent: a landed claim" in capsys.readouterr().err
    p.set_config("delivery.push_branch", "")   # a claim this project cannot check is refused too, never marked
    with pytest.raises(SystemExit) as e:
        cli.main(["note", "--to", "other", text])
    err = capsys.readouterr().err
    assert e.value.code == cli.REFUSED_RC and not sent, err
    assert f"this project cannot check it ({head[:12]}: " in err and "marked" not in err, err
    assert not (tmp_path / "progress.md").exists()


def test_the_writeup_claim_check_uses_a_bounded_fetch_cache(env, monkeypatch, tmp_path):
    """Two commit claims in one write-up share the real fetch path's single network budget."""
    from ttp import claimcheck, pushclaim, writeup
    p, repo, head, tid = _claimcheck_setup(env, monkeypatch)
    _commit(repo, "remote.txt", "remote\n")
    remote = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "push", "-q", "origin", "HEAD:proj")
    _commit(repo, "remote.txt", "second\n")
    second = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "update-ref", "refs/remotes/origin/proj", head)
    calls = []
    original = pushclaim.Budget.call
    def call(self, *args, **kwargs):
        calls.append(self)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(pushclaim.Budget, "call", call)
    text = f"The first fix landed as commit {remote[:10]}. The second fix landed as commit {second[:10]}."
    runner = lambda *a: {"result": text}
    row = writeup.write(p, p.config(), {"id": tid, "title": "write", "spec": "s"}, {},
                        {"id": 2}, "done", "the answer", tmp_path, runner=runner, binary="claude")
    assert row["ok"] and row["unverified"] == 0, row
    assert len(calls) == 1, "the exhausted budget denies the second commit's fetch"
    false = p.db.q("SELECT * FROM events WHERE kind=?", (claimcheck.KIND,))
    assert len(false) == 1 and second[:10] in false[0]["text"], false


def test_a_retired_memory_claim_is_moot_on_the_real_reply_path(env, monkeypatch):
    """A reply about an already-retired memory entry runs no probe, gets no false-claim footer and is
    tracked as moot, without a successful verification receipt or a claim_failed event."""
    from ttp import claimcheck, coordinator as coord, obligations
    p = make(env)
    entry = p.add_memory("The old decision applies.", title="Old decision")
    p.forget_memory(entry.stem, why="the decision ended")
    text = f"The old decision [{entry.stem}] is disabled."
    acts = [{"type": "reply", "chat": "c1", "text": text,
             "claims": [{"text": text, "expect": "false"}]}]
    monkeypatch.setattr(claimcheck, "_probe", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("a moot claim must not run its probe")))
    claimcheck.prerun(p, acts)
    assert claimcheck.check(p, text, acts[0]["claims"]) == (text, [], 0)
    assert coord.apply(p, acts) == []
    sent = p.db.one("SELECT text FROM messages WHERE direction='out' AND kind='reply'")
    assert sent["text"] == text
    [claim] = [o for o in obligations.items(p.db) if (o.get("promise") or {}).get("claim")]
    assert claim["receipt"] is None and claim["dropped"]["why"].startswith("moot: "), claim
    assert p.db.q("SELECT * FROM events WHERE kind=?", (obligations.CLAIM_KIND,)) == []


def test_an_off_ref_commit_in_a_transaction_says_whether_a_fetch_ran_failed_or_went_stale(env, monkeypatch):
    from ttp import pushclaim
    p, repo, head, _tid = _claimcheck_setup(env, monkeypatch)
    _commit(repo, "off.txt", "off\n")
    off = _git_out(repo, "rev-parse", "HEAD")
    with p.db.tx():
        assert pushclaim.commit_state(p, p.root, off, None, {}) == (
            "unverified", "not checked: no fetch of the push branch ran")
        assert pushclaim.commit_state(p, p.root, off, None, {pushclaim.PREFETCHED: ""}) == (
            "unverified", "not checked: cannot fetch the push branch")
        assert pushclaim.commit_state(p, p.root, off, None, {pushclaim.PREFETCHED: off}) == (
            "unverified", "not checked: the push branch moved after its fetch")


def test_a_failing_commit_scan_keeps_the_expect_probes_running_and_is_logged(env, monkeypatch):
    from ttp import claimcheck, daemon
    p, _repo, _head, _tid = _claimcheck_setup(env, monkeypatch)
    lines = []
    monkeypatch.setattr(daemon, "log", lambda _p, msg: lines.append(msg))
    monkeypatch.setattr(claimcheck, "_names_unfetched_commit",
                        lambda *_a: (_ for _ in ()).throw(RuntimeError("scan broke")))
    acts = [{"type": "reply", "text": "Commit abcdef1234 landed.", "claims": [{"text": "x", "expect": "true"}]},
            {"type": "notify", "text": "ok", "claims": [{"text": "y", "expect": "false"}]}]
    assert claimcheck.prerun(p, acts) is None
    assert [a["claims"][0]["_rc"] for a in acts] == [0, 1]
    assert len(lines) == 1 and "commit scan failed" in lines[0] and "scan broke" in lines[0], lines


def _candidate_pool(path, n):
    """A repo whose `main` holds a linear history, and `n` candidate branches off older points of it with one or
    two commits each: every third one is replayed onto main as a copy (same patch, another sha), and one has an
    empty commit. Returns (tip, [(head, replayed)])."""
    _git_out(path, "init", "-q", "-b", "main")
    _git_out(path, "config", "user.name", "t")
    _git_out(path, "config", "user.email", "t@t")
    _commit(path, "base.txt", "base\n")
    points = []
    for i in range(n):
        _commit(path, f"main{i}.txt", f"main {i}\n")
        points.append(_git_out(path, "rev-parse", "HEAD"))
    heads = []
    for i, point in enumerate(points):
        _git_out(path, "checkout", "-q", "-b", f"cand{i}", point)
        _commit(path, f"cand{i}.txt", f"candidate {i}\n")
        if i % 4 == 1:
            _git_out(path, "commit", "-q", "--allow-empty", "-m", "an empty step")
        if i % 4 == 2:
            _commit(path, f"cand{i}b.txt", f"second {i}\n")
        heads.append(_git_out(path, "rev-parse", "HEAD"))
    _git_out(path, "checkout", "-q", "main")
    for i, head in enumerate(heads):
        if i % 3 == 0:
            _git_out(path, "cherry-pick", "--allow-empty", "--keep-redundant-commits", f"{points[i]}..{head}")
    return _git_out(path, "rev-parse", "main"), [(h, i % 3 == 0) for i, h in enumerate(heads)]


def _cherry_plus(path, tip, head, base):
    return {ln.split()[1] for ln in _git_out(path, "cherry", tip, head, base).splitlines() if ln.startswith("+ ")}


def test_the_commits_git_cherry_would_mark_come_from_one_patch_read_per_commit(tmp_path, monkeypatch):
    """The patch-id comparison of a candidate with the push branch's tip lists what `git cherry` lists, for
    candidates off older and newer points, and reads each commit's patch once, however many candidates share it."""
    from ttp import landed
    n = 12
    tip, pool = _candidate_pool(tmp_path, n)
    reads, real = [], subprocess.run

    def run(cmd, *a, **k):
        if isinstance(cmd, list) and "-p" in cmd and "--stdin" in cmd:
            reads.extend(k["input"].split())
        return real(cmd, *a, **k)
    monkeypatch.setattr(landed.subprocess, "run", run)
    calls, real_git = [], landed._git
    monkeypatch.setattr(landed, "_git", lambda repo, *a, **k: (calls.append(a), real_git(repo, *a, **k))[1])
    landed._commit_pids.clear()

    def check(head, replayed):
        base = _git_out(tmp_path, "merge-base", tip, head)
        mine = _git_out(tmp_path, "rev-list", "--no-merges", f"{base}..{head}").split()
        theirs = _git_out(tmp_path, "rev-list", "--no-merges", f"{base}..{tip}").split()
        got = landed._unmatched(tmp_path, tip, head, base, theirs, mine)
        assert got == _cherry_plus(tmp_path, tip, head, base), (head, replayed)
        assert (not got) == replayed
        assert landed.on_branch(tmp_path, head, tip) is replayed
    for head, replayed in pool:
        check(head, replayed)
    assert len(reads) == len(set(reads)) and not [a for a in calls if a[:1] == ("cherry",)]
    first = len(reads)
    for head, replayed in pool[::-1]:   # the second pass finds every patch kept
        check(head, replayed)
    assert len(reads) == first


def test_landing_times_of_many_replayed_heads_read_each_commits_patch_once(env, monkeypatch):
    """landed_whens dates a task by its head's date once the head's change is on the push branch (a copy replayed
    onto it counts), and the patch reads of all the candidates together cover each commit once, with no git cherry."""
    from ttp import landed
    p = make(env)
    root = p.root
    branch = _git_out(root, "rev-parse", "--abbrev-ref", "HEAD")
    p.set_config("delivery.push_branch", branch)
    start, tids, want = _git_out(root, "rev-parse", "HEAD"), [], {}
    for i in range(8):
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{1700000000 + 60 * i} +0000")
        _git_out(root, "checkout", "-q", "-b", f"cand{i}", start)
        head = _commit_file_in(root, f"cand{i}.txt", f"candidate {i}\n")
        _git_out(root, "checkout", "-q", branch)
        _commit_file_in(root, f"main{i}.txt", f"main {i}\n")
        if i % 2 == 0:
            _git_out(root, "-c", "user.name=t", "-c", "user.email=t@t", "cherry-pick", head)
        tid = p.db.add_task(f"candidate {i}", "s", kind="code", status="done")
        p.db.x("UPDATE tasks SET created=? WHERE id=?", (1600000000, tid))
        p.db.x("INSERT INTO task_superseded(task, head, sha, ts) VALUES(?,?,?,?)", (tid, head, "0" * 40, 1800000000))
        tids.append(tid)
        want[tid] = 1700000000 + 60 * i if i % 2 == 0 else 1800000000   # else the record time
    seen, real = [], subprocess.run

    def run(cmd, *a, **k):
        r = real(cmd, *a, **k)
        if isinstance(cmd, list) and "cherry" in cmd:
            seen.append("cherry")
        if isinstance(cmd, list) and "log" in cmd and "-p" in cmd:
            seen.extend(ln for ln in r.stdout.splitlines() if ln.startswith("commit "))
        return r
    monkeypatch.setattr(landed.subprocess, "run", run)
    landed._commit_pids.clear()
    assert landed.landed_whens(p, tids) == want
    total = int(_git_out(root, "rev-list", "--all", "--count"))
    assert "cherry" not in seen and len(seen) <= total, (len(seen), total)


def test_a_patch_read_that_times_out_defers_the_caller_instead_of_reading_as_not_on_the_branch(tmp_path, monkeypatch):
    from ttp import landed
    _git_out(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, "a.txt", "a\n")
    monkeypatch.setattr(landed.gitmemo, "run", lambda cmd, *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, 1)))
    with pytest.raises(subprocess.TimeoutExpired):
        landed._patch_map(tmp_path, "-1", "HEAD")


def test_two_different_changes_to_one_binary_file_are_not_the_same_patch(tmp_path):
    from ttp import landed
    _git_out(tmp_path, "init", "-q", "-b", "main")
    _git_out(tmp_path, "config", "user.name", "t")
    _git_out(tmp_path, "config", "user.email", "t@t")
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"a\0b")
    _git_out(tmp_path, "add", "blob.bin")
    _git_out(tmp_path, "commit", "-q", "-m", "base")
    base = _git_out(tmp_path, "rev-parse", "HEAD")
    _git_out(tmp_path, "checkout", "-q", "-b", "cand")
    blob.write_bytes(b"a\0c")
    _git_out(tmp_path, "commit", "-q", "-am", "candidate")
    head = _git_out(tmp_path, "rev-parse", "HEAD")
    _git_out(tmp_path, "checkout", "-q", "main")
    blob.write_bytes(b"a\0d")
    _git_out(tmp_path, "commit", "-q", "-am", "other")
    tip = _git_out(tmp_path, "rev-parse", "HEAD")
    landed._commit_pids.clear()
    assert landed._unmatched(tmp_path, tip, head, base, [tip], [head]) == {head} == _cherry_plus(tmp_path, tip, head, base)
    assert landed.on_branch(tmp_path, head, tip) is False
