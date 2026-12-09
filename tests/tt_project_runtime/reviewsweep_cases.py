# The review sweep (Daemon.sweep_reviews) of tests/test_tt_project_runtime.py, which runs this file in its
# own namespace (see _include_cases there): helpers (make, _unreviewed, _ran, _sweep, _daemon_reviews),
# fixtures and imports come from that file, and pytest collects these tests under its name. Add tests of
# code tasks left in review with no review, and of the review_unqueued event, here.
from __future__ import annotations


def _unqueued(p, tid=None):
    q = "SELECT * FROM events WHERE kind='review_unqueued'"
    return p.db.q(q + " AND task=?", (tid,)) if tid else p.db.q(q)


def test_a_task_left_in_review_gets_exactly_one_review_with_its_follow_ups_and_a_second_pass_adds_none(env):
    from ttp.daemon import Daemon
    p = make(env)
    tid, branch, head = _unreviewed(env, p, "left fix", status="review", age=1900, result={
        "status": "needs_review", "summary": "left fix works", "followups": [{"title": "tidy later", "spec": "s"}]})
    d = Daemon(p.base)
    _sweep(d)
    (rev,) = _daemon_reviews(p, tid)
    assert rev["title"] == f"Review #{tid}: left fix" and f"branch {branch}, head {head[:12]}" in rev["spec"]
    assert "tidy later" in rev["spec"] and "left fix works" in rev["spec"]
    _sweep(d)
    _sweep(Daemon(p.base))
    assert len(p.db.q("SELECT id FROM tasks WHERE kind='review'")) == 1 and not _unqueued(p)


def test_a_task_in_review_with_no_run_on_record_is_swept_from_when_it_entered_review(env):
    """A task set to review with no run row (by hand, or a run row lost to a crash) was skipped for good."""
    from ttp.daemon import Daemon
    p = make(env)
    tid, branch, _ = _unreviewed(env, p, "no run", status="review", age=1900)
    p.db.x("DELETE FROM runs WHERE task=?", (tid,))
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
           (time.time() - 1900, f"task:{tid}", "task_review", "normal", "handed off", "handled", tid))
    _sweep(Daemon(p.base))
    assert len(_daemon_reviews(p, tid)) == 1
    # Entered review just now: it waits review.sweep_after_s like a task with a run.
    fresh, _, _ = _unreviewed(env, p, "fresh", status="review", age=0)
    p.db.x("DELETE FROM runs WHERE task=?", (fresh,))
    _sweep(Daemon(p.base))
    assert not _daemon_reviews(p, fresh)


def test_a_task_whose_review_is_open_done_or_failed_gets_no_second_review_or_event(env):
    from ttp.daemon import Daemon
    p = make(env)
    for status in ("queued", "running", "done", "failed"):
        tid, _, _ = _unreviewed(env, p, f"has {status}", status="review", age=1900)
        rid = p.db.add_task(f"Review #{tid}: has {status}", "review it", kind="review", origin="coordinator",
                            depends_on=[tid])
        p.db.update_task(rid, status=status)
        _sweep(Daemon(p.base))
        assert len(p.db.q("SELECT id FROM tasks WHERE kind='review' AND depends_on=?", (json.dumps([tid]),))) == 1, \
            status
        assert not _unqueued(p, tid), status


def test_a_task_with_an_unreadable_head_raises_one_coordinator_event_and_gets_no_review(env):
    from ttp.daemon import Daemon
    p = make(env)
    tid, _, _ = _unreviewed(env, p, "gone branch", status="review", age=1900)
    p.db.update_task(tid, branch="ttp/no-such-branch")
    # Its worktree goes too: one still on its own ttp/t<id>-* branch is a rename the daemon records.
    _git_out(p.root, "worktree", "remove", "--force", str(p.worktrees / f"t{tid}"))
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (time.time() - 1900, tid))
    for _ in range(3):
        _sweep(Daemon(p.base))
    assert not _daemon_reviews(p, tid)
    (ev,) = _unqueued(p, tid)
    assert ev["status"] == "queued" and ev["source"] == "daemon" and ev["severity"] == "normal"
    assert f"#{tid} gone branch" in ev["text"] and "cannot queue its review" in ev["text"]
    assert not p.db.q("SELECT id FROM events WHERE task=? AND severity='high'", (tid,)), "never a user alert"
    from ttp import coordinator
    assert coordinator.EFFORT_EVENT_TRIGGERS.get("review_unqueued") == "stuck"


def test_no_review_step_raises_the_event_and_a_full_review_cap_waits_silently(env):
    from ttp.daemon import Daemon
    p = make(env)
    tid, _, _ = _unreviewed(env, p, "capped", status="review", age=1900)
    p.set_config("coordinator.max_review_tasks_per_day", 0)
    _sweep(Daemon(p.base))
    assert not _daemon_reviews(p, tid) and not _unqueued(p), "a full cap is a wait, not a fault"
    p.set_config("coordinator.max_review_tasks_per_day", 40)
    p.set_config("review.auto", False)
    _sweep(Daemon(p.base))
    (ev,) = _unqueued(p, tid)
    assert "review.auto is off or delivery has no review step" in ev["text"] and not _daemon_reviews(p, tid)


def test_a_branchless_needs_review_hand_off_of_a_change_in_another_repo_is_raised_once_per_hand_off(env):
    """The root cause seen in the field: a code task worked in another repository's clone, so no branch
    is on record, and its needs_review hand-off named the branch and head only in its summary, with no
    PR and no `published` change. _auto_review returns None for it, and the sweep used to drop that
    silently on every pass, so the task sat in review with no review and no one told."""
    from ttp.daemon import Daemon
    p = make(env)
    tid = p.db.add_task("fix in another repo", "spec", kind="code", origin="coordinator")
    p.db.update_task(tid, status="review", result=json.dumps({
        "status": "needs_review", "summary": "Commit abc123 on branch fix/x of the other repo; gate passed."}))
    _ran(p, tid, time.time() - 1900)
    d = Daemon(p.base)
    for _ in range(3):
        _sweep(d)
    assert not p.db.q("SELECT id FROM tasks WHERE kind='review'")
    (ev,) = _unqueued(p, tid)
    assert "no branch on record" in ev["text"] and "`published`" in ev["text"]
    # A later hand-off (a new run) that still names nothing reviewable is raised again, once.
    _ran(p, tid, time.time() - 1800)
    _sweep(d)
    _sweep(d)
    assert len(_unqueued(p, tid)) == 2
    # Once it hands off its change as `published`, the sweep queues its review there instead.
    p.db.update_task(tid, result=json.dumps({
        "status": "needs_review", "summary": "ok",
        "published": {"repo": "acme/widgets", "branch": "fix/x", "head": "ab" * 20}}))
    _sweep(d)
    assert len(_daemon_reviews(p, tid)) == 1 and len(_unqueued(p, tid)) == 2


