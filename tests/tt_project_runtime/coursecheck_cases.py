# Course check self-review tests (runtime/ttp/coursecheck.py: missed deadlines, the same wait, races with
# the project's own pushes, a rule against a newer user message, a corrected mistake back again) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
from __future__ import annotations


def _cc(p, now=None):
    from ttp import coursecheck, push
    return coursecheck.lines(p.db, p.config(), p.state / push.DETACHED, now)


def _cc_event(p, kind, fp, task=None, ts=None, data=None):
    p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task,data) VALUES(?,?,?,?,?,?,?,?,?)",
           (ts or time.time(), "daemon", kind, fp, "normal", "x", "handled", task,
            json.dumps(data) if data is not None else None))


def _cc_msg(p, direction, kind, text, ts, handled=0):
    return p.db.x("INSERT INTO messages(ts,direction,kind,text,handled) VALUES(?,?,?,?,?)",
                  (ts, direction, kind, text, handled))


def test_course_self_review_adds_nothing_to_an_idle_digest(env):
    from ttp import coordinator as coord
    p = make(env)
    p.db.add_task("plain work", "s", origin="user")
    assert _cc(p) == ([], "")
    assert "Course check" not in coord.digest(p, {}, [], [])


def test_course_self_review_flags_an_obligation_that_missed_two_deadlines(env):
    from ttp import obligations as ob
    p = make(env)
    tid = p.db.add_task("build the report", "s", origin="user")
    oid = ob.add(p, "the weekly report", [tid])
    _cc_event(p, "obligation_overdue", f"obligation:{oid}:1", tid)
    _cc_event(p, "obligation_overdue", f"obligation:{oid}:reown:{tid}", tid)   # no deadline of its own
    assert _cc(p)[0] == []
    _cc_event(p, "obligation_overdue", f"obligation:{oid}:milestone:draft:1", tid)
    lines, ident = _cc(p)
    assert len(lines) == 1 and f"missed deadline: obligation {oid}" in lines[0] and "missed 2 deadlines" in lines[0]
    assert f"#{tid}" in lines[0] and ident == f"missed:{oid}"
    ob.drop(p, oid, "no longer wanted")
    assert _cc(p)[0] == []


def test_course_self_review_flags_the_same_wait_met_again_with_no_change(env):
    from ttp import stalegate
    p = make(env)
    tid = p.db.add_task("wait for the window", "s", origin="user")
    now = time.time()
    snap = {"wait_stale": {"wait": f"{tid}:1", "snap": {"probe": "test -e /tmp/ready"}}}
    _cc_event(p, "wait_stale", f"wait_stale:{tid}:1", tid, now - 3600, snap)
    _cc_event(p, "wait_stale", f"wait_stale:{tid}:2", tid, now - 600,
              {"wait_stale": {"wait": f"{tid}:2", "snap": {"probe": "other probe"}}})   # a changed probe
    _cc_event(p, "wait_stale", f"wait_stale:{tid}:0", tid, now - 5 * 86400, snap)        # outside the window
    assert _cc(p, now)[0] == []
    stalegate.note_skip(p.db, f"{tid}:1", f"wait_stale:{tid}:1b", "unchanged", now - 60)  # a raise the gate skipped
    lines = _cc(p, now)[0]
    assert len(lines) == 1 and f"same wait: #{tid}" in lines[0] and "2 times" in lines[0]
    assert "`test -e /tmp/ready`" in lines[0]
    p.db.update_task(tid, status="cancelled")
    assert _cc(p, now)[0] == []


def test_course_self_review_flags_push_checks_invalidated_by_the_projects_own_pushes(env):
    from ttp import push
    p = make(env)
    folder = p.state / push.DETACHED
    folder.mkdir(parents=True, exist_ok=True)
    t0 = time.time() - 3600

    def marker(name, **m):
        (folder / f"{name}.json").write_text(json.dumps({"id": name, **m}))

    # Task 5's checks passed, then the branch moved: once a retry while task 6 pushed, once an external move.
    marker("t5-a", task="5", started=t0, status="pushed", ended=t0 + 400, exit=0,
           retries=[{"cause": push.NON_FF, "at": t0 + 100}, {"cause": push.NON_FF, "at": t0 + 300}])
    marker("t6-a", task="6", started=t0, status="pushed", ended=t0 + 50, exit=0)
    assert _cc(p)[0] == []   # one self-inflicted move (the second had no own push in its span)
    marker("t5-b", task="5", started=t0 + 1000, status="failed", ended=t0 + 1300, exit=push.KEPT_MOVING)
    marker("t7-a", task="7", started=t0 + 900, status="pushed", ended=t0 + 1200, exit=0)
    lines, ident = _cc(p)
    assert len(lines) == 1 and "self race: task #5" in lines[0] and "2 times" in lines[0], lines
    assert "#6" in lines[0] and "#7" in lines[0] and "re-run the gate" in lines[0] and ident == "self_race:5"
    (folder / "t5-b.json").write_text("{torn")   # an unreadable marker is skipped, never raised
    assert _cc(p)[0] == []


def _cc_batch(folder, name, outcome, started, ended, tasks, target="origin/main"):
    # A push-queue batch marker as pushq/batch write it: finished, an outcome, entries, no task.
    (folder / f"{name}.json").write_text(json.dumps({
        "id": name, "kind": "batch", "status": "finished", "phase": "finished", "outcome": outcome,
        "started": started, "ended": ended, "target": target, "rounds": 1,
        "entries": [{"id": i, "task": t, "branch": f"ttp/t{t}", "head": "a" * 40} for i, t in enumerate(tasks, 1)]}))


def test_course_self_review_flags_push_queue_batches_sent_back_moved_by_own_batches(env):
    from ttp import push
    p = make(env)
    folder = p.state / push.DETACHED
    folder.mkdir(parents=True, exist_ok=True)
    t0 = time.time() - 7200
    # Task 5's approval: its batch ended 'moved' twice while another of this project's batches pushed.
    _cc_batch(folder, "batch-a", "moved", t0, t0 + 600, [5])
    _cc_batch(folder, "batch-b", "pushed", t0 + 100, t0 + 400, [6, 8])
    _cc_batch(folder, "batch-c", "moved", t0 + 1000, t0 + 1600, [5])
    _cc_batch(folder, "batch-x", "pushed", t0 + 1100, t0 + 1200, [9], target="origin/other")   # another branch
    assert _cc(p)[0] == []   # only one move had an own push to the same branch in its span
    _cc_batch(folder, "batch-d", "tip_failed", t0 + 1100, t0 + 1300, [7])   # not a push: no landing
    assert _cc(p)[0] == []
    _cc_batch(folder, "batch-e", "pushed", t0 + 1100, t0 + 1300, [7])
    lines, ident = _cc(p)
    assert len(lines) == 1 and "self race: task #5's passed push checks were" in lines[0], lines
    assert "2 times" in lines[0] and "#6" in lines[0] and "#7" in lines[0] and "#9" not in lines[0]
    assert ident == "self_race:5"


