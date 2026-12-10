# Batch run tests (batchrun.py) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file, and pytest
# collects these tests under its name. Add new tests of batch runs here.
from __future__ import annotations


def _batch_tasks(p, n=3, **kw):
    """`n` queued small code tasks; returns their rows."""
    ids = [p.db.add_task(f"small fix {i}", f"Fix it {i}.", kind="code", tier="standard",
                         origin="coordinator", **kw) for i in range(n)]
    return [p.db.task(i) for i in ids]


def _batch_daemon(p, monkeypatch, branch="ttp/t-lead"):
    """A daemon whose code tasks start in one fixed worktree and whose runs are only recorded."""
    from ttp.daemon import Daemon
    _no_events(p)
    p.db.x("UPDATE tasks SET status='done'")
    d = Daemon(p.base)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.base), branch))
    started = []
    monkeypatch.setattr(d, "start_run", lambda *a, **k: started.append((a, k)) or 0)
    return d, started


def test_batch_pick_takes_eligible_small_code_tasks(env):
    from ttp import batchrun
    p = make(env)
    lead, *rest = _batch_tasks(p, 4)
    got = batchrun.pick(p, p.config(), lead, [lead, *rest])
    assert [t["id"] for t in got] == [t["id"] for t in rest]
    # batch_max caps it; off takes none; a non-code lead takes none.
    cfg = p.config()
    cfg["dispatch"] = {"batch": True, "batch_max": 2}
    assert len(batchrun.pick(p, cfg, lead, rest)) == 2
    cfg["dispatch"] = {"batch": False, "batch_max": 5}
    assert batchrun.pick(p, cfg, lead, rest) == []
    assert batchrun.pick(p, p.config(), dict(lead, kind="work"), rest) == []


def test_batch_pick_leaves_out_resourced_deep_pinned_and_held(env):
    from ttp import batchrun
    p = make(env)
    lead, ok = _batch_tasks(p, 2)
    deep = dict(ok, id=900, tier="deep")
    dev = dict(ok, id=901, labels=json.dumps(["resource:box-device"]))   # a resource the lead lacks
    user_deep = dict(ok, id=902, labels=json.dumps(["user_deep"]))
    pinned = dict(ok, id=903, model="other-model")
    own = dict(ok, id=904, branch="ttp/t904")
    fix = dict(ok, id=905, spec="pr_branch: ttp/t1\nfix it")
    work = dict(ok, id=906, kind="work")
    other_repo = dict(ok, id=907, labels=json.dumps(["pr_fix:org/other#3"]))
    spent = dict(ok, id=908, budget_usd=2.0, spent_usd=2.0)
    running = dict(ok, id=909, status="running")
    urgent = dict(ok, id=912, priority=1)   # urgent work never waits behind a lower lead
    got = batchrun.pick(p, p.config(), lead, [deep, dev, user_deep, pinned, own, fix, work, other_repo,
                                              spent, running, urgent, ok])
    assert [t["id"] for t in got] == [ok["id"]]
    # Independent urgent siblings each start their own run: none waits behind another's steps.
    urgent_lead = dict(lead, priority=1)
    assert batchrun.pick(p, p.config(), urgent_lead, [urgent, ok]) == []
    # A deep lead takes deep (and user_deep) work too; the default takes up to 20.
    deep_lead = dict(lead, tier="deep")
    assert {t["id"] for t in batchrun.pick(p, p.config(), deep_lead, [deep, user_deep, ok])} == {900, 902, ok["id"]}
    many = [dict(ok, id=1000 + i) for i in range(25)]
    assert len(batchrun.pick(p, p.config(), lead, many)) == 20
    # Almost ready: one waiting only on the lead or another member joins after it; one waiting on
    # anything else, or on a member the cap left out, does not.
    after = dict(ok, id=1100, priority=3)
    after2 = dict(ok, id=1101, priority=3)
    stray = dict(ok, id=1102, priority=3)
    got = batchrun.pick(p, p.config(), lead, [after, after2, stray, ok],
                        waiting={1100: {lead["id"]}, 1101: {1100}, 1102: {4242}})
    assert {t["id"] for t in got} == {1100, 1101, ok["id"]} and [t["id"] for t in got].index(1101) > [t["id"] for t in got].index(1100)
    cfg = p.config()
    cfg["dispatch"] = {"batch": True, "batch_max": 1}
    assert [t["id"] for t in batchrun.pick(p, cfg, lead, [after2, ok], waiting={1101: {1100}})] == [ok["id"]]
    # An exclusive lead takes no batch.
    assert batchrun.pick(p, p.config(), dict(lead, labels=json.dumps(["exclusive:box"])), [ok]) == []
    # A task whose files a running task on another branch changes stays out; on the lead's branch it may join.
    (p.root / "pkg").mkdir(exist_ok=True)
    (p.root / "pkg" / "mod.py").write_text("x = 1\n")
    near = dict(ok, id=910, spec="Change pkg/mod.py.")
    busy = {"id": 911, "spec": "Rework pkg/mod.py.", "branch": "ttp/t911"}
    assert batchrun.pick(p, p.config(), lead, [near], inflight=[busy]) == []
    assert [t["id"] for t in batchrun.pick(p, p.config(), dict(lead, branch="ttp/t911"), [near],
                                           inflight=[busy])] == [910]