def test_one_task_s_error_skips_only_that_task_in_the_review_sweep(env, monkeypatch):
    from ttp.daemon import Daemon
    p = make(env)
    bad, _, _ = _unreviewed(env, p, "breaks", status="review", age=1900)
    good, _, _ = _unreviewed(env, p, "fine", status="review", age=1900)
    real = Daemon._landed_elsewhere

    def landed(self, t):
        if t["id"] == bad:
            raise RuntimeError("boom")
        return real(self, t)
    monkeypatch.setattr(Daemon, "_landed_elsewhere", landed)
    _sweep(Daemon(p.base))
    assert len(_daemon_reviews(p, good)) == 1 and not _daemon_reviews(p, bad)
    assert "review sweep of task %d failed" % bad in (p.logs / "daemon.log").read_text()


def test_a_branchless_hand_off_s_top_level_branch_and_head_queue_exactly_one_review_of_that_head(env):
    """A code task in a project root that is no git repository has no branch on record: its hand-off's
    top-level `branch` + `head` (+ optional `repo`) are taken as its `published` change. A branch with
    no head, a malformed head, or a branch and sha named only in the summary queue nothing."""
    from ttp.daemon import Daemon
    from ttp import extchange
    p = make(env)
    head = "c0ffee" * 6 + "abcd"
    bad = [{"branch": "fix/y"}, {"branch": "fix/y", "head": "xyz1234"}, {"branch": "fix/y", "head": "ab" * 32},
           {"branch": "fix/y", "head": "abc12"}, {"head": head}, {"branch": "a..b", "head": head},
           {"branch": "fix/y", "head": head, "repo": "not a repo"},
           {"summary": f"Pushed {head} on branch fix/y of example/other."}]
    tids = []
    for i, extra in enumerate(bad):
        tid = p.db.add_task(f"branchless {i}", "spec", kind="code", origin="coordinator")
        p.db.update_task(tid, status="review", result=json.dumps({"status": "done", "summary": "ok", **extra}))
        _ran(p, tid, time.time() - 1900)
        tids.append(tid)
    good = p.db.add_task("branchless good", "spec", kind="code", origin="coordinator")
    p.db.update_task(good, status="review", result=json.dumps({
        "status": "done", "summary": "ok", "branch": "fix/y", "head": head.upper()}))
    _ran(p, good, time.time() - 1900)
    named = p.db.add_task("branchless with repo", "spec", kind="code", origin="coordinator")
    p.db.update_task(named, status="review", result=json.dumps({
        "status": "done", "summary": "ok", "repo": "example/other", "branch": "feat/z", "head": head[:12]}))
    _ran(p, named, time.time() - 1900)
    d = Daemon(p.base)
    _sweep(d)
    _sweep(d)
    for tid in tids:
        assert not _daemon_reviews(p, tid) and len(_unqueued(p, tid)) == 1, tid
    (rev,) = _daemon_reviews(p, good)
    assert f"branch fix/y, head {head[:12]}" in rev["spec"] and "repo " not in rev["spec"].split("\n")[0]
    assert extchange.HEAD_LABEL + head in rev["labels"]
    assert "names no repository" in rev["spec"] and not _unqueued(p, good)
    (rev2,) = _daemon_reviews(p, named)
    assert "repo example/other, branch feat/z" in rev2["spec"] and extchange.REVIEW_ONLY in rev2["spec"]
    # A task with a branch on record never takes the top-level fields: its own branch is its change.
    other = p.db.add_task("has a branch", "spec", kind="code", origin="coordinator")
    p.db.update_task(other, branch="ttp/none-such", result=json.dumps({
        "status": "done", "summary": "ok", "branch": "fix/y", "head": head}))
    assert d._external_change(p.db.task(other)) is None



def test_a_hand_off_s_branch_in_the_project_s_own_git_is_no_external_change_and_is_recorded(env):
    """A code task whose branch record was lost names its branch and head at the top level of its
    hand-off: both are in the project's own git, so its review is a normal one (pushable, no no_push or
    'not in this project's git' wording) and the branch is recorded on the task again."""
    from ttp.daemon import Daemon
    from ttp import extchange, worktree
    p = make(env)
    tid = p.db.add_task("lost its branch", "spec", kind="code", origin="coordinator")
    path, own = worktree.ensure(p, p.db.task(tid))
    head = _commit_file_in(path, "fix.txt")
    p.db.update_task(tid, branch=None, status="review", result=json.dumps({
        "status": "done", "summary": "ok", "branch": own, "head": head}))
    _ran(p, tid, time.time() - 1900)
    d = Daemon(p.base)
    assert d._external_change(p.db.task(tid)) is None and p.db.task(tid)["branch"] == own
    p.db.update_task(tid, branch=None)
    _sweep(d)
    (rev,) = _daemon_reviews(p, tid)
    assert extchange.NO_PUSH_LINE not in rev["spec"] and extchange.REVIEW_ONLY not in rev["spec"]
    assert "not in this project's git" not in rev["spec"] and "external repository" not in rev["spec"]
    assert f"branch {own}" in rev["spec"] and p.db.task(tid)["branch"] == own