def test_course_self_review_flags_review_approvals_sent_back_as_push_conflicts_by_own_pushes(env):
    from ttp import push
    p = make(env)
    folder = p.state / push.DETACHED
    folder.mkdir(parents=True, exist_ok=True)
    t0 = time.time() - 7200

    def conflict(created, updated, batch):
        p.db.x("INSERT INTO push_queue(task,branch,head,target,status,batch,created,updated) VALUES(?,?,?,?,?,?,?,?)",
               (12, "ttp/t11", "b" * 40, "origin/main", "conflict", batch, created, updated))

    # Review #12's approval is sent back as a push conflict twice; the batch it was in also pushed others.
    conflict(t0, t0 + 900, "batch-r1")
    _cc_batch(folder, "batch-r1", "pushed", t0 + 800, t0 + 900, [13])   # its own batch is not the cause
    _cc_batch(folder, "batch-p1", "pushed", t0 + 200, t0 + 500, [14])
    conflict(t0 + 1000, t0 + 1900, "batch-r2")
    conflict(t0 - 4 * 86400, t0 - 4 * 86400 + 900, "batch-old")   # outside the 48 h window
    assert _cc(p)[0] == []
    _cc_batch(folder, "batch-p2", "pushed", t0 + 1200, t0 + 1500, [15])
    lines, ident = _cc(p)
    assert len(lines) == 1 and "self race: task #12's passed review approval was (push conflict)" in lines[0], lines
    assert "2 times" in lines[0] and "#14" in lines[0] and "#15" in lines[0] and "#13" not in lines[0]
    assert ident == "self_race:12"
    # An approval the batch carried across a shared-doc conflict (batch.settle_union) is no loss.
    for n, st in enumerate(("pushed", "conflict", "conflict")):
        p.db.x("INSERT INTO push_queue(task,branch,head,target,status,batch,created,updated,detail) "
               "VALUES(?,?,?,?,?,?,?,?,?)", (16, "ttp/t16", "c" * 40, "origin/main", st, f"batch-c{n}",
                                             t0 + 100, t0 + 1600, json.dumps({"approval_carried": "docs only"})))
    assert "#16" not in "\n".join(_cc(p)[0])


def test_course_self_review_flags_a_rule_cited_against_a_newer_user_message(env):
    p = make(env)
    now = time.time()
    ask = _cc_msg(p, "out", "ask", "May I push? The charter restriction forbids pushing the release branch "
                  "to main without review.", now - 3000)
    _cc_msg(p, "in", "user", "the release branch to main: fine before any of this", now - 4000)   # older
    _cc_msg(p, "in", "user", "what is the spend today?", now - 2000)                               # unrelated
    assert _cc(p, now)[0] == []
    msg = _cc_msg(p, "in", "user", "Go ahead, ship the release branch to main today.", now - 1000)
    lines, ident = _cc(p, now)
    assert len(lines) == 1 and f"ask #{ask} cites a rule that user message #{msg}" in lines[0], lines
    assert "branch, main, release" in lines[0] and ident == f"rule_clash:ask #{ask}:{msg}"
    p.db.x("UPDATE messages SET handled=1 WHERE id=?", (ask,))   # the ask was answered
    assert _cc(p, now)[0] == []
    tid = p.db.add_task("release", "s", origin="user")
    p.db.update_task(tid, status="blocked", blocked_reason="Policy: the release branch never goes to main.")
    p.db.x("UPDATE tasks SET updated=? WHERE id=?", (now - 1500, tid))
    assert f"blocked #{tid} cites a rule that user message #{msg}" in _cc(p, now)[0][0]


def test_course_self_review_flags_a_corrected_mistake_that_comes_back(env):
    from ttp import correction
    p = make(env)
    now = time.time()
    first = {"msg": 10, "ts": now - 7200, "why": "phrase", "class": ["#42"], "fix": "#50", "shown": True}
    other = {"msg": 15, "ts": now - 3600, "why": "phrase", "class": ["key:budget.cap"], "fix": "", "shown": False}
    p.db.set_kv(correction.KEY, [first, other])
    assert _cc(p, now)[0] == []   # another class
    p.db.set_kv(correction.KEY, [first, other, {"msg": 20, "ts": now - 60, "why": "phrase", "class": ["#42"],
                                                 "fix": "", "shown": False}])
    lines, ident = _cc(p, now)
    assert len(lines) == 1 and "correction #20 repeats the class (#42) of correction #10" in lines[0]
    assert "fix #50" in lines[0] and ident == "recurring:20"
    p.db.set_kv(correction.KEY, [{**first, "fix": "reason"}, other,
                                 {"msg": 20, "ts": now - 60, "why": "phrase", "class": ["#42"], "fix": ""}])
    assert _cc(p, now)[0] == []   # no fix was recorded, so none failed: correction.py covers it


def test_a_stored_repeat_class_today_s_detector_no_longer_finds_names_no_recurring_mistake(env):
    """A 'msg#<id>' class an older, looser repeat detector stored for two messages sharing only one word stem
    pairs nothing; a true repeat of the same message still does."""
    from ttp import correction
    p = make(env)
    now = time.time()
    a = _cc_msg(p, "in", "user", "Stop retrying the flaky upload job on every wake.", now - 7200)
    b = _cc_msg(p, "in", "user", "The nightly report uploads twice, please dedupe the summary table.", now - 60)
    first = {"msg": a, "ts": now - 7200, "why": "phrase", "class": [], "fix": "#50", "shown": True}
    stale = {"msg": b, "ts": now - 60, "why": f"repeats #{a}", "class": [f"msg#{a}"], "fix": "", "shown": False}
    p.db.set_kv(correction.KEY, [first, stale])
    assert _cc(p, now)[0] == []
    c = _cc_msg(p, "in", "user", "Stop retrying the flaky upload job on every wake.", now - 30)
    p.db.set_kv(correction.KEY, [first, stale, {**stale, "msg": c, "ts": now - 30}])
    lines = _cc(p, now)[0]
    assert len(lines) == 1 and f"correction #{c} repeats the class (msg#{a}) of correction #{a}" in lines[0], lines


def test_course_self_review_lines_are_capped_and_join_the_digest_course_check(env):
    from ttp import coordinator as coord, coursecheck, obligations as ob
    p = make(env)
    tid = p.db.add_task("deliver", "s", origin="user")
    for i in range(8):
        oid = ob.add(p, f"deliverable {i}", [tid])
        for n in (1, 2):
            _cc_event(p, "obligation_overdue", f"obligation:{oid}:{n}", tid)
    lines = _cc(p)[0]
    assert len(lines) == coursecheck.MAX_LINES
    course_check = dict(coord.digest_parts(p, {}, [], [])[0])["course_check"]
    assert course_check.startswith("## Course check") and course_check.count("- missed deadline:") == 6
    # Turned off: no lines.
    p.set_config("coordinator.course_check.missed_deadlines", 0) if hasattr(p, "set_config") else None
    if hasattr(p, "set_config"):
        assert _cc(p)[0] == []