def test_batch_pick_keeps_urgent_and_routine_work_in_separate_runs(env):
    from ttp import batchrun, obligations
    p = make(env)
    _, base, owned = _batch_tasks(p, 3)
    row = lambda i, **kw: dict(base, id=i, **kw)
    ids = lambda got: sorted(t["id"] for t in got)
    p1, p1b, flagged = row(101, priority=1), row(102, priority=1), row(103, priority=2, spec="urgent: now\nFix it.")
    p2, p3, p3b, p3c = row(105, priority=2), row(106, priority=3), row(107, priority=3), row(108, priority=3)
    mid = p.db.post("in", "please fix it", chat="c1")
    obligations.add_order(p, "fix it", mid, [owned["id"]], action_class="change")
    ordered = dict(owned, priority=2)   # a user order's task is urgent whatever its priority
    negated = row(109, priority=3, spec="urgent: none\nTidy.")   # a negated line: routine, as dispatch reads it
    # (a) an urgent lead takes no routine task; (b) independent urgent tasks, whatever makes them urgent,
    # start their own runs; (c) one that waits on the lead (same orders) joins it, after it.
    assert batchrun.pick(p, p.config(), p1, [p2, p3, p1b, flagged, ordered, negated]) == []
    assert ids(batchrun.pick(p, p.config(), p1, [p2, p3, p1b, flagged], waiting={102: {101}})) == [102]
    # A task an urgent one waits on is urgent too (dispatch's inherited rank): it runs with urgent work only.
    need = p.db.add_task("prerequisite", "Fix it.", kind="code", tier="standard", priority=3, origin="coordinator")
    p.db.add_task("wants it", "Fix it.", kind="code", tier="standard", priority=1, origin="coordinator",
                  depends_on=json.dumps([need]))
    prereq = row(need, priority=3)
    assert need in ids(batchrun.pick(p, p.config(), p1, [prereq, p3], waiting={need: {101}}))
    assert need not in ids(batchrun.pick(p, p.config(), p3, [prereq, p3b]))
    # A routine lead takes no urgent task; (c) routine tasks batch as before, a negated `urgent:` line included.
    assert ids(batchrun.pick(p, p.config(), p3, [p1, flagged, ordered, p2, p3b, p3c, negated])) == [105, 107, 108, 109]


def test_batch_pick_takes_members_whose_resources_the_lead_holds(env):
    from ttp import batchrun
    p = make(env)
    lead, ok = _batch_tasks(p, 2)
    lead = dict(lead, labels=json.dumps(["resource:box-a", "resource:box-b", "needs_device"]))
    subset = dict(ok, id=930, labels=json.dumps(["resource:box-a", "needs_device"]))
    bare = dict(ok, id=931)
    more = dict(ok, id=932, labels=json.dumps(["resource:box-a", "resource:box-c"]))
    excl = dict(ok, id=933, labels=json.dumps(["exclusive:box-a"]))
    dev_only = dict(ok, id=934, labels=json.dumps(["needs_device"]))
    got = batchrun.pick(p, p.config(), lead, [subset, bare, more, excl, dev_only])
    assert {t["id"] for t in got} == {930, 931, 934}
    # A lead without a device takes no member that needs one.
    plain = dict(lead, labels=json.dumps(["resource:box-a"]))
    assert {t["id"] for t in batchrun.pick(p, p.config(), plain, [subset, bare, dev_only])} == {931}


def test_batch_prompt_runs_shared_steps_once(env):
    from ttp import batchrun
    p = make(env)
    lead, *rest = _batch_tasks(p, 3)
    block = batchrun.prompt_block(p, lead, rest, "ttp/t-lead")
    assert "one focused test gate" in block and "one device smoke" in block
    assert "send one request carrying every task's commits" in block and "never one request per task" in block


def test_a_started_run_records_the_prompt_cap_cuts_and_the_text_appended_past_it(env, monkeypatch):
    """The run's note counts what the daemon appends after the prompt is fitted (a batch block here) in
    `appended` and in `over`, which is what the whole prompt weighs past worker.prompt_max_bytes."""
    from ttp import promptdrift
    p = make(env)
    p.set_config("worker.prompt_max_bytes", 6000)
    d, started = _batch_daemon(p, monkeypatch)
    urgent = p.db.add_task("urgent fix", "Fix now.", kind="code", tier="standard", origin="user", priority=1,
                           budget_usd=8.0)
    _batch_tasks(p, 2, budget_usd=4.0, priority=1, depends_on=[urgent])
    d.dispatch()
    (args, kw), = [(a, k) for a, k in started if k["task"]["id"] == urgent]
    cuts = kw["note"]["prompt_cuts"]
    block = args[1][args[1].index(f"## Batch run b{urgent}"):]
    assert cuts["appended"] >= len(block.encode())
    fitted = promptdrift.counted_size(p, kw["append_system"], args[1][:len(args[1]) - cuts["appended"]])
    assert cuts["over"] == fitted + cuts["appended"] - 6000 > 0


