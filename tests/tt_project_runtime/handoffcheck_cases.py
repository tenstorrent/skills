# The project's own hand-off checks (worker.handoff_checks, runtime/ttp/handoffcheck.py,
# Daemon._finish_worker). Run from test_tt_project_runtime.py.

# A neutral example check: a done hand-off must say in its summary what it verified.
_CHECK_SCRIPT = """\
import json, os, sys
path = sys.argv[1]
assert path == os.environ["TTP_RESULT_JSON"], "the placeholder and the env name one file"
with open(os.environ["HC_LOG"], "a") as f:
    f.write(json.dumps({"task": os.environ["TTP_TASK_ID"], "kind": os.environ["TTP_TASK_KIND"],
                        "cwd": os.getcwd()}) + "\\n")
r = json.load(open(path))
if r.get("status") == "done" and "verified:" not in r.get("summary", ""):
    print("filler " * 600)
    print("the summary must say 'verified:' and what was checked")
    sys.exit(1)
"""


def _hc_setup(env, p, checks, **worker):
    script = env["tmp"] / "hc_check.py"
    script.write_text(_CHECK_SCRIPT)
    log = env["tmp"] / f"hc-{time.monotonic_ns()}.log"
    run = f"HC_LOG={shlex.quote(str(log))} python3 {shlex.quote(str(script))}"
    cfg = json.loads(p.config_path.read_text())
    cfg["worker"] = {"handoff_checks": [dict(c, run=c["run"].replace("python3 SCRIPT", run)) for c in checks],
                     **worker}
    p.config_path.write_text(json.dumps(cfg))
    return log


def _hc_task(p, kind="work", chat="c1"):
    tid = p.db.add_task("say how the service is", "spec", kind=kind, tier="light", origin="coordinator")
    p.db.update_task(tid, reply_chat=chat)
    return tid


def _hc_hand_off(env, p, tid, result, prefetch=True):
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p.db.update_task(tid, status="running")
    run_dir = env["tmp"] / f"run-hc-{tid}-{time.monotonic_ns()}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(result))
    d = Daemon(p.base)
    if prefetch:   # as the daemon does: before the transaction
        d._prefetch_remote(tid, result, run_dir)
    with d.p.db.tx():
        d._finish_worker({"task": tid, "id": 1, "note": "{}"}, Usage(cost_usd=1.0), "ok", run_dir)
    return p.db.task(tid)


def _hc_replies(p, chat="c1"):
    """The hand-off texts the daemon handed the coordinator for `chat`: a finished task's reply_due
    event carries its hand-off enclosed; nothing posts to the chat itself."""
    rows = p.db.q("SELECT text, data FROM events WHERE kind='reply_due' ORDER BY id")
    return _cd_hand_offs(r for r in rows if chat == "all" or json.loads(r["data"]).get("chat") == chat)


def _hc_runs(log):
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


_BAD = {"status": "done", "summary": "the service is up", "message": "It is up."}
_GOOD = {"status": "done", "summary": "verified: status read just now says active", "message": "It is up (checked)."}


def test_unset_hand_off_checks_change_nothing(env):
    from ttp import handoffcheck
    p = make(env)
    assert handoffcheck.rules(p.config()) == ([], [])
    tid = _hc_task(p)
    t = _hc_hand_off(env, p, tid, _BAD)
    assert t["status"] == "done" and _hc_replies(p) == ["It is up."]
    assert handoffcheck.KEY not in json.loads(t["result"])


def test_a_passing_hand_off_check_accepts_the_hand_off_and_gets_the_result_path(env):
    p = make(env)
    log = _hc_setup(env, p, [{"name": "says what it verified", "run": "python3 SCRIPT {result}"}])
    tid = _hc_task(p)
    t = _hc_hand_off(env, p, tid, _GOOD)
    assert t["status"] == "done" and _hc_replies(p) == ["It is up (checked)."]
    [ran] = _hc_runs(log)   # once: before the transaction, not again inside it
    assert ran == {"task": str(tid), "kind": "work", "cwd": str(p.root)}


def test_a_failing_hand_off_check_sends_the_run_back_with_its_output_until_it_passes(env):
    from ttp import prompts
    p = make(env)
    _hc_setup(env, p, [{"name": "says what it verified", "run": "python3 SCRIPT {result}"}])
    tid = _hc_task(p)
    mark = p.db.one("SELECT COALESCE(MAX(id),0) n FROM events")["n"]
    t = _hc_hand_off(env, p, tid, _BAD)
    res = json.loads(t["result"])
    assert t["status"] == "queued" and t["not_before"] <= time.time() and t["attempts"] == 0
    assert _hc_replies(p) == [], "the reply waits until a hand-off passes"
    assert "says what it verified" in res["woke"] and "must say 'verified:'" in res["woke"]
    assert len(res["woke"]) < 2400, "the output is trimmed to its tail"
    assert res["message"] == "It is up.", "the reply text is kept"
    assert not p.db.q("SELECT 1 FROM events WHERE id>? AND status='queued'", (mark,)), "a send-back is no turn"
    # The next run is told why, with the check's output.
    prompt = prompts.worker_task(p, p.db.task(tid), str(env["tmp"]), None)
    assert "says what it verified" in prompt and "must say 'verified:'" in prompt
    t = _hc_hand_off(env, p, tid, _GOOD)
    assert t["status"] == "done" and _hc_replies(p) == ["It is up (checked)."]
    assert handoffcheck_key() not in json.loads(t["result"]), "a pass clears the count"


def handoffcheck_key():
    from ttp import handoffcheck
    return handoffcheck.KEY


def test_at_the_send_back_cap_the_result_is_kept_and_the_coordinator_hears_once(env):
    p = make(env)
    _hc_setup(env, p, [{"name": "says what it verified", "run": "python3 SCRIPT {result}"}],
              handoff_check_max_sendbacks=1)
    tid = _hc_task(p)
    mark = p.db.one("SELECT COALESCE(MAX(id),0) n FROM events")["n"]
    assert _hc_hand_off(env, p, tid, _BAD)["status"] == "queued"
    t = _hc_hand_off(env, p, tid, dict(_BAD, summary="still the service is up"))
    res = json.loads(t["result"])
    assert t["status"] == "review" and "hand-off check 'says what it verified'" in t["blocked_reason"]
    assert res["message"] == "It is up." and res["summary"] == "still the service is up", "the work is kept"
    assert _hc_replies(p) == [], "nothing reaches the chat"
    [ev] = p.db.q("SELECT * FROM events WHERE id>? AND status='queued'", (mark,))
    assert ev["kind"] == "task_review" and ev["task"] == tid and not ev["data"], "not a plain review"
    assert "says what it verified" in ev["text"] and "must say 'verified:'" in ev["text"]
    # A requeue by the coordinator starts the count over.
    assert handoffcheck_key() not in res


def test_a_size_gap_that_stays_at_the_cap_names_how_to_accept_it_and_another_failure_names_none(env):
    from ttp import handoffcheck
    size = "The change adds 300 non-test lines, over review.stack_lines (250): hand off only the first part."
    for out, names in ((size, True), ("it does not say what it verified", False)):
        p = make(env)
        _hc_setup(env, p, [{"name": "size", "run": f"echo '{out}'; exit 1"}], handoff_check_max_sendbacks=0)
        tid = _hc_task(p)
        mark = p.db.one("SELECT COALESCE(MAX(id),0) n FROM events")["n"]
        assert _hc_hand_off(env, p, tid, _GOOD)["status"] == "review"
        [ev] = p.db.q("SELECT text FROM events WHERE id>? AND kind='task_review'", (mark,))
        assert ("add a line starting `why this size:" in ev["text"] and "`task_update` `status`" in ev["text"]) is names, \
            ev["text"]
    assert handoffcheck.accept_line(size) == handoffcheck.accept_line(size + "\nmore") != ""
    assert handoffcheck.accept_line("") == handoffcheck.accept_line(None) == ""
    from ttp import ponytail
    assert ponytail.WHY.search("Goal\nwhy this size: one indivisible rule"), "the line it tells the coordinator to add"


def test_hand_off_checks_hold_back_a_code_tasks_review(env):
    p = make(env)
    _hc_setup(env, p, [{"name": "says what it verified", "run": "python3 SCRIPT {result}", "kinds": ["code"]}])
    tid, _, _ = _code_task(p, "work", status="running")
    t = _hc_hand_off(env, p, tid, {"status": "done", "summary": "changed it"})
    assert t["status"] == "queued"
    assert not p.db.q("SELECT 1 FROM tasks WHERE kind='review'"), "no review is queued for a sent-back hand-off"


def test_hand_off_checks_run_only_on_the_kinds_they_name_and_not_on_waits(env):
    p = make(env)
    log = _hc_setup(env, p, [{"name": "code only", "run": "python3 SCRIPT {result}", "kinds": ["code"]}])
    tid = _hc_task(p)
    assert _hc_hand_off(env, p, tid, _BAD)["status"] == "done" and _hc_runs(log) == []
    _hc_setup(env, p, [{"name": "all kinds", "run": "python3 SCRIPT {result}"}])
    tid = _hc_task(p, chat="c2")
    t = _hc_hand_off(env, p, tid, {"status": "waiting", "summary": "x", "retry_after_s": 600,
                                   "retry_when": "test -e /nonexistent", "waiting_for": "a job"})
    assert t["status"] == "queued" and handoffcheck_key() not in json.loads(t["result"])
    assert _hc_runs(log) == [], "a wait is not checked"


def test_a_broken_hand_off_check_accepts_the_hand_off_and_is_raised_once(env):
    from ttp import handoffcheck
    p = make(env)
    _hc_setup(env, p, [{"name": "crashes", "run": "exit 3"}, {"name": "hangs", "run": "sleep 30", "timeout_s": 0.5}])
    for chat in ("c1", "c2"):
        tid = _hc_task(p, chat=chat)
        started = time.monotonic()
        t = _hc_hand_off(env, p, tid, _BAD, prefetch=chat == "c1")   # also when nothing ran it early
        assert time.monotonic() - started < 10, "a hung check is killed at its timeout"
        assert t["status"] == "done" and _hc_replies(p, chat) == ["It is up."], "work and message are never lost"
    evs = p.db.q("SELECT * FROM events WHERE kind=?", (handoffcheck.BROKEN_EVENT,))
    assert sorted(e["status"] for e in evs) == ["queued", "queued"]
    assert {("crashes" in e["text"], "exit 3" in e["text"], "timeout" in e["text"]) for e in evs} == {
        (True, True, False), (False, False, True)}


def test_a_timed_out_check_whose_child_left_its_session_does_not_hold_the_hand_off(env, monkeypatch):
    from ttp import handoffcheck
    monkeypatch.setattr(handoffcheck, "KILL_WAIT_S", 1)
    p = make(env)
    pidfile = env["tmp"] / "hc-escaped.pid"
    # the escaped child keeps the check's stdout open after its group is killed
    run = f"setsid sh -c 'echo $$ > {shlex.quote(str(pidfile))}; exec sleep 30' & sleep 30"
    _hc_setup(env, p, [{"name": "escapes", "run": run, "timeout_s": 0.5}])
    tid = _hc_task(p)
    started = time.monotonic()
    try:
        t = _hc_hand_off(env, p, tid, _BAD, prefetch=False)   # run inside the transaction: the worst case
        took = time.monotonic() - started
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)
    assert took < 5, f"the post-kill wait is bounded, took {took:.1f} s"
    assert t["status"] == "done" and _hc_replies(p) == ["It is up."], "a broken check accepts the hand-off"
    evs = p.db.q("SELECT * FROM events WHERE kind=?", (handoffcheck.BROKEN_EVENT,))
    assert len(evs) == 1 and "timeout" in evs[0]["text"] and "escapes" in evs[0]["text"]


def test_prefetched_check_answers_expire_from_when_the_checks_ended(env, monkeypatch):
    from ttp import handoffcheck
    monkeypatch.setattr(handoffcheck, "SEEN_TTL_S", 0.3)
    p = make(env)
    log = _hc_setup(env, p, [{"name": "slow", "run": "sleep 0.5; python3 SCRIPT {result}"}])
    tid = _hc_task(p)
    t = _hc_hand_off(env, p, tid, _GOOD)
    assert t["status"] == "done" and len(_hc_runs(log)) == 1, "checks slower than the cache lifetime run once"


def test_hand_off_check_settings_are_validated(env):
    from ttp.project import config_problems
    problems = config_problems({"worker": {"handoff_checks": [
        {"run": "true"}, {"run": ""}, "x", {"run": "true", "timeout_s": 0}, {"run": "true", "kinds": [1]}],
        "handoff_check_max_sendbacks": -1}})
    assert problems == [
        "worker.handoff_checks[1]: run must be a non-empty command; skipped",
        "worker.handoff_checks[2]: not an object; skipped",
        "worker.handoff_checks[3]: timeout_s must be a positive number of seconds; skipped",
        "worker.handoff_checks[4]: kinds must be a list of task kinds; skipped",
        "worker.handoff_check_max_sendbacks: -1 is not a whole number >= 0; 2 is used"]
    assert config_problems({"worker": {"handoff_checks": "true"}}) == ["worker.handoff_checks: not a list; ignored"]


# `ttp leftover-procs` (leftoverprocs.py): a process is a task's only by its resolved cwd under the
# task's own worktree, never by a bare t<id>. Synthetic temp paths and fake process lists.

def _lp_roots(tmp, tid=3922):
    """Two projects' worktrees of the same task number, and t<id> look-alikes in project A."""
    a, b = tmp / "a" / "tt-project" / "worktrees", tmp / "b" / "tt-project" / "worktrees"
    for d in (a / f"t{tid}" / "sub", b / f"t{tid}", a / f"t{tid}0", a / f"t{tid}-old"):
        d.mkdir(parents=True)
    return a / f"t{tid}", b / f"t{tid}"


def _lp_proc(pid, cwd, cmd="python3 -m pytest -q"):
    return {"pid": pid, "cwd": str(cwd), "cmd": cmd}


def test_leftover_procs_never_claims_another_projects_worktree_of_the_same_task_number(tmp_path):
    from ttp import leftoverprocs
    mine, theirs = _lp_roots(tmp_path)
    procs = [_lp_proc(101, theirs, f"python3 -m pytest {theirs}/tests"), _lp_proc(102, tmp_path / "b" / "tt-project")]
    assert leftoverprocs.leftovers(mine, procs) == []
    assert leftoverprocs.check({"status": "done"}, mine, procs) == (0, "")
    # The other project's own run does claim it: the attribution is by root, not by number.
    assert [x["pid"] for x in leftoverprocs.leftovers(theirs, procs)] == [101]


def test_leftover_procs_reports_a_process_in_the_tasks_own_worktree_or_below_it(tmp_path):
    from ttp import leftoverprocs
    mine, theirs = _lp_roots(tmp_path)
    link = tmp_path / "alias"
    link.symlink_to(mine)   # a cwd reached through a symlink resolves to the worktree
    procs = [_lp_proc(201, mine), _lp_proc(202, mine / "sub"), _lp_proc(203, link / "sub"),
             _lp_proc(204, f"{mine}/sub (deleted)"), _lp_proc(205, theirs)]
    assert [x["pid"] for x in leftoverprocs.leftovers(mine, procs)] == [201, 202, 203, 204]
    rc, msg = leftoverprocs.check({"status": "done"}, mine, procs)
    assert rc == 1 and all(f"pid {n} " in msg for n in (201, 202, 203, 204)) and "pid 205 " not in msg
    # Listed on purpose with how and when it stops: not reported; listed without both: still reported.
    held = {"status": "done", "leftover_procs": [{"pid": 201, "stop": "kill 201", "ends": "07:00 PDT"},
                                                 {"pid": 202, "stop": "kill 202"}, {"pid": "x", "stop": 1, "ends": 1}]}
    rc, msg = leftoverprocs.check(held, mine, procs)
    assert rc == 1 and "pid 201 " not in msg and "pid 202 " in msg
    # Only a done hand-off is checked.
    assert leftoverprocs.check({"status": "failed"}, mine, procs) == (0, "")


def test_leftover_procs_compares_whole_path_components_so_t39_never_claims_t390_or_t3922(tmp_path):
    from ttp import leftoverprocs
    root = tmp_path / "a" / "tt-project" / "worktrees"
    for n in ("t39", "t390", "t3922", "t39-old", "t39.bak"):
        (root / n).mkdir(parents=True)
    procs = [_lp_proc(i, root / n) for i, n in enumerate(("t390", "t3922", "t39-old", "t39.bak"), 300)]
    procs += [_lp_proc(310, "t39"), _lp_proc(311, ""), _lp_proc(312, f"{root}/t39x/../t390")]
    assert leftoverprocs.leftovers(root / "t39", procs) == []
    assert [x["pid"] for x in leftoverprocs.leftovers(root / "t39", procs + [_lp_proc(320, root / "t39")])] == [320]


def test_ttp_leftover_procs_uses_the_task_worktree_of_the_project_it_runs_in(env, monkeypatch, capsys):
    from ttp import leftoverprocs
    p = make(env)
    other = env["tmp"] / "other" / "tt-project" / "worktrees" / "t7"
    other.mkdir(parents=True)
    (p.worktrees / "t7").mkdir(parents=True, exist_ok=True)
    res = env["tmp"] / "lp-result.json"
    res.write_text(json.dumps({"status": "done", "summary": "ok"}))
    monkeypatch.chdir(p.root)
    monkeypatch.setenv("TTP_TASK_ID", "7")
    monkeypatch.setattr(leftoverprocs, "listing", lambda: [_lp_proc(401, other)])
    assert _ttp("leftover-procs", str(res)) == 0
    monkeypatch.setattr(leftoverprocs, "listing", lambda: [_lp_proc(401, other), _lp_proc(402, p.worktrees / "t7")])
    capsys.readouterr()
    assert _ttp("leftover-procs", str(res)) == 1
    out = capsys.readouterr().out
    assert "pid 402 " in out and "pid 401 " not in out
    assert _ttp("leftover-procs", str(res), "--task", "70") == 0
    assert _ttp("leftover-procs", str(env["tmp"] / "missing.json")) == 2


@pytest.mark.skipif(sys.platform != 'linux' or not os.path.exists('/proc/self/cwd'), reason='lists processes from /proc')
def test_leftover_procs_as_a_hand_off_check_sends_back_only_for_a_live_process_in_its_own_worktree(env):
    p = make(env)
    tid = _hc_task(p)
    wt = p.worktrees / f"t{tid}"
    wt.mkdir(parents=True, exist_ok=True)
    twin = env["tmp"] / "twin" / "tt-project" / "worktrees" / f"t{tid}"   # another project, same number
    twin.mkdir(parents=True)
    launcher = env["tmp"] / "lp_ttp.py"
    launcher.write_text(f"import sys\nsys.path.insert(0, {str(RUNTIME)!r})\nfrom ttp import cli\ncli.main()\n")
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(launcher))} leftover-procs {{result}}"
    cfg = json.loads(p.config_path.read_text())
    cfg["worker"] = {"handoff_checks": [{"name": "leftover-procs", "run": cmd}]}
    p.config_path.write_text(json.dumps(cfg))
    stray = subprocess.Popen(["sleep", "60"], cwd=twin)
    try:
        (wt / "sub").mkdir()
        own = subprocess.Popen(["sleep", "60"], cwd=wt / "sub")
        try:
            t = _hc_hand_off(env, p, tid, _GOOD)
            woke = json.loads(t["result"])["woke"]
            assert t["status"] == "queued" and f"pid {own.pid} " in woke and f"pid {stray.pid} " not in woke
        finally:
            own.kill()
            own.wait()
        t = _hc_hand_off(env, p, tid, _GOOD)   # only the other project's process is left
        assert t["status"] == "done" and _hc_replies(p) == ["It is up (checked)."]
    finally:
        stray.kill()
        stray.wait()