def test_coordinator_prompt_renders_the_self_review_paragraph(env):
    from ttp import prompts
    role = " ".join(prompts.coordinator_role(make(env)).split())
    assert "Self-review, each turn: on a Course check line" in role
    assert "fix the cause in this turn (`task_add`, `schedule_set`, `config_set`, `task_update`)" in role
    assert "another status line is no answer" in role and "never by re-running the gate" in role
    text = (RUNTIME.parent / "template/prompts/coordinator.md").read_text()
    start = text.index("- Self-review, each turn")
    para = text[start:].split("\n- ", 1)[0]
    assert para.count("\n") + 1 <= 8


def test_course_self_review_skips_a_detector_on_bad_state_and_keeps_the_rest(env):
    from ttp import coursecheck, obligations as ob, correction
    p = make(env)
    p.db.set_kv(ob.KV, "torn")   # obligations state that does not decode
    now = time.time()
    p.db.set_kv(correction.KEY, [{"msg": 1, "ts": now - 90, "class": ["#7"], "fix": "#8"},
                                 {"msg": 2, "ts": now - 30, "class": ["#7"], "fix": ""}])
    said = []
    lines, _ = coursecheck.lines(p.db, p.config(), p.state / "pushes", now, said.append)
    assert len(lines) == 1 and "recurring mistake" in lines[0]
    assert len(said) == 1 and "missed skipped" in said[0]


def _cc_task(p, *args):
    """`ttp task <p> <args>`: its exit code (0 when it returned)."""
    from ttp import cli
    try:
        cli.main(["task", p.name, *args])
    except SystemExit as e:
        return e.code
    return 0


def _cc_cancelled_fix(p, now):
    """A correction class whose fix task was cancelled, and a later correction of that class."""
    from ttp import correction
    first = p.db.add_task("harness: catch the missed case", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET status='cancelled', created=?, updated=? WHERE id=?", (now - 7100, now - 7000, first))
    p.db.x("INSERT INTO task_landings(marker, task, sha, target, ts) VALUES(?,?,?,?,?)",
           (f"t{first}-x.json", first, "a" * 40, "origin/main", now - 7000))   # it landed before it was cancelled
    p.db.set_kv(correction.KEY, [
        {"msg": 10, "ts": now - 7200, "why": "phrase", "class": ["#42"], "fix": f"#{first}", "shown": True},
        {"msg": 20, "ts": now - 60, "why": "phrase", "class": ["#42"], "fix": "", "shown": False}])
    return first


def test_a_cancelled_class_fix_linked_to_a_later_done_fix_stops_the_recurring_mistake_line(env, capsys):
    """`ttp task superseded <cancelled> <task|sha>` records the class's later fix: (a) a done fix task or
    a harness commit ends the recurring-mistake line; (b) a linked fix no longer done brings it back."""
    p = make(env)
    now = time.time()
    first = _cc_cancelled_fix(p, now)
    assert "recurring mistake" in _cc(p, now)[0][0]   # no link: unchanged
    fix = p.db.add_task("harness: the class fix, done in another task", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (fix,))
    assert _cc_task(p, "superseded", str(first), f"#{fix}") == 0
    assert f"fixed by task #{fix}" in capsys.readouterr().out
    assert _cc(p, now)[0] == []   # (a)
    p.db.x("UPDATE tasks SET status='queued' WHERE id=?", (fix,))   # (b) requeued: not done any more
    assert "recurring mistake" in _cc(p, now)[0][0]
    # A commit of the harness counts too.
    sha = subprocess.run(["git", "-C", str(p.harness), "rev-parse", "HEAD"], capture_output=True,
                         text=True, check=True).stdout.strip()
    assert _cc_task(p, "superseded", str(first), sha[:12]) == 0
    assert _cc(p, now)[0] == []


def test_superseded_on_a_cancelled_class_fix_refuses_open_failed_foreign_unknown_or_missing_fixes(env, capsys):
    """(b) an open fix task is refused and the line stays; (d) unknown ids, another project's task, a failed
    or cancelled fix, a missing sha or a non-cancelled original with a task link exit non-zero, recording
    nothing; (c) a done task's superseded keeps its own checks."""
    p = make(env)
    now = time.time()
    first = _cc_cancelled_fix(p, now)
    open_fix = p.db.add_task("harness: still running", "s", kind="harness", origin="coordinator")
    failed = p.db.add_task("harness: failed", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET status='failed' WHERE id=?", (failed,))
    for args in ([str(first), f"#{open_fix}"], [str(first), str(open_fix)], [str(first), f"#{failed}"],
                 [str(first), f"#{first}"], [str(first), "#9999"], [str(first), f"other#{open_fix}"],
                 [str(first), "deadbeefcafe1234"], [str(first), "not-a-sha"], ["9999", f"#{open_fix}"],
                 [str(first), f"#{open_fix}", "--ref", "main"]):
        assert _cc_task(p, "superseded", *args) not in (0, None), args
    assert p.db.q("SELECT * FROM task_class_fix") == []
    assert "recurring mistake" in _cc(p, now)[0][0]
    out = capsys.readouterr()
    assert "not done" in out.err + out.out and "of project other" in out.err + out.out
    # (c) a done task: the landing checks as before, never a class-fix link.
    done = p.db.add_task("code: shipped", "s", kind="code", origin="coordinator")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (done,))
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (open_fix,))
    assert _cc_task(p, "superseded", str(done), f"#{open_fix}") not in (0, None)
    assert p.db.q("SELECT * FROM task_class_fix") == []
    assert "class is recorded" not in capsys.readouterr().out