def test_a_root_git_config_saying_bare_is_healed_and_dispatch_keeps_a_recorded_branch(env):
    """A project root whose .git says core.bare=true (written outside the harness) made code tasks start in
    the root with no worktree, and dispatch then cleared their recorded branch: _workdir_for sets it back
    to false and gives the task its worktree on its branch."""
    from ttp.daemon import Daemon
    from ttp import worktree
    p = make(env)
    tid = p.db.add_task("keeps its branch", "spec", kind="code", origin="coordinator")
    path, own = worktree.ensure(p, p.db.task(tid))
    p.db.update_task(tid, branch=own)
    _git_out(p.root, "config", "core.bare", "true")
    assert not worktree.is_git(p.root)
    assert Daemon(p.base)._workdir_for(p.db.task(tid)) == (str(path), own)
    assert worktree.is_git(p.root) and _git_out(p.root, "config", "core.bare") == "false"
    assert "core.bare=true" in (p.logs / "daemon.log").read_text()


def test_a_work_task_with_a_branch_commit_gets_one_review_at_hand_off_and_one_without_a_diff_none(env):
    """A done work task whose branch changes anything gets exactly one review at its hand-off, as a code
    task does; one that changes nothing gets none, and the review sweep adds or raises nothing."""
    from ttp.daemon import Daemon
    p = make(env)
    _with_origin(env, clone=False)   # a repo with no remote never pushes: review only
    tid, branch, done, reviews = _finish_code(env, p, "measure caps", {"caps.py": 5}, kind="work")
    (rev,) = reviews
    assert rev["title"] == f"Review #{tid}: measure caps" and rev["origin"] == "daemon"
    assert f"branch {branch}, head " in rev["spec"] and "spec of measure caps" in rev["spec"]
    assert f"Review #{rev['id']} queued by the daemon" in done["text"]
    # One head gets one review: asking again (a sweep, a repeated hand-off) names the same one.
    d = Daemon(p.base)
    assert d._auto_review(p.db.task(tid), "again") == (rev["id"], False)
    p.db.update_task(tid, status="review")
    _sweep(d)
    assert len(p.db.q("SELECT id FROM tasks WHERE kind='review'")) == 1
    _, _, wdone, none = _finish_code(env, p, "work only", {}, kind="work")
    assert not none and "queued by the daemon" not in wdone["text"]
    assert len(p.db.q("SELECT id FROM tasks WHERE kind='review'")) == 1 and not _unqueued(p)


def test_a_question_or_plan_task_with_a_branch_commit_gets_no_review_the_documented_gap(env):
    """Only code and work tasks are reviewed by the daemon: a question or plan task that committed (also a
    `continue:` hop that kept such a kind) gets none at hand-off or from the sweep; its branch reaches the
    coordinator as a local_only event (guide.md)."""
    from ttp.daemon import Daemon
    p = make(env)
    _with_origin(env, clone=False)
    for kind in ("question", "plan"):
        parent = p.db.add_task(f"look into {kind}", "spec", kind=kind, origin="coordinator")
        tid, _, done, none = _finish_code(env, p, f"continue: {kind} line", {f"{kind}.py": 5}, kind=kind,
                                          labels=[f"continues:{parent}"])
        assert not none and "queued by the daemon" not in done["text"]
        assert Daemon(p.base)._code_change(p.db.task(tid)) is False
        p.db.update_task(tid, status="review")
        _ran(p, tid, time.time() - 1900)
    _sweep(Daemon(p.base))
    assert not p.db.q("SELECT id FROM tasks WHERE kind='review'")


def test_a_work_hop_that_hands_off_another_continue_hop_is_a_split_with_no_review(env):
    """#6378: the split gate keyed on kind 'code' while the review gate took work tasks, so a work hop that
    left its change unfinished got a review of a half-done head. _code_change gates both: the head is a
    split, no review is queued, and the next hop takes the branch over."""
    from ttp import chaincap
    p = make(env)
    _with_origin(env, clone=False)
    parent = p.db.add_task("caps work", "spec", kind="work", origin="coordinator")
    tid, branch, done, reviews = _finish_code(
        env, p, "continue: caps line", {"caps.py": 5}, kind="work", labels=[f"continues:{parent}"],
        result={"status": "done", "summary": "half done", "followups": [
            {"title": "continue: caps line part 2", "spec": "Finish the caps line on this branch, then hand off."}]})
    head = _git_out(p.root, "rev-parse", branch).strip()
    assert chaincap.split_head(p.db.task(tid)) == head and not reviews
    assert not p.db.q("SELECT id FROM tasks WHERE kind='review'") and f"Split at head {head[:12]}" in done["text"]


def test_code_change_is_any_code_task_and_a_work_task_with_a_diff_only(env):
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    for kind, want in (("review", False), ("harness", False), ("question", False), ("plan", False),
                       ("code", True), ("work", True)):
        tid, _, _ = _unreviewed(env, p, f"{kind} commits", kind=kind)
        assert d._code_change(p.db.task(tid)) is want, kind
    for kind, want in (("code", True), ("work", False)):   # no branch: a code task is still one, as before
        tid = p.db.add_task(f"{kind} no branch", "spec", kind=kind, origin="coordinator")
        assert d._code_change(p.db.task(tid)) is want, kind