# A project's harness-landed check, on the daemon's verdict (harnesstree.handoff_landing).
_HARNESS_CHECK = ('echo "$TTP_HARNESS_LANDING|$TTP_HARNESS_LANDING_WHY" >> {log}; '
                  'test "$TTP_HARNESS_LANDING" != refused || {{ echo "$TTP_HARNESS_LANDING_WHY"; exit 1; }}')


def _hc_harness(env, p):
    """A harness task with a worktree of its own (another harness run holds the checkout) and a check."""
    from ttp import harnesstree
    _harness_run(p, _harness_task(p, "other"))
    tid = _hc_task(p, kind="harness")
    own = harnesstree.workdir(p, tid)
    assert own != p.harness
    log = env["tmp"] / f"hl-{time.monotonic_ns()}.log"
    cfg = json.loads(p.config_path.read_text())
    cfg["worker"] = {"handoff_checks": [{"name": "harness landed", "kinds": ["harness"],
                                         "run": _HARNESS_CHECK.format(log=shlex.quote(str(log)))}]}
    p.config_path.write_text(json.dumps(cfg))
    return tid, own, log


def _freeze_harness_tree(root):
    """Make every file and folder of the harness checkout's working tree read-only, as in a worker's
    sandbox (its .git stays writable, as the daemon's merge needs); returns the undo."""
    changed = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x != ".git" or d != str(root)]
        for x in [d, *(os.path.join(d, f) for f in files)]:
            if not os.path.islink(x):
                changed.append((x, os.stat(x).st_mode))
                os.chmod(x, os.stat(x).st_mode & ~0o222)
    return lambda: [os.chmod(x, m) for x, m in reversed(changed)]


def test_a_harness_branch_that_fast_forwards_the_harness_passes_a_landed_check_in_a_read_only_checkout(env):
    from ttp import harnesstree
    p = make(env)
    tid, own, log = _hc_harness(env, p)
    _commit_in_harness_tree(own, "prompts/extra.md", "more\n", "prompt")
    sha = _hgit(own, "rev-parse", "HEAD").strip()
    head = _hgit(p.harness, "rev-parse", "HEAD").strip()
    undo = _freeze_harness_tree(p.harness)
    try:
        t = _hc_hand_off(env, p, tid, {"status": "done", "summary": "tuned the prompt", "commit": sha})
    finally:
        undo()
    assert t["status"] != "queued", t["result"]
    [line] = log.read_text().splitlines()
    assert line.startswith("lands|") and f"ttp/harness-t{tid}" in line and "merges it when the run ends" in line
    assert _hgit(p.harness, "rev-parse", "HEAD").strip() == head, "the check merges nothing"
    # A named commit already in HEAD while the branch holds more: still lands, not merged.
    _commit_in_harness_tree(own, "prompts/more.md", "m\n", "more")
    task = dict(p.db.task(tid), result=json.dumps({"commit": head}))
    assert harnesstree.handoff_landing(p, task)[0] == "lands"
    # Once the daemon merged it (the open task keeps its branch), it reads as merged, also after the
    # harness moved past the branch.
    p.db.update_task(tid, status="review")
    assert harnesstree.sweep(p, set()) == {tid: "kept"}
    task = dict(task, result=json.dumps({"commit": sha}))
    assert harnesstree.handoff_landing(p, task)[0] == "merged"
    _commit_in_harness_tree(p.harness, "prompts/later.md", "l\n", "main moved on")
    assert harnesstree.handoff_landing(p, task)[0] == "merged"


def test_a_diverged_harness_branch_or_an_unknown_commit_is_refused_with_steps_the_worker_can_take(env):
    from ttp import harnesstree
    p = make(env)
    tid, own, log = _hc_harness(env, p)
    _commit_in_harness_tree(own, "prompts/extra.md", "more\n", "prompt")
    sha = _hgit(own, "rev-parse", "HEAD").strip()
    _commit_in_harness_tree(p.harness, "prompts/other.md", "x\n", "main moved")
    t = _hc_hand_off(env, p, tid, {"status": "done", "summary": "tuned", "commit": sha})
    woke = json.loads(t["result"])["woke"]
    assert t["status"] == "queued" and "does not fast-forward" in woke and "git rebase" in woke
    assert "never merge into the harness checkout yourself" in woke and "--ff-only" not in woke
    # rebased: it passes again
    _hgit(own, "rebase", "-q", harnesstree.main_branch(p))
    sha = _hgit(own, "rev-parse", "HEAD").strip()
    task = dict(p.db.task(tid), result=json.dumps({"status": "done", "summary": "x", "commit": sha}))
    assert harnesstree.handoff_landing(p, task)[0] == "lands"
    # a commit the harness does not have, or none named, or one on neither line
    for res in ({"summary": "commit deadbeefdeadbeef"}, {"summary": "no hash"}):
        got, why = harnesstree.handoff_landing(p, dict(task, result=json.dumps(res)))
        assert got == "refused" and "names no commit of the harness" in why
    _hgit(p.harness, "checkout", "-q", "-b", "side")
    _commit_in_harness_tree(p.harness, "prompts/side.md", "s\n", "side")
    stray = _hgit(p.harness, "rev-parse", "HEAD").strip()
    _hgit(p.harness, "checkout", "-q", "-")
    got, why = harnesstree.handoff_landing(p, dict(task, result=json.dumps({"commit": stray})))
    assert got == "refused" and f"neither in the harness HEAD nor on branch ttp/harness-t{tid}" in why


def test_a_harness_hand_off_may_name_a_commit_in_another_local_repo_its_spec_names(env):
    from ttp import harnesstree
    p = make(env)
    tid, own, log = _hc_harness(env, p)
    other = env["tmp"] / "scripts-checkout"
    other.mkdir()
    _hgit(other, "init", "-q", "-b", "main")
    _commit_in_harness_tree(other, "run.sh", "echo hi\n", "script")
    sha = _hgit(other, "rev-parse", "HEAD").strip()
    _hgit(other, "checkout", "-q", "-b", "side")
    _commit_in_harness_tree(other, "side.sh", "echo s\n", "side")
    off = _hgit(other, "rev-parse", "HEAD").strip()
    _hgit(other, "checkout", "-q", "main")
    p.db.update_task(tid, spec=f"edit the scripts in {other}, commit there")
    task = p.db.task(tid)

    def verdict(**res):
        return harnesstree.handoff_landing(p, dict(task, result=json.dumps({"status": "done", **res})))

    got, why = verdict(repo=str(other), commit=sha)
    assert got == "merged" and sha[:10] in why and str(other) in why
    # the hand-off check sees the same verdict
    t = _hc_hand_off(env, p, tid, {"status": "done", "summary": "x", "repo": str(other), "commit": sha})
    assert t["status"] != "queued", t["result"]
    assert log.read_text().splitlines() == [f"merged|{why}"]
    # each failed check is refused and named
    got, why = harnesstree.handoff_landing(p, dict(task, spec="edit some scripts", result=json.dumps(
        {"repo": str(other), "commit": sha})))
    assert got == "refused" and "not an absolute path the task's spec names" in why
    got, why = harnesstree.handoff_landing(p, dict(task, spec=f"edit {other}-more", result=json.dumps(
        {"repo": str(other), "commit": sha})))
    assert got == "refused" and "spec names" in why
    got, why = verdict(repo="scripts-checkout", commit=sha)
    assert got == "refused" and "spec names" in why
    got, why = verdict(repo=str(other), commit="deadbeefdeadbeef")
    assert got == "refused" and "no commit" in why
    got, why = verdict(repo=str(other), commit=off)
    assert got == "refused" and "not reachable from the HEAD" in why
    plain = env["tmp"] / "plain-dir"
    plain.mkdir()
    got, why = harnesstree.handoff_landing(p, dict(task, spec=f"in {plain}", result=json.dumps(
        {"repo": str(plain), "commit": sha})))
    assert got == "refused" and "not a git repository" in why
    # the harness repo stays the default: its own commit passes with a stray `repo`, no `repo` is as before
    _commit_in_harness_tree(own, "prompts/extra.md", "more\n", "prompt")
    mine = _hgit(own, "rev-parse", "HEAD").strip()
    assert verdict(commit=mine)[0] == "lands" and verdict(repo=str(other), commit=mine)[0] == "lands"
    got, why = verdict(commit=sha)
    assert got == "refused" and "names no commit of the harness" in why


def test_the_review_of_a_harness_hand_off_in_another_repo_names_that_repo_and_commit(env):
    from ttp import daemon as dmod
    p = make(env)
    tid, _own, _log = _hc_harness(env, p)
    p.db.update_task(tid, result=json.dumps({"summary": "done", "commit": "abc1234", "repo": "/work/scripts"}),
                     spec="edit /work/scripts")
    d = dmod.Daemon(p.base)
    rid, queued = d._auto_review_harness(p.db.task(tid))
    spec = p.db.task(rid)["spec"]
    assert queued and "in the repository /work/scripts: its hand-off names abc1234" in spec
    assert "harness repo" not in spec.split("\n")[0]
    p.db.update_task(rid, status="cancelled")
    _commit_in_harness_tree(p.harness, "prompts/x.md", "x\n", "x")   # a harness commit beside a stray `repo`
    mine = _hgit(p.harness, "rev-parse", "HEAD").strip()
    p.db.update_task(tid, result=json.dumps({"summary": "done", "commit": mine, "repo": "/work/scripts"}))
    rid2, queued = d._auto_review_harness(p.db.task(tid))
    assert queued and "this project's harness repo" in p.db.task(rid2)["spec"].split("\n")[0]


def test_a_harness_hand_off_with_commit_none_lands_as_no_change_unless_its_branch_holds_unmerged_work(env):
    from ttp import harnesstree
    p = make(env)
    tid, own, log = _hc_harness(env, p)
    none = {"status": "done", "summary": "nothing to change", "commit": "none: already fixed upstream"}
    # (a) no branch commits beyond HEAD: a valid no-change landing, which a harness-landed check passes
    assert harnesstree.handoff_landing(p, dict(p.db.task(tid), result=json.dumps(none))) == (
        "none", "already fixed upstream")
    for odd in ("None: already fixed upstream", "  none:already fixed upstream"):
        got = harnesstree.handoff_landing(p, dict(p.db.task(tid), result=json.dumps(dict(none, commit=odd))))
        assert got == ("none", "already fixed upstream"), odd
    assert harnesstree.handoff_landing(p, dict(p.db.task(tid), result=json.dumps(dict(none, commit="none:"))))[0] == "none"
    t = _hc_hand_off(env, p, tid, none)
    assert t["status"] != "queued", t["result"]
    assert log.read_text().splitlines() == ["none|already fixed upstream"]
    # a bare "none" or a "none" buried elsewhere is no no-change claim: still refused
    for res in ({"commit": "none"}, {"commit": "nothing: none: x"}, {"summary": "commit none: x"}):
        got, why = harnesstree.handoff_landing(p, dict(p.db.task(tid), result=json.dumps(res)))
        assert got == "refused" and "names no commit of the harness" in why, res
    # (b) the branch holds a commit HEAD lacks: refused, so that work is not lost
    _commit_in_harness_tree(own, "prompts/extra.md", "more\n", "prompt")
    sha = _hgit(own, "rev-parse", "HEAD").strip()
    got, why = harnesstree.handoff_landing(p, dict(p.db.task(tid), result=json.dumps(none)))
    assert got == "refused" and f"ttp/harness-t{tid} has 1 commit(s) the harness HEAD lacks" in why
    # (c) a real commit behaves as before
    task = dict(p.db.task(tid), result=json.dumps({"status": "done", "summary": "x", "commit": sha}))
    assert harnesstree.handoff_landing(p, task)[0] == "lands"
    assert harnesstree.handoff_landing(p, dict(task, result=json.dumps({"commit": "deadbeefdeadbeef"})))[0] == "refused"


def test_a_harness_landed_verdict_is_given_only_to_harness_tasks_checks(env):
    p = make(env)
    log = env["tmp"] / "kinds.log"
    cfg = json.loads(p.config_path.read_text())
    cfg["worker"] = {"handoff_checks": [{"name": "env", "run": f'echo "[$TTP_HARNESS_LANDING]" >> {shlex.quote(str(log))}'}]}
    p.config_path.write_text(json.dumps(cfg))
    _hc_hand_off(env, p, _hc_task(p), _GOOD)
    assert log.read_text().splitlines() == ["[]"]


# In the worker's own session: the Stop hook runs the checks first (handoffcheck.at_stop, hook.stop).
def _hc_session(env, p, tid, monkeypatch, sendbacks="0/2"):
    run_dir = env["tmp"] / f"run-hc-stop-{tid}-{time.monotonic_ns()}"
    run_dir.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(run_dir))
    monkeypatch.setenv("TTP_TASK", str(tid))
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.setenv("TTP_HANDOFF_GUARD", "1")
    if sendbacks is None:
        monkeypatch.delenv("TTP_HANDOFF_CHECK_SENDBACKS", raising=False)
    else:
        monkeypatch.setenv("TTP_HANDOFF_CHECK_SENDBACKS", sendbacks)
    return run_dir


def _hc_stop(monkeypatch, run_dir, result, active=False):
    from ttp import hook
    (run_dir / "result.json").write_text(json.dumps(result))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "Stop", "stop_hook_active": active})))
    monkeypatch.setattr(sys, "stdout", out)
    assert hook.main(["hook", "Stop"]) == 0
    return json.loads(out.getvalue()) if out.getvalue() else None


def _hc_finish(p, tid, run_dir, **kwargs):
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p.db.update_task(tid, status="running")
    d = Daemon(p.base)
    with d.p.db.tx():
        d._finish_worker({"task": tid, "id": 1, "note": "{}"}, Usage(cost_usd=1.0), "ok", run_dir, **kwargs)
    return p.db.task(tid)


def test_a_failing_hand_off_check_is_fixed_in_the_same_session_with_no_new_run(env, monkeypatch):
    p = make(env)
    log = _hc_setup(env, p, [{"name": "says what it verified", "run": "python3 SCRIPT {result}"}])
    tid = _hc_task(p)
    run_dir = _hc_session(env, p, tid, monkeypatch)
    out = _hc_stop(monkeypatch, run_dir, _BAD)
    assert out["decision"] == "block" and "says what it verified" in out["reason"]
    assert "must say 'verified:'" in out["reason"] and "send-back 1 of 2" in out["reason"]
    assert _hc_runs(log)[0] == {"task": str(tid), "kind": "work", "cwd": str(p.root)}
    # The session fixes it; Claude Code marks that stop stop_hook_active, and the checks still run.
    assert _hc_stop(monkeypatch, run_dir, _GOOD, active=True) is None
    assert len(_hc_runs(log)) == 2
    t = _hc_finish(p, tid, run_dir)
    assert t["status"] == "done" and _hc_replies(p) == ["It is up (checked)."]
    assert "woke" not in json.loads(t["result"]), "no new run"
    assert handoffcheck_key() not in json.loads(t["result"]), "a pass clears the count"
    assert len(_hc_runs(log)) == 3, "the daemon's check is still the final gate"


def test_a_broken_or_slow_hand_off_check_never_blocks_the_stop(env, monkeypatch):
    from ttp import handoffcheck
    p = make(env)
    _hc_setup(env, p, [{"name": "crashes", "run": "exit 3"}, {"name": "hangs", "run": "sleep 30", "timeout_s": 0.5}])
    tid = _hc_task(p)
    run_dir = _hc_session(env, p, tid, monkeypatch)
    started = time.monotonic()
    assert _hc_stop(monkeypatch, run_dir, _BAD) is None
    assert time.monotonic() - started < 10
    assert not (run_dir / handoffcheck.STOP_FILE).exists()
    # One cut short by the Stop hook's own budget is a timeout too, and so is one past it.
    _hc_setup(env, p, [{"name": "slow", "run": "sleep 30", "timeout_s": 60},
                       {"name": "says what it verified", "run": "python3 SCRIPT {result}"}])
    monkeypatch.setattr(handoffcheck, "STOP_BUDGET_S", 0.5)
    started = time.monotonic()
    assert _hc_stop(monkeypatch, run_dir, _BAD) is None
    assert time.monotonic() - started < 10
    # A fault of the hook itself (an unreadable project) lets the run end too.
    _hc_setup(env, p, [{"name": "says what it verified", "run": "python3 SCRIPT {result}"}])
    monkeypatch.setenv("TTP_PROJECT", str(env["tmp"] / "no-such-project"))
    assert _hc_stop(monkeypatch, run_dir, _BAD) is None
    assert not (env["tmp"] / "no-such-project").exists(), "no database is made there"
    # Without the daemon's send-back count (an older daemon, or none apply) the hook runs no check.
    run_dir = _hc_session(env, p, tid, monkeypatch, sendbacks=None)
    assert _hc_stop(monkeypatch, run_dir, _BAD) is None
    for bad in ("", "x/2", "1"):
        run_dir = _hc_session(env, p, tid, monkeypatch, sendbacks=bad)
        assert _hc_stop(monkeypatch, run_dir, _BAD) is None
    # A wait is not checked at a stop either.
    run_dir = _hc_session(env, p, tid, monkeypatch)
    assert _hc_stop(monkeypatch, run_dir, {"status": "waiting", "summary": "x", "retry_when": "true"}) is None


def test_stop_hook_send_backs_count_toward_the_cap_and_the_daemon_gate_still_rejects(env, monkeypatch):
    from ttp import handoffcheck
    p = make(env)
    _hc_setup(env, p, [{"name": "says what it verified", "run": "python3 SCRIPT {result}"}])
    # One send-back already used: the session gets one refusal, then the run may end.
    tid = _hc_task(p)
    run_dir = _hc_session(env, p, tid, monkeypatch, sendbacks="1/2")
    assert "send-back 2 of 2" in _hc_stop(monkeypatch, run_dir, _BAD)["reason"]
    assert _hc_stop(monkeypatch, run_dir, _BAD, active=True) is None, "capped: it never loops"
    assert handoffcheck.stop_sendbacks(run_dir) == 1
    p.db.update_task(tid, result=json.dumps({handoffcheck.KEY: 1}))
    t = _hc_finish(p, tid, run_dir)
    assert t["status"] == "review", "the daemon's gate rejects it and the cap counts the session's send-back"
    assert _hc_replies(p) == []
    # Room left: the daemon sends a still-failing hand-off back once more, counting the session's.
    tid = _hc_task(p, chat="c2")
    run_dir = _hc_session(env, p, tid, monkeypatch, sendbacks="0/3")
    p.config_path.write_text(json.dumps({**json.loads(p.config_path.read_text()),
                                         "worker": {**p.config()["worker"], "handoff_check_max_sendbacks": 3}}))
    assert _hc_stop(monkeypatch, run_dir, _BAD)["decision"] == "block"
    (run_dir / "result.json").write_text(json.dumps(_BAD))
    t = _hc_finish(p, tid, run_dir)
    res = json.loads(t["result"])
    assert t["status"] == "queued" and "send-back 2 of 3" in res["woke"] and res[handoffcheck.KEY] == 2
    assert _hc_replies(p, "c2") == []
    # A spent cap refuses nothing in the session.
    run_dir = _hc_session(env, p, tid, monkeypatch, sendbacks="3/3")
    assert _hc_stop(monkeypatch, run_dir, _BAD) is None