def test_a_correction_followed_only_by_a_report_only_llm_schedule_keeps_its_line_open(env):
    """A correction whose only follow-up is an llm schedule citing it (or its fix task) keeps a line naming
    the missing model-free gate; a command schedule, a done harness or code task citing it (not the fix task
    or a schedule run), or a recorded later fix closes it; an uncited llm schedule is no follow-up."""
    from ttp import correction, schedule as sched
    p = make(env)
    now = time.time()
    fix = p.db.add_task("harness: watch for the missed case", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (fix,))
    p.db.set_kv(correction.KEY, [{"msg": 10, "ts": now - 7200, "why": "phrase", "class": ["#42"],
                                  "fix": f"#{fix}", "shown": True}])
    sched.upsert(p.db, "daily-audit", "llm", "1d", None, True, None, "audits the project", {"spec": "report"})
    assert _cc(p, now)[0] == []   # cites neither: no follow-up of this correction
    sched.upsert(p.db, "missed-case-watch", "llm", "1h", None, True, None, f"watch for #{fix}'s case",
                 {"spec": "report what you see"})
    lines, ident = _cc(p, now)
    assert len(lines) == 1 and "report-only follow-up: correction #10 (fix #" in lines[0], lines
    assert "missed-case-watch" in lines[0] and "model-free gate" in lines[0] and "command schedule" in lines[0]
    assert "detector with a test" in lines[0] and ident == "report_only:10"
    sched.upsert(p.db, "missed-case-watch", "llm", "1h", None, True, None, "w",
                 {"spec": "check what correction #10 asked for"})
    assert "report-only follow-up" in _cc(p, now)[0][0]   # cited by the correction id too
    # Not gates: a schedule's own run, the fix task itself, an open task, a task of another kind.
    run = p.db.add_task("[missed-case-watch] w", "correction #10", kind="harness", origin="schedule")
    other = p.db.add_task("look into correction #10", "s", kind="work", origin="coordinator")
    open_ = p.db.add_task("harness: detector for correction #10", "s", kind="harness", origin="coordinator")
    p.db.x(f"UPDATE tasks SET status='done' WHERE id IN ({run},{other})")
    p.db.x("UPDATE tasks SET spec='correction #10' WHERE id=?", (fix,))
    assert "report-only follow-up" in _cc(p, now)[0][0]
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (open_,))   # a done detector task closes it
    assert _cc(p, now)[0] == []
    p.db.x("UPDATE tasks SET status='queued' WHERE id=?", (open_,))
    sched.upsert(p.db, "missed-case-check", "command", "1h", None, True, None, "gate for correction #10",
                 {"command": "true"})
    assert _cc(p, now)[0] == []   # a command schedule closes it
    sched.set_enabled(p.db, "missed-case-check", False)
    assert "report-only follow-up" in _cc(p, now)[0][0]   # an off gate checks nothing
    p.db.x("UPDATE tasks SET status='cancelled' WHERE id=?", (fix,))
    later = p.db.add_task("harness: the detector", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (later,))
    assert _cc_task(p, "superseded", str(fix), f"#{later}") == 0
    assert _cc(p, now)[0] == []   # a recorded later fix closes it
    cfg = p.config()
    cfg.setdefault("coordinator", {}).setdefault("course_check", {})["recurring"] = 0
    p.db.x("DELETE FROM task_class_fix")
    from ttp import coursecheck, push
    assert coursecheck.lines(p.db, cfg, p.state / push.DETACHED, now)[0] == []   # 0 turns it off


_CC_ASK = ("May I push the widgets release branch? The charter policy keeps the widgets release branch frozen: check every run before "
           "pushing, only the runs listed at https://github.com/acme-org/widgets.\n\nMy recommendation: approve "
           "the frozen branch push.")


def test_an_open_ask_and_a_new_request_sharing_only_common_words_boilerplate_and_a_url_part_is_no_answer(env):
    """(1) A new request sharing only common words ('check', 'every', 'runs', 'only', 'before'), the ask's
    boilerplate ('recommendation') and a URL part (an org name) is no answer: no rule clash line and no
    correction flagged. (2) A reply sharing the ask's own terms, or a bare yes, is one."""
    from ttp import correction
    p = make(env)
    now = time.time()
    ask = _cc_msg(p, "out", "ask", _CC_ASK, now - 3000)
    new = _cc_msg(p, "in", "user", "Actually, check every runs of https://github.com/acme-org/other only before "
                  "lunch, with your recommendation for docs.acme-org.io/guide.", now - 1000)
    assert not correction.answered_open_ask(p.db.one("SELECT text FROM messages WHERE id=?", (new,))["text"], _CC_ASK)
    assert _cc(p, now)[0] == []
    rows = p.db.q("SELECT * FROM messages WHERE id=?", (new,))
    assert correction.flag(p.db, p.config(), rows, now) == {}
    # (2) a real answer still matches.
    real = _cc_msg(p, "in", "user", "Actually, the release branch may unfreeze: pushing widgets is fine now.", now - 500)
    lines, ident = _cc(p, now)
    assert len(lines) == 1 and f"ask #{ask} cites a rule that user message #{real}" in lines[0], lines
    assert "branch, pushing, release, widgets" in lines[0]
    for yes in ("yes", "No.", "go ahead", "Approved, do it"):
        assert correction.answered_open_ask(yes, _CC_ASK), yes
    assert correction.answered_open_ask("Unfreeze the release branch and push widgets.", _CC_ASK)
    assert not correction.answered_open_ask("Please check the runs before every merge.", _CC_ASK)


def test_recurring_drops_a_stored_open_ask_match_the_message_does_not_answer(env):
    """(3) Correction records stored as answering an open ask ('answers open ask #<id>', class 'ask:<id>')
    whose message shares only common words with it count for nothing in the recurring-mistake check, with
    no state rewrite; a record whose message does answer the ask still counts."""
    from ttp import correction
    p = make(env)
    now = time.time()
    ask = _cc_msg(p, "out", "ask", _CC_ASK, now - 9000)
    one = _cc_msg(p, "in", "user", "Check every runs before #42 only, per github.com/acme-org/tools.", now - 7200)
    two = _cc_msg(p, "in", "user", "Only check every #42 runs before the next one.", now - 60)
    recs = [{"msg": one, "ts": now - 7200, "why": f"answers open ask #{ask}", "class": ["#42"], "fix": "#50",
             "shown": True},
            {"msg": two, "ts": now - 60, "why": "answers open ask", "class": [f"ask:{ask}", "#42"], "fix": ""}]
    p.db.set_kv(correction.KEY, recs)
    assert _cc(p, now)[0] == []
    assert p.db.kv(correction.KEY) == recs   # nothing rewritten
    p.db.x("UPDATE messages SET text=? WHERE id=?", ("No: the widgets release branch stays frozen for #42.", two))
    p.db.x("UPDATE messages SET text=? WHERE id=?", ("Unfreeze the widgets release branch for #42.", one))
    lines = [x for x in _cc(p, now)[0] if "recurring mistake" in x]
    assert len(lines) == 1 and f"correction #{two} repeats the class (#42) of correction #{one}" in lines[0], lines
    # A record citing no ask, or an ask that is gone, is left as it was.
    p.db.set_kv(correction.KEY, [{**recs[0], "why": "phrase"}, {**recs[1], "class": ["ask:99999", "#42"]}])
    assert _cc(p, now)[1].endswith(f"recurring:{two}")