def test_a_branchless_work_hand_off_gets_a_review_only_review_of_its_change_or_says_none_was_queued(env):
    """A work task with no branch never reached _auto_review (_code_change read only a branch diff), so its
    needs_review hand-off sat in review with no review and no word. With neither a PR nor a `published`
    change its hand-off says no review was queued; once it hands off a `published` change (or a PR) the
    sweep reviews it there, review only."""
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    tid = p.db.add_task("write the report", "spec", kind="work", origin="coordinator")
    p.db.update_task(tid, status="running")
    run_dir = env["tmp"] / f"run-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "needs_review", "summary": "report written"}))
    d = Daemon(p.base)
    d._finish_worker({"task": tid}, Usage(cost_usd=1.0), "ok", run_dir)
    ev = p.db.one("SELECT * FROM events WHERE task=? AND kind='task_review'", (tid,))
    assert p.db.task(tid)["status"] == "review" and "No review queued" in ev["text"] and ev["status"] == "queued"
    _ran(p, tid, time.time() - 1900)
    _sweep(d)
    assert not p.db.q("SELECT id FROM tasks WHERE kind='review'")
    p.db.update_task(tid, result=json.dumps({
        "status": "needs_review", "summary": "ok",
        "published": {"repo": "acme/widgets", "branch": "docs/x", "head": "cd" * 20}}))
    _sweep(d)
    (rev,) = _daemon_reviews(p, tid)
    assert "acme/widgets" in rev["spec"] and "cd" * 6 in rev["spec"]
    pr = p.db.add_task("open the docs PR", "spec", kind="work", origin="coordinator")
    p.db.update_task(pr, pr_url="https://github.com/acme/widgets/pull/7")
    assert d._code_change(p.db.task(pr)) is True
    # It reads the hand-off as _auto_review does: an invalid `published` entry is no change, a top-level
    # branch + head is one.
    bad = p.db.add_task("half a hand-off", "spec", kind="work", origin="coordinator")
    p.db.update_task(bad, result=json.dumps({"published": {"repo": "acme/widgets"}}))
    assert d._code_change(p.db.task(bad)) is False
    p.db.update_task(bad, result=json.dumps({"repo": "acme/widgets", "branch": "docs/y", "head": "ab" * 20}))
    assert d._code_change(p.db.task(bad)) is True
    p.db.update_task(bad, result=json.dumps({"published": {"repo": "acme/widgets"}, "branch": "docs/y", "head": "ab" * 20}))
    assert d._code_change(p.db.task(bad)) is False, "an invalid `published` entry wins over the top level, as there"


def test_a_finish_whose_diff_read_timed_out_gets_its_review_on_the_next_tick(env, monkeypatch):
    """A hand-off whose git read is cut off (the step budget, a slow disk: TimeoutExpired) queues no review
    then, but the next tick's retry_unread_reviews does, not the unreviewed sweep hours later. A read that
    times out again keeps it for the tick after; once queued, it is not retried."""
    import subprocess
    from ttp import worktree
    from ttp.daemon import Daemon, KV_REVIEW_UNREAD
    p = make(env)
    _with_origin(env, clone=False)
    # A slow disk cuts the reads of the finish, the review's own among them.
    real, cut = worktree.diff_lines, {"n": 2}

    def slow(*a, **k):
        if cut["n"]:
            cut["n"] -= 1
            raise subprocess.TimeoutExpired(["git", "diff"], 0)
        return real(*a, **k)
    monkeypatch.setattr(worktree, "diff_lines", slow)
    tid, _, done, reviews = _finish_code(env, p, "cut read", {"app.py": 5})
    assert not reviews and "queued by the daemon" not in done["text"]
    assert p.db.kv(KV_REVIEW_UNREAD) == [tid]
    d = Daemon(p.base)
    cut["n"] = 1   # timed out again: kept for the next tick
    assert d.retry_unread_reviews() == [] and p.db.kv(KV_REVIEW_UNREAD) == [tid]
    (rid,) = d.retry_unread_reviews()
    assert p.db.task(rid)["title"] == f"Review #{tid}: cut read" and p.db.kv(KV_REVIEW_UNREAD) == []
    assert d.retry_unread_reviews() == []
    assert len(p.db.q("SELECT id FROM tasks WHERE kind='review'")) == 1


def test_a_finish_with_its_round_slice_or_git_budget_spent_defers_its_review_to_the_next_tick(env):
    # #7690: a finish's last round (one that never aborts) past its strict slice gave _auto_review's
    # rev-parse a 0 s timeout. It still runs no git under the lock past the slice: the read is not started
    # (gitmemo.Spent, never 0 s), the task is kept unread and the next tick queues its review; so does a
    # transaction whose whole git budget is spent.
    from ttp import daemon as dm, gitmemo, gitreplay
    p = make(env)
    sliced = _unreviewed(env, p, "slice spent", age=5)[0]
    later = _unreviewed(env, p, "budget spent", age=5)[0]
    d = dm.Daemon(p.base)
    gitreplay.clear()
    with gitmemo.bounded(gitmemo.TX_GIT_S, gitmemo.TX_GIT_S), gitmemo.attempt(), \
            gitmemo.strict(0.0, abortable=False):
        assert d._auto_review(p.db.task(sliced), "slice spent works", add=True) is None
    gitreplay.clear()
    with gitmemo.bounded(gitmemo.TX_GIT_S, 0.0):
        time.sleep(0.01)
        assert d._auto_review(p.db.task(later), "budget spent works", add=True) is None
    assert p.db.kv(dm.KV_REVIEW_UNREAD) == sorted([sliced, later]) and not _daemon_reviews(p, sliced)
    assert "after 0 seconds" not in (p.logs / "daemon.log").read_text()
    assert len(d.retry_unread_reviews()) == 2, "the next tick queues both"
    assert len(_daemon_reviews(p, sliced)) == 1 and len(_daemon_reviews(p, later)) == 1


def test_a_finish_with_the_review_cap_full_gets_its_review_once_the_cap_allows_one(env, monkeypatch):
    """A finish whose review the rolling review cap holds marks the task review-pending (KV_REVIEW_UNREAD):
    while the cap stays full the next tick keeps it without a git read, and the first tick the cap allows
    queues its review, not the unreviewed sweep hours later."""
    from ttp import coordinator, worktree
    from ttp.daemon import Daemon, KV_REVIEW_UNREAD
    p = make(env)
    _with_origin(env, clone=False)
    real, full = coordinator.next_task_slot, {"on": True}
    monkeypatch.setattr(coordinator, "next_task_slot", lambda db, cap, now=None, review=False:
                        time.time() + 60 if review and full["on"] else real(db, cap, now, review))
    tid, _, done, reviews = _finish_code(env, p, "capped fix", {"app.py": 5})
    assert not reviews and p.db.kv(KV_REVIEW_UNREAD) == [tid]
    reads, diff = [], worktree.diff_lines
    monkeypatch.setattr(worktree, "diff_lines", lambda *a, **k: reads.append(1) or diff(*a, **k))
    d = Daemon(p.base)
    assert d.retry_unread_reviews() == [] and p.db.kv(KV_REVIEW_UNREAD) == [tid] and not reads
    full["on"] = False
    (rid,) = d.retry_unread_reviews()
    assert p.db.task(rid)["title"] == f"Review #{tid}: capped fix" and p.db.kv(KV_REVIEW_UNREAD) == []