def test_batch_pick_orders_related_priority_and_dependency(env):
    from ttp import batchrun
    p = make(env)
    (p.root / "pkg").mkdir(exist_ok=True)
    (p.root / "pkg" / "mod.py").write_text("x = 1\n")
    lead, a, b, c = _batch_tasks(p, 4)
    lead = dict(lead, spec="Fix pkg/mod.py.")
    a = dict(a, priority=2)
    b = dict(b, priority=3, spec="Also touch pkg/mod.py.")   # related: first, whatever its priority
    c = dict(c, priority=3, depends_on=json.dumps([a["id"]]))
    late = dict(c, id=a["id"] - 1, priority=2, depends_on=json.dumps([c["id"]]))   # after what it needs
    got = [t["id"] for t in batchrun.pick(p, p.config(), lead, [c, a, b])]
    assert got == [b["id"], a["id"], c["id"]]
    assert [t["id"] for t in batchrun.order([late, c])] == [c["id"], late["id"]]


def test_batch_run_shares_one_worktree_and_branch(env, monkeypatch):
    from ttp import batchrun
    p = make(env)
    d, started = _batch_daemon(p, monkeypatch)
    urgent = p.db.add_task("urgent fix", "Fix now.", kind="code", tier="standard", origin="user", priority=1,
                           budget_usd=8.0)
    mates = [t["id"] for t in _batch_tasks(p, 2, budget_usd=4.0, priority=1, depends_on=[urgent])]
    deep = p.db.add_task("big redesign", "Redo it.", kind="code", tier="deep", origin="coordinator")
    d.dispatch()
    lead_runs = [(a, k) for a, k in started if k["task"]["id"] == urgent]
    (args, kw), = lead_runs   # the urgent task leads, and its batch is one run
    assert kw["note"]["batch"] == {"id": f"b{urgent}", "members": mates}
    assert f"## Batch run b{urgent}" in args[1] and all(f"### Task #{m}:" in args[1] for m in mates)
    assert "Task: #" not in args[1] and "\"commits\"" in args[1]   # no task number in commit messages (note f13bad0cfa7b8a9c)
    assert kw["budget_usd"] == pytest.approx(16.0)   # 8 + 4 + 4, under the deep cap
    assert all(k["task"]["id"] not in mates for _, k in started)   # no second run for a member
    for m in mates:
        t = p.db.task(m)
        assert t["status"] == "running" and t["branch"] == "ttp/t-lead"
        assert t["blocked_reason"] == f"in batch run b{urgent} led by #{urgent}"
    assert p.db.task(deep)["status"] != "running" or not batchrun.members_of(p.db, deep)
    assert batchrun.view(p.db, urgent) == {"id": f"b{urgent}", "members": mates}
    assert batchrun.words(batchrun.view(p.db, urgent)) == f" (batch b{urgent}: +#{mates[0]}, #{mates[1]})"
    assert batchrun.members_of(p.db, mates[1])["lead"] == urgent
    # Members are not orphans while the lead runs: reconcile leaves them running.
    p.db.x("INSERT INTO runs(task,role,provider,status,started) VALUES(?,'worker','claude','running',?)",
           (urgent, time.time()))
    d.reconcile_tasks()
    assert all(p.db.task(m)["status"] == "running" for m in mates)
    # A wake of the lead never forms a second batch.
    assert d._batch_members(p.db.task(urgent), [p.db.task(deep)], set(), {}) == []


def test_urgent_task_and_a_ready_routine_task_start_two_runs(env, monkeypatch):
    from ttp import batchrun
    p = make(env)
    d, started = _batch_daemon(p, monkeypatch)
    urgent = p.db.add_task("urgent fix", "Fix now.", kind="code", tier="standard", origin="user", priority=1)
    routine = p.db.add_task("routine fix", "Tidy up.", kind="code", tier="standard", origin="coordinator",
                            priority=2)
    d.dispatch()
    assert sorted(k["task"]["id"] for _, k in started) == [urgent, routine]
    assert batchrun.view(p.db, urgent) is None and batchrun.members_of(p.db, routine) is None


def test_urgent_batch_run_never_pulls_in_a_routine_task_that_became_ready(env, monkeypatch):
    from ttp import batchrun
    p = make(env)
    d, started = _batch_daemon(p, monkeypatch)
    lead = p.db.add_task("urgent fix", "Fix now.", kind="code", tier="standard", origin="user", priority=1)
    mate = p.db.add_task("urgent mate", "Fix too.", kind="code", tier="standard", origin="user", priority=1,
                         depends_on=[lead])
    d.dispatch()
    assert batchrun.view(p.db, lead) == {"id": f"b{lead}", "members": [mate]}
    late = p.db.add_task("routine fix", "Tidy up.", kind="code", tier="standard", origin="coordinator", priority=2)
    # The urgent lead's run is live: a task that became ready since is never added to it.
    assert d._batch_members(p.db.task(lead), [p.db.task(late)], set(), {}) == []
    assert batchrun.view(p.db, lead) == {"id": f"b{lead}", "members": [mate]}