def test_a_later_harness_task_is_a_corrections_class_fix_only_when_it_is_about_that_correction(env):
    """(4) A harness task added after a correction is its class fix only when its title or spec cites the
    message, names the class anchor or shares its subject words; the next unrelated harness task is not."""
    from ttp import correction
    p = make(env)
    then = time.time() - 600
    mid = _cc_msg(p, "in", "user", "You missed that the nightly widgets build of #42 hung on key cache.gc_days",
                  then)
    rec = {"msg": mid, "ts": then - 1, "why": "phrase 'you missed'", "class": ["#42", "key:cache.gc_days"]}
    unrelated = p.db.add_task("upstream: chat relay drops a reply", "the relay loses a message on restart",
                              kind="harness", origin="coordinator")
    p.db.add_task("harness: #421 and cache.gc_days_max", "s", kind="harness", origin="coordinator")
    p.db.add_task("plain work on the nightly widgets build hang", "s", kind="work", origin="coordinator")
    assert unrelated and correction._later_fix(p.db, rec) == ""
    for title, spec in (("harness: catch a hung build", f"from correction #{mid}"),
                        ("harness: watch #42's builds", "s"), ("harness: check the cache.gc_days default", "s"),
                        ("upstream: nightly widgets build hang detector", "s")):
        tid = p.db.add_task(title, spec, kind="harness", origin="coordinator")
        assert correction._later_fix(p.db, rec) == f"#{tid}", title
        p.db.x("UPDATE tasks SET kind='work', title='x' WHERE id=?", (tid,))


def test_a_turns_class_fix_task_counts_only_for_the_corrections_it_is_about(env):
    """One turn settling corrections A and B with task_adds Y (about something else, added first) and X
    (about B): A gets no class fix, B gets X; a task naming B's class anchor or sharing its subject words
    counts too; with no task_add both get ''."""
    from ttp import correction
    p = make(env)
    since = time.time() - 5
    a = _cc_msg(p, "in", "user", "You missed that the nightly widgets build hung overnight", since)
    b = _cc_msg(p, "in", "user", "Nobody noticed the gadget exporter dropped rows for #42", since)
    note = {"corrections": {str(a): "phrase 'you missed'", str(b): "phrase 'nobody noticed'"}}
    assert [correction.class_fix(p.db, [], "handled", m, since, "phrase", c) for m, c in ((a, []), (b, ["#42"]))] \
        == ["", ""]
    y = p.db.add_task("upstream: chat relay loses a reply", "on restart", kind="harness", origin="coordinator")
    x = p.db.add_task("harness: catch dropped exporter rows", f"from msg #{b}", kind="harness", origin="coordinator")
    acts = [{"type": "task_add", "kind": "harness", "title": "upstream: chat relay loses a reply"},
            {"type": "task_add", "kind": "harness", "title": "harness: catch dropped exporter rows"}]
    assert correction.class_fix(p.db, acts, "handled", a, since, "phrase", []) == ""
    assert correction.class_fix(p.db, acts, "handled", b, since, "phrase", ["#42"]) == f"#{x}"
    assert correction.class_fix(p.db, acts[:1], "handled", b, since, "phrase", ["#42"]) == ""
    correction.settle(p.db, note, acts, "handled", since, time.time())
    assert {r["msg"]: r["fix"] for r in p.db.kv(correction.KEY)} == {a: "", b: f"#{x}"}
    assert y   # the first task_add of the turn credits no correction
    # A repeated request credits only a queued change about it; a near id ('msg #<b>0') cites nothing.
    req = f"{correction.REQUEST} 'already asked'"
    for title, spec, want in (("work: speed up the docs site", f"see msg #{b}0", False),
                              ("work: fix #42 exporter", "s", False),   # a number-only class: anchors alone
                              ("work: gadget exporter dropped rows", "s", True)):
        tid = p.db.add_task(title, spec, kind="work", origin="coordinator")
        got = correction.class_fix(p.db, [{"type": "task_add", "kind": "work", "title": title}], "handled", b,
                                   since, req, ["#42"])
        assert got == (f"#{tid}" if want else ""), title


def test_a_number_only_class_credits_a_task_only_for_its_subject_or_message_never_its_anchors(env):
    """A correction whose class is task, PR or message numbers only ('#7', '#8', '#16', 'msg#<n>'): a task
    citing those numbers for another reason (PR watching) is no class fix, by class_fix or _later_fix; one
    sharing the correction's subject words or citing its message is. A class with a key still matches it."""
    from ttp import correction
    p = make(env)
    since = time.time() - 5
    first = _cc_msg(p, "in", "user", "first", since - 100)
    mid = _cc_msg(p, "in", "user", "You missed that the gadget exporter dropped rows again, see #7 #8 #16", since)
    cls = ["#16", "#7", "#8", f"msg#{first}"]
    rec = {"msg": mid, "ts": since - 1, "why": "phrase 'you missed'", "class": cls}

    def credit(title, spec, kind="harness", c=cls):
        tid = p.db.add_task(title, spec, kind=kind, origin="coordinator")
        got = (correction.class_fix(p.db, [{"type": "task_add", "kind": kind, "title": title}], "handled", mid,
                                    since, "phrase", c), correction._later_fix(p.db, {**rec, "class": c}))
        p.db.x("UPDATE tasks SET kind='work', title='x', spec='' WHERE id=?", (tid,))
        assert got in ((f"#{tid}",) * 2, ("", "")), (title, got)
        return bool(got[0])
    for title, spec in (("harness: watch PRs #7 and #8 for review comments", "poll #16 too"),
                        ("upstream: retry #7/#8 checks", f"after msg #{first}"), ("harness: #8", "#7 #16")):
        assert credit(title, spec) is False, title
    assert credit("harness: catch dropped gadget exporter rows", "s")
    assert credit("harness: watch PRs #7 and #8", f"from correction #{mid}")
    assert credit("upstream: retry #7/#8 checks", "s", c=[*cls, "key:cache.gc_days"])