def test_task_runs_get_their_hand_off_check_send_backs_only_when_checks_apply(env, monkeypatch):
    from ttp import daemon as dmod, handoffcheck
    from ttp.daemon import Daemon
    p = make(env)

    class Proc:
        pid = 4242
    real = subprocess.Popen
    monkeypatch.setattr(dmod.subprocess, "Popen",
                        lambda argv, *a, **k: Proc() if "ttp.runner" in argv else real(argv, *a, **k))
    monkeypatch.setenv(handoffcheck.SENDBACKS_ENV, "9/9")   # never inherited
    tid = _hc_task(p)

    def run(t=None):
        d = Daemon(p.base)
        rid = d.start_run("worker", "go", "claude", "light", str(p.root), task=p.db.task(t or tid))
        return json.loads((p.runs / str(rid) / "run.json").read_text())["env"]

    assert handoffcheck.SENDBACKS_ENV not in run(), "no checks configured"
    ctid = _hc_task(p, kind="code")   # the built-in base-failing-run check applies with none configured
    assert run(ctid)[handoffcheck.SENDBACKS_ENV] == "0/2"
    _hc_setup(env, p, [{"name": "c", "run": "true"}], handoff_check_max_sendbacks=3)
    p.db.update_task(tid, result=json.dumps({handoffcheck.KEY: 2}))
    assert run()[handoffcheck.SENDBACKS_ENV] == "2/3"
    _hc_setup(env, p, [{"name": "c", "run": "true", "kinds": ["code"]}])
    assert handoffcheck.SENDBACKS_ENV not in run(), "none apply to this kind"


def test_leftover_procs_at_the_stop_hook_skips_the_sessions_own_children_only(tmp_path, monkeypatch):
    from ttp import leftoverprocs
    wt = tmp_path / "worktrees" / "t7"
    wt.mkdir(parents=True)
    procs = [{"pid": 100, "ppid": 1, "cwd": str(wt), "cmd": "claude"},          # the session
             {"pid": 101, "ppid": 100, "cwd": str(wt), "cmd": "an mcp server"},  # its own child
             {"pid": 102, "ppid": 1, "cwd": str(wt), "cmd": "a server it left"},
             {"pid": 103, "ppid": 50, "cwd": str(wt), "cmd": "child of an ancestor outside it"},
             {"pid": 50, "ppid": 1, "cwd": str(tmp_path), "cmd": "runner"}]
    monkeypatch.setattr(leftoverprocs, "_ancestors", lambda: {100, 50})
    monkeypatch.delenv("TTP_HANDOFF_CHECK_AT", raising=False)
    rc, msg = leftoverprocs.check({"status": "done"}, wt, procs)
    assert rc == 1 and all(f"pid {n} " in msg for n in (101, 102, 103))
    monkeypatch.setenv("TTP_HANDOFF_CHECK_AT", "stop")
    rc, msg = leftoverprocs.check({"status": "done"}, wt, procs)
    assert rc == 1 and "pid 101 " not in msg and "pid 102 " in msg and "pid 103 " in msg


_GW9846_DIFF = """\
diff --git a/tests/test_x.py b/tests/test_x.py
--- a/tests/test_x.py
+++ b/tests/test_x.py
@@ -1,0 +2,10 @@
+    out = Path("/tmp/ttp-x.json")
+    cfg = Path.home() / ".ttp"
+    log = tmp_path / "tmp" / "x.log"
+    monkeypatch.setenv("HOME", "/home/someone")
+    # writes /tmp/ttp-x.json in the real run
+    keep = Path("/var/tmp/y")
+    '''Scratch under /tmp goes, ~/models stays.'''
+    assert any(x.endswith("/home/someone") for x in gone)
+    passwd = "app:x:1001:1001::/home/app:/bin/bash"
+    home = fake / "home/deployer"  # ours by its ~/app
diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,0 +2 @@
+CACHE = "/tmp/app-cache"
"""


def test_glm_test_hygiene_flags_added_test_lines_naming_real_paths_only():
    from ttp import handoffcheck
    got = handoffcheck.glm_test_hygiene(_GW9846_DIFF)
    assert len(got) == 2 and all(g.startswith("tests/test_x.py: ") for g in got), got
    assert "/tmp" in got[0] and "Path.home()" in got[1]
    assert handoffcheck.glm_test_hygiene(_GW9846_DIFF.replace("+    out", "     out")) == got[1:]   # context line


def test_handoff_gaps_want_a_base_failing_run_and_each_numbered_spec_step():
    from ttp import handoffcheck
    diff = "+++ b/tests/test_x.py\n+def test_y():\n+++ b/src/x.py\n+def test_helper():\n"
    spec = "(a) fix x\n(b) test it\nContext:\n1. an earlier finding\n2. another\n"
    ran = "pytest tests/test_x.py::test_y on base: 1 failed"
    gaps = handoffcheck.handoff_gaps(diff, spec, {"self_check": "(a) done"})
    assert len(gaps) == 2 and "test_y" in gaps[0] and "test_helper" not in gaps[0] and "step b:" in gaps[1], gaps
    assert handoffcheck.handoff_gaps(diff, spec, {"self_check": f"{ran}. (a) done; (b) not done: no device"}) == []
    assert handoffcheck.handoff_gaps(diff, spec, {"self_check": "test_y fails on main 571cc6c8. (a)-(b) done"}) == []
    assert handoffcheck.handoff_gaps("+++ b/src/x.py\n+x = 1\n", "1. one step\n", {}) == []
    # the spec's own steps end at a Restrictions or markdown Context heading; a commit id alone shows no run
    for end in ("Restrictions (binding):", "**Context:**"):
        assert handoffcheck.handoff_gaps("", f"(a) fix x\n(b) test it\n{end}\n1. never push\n2. no secrets\n",
                                         {"self_check": "(a) done; (b) done"}) == [], end
    assert handoffcheck.handoff_gaps(diff, "", {"commits": ["1a2b3c4d"], "summary": "no test fails"})


def _gw9846_task(p, provider, model, branch, spec="spec"):
    tid = p.db.add_task("fix the helper", spec, kind="code", tier="standard", origin="coordinator")
    p.db.update_task(tid, branch=branch)
    p.db.x("INSERT INTO runs(task, role, provider, model, status) VALUES(?, 'worker', ?, ?, 'done')",
           (tid, provider, model))
    return p.db.task(tid)


def test_a_glm_code_runs_hand_off_is_sent_back_for_a_test_on_the_real_tmp(env):
    """A code hand-off meets the built-in check whatever ran it: a GLM run's test lines name real paths, and
    every run's new tests must come with a base-failing run line."""
    from ttp import handoffcheck, route
    p = make(env)
    git = lambda *a: subprocess.run(["git", "-C", str(p.root), *a], check=True, capture_output=True)   # noqa: E731
    git("checkout", "-q", "-b", "ttp/gw9846")
    (p.root / "tests").mkdir(exist_ok=True)
    (p.root / "tests" / "test_gw9846.py").write_text('def test_x():\n    out = Path("/tmp/ttp-x.json")\n')
    git("add", "-A")
    git("commit", "-qm", "a test on the real tmp")
    git("checkout", "-q", "-")
    glm = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/gw9846")
    got = handoffcheck.verdict(p, {}, glm, {"status": "done"}, None)
    assert got["failed"]["name"] == handoffcheck.GLM_CHECK and "test_gw9846.py" in got["failed"]["output"], got
    assert handoffcheck.verdict(p, {}, glm, {"status": "waiting"}, None) == {}
    claude = _gw9846_task(p, "claude", "opus", "ttp/gw9846")
    assert handoffcheck.verdict(p, {}, claude, {"status": "blocked"}, None) == {}   # a test it could not run on the base
    got = handoffcheck.verdict(p, {}, claude, {"status": "done"}, None)
    assert got["failed"]["name"] == handoffcheck.CODE_CHECK, got
    assert "no line showing them fail on the base" in got["failed"]["output"], got
    assert "put the command and its failing result in your self_check" in got["failed"]["output"], got
    ran = "pytest tests/test_gw9846.py at base 1111111: 1 failed"
    assert handoffcheck.verdict(p, {}, claude, {"status": "done", "self_check": ran}, None) == {}