def test_a_finish_reads_git_for_its_review_under_its_own_short_cap(env, monkeypatch):
    """The finish's review read runs under gitmemo.FINISH_REVIEW_GIT_S, not the finish transaction's whole
    budget: a slow read leaves the review to the next tick."""
    import sys
    from ttp import gitmemo, worktree
    from ttp.daemon import KV_REVIEW_UNREAD
    p = make(env)
    _with_origin(env, clone=False)
    caps, diff = [], worktree.diff_lines

    def read(*a, **k):   # the review's own reads only
        f, mine = sys._getframe(1), False
        while f is not None and not mine:
            f, mine = f.f_back, f.f_code.co_name == "_auto_review"
        if mine:
            caps.append(gitmemo.timeout(None, read=True))
        return diff(*a, **k)
    monkeypatch.setattr(worktree, "diff_lines", read)
    tid, _, _, reviews = _finish_code(env, p, "short read", {"app.py": 5})
    assert reviews and caps and all(c is not None and c <= gitmemo.FINISH_REVIEW_GIT_S for c in caps), caps
    assert gitmemo.FINISH_REVIEW_GIT_S < gitmemo.TX_GIT_S and not p.db.kv(KV_REVIEW_UNREAD)


def test_the_unreviewed_sweep_reads_every_head_in_one_git_call(env, monkeypatch):
    """sweep_unreviewed reads its tasks' branch heads in one batched cat-file (worktree.branch_heads),
    never one rev-parse per task, and still finds each task unreviewed."""
    import sys
    from ttp import daemon as dm, worktree
    p = make(env)
    tids = [_unreviewed(env, p, f"batched {n}")[0] for n in range(3)]
    calls, git, batches, heads = [], worktree._git, [], worktree.branch_heads
    monkeypatch.setattr(worktree, "_git", lambda *a, **k: (sys._getframe(1).f_code.co_name == "_unreviewed_skip"
                                                           and calls.append(a)) or git(*a, **k))
    monkeypatch.setattr(worktree, "branch_heads", lambda pr, b: batches.append(b) or heads(pr, b))
    d = dm.Daemon(p.base)
    d.cfg.setdefault("review", {})["unreviewed_per_pass"] = 5
    queued = []   # _auto_review reads its own head: only the sweep's own reads are counted
    monkeypatch.setattr(d, "_auto_review", lambda t, *a, **k: queued.append(t["id"]))
    d.sweep_unreviewed()
    assert sorted(queued) == tids
    assert len(batches) == 1 and sorted(batches[0]) == sorted(p.db.task(t)["branch"] for t in tids)
    assert not calls, "the sweep read a head on its own"


def test_a_worker_renaming_its_branch_in_its_worktree_still_gets_a_pushable_review_at_the_new_head(env):
    """The branch a worker renamed inside its worktree is recorded on the task before the review is
    queued: no external-repo wording, no no_push line."""
    from ttp.daemon import Daemon
    from ttp import extchange, worktree
    p = make(env)
    tid = p.db.add_task("renamed", "spec", kind="code", origin="coordinator")
    path, own = worktree.ensure(p, p.db.task(tid))
    _git_out(path, "branch", "-m", own, f"ttp/t{tid}-renamed-by-worker")
    head = _commit_file_in(path, "fix.txt")
    p.db.update_task(tid, branch=own, status="review", result=json.dumps({"status": "done", "summary": "ok"}))
    _ran(p, tid, time.time() - 1900)
    _sweep(Daemon(p.base))
    assert p.db.task(tid)["branch"] == f"ttp/t{tid}-renamed-by-worker"
    (rev,) = _daemon_reviews(p, tid)
    assert extchange.NO_PUSH_LINE not in rev["spec"] and extchange.REVIEW_ONLY not in rev["spec"]
    assert head[:7] in rev["spec"] or f"ttp/t{tid}-renamed-by-worker" in rev["spec"]


def test_a_failed_review_whose_branch_read_a_slice_cut_defers_its_fix_to_a_later_round(env):
    """A finish round's live-git slice cutting the failed review's branch read defers the fix
    (KV_FIX_RETRY) instead of raising review_nofix: no fix is queued, no event; the next round, with
    no slice over the read, queues the fix and re-review. A read that keeps being cut raises the
    event only at FIX_RETRY_MAX tries."""
    from ttp import gitmemo, gitreplay
    from ttp.daemon import Daemon, FIX_RETRY_MAX, KV_FIX_RETRY
    p = make(env)
    p.set_config("budget.max_tasks_per_24h", 1000)
    _with_origin(env, clone=False)
    cid, _, _, (rev,) = _finish_code(env, p, "a change", {"app.py": 20})
    p.db.update_task(rev["id"], status="failed", result=json.dumps(
        {"status": "changes_needed", "summary": "bug", "followups": [{"title": "bug", "spec": "fix it"}]}))
    d = Daemon(p.base)
    fups = [{"title": "bug", "spec": "fix it"}]

    def cut_read(body):
        gitreplay.clear()
        with gitmemo.bounded(gitmemo.TX_GIT_S, gitmemo.TX_GIT_S), gitmemo.attempt(), \
                gitmemo.strict(0.0, abortable=False):
            body()

    def first_cut():
        assert d._fix_failed_review(p.db.task(rev["id"]), fups, "bug") is None

    cut_read(first_cut)
    assert d._nofix == "" and d._fix_cut, "the cut read is a deferral, not a nofix"
    assert p.db.kv(KV_FIX_RETRY) and not p.db.q("SELECT * FROM events WHERE kind='review_nofix'")
    assert not p.db.q("SELECT id FROM tasks WHERE title LIKE ?", (f"Fix review #{rev['id']}:%",))
    # the next round: the read runs under no slice, so the fix and its re-review are queued
    d.retry_deferred_fixes()
    fix = p.db.one("SELECT * FROM tasks WHERE kind='code' AND title LIKE ?", (f"Fix review #{rev['id']}:%",))
    assert fix and p.db.kv(KV_FIX_RETRY) == {} and not p.db.q("SELECT * FROM events WHERE kind='review_nofix'")
    assert any(t["title"].startswith(f"Re-review #{rev['id']}:") for t in p.db.q("SELECT title FROM tasks"))
    # a read cut every round raises the event only at the bound, never before
    cid2, _, _, (rev2,) = _finish_code(env, p, "another change", {"app.py": 20})
    p.db.update_task(rev2["id"], status="failed", result=json.dumps(
        {"status": "changes_needed", "summary": "bug", "followups": [{"title": "bug", "spec": "fix it"}]}))
    cut_read(lambda: d._fix_failed_review(p.db.task(rev2["id"]), fups, "bug"))
    for _ in range(FIX_RETRY_MAX + 1):
        cut_read(d.retry_deferred_fixes)
    nofix = p.db.q("SELECT * FROM events WHERE kind='review_nofix' AND task=?", (rev2["id"],))
    assert len(nofix) == 1 and "was not read" in nofix[0]["text"]
    assert p.db.kv(KV_FIX_RETRY) == {}, "the bounded review is dropped once its event is raised"