def test_recurring_counts_a_correction_only_when_said_after_the_prior_fix_and_not_already_fixed(env):
    """Correction B of the class of A, whose fix task is T: no recurring line while T has not landed, or
    B's message was said before T landed (a harness task: once done; the record ts does not count); none once a
    harness or upstream: task added since B cites it ('msg #<B>'); a cancelled, older or near-id citation
    keeps the line."""
    from ttp import correction
    p = make(env)
    now = time.time()
    t = p.db.add_task("harness: catch the missed widgets case", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET created=?, updated=? WHERE id=?", (now - 5000, now - 5000, t))
    a = _cc_msg(p, "in", "user", "You missed the widgets case", now - 7200)
    b = _cc_msg(p, "in", "user", "You missed the widgets case again", now - 6000)
    p.db.set_kv(correction.KEY, [
        {"msg": a, "ts": now - 7100, "why": "phrase", "class": ["#42", "key:cache.gc_days"], "fix": f"#{t}",
         "shown": True},
        {"msg": b, "ts": now - 60, "why": "phrase", "class": ["#42"], "fix": "reason", "shown": True}])

    def line():
        return [x for x in _cc(p, now)[0] if "recurring mistake" in x]
    assert line() == []   # said before T was created
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now - 4000, b))
    assert line() == []   # T still open: not landed, so no sign it did not hold
    p.db.x("UPDATE tasks SET status='done', updated=? WHERE id=?", (now - 3000, t))
    assert line() == []   # said before T landed
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now - 120, b))
    assert len(line()) == 1 and f"correction #{b} repeats the class (#42) of correction #{a}" in line()[0]
    for title, spec, created, status in (("harness: widgets case", f"from msg #{b}", now - 200, "done"),
                                         ("harness: widgets case", f"from msg #{b}0", now - 60, "done"),
                                         ("harness: widgets case", f"from msg #{b}", now - 60, "cancelled"),
                                         ("plain work", f"from msg #{b}", now - 60, "done")):
        tid = p.db.add_task(title, spec, kind="harness" if title.startswith("harness") else "work",
                            origin="coordinator")
        p.db.x("UPDATE tasks SET created=?, status=? WHERE id=?", (created, status, tid))
        assert len(line()) == 1, (spec, created, status)
    for title, spec in (("harness: widgets case", f"from msg #{b}"), (f"upstream: message #{b} again", "s")):
        tid = p.db.add_task(title, spec, kind="harness" if title.startswith("harness") else "work",
                            origin="coordinator")
        p.db.x("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        assert line() == [], title
        p.db.x("UPDATE tasks SET status='cancelled' WHERE id=?", (tid,))
    assert len(line()) == 1


def test_a_correction_sharing_only_the_projects_common_words_with_a_task_credits_no_class_fix(env):
    """Words most of the project's tasks use ('widgets', 'plugin', 'draft', 'device') name no correction's
    subject: a task sharing only those with the correction is no class fix, by class_fix or _later_fix; a
    task sharing its own subject words still is."""
    from ttp import correction
    p = make(env)
    for i, topic in enumerate(("release notes", "install script", "chat relay", "spend report", "web page",
                               "lock broker", "schedule", "checks runner", "push queue", "audit", "docs", "cache")):
        p.db.add_task(f"work: widgets plugin {topic} {i}", "the draft for the device", kind="work",
                      origin="coordinator")
    since = time.time() - 5
    mid = _cc_msg(p, "in", "user", "You missed that the widgets plugin draft lost the device profiler trace files",
                  since)
    rec = {"msg": mid, "ts": since - 1, "why": "phrase 'you missed'", "class": []}

    def credit(title, spec):
        tid = p.db.add_task(title, spec, kind="harness", origin="coordinator")
        got = (correction.class_fix(p.db, [{"type": "task_add", "kind": "harness", "title": title}], "handled",
                                    mid, since, "phrase", []), correction._later_fix(p.db, rec))
        p.db.x("UPDATE tasks SET kind='work', title='x', spec='' WHERE id=?", (tid,))
        assert got in ((f"#{tid}",) * 2, ("", "")), (title, got)
        return bool(got[0])
    assert credit("harness: widgets plugin draft watch list", "for each device") is False
    assert credit("harness: catch lost profiler trace files", "in the widgets plugin")


def test_recurring_skips_a_correction_said_before_the_prior_code_fix_landed(env):
    """A code fix lands when the push records say so: B said before the landing, or while the fix is
    done but not landed, is no recurring mistake; B said after it is. A push queue landing counts too."""
    from ttp import correction
    p = make(env)
    now = time.time()
    t = p.db.add_task("code: catch the widgets case", "s", kind="code", origin="coordinator")
    p.db.x("UPDATE tasks SET status='done', created=?, updated=? WHERE id=?", (now - 9000, now - 8000, t))
    a = _cc_msg(p, "in", "user", "You missed the widgets case", now - 9500)
    b = _cc_msg(p, "in", "user", "You missed the widgets case again", now - 5000)
    p.db.set_kv(correction.KEY, [
        {"msg": a, "ts": now - 9400, "why": "phrase", "class": ["#42"], "fix": f"#{t}", "shown": True},
        {"msg": b, "ts": now - 60, "why": "phrase", "class": ["#42"], "fix": "reason", "shown": True}])

    def line():
        return [x for x in _cc(p, now)[0] if "recurring mistake" in x]
    assert line() == []   # done but never landed
    p.db.x("INSERT INTO task_landings(marker, task, sha, target, ts) VALUES(?,?,?,?,?)",
           (f"t{t}-1.json", t, "b" * 40, "origin/main", now - 4000))
    assert line() == []   # B was said before it landed
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (now - 3000, b))
    assert len(line()) == 1 and f"whose fix #{t}" in line()[0]   # said after the landing
    p.db.x("DELETE FROM task_landings")
    assert line() == []
    p.db.x("INSERT INTO push_queue(task, branch, head, target, status, created, updated, landed_sha) "
           "VALUES(?,?,?,?,?,?,?,?)", (t, "ttp/x", "c" * 40, "origin/main", "landed", now - 3500, now - 3500, "c" * 40))
    assert len(line()) == 1   # the push queue landed it at now - 3500


def test_relink_fix_repoints_a_corrections_fix_to_any_task_with_its_reason(env, capsys):
    """`ttp task <p> relink-fix <correction> <task> --why`: a done, mislinked fix moves to the real fix
    task, done or open; the change and reason stay on the record. No reason, an unknown correction or
    task, another project's task or the same fix is refused and changes nothing."""
    from ttp import correction
    p = make(env)
    now = time.time()
    wrong = p.db.add_task("work: an unrelated probe", "s", kind="work", origin="coordinator")
    real = p.db.add_task("harness: the real class fix", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (wrong,))
    p.db.set_kv(correction.KEY, [{"msg": 10, "ts": now - 600, "why": "phrase", "class": ["#42"],
                                  "fix": f"#{wrong}", "shown": True}])
    for args in (["10", f"#{real}"], ["10", f"#{real}", "--why", "  "], ["99", f"#{real}", "--why", "x"],
                 ["10", "#9999", "--why", "x"], ["10", f"other#{real}", "--why", "x"],
                 ["10", f"#{wrong}", "--why", "x"], ["10", "--why", "x"]):
        assert _cc_task(p, "relink-fix", *args) not in (0, None), args
    assert correction._records(p.db)[0]["fix"] == f"#{wrong}"
    capsys.readouterr()
    assert _cc_task(p, "relink-fix", "10", f"#{real}", "--why", "linked to the probe by mistake") == 0
    assert f"#{wrong} -> #{real}" in capsys.readouterr().out
    rec = correction._records(p.db)[0]
    assert rec["fix"] == f"#{real}" and rec["relinked"][0]["from"] == f"#{wrong}"
    assert rec["relinked"][0]["why"] == "linked to the probe by mistake"
    assert _cc_task(p, "relink-fix", "#10", str(wrong), "--why", "back again") == 0   # an open or done task
    assert [r["to"] for r in correction._records(p.db)[0]["relinked"]] == [f"#{real}", f"#{wrong}"]