def _scope_repo(env):
    """A project, a git helper and a commit helper writing one file per commit on the current branch."""
    p = make(env)
    def git(*a):
        return subprocess.run(["git", "-C", str(p.root), *a], check=True, capture_output=True, text=True).stdout.strip()
    def commit(rel, text):
        (p.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (p.root / rel).write_text(text)
        git("add", "-A")
        git("commit", "-qm", f"add {rel}")
        return git("rev-parse", "HEAD")
    return p, git, commit


def _scope_task(p, branch, fork, labels=()):
    from ttp import worktree
    tid = p.db.add_task("fix the helper", "spec", kind="code", tier="standard", origin="coordinator",
                        labels=list(labels))
    p.db.update_task(tid, branch=branch)
    worktree.record_fork_point(p.root, tid, fork)
    return p.db.task(tid)


def test_the_new_test_check_skips_tests_a_merge_brings_in_unchanged_from_main(env):
    """A branch that merged the base branch in owes no base-failing run for the tests main added since its
    fork: they are blob-identical to merged main; a test the branch adds itself still owes one."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/scope-merge")
    commit("src_merge.py", "x = 1\n")
    git("checkout", "-q", main)
    commit("tests/test_from_main.py", "def test_main_one():\n    assert True\n")
    git("checkout", "-q", "ttp/scope-merge")
    git("merge", "-q", "--no-edit", main)
    git("checkout", "-q", main)
    task = _scope_task(p, "ttp/scope-merge", fork)
    assert handoffcheck.verdict(p, {}, task, {"status": "done"}, None) == {}
    git("checkout", "-q", "ttp/scope-merge")
    commit("tests/test_mine.py", "def test_mine_one():\n    assert True\n")
    git("checkout", "-q", main)
    got = handoffcheck.verdict(p, {}, task, {"status": "done"}, None)
    assert got["failed"]["name"] == handoffcheck.CODE_CHECK, got
    assert "test_mine_one" in got["failed"]["output"] and "test_main_one" not in got["failed"]["output"], got


def test_the_new_test_check_skips_a_continued_tasks_accepted_tests_with_no_delta(env):
    """A task continuing an accepted head, with no commit of its own, owes no base-failing run for the tests
    that head already holds, though its recorded fork is the lineage's original one."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/t1-old")
    commit("tests/test_old.py", "def test_old_one():\n    assert True\n")
    git("branch", "ttp/t2-new")
    git("checkout", "-q", main)
    old = _scope_task(p, "ttp/t1-old", fork)
    new = _scope_task(p, "ttp/t2-new", fork, labels=[f"continues:{old['id']}"])
    assert handoffcheck.verdict(p, {}, new, {"status": "done"}, None) == {}
    assert handoffcheck.verdict(p, {}, old, {"status": "done"}, None)["failed"]["name"] == handoffcheck.CODE_CHECK


def test_the_new_test_check_still_wants_a_base_failing_run_for_a_continued_tasks_own_test(env):
    """A continued task's own new test still owes the base-failing run line; the accepted head's do not."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/t1-old")
    commit("tests/test_old.py", "def test_old_one():\n    assert True\n")
    git("checkout", "-q", "-b", "ttp/t2-new")
    commit("tests/test_new.py", "def test_new_one():\n    assert True\n")
    git("checkout", "-q", main)
    old = _scope_task(p, "ttp/t1-old", fork)
    new = _scope_task(p, "ttp/t2-new", fork, labels=[f"continues:{old['id']}"])
    got = handoffcheck.verdict(p, {}, new, {"status": "done"}, None)
    assert got["failed"]["name"] == handoffcheck.CODE_CHECK, got
    assert "test_new_one" in got["failed"]["output"] and "test_old_one" not in got["failed"]["output"], got
    ran = "pytest tests/test_new.py at base 1111111: 1 failed"
    assert handoffcheck.verdict(p, {}, new, {"status": "done", "self_check": ran}, None) == {}


def test_the_new_test_check_passes_a_branch_started_on_a_newer_base_with_no_commit_of_its_own(env):
    """A branch whose spec started it on a head of the remote's main, newer than its recorded fork and than
    the stale local main, adds no commit of its own: the tests that head added are not the task's."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "upstream-main")
    newer = commit("tests/test_from_main.py", "def test_main_one():\n    assert True\n")
    git("update-ref", "refs/remotes/origin/main", newer)
    git("branch", "ttp/spec-start")
    git("checkout", "-q", main)
    git("branch", "-D", "upstream-main")
    task = _scope_task(p, "ttp/spec-start", fork)
    assert handoffcheck.verdict(p, {}, task, {"status": "done"}, None) == {}


def test_the_new_test_check_skips_the_remotes_main_merged_over_a_stale_local_main(env):
    """Local main is behind the remote's main and the branch merged the remote's: the tests that brought in
    are not the task's; a test the branch's own commit adds still owes a base-failing run."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "upstream-main")
    newer = commit("tests/test_from_main.py", "def test_main_one():\n    assert True\n")
    git("update-ref", "refs/remotes/origin/main", newer)
    git("checkout", "-q", "-b", "ttp/stale-main", fork)
    commit("src_stale.py", "x = 1\n")
    git("merge", "-q", "--no-edit", "origin/main")
    git("checkout", "-q", main)
    git("branch", "-D", "upstream-main")
    task = _scope_task(p, "ttp/stale-main", fork)
    assert handoffcheck.verdict(p, {}, task, {"status": "done"}, None) == {}
    git("checkout", "-q", "ttp/stale-main")
    commit("tests/test_mine.py", "def test_mine_one():\n    assert True\n")
    git("checkout", "-q", main)
    got = handoffcheck.verdict(p, {}, task, {"status": "done"}, None)
    assert got["failed"]["name"] == handoffcheck.CODE_CHECK, got
    assert "test_mine_one" in got["failed"]["output"] and "test_main_one" not in got["failed"]["output"], got


def test_the_stop_hook_refuses_a_code_hand_off_adding_a_test_with_no_base_failing_run(env, monkeypatch):
    """With no project checks configured at all, the Stop hook still refuses a code hand-off whose new
    test shows no run failing on the base, and lets it through once the run line is in self_check."""
    from ttp import handoffcheck
    p = make(env)
    git = lambda *a: subprocess.run(["git", "-C", str(p.root), *a], check=True, capture_output=True)   # noqa: E731
    git("checkout", "-q", "-b", "ttp/gw9886")
    (p.root / "tests").mkdir(exist_ok=True)
    (p.root / "tests" / "test_gw9886.py").write_text("def test_z():\n    assert calc(1) == 2\n")
    git("add", "-A")
    git("commit", "-qm", "a test")
    git("checkout", "-q", "-")
    tid = p.db.add_task("fix the helper", "spec", kind="code", tier="light", origin="coordinator")
    p.db.update_task(tid, branch="ttp/gw9886")
    run_dir = _hc_session(env, p, tid, monkeypatch)
    out = _hc_stop(monkeypatch, run_dir, {"status": "done", "summary": "fixed"})
    assert out["decision"] == "block" and handoffcheck.CODE_CHECK in out["reason"], out
    assert "fail on the base" in out["reason"], out
    assert _hc_stop(monkeypatch, run_dir, {"status": "done", "summary": "fixed",
                                           "self_check": "pytest tests/test_gw9886.py at base 1111111: 1 failed"}) is None


def test_the_base_failing_run_check_matches_each_whole_handoff_line():
    from ttp import handoffcheck
    diff = """--- /dev/null
+++ b/tests/test_example.py
@@ -0,0 +1,2 @@
+def test_example():
+    assert False
"""
    long_line = ("Base 204b996ad with head's tests/test_example.py: python -m pytest -q "
                 "tests/test_example.py -k 'a_long_test_name_that_makes_the_command_exceed_the_old_window' "
                 "-> 1 failed")
    assert handoffcheck.new_test_gap(diff, {"self_check": long_line}) is None
    assert handoffcheck.new_test_gap(diff, {"self_check": "Head tests/test_example.py: 1 failed"})
    assert handoffcheck.new_test_gap(diff, {"self_check": "Head 204b996ad: tests/test_example.py: 1 failed"})
    for wording in ("head commit", "head sha", "head at", "head is", "head was", "head tip", "head commit sha"):
        line = f"{wording} 204b996ad: tests/test_example.py: 1 failed"
        assert handoffcheck.new_test_gap(diff, {"self_check": line}), line
    assert handoffcheck.new_test_gap(diff, {"self_check": "HEAD (204b996ad): tests/test_example.py: 1 failed"})
    both = "head d7bf756d5 passes; base b6b986aca: tests/test_example.py: 3 failed"
    assert handoffcheck.new_test_gap(diff, {"self_check": both}) is None
    assert handoffcheck.new_test_gap(diff, {"self_check": "Base 204b996ad", "summary": "1 failed"})
    assert handoffcheck.new_test_gap(diff, {"self_check": "Base 204b996ad\n1 failed"})
    semi = "Base 204b996ad: cd repo; python -m pytest -q tests/test_example.py -> 1 failed"
    assert handoffcheck.new_test_gap(diff, {"self_check": semi}) is None
    checkout = "git checkout 204b996ad -- plugins && git checkout HEAD -- tests; pytest tests/test_example.py -> 1 failed"
    assert handoffcheck.new_test_gap(diff, {"self_check": checkout}) is None


def test_a_glm_hand_off_is_sent_back_for_an_incident_comment_and_passes_once_it_states_the_rule(env):
    from ttp import handoffcheck, route
    p = make(env)
    git = lambda *a: subprocess.run(["git", "-C", str(p.root), *a], check=True, capture_output=True)   # noqa: E731
    git("checkout", "-q", "-b", "ttp/gw9860")
    src = p.root / "gw9860.py"
    src.write_text('def f():\n    """Fixed after the outage on 2026-11-24."""\n    return 1\n')
    git("add", "-A")
    git("commit", "-qm", "an incident docstring")
    git("checkout", "-q", "-")
    glm = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/gw9860")
    got = handoffcheck.verdict(p, {}, glm, {"status": "done"}, None)
    assert "gw9860.py:2: Fixed after the outage" in got["failed"]["output"], got
    git("checkout", "-q", "ttp/gw9860")
    src.write_text('def f():\n    """One per call: a retry never doubles it."""\n    return 1\n')
    git("commit", "-qam", "the rule instead")
    git("checkout", "-q", "-")
    assert handoffcheck.verdict(p, {}, glm, {"status": "done"}, None) == {}


def test_a_glm_code_hand_off_missing_the_self_check_lines_goes_back_once_and_is_then_accepted(env, tmp_path):
    """The three labelled lines are asked for once per run, of a GLM run's done hand-off only; the second
    hand-off passes whatever it holds, and nothing else in the check counts it."""
    from ttp import handoffcheck, route
    p = make(env)
    git = lambda *a: subprocess.run(["git", "-C", str(p.root), *a], check=True, capture_output=True)   # noqa: E731
    git("checkout", "-q", "-b", "ttp/gw11279")
    (p.root / "gw11279.py").write_text("def f():\n    return 1\n")
    git("add", "-A")
    git("commit", "-qm", "a change")
    git("checkout", "-q", "-")
    glm = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/gw11279", "change gw11279.py")
    claude = _gw9846_task(p, "claude", "opus", "ttp/gw11279")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    done = {"status": "done", "self_check": "all fine"}
    got = handoffcheck.verdict(p, {}, glm, done, run_dir)
    assert got["failed"]["name"] == handoffcheck.GLM_CHECK, got
    assert all(f"`{x}:`" in got["failed"]["output"] for x in ("holds", "defined", "tests")), got
    assert got["failed"][handoffcheck.SELF_FAILED]   # the daemon's send-back records it on the task
    assert handoffcheck.verdict(p, {}, glm, done, run_dir) == {}   # asked once: the same hand-off now passes
    other = tmp_path / "run2"
    other.mkdir()
    told = {**glm, "result": json.dumps({handoffcheck.SELF_KEY: True})}   # the send-back's new run dir has no marker
    assert handoffcheck.verdict(p, {}, told, done, other) == {}
    full = "holds: none\ndefined: none\ntests: tests/test_x.py 12 passed"
    assert handoffcheck.verdict(p, {}, glm, {**done, "self_check": full}, other) == {}
    assert not (other / handoffcheck.SELF_FILE).exists()
    nocount = {**done, "self_check": "holds: none\ndefined: none\ntests: all pass"}   # a tests line needs its counts
    assert "(with its counts)" in handoffcheck.verdict(p, {}, glm, nocount, other)["failed"]["output"]
    third = tmp_path / "run3"
    third.mkdir()
    assert handoffcheck.verdict(p, {}, glm, {"status": "blocked"}, third) == {}   # only a done hand-off owes them
    assert handoffcheck.verdict(p, {}, claude, done, third) == {}   # a Claude run owes none
    assert not (third / handoffcheck.SELF_FILE).exists()


def _probe_branch(p, rel, text):
    git = lambda *a: subprocess.run(["git", "-C", str(p.root), *a], check=True, capture_output=True)   # noqa: E731
    git("checkout", "-q", "-b", "ttp/probes")
    (p.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (p.root / rel).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "change")
    git("checkout", "-q", "-")


def _probe_task(p, even):
    """A GLM code task on the branch, with an even (treatment) or odd (control) id."""
    from ttp import route
    while True:
        task = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/probes")
        if (task["id"] % 2 == 0) == even:
            return task


def test_the_probe_arm_is_the_task_id_parity():
    from ttp import codearm
    assert [codearm.probe_arm(i) for i in (2, 3, 10, 11)] == ["treatment", "control", "treatment", "control"]


def test_a_treatment_arm_glm_hand_off_that_changes_code_is_sent_back_without_probes(env):
    """With glm_probes on: a treatment-arm GLM hand-off changing code needs two filled-in probes (in the hand-off or
    its self_check); the control arm, a docs-only change, a blocked hand-off and a project with the flag off owe none."""
    from ttp import handoffcheck
    p = make(env)
    _probe_branch(p, "src/rule.py", "def rule(x):\n    return x\n")
    treat, control = _probe_task(p, True), _probe_task(p, False)
    done = {"status": "done"}
    assert handoffcheck.verdict(p, {}, treat, done, None) == {}, "the flag is off"
    p.set_config("glm.probes", True)
    got = handoffcheck.verdict(p, {}, treat, done, None)
    assert got["failed"]["name"] == handoffcheck.GLM_CHECK and "adversarial probes" in got["failed"]["output"], got
    assert handoffcheck.verdict(p, {}, control, done, None) == {}, "the control arm owes none"
    assert handoffcheck.verdict(p, {}, treat, {"status": "blocked"}, None) == {}
    one = {"input": "[]", "output": "0", "expected": "0"}
    assert handoffcheck.verdict(p, {}, treat, {**done, "probes": [one]}, None)["failed"], "one probe is too few"
    assert handoffcheck.verdict(p, {}, treat, {**done, "probes": [one, {**one, "output": ""}]}, None)["failed"]
    assert handoffcheck.verdict(p, {}, treat, {**done, "probes": [one, {**one, "input": "[-1]"}]}, None) == {}
    assert handoffcheck.verdict(p, {}, treat, {**done, "self_check": {"probes": [one, one]}}, None) == {}
    p.set_config("glm.probes", False)
    assert handoffcheck.verdict(p, {}, treat, done, None) == {}, "its own false turns it off"


def test_a_treatment_arm_docs_only_change_owes_no_probes(env):
    from ttp import handoffcheck
    p = make(env)
    _probe_branch(p, "docs/notes.md", "A note.\n")
    p.set_config("glm.probes", True)
    assert handoffcheck.verdict(p, {}, _probe_task(p, True), {"status": "done"}, None) == {}


def test_only_a_treatment_arm_glm_code_prompt_asks_for_probes(env):
    from ttp import route
    from ttp.prompts import worker_task
    p = make(env)
    ids = []
    while len({i % 2 for i in ids}) < 2:
        ids.append(p.db.add_task("t", "s", kind="code", tier="light", origin="user"))
    even, odd = [next(i for i in ids if i % 2 == par) for par in (0, 1)]
    ask = lambda tid, prov: "Adversarial probes" in worker_task(p, p.db.task(tid), str(p.root), None, provider=prov)   # noqa: E731
    assert not ask(even, route.TO), "the flag is off"
    p.set_config("glm.probes", True)
    assert ask(even, route.TO) and not ask(odd, route.TO) and not ask(even, "claude")


def _big_branch(p, branch, lines):
    git = lambda *a: subprocess.run(["git", "-C", str(p.root), *a], check=True, capture_output=True)   # noqa: E731
    git("checkout", "-q", "-b", branch)
    (p.root / "src").mkdir(exist_ok=True)
    (p.root / "src" / "big.py").write_text("".join(f"x{i} = 1\n" for i in range(lines)))   # 1 is no magic number: the size gap is what these tests check, not the slop gate
    (p.root / "tests").mkdir(exist_ok=True)
    (p.root / "tests" / "test_big.py").write_text("".join(f"y{i} = {i}\n" for i in range(400)))
    git("add", "-A")
    git("commit", "-qm", "a big change")
    git("checkout", "-q", "-")


def test_a_glm_run_hand_off_that_is_not_done_owes_no_size_split(env):
    """The size split is owed by a done or needs_review hand-off on every route, as on the Claude route."""
    from ttp import handoffcheck, route
    p = make(env)
    _big_branch(p, "ttp/big2", 200)
    glm = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/big2")
    got = handoffcheck.verdict(p, {}, glm, {"status": "done"}, None)
    assert "adds 200 non-test lines" in got["failed"]["output"], got
    blocked = handoffcheck.verdict(p, {}, glm, {"status": "blocked"}, None)
    assert "non-test lines" not in json.dumps(blocked), blocked


def test_a_code_hand_off_over_the_stack_size_is_sent_back_unless_stacked_or_reasoned(env):
    """More than review.stack_lines non-test added lines (tests do not count) must be a stacked part or say why
    on its own line; the cap is a setting and 0 turns it off."""
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big1", 200)
    task = _gw9846_task(p, "claude", "opus", "ttp/big1")
    done = {"status": "done"}
    got = handoffcheck.verdict(p, {}, task, done, None)
    assert got["failed"]["name"] == handoffcheck.CODE_CHECK, got
    assert "adds 200 non-test lines" in got["failed"]["output"] and "continue:" in got["failed"]["output"], got
    assert handoffcheck.verdict(p, {}, task, {"status": "blocked"}, None) == {}
    assert handoffcheck.verdict(p, {}, task, {**done, "summary": "ok\nwhy this size: one indivisible rule"}, None) == {}
    assert handoffcheck.verdict(p, {}, task, {**done, "no_split": "one rule"}, None) == {}
    size_line = ("Size: a change over ~150 non-test lines lands as stacked parts. Land part 1 and return the rest "
                 "as `continue:`.")
    p.db.update_task(task["id"], spec="Goal: fix it.\n" + size_line)
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, None)   # the instruction is not a part
    assert got["failed"]["name"] == handoffcheck.CODE_CHECK, got
    for spec in ("Part 2 of 3: the daemon hook", "Goal\nStacked part two: the hook\n" + size_line, "part 2: the hook"):
        p.db.update_task(task["id"], spec=spec)
        assert handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, None) == {}, spec
    first = p.db.add_task("part 1", "spec", kind="code", tier="standard", origin="coordinator")
    p.db.update_task(task["id"], spec="spec", depends_on=json.dumps([first]))
    assert handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, None) == {}   # it stacks on a code task
    p.db.update_task(task["id"], depends_on="[]")
    p.set_config("review.stack_lines", 250)
    assert handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, None) == {}
    p.set_config("review.stack_lines", 0)
    assert handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, None) == {}


def test_a_code_hand_off_under_the_stack_size_passes(env):
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big2", 150)
    assert handoffcheck.verdict(p, {}, _gw9846_task(p, "claude", "opus", "ttp/big2"), {"status": "done"}, None) == {}


def test_the_size_split_blocks_once_then_stays_as_a_note(env, monkeypatch):
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big-repeat", 200)
    task = _gw9846_task(p, "claude", "opus", "ttp/big-repeat")
    done = {"status": "done"}
    run_dir = env["tmp"] / "run-hc-size-daemon"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps(done))
    sent = _hc_finish(p, task["id"], run_dir)
    recorded = json.loads(sent["result"])
    assert sent["status"] == "queued" and recorded[handoffcheck.SIZE_KEY], sent["result"]
    fresh = _hc_session(env, p, task["id"], monkeypatch)
    assert _hc_stop(monkeypatch, fresh, done) is None, "a new run is not refused for the same split"
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, fresh)
    assert got["failed"] is None, got
    assert any("not blocking again" in n and "continue:" in n for n in got["notes"]), got
    _hc_setup(env, p, [{"name": "another check", "run": "echo another failure; exit 1"}])
    second = _hc_finish(p, task["id"], fresh)
    assert second["status"] == "queued" and json.loads(second["result"])[handoffcheck.SIZE_KEY]
    p.db.update_task(task["id"], result=json.dumps({handoffcheck.KEY: 1, "woke": "new tests failed"}))
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, None)
    assert "adds 200 non-test lines" in got["failed"]["output"], "an unrelated refusal is not the size warning"


def test_the_size_split_record_survives_a_waiting_hand_off(env, monkeypatch):
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big-waiting", 200)
    task = _gw9846_task(p, "claude", "opus", "ttp/big-waiting")
    done = {"status": "done"}
    first = _hc_session(env, p, task["id"], monkeypatch)
    (first / "result.json").write_text(json.dumps(done))
    sent = _hc_finish(p, task["id"], first)
    assert sent["status"] == "queued" and json.loads(sent["result"])[handoffcheck.SIZE_KEY]
    waiting = _hc_session(env, p, task["id"], monkeypatch)
    (waiting / "result.json").write_text(json.dumps({"status": "waiting", "summary": "checks running", "retry_when": "true", handoffcheck.SIZE_KEY: False}))
    held = _hc_finish(p, task["id"], waiting)
    held_result = json.loads(held["result"])
    assert held_result["status"] == "waiting" and held_result[handoffcheck.SIZE_KEY], held
    fresh = _hc_session(env, p, task["id"], monkeypatch)
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, fresh)
    assert got["failed"] is None and any("not blocking again" in n for n in got["notes"]), got
    (fresh / "result.json").write_text(json.dumps(done))
    assert _hc_finish(p, task["id"], fresh)["status"] == "done"


def test_a_stop_hook_size_refusal_survives_a_waiting_hand_off(env, monkeypatch):
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big-stop-waiting", 200)
    task = _gw9846_task(p, "claude", "opus", "ttp/big-stop-waiting")
    done = {"status": "done"}
    first = _hc_session(env, p, task["id"], monkeypatch)
    refused = _hc_stop(monkeypatch, first, done)
    assert refused["decision"] == "block" and "adds 200 non-test lines" in refused["reason"]
    (first / "result.json").write_text(json.dumps({"status": "waiting", "summary": "checks running", "retry_when": "true"}))
    held = _hc_finish(p, task["id"], first)
    held_result = json.loads(held["result"])
    assert held_result["status"] == "waiting" and held_result[handoffcheck.SIZE_KEY], held
    fresh = _hc_session(env, p, task["id"], monkeypatch)
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, fresh)
    assert got["failed"] is None and any("not blocking again" in n for n in got["notes"]), got
    (fresh / "result.json").write_text(json.dumps(done))
    assert _hc_finish(p, task["id"], fresh)["status"] == "done"


def test_the_size_split_record_survives_a_pass_and_requeue(env, monkeypatch):
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big-pass-requeue", 200)
    task = _gw9846_task(p, "claude", "opus", "ttp/big-pass-requeue")
    done = {"status": "done"}
    first = _hc_session(env, p, task["id"], monkeypatch)
    (first / "result.json").write_text(json.dumps(done))
    assert _hc_finish(p, task["id"], first)["status"] == "queued"
    passing = _hc_session(env, p, task["id"], monkeypatch)
    (passing / "result.json").write_text(json.dumps(done))
    passed = _hc_finish(p, task["id"], passing)
    assert passed["status"] == "done" and json.loads(passed["result"])[handoffcheck.SIZE_KEY]
    fresh = _hc_session(env, p, task["id"], monkeypatch)
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, fresh)
    assert got["failed"] is None and any("not blocking again" in n for n in got["notes"]), got
    (fresh / "result.json").write_text(json.dumps(done))
    assert _hc_finish(p, task["id"], fresh)["status"] == "done"


def test_a_worker_cannot_set_the_size_split_record(env):
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big-worker-key", 150)
    task = _gw9846_task(p, "claude", "opus", "ttp/big-worker-key")
    run_dir = env["tmp"] / "run-hc-size-worker-key"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done", handoffcheck.SIZE_KEY: True}))
    finished = _hc_finish(p, task["id"], run_dir)
    assert finished["status"] == "done" and handoffcheck.SIZE_KEY not in json.loads(finished["result"])



@pytest.mark.parametrize("early", ("held", "guard"))
def test_the_size_split_record_survives_early_finish_rewrites(env, monkeypatch, early):
    from ttp import handoffcheck, streamguard
    p = make(env)
    _big_branch(p, f"ttp/big-early-{early}", 150)
    task = _gw9846_task(p, "claude", "opus", f"ttp/big-early-{early}")
    p.db.update_task(task["id"], result=json.dumps({"status": "done", handoffcheck.SIZE_KEY: True}))
    run_dir = _hc_session(env, p, task["id"], monkeypatch)
    (run_dir / "result.json").write_text(json.dumps({"status": "done"}))
    if early == "guard":
        (run_dir / streamguard.GUARD_FILE).write_text(json.dumps({"why": "refused", "tool": "Bash"}))
    finished = _hc_finish(p, task["id"], run_dir, held="runtime changed" if early == "held" else "")
    assert json.loads(finished["result"])[handoffcheck.SIZE_KEY], finished


def test_the_size_split_record_survives_deferred_push_verification(env):
    from ttp import handoffcheck, pushclaim
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage as Usage
    p = make(env)
    task = _gw9846_task(p, "claude", "opus", "ttp/big-deferred")
    p.db.update_task(task["id"], result=json.dumps({"status": "done", handoffcheck.SIZE_KEY: True}))
    run_dir = env["tmp"] / "run-hc-size-deferred"
    run_dir.mkdir()
    d = Daemon(p.base)
    with d.p.db.tx():
        deferred = d._defer_for_push({"task": task["id"], "id": 1}, p.db.task(task["id"]), run_dir,
                                     Usage(cost_usd=1.0), None, {"status": "done"}, "done",
                                     [{"source": "test", "marker": True}])
    assert deferred and json.loads(p.db.task(task["id"])["result"])[handoffcheck.SIZE_KEY]
    assert json.loads((run_dir / pushclaim.HANDOFF).read_text())["status"] == "done"


def test_result_truncation_keeps_the_size_split_record():
    from ttp.db import dump_result
    from ttp.handoffcheck import SIZE_KEY
    result = {"status": "done", "summary": "x", SIZE_KEY: True, **{f"k{i}": 0 for i in range(100)}}
    clipped = json.loads(dump_result(result, limit=400))
    assert clipped["clipped"] and clipped[SIZE_KEY]


def test_an_unrelated_stop_failure_does_not_mark_the_size_split_told(env, monkeypatch):
    from ttp import handoffcheck
    p = make(env)
    _big_branch(p, "ttp/big-unrelated-stop", 150)
    task = _gw9846_task(p, "claude", "opus", "ttp/big-unrelated-stop")
    _hc_setup(env, p, [{"name": "unrelated", "run": f"echo '{handoffcheck.SIZE_MARK}'; exit 1"}])
    run_dir = _hc_session(env, p, task["id"], monkeypatch)
    handoff = {"status": "done", "self_check": "Base 6c545c2b4: tests/test_big.py: 1 failed"}
    refused = _hc_stop(monkeypatch, run_dir, handoff)
    assert refused["decision"] == "block" and "unrelated" in refused["reason"]
    assert not (run_dir / handoffcheck.SIZE_STOP_FILE).exists()
    monkeypatch.setattr(handoffcheck, "builtin_check", lambda *args: (
        {"name": handoffcheck.CODE_CHECK, "output": f"another failure quotes {handoffcheck.SIZE_MARK}"}, []))
    run_dir = _hc_session(env, p, task["id"], monkeypatch)
    assert _hc_stop(monkeypatch, run_dir, handoff)["decision"] == "block"
    assert not (run_dir / handoffcheck.SIZE_STOP_FILE).exists()


def test_an_urgent_size_split_is_advice_not_a_send_back(env, monkeypatch):
    from ttp import handoffcheck, route
    p = make(env)
    _big_branch(p, "ttp/big-urgent", 200)
    task = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/big-urgent", "change src/big.py")
    p.db.update_task(task["id"], priority=1)
    run_dir = _hc_session(env, p, task["id"], monkeypatch)
    done = {"status": "done", "self_check": "holds: none\ndefined: none\ntests: tests/test_x.py 3 passed"}
    assert _hc_stop(monkeypatch, run_dir, done) is None
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, run_dir)
    assert got["failed"] is None, got
    assert any("urgent" in n and "continue:" in n for n in got["notes"]), got


_SLOPPY = "STATE = {}\n\n\ndef calc(v):\n    return v * 60  # we saw this break on 2026-11-30\n"


def _slop_task(p, provider, model, branch, fork):
    """A code task on `branch` with its fork point recorded and a worker run row naming its provider."""
    from ttp import worktree
    tid = p.db.add_task("fix the helper", "spec", kind="code", tier="standard", origin="coordinator")
    p.db.update_task(tid, branch=branch)
    worktree.record_fork_point(p.root, tid, fork)
    p.db.x("INSERT INTO runs(task, role, provider, model, status) VALUES(?, 'worker', ?, ?, 'done')",
           (tid, provider, model))
    return p.db.task(tid)


def test_a_sloppy_first_hand_off_is_refused_with_the_findings_and_the_second_goes_through(env):
    """The slop scan of the run's diff gates a code hand-off: the first one with findings is sent back
    with them listed; the task's next hand-off goes through with the findings noted for the reviewer,
    so the gate never loops."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop1")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    task = _slop_task(p, "claude", "opus", "ttp/slop1", fork)
    got = handoffcheck.verdict(p, {}, task, {"status": "done"}, None)
    assert got["failed"]["name"] == handoffcheck.CODE_CHECK, got
    out = got["failed"]["output"]
    assert "de-slop scan" in out and "magic" in out and "2026-11-30" in out, out
    assert got["notes"] == [], got
    assert handoffcheck.verdict(p, {}, task, {"status": "waiting"}, None) == {}, "a wait is not checked"
    p.db.update_task(task["id"], result=json.dumps({handoffcheck.KEY: 1}))   # its send-back happened
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), {"status": "done"}, None)
    assert got["failed"] is None, got
    assert "slop findings left for the reviewer" in got["notes"][0] and "2026-11-30" in got["notes"][0], got