def test_a_deferred_fix_replays_the_inputs_its_finish_passed(env, monkeypatch):
    """The retry of a cut fix read replays the finish's own _fix_failed_review call: a split review
    waiting as 'pushing' with approved members gets its fix from the stored follow-ups (a marker
    refusal's single fix, reuse_fix kept), never re-derived from the result, so a reviewer proposal
    the finish left out never becomes a fix and the review is never dropped for not being 'failed'."""
    from ttp import gitmemo, gitreplay
    from ttp.daemon import Daemon, KV_FIX_RETRY
    p = make(env)
    p.set_config("budget.max_tasks_per_24h", 1000)
    _with_origin(env, clone=False)
    _, _, _, (rev,) = _finish_code(env, p, "a change", {"app.py": 20})
    proposal = {"title": "rename helpers", "spec": "a reviewer proposal, not a fix"}
    marker = {"title": "resolve the conflict markers", "spec": "remove the conflict markers in app.py"}
    p.db.update_task(rev["id"], status="pushing", result=json.dumps(
        {"status": "changes_needed", "summary": "markers", "followups": [proposal, marker]}))
    d = Daemon(p.base)
    gitreplay.clear()
    with gitmemo.bounded(gitmemo.TX_GIT_S, gitmemo.TX_GIT_S), gitmemo.attempt(), \
            gitmemo.strict(0.0, abortable=False):
        assert d._fix_failed_review(p.db.task(rev["id"]), [marker], "markers",
                                    reuse_fix=True, approved=True) is None
    assert d._fix_cut and p.db.kv(KV_FIX_RETRY)[str(rev["id"])]["args"]["reuse_fix"] is True
    calls = []
    real = Daemon._fix_failed_review

    def spy(self, review, fups, summary, reuse_fix=False, approved=False):
        calls.append((review["id"], fups, summary, reuse_fix, approved))
        return real(self, review, fups, summary, reuse_fix=reuse_fix, approved=approved)

    monkeypatch.setattr(Daemon, "_fix_failed_review", spy)
    d.retry_deferred_fixes()
    assert calls == [(rev["id"], [marker], "markers", True, True)]
    fix = p.db.one("SELECT * FROM tasks WHERE kind='code' AND title LIKE ?", (f"Fix review #{rev['id']}:%",))
    assert fix and "conflict markers" in fix["spec"] and "reviewer proposal" not in fix["spec"]
    assert p.db.kv(KV_FIX_RETRY) == {} and not p.db.q("SELECT * FROM events WHERE kind='review_nofix'")


def test_a_failed_reviews_finish_says_its_fix_was_deferred(env, monkeypatch):
    """A finish whose fix read was cut says so in the failure event (the fix comes on a later tick,
    up to FIX_RETRY_MAX cut reads), instead of saying nothing about the fix."""
    from ttp.daemon import Daemon, FIX_RETRY_MAX

    def cut(self, review, fups, summary, reuse_fix=False, approved=False):
        self._nofix, self._fix_cut = "", "its branch was not read (git time budget)"

    monkeypatch.setattr(Daemon, "_fix_failed_review", cut)
    p = make(env)
    _, _, _, (rev,) = _finish_code(env, p, "a change", {"app.py": 20})
    ev = _fail_review(env, p, rev["id"], followups=[{"title": "bug", "spec": "fix it"}])
    assert "Fix deferred: its branch was not read (git time budget)" in ev["text"]
    assert f"after {FIX_RETRY_MAX} cut reads" in ev["text"] and "No automatic fix" not in ev["text"]


def test_a_sweep_queued_review_of_a_task_waiting_on_an_external_probe_is_ready_until_the_task_runs_again(env):
    """The task stays queued through its wait, so the review's dependency on it held the review back
    until the wait ended. A run started after the review was queued may move the head: the review waits."""
    from ttp import daemon as dm
    p = make(env)
    tid, branch, head = _unreviewed(env, p, "waits on a board", status="queued", age=7200, result={
        "status": "waiting", "summary": "x", "retry_when": "test -e /tmp/example-board-ready",
        "wait_kind": "external"})
    assert dm.Daemon(p.base).sweep_unreviewed(force=True) == [tid]
    (rev,) = _daemon_reviews(p, tid)
    assert rev["id"] in {t["id"] for t in p.db.ready_tasks()}
    # The task's own checks wait is no reason to review it before it ends.
    selfwait = _unreviewed(env, p, "waits on its checks", status="queued", age=7200, result={
        "status": "waiting", "summary": "x", "retry_when": "ttp checks --result x", "wait_kind": "self"})[0]
    held = p.db.add_task(f"Review #{selfwait}: waits on its checks", "s", kind="review", depends_on=[selfwait])
    assert held not in {t["id"] for t in p.db.ready_tasks()}
    p.db.x("INSERT INTO runs(task,role,provider,started,ended,status) VALUES(?,'worker','claude',?,NULL,'running')",
           (tid, rev["created"] + 1))
    assert rev["id"] not in {t["id"] for t in p.db.ready_tasks()}