def test_batch_settle_isolates_failed_and_blocked_members(env, monkeypatch):
    from ttp import batchrun
    from ttp.db import dump_result, load_result
    p = make(env)
    d, started = _batch_daemon(p, monkeypatch)
    lead, ok, bad, stuck, quiet = _batch_tasks(p, 5)
    d.dispatch()
    (_, kw), = started
    assert kw["note"]["batch"]["members"] == [ok["id"], bad["id"], stuck["id"], quiet["id"]]
    members = [{"id": ok["id"], "status": "done", "summary": "fixed it", "followups": ["later: x"]},
               {"id": f"#{bad['id']}", "status": "failed", "reason": "test kept failing"},
               {"id": stuck["id"], "status": "blocked", "reason": "needs a decision"}]
    p.db.update_task(lead["id"], status="waiting")
    assert batchrun.tend(p) == []   # a waiting lead still holds them
    p.db.update_task(lead["id"], status="done", result=dump_result({"status": "done", "members": members}))
    d.reconcile_tasks()
    t = p.db.task(ok["id"])
    assert t["status"] == "done" and t["branch"] == "ttp/t-lead"
    assert load_result(t["result"])["summary"] == "fixed it"
    assert load_result(t["result"])["batch"]["lead"] == lead["id"]
    t = p.db.task(bad["id"])   # failed: back to the queue alone, off the batch's branch
    assert t["status"] == "queued" and t["branch"] is None and "test kept failing" in load_result(t["result"])["summary"]
    t = p.db.task(stuck["id"])
    assert t["status"] == "blocked" and t["blocked_reason"] == "needs a decision"
    t = p.db.task(quiet["id"])   # no outcome: queued again
    assert t["status"] == "queued" and "no outcome" in load_result(t["result"])["summary"]
    # The record stays readable for the batch's review and checks, never settles twice, and shows no live run.
    rec = batchrun.members_of(p.db, ok["id"], settled=True)
    assert rec["outcomes"] == {str(ok["id"]): "done", str(bad["id"]): "queued", str(stuck["id"]): "blocked",
                               str(quiet["id"]): "queued"}
    assert batchrun.members_of(p.db, ok["id"]) is None and batchrun.view(p.db, lead["id"]) is None
    assert batchrun.settle(p, lead["id"]) == []
    # A failed lead sends every member back.
    lead2, m2 = _batch_tasks(p, 2)
    batchrun.record(p.db, lead2, [m2], "ttp/t-two", p.config())
    p.db.update_task(m2["id"], status="running", branch="ttp/t-two")
    p.db.update_task(lead2["id"], status="failed")
    (got,) = batchrun.tend(p)
    assert got[:2] == (m2["id"], "queued") and "requeued alone" in got[2]
    assert p.db.task(m2["id"])["branch"] is None
    # Outcomes handed off in a waiting hand-off's on_pass count, read from the run's result.json.
    lead3, m3 = _batch_tasks(p, 2)
    batchrun.record(p.db, lead3, [m3], "ttp/t-three", p.config())
    p.db.update_task(m3["id"], status="running", branch="ttp/t-three")
    run_dir = env["tmp"] / "run-batch-three"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "waiting", "on_pass": {
        "status": "done", "members": [{"id": m3["id"], "status": "done", "summary": "ok"}]}}))
    p.db.x("INSERT INTO runs(task,role,provider,status,started,dir) VALUES(?,'worker','claude','ok',?,?)",
           (lead3["id"], time.time(), str(run_dir)))
    p.db.update_task(lead3["id"], status="done")
    assert [r[:2] for r in batchrun.tend(p)] == [(m3["id"], "done")]


def _land_member_commits(p, ids, branch="land"):
    """A push branch `branch` (no remote: the local ref) with one commit per task id carrying its
    `Task: #<id>` trailer, as a batch run commits each member."""
    p.set_config("delivery.push_branch", branch)
    root = str(p.root)
    git = lambda *a: subprocess.run(["git", "-C", root, *a], capture_output=True, text=True, check=True).stdout
    if subprocess.run(["git", "-C", root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}"],
                      capture_output=True).returncode:
        git("branch", branch, "HEAD")
    tip = git("rev-parse", f"refs/heads/{branch}").strip()
    for tid in ids:
        tree = git("rev-parse", f"{tip}^{{tree}}").strip()
        tip = git("commit-tree", tree, "-p", tip, "-m", f"fix {tid}\n\nTask: #{tid}").strip()
    git("update-ref", f"refs/heads/{branch}", tip)
    return tip