def test_a_clean_diff_passes_at_once_and_the_off_switch_turns_the_gate_off(env):
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/clean")
    commit("docs/notes.md", "one doc line\n")
    git("checkout", "-q", "-")
    assert handoffcheck.verdict(p, {}, _slop_task(p, "claude", "opus", "ttp/clean", fork),
                                {"status": "done"}, None) == {}
    git("checkout", "-q", "-b", "ttp/sloppy")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    p.set_config("worker.handoff_slop_check", False)
    assert handoffcheck.verdict(p, p.config(), _slop_task(p, "claude", "opus", "ttp/sloppy", fork),
                                {"status": "done"}, None) == {}
    p.set_config("worker.handoff_slop_check", True)
    got = handoffcheck.verdict(p, p.config(), _slop_task(p, "claude", "opus", "ttp/sloppy", fork),
                               {"status": "done"}, None)
    assert "de-slop scan" in got["failed"]["output"], got
    # the gate reads the config it is given, as every other hand-off check does, never the project's own
    off = {"worker": {"handoff_slop_check": False}}
    assert handoffcheck.verdict(p, off, _slop_task(p, "claude", "opus", "ttp/sloppy", fork),
                                {"status": "done"}, None) == {}
    p.set_config("worker.handoff_slop_check", False)
    got = handoffcheck.verdict(p, {}, _slop_task(p, "claude", "opus", "ttp/sloppy", fork), {"status": "done"}, None)
    assert "de-slop scan" in got["failed"]["output"], got


def test_a_change_that_only_removes_slop_is_no_finding(env):
    """A de-slop change has nothing for the gate to refuse: only counts the change adds are findings, so
    a branch that deletes the slop passes at once."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    commit("src/gate.py", _SLOPPY)   # the base carries the slop
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/deslop")
    commit("src/gate.py", "def calc(v):\n    return v\n")
    git("checkout", "-q", "-")
    task = _slop_task(p, "claude", "opus", "ttp/deslop", fork)
    assert handoffcheck.verdict(p, {}, task, {"status": "done"}, None) == {}


def test_the_slop_gate_is_the_same_on_a_glm_run_and_never_blocks_on_a_broken_scan(env, monkeypatch):
    from ttp import handoffcheck, route, slop
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop3")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    glm = _slop_task(p, route.TO, "example-org/glm-x", "ttp/slop3", fork)
    got = handoffcheck.verdict(p, {}, glm, {"status": "done"}, None)
    assert got["failed"]["name"] == handoffcheck.GLM_CHECK and "de-slop scan" in got["failed"]["output"], got
    monkeypatch.setattr(slop, "delta", lambda *a, **k: (_ for _ in ()).throw(slop.Deadline()))
    got = handoffcheck.verdict(p, {}, glm, {"status": "done"}, None)
    # the scan that cannot finish never holds the hand-off: what is left fails on its own merits only
    assert got["failed"]["name"] == handoffcheck.GLM_CHECK and "de-slop scan" not in got["failed"]["output"], got
    assert "time budget" in got["notes"][0], got


def test_the_slop_gate_leaves_a_no_push_changes_notes_files_out_and_still_scans_its_code(env):
    """A change kept off the push branch (its hand-off sets no_push) carries notes files that never land: the gate
    leaves them out of its scan. The same notes on a pushed change, and product code on a no_push one, still count."""
    from ttp import handoffcheck
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/notes")
    for path in ("tmp/probe.py", "scratch/try.py", "NOTES.md"):
        commit(path, _SLOPPY)
    git("checkout", "-q", "-")
    task = _slop_task(p, "claude", "opus", "ttp/notes", fork)
    assert handoffcheck.verdict(p, {}, task, {"status": "done", "no_push": "notes only"}, None) == {}
    got = handoffcheck.verdict(p, {}, task, {"status": "done", "no_push": False}, None)
    assert "de-slop scan" in got["failed"]["output"], got
    git("checkout", "-q", "ttp/notes")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    got = handoffcheck.verdict(p, {}, task, {"status": "done", "no_push": True}, None)
    out = got["failed"]["output"]
    assert "de-slop scan" in out and "src/gate.py" in out and "probe.py" not in out, got


def test_the_slop_gate_scans_only_the_branchs_own_commits_after_a_rebase_onto_a_newer_base(env):
    """A branch rebased (or merged) onto a newer base tip keeps its old recorded fork point: the commits
    between it and the new base are other tasks', so their slop is never the hand-off's; the slop of the
    branch's own commit still is. A stacked task's fork point, past the base branch, stays its base."""
    from ttp import handoffcheck, worktree
    p, git, commit = _scope_repo(env)
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    commit("src/other_task.py", _SLOPPY)   # another task lands on the base after this task's worktree was made
    for how in ("rebase", "merge"):
        git("checkout", "-q", "-b", f"ttp/slop-{how}", fork)
        commit(f"src/own_{how}.py", "def own(v):\n    return v + 1\n")
        git(how, "-q", *(["--no-edit"] if how == "merge" else []), main)
        git("checkout", "-q", main)
        task = _slop_task(p, "claude", "opus", f"ttp/slop-{how}", fork)
        assert handoffcheck.verdict(p, {}, task, {"status": "done"}, None) == {}, how
        assert git("rev-parse", worktree.own_base(p, task, f"ttp/slop-{how}")[0]) == git("rev-parse", main), how
    git("checkout", "-q", "ttp/slop-rebase")
    commit("src/own_sloppy.py", _SLOPPY.replace("calc", "calc_own"))
    git("checkout", "-q", main)
    task = _slop_task(p, "claude", "opus", "ttp/slop-rebase", fork)
    got = handoffcheck.verdict(p, {}, task, {"status": "done"}, None)
    out = got["failed"]["output"]
    assert "de-slop scan" in out and "own_sloppy.py" in out and "other_task.py" not in out, got
    stacked = git("rev-parse", "ttp/slop-merge")
    git("checkout", "-q", "-b", "ttp/slop-stacked", stacked)
    commit("src/stacked.py", "def stacked(v):\n    return v - 1\n")
    git("checkout", "-q", main)
    task = _slop_task(p, "claude", "opus", "ttp/slop-stacked", stacked)
    assert git("rev-parse", worktree.own_base(p, task, "ttp/slop-stacked")[0]) == stacked


def test_a_landed_head_is_scanned_from_the_base_tip_it_landed_on_not_its_old_fork_point(env):
    """Once the head landed on the base (every base holds it), the slop gate and size measure it from the tip
    the base had just before it landed, so other tasks' commits since its old fork point stay out."""
    from ttp import handoffcheck, worktree
    p, git, commit = _scope_repo(env)
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    commit("src/other_task.py", _SLOPPY)
    before = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop-landed", fork)
    commit("src/own_landed.py", "def own(v):\n    return v + 1\n")
    git("rebase", "-q", main)
    git("checkout", "-q", main)
    git("merge", "-q", "--ff-only", "ttp/slop-landed")
    task = _slop_task(p, "claude", "opus", "ttp/slop-landed", fork)
    assert worktree.own_base(p, task, "ttp/slop-landed")[0] == before
    assert handoffcheck.verdict(p, {}, task, {"status": "done"}, None) == {}


def test_the_slop_scan_gets_only_the_time_left_before_the_checks_deadline(env, monkeypatch):
    """By the Stop hook's deadline the slop scan's budget is cut to the time left (never its full
    SLOP_BUDGET_S), and a deadline already past skips the scan with the time-budget note."""
    from ttp import handoffcheck, slop
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop5")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    task = _slop_task(p, "claude", "opus", "ttp/slop5", fork)
    budgets = []
    monkeypatch.setattr(slop, "delta", lambda *a, **k: budgets.append(a[5]) or {
        "base": a[1], "head": a[2], "subsystems": {}, "new_duplicates": [], "new_noisy": []})
    handoffcheck.run(p, {}, task, {"status": "done"}, None, time.monotonic() + 30)
    assert len(budgets) == 1 and 0 < budgets[0] <= 30, budgets
    handoffcheck.run(p, {}, task, {"status": "done"}, None)
    assert budgets[-1] == handoffcheck.SLOP_BUDGET_S, budgets
    got = handoffcheck.run(p, {}, task, {"status": "done"}, None, time.monotonic() - 1)
    assert len(budgets) == 2 and "time budget" in got["notes"][0], (budgets, got)


def test_inside_a_tick_step_the_slop_scan_gets_a_share_of_the_steps_time_left(env, monkeypatch):
    """The daemon's prefetch runs the checks inside its tick step: the slop scan there gets at most
    SLOP_STEP_SHARE of the time left before the step is stopped, never its full SLOP_BUDGET_S, so one
    hand-off's scan never runs the step into its hard stop."""
    from ttp import handoffcheck, slop, stepclock
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop8")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    task = _slop_task(p, "claude", "opus", "ttp/slop8", fork)
    budgets = []
    monkeypatch.setattr(slop, "delta", lambda *a, **k: budgets.append(a[5]) or {
        "base": a[1], "head": a[2], "subsystems": {}, "new_duplicates": [], "new_noisy": []})
    stepclock.begin("reap_runs", 20, 4)
    try:
        handoffcheck.prefetch(p, {}, task, {"status": "done"}, None)
    finally:
        stepclock.end()
    assert len(budgets) == 1 and 0 < budgets[0] <= 24 * handoffcheck.SLOP_STEP_SHARE, budgets
    handoffcheck.prefetch(p, {}, task, {"status": "done"}, None)   # off a step: its own time box
    assert budgets[-1] == handoffcheck.SLOP_BUDGET_S, budgets


def test_a_glm_runs_findings_name_a_flagged_comment_once_whatever_the_gates_wording(env, monkeypatch):
    """The comment-hygiene part of a GLM run's check drops the comments the slop gate's line lists by
    their place in the diff, not by the gate's wording: a reworded findings line still lists each once."""
    from ttp import handoffcheck, route, slop
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop9")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    real = slop.delta_lines
    monkeypatch.setattr(slop, "delta_lines", lambda d, show=20: [
        l.replace("comment line ", "comment at ") for l in real(d, show)])
    got = handoffcheck.verdict(p, {}, _slop_task(p, route.TO, "example-org/glm-x", "ttp/slop9", fork),
                               {"status": "done"}, None)
    out = got["failed"]["output"]
    assert "comment at " in out and out.count(_SLOPPY.rsplit("# ", 1)[1].strip()) == 1, out


def test_a_glm_runs_findings_list_a_flagged_comment_once(env):
    """On a GLM run a comment the slop gate's findings name is not listed again by the
    comment-hygiene part of the same check."""
    from ttp import handoffcheck, route
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop6")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    got = handoffcheck.verdict(p, {}, _slop_task(p, route.TO, "example-org/glm-x", "ttp/slop6", fork),
                               {"status": "done"}, None)
    out = got["failed"]["output"]
    assert "de-slop scan" in out and out.count(_SLOPPY.rsplit("# ", 1)[1].strip()) == 1, out


def test_a_rejudged_hand_off_reports_the_slop_note_the_gate_left(env):
    """Rejudge re-runs the checks a hand-off met, so the slop gate's note (findings left for the
    reviewer) belongs in its report, not dropped after the gate let the hand-off through."""
    from ttp import handoffcheck, rejudge
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop7")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    task = _slop_task(p, "claude", "opus", "ttp/slop7", fork)
    p.db.update_task(task["id"], status="done", result=json.dumps(
        {"status": "done", "summary": "it works", handoffcheck.KEY: 1}))
    lines, code = rejudge.rejudge(p, p.config(), task["id"])
    assert code == 0, lines
    assert any(l.startswith("hand-off note: slop findings left for the reviewer") for l in lines), lines


def test_the_slop_gate_holds_the_stop_hook_and_the_daemon_gate_alike(env, monkeypatch):
    """Every provider's hand-off path meets the gate: the session's Stop hook refuses the stop with the
    findings, and the daemon (the chat bridge and any run whose session ended) sends the hand-off back."""
    from ttp import worktree
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/slop4")
    commit("src/gate.py", _SLOPPY)
    git("checkout", "-q", "-")
    tid = _hc_task(p, kind="code")
    p.db.update_task(tid, branch="ttp/slop4")
    worktree.record_fork_point(p.root, tid, fork)
    run_dir = _hc_session(env, p, tid, monkeypatch)
    out = _hc_stop(monkeypatch, run_dir, {"status": "done", "summary": "adds the gate"})
    assert out and out["decision"] == "block" and "de-slop scan" in out["reason"], out
    # the daemon's own gate (the chat bridge, a session that ended): a fresh task, no send-back yet
    tid = _hc_task(p, kind="code", chat="c2")
    p.db.update_task(tid, branch="ttp/slop4")
    worktree.record_fork_point(p.root, tid, fork)
    run_dir = env["tmp"] / f"run-hc-{tid}-{time.monotonic_ns()}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "adds the gate"}))
    t = _hc_finish(p, tid, run_dir)
    assert t["status"] == "queued" and "de-slop scan" in json.loads(t["result"])["woke"], t["result"]


def _cover_repo(tmp_path, before, after):
    """A git repo in tmp_path holding `before` (path -> text), then `after` committed on top: (git, the base)."""
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    base = ""
    for files in (before, after):
        for path, text in files.items():
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text(text)
        git("add", "-A")
        git("commit", "-qm", "step")
        base = base or git("rev-parse", "HEAD")
    return git, base


def test_the_covering_tests_of_a_touched_module_are_picked_best_first_and_an_untouched_one_is_not(tmp_path):
    """A diff touching src/rules.py picks the tests naming a changed function first, then the rest of the
    tests naming the module, the module's own tests first in each group; a module the diff leaves alone, and
    a test that names neither, add nothing."""
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {"src/rules.py": "def decide(x):\n    return x\n", "plugins/my-plug/rules.py": "LIMIT = 1\n"},
                            {"src/rules.py": "def decide(x):\n    return x + 1\n\ndef other(x):\n    return x\n",
                             "plugins/my-plug/rules.py": "LIMIT = 2\n"})
    diff = lambda path: git("diff", "-U0", base, "HEAD", "--", path)
    (tmp_path / "tests" / "pkg").mkdir(parents=True)
    (tmp_path / "tests" / "pkg" / "rules_cases.py").write_text(
        "def test_own_plain():\n    assert 1\n\ndef test_own_names_it():\n    assert decide(1)\n")
    (tmp_path / "tests" / "pkg" / "other_cases.py").write_text("def test_untouched_cases():\n    assert 1\n")
    (tmp_path / "tests" / "pkg" / "misc_cases.py").write_text("def test_misc_names_it():\n    import rules\n    decide(3)\n")
    (tmp_path / "tests" / "test_pkg.py").write_text(
        "def test_elsewhere_names_the_module():\n    import rules\n\n"
        "def test_elsewhere_names_nothing():\n    assert 1\n\n"
        "def test_elsewhere_names_both():\n    import rules\n    decide(2)\n")
    assert handoffcheck.covering_nodes(tmp_path, diff("src/rules.py"), base) == [
        "tests/test_pkg.py::test_own_names_it", "tests/test_pkg.py::test_misc_names_it", "tests/test_pkg.py::test_elsewhere_names_both",
        "tests/test_pkg.py::test_own_plain", "tests/test_pkg.py::test_elsewhere_names_the_module"]
    (tmp_path / "tests" / "test_my_plug_core.py").write_text("def test_core_names_it():\n    import rules\n")
    assert handoffcheck.covering_nodes(tmp_path, diff("plugins/my-plug/rules.py"), base) == [   # a plugin's own tests only
        "tests/test_pkg.py::test_own_plain", "tests/test_pkg.py::test_own_names_it",
        "tests/test_pkg.py::test_misc_names_it", "tests/test_my_plug_core.py::test_core_names_it"]
    assert handoffcheck.covering_nodes(tmp_path, "+++ b/src/unrelated.py\n", base) == []
    assert handoffcheck.covering_nodes(tmp_path, "+++ b/tests/test_pkg.py\n", base) == []


def test_each_touched_module_ranks_the_callers_of_its_own_changed_functions_first(tmp_path):
    """Two modules in one diff: a module-level change makes testpick give no answer for the first, so its own
    hunks count (top-level defs only, no nested `parse`); the second's functions do not rank tests of the first.
    A test in another module's file that calls a changed function ranks ahead of the module's other own tests."""
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {"src/alpha.py": "LIMIT = 1\n\ndef run_alpha(x):\n    return x\n",
                                       "src/beta.py": "def run_beta(x):\n    return x\n"},
                            {"src/alpha.py": "LIMIT = 2\n\ndef run_alpha(x):\n    def parse(y):\n        return y\n    return parse(x)\n",
                             "src/beta.py": "def run_beta(x):\n    return x + 1\n"})
    (tmp_path / "tests" / "pkg").mkdir(parents=True)
    (tmp_path / "tests" / "pkg" / "alpha_cases.py").write_text("def test_alpha_plain():\n    assert 1\n")
    (tmp_path / "tests" / "pkg" / "beta_cases.py").write_text(
        "def test_beta_names_alpha_function():\n    run_alpha(1)\n\ndef test_beta_names_its_function():\n    run_beta(1)\n")
    (tmp_path / "tests" / "test_pkg.py").write_text(
        "def test_elsewhere_plain():\n    import alpha\n\ndef test_elsewhere_nested_name():\n    import alpha\n    parse(1)\n\n"
        "def test_elsewhere_function():\n    import alpha\n    run_alpha(1)\n\n"
        "def test_elsewhere_string():\n    import alpha\n    return \'\'\'\ndef test_not_a_test():\n    pass\n\'\'\'\n")
    diff = git("diff", "-U0", base, "HEAD")
    assert handoffcheck.covering_nodes(tmp_path, diff, base) == [
        "tests/test_pkg.py::test_beta_names_its_function", "tests/test_pkg.py::test_elsewhere_function",
        "tests/test_pkg.py::test_alpha_plain", "tests/test_pkg.py::test_beta_names_alpha_function",
        "tests/test_pkg.py::test_elsewhere_plain", "tests/test_pkg.py::test_elsewhere_nested_name", "tests/test_pkg.py::test_elsewhere_string"]