def test_no_second_review_of_a_head_a_passed_review_already_accepted(env, monkeypatch):
    """A head kept off the push branch (`no_push`) that a done review already accepted under the
    project's check set is not queued for review again by a new hand-off or by the unreviewed
    sweep: the accepted verdict stands, since such a head is never delivered."""
    from ttp import reviewreuse
    from ttp.daemon import Daemon
    p, repo, origin, other = _push_setup(env, monkeypatch, ["true"])
    tid, branch, head = _unreviewed(env, p, "reviewed no-push head", age=1900, result={
        "status": "done", "summary": "notes only",
        "no_push": "every line it changes is one delivery.push_exclude_paths keeps off the push branch"})
    key = reviewreuse.check_key(Daemon(p.base).cfg)
    rid = p.db.add_task("re-review", "review it", kind="review", origin="coordinator",
                        labels=[reviewreuse.head_label(head, key)])
    p.db.update_task(rid, status="done", result=json.dumps({"status": "done", "verdict": "pass"}))
    # A new hand-off of the same task with the same head.
    run_dir = env["tmp"] / "run-second-handoff"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({
        "status": "done", "summary": "notes only, unchanged head",
        "no_push": "every line it changes is one delivery.push_exclude_paths keeps off the push branch"}))
    from ttp.providers.base import RunUsage as Usage
    Daemon(p.base)._finish_worker({"task": tid}, Usage(cost_usd=0.1), "ok", run_dir)
    assert Daemon(p.base).sweep_unreviewed(force=True) == [], "the sweep queues no review of the head either"
    assert not [r for r in _daemon_reviews(p, tid) if r["id"] != rid], "the accepted review stands for the head"


def _stacked_on(env, p, title, held_head, files, fork=True, **kw):
    """A task like _unreviewed whose branch starts at another task's unlanded head `held_head` (recorded as
    its fork point, as a stacked worktree's is, when `fork`), with one commit of its own writing `files`."""
    from ttp import worktree

    def edit(w):
        _git_out(w, "reset", "-q", "--hard", held_head)
        for name, text in files.items():
            (w / name).parent.mkdir(parents=True, exist_ok=True)
            (w / name).write_text(text)
    tid, branch, head = _unreviewed(env, p, title, edit=edit, **kw)
    if fork:
        worktree.record_fork_point(p.root, tid, held_head)
    return tid, branch, head


def test_the_unreviewed_sweep_queues_no_review_for_notes_only_commits_over_another_task_s_unlanded_head(env):
    """A waiting task whose branch is another task's unlanded head (held back by its own no_push) plus a
    commit touching only notes paths holds nothing of its own to land: no review, and the skip is logged.
    The same stack with a code commit of its own after a long outside wait still gets its review; after a
    short one it waits, unlogged."""
    from ttp import daemon as dm
    p = make(env)
    _with_origin(env)
    p.set_config("delivery.push_branch", "work")
    held, _, held_head = _unreviewed(env, p, "held land head", spec="Land it.\nno_push: held back by its review")
    wait = {"status": "waiting", "summary": "x", "retry_when": "test -e /tmp/example-board-ready",
            "wait_kind": "external"}
    notes = _stacked_on(env, p, "notes on top", held_head, {"NOTES.md": "n\n", f"tt-project/t{held}/a.log": "x\n"},
                        status="queued", age=7200, result=wait)[0]
    d = dm.Daemon(p.base)
    assert d.sweep_unreviewed(force=True) == [] and not _daemon_reviews(p, notes) and not _daemon_reviews(p, held)
    log = (p.logs / "daemon.log").read_text()
    assert f"task {notes}: queued, no review queued by the unreviewed sweep: " in log and "notes paths" in log
    code = _stacked_on(env, p, "code on top", held_head, {"NOTES.md": "n\n", "fix.py": "x = 1\n"},
                       status="queued", age=7200, result=wait)[0]
    fresh = _stacked_on(env, p, "fresh outside wait", held_head, {"fresh.py": "x = 2\n"},
                        status="queued", age=60, result=wait)[0]
    assert dm.Daemon(p.base).sweep_unreviewed(force=True) == [code]
    assert f"task {fresh}:" not in (p.logs / "daemon.log").read_text(), "a short outside wait is not logged"


def test_the_unreviewed_sweep_queues_no_review_for_an_urgent_task_waiting_on_its_own_jobs(env):
    """An urgent task's waiting hand-off is reviewed with no wait threshold, but not one whose probe tests
    only files its own jobs write (its run folder, its tt-project/t<N>/ folder): that wait is its own work."""
    import os
    from ttp import daemon as dm
    p = make(env)
    tid = _unreviewed(env, p, "urgent bench", status="queued", age=600, spec="urgent: a bench\nRun it.")[0]
    (run,) = p.db.q("SELECT id FROM runs WHERE task=?", (tid,))
    rundir = Path(p.db.path).parent / "runs" / str(run["id"])
    rundir.mkdir(parents=True)
    rel = lambda f: os.path.relpath(f, p.root)
    probe = (f"cd {p.root} && {{ test -e {rel(p.base / f't{tid}' / 'p.done')} || test -e {rel(rundir / 'seq.rc')}; }}"
             f" && echo done || {{ echo not yet; exit 1; }}")
    p.db.update_task(tid, result=json.dumps({"status": "waiting", "summary": "x", "retry_when": probe}))
    d = dm.Daemon(p.base)
    assert d.sweep_unreviewed(force=True) == [] and not _daemon_reviews(p, tid)
    assert (f"task {tid}: queued, no review queued by the unreviewed sweep: waits on its own work"
            in (p.logs / "daemon.log").read_text())
    # The same probe on a file outside its own folders is an outside wait: reviewed at once.
    p.db.update_task(tid, result=json.dumps({"status": "waiting", "summary": "x",
                                             "retry_when": probe.replace(rel(rundir / "seq.rc"), "/tmp/other.rc")
                                             .replace(rel(p.base / f"t{tid}" / "p.done"), "/tmp/other.done")}))
    assert d.sweep_unreviewed(force=True) == [tid]