def test_batch_members_whose_commits_landed_close_with_the_lead(env, monkeypatch):
    # A lead asleep on its own wait (a detached push: a waiting hand-off, stored as queued) still holds
    # its members; once it lands with a hand-off that names no `members`, each member whose own
    # `Task: #<id>` commit is on the push branch is done as landed, and none is requeued.
    from ttp import batchrun
    from ttp.db import dump_result, load_result
    p = make(env)
    lead, a, b = _batch_tasks(p, 3)
    batchrun.record(p.db, lead, [a, b], "ttp/t-lead", p.config())
    for m in (a, b):
        p.db.update_task(m["id"], status="running", branch="ttp/t-lead")
    p.db.update_task(lead["id"], status="queued", result=dump_result({"status": "waiting", "retry_when": "x"}))
    assert batchrun.tend(p) == [] and {a["id"], b["id"]} <= batchrun.held(p.db)
    _land_member_commits(p, [lead["id"], a["id"], b["id"]])
    p.db.update_task(lead["id"], status="done", result=dump_result({"status": "done", "summary": "pushed"}))
    got = batchrun.tend(p)
    assert [r[:2] for r in got] == [(a["id"], "done"), (b["id"], "done")]
    assert all("on the push branch: closed as landed" in r[2] for r in got)
    for m in (a, b):
        t = p.db.task(m["id"])
        assert t["status"] == "done" and load_result(t["result"])["landed"]
    assert batchrun.batch_of(p.db, lead["id"])["outcomes"] == {str(a["id"]): "done", str(b["id"]): "done"}


def _settled_pair(p, monkeypatch):
    """A lead and one member of a batch run on ttp/t-lead, both handed off done and settled; the daemon
    whose reconcile_tasks judges their landing, with its review queueing recorded."""
    from ttp import batchrun
    from ttp.db import dump_result
    d, _ = _batch_daemon(p, monkeypatch)
    lead, m = _batch_tasks(p, 2)
    batchrun.record(p.db, lead, [m], "ttp/t-lead", p.config())
    p.db.update_task(m["id"], status="running", branch="ttp/t-lead")
    p.db.update_task(lead["id"], status="done", branch="ttp/t-lead", result=dump_result(
        {"status": "done", "members": [{"id": m["id"], "status": "done", "summary": "fixed it"}]}))
    reviews = []
    monkeypatch.setattr(d, "_auto_review", lambda t, summary, add=True: reviews.append((t["id"], summary)) or (999, True))
    d.reconcile_tasks()
    assert p.db.task(m["id"])["status"] == "done"
    return d, lead, m, reviews


def _push_row(p, task, head, landed_sha, branch="ttp/t-lead"):
    now = time.time()
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, landed_sha, created, updated) "
           "VALUES(?,?,?,?,?,?,?,?)", (task, branch, head, "land", "landed", landed_sha, now, now))


def test_batch_member_left_out_of_the_approved_head_is_not_landed_and_gets_its_review(env, monkeypatch):
    # A review approved only the lead's commit of a two-member batch and the push queue landed
    # it. The member shares the branch, but its own commit is not on the push branch: it is not landed
    # (`ttp landed --task` and deadwait read landed.recorded), its record says so, and its review is queued.
    from ttp import landed
    from ttp.db import load_result
    p = make(env)
    d, lead, m, reviews = _settled_pair(p, monkeypatch)
    assert landed.recorded(p.db, m["id"]) == ([], "")
    tip = _land_member_commits(p, [lead["id"]])
    review = p.db.add_task(f"Review #{lead['id']}: x", "Review it.", kind="review", origin="daemon")
    _push_row(p, review, tip, tip)
    d.reconcile_tasks()
    res = load_result(p.db.task(m["id"])["result"])
    assert "not landed" in res["left_out"]["why"] and "landed" not in res
    assert landed.recorded(p.db, m["id"]) == ([], "")
    assert reviews == [(m["id"], res["left_out"]["why"])]
    ev = p.db.one("SELECT * FROM events WHERE kind='batch_member_left_out'")
    assert ev["task"] == m["id"] and "review #999" in ev["text"]
    d.reconcile_tasks()   # judged once
    assert len(reviews) == 1
    # Its own review lands it: that landing is its own.
    own = p.db.add_task(f"Review #{m['id']}: x", "Review it.", kind="review", origin="daemon")
    _push_row(p, own, "f" * 40, "e" * 40)
    assert landed.recorded(p.db, m["id"])[0] == ["e" * 40]


def test_batch_whose_head_lands_marks_every_member_landed(env, monkeypatch):
    from ttp import landed
    from ttp.db import load_result
    p = make(env)
    d, lead, m, reviews = _settled_pair(p, monkeypatch)
    tip = _land_member_commits(p, [lead["id"], m["id"]])
    review = p.db.add_task(f"Review #{lead['id']}: x", "Review it.", kind="review", origin="daemon")
    _push_row(p, review, tip, tip)
    d.reconcile_tasks()
    res = load_result(p.db.task(m["id"])["result"])
    assert res["landed"] == tip and "left_out" not in res and reviews == []
    assert landed.recorded(p.db, m["id"]) == ([tip], "its own commit on the push branch")