def test_the_callers_of_a_renamed_function_rank_ahead_of_the_callers_of_the_one_that_calls_it(tmp_path):
    """A renamed function breaks every test still naming its old name, so those rank first, ahead of the tests
    naming the changed function that called it; a function whose signature alone changed is not taken as gone."""
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {"src/rules.py": "LIMIT = 1\n\ndef cut(x):\n    return x\n\ndef show(x):\n    return cut(x)\n\ndef keep(x):\n    return x\n"},
                            {"src/rules.py": "LIMIT = 2\n\ndef cut_line(x):\n    return x\n\ndef show(x):\n    return cut_line(x)\n\ndef keep(x, y=0):\n    return x\n"})
    (tmp_path / "tests" / "pkg").mkdir(parents=True)
    (tmp_path / "tests" / "pkg" / "rules_cases.py").write_text(
        "def test_shows():\n    show(1)\n\ndef test_keeps():\n    keep(1)\n\ndef test_plain():\n    assert 1\n")
    (tmp_path / "tests" / "pkg" / "misc_cases.py").write_text("def test_cuts():\n    import rules\n    cut(1)\n")
    assert handoffcheck.covering_nodes(tmp_path, git("diff", "-U0", base, "HEAD"), base) == [
        "tests/test_pkg.py::test_cuts", "tests/test_pkg.py::test_shows", "tests/test_pkg.py::test_keeps", "tests/test_pkg.py::test_plain"]

def test_a_test_naming_a_module_only_in_prose_is_not_picked_and_one_that_imports_it_is(tmp_path):
    """The word alone (a docstring, a string, a comment) does not name a module: an import, an attribute use or
    a `ttp.<module>` path does, as testpick decides."""
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {"src/rules.py": "LIMIT = 1\n"}, {"src/rules.py": "LIMIT = 2\n"})
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_pkg.py").write_text(
        'def test_prose_only():\n    """Checks the rules of the road."""\n    assert 1\n\n'
        "def test_imports_it():\n    import rules\n\n"
        "def test_uses_an_attribute():\n    assert rules.LIMIT\n")
    assert handoffcheck.covering_nodes(tmp_path, git("diff", "-U0", base, "HEAD"), base) == [
        "tests/test_pkg.py::test_imports_it", "tests/test_pkg.py::test_uses_an_attribute"]
    (tmp_path / "tests" / "test_prose.py").write_text('def test_only_prose():\n    """The rules."""\n')
    assert "tests/test_prose.py::test_only_prose" not in handoffcheck.covering_nodes(tmp_path, git("diff", "-U0", base, "HEAD"), base)


def test_a_module_the_diff_deletes_picks_the_tests_naming_it_and_its_functions_rank_first(tmp_path):
    """A deleted .py file (`+++ /dev/null`) counts every function it had as removed: the tests naming one rank
    ahead of the other tests naming the module."""
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {"src/rules.py": "def decide(x):\n    return x\n\ndef other(x):\n    return x\n"}, {"src/keep.py": "X = 1\n"})
    (tmp_path / "src" / "rules.py").unlink()
    git("add", "-A")
    git("commit", "-qm", "delete")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_pkg.py").write_text(
        "def test_plain():\n    import rules\n\ndef test_calls_decide():\n    import rules\n    decide(1)\n\n"
        "def test_unrelated():\n    assert 1\n")
    assert handoffcheck.covering_nodes(tmp_path, git("diff", "-U0", base, "HEAD"), base) == [
        "tests/test_pkg.py::test_calls_decide", "tests/test_pkg.py::test_plain"]


def _cover_branch(env, tests_text):
    """A code task on a branch checked out in the project root (as a worker's own worktree is) that changes
    src/rules.py and adds tests/test_rules.py."""
    p, git, commit = _scope_repo(env)
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/cover1")
    commit("src/rules.py", "def decide(x):\n    return x\n")
    head = commit("tests/test_rules.py", tests_text)
    return p, _scope_task(p, "ttp/cover1", fork), head


def test_a_done_hand_off_is_refused_in_run_for_a_covering_test_that_fails_and_passes_once_it_is_named(env, monkeypatch):
    """The Stop hook refuses a done hand-off while a test covering the touched module fails at the head,
    naming it; a test the hand-off names is answered; a test that fails once and passes on the rerun is a flake
    and no finding; a head that passed is not run again."""
    from ttp import handoffcheck
    flake = env["tmp"] / "flake-seen"
    p, task, head = _cover_branch(env, (
        "import pathlib\n\ndef test_rules_decide():\n    assert False, 'broken by the change'\n\n"
        f"def test_rules_flaky():\n    f = pathlib.Path({str(flake)!r})\n    seen = f.exists()\n    f.write_text('x')\n    assert seen\n"))
    run_dir = _hc_session(env, p, task["id"], monkeypatch)
    out = _hc_stop(monkeypatch, run_dir, {"status": "done", "summary": "changes the rule"})
    assert out and out["decision"] == "block", out
    assert "tests/test_rules.py::test_rules_decide" in out["reason"], out
    assert "test_rules_flaky" not in out["reason"] and "1 of the tests that cover" in out["reason"], out
    got = handoffcheck.verdict(p, {}, task, {"status": "done", "summary": "test_rules_decide fails on the base too"},
                               run_dir)
    assert got["failed"] is None and got["notes"][0].endswith(
        "failing and named in the hand-off: tests/test_rules.py::test_rules_decide"), got
    assert (run_dir / handoffcheck.COVER_FILE).read_text().split("\n")[0] == head
    monkeypatch.setattr(handoffcheck, "_pytest", lambda *a: 1 / 0)
    again = handoffcheck.verdict(p, {}, task, {"status": "done", "summary": "x"}, run_dir)
    assert again.get("failed") is None and again["notes"][0].startswith("covering tests: 2 of 2 ran in the 45 s cap, 0 skipped"), \
        "a passed head is not rerun, and its note is kept"
    assert handoffcheck.verdict(p, {}, task, {"status": "blocked", "summary": "x"}, None) == {}, "only a finished hand-off"


def test_the_best_ranked_covering_tests_run_alone_first_with_plain_asserts(env, monkeypatch):
    """A test runner may reorder the ids of one run, so the best-ranked tests get a run of their own first;
    asserts are not rewritten, which on a large cold test module would take most of the cap."""
    from ttp import boundedchild, handoffcheck
    p, task, _ = _cover_branch(env, "def test_rules_plain():\n    assert 1\n\ndef test_rules_calls():\n    assert decide(1) == 1\n")
    calls = []
    monkeypatch.setattr(handoffcheck, "COVER_HEAD", 1)
    monkeypatch.setattr(handoffcheck, "COVER_MIN_S", 0)
    monkeypatch.setattr(boundedchild, "run", lambda argv, *a, **k: calls.append(argv) or boundedchild.Result(0, "", ""))
    handoffcheck.verdict(p, {}, task, {"status": "done", "summary": "x"}, None)
    runs = [[a.split("::")[-1] for a in argv if "::" in a] for argv in calls if "pytest" in argv]
    assert runs[:2] == [["test_rules_calls"], ["test_rules_plain"]], runs
    assert all("--assert=plain" in argv for argv in calls if "pytest" in argv), calls

def test_the_covering_tests_stop_at_their_cap_run_the_best_first_and_say_what_was_skipped(env, monkeypatch):
    from ttp import handoffcheck
    p, task, _ = _cover_branch(env, "import time\n\ndef test_rules_quick():\n    assert True\n\n"
                                    "def test_rules_slow():\n    time.sleep(60)\n    assert False\n")
    monkeypatch.setattr(handoffcheck, "COVER_MIN_S", 0)
    cfg = {"worker": {"handoff_covering_cap_s": 8}}
    started = time.monotonic()
    got = handoffcheck.verdict(p, cfg, task, {"status": "done", "summary": "x"}, None)
    assert time.monotonic() - started < 40, "the slow test is killed at the cap"
    assert got["failed"] is None and got["notes"] == ["covering tests: 1 of 2 ran in the 8 s cap, 1 skipped"], got
    monkeypatch.setattr(handoffcheck, "COVER_MAX_NODES", 1)   # the tests cut before the run count as skipped too
    got = handoffcheck.verdict(p, {}, task, {"status": "done", "summary": "x"}, None)
    assert got["notes"] == ["covering tests: 1 of 2 ran in the 45 s cap, 1 skipped"], got
    off = {"worker": {"handoff_covering_cap_s": 0}}
    assert handoffcheck.verdict(p, off, task, {"status": "done", "summary": "x"}, None) == {}, "0 turns it off"


def _cover_venv(root, pkg_dir):
    """root/.venv with a python that runs the test interpreter with pkg_dir on its path, and a pytest file."""
    bin_ = root / ".venv" / "bin"
    bin_.mkdir(parents=True)
    (bin_ / "python").write_text(f'#!/bin/sh\nPYTHONPATH={pkg_dir} exec {sys.executable} "$@"\n')
    (bin_ / "python").chmod(0o755)
    (bin_ / "pytest").write_text("")


def _cover_pkg_branch(env):
    """_cover_branch with a test that imports venvonlypkg, and the folder that has it (the daemon's python has not)."""
    pkgs = env["tmp"] / "pkgs"
    pkgs.mkdir()
    (pkgs / "venvonlypkg.py").write_text("VALUE = 1\n")
    return (*_cover_branch(env, "import venvonlypkg\n\ndef test_rules_pkg():\n    assert venvonlypkg.VALUE == 1\n"), pkgs)


def test_the_covering_tests_run_under_the_projects_venv_python_not_the_daemons(env):
    """A head where every covering test errored is not marked as passed, so the fix at the same head runs them again."""
    from ttp import handoffcheck
    p, task, head, pkgs = _cover_pkg_branch(env)
    run_dir, hand = env["tmp"] / "run-cover", {"status": "done", "summary": "x"}
    run_dir.mkdir()
    assert "broken" in handoffcheck.verdict(p, {}, task, hand, run_dir)["notes"][0], "the daemon's python lacks the package"
    assert not (run_dir / handoffcheck.COVER_FILE).exists(), "nothing passed: no pass marker"
    _cover_venv(p.root, pkgs)
    got = handoffcheck.verdict(p, {}, task, hand, run_dir)
    assert got["failed"] is None and got["notes"] == ["covering tests: 1 of 1 ran in the 45 s cap, 0 skipped"], got
    assert (run_dir / handoffcheck.COVER_FILE).read_text().split("\n")[0] == head
    other = env["tmp"] / "other-python"
    other.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    other.chmod(0o755)
    assert handoffcheck.cover_python({"worker": {"handoff_python": str(other)}}, p.root) == (str(other), ""), "the setting wins"
    assert handoffcheck.cover_python({"worker": {"handoff_python": "/no/such/python"}}, p.root)[0].endswith(".venv/bin/python")


def test_a_collection_or_setup_error_is_a_broken_check_and_an_assertion_failure_still_counts(env):
    from ttp import handoffcheck
    p, task, _ = _cover_branch(env, (
        "import pytest\n\n@pytest.fixture\ndef needs():\n    import nosuchpackage_x\n\n"
        "def test_rules_setup(needs):\n    assert True\n\ndef test_rules_real():\n    assert False\n"))
    got = handoffcheck.verdict(p, {}, task, {"status": "done", "summary": "x"}, None)
    assert got["failed"] and "1 of the tests" in (out := got["failed"]["output"]) and "test_rules_real" in out, got
    assert "test_rules_setup" not in out and "1 collection or setup errors" in out, got
    (env["tmp"] / "t").mkdir()
    (env["tmp"] / "t" / "test_c.py").write_text("import nosuchpackage_x\n\ndef test_c():\n    assert True\n")
    assert handoffcheck._pytest(env["tmp"], ["t/test_c.py::test_c"], 30) == ([], 0, 1, 0)
    bare = env["tmp"] / "no-pytest-python"
    bare.write_text(f'#!/bin/sh\nexec {sys.executable} -I -S "$@"\n')   # no site-packages: no pytest
    bare.chmod(0o755)
    assert handoffcheck._pytest(env["tmp"], ["t/test_c.py::test_c"], 30, str(bare)) == ([], 0, 1, 0), "no pytest is a broken check"


def test_the_hand_off_covering_settings_are_known_config_keys():
    from ttp import project
    assert project.unknown_key_hint("worker.handoff_python") is None
    assert project.unknown_key_hint("worker.handoff_covering_cap_s") is None
    assert project.unknown_key_hint("worker.handoff_tt_gate") is None


_BROKEN_RULES = "def test_rules_decide():\n    assert False, 'broken by the change'\n"


def _tt_branch(env, provider, model):
    from ttp import route
    p, task, head = _cover_branch(env, _BROKEN_RULES)
    p.db.x("INSERT INTO runs(task, role, provider, model, status) VALUES(?, 'worker', ?, ?, 'done')",
           (task["id"], route.TO if provider == "tt" else provider, model))
    return p, task


def test_a_tt_served_runs_covering_failure_goes_back_once_then_is_left_for_the_reviewer(env):
    from ttp import handoffcheck
    p, task = _tt_branch(env, "tt", "glm-5.3")
    done = {"status": "done", "summary": "x"}
    first = handoffcheck.verdict(p, {}, task, done, None)
    assert "tests/test_rules.py::test_rules_decide" in first["failed"]["output"], first
    p.db.update_task(task["id"], result=json.dumps({handoffcheck.KEY: 1}))
    again = handoffcheck.verdict(p, {}, p.db.task(task["id"]), done, None)
    assert again["failed"] is None and any(n.startswith("covering test failures left for the reviewer: ") and
                                           "test_rules_decide" in n for n in again["notes"]), again


def test_a_tt_runs_covering_failure_left_for_the_reviewer_is_quoted_in_its_review(env, monkeypatch):
    from ttp import handoffcheck, worktree
    from ttp.daemon import Daemon
    p, task = _tt_branch(env, "tt", "tt-coder")   # TT-served, not GLM: the covering line is its only finding
    p.db.update_task(task["id"], result=json.dumps({handoffcheck.KEY: 1}))
    run_dir = env["tmp"] / "run-tt-cover-left"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "x", handoffcheck.COVER_KEY: "forged"}))
    t = _hc_finish(p, task["id"], run_dir)
    left = json.loads(t["result"]).get(handoffcheck.COVER_KEY, "")
    assert left.startswith(handoffcheck.COVER_LEFT) and "test_rules_decide" in left, t["result"]
    p.db.update_task(task["id"], status="done")   # its other findings (here the new-test line) aside
    monkeypatch.setattr(worktree, "diff_lines", lambda p, refs: {"src/rules.py": 2})   # this repo has no base ref to diff on
    rid, _ = Daemon(p.base)._auto_review(p.db.task(task["id"]), "x")
    spec = p.db.task(rid)["spec"]
    assert "covering test failures left for the reviewer: " in spec and "test_rules_decide" in spec, spec


def test_a_claude_runs_covering_failure_keeps_going_back(env):
    from ttp import handoffcheck
    p, task = _tt_branch(env, "claude", "opus")
    p.db.update_task(task["id"], result=json.dumps({handoffcheck.KEY: 1}))
    got = handoffcheck.verdict(p, {}, p.db.task(task["id"]), {"status": "done", "summary": "x"}, None)
    assert "test_rules_decide" in got["failed"]["output"], "a Claude run is sent back as before"


def test_a_tt_run_gets_the_larger_covering_cap(env, monkeypatch):
    from ttp import handoffcheck
    seen = []
    real = handoffcheck.scan_budget
    monkeypatch.setattr(handoffcheck, "scan_budget", lambda cap, deadline: seen.append(cap) or real(cap, deadline))
    p, task = _tt_branch(env, "tt", "glm-5.3")
    handoffcheck.verdict(p, {}, task, {"status": "done", "summary": "x"}, None)
    assert handoffcheck.TT_COVER_CAP_S in seen, seen


def test_the_tt_gate_switch_turns_the_tt_rules_off(env):
    from ttp import handoffcheck
    p, task = _tt_branch(env, "tt", "glm-5.3")
    p.db.update_task(task["id"], result=json.dumps({handoffcheck.KEY: 1}))
    got = handoffcheck.verdict(p, {"worker": {"handoff_tt_gate": False}}, p.db.task(task["id"]),
                               {"status": "done", "summary": "x"}, None)
    assert "test_rules_decide" in got["failed"]["output"], got


def test_a_bare_handoff_python_name_is_looked_up_on_path_and_the_covering_tests_run_under_it(env, monkeypatch):
    from ttp import handoffcheck
    p, task, _, pkgs = _cover_pkg_branch(env)
    _cover_venv(env["tmp"] / "on-path", pkgs)   # the python3 PATH finds has the package; the daemon's has not
    found, which = env["tmp"] / "on-path" / ".venv" / "bin" / "python", shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(found) if name == "python3" else which(name, *a, **k))
    got = handoffcheck.verdict(p, {"worker": {"handoff_python": "python3"}}, task, {"status": "done", "summary": "x"}, None)
    assert got["failed"] is None and got["notes"] == ["covering tests: 1 of 1 ran in the 45 s cap, 0 skipped"], got


def test_a_handoff_python_naming_no_executable_is_noted_as_ignored_and_the_tests_fall_back(env):
    from ttp import handoffcheck
    p, task, _ = _cover_branch(env, "def test_rules_plain():\n    assert True\n")
    _cover_venv(p.root, env["tmp"])   # the fallback: the repository's venv
    plain = env["tmp"] / "not-executable"
    plain.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    got = handoffcheck.verdict(p, {"worker": {"handoff_python": str(plain)}}, task, {"status": "done", "summary": "x"}, None)
    note = got["notes"][0]
    assert got["failed"] is None and note.startswith("covering tests: 1 of 1 ran in the 45 s cap, 0 skipped; "), got
    assert f"; worker.handoff_python {str(plain)!r} ignored (no executable file there): ran under " in note, got
    assert note.endswith(".venv/bin/python"), got
    _, why = handoffcheck.cover_python({"worker": {"handoff_python": "no-such-python-x"}}, p.root)
    assert why.startswith("worker.handoff_python 'no-such-python-x' ignored (not found on PATH): ran under "), why


def test_a_head_with_a_passing_covering_test_beside_a_broken_one_still_writes_its_pass_marker(env):
    from ttp import handoffcheck
    p, task, head = _cover_branch(env, (
        "import pytest\n\n@pytest.fixture\ndef needs():\n    import nosuchpackage_x\n\n"
        "def test_rules_setup(needs):\n    assert True\n\ndef test_rules_real():\n    assert True\n"))
    run_dir = env["tmp"] / "run-cover"
    run_dir.mkdir()
    got = handoffcheck.verdict(p, {}, task, {"status": "done", "summary": "x"}, run_dir)
    assert got["failed"] is None and "; 1 collection or setup errors" in got["notes"][0], got
    assert (run_dir / handoffcheck.COVER_FILE).read_text().split("\n")[0] == head