def test_two_models_named_in_both_clauses_or_words_everyone_uses_make_no_repeat(env):
    """Two model names and one shared word are no class match; words that fill the recent talk (common
    words) do not count as shared, while the same words in a quiet project still repeat."""
    from ttp import correction
    p = make(env)
    now = time.time()
    rows = lambda *ids: p.db.q(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids)
    _cc_msg(p, "in", "user", "Put the fail-to-pass table first in the bench report, then the blind reviews; "
                             "show the GLM and Opus numbers side by side.", now - 3 * 86400)
    order = _cc_msg(p, "in", "user", "Run the delete batches on GLM and Opus keeps the reviews.", now - 60)
    assert correction.flag(p.db, p.config(), rows(order), now) == {}
    old = _cc_msg(p, "in", "user", "Opus: keep the review notes, the report format and the batch plan as agreed.",
                  now - 2 * 86400)
    quiet = _cc_msg(p, "in", "user", "Opus: keep the review notes and the report format.", now - 60)
    assert correction.flag(p.db, p.config(), rows(quiet), now) == {quiet: f"repeats #{old}"}
    for i in range(correction.COMMON_DF):
        _cc_msg(p, "in", "user", f"Round {i}: keep the review notes and the report format for batch {i}.",
                now - 86400 + i)
    busy = _cc_msg(p, "in", "user", "Opus: keep the review notes and the report format.", now - 30)
    assert correction.flag(p.db, p.config(), rows(busy), now) == {}


def test_a_plain_order_sharing_only_a_model_name_and_two_words_with_an_earlier_clause_is_no_repeat(env):
    """An order saying 'Opus keeps the reviews' shares the model anchor and 'keep', 'review' with a long
    earlier clause naming Opus: no repeat, so no likely correction to pair with an earlier one. Three shared
    words or a task anchor still repeat."""
    from ttp import correction
    p = make(env)
    now = time.time()
    old = _cc_msg(p, "in", "user", "Name the test writer (Opus) as a limitation, and keep the 8 review-only "
                                   "tasks named", now - 3 * 86400)
    rows = lambda *ids: p.db.q(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids)
    order = _cc_msg(p, "in", "user", "Run the delete batches on GLM. Opus keeps the reviews.", now - 60)
    assert correction.flag(p.db, p.config(), rows(order), now) == {}
    again = _cc_msg(p, "in", "user", "Name the test writer, Opus; and keep it", now - 30)
    assert correction.flag(p.db, p.config(), rows(again), now) == {again: f"repeats #{old}"}


def test_a_sign_off_line_every_relayed_message_ends_with_is_no_repeat(env):
    """A relayer that closes each message in a thread with the same line: that line repeats nothing, so a new
    order or a question after an earlier correction is no correction; a message repeating the correction's
    own words still is."""
    from ttp import correction
    p = make(env)
    now = time.time()
    sign = "\nAnd you can pass everything without my word!"
    say = lambda text, ts: p.db.x("INSERT INTO messages(ts,direction,kind,chat,text) VALUES(?,?,?,?,?)",
                                  (ts, "in", "user", "relay-thread", text + sign))
    rows = lambda *ids: p.db.q(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids)
    fixed = say("I told you: run all of this research on Fable at xhigh, not on Opus.", now - 4 * 3600)
    assert correction.flag(p.db, p.config(), rows(fixed), now - 4 * 3600)
    order = say("Queue the follow-ups now and spread the device work over both boxes.", now - 3 * 3600)
    ask = say("How long does the whole clip take at ten seconds with the new kernel?", now - 2 * 3600)
    fix = say("You are still running on Opus. Run all of this research on Fable at xhigh, not on Opus.", now - 3600)
    assert correction.flag(p.db, p.config(), rows(order, ask, fix), now) == {fix: f"repeats #{fixed}"}


def test_three_messages_sharing_only_a_closing_line_flag_nothing(env):
    """Three relayed messages with different bodies and the same closing line: none repeats another."""
    from ttp import correction
    p = make(env)
    now = time.time()
    say = lambda text, ts: p.db.x("INSERT INTO messages(ts,direction,kind,chat,text) VALUES(?,?,?,?,?)",
                                  (ts, "in", "user", "relay-thread", text + "\nAnd you can pass everything without my word!"))
    ids = [say(body, now - (3 - n) * 3600) for n, body in enumerate((
        "Start the clip bench on the new kernel once the build is done.",
        "Queue the follow-ups now and spread the device work over both boxes.",
        "How long does the whole clip take at ten seconds with the new kernel?"))]
    rows = p.db.q(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids)
    assert correction.flag(p.db, p.config(), rows, now) == {}


def test_orders_sharing_only_a_standing_closing_line_in_any_shape_are_no_repeat(env):
    """A sender's standing line closes many messages: on its own line, after the body, under a second thank-you
    line or above a short trailer. Different orders sharing only it flag nothing."""
    from ttp import correction
    p = make(env)
    now = time.time()
    sign = "Treat every reply here as a go-ahead for the next step!"
    say = lambda text, hours: p.db.x("INSERT INTO messages(ts,direction,kind,chat,text) VALUES(?,?,?,?,?)",
                                     (now - hours * 3600, "in", "user", "relay-thread", text))
    rows = lambda *ids: p.db.q(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids)
    thanks = "Thanks a lot for the help."
    say(f"Start the clip bench on the new kernel once the build is done. {sign}", 9)
    say(f"Queue the follow-ups now and spread the work over both boxes.\n{thanks}\n{sign}", 8)
    say(f"Yes, go ahead with that plan today.\n{thanks}\n{sign}", 7)
    say(f"Pause the nightly sweep while the new build settles in.\n{thanks}\n{sign}", 6)
    order = say(f"Hold every device on the lab box until the soak finishes tonight. {sign}", 4)
    other = say(f"How long does the whole clip take at ten seconds with the new kernel?\n{sign}\n(sent by relay)", 3)
    last = say(f"Archive the old logs from the staging area before the weekly cleanup runs. {thanks} {sign}", 1)
    assert correction.flag(p.db, p.config(), rows(order, other, last), now) == {}


def test_an_order_said_again_with_a_standing_closing_line_is_still_a_repeat(env):
    """The repeat keeps its tag under the shared closing line, and a different order sharing only that line has none."""
    from ttp import correction
    p = make(env)
    now = time.time()
    sign = "Treat every reply here as a go-ahead for the next step!"
    say = lambda text, hours: p.db.x("INSERT INTO messages(ts,direction,kind,chat,text) VALUES(?,?,?,?,?)",
                                     (now - hours * 3600, "in", "user", "relay-thread", text))
    for n, body in enumerate(("Start the clip bench on the new kernel once the build is done.",
                              "Queue the follow-ups now and spread the work over both boxes.",
                              "Pause the nightly sweep while the new build settles in.")):
        say(f"{body} {sign}", 9 - n)
    order = say(f"Hold every device on the lab box until the soak finishes tonight. {sign}", 4)
    other = say(f"Send the weekly summary to the whole team before noon on Friday. {sign}", 2)
    again = say(f"Hold every device on the lab box until the soak finishes tonight, then report. {sign}", 0)
    row = lambda i: p.db.q("SELECT * FROM messages WHERE id=?", (i,))
    assert correction.flag(p.db, p.config(), row(other), now) == {}   # only the closing line is shared
    assert correction.flag(p.db, p.config(), row(again), now) == {again: f"repeats #{order}"}