def test_batch_member_marked_failed_is_requeued_alone(env):
    # A member the hand-off marks failed goes back to the queue alone, even beside landed ones, and a
    # `members` list written as a string still counts.
    from ttp import batchrun
    from ttp.db import dump_result, load_result
    p = make(env)
    lead, ok, bad = _batch_tasks(p, 3)
    batchrun.record(p.db, lead, [ok, bad], "ttp/t-lead", p.config())
    for m in (ok, bad):
        p.db.update_task(m["id"], status="running", branch="ttp/t-lead")
    _land_member_commits(p, [lead["id"], ok["id"]])
    members = repr([{"id": ok["id"], "status": "done"}, {"id": bad["id"], "status": "failed", "reason": "flaky"}])
    p.db.update_task(lead["id"], status="done", result=dump_result({"status": "done", "members": members}))
    got = {r[0]: r for r in batchrun.tend(p)}
    assert got[ok["id"]][1] == "done" and got[bad["id"]][1] == "queued"
    assert "flaky (marked failed): requeued alone" == got[bad["id"]][2]
    t = p.db.task(bad["id"])
    assert t["status"] == "queued" and t["branch"] is None
    assert load_result(t["result"])["status"] == "requeued"


def test_requeued_batch_member_that_landed_since_is_closed_at_dispatch(env, monkeypatch):
    # A member requeued while its commit was not on the push branch yet is closed as landed when
    # dispatch next picks it, with no run started; one still not landed starts as usual.
    from ttp import batchrun
    from ttp.db import load_result
    p = make(env)
    d, started = _batch_daemon(p, monkeypatch)
    lead, m, other = _batch_tasks(p, 3)
    p.set_config("dispatch.batch", False)
    batchrun.record(p.db, lead, [m, other], "ttp/t-lead", p.config())
    for t in (m, other):
        p.db.update_task(t["id"], status="running", branch="ttp/t-lead")
    p.db.update_task(lead["id"], status="failed")
    _land_member_commits(p, [])   # a push branch with neither member on it yet
    assert sorted(r[:2] for r in batchrun.tend(p)) == [(m["id"], "queued"), (other["id"], "queued")]
    _land_member_commits(p, [m["id"]])   # the lead's work landed later (a push queue batch)
    d.dispatch()
    t = p.db.task(m["id"])
    assert t["status"] == "done" and "closed as landed, not run again" in load_result(t["result"])["summary"]
    assert [k["task"]["id"] for _, k in started] == [other["id"]]


def test_batch_cost_split_pro_rata(env):
    from ttp import batchrun
    p = make(env)
    lead, a, b = _batch_tasks(p, 3)
    p.db.update_task(lead["id"], budget_usd=8.0)
    p.db.update_task(a["id"], budget_usd=4.0)
    lead, a = p.db.task(lead["id"]), p.db.task(a["id"])
    assert batchrun.split_cost(9.0, {1: 6.0, 2: 3.0}) == {1: 6.0, 2: 3.0}
    assert batchrun.split_cost(2.0, {1: 0.0, 2: 0.0}) == {1: 1.0, 2: 1.0}
    # b has no budget: its tier's default (standard 8) weighs it.
    batchrun.record(p.db, lead, [a, b], "ttp/t-lead", p.config())
    p.db.update_task(lead["id"], spent_usd=10.0)   # the run's cost, booked to the lead as usual
    shares = batchrun.book(p.db, lead["id"], 10.0)
    assert shares == pytest.approx({lead["id"]: 4.0, a["id"]: 2.0, b["id"]: 4.0})
    assert p.db.task(lead["id"])["spent_usd"] == pytest.approx(4.0)
    assert p.db.task(a["id"])["spent_usd"] == pytest.approx(2.0)
    assert p.db.task(b["id"])["spent_usd"] == pytest.approx(4.0)
    assert batchrun.batch_of(p.db, lead["id"])["spent"] == {str(lead["id"]): 4.0, str(a["id"]): 2.0,
                                                           str(b["id"]): 4.0}
    # The run's budget: the members' remaining budgets added, capped at three times the deep tier's default.
    a = p.db.task(a["id"])
    assert batchrun.budget(p.config(), lead, 8.0, [a]) == pytest.approx(10.0)   # a spent 2 of 4
    big = dict(b, budget_usd=40.0, spent_usd=0)
    assert batchrun.budget(p.config(), lead, 8.0, [a, big]) == pytest.approx(50.0)
    assert batchrun.budget(p.config(), lead, 8.0, [a, big, big]) == pytest.approx(75.0)
    assert batchrun.timeout_s(p.config(), "standard", 2) == 7200 and batchrun.timeout_s(p.config(), "standard", 20) == 14400