_FF_RULES = "def decide(x):\n    return x\n"
_FF_IMPORT = "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1] / 'src'))\nfrom rules import decide\n\n"


def _ff_repo(tmp_path, monkeypatch, new_test):
    """A repo whose head changes src/rules.py (decide returns x + 1) and adds `new_test` to tests/test_rules.py;
    scratch worktrees go under tmp_path/scratch, which the check must leave empty: (git, base, scratch)."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    repo = tmp_path / "repo"
    repo.mkdir()
    git, base = _cover_repo(repo, {"src/rules.py": _FF_RULES, "tests/test_rules.py": _FF_IMPORT},
                            {"src/rules.py": "def decide(x):\n    return x + 1\n", "tests/test_rules.py": _FF_IMPORT + new_test})
    return repo, git, base, scratch


def test_failfirst_passes_a_new_test_that_fails_with_the_fix_reverted(tmp_path, monkeypatch):
    from ttp import handoffcheck
    repo, git, base, scratch = _ff_repo(tmp_path, monkeypatch, "def test_rules_add_one():\n    assert decide(1) == 2\n")
    diff = git("diff", "-U0", base, "HEAD")
    assert handoffcheck._test_ids(repo, base, "HEAD", diff) == ["tests/test_rules.py::test_rules_add_one"]
    assert handoffcheck.failfirst_gap({}, repo, "HEAD", base, diff) == (None, "")
    long = "test_rules_" + "a_name_longer_than_the_function_context_git_puts_in_a_hunk_header_" * 2
    body = (repo / "tests/test_rules.py").read_text().replace("def test_rules_add_one", f"def {long}")
    (repo / "tests/test_rules.py").write_text(body)
    git("commit", "-qam", "rename")
    (repo / "tests/test_rules.py").write_text(body.replace("== 2", "== 1 + 1") + "\ndef test_rules_two():\n    assert decide(2) == 3\n")
    git("commit", "-qam", "change")
    ids = handoffcheck._test_ids(repo, "HEAD~1", "HEAD", git("diff", "-U0", "HEAD~1", "HEAD"))
    assert ids == [f"tests/test_rules.py::{long}", "tests/test_rules.py::test_rules_two"], ids
    assert not list(scratch.iterdir()) and len(git("worktree", "list").splitlines()) == 1, "the scratch worktree is removed"


def test_failfirst_sends_back_new_tests_that_pass_with_the_fix_reverted(tmp_path, monkeypatch):
    from ttp import handoffcheck
    repo, git, base, scratch = _ff_repo(tmp_path, monkeypatch, "def test_rules_any():\n    assert decide(1) >= 1\n")
    line, note = handoffcheck.failfirst_gap({}, repo, "HEAD", base, git("diff", "-U0", base, "HEAD"))
    assert line.startswith(handoffcheck.FAILFIRST_TEXT) and "tests/test_rules.py::test_rules_any" in line, line
    assert "PASSED" in line and note == "", line
    assert not list(scratch.iterdir()) and len(git("worktree", "list").splitlines()) == 1
    off = {"worker": {"handoff_failfirst_cap_s": 0}}
    assert handoffcheck.failfirst_gap(off, repo, "HEAD", base, git("diff", "-U0", base, "HEAD")) == (None, ""), "0 turns it off"


def test_failfirst_records_and_skips_a_run_cut_short_by_its_cap(tmp_path, monkeypatch):
    from ttp import handoffcheck
    repo, git, base, scratch = _ff_repo(tmp_path, monkeypatch, "def test_rules_slow():\n    import time\n    time.sleep(60)\n")
    monkeypatch.setattr(handoffcheck, "COVER_MIN_S", 0)
    started = time.monotonic()
    line, note = handoffcheck.failfirst_gap({"worker": {"handoff_failfirst_cap_s": 4}}, repo, "HEAD", base,
                                            git("diff", "-U0", base, "HEAD"))
    assert time.monotonic() - started < 40, "the slow test is killed at the cap"
    assert line is None and note.startswith("fail-first: the 1 new or changed tests did not finish") and "skipped" in note, note
    assert not list(scratch.iterdir()) and len(git("worktree", "list").splitlines()) == 1


def test_asserts_gap_passes_kept_moved_and_retired_asserts_of_existing_tests(tmp_path):
    from ttp import handoffcheck
    old = "def test_a():\n    assert decide(1) == 1\n\ndef test_b():\n    assert decide(2) == 2\n"
    git, base = _cover_repo(tmp_path, {"tests/test_rules.py": old},
                            {"tests/test_rules.py": "def test_b():\n    assert decide(2) == 2\n\ndef test_a():\n    assert decide(1) == 1\n"
                                                    "\n\ndef test_c():\n    assert decide(3) == 3\n",
                             "tests/test_fresh.py": "def test_f():\n    assert 1\n"})
    assert handoffcheck.asserts_gap(git("diff", "-U0", base, "HEAD"), "spec", {}) is None, "moved and new asserts owe nothing"
    git("rm", "-q", "tests/test_fresh.py")
    (tmp_path / "tests" / "test_rules.py").write_text("def test_b():\n    assert decide(2) == 3\n")
    git("commit", "-qam", "change")
    diff = git("diff", "-U0", base, "HEAD")
    spec = "Change decide so that the rule for two now returns three."
    told = {"self_check": "retired: `assert decide(2) == 2` because the spec says \"the rule for two now returns three\"\n"
                          "retired: `assert decide(1) == 1` per \"the rule for two now returns three\""}
    assert handoffcheck.asserts_gap(diff, spec, told) is None


def test_asserts_gap_sends_back_a_changed_assert_with_no_retired_line_citing_the_spec(tmp_path):
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {"tests/test_rules.py": "def test_a():\n    assert decide(1) == 1\n"},
                            {"tests/test_rules.py": "def test_a():\n    assert decide(1) in (1, 2)\n"})
    diff = git("diff", "-U0", base, "HEAD")
    for told in ({}, {"self_check": "retired: `assert decide(1) == 1` as \"it was too strict anyway\""}):
        line = handoffcheck.asserts_gap(diff, "Make decide add one.", told)
        assert line and "tests/test_rules.py: `assert decide(1) == 1`" in line and "`retired:`" in line, line


def test_a_glm_hand_off_gets_the_failfirst_and_assert_lines_in_the_self_checks_one_send_back(env, tmp_path):
    """Both checks ride on the self-check's one ask: a hand-off whose self_check lines are all there still goes
    back once for them, the next passes; a Claude run's hand-off runs neither."""
    from ttp import handoffcheck, route
    p, git, commit = _scope_repo(env)
    commit("src/ffrules.py", _FF_RULES)
    commit("tests/test_ffold.py", "def test_old():\n    assert 1 == 1\n")
    git("checkout", "-q", "-b", "ttp/ff1")
    commit("src/ffrules.py", "def decide(x):\n    return x + 1\n")
    commit("tests/test_ffold.py", "def test_old():\n    assert 2 == 2\n\ndef test_ffnew():\n    assert True\n")
    git("checkout", "-q", "-")
    glm = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/ff1")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    done = {"status": "done", "self_check": "holds: none\ndefined: none\ntests: tests/test_ffold.py 2 passed, at base 1 failed"}
    got = handoffcheck.verdict(p, {}, glm, done, run_dir)["failed"]
    assert got[handoffcheck.SELF_FAILED] and "lacks the line" not in got["output"], got
    assert handoffcheck.FAILFIRST_TEXT in got["output"] and "tests/test_ffold.py: `assert 1 == 1`" in got["output"], got
    assert handoffcheck.verdict(p, {}, glm, done, run_dir) == {}, "asked once"
    claude = _gw9846_task(p, "claude", "opus", "ttp/ff1")
    assert handoffcheck.verdict(p, {}, claude, done, tmp_path) == {}


def test_defined_gap_sends_back_a_cited_line_that_lacks_its_name_and_passes_a_true_one(tmp_path):
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {"runtime/ttp/branchcap.py": "import os\nARCHIVE = \"refs/ttp-archive/\"\n"},
                            {"runtime/ttp/use.py": "from .branchcap import ARCHIVE\n"})
    good = {"self_check": "defined: `ARCHIVE` at runtime/ttp/branchcap.py:2, `refs/ttp-archive/` branchcap.py:2"}
    assert handoffcheck.defined_gap(tmp_path, "HEAD", good) is None
    bad = {"self_check": {"defined": "`refs/tags/archive/t<N>-*` branchcap.py:1; `ARCHIVE` branchcap.py:9; "
                                     "`judge` ttp/nowhere.py:3"}}
    line = handoffcheck.defined_gap(tmp_path, "HEAD", bad)
    assert "branchcap.py:1: the line does not hold `refs/tags/archive/t<N>-*`" in line, line
    assert "branchcap.py:9: the file has 2 lines" in line and "ttp/nowhere.py:3: no such file" in line, line
    assert handoffcheck.defined_gap(tmp_path, "HEAD", {"self_check": "defined: none"}) is None
    quoted = {"self_check": "defined: `refs/tags/archive/` `branchcap.py:1`"}   # a backticked cite still names it
    assert "branchcap.py:1: the line does not hold `refs/tags/archive/`" in handoffcheck.defined_gap(tmp_path, "HEAD", quoted)
    git("checkout", "-q", "-b", "two")
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "use.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "two")
    assert "use.py:1: 2 files at your head" in handoffcheck.defined_gap(tmp_path, "HEAD", {"self_check": "defined: `x` use.py:1"})


_ARCHIVE_BASE = {"runtime/ttp/branchcap.py": "ARCHIVE = \"refs/ttp-archive/\"\n\ndef keep(git, n):\n"
                                             "    git(\"update-ref\", f\"{ARCHIVE}t{n}\", \"HEAD\")\n",
                 "runtime/ttp/cli.py": "def main(ap):\n    ap.add_argument(\"--own\")\n    cfg.get(\"delivery\")\n"
                                       "    print(\"ttp push --own\", \"delivery.push_branch\")\n"}


def test_literals_gap_names_an_invented_ref_namespace_the_code_never_creates(tmp_path):
    """The archive tips live under the namespace the base writes; a diff reading another one invented it."""
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, _ARCHIVE_BASE, {"runtime/ttp/prune.py":
                            "def tips(git, n):\n    return git(\"for-each-ref\", f\"refs/tags/archive/t{n}-*\")\n"})
    line = handoffcheck.literals_gap(tmp_path, base, git("diff", "-U0", base, "HEAD"))
    assert "runtime/ttp/prune.py: the ref namespace `refs/tags/archive/`" in line, line


def test_literals_gap_passes_names_the_base_holds_or_the_diff_defines_and_flags_invented_keys_and_flags(tmp_path):
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, _ARCHIVE_BASE, {"runtime/ttp/new.py": (
        "MINE = \"refs/ttp-mine/\"\n"
        "def go(git, n, ap):\n"
        "    git(\"update-ref\", f\"refs/ttp-archive/t{n}\", f\"refs/heads/x{n}\")\n"
        "    ap.add_argument(\"--fresh\")\n"
        "    cfg = {\"delivery\": {\"push_lane\": 1}}\n"
        "    run(\"ttp push --own --fresh\", \"delivery.push_branch\", \"delivery.push_lane\", \"result.json\")\n"
        "    run(\"ttp push --invented\", \"review.made_up_key\", \"some.dotted.text\")\n"),
        "tests/test_new.py": "X = \"refs/tests/only/\"\n"})
    line = handoffcheck.literals_gap(tmp_path, base, git("diff", "-U0", base, "HEAD"))
    assert "the `ttp` flag `--invented`" in line and "the config key `review.made_up_key`" in line, line
    for known in ("refs/ttp-", "refs/heads/", "--own", "--fresh", "push_branch", "push_lane", "result.json",
                  "some.dotted", "refs/tests/"):
        assert known not in line, (known, line)


def test_callers_gap_lists_untouched_call_sites_until_a_callers_line_names_them(tmp_path):
    from ttp import handoffcheck
    git, base = _cover_repo(tmp_path, {
        "runtime/ttp/share.py": "def judge(x):\n    return x\n\ndef other(x):\n    return x\n",
        "runtime/ttp/daemon.py": "from .share import judge\n\ndef tick(x):\n    return judge(x)\n",
        "hooks/pre.py": "from ttp import share\nok = share.judge(1)\n",
        "runtime/ttp/plan.py": "def judge(y):\n    return y\n\nz = judge(2)\nw = other(3)\n",
        "runtime/ttp/edit.py": "def edit(x):\n    return x\n",
        "runtime/ttp/use.py": "from .edit import edit\nedit(1)\n",
        "tests/test_share.py": "from ttp.share import judge\nassert judge(1)\n"}, {
        "runtime/ttp/share.py": "def judge(x):\n    return (x, 'why')\n\ndef other(x):\n    return x\n\ndef added(x):\n"
                                "    return judge(x)\n",
        "runtime/ttp/edit.py": "def edit(x):\n    \"\"\"Return x.\"\"\"\n    return x\n"})
    diff = git("diff", "-U0", base, "HEAD")
    line = handoffcheck.callers_gap(tmp_path, base, "HEAD", diff, {})
    assert "Your diff changes `judge`;" in line and "runtime/ttp/daemon.py:4: return judge(x)" in line, line
    assert "hooks/pre.py:2: ok = share.judge(1)" in line and "test_share" not in line and "share.py:8" not in line, line
    assert "plan.py" not in line and "use.py" not in line, "another module's same name, a docstring-only change"
    told = {"self_check": "callers: daemon.py:4 unpacks the pair; pre.py:2 only tests truth"}
    assert handoffcheck.callers_gap(tmp_path, base, "HEAD", diff, told) is None
    for form in ({"self_check": {"callers": "daemon.py:4, pre.py:2"}}, {"callers": ["daemon.py:4", "pre.py:2"]}):
        assert handoffcheck.callers_gap(tmp_path, base, "HEAD", diff, form) is None, form


def test_the_defined_literals_and_callers_git_reads_stop_at_the_checks_deadline_not_at_a_minute(tmp_path, monkeypatch):
    """A slow git read in these checks waits at most the hand-off check's time left, and none starts past it."""
    import subprocess
    from ttp import gitmemo, handoffcheck
    git, base = _cover_repo(tmp_path, {"runtime/ttp/share.py": "def judge(x):\n    return x\n"},
                            {"runtime/ttp/share.py": "def judge(x):\n    return (x, \"refs/made-up/x\")\n"})
    diff = git("diff", "-U0", base, "HEAD")
    waits = []

    def slow(cmd, **kw):   # a hung git: it waits out its whole timeout
        waits.append(kw["timeout"])
        time.sleep(kw["timeout"])
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    real = gitmemo.run
    monkeypatch.setattr(gitmemo, "run", slow)
    handoff = {"self_check": "defined: `judge` runtime/ttp/share.py:1"}
    checks = (lambda d: handoffcheck.defined_gap(tmp_path, "HEAD", handoff, d),
              lambda d: handoffcheck.literals_gap(tmp_path, base, diff, d),
              lambda d: handoffcheck.callers_gap(tmp_path, base, "HEAD", diff, {}, d))
    for check in checks:
        for left, calls in ((0.5, True), (-1, False)):
            waits.clear()
            t0 = time.monotonic()
            assert check(t0 + left) is None, "git cut short tells nothing"
            assert time.monotonic() - t0 < 2 and bool(waits) == calls and all(0 < w <= 0.5 for w in waits), (left, waits)
    first = iter((real,))   # its file list in time, then the file's read cut short: no "the file has 0 lines"
    monkeypatch.setattr(gitmemo, "run", lambda cmd, **kw: next(first, slow)(cmd, **kw))
    assert handoffcheck.defined_gap(tmp_path, "HEAD", handoff, time.monotonic() + 0.5) is None


def test_a_glm_hand_off_gets_the_defined_literals_and_callers_lines_in_the_one_send_back(env, tmp_path):
    from ttp import handoffcheck, route
    p, git, commit = _scope_repo(env)
    for path, text in _ARCHIVE_BASE.items():
        commit(path, text)
    commit("runtime/ttp/daemon.py", "from .branchcap import keep\n\ndef tick(git):\n    keep(git, 1)\n")
    git("checkout", "-q", "-b", "ttp/nr1")
    commit("runtime/ttp/branchcap.py", "ARCHIVE = \"refs/ttp-archive/\"\n\ndef keep(git, n):\n"
                                       "    git(\"update-ref\", f\"refs/tags/archive/t{n}-1\", \"HEAD\")\n")
    git("checkout", "-q", "-")
    glm = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/nr1")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    done = {"status": "done", "self_check": "holds: none\ndefined: `refs/tags/archive/` branchcap.py:1\ntests: 3 passed"}
    out = handoffcheck.verdict(p, {}, glm, done, run_dir)["failed"]["output"]
    assert "`defined:` line cites" in out and "the ref namespace `refs/tags/archive/`" in out, out
    assert "runtime/ttp/daemon.py:4: keep(git, 1)" in out and out.count("Asked once") == 1, out
    assert handoffcheck.verdict(p, {}, glm, done, run_dir) == {}, "asked once"


def test_criteria_gap_names_the_acceptance_items_the_criteria_line_leaves_out(tmp_path):
    from ttp import glmassist, handoffcheck
    assert handoffcheck.criteria_gap(None, {"self_check": "criteria: A1"}) is None
    assert handoffcheck.criteria_gap(tmp_path, {"self_check": "holds: none"}) is None, "no plan on record"
    (tmp_path / glmassist.LOG).write_text(json.dumps({"kind": "plan", "ok": True,
                                                      "answer": "Acceptance:\nA1. a\nA2. b\nA3. c [not checkable]\n"}))
    out = handoffcheck.criteria_gap(tmp_path, {"self_check": "criteria: A1 -> f.py hunk 1, test_a; A11 none"})
    assert "maps 1 of the 3" in out and "misses A2, A3" in out, out
    assert handoffcheck.criteria_gap(tmp_path, {"self_check": "criteria: A1-A3 in f.py, test_a"}) is None
    full = {"self_check": {"criteria": "A1 f.py test_a; A2 g.py test_b; A3 not checkable: wording"}}
    assert handoffcheck.criteria_gap(tmp_path, full) is None


def test_a_plan_first_glm_hand_off_gets_the_criteria_line_in_the_one_send_back(env, tmp_path):
    from ttp import glmassist, handoffcheck, route
    p, git, commit = _scope_repo(env)
    git("checkout", "-q", "-b", "ttp/cr1")
    commit("runtime/ttp/tool.py", "VALUE = 1\n")
    git("checkout", "-q", "-")
    glm = _gw9846_task(p, route.TO, "example-org/glm-x", "ttp/cr1")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / glmassist.LOG).write_text(json.dumps({"kind": "plan", "ok": True, "answer": "A1. a\nA2. b\n"}) + "\n")
    done = {"status": "done", "self_check": "holds: none\ncriteria: A1 tool.py:1\ntests: 1 passed"}
    out = handoffcheck.verdict(p, {}, glm, done, run_dir)["failed"]["output"]
    assert "misses A2" in out and out.count("Asked once") == 1, out
    assert handoffcheck.verdict(p, {}, glm, done, run_dir) == {}, "asked once"