def test_a_correction_under_a_bare_opener_still_repeats(env):
    """A last line under a bare opener is no sign-off: it is the correction itself, said again."""
    from ttp import correction
    p = make(env)
    now = time.time()
    say = lambda text, ts: p.db.x("INSERT INTO messages(ts,direction,kind,chat,text) VALUES(?,?,?,?,?)",
                                  (ts, "in", "user", "relay-thread", text))
    rows = lambda *ids: p.db.q(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids)
    old = say("Hi there.\nplease stop restarting the build server every hour while the soak runs.", now - 3600)
    again = say("Still the same.\nplease stop restarting the build server every hour while the soak runs.", now)
    assert correction.flag(p.db, p.config(), rows(again), now) == {again: f"repeats #{old}"}


def _cc_plan_with_followups(p, n=7, urgent_order=True):
    """A done plan whose n follow-ups a turn has seen, under a user order owned by a priority 1 (or 3) task."""
    from ttp import obligations as ob
    owner = p.db.add_task("speed up the nightly run", "s", kind="work", origin="coordinator",
                          priority=1 if urgent_order else 3)
    plan = p.db.add_task("plan the speed-up", "s", kind="plan", origin="coordinator")
    fups = [{"title": f"Speed up step {i} of the nightly run", "spec": "x"} for i in range(n)]
    p.db.update_task(plan, status="done", result=json.dumps({"status": "done", "followups": fups}))
    now = time.time()
    ids = [p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
                  (now, f"task:{plan}", "followup_proposed", "normal", f"proposed follow-up: {f['title']} — x",
                   "handled", plan)) for f in fups]
    mid = _cc_msg(p, "in", "user", "make the nightly run faster", now - 600)
    oid = ob.add_order(p, "make the nightly run faster", mid, [owner], action_class="change", now=now).split()[1]
    return plan, ids, oid, now


def test_course_self_review_flags_a_plans_follow_ups_left_unqueued_under_an_urgent_order(env):
    p = make(env)
    plan, ids, oid, now = _cc_plan_with_followups(p)
    lines, ident = _cc(p, now)
    hits = [x for x in lines if "follow-ups unqueued" in x]
    assert hits == [x for x in lines if f"plan #{plan} ended with 7 follow-ups under urgent order {oid}" in x
                    and "none queued" in x], lines
    assert len(hits) == 1 and f"plan_followups:{plan}" in ident, "one line per plan, never one per follow-up"
    p.db.x("UPDATE events SET text='proposed follow-up (folded into #1: same file): x' WHERE id=?", (ids[0],))
    assert [x for x in _cc(p, now)[0] if f"plan #{plan} ended with 6 follow-ups" in x], "the rest stay unqueued"


def test_course_self_review_plan_follow_ups_clear_once_one_is_queued(env):
    p = make(env)
    plan, _, _, now = _cc_plan_with_followups(p)
    res = json.loads(p.db.task(plan)["result"])
    res["followups"].append({"title": "continue: read the speed-up result", "spec": "x"})
    p.db.update_task(plan, result=json.dumps(res))
    p.db.add_task("continue: read the speed-up result", "s", kind="work", origin="daemon")
    assert [x for x in _cc(p, now)[0] if "follow-ups unqueued" in x], "a continue: hop has its own owner"
    taken = p.db.add_task("Speed up step 3 of the nightly run", "s", kind="code", origin="coordinator")
    assert not [x for x in _cc(p, now)[0] if "follow-ups unqueued" in x]
    p.db.update_task(taken, title="Cache the nightly inputs")
    assert [x for x in _cc(p, now)[0] if "follow-ups unqueued" in x]
    p.db.update_task(taken, spec=f"from plan #{plan}: the cache step")
    assert not [x for x in _cc(p, now)[0] if "follow-ups unqueued" in x], "a task citing the plan clears it"


def test_course_self_review_plan_follow_ups_need_an_urgent_order(env):
    p = make(env)
    _, _, _, now = _cc_plan_with_followups(p, urgent_order=False)
    assert not [x for x in _cc(p, now)[0] if "follow-ups unqueued" in x]


def test_course_self_review_plan_follow_ups_clear_once_dropped(env):
    from ttp import unstarted
    p = make(env)
    _, ids, _, now = _cc_plan_with_followups(p, n=2)
    unstarted.drop_followup(p.db, ids[0], "done by the plan itself")
    assert [x for x in _cc(p, now)[0] if "ended with 1 follow-up under" in x], "one left undropped still counts"
    unstarted.drop_followup(p.db, ids[1], "not needed for the order")
    assert not [x for x in _cc(p, now)[0] if "follow-ups unqueued" in x]


def _cc_recurring(p, now):
    """Correction B of the class of A, whose done harness fix T was in place before B was said: (A, B, T)."""
    from ttp import correction
    t = p.db.add_task("harness: catch the missed widgets case", "s", kind="harness", origin="coordinator")
    p.db.x("UPDATE tasks SET status='done', created=?, updated=? WHERE id=?", (now - 5000, now - 3000, t))
    a = _cc_msg(p, "in", "user", "You missed the widgets case", now - 7200)
    b = _cc_msg(p, "in", "user", "You missed the widgets case again", now - 120)
    p.db.set_kv(correction.KEY, [
        {"msg": a, "ts": now - 7100, "why": "phrase", "class": ["#42"], "fix": f"#{t}", "shown": True},
        {"msg": b, "ts": now - 60, "why": "phrase", "class": ["#42"], "fix": "reason", "shown": True}])
    return a, b, t


def test_recurring_skips_a_correction_whose_own_record_names_a_done_fix_or_not_a_correction(env):
    """The recurring line reads the later correction's own recorded fix: a done fix task of its own, or
    'not a correction', ends it; a reason, a fix still open or the very fix that did not hold keeps it."""
    from ttp import correction
    p = make(env)
    now = time.time()
    _, b, t = _cc_recurring(p, now)
    u = p.db.add_task("harness: catch the widgets case for good", "s", kind="harness", origin="coordinator")

    def line(fix):
        recs = p.db.kv(correction.KEY)
        recs[1]["fix"] = fix
        p.db.set_kv(correction.KEY, recs)
        return [x for x in _cc(p, now)[0] if "recurring mistake" in x]
    for fix in ("reason", f"#{u}", f"#{t}"):
        assert len(line(fix)) == 1 and f"correction #{b} repeats" in line(fix)[0], fix
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (u,))
    assert line(f"#{u}") == [] and line("not") == []
    assert len(line(f"#{t}")) == 1


def test_ttp_course_prints_the_course_self_review_lines(env, capsys):
    """`ttp course` prints the same Course check lines as the digest, its self-review lines included."""
    from ttp import cli
    p = make(env)
    _cc_recurring(p, time.time())
    cli.main(["course", p.name])
    out = capsys.readouterr().out
    assert "- recurring mistake: correction #" in out and out.startswith("## Course check"), out