def test_batch_never_leads_or_takes_a_task_with_a_branch_of_its_own():
    # A PR's or another task's branch never collects other tasks' commits: a task with a pr_branch
    # line or label, a PR fix, a continuation or an open PR neither leads nor joins; a lead's own
    # recorded branch is its batch's.
    from ttp import batchrun
    plain = {"id": 1, "labels": "[]", "spec": "s"}
    assert not batchrun.own_branch(plain)
    assert not batchrun.own_branch(dict(plain, branch="ttp/t1-x"), recorded=False)
    assert batchrun.own_branch(dict(plain, branch="ttp/t1-x"))
    assert batchrun.own_branch(dict(plain, pr_url="https://example.invalid/pull/1"), recorded=False)
    assert batchrun.own_branch(dict(plain, spec="pr_branch: feat/x"), recorded=False)
    for lb in ("pr_branch:feat/x", "pr_fix:acme/widgets#7", "continues:5"):
        assert batchrun.own_branch(dict(plain, labels=f'["{lb}"]'), recorded=False), lb
    # A no_push line is a delivery route of its own: it never shares a run with push-queue work.
    assert batchrun.own_branch(dict(plain, spec="Fix it.\n  no_push: local commits on the PR branch"), recorded=False)
    assert not batchrun.own_branch(dict(plain, spec="Mention no_push: in the docs."), recorded=False)


def test_batch_keeps_delivery_routes_and_separate_urgent_orders_apart(env):
    # A no_push feature-branch task urgent for one user order, plus two push-queue tasks urgent for
    # another: three runs, in parallel. Same-order urgent work that waits on the lead still joins it;
    # small routine tasks still batch, a no_push one aside.
    from ttp import batchrun, obligations
    p = make(env)
    a, b, c, d, e = _batch_tasks(p, 5)
    order = lambda text, *tids: obligations.add_order(p, text, p.db.post("in", text, chat="c1"), list(tids),
                                                      action_class="change")
    order("land the PR work", a["id"])
    order("routing live today", b["id"], c["id"], d["id"])
    kept_off = dict(a, priority=1, spec="no_push: local commits only\nFix the PR.")
    routing, lost = dict(b, priority=1), dict(c, priority=1)
    ids = lambda got: [t["id"] for t in got]
    assert batchrun.pick(p, p.config(), kept_off, [routing, lost]) == []
    assert batchrun.pick(p, p.config(), routing, [kept_off, lost]) == []
    assert batchrun.pick(p, p.config(), routing, [kept_off, lost], waiting={a["id"]: {b["id"]}}) == []
    # A task of another order waiting on the lead stays out; one of the lead's own order joins after it.
    other = dict(e, priority=1)
    order("something else", e["id"])
    assert batchrun.pick(p, p.config(), routing, [other], waiting={e["id"]: {b["id"]}}) == []
    then = dict(d, priority=1)
    assert ids(batchrun.pick(p, p.config(), routing, [then, other],
                             waiting={d["id"]: {b["id"]}, e["id"]: {b["id"]}})) == [d["id"]]
    # Routine work batches as before; a routine no_push task neither leads nor joins.
    r1, r2, r3 = (dict(x, id=x["id"] + 100) for x in (a, b, c))
    assert ids(batchrun.pick(p, p.config(), r1, [r2, r3])) == [r2["id"], r3["id"]]
    kept_r = dict(r3, spec="no_push: notes only\nWrite it.")
    assert ids(batchrun.pick(p, p.config(), r1, [r2, kept_r])) == [r2["id"]]
    assert batchrun.pick(p, p.config(), kept_r, [r1, r2]) == []


def test_batch_members_land_by_their_own_commits_or_rebased_copies_with_no_trailer(env, monkeypatch, tmp_path):
    """Upstream note f13bad0cfa7b8a9c: a public repo's squash-merge carried the `Task: #<id>` trailer to main.
    Members commit with no task number; a member lands once the commits its hand-off names (else, as read when
    it settles, the branch's commits) are on the push branch, as themselves or rebased copies."""
    from ttp import batchrun, landed
    from ttp.db import dump_result, load_result
    p = make(env)
    d, _ = _batch_daemon(p, monkeypatch)
    root = str(p.root)
    git = lambda *a, cwd=root: subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True,
                                              check=True).stdout.strip()
    p.set_config("delivery.push_branch", "land")
    git("branch", "land", "HEAD")
    wt = str(tmp_path / "wt")
    git("worktree", "add", "-q", "-b", "ttp/t-lead", wt, "HEAD")
    shas = []
    for name in ("a", "b"):
        (Path(wt) / f"{name}.txt").write_text(f"{name}\n")
        git("add", f"{name}.txt", cwd=wt)
        git("-c", "user.name=w", "-c", "user.email=w@example.com", "commit", "-qm", f"fix {name}", cwd=wt)
        shas.append(git("rev-parse", "HEAD", cwd=wt))
    lead, a, b = _batch_tasks(p, 3)
    batchrun.record(p.db, lead, [a, b], "ttp/t-lead", p.config())
    for m in (a, b):
        p.db.update_task(m["id"], status="running", branch="ttp/t-lead")
    p.db.update_task(lead["id"], status="done", branch="ttp/t-lead", result=dump_result(
        {"status": "done", "members": [{"id": a["id"], "status": "done", "commits": [shas[0][:12]], "summary": "a"},
                                       {"id": b["id"], "status": "done", "summary": "b"}]}))
    reviews = []
    monkeypatch.setattr(d, "_auto_review", lambda t, summary, add=True: reviews.append(t["id"]) or (999, True))
    d.reconcile_tasks()
    assert load_result(p.db.task(a["id"])["result"])["commits"] == [shas[0][:12]]
    assert sorted(load_result(p.db.task(b["id"])["result"])["commits"]) == sorted(shas)   # read from the branch
    # The push branch moved on, then took a rebased copy of a's commit only.
    land = str(tmp_path / "land")
    git("worktree", "add", "-q", land, "land")
    (Path(land) / "other.txt").write_text("o\n")
    git("add", "other.txt", cwd=land)
    git("-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-qm", "other work", cwd=land)
    git("-c", "user.name=r", "-c", "user.email=r@example.com", "cherry-pick", shas[0], cwd=land)
    tip = git("rev-parse", "HEAD", cwd=land)
    assert "Task: #" not in git("log", "--format=%B", "-3", tip)
    review = p.db.add_task(f"Review #{lead['id']}: x", "Review it.", kind="review", origin="daemon")
    _push_row(p, review, tip, tip)
    d.reconcile_tasks()
    ra, rb = (load_result(p.db.task(m["id"])["result"]) for m in (a, b))
    assert ra["landed"] == tip and landed.recorded(p.db, a["id"])[0] == [tip]
    assert "left_out" in rb and "landed" not in rb and reviews == [b["id"]]
    assert batchrun.landed_sha(p, b["id"], commits=shas) == ""
    git("-c", "user.name=r", "-c", "user.email=r@example.com", "cherry-pick", shas[1], cwd=land)
    assert batchrun.landed_sha(p, b["id"], commits=shas) == git("rev-parse", "HEAD", cwd=land)