def test_the_unreviewed_sweep_counts_a_live_task_s_branch_below_the_head_and_the_push_exclude_paths(env):
    """With no fork point recorded, a live task's branch below the head bounds the task's own commits, and a
    delivery.push_exclude_paths glob counts as a notes path."""
    from ttp import daemon as dm
    p = make(env)
    _with_origin(env)
    p.set_config("delivery.push_branch", "work")
    p.set_config("delivery.push_exclude_paths", ["logs/*.log"])
    held_head = _unreviewed(env, p, "live head", status="queued", spec="Land it.\nno_push: held back")[2]
    wait = {"status": "waiting", "summary": "x", "retry_when": "test -e /tmp/example-board-ready",
            "wait_kind": "external"}
    notes = _stacked_on(env, p, "log on top", held_head, {"logs/run.log": "x\n", "scratch/a.txt": "y\n"},
                        fork=False, status="queued", age=7200, result=wait)[0]
    assert dm.Daemon(p.base).sweep_unreviewed(force=True) == [] and not _daemon_reviews(p, notes)
    assert "past #" in (p.logs / "daemon.log").read_text()


def test_the_unreviewed_sweep_counts_the_approved_head_an_early_start_began_on(env):
    """A task started early on another change's approved head (its start_from label, no fork point) with only
    notes commits of its own gets no review, even once that other task is no longer live."""
    from ttp import daemon as dm
    p = make(env)
    _with_origin(env)
    p.set_config("delivery.push_branch", "work")
    held, _, held_head = _unreviewed(env, p, "approved head", status="done")
    notes = _stacked_on(env, p, "early notes", held_head, {"NOTES.md": "n\n"}, fork=False,
                        labels=[f"start_from:{held_head}"])[0]
    assert dm.Daemon(p.base).sweep_unreviewed(force=True) == [held] and not _daemon_reviews(p, notes)
    assert "past the approved head it started early on touch only notes paths" in (p.logs / "daemon.log").read_text()


def test_the_unreviewed_sweep_reviews_a_head_whose_live_continuer_sits_below_it(env):
    """A live continuer's branch below the head is this task's own work, never another task's: a code commit
    plus a notes commit past it still gets the head its review."""
    from ttp import daemon as dm, worktree
    p = make(env)
    _with_origin(env)
    p.set_config("delivery.push_branch", "work")
    tid, branch, code_head = _unreviewed(env, p, "code then notes")
    path, _ = worktree.ensure(p, p.db.task(tid))
    (path / "NOTES.md").write_text("n\n")
    _git_out(path, "add", ".")
    _git_out(path, *_IDENT, "commit", "-qm", "notes")
    cont = p.db.add_task("continue: run the record", "After this change is deployed, run the record command.",
                         kind="code", origin="coordinator", labels=[f"continues:{tid}"])
    _git_out(p.root, "branch", f"ttp/t{cont}-record", code_head)
    p.db.update_task(cont, branch=f"ttp/t{cont}-record")
    assert dm.Daemon(p.base).sweep_unreviewed(force=True) == [tid]


def test_the_unreviewed_sweep_counts_a_finished_task_s_unlanded_branch_and_a_carried_branch_set_by_an_update(env):
    """A notes-only commit over a branch no live task owns anymore (a finished task's unlanded head, no fork
    point recorded) or one a live task carries by an appended `pr_branch:` line still gets no review."""
    from ttp import daemon as dm
    p = make(env)
    _with_origin(env)
    p.set_config("delivery.push_branch", "work")
    wait = {"status": "waiting", "summary": "x", "retry_when": "test -e /tmp/example-board-ready",
            "wait_kind": "external"}
    held, _, held_head = _unreviewed(env, p, "finished head", status="done", spec="Land it.\nno_push: held back")
    notes = _stacked_on(env, p, "notes over finished", held_head, {"NOTES.md": "n\n"}, fork=False,
                        status="queued", age=7200, result=wait)[0]
    assert dm.Daemon(p.base).sweep_unreviewed(force=True) == [] and not _daemon_reviews(p, notes)
    assert f"task {notes}: queued, no review queued by the unreviewed sweep: " in (p.logs / "daemon.log").read_text()
    p.db.update_task(held, branch="")
    _git_out(p.root, "branch", "land-held", held_head)
    carrier = p.db.add_task("carry it", "Land it.\n\n## Update 2026-12-08\npr_branch: land-held\n", kind="code",
                            origin="coordinator")
    p.db.update_task(carrier, status="queued")
    later = _stacked_on(env, p, "notes over carried", held_head, {"NOTES.md": "m\n"}, fork=False,
                        status="queued", age=7200, result=wait)[0]
    assert dm.Daemon(p.base).sweep_unreviewed(force=True) == [] and not _daemon_reviews(p, later)
    assert f"task {later}: queued, no review queued by the unreviewed sweep: " in (p.logs / "daemon.log").read_text()


def test_the_unreviewed_sweep_reviews_a_notes_commit_over_the_branch_of_the_task_it_continues(env):
    """The branch of a finished task this one continues is its own chain's work, never another task's: a hop
    with only a notes commit past it still gets the chain's head its review."""
    from ttp import daemon as dm
    p = make(env)
    _with_origin(env)
    p.set_config("delivery.push_branch", "work")
    first, _, first_head = _unreviewed(env, p, "first part", status="done")
    hop = _stacked_on(env, p, "second part", first_head, {"NOTES.md": "n\n"}, fork=False,
                      status="queued", age=7200, labels=[f"continues:{first}"],
                      result={"status": "waiting", "summary": "x", "retry_when": "test -e /tmp/example-board-ready",
                              "wait_kind": "external"})[0]
    assert hop in dm.Daemon(p.base).sweep_unreviewed(force=True)