def _pr_repo(env, spec="fix decide in src/lib.py"):
    """A repo whose branch changes the body of `decide` (src/lib.py), called by `run` in src/app.py, with a
    unit test that calls `decide` only, and its code task."""
    p, git, commit = _scope_repo(env)
    commit("src/lib.py", "def decide(x):\n    return x\n")
    commit("src/app.py", "from lib import decide\n\ndef run():\n    return decide(1)\n")
    main = git("rev-parse", "--abbrev-ref", "HEAD")
    fork = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/pr1")
    commit("src/lib.py", "def decide(x):\n    return x + 1\n")
    commit("tests/test_lib.py", "def test_decide():\n    assert decide(1) == 2\n")
    git("checkout", "-q", main)
    task = _scope_task(p, "ttp/pr1", fork)
    p.db.update_task(task["id"], spec=spec)
    return p, git, commit, p.db.task(task["id"])


_PR_ON = {"worker": {"handoff_prereview": True}}
_PR_RAN = "pytest tests/test_lib.py at base 1111111: 1 failed"


def test_prereview_asks_once_for_callers_entry_test_and_scope_then_accepts(env, tmp_path):
    """A hand-off whose diff changes a function with callers owes the callers line and a test through the
    caller's entry point; the one ask names them, the next hand-off is accepted (never a bounce)."""
    from ttp import handoffcheck
    p, git, commit, task = _pr_repo(env)
    git("checkout", "-q", "ttp/pr1")
    commit("other/stray.py", "x = 1\n")
    git("checkout", "-q", "-")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    done = {"status": "done", "self_check": _PR_RAN}
    got = handoffcheck.verdict(p, _PR_ON, task, done, run_dir)["failed"]
    assert got[handoffcheck.SELF_FAILED], got
    out = got["output"]
    assert "`callers:`" in out and "src/app.py:4" in out, out
    assert "No added test named in your hand-off calls a caller" in out and "run" in out, out
    assert "other/stray.py" in out and "src/lib.py" not in out.split("never name")[-1], out
    assert handoffcheck.verdict(p, _PR_ON, task, done, run_dir) == {}, "asked once"


def test_prereview_passes_a_hand_off_that_lists_callers_names_the_entry_test_and_scopes_its_files(env, tmp_path):
    from ttp import handoffcheck
    p, git, commit, task = _pr_repo(env)
    git("checkout", "-q", "ttp/pr1")
    commit("tests/test_app.py", "def test_run_through_the_entry():\n    assert run() == 2\n")
    git("checkout", "-q", "-")
    done = {"status": "done", "self_check": f"{_PR_RAN}\ncallers: app.py:4 run takes the new value\n"
            "tests: test_run_through_the_entry"}
    assert handoffcheck.verdict(p, _PR_ON, task, done, tmp_path) == {}


def test_prereview_runs_only_for_tt_arm_runs_unless_the_setting_says_otherwise(env, tmp_path):
    """Unset it covers TT-model runs only; true covers every code run; false covers none."""
    from ttp import handoffcheck, route
    p, git, commit, task = _pr_repo(env)
    claude = _gw9846_task(p, "claude", "opus", "ttp/pr1")
    p.db.update_task(claude["id"], spec="fix decide in src/lib.py")
    done = {"status": "done", "self_check": _PR_RAN}
    assert handoffcheck.verdict(p, {}, p.db.task(claude["id"]), done, tmp_path) == {}
    assert handoffcheck.verdict(p, {"worker": {"handoff_prereview": False}}, task, done, tmp_path) == {}
    run_dir = tmp_path / "on"
    run_dir.mkdir()
    assert "`callers:`" in handoffcheck.verdict(p, _PR_ON, p.db.task(claude["id"]), done, run_dir)["failed"]["output"]


def _pr_change(env, old, new, app, test=""):
    """A repo whose branch changes src/lib.py from `old` to `new` (and adds tests/test_lib.py holding `test`),
    src/app.py holding `app`, and its code task."""
    p, git, commit = _scope_repo(env)
    commit("src/lib.py", old)
    commit("src/app.py", app)
    main, fork = git("rev-parse", "--abbrev-ref", "HEAD"), git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "ttp/pr2")
    commit("src/lib.py", new)
    if test:
        commit("tests/test_lib.py", test)
    git("checkout", "-q", main)
    task = _scope_task(p, "ttp/pr2", fork)
    p.db.update_task(task["id"], spec="fix src/lib.py")
    return p, p.db.task(task["id"]), fork


def test_prereview_asks_for_the_callers_of_a_changed_signature(env, tmp_path):
    """A change to only the def line of a function the base already defines still asks for its callers."""
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x, y=0):\n    return x\n",
                         "from lib import decide\n\ndef run():\n    return decide(1)\n")
    out = handoffcheck.verdict(p, _PR_ON, task, {"status": "done", "self_check": _PR_RAN}, tmp_path)["failed"]["output"]
    assert "`decide`" in out and "src/app.py:4" in out, out


def test_prereview_asks_for_no_callers_of_a_nested_closure(env, tmp_path):
    """A change inside a closure counts against its top-level function, never the closure's name."""
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def outer():\n    def extra():\n        return 1\n    return extra()\n",
                         "def outer():\n    def extra():\n        return 2\n    return extra()\n",
                         "def run(extra):\n    return extra()\n")
    got = handoffcheck.verdict(p, _PR_ON, task, {"status": "done", "self_check": _PR_RAN}, tmp_path)
    assert "extra" not in got.get("failed", {}).get("output", ""), got


def test_callers_gap_asks_for_callers_when_a_hunk_only_deletes_body_lines(env):
    import subprocess
    from ttp import handoffcheck
    old = "LIMIT = 1\n\ndef decide(x):\n    if x < 0:\n        raise ValueError(x)\n    return x\n"
    p, task, fork = _pr_change(env, old, "LIMIT = 1\n\ndef decide(x):\n    return x\n", "from lib import decide\n\ndef run():\n    return decide(1)\n")
    diff = subprocess.run(["git", "-C", str(p.root), "diff", "-U0", fork, task["branch"]], capture_output=True, text=True).stdout
    assert "`decide`" in (handoffcheck.callers_gap(p.root, fork, task["branch"], diff, {}) or "")


def test_callers_gap_does_not_mark_a_neighbour_of_a_replaced_line_in_a_context_free_diff(env):
    import subprocess
    from ttp import handoffcheck
    old = "class A:\n    def first(self): return 1\n    def second(self): return 2\n"
    p, task, fork = _pr_change(env, old, old.replace("return 2", "return 3"), "def run(a):\n    return a.first()\n")
    diff = subprocess.run(["git", "-C", str(p.root), "diff", "-U0", fork, task["branch"]], capture_output=True, text=True).stdout
    got = handoffcheck.callers_gap(p.root, fork, task["branch"], diff, {})
    assert got is None or "`first`" not in got, got


def test_prereview_follows_the_latest_worker_run_not_an_earlier_finished_one(env, tmp_path):
    from ttp import handoffcheck, route
    p, git, commit, task = _pr_repo(env)
    done = {"status": "done", "self_check": _PR_RAN}
    p.db.x("INSERT INTO runs(task, role, provider, model, status) VALUES(?, 'worker', ?, 'kimi-k3', 'ok')", (task["id"], route.TO))
    p.db.x("INSERT INTO runs(task, role, provider, model, status) VALUES(?, 'worker', 'claude', 'opus', 'running')", (task["id"],))
    assert handoffcheck.verdict(p, {}, task, done, tmp_path) == {}


def test_the_prereview_setting_is_a_known_config_key():
    from ttp import project
    assert project.unknown_key_hint("worker.handoff_prereview") is None


def test_callers_gap_counts_only_changed_lines_of_a_diff_with_context(env):
    """A function next to a changed one (inside the diff's context lines only) is not changed."""
    import subprocess
    from ttp import handoffcheck
    old = "def first(x):\n    return x\n\ndef second(x):\n    return x\n"
    p, task, fork = _pr_change(env, old, old.replace(
        "def second(x):\n    return x", "def second(x):\n    return x + 1"), "from lib import first\n\ndef run():\n    return first(1)\n")
    diff = subprocess.run(["git", "-C", str(p.root), "diff", "-U3", fork, task["branch"]], capture_output=True, text=True).stdout
    got = handoffcheck.callers_gap(p.root, fork, task["branch"], diff, {})
    assert got is None or "`first`" not in got, got


def test_prereview_git_timeout_leaves_the_other_hand_off_checks_running(env, tmp_path, monkeypatch):
    """A git call of the pre-review lines that times out drops only those lines: the run's other checks stand."""
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                         "from lib import decide\n\ndef run():\n    return decide(1)\n",
                         "def test_decide():\n    assert decide(1) == 2\n")
    real = subprocess.run
    def run(cmd, *a, **k):
        if "grep" in cmd or "show" in cmd:
            raise subprocess.TimeoutExpired(cmd, 1)
        return real(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", run)
    got = handoffcheck.verdict(p, _PR_ON, task, {"status": "done", "self_check": "tests: 1 passed"}, tmp_path)
    out = got["failed"]["output"]
    assert "New tests (test_decide)" in out and "src/app.py" not in out, out
    assert any("pre-review lines skipped" in n for n in got["notes"]), got["notes"]


def test_prereview_deadline_passing_between_git_reads_skips_with_a_note(env, tmp_path, monkeypatch):
    """Each git read of the pre-review lines is cut to builtin_check's deadline: one that passes after the first
    read skips the lines with a note."""
    import time
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                         "from lib import decide\n\ndef run():\n    return decide(1)\n")
    deadline, real, clock = time.monotonic() + 600, subprocess.run, time.monotonic
    late = []
    def run(cmd, *a, **k):
        late.extend(["show"] if "show" in cmd else [])
        return real(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "monotonic", lambda: deadline + 1 if late else clock())
    got = handoffcheck.run(p, _PR_ON, task, {"status": "done", "self_check": _PR_RAN}, tmp_path, deadline=deadline)
    assert "src/app.py" not in (got.get("failed") or {}).get("output", ""), got
    assert any("pre-review lines skipped: out of time" in n for n in got.get("notes", [])), got


def test_prereview_entry_test_must_call_a_caller_in_its_own_body(env, tmp_path):
    """A named test that does not call the caller still owes the entry test, though another added test or a
    longer name in the same file calls it."""
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                         "from lib import decide\n\ndef run():\n    return decide(1)\n",
                         "def test_decide():\n    assert decide(1) == 2\n    assert prerun() == 1\n\n\n"
                         "def test_other():\n    assert run() == 2\n")
    done = {"status": "done", "self_check": f"{_PR_RAN}\ncallers: app.py:4 run\ntests: test_decide"}
    out = handoffcheck.verdict(p, _PR_ON, task, done, tmp_path)["failed"]["output"]
    assert "No added test named in your hand-off calls a caller" in out, out


def _pr_entry_ask(env, tmp_path, test, named):
    """The entry-test line asked of a hand-off naming `named` whose branch adds `test`; the caller is the method
    Worker.tick (src/app.py:5)."""
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                               "from lib import decide\n\nclass Worker:\n    def tick(self):\n        return decide(1)\n",
                               test)
    done = {"status": "done", "self_check": f"{_PR_RAN}\ncallers: app.py:5 tick\ntests: {named}"}
    out = handoffcheck.verdict(p, _PR_ON, task, done, tmp_path)["failed"]["output"]
    assert "No added test named in your hand-off calls a caller of the changed code (tick)" in out, out


def test_prereview_entry_test_calls_the_method_not_only_its_class(env, tmp_path):
    _pr_entry_ask(env, tmp_path, "def test_tick():\n    assert Worker() is not None\n", "test_tick")


def test_prereview_entry_test_counts_as_named_only_by_its_whole_name(env, tmp_path):
    _pr_entry_ask(env, tmp_path, "def test_tick():\n    assert Worker().tick() == 2\n", "test_tick_slow")


def test_prereview_unset_asks_a_tt_run_once_and_never_a_claude_run(env, tmp_path):
    """Unset, a run on a TT model that is not GLM (the labels-free path) is asked for its callers once; the same
    hand-off from a Claude run is not asked."""
    from ttp import handoffcheck, route, worktree
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                         "from lib import decide\n\ndef run():\n    return decide(1)\n")
    done = {"status": "done", "self_check": _PR_RAN}
    for provider, model, asked in (("claude", "opus", False), (route.TO, "kimi-k3", True)):
        tid = p.db.add_task("fix the helper", "fix src/lib.py", kind="code", tier="standard", origin="coordinator")
        p.db.update_task(tid, branch="ttp/pr2")
        worktree.record_fork_point(p.root, tid, fork)
        p.db.x("INSERT INTO runs(task, role, provider, model, status) VALUES(?, 'worker', ?, ?, 'done')",
               (tid, provider, model))
        run_dir = tmp_path / str(tid)
        run_dir.mkdir()
        out = handoffcheck.verdict(p, {}, p.db.task(tid), done, run_dir).get("failed", {}).get("output", "")
        assert ("src/app.py:4" in out) is asked, (model, out)
        if asked:
            assert handoffcheck.verdict(p, {}, p.db.task(tid), done, run_dir) == {}, "asked once"


_BRANCHY = "def decide(x):\n    if x < 0:\n        return 0\n    elif x < 10:\n        return x\n    else:\n        return 10\n"


def test_prereview_asks_for_the_sibling_branches_of_an_edited_if_chain_then_accepts_a_siblings_line(env, tmp_path):
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, _BRANCHY, _BRANCHY.replace("return x\n", "return x + 1\n"),
                               "from lib import decide\n\ndef run():\n    return decide(1)\n")
    out = handoffcheck.verdict(p, _PR_ON, task, {"status": "done", "self_check": _PR_RAN}, tmp_path)["failed"]["output"]
    assert "src/lib.py:2" in out and "src/lib.py:7" in out and "src/lib.py:4" not in out.split("other branches")[-1], out
    done = {"status": "done", "self_check": f"{_PR_RAN}\nsiblings: lib.py:2 test_neg, lib.py:7 test_big\n"
            "callers: app.py:4 same"}
    got = handoffcheck.verdict(p, _PR_ON, task, done, tmp_path / "again")
    assert "siblings" not in str(got), got
    bare = {"status": "done", "self_check": f"{_PR_RAN}\nsiblings: lib.py:2, lib.py:7\ncallers: app.py:4 same"}
    assert "siblings" in str(handoffcheck.verdict(p, _PR_ON, task, bare, tmp_path / "bare")), "each sibling needs its test"
    half = {"status": "done", "self_check": f"{_PR_RAN}\nsiblings: lib.py:2 test_neg, lib.py:7\ncallers: app.py:4 same"}
    assert "siblings" in str(handoffcheck.verdict(p, _PR_ON, task, half, tmp_path / "half")), "lib.py:7 has no test"


def test_prereview_asks_nothing_about_siblings_when_every_branch_changes(env, tmp_path):
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, _BRANCHY, _BRANCHY.replace("return", "return 1 +"),
                               "from lib import decide\n\ndef run():\n    return decide(1)\n")
    out = handoffcheck.verdict(p, _PR_ON, task, {"status": "done", "self_check": _PR_RAN}, tmp_path)["failed"]["output"]
    assert "if/elif chain" not in out, out


def test_prereview_asks_each_acceptance_item_for_a_test_or_unmet(env, tmp_path):
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                               "from lib import decide\n\ndef run():\n    return decide(1)\n")
    spec = "fix src/lib.py\n\nAcceptance:\n- run returns 2\n- decide keeps ints\n"
    p.db.update_task(task["id"], spec=spec)
    task = p.db.task(task["id"])
    run_dir = tmp_path / "a"
    run_dir.mkdir()
    out = handoffcheck.verdict(p, _PR_ON, task, {"status": "done", "self_check": _PR_RAN}, run_dir)["failed"]["output"]
    assert "lists 2 acceptance item(s)" in out, out
    done = {"status": "done", "self_check": f"{_PR_RAN}\nacceptance: test_run_two; unmet\ncallers: app.py:4 ok"}
    assert "acceptance" not in str(handoffcheck.verdict(p, _PR_ON, task, done, tmp_path / "b")), "one entry per item"
    from ttp import prereview
    assert prereview._acceptance("x\n\nAcceptance: the suite passes") == 1 and prereview._acceptance("none") == 0


def test_prereview_refuses_an_acceptance_test_that_patches_the_changed_function(env, tmp_path):
    from ttp import handoffcheck
    test = ("def test_run_two(monkeypatch):\n    monkeypatch.setattr(lib, 'decide', lambda x: 2)\n"
            "    assert run() == 2\n")
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                               "from lib import decide\n\ndef run():\n    return decide(1)\n", test)
    p.db.update_task(task["id"], spec="fix src/lib.py\n\nAcceptance: run returns 2\n")
    done = {"status": "done", "self_check": f"{_PR_RAN}\nacceptance: test_run_two\ncallers: app.py:4 ok"}
    out = handoffcheck.verdict(p, _PR_ON, p.db.task(task["id"]), done, tmp_path)["failed"]["output"]
    assert "`test_run_two`, named on your `acceptance:` line, patches `decide`" in out, out


def test_prereview_patch_check_names_the_innermost_changed_def_only(env, tmp_path):
    from ttp import handoffcheck
    base = "class D:\n    def a(self):\n        return 1\n\n    def b(self):\n        return 2\n"
    test = ("def test_b(monkeypatch):\n    monkeypatch.setattr(D, 'b', lambda s: 3)\n    assert D().a() == 2\n")
    p, task, fork = _pr_change(env, base, base.replace("return 1", "return 2"),
                               "from lib import D\n\ndef run():\n    return D().a()\n", test)
    p.db.update_task(task["id"], spec="fix src/lib.py\n\nAcceptance: a returns 2\n")
    done = {"status": "done", "self_check": f"{_PR_RAN}\nacceptance: test_b\ncallers: app.py:4 ok"}
    assert "patches" not in str(handoffcheck.verdict(p, _PR_ON, p.db.task(task["id"]), done, tmp_path)), "D.b is not changed"


def test_prereview_asks_a_fix_review_task_for_a_rerun_line(env, tmp_path):
    from ttp import handoffcheck
    p, task, fork = _pr_change(env, "def decide(x):\n    return x\n", "def decide(x):\n    return x + 1\n",
                               "from lib import decide\n\ndef run():\n    return decide(1)\n")
    p.db.update_task(task["id"], title="Fix review #7: fix the helper")
    task = p.db.task(task["id"])
    out = handoffcheck.verdict(p, _PR_ON, task, {"status": "done", "self_check": _PR_RAN}, tmp_path)["failed"]["output"]
    assert "`rerun:`" in out, out
    done = {"status": "done", "self_check": f"{_PR_RAN}\nrerun: the repro now prints 2\ncallers: app.py:4 ok"}
    assert "rerun" not in str(handoffcheck.verdict(p, _PR_ON, task, done, tmp_path / "x")), "named"


def test_the_code_prompt_carries_the_acceptance_siblings_and_rerun_lines():
    from ttp import glmwork
    for label in ("`acceptance:`", "`siblings:`", "`rerun:`"):
        assert label in glmwork.code_lines()