def test_batch_members_wait_while_their_lead_is_pushing_and_settle_when_its_push_ends(env):
    """A lead that ended 'pushing' (its push is in the queue) still holds its members: they are not
    requeued alone, so no worker starts only to find its commit already on the push branch. A landed push
    closes them with it; a failed one sends them back."""
    from ttp import batchrun
    from ttp.db import dump_result
    p = make(env)
    lead, ok, bad = _batch_tasks(p, 3)
    batchrun.record(p.db, lead, [ok, bad], "ttp/t-push", p.config())
    for m in (ok, bad):
        p.db.update_task(m["id"], status="running", branch="ttp/t-push")
    p.db.update_task(lead["id"], status="pushing")
    assert batchrun.holds(p.db.task(lead["id"])) and batchrun.tend(p) == []
    assert {p.db.task(m["id"])["status"] for m in (ok, bad)} == {"running"}
    members = [{"id": ok["id"], "status": "done", "summary": "fixed"},
               {"id": bad["id"], "status": "failed", "reason": "broke"}]
    p.db.update_task(lead["id"], status="done", result=dump_result({"status": "done", "members": members}))
    got = {m: s for m, s, _ in batchrun.tend(p)}
    assert got == {ok["id"]: "done", bad["id"]: "queued"}
    lead2, m2 = _batch_tasks(p, 2)
    batchrun.record(p.db, lead2, [m2], "ttp/t-push2", p.config())
    p.db.update_task(m2["id"], status="running", branch="ttp/t-push2")
    p.db.update_task(lead2["id"], status="pushing")
    assert batchrun.tend(p) == []
    p.db.update_task(lead2["id"], status="failed")
    assert [(m, s) for m, s, _ in batchrun.tend(p)] == [(m2["id"], "queued")]


def test_the_prompt_cap_counts_the_disk_context_block_that_leads_a_run(env, monkeypatch):
    """A run that starts from the coordinator's context on disk gets that block before its prompt: the cap is
    fitted with its size reserved, so the whole prompt the run starts with stays within worker.prompt_max_bytes."""
    from ttp import ctxfork, promptdrift
    p = make(env)
    monkeypatch.setenv("TTP_TEST_WORKER_CONTEXT", "disk")
    d, started = _batch_daemon(p, monkeypatch)
    p.set_config("dispatch.batch", False)
    _memories(p, [("fact", f"Unpinned note {i}: " + "x" * 300) for i in range(12)])
    tid = p.db.add_task("one change", "Fix it.", kind="code", tier="standard", origin="user", priority=1)
    block = ctxfork.disk_block(p, p.config())
    assert block and ctxfork.disk_reserve(p, p.config(), tid) == len(block.encode()) + 2

    def sent():
        started.clear()
        p.db.x("UPDATE tasks SET status='queued' WHERE id=?", (tid,))
        d.dispatch()
        (args, kw), = [(a, k) for a, k in started if k["task"]["id"] == tid]
        return promptdrift.counted_size(p, kw["append_system"], block + "\n\n" + args[1]), args[1]
    p.set_config("worker.prompt_max_bytes", 0)
    free, prompt = sent()
    assert "Unpinned note 0" in prompt
    cap = free - 1000
    p.set_config("worker.prompt_max_bytes", cap)
    size, prompt = sent()
    assert size <= cap, "the disk block counts: the memory block gave way for it"
