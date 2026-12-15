# Status claims checked against live state before they reach the user (runtime/ttp/claimcheck.py) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases there).
from __future__ import annotations


def _cc_sent(p, kind="reply"):
    return [m["text"] for m in p.db.q("SELECT text FROM messages WHERE direction='out' AND kind=? ORDER BY id", (kind,))]


def _cc_false_events(p):
    from ttp import claimcheck
    return p.db.q("SELECT * FROM events WHERE kind=? AND status='queued'", (claimcheck.KIND,))


def test_a_false_running_claim_is_sent_as_written_and_wakes_the_coordinator_with_what_is_true(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    tid = p.db.add_task("smoke the model", "s", kind="work", status="queued")
    coord.apply(p, [{"type": "reply", "text": f"Task #{tid} is running since 07:09.", "chat": "c1"}], turn=1)
    (got,) = _cc_sent(p)
    assert got == f"Task #{tid} is running since 07:09.", got
    (ev,) = _cc_false_events(p)
    assert ev["severity"] == "high" and f"#{tid} is queued" in ev["text"] and "chat c1" in ev["text"]
    assert any("claimcheck:" in n for n in p.db.kv(coord.NOTES_KEY, []))
    # 'started' with no run at all, in a notify, is false the same way; the same false claims raise one event.
    coord.apply(p, [{"type": "notify", "text": f"Long runs started on #{tid}."}], turn=2)
    assert _cc_sent(p, "alert")[-1] == f"Long runs started on #{tid}."
    assert len(_cc_false_events(p)) == 2
    for _ in range(2):
        claimcheck.raise_false(p.db, [(f"Long runs started on #{tid}.", f"#{tid} is queued")], "your notify #9")
    assert len(_cc_false_events(p)) == 3
    # True once the task runs: sent as written.
    p.db.x("UPDATE tasks SET status='running' WHERE id=?", (tid,))
    coord.apply(p, [{"type": "reply", "text": f"Task #{tid} is running.", "chat": "c1"}], turn=4)
    assert _cc_sent(p)[-1] == f"Task #{tid} is running."


def test_a_probe_backed_claim_is_sent_as_written_and_a_failing_probe_adds_only_a_footer(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)

    def send(expect, turn):
        acts = [{"type": "reply", "text": "The smoke test is running on the box.", "chat": "c1",
                 "claims": [{"text": "smoke test is running", "expect": expect}]}]
        claimcheck.prerun(p, acts)   # the daemon runs it before the batch, outside its transaction
        coord.apply(p, acts, turn=turn)
        return _cc_sent(p)[-1]

    assert send("true", 1) == "The smoke test is running on the box."
    # A failing probe: the text as written plus one footer line; the false claim is in the event.
    assert send("false", 2) == "The smoke test is running on the box.\n\nUnverified: 1 status claim did not hold"
    (ev,) = _cc_false_events(p)
    assert "its check `false` exited 1" in ev["text"]
    # A probe that cannot answer (75: busy) or outlasts its time is no verdict: counted as not checked.
    assert send("exit 75", 3) == "The smoke test is running on the box.\n\nUnverified: 1 status claim not checked"
    assert len(_cc_false_events(p)) == 1
    # Inside a database transaction no probe runs: a probe never holds the write lock.
    acts = [{"type": "reply", "text": "x is running.", "claims": [{"text": "x running", "expect": "true"}]}]
    with p.db.tx():
        claimcheck.prerun(p, acts)
    assert "_rc" not in acts[0]["claims"][0]


def test_an_unbacked_claim_is_sent_as_written_and_counted_unverified(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    text = "Hi. The model is running since 07:09. Smoke deployed to the box!\nNext I'll look at the logs."
    coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=1)
    assert _cc_sent(p)[-1] == text
    assert claimcheck.check(p, text) == (text, [], 2)
    assert not _cc_false_events(p)


def test_a_cap_raised_claim_is_judged_against_the_live_config_and_sent_as_written(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    p.set_config("budget.daily_usd", 100)
    for turn, text in enumerate(("Raised the daily cap to $500.", "budget.daily_usd is set to 500 now."), 1):
        coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=turn)
        assert _cc_sent(p)[-1] == text, _cc_sent(p)[-1]
        assert claimcheck.check(p, text)[1] == [(text, "budget.daily_usd is 100")]
        assert len(_cc_false_events(p)) == turn
    p.set_config("budget.daily_usd", 500)
    coord.apply(p, [{"type": "reply", "text": "Raised the daily cap to $500.", "chat": "c1"}], turn=3)
    assert _cc_sent(p)[-1] == "Raised the daily cap to $500."


def test_plans_conditions_negations_and_questions_are_not_claims(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    for text in ("I'll start the smoke run now.", "I’ll have it running by 15:00.", "Once it is running I will tell you.",
                 "It will be deployed after review.", "The box has not restarted.", "Is the smoke running?",
                 "The test set is large.", "Run `ps aux | grep running` to see.", "Going to start it next.",
                 "We plan to get it deployed today."):
        assert claimcheck.detect(text) == [], text
        coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=1)
        assert _cc_sent(p)[-1] == text
    for text in ("Long runs started.", "The flag is set to true.", "Restarted the broker.", "It landed at 10:00."):
        assert claimcheck.detect(text) == [text], text


def test_a_worker_notify_claim_is_judged_against_the_records_and_relayed_as_written(env):
    from ttp import claimcheck, daemon
    p = make(env)
    tid = p.db.add_task("smoke", "s", kind="work", status="running")
    other = p.db.add_task("other", "s", kind="work", status="queued")
    run_dir = env["tmp"] / "ccrun"
    run_dir.mkdir()
    (run_dir / daemon.NOTIFY_FILE).write_text(
        json.dumps({"ts": time.time(), "severity": "low", "text": f"#{other} is running too."}) + "\n"
        + json.dumps({"ts": time.time(), "severity": "low", "text": "Smoke running on the box."}) + "\n")
    with p.db.tx():
        daemon.relay_worker_notifies(p, p.db.task(tid), run_dir, {"status": "done"})
    got = _cc_sent(p, "alert")
    assert got == [f"#{tid} smoke: #{other} is running too.", f"#{tid} Smoke running on the box."], got
    (ev,) = _cc_false_events(p)
    assert f"#{tid}'s `ttp notify`" in ev["text"] and f"#{other} is queued" in ev["text"]


def test_a_hand_off_claiming_a_live_state_without_evidence_reads_unverified(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    assert claimcheck.handoff_mark({"summary": "Smoke running on the box since 07:09."})
    for res in ({"summary": "Smoke running on the box; log at /tmp/run/smoke.log."},
                {"summary": "Smoke running on the box.", "artifacts": ["results/smoke.out"]},
                {"summary": "Wrote the docs and the tests."}, {"summary": "I will start it next run."}):
        assert claimcheck.handoff_mark(res) == "", res
    tid = p.db.add_task("smoke", "s", kind="work", status="done")
    p.db.x("UPDATE tasks SET result=?, updated=? WHERE id=?",
           (json.dumps({"status": "done", "summary": "Smoke started on the box."}), time.time(), tid))
    digest = coord.digest(p, {}, [], [])
    line = next(ln for ln in digest.splitlines() if ln.startswith(f"- #{tid} "))
    assert "unverified: claims a live state, cites no command output" in line, line


def test_each_task_and_run_is_judged_by_the_claim_of_its_own_clause(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    done = p.db.add_task("a", "s", kind="work", status="done")
    run = p.db.add_task("b", "s", kind="work", status="running")
    queued = p.db.add_task("c", "s", kind="work", status="queued")
    for turn, text in enumerate((f"#{done} landed and #{run} is running.", f"#{run} is running, #{done} finished.",
                                 f"#{done}, #{done} and #{done} landed.", f"#{run} is running but #{queued} will be "
                                 f"started later."), 1):
        coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=turn)
        assert _cc_sent(p)[-1] == text, _cc_sent(p)[-1]
        assert claimcheck.check(p, text) == (text, [], 0), text
    assert not _cc_false_events(p)
    # One false part: only its task is named; the text still goes as written.
    text = f"#{done} landed and #{queued} is running."
    coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=9)
    assert _cc_sent(p)[-1] == text, _cc_sent(p)[-1]
    assert claimcheck.check(p, text) == (text, [(text, f"#{queued} is queued")], 0)
    # Bound to no one claim (a verbless clause with other words, two claims): unverified, never false.
    text = f"#{queued} on the box, #{run} is running and #{done} landed."
    coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=10)
    assert _cc_sent(p)[-1] == text, _cc_sent(p)
    assert claimcheck.check(p, text) == (text, [], 1)
    assert len(_cc_false_events(p)) == 1


def test_a_parenthesised_id_citation_does_not_borrow_the_next_clauses_verb(env):
    from ttp import claimcheck
    p = make(env)
    p.db.x("INSERT INTO tasks(id,title,spec,kind,status) VALUES(11029,'t','s','code','done')")
    text = ("Live since version 0.2.1944 ([ffee361](https://github.com/tenstorrent/skills/commit/"
            "ffee3617fd56595de27660aaac9d58e82ed2bba8), task #11029), running here now as 0.2.1945.")
    assert claimcheck._bound(text) == []
    assert claimcheck.check(p, text)[1] == []
    # Real id lists, with or without parentheses around their own claim, still bind normally.
    assert claimcheck._bound("#1, #2 and #3 landed") == [("task", n, "done") for n in (1, 2, 3)]
    assert claimcheck._bound("(task #1 and task #2 are running)") == [("task", n, "run") for n in (1, 2)]
    # An earlier verb elsewhere in the span, even in a link, is not this id's own claim.
    assert claimcheck._bound("Released (#1 landed, task #2), running.") == [("task", 1, "done")]
    assert claimcheck._bound("Live ([ffee](https://example.test/done), task #1), running.") == []
    assert claimcheck._bound("(runs started on #1), running.") == [("task", 1, "start")]


def test_an_ended_run_started_and_a_worker_notify_on_its_own_run_are_not_false(env):
    from ttp import claimcheck, coordinator as coord, daemon
    p = make(env)
    tid = p.db.add_task("smoke", "s", kind="work", status="done")
    p.db.x("INSERT INTO runs(id,task,role,status) VALUES(4321,?,'worker','done')", (tid,))
    text = "Run 4321 started at 13:00 and passed."
    coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=1)
    assert _cc_sent(p)[-1] == text, _cc_sent(p)
    coord.apply(p, [{"type": "reply", "text": "Run 4321 is running.", "chat": "c1"}], turn=2)
    assert _cc_sent(p)[-1] == "Run 4321 is running.", _cc_sent(p)
    assert len(_cc_false_events(p)) == 1 and "run 4321 is done" in _cc_false_events(p)[0]["text"]
    # Relayed when the run has ended: the worker's own task and run were running when it wrote this.
    run_dir = env["tmp"] / "4321"
    run_dir.mkdir()
    (run_dir / daemon.NOTIFY_FILE).write_text(
        json.dumps({"ts": time.time(), "severity": "low", "text": f"#{tid} is running the smoke in run 4321."}) + "\n")
    with p.db.tx():
        daemon.relay_worker_notifies(p, p.db.task(tid), run_dir, {"status": "done"})
    got = _cc_sent(p, "alert")
    assert got[-1].endswith(f"#{tid} is running the smoke in run 4321."), got
    assert len(_cc_false_events(p)) == 1   # still the one from the reply above


def test_an_id_after_the_claim_verb_or_a_hedge_in_its_clause_is_not_judged_as_its_subject(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    done = p.db.add_task("a", "s", kind="work", status="done")
    run = p.db.add_task("b", "s", kind="work", status="running")
    p.db.x("INSERT INTO runs(id,task,role,status) VALUES(777,?,'worker','done')", (done,))
    for turn, text in enumerate((f"#{run} is running the review of #{done}.", f"#{run} is running checks from run 777.",
                                 f"#{run} restarted after #{done} landed.", f"After #{done} landed, #{run} restarted.",
                                 f"#{done} and run 777 finished, #{run} is running."), 1):
        coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=turn)
        assert _cc_sent(p)[-1] == text, _cc_sent(p)[-1]
    assert not _cc_false_events(p)
    text = f"#{run} is running and #{done} is running."
    coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=9)
    assert _cc_sent(p)[-1] == text, _cc_sent(p)[-1]
    assert claimcheck.check(p, text)[1] == [(text, f"#{done} is done")]
    assert len(_cc_false_events(p)) == 1


def test_an_id_after_the_verb_with_a_noun_subject_is_never_false_but_a_start_on_a_task_that_never_ran_is(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    done = p.db.add_task("a", "s", kind="code", status="done")
    p.db.x("INSERT INTO runs(task,role,status) VALUES(?,'worker','done')", (done,))
    texts = (f"A review is running for #{done}.", f"Checks are running on #{done}.",
             f"Tests passed on #{done}.", f"A worker restarted on #{done}.", f"A review started for #{done}.")
    for turn, text in enumerate(texts, 1):
        coord.apply(p, [{"type": "reply", "text": text, "chat": "c1"}], turn=turn)
        assert _cc_sent(p)[-1] == text, _cc_sent(p)[-1]
        assert claimcheck.check(p, text)[1] == [], text
    assert not _cc_false_events(p)
    # The one exception: a start on a task that never ran stays false.
    never = p.db.add_task("b", "s", kind="work", status="queued")
    coord.apply(p, [{"type": "reply", "text": f"Long runs started on #{never}.", "chat": "c1"}], turn=9)
    assert _cc_sent(p)[-1] == f"Long runs started on #{never}.", _cc_sent(p)[-1]
    assert f"#{never} is queued" in _cc_false_events(p)[0]["text"]
    assert len(_cc_false_events(p)) == 1


def test_a_pgrep_f_probe_never_matches_the_shell_running_it(env):
    """`! pgrep -f <pattern>` run as `sh -c '<probe>'` matched its own shell, whose command line carries
    the pattern: a claim that a process was gone failed while none ran. Every probe runner passes the
    text through the environment instead (probespawn.hidden), and a live process still matches."""
    import os
    import shutil
    import subprocess
    import time
    import uuid
    import pytest
    from ttp import claimcheck, ends, looks, probespawn, schedrun
    if not shutil.which("pgrep"):
        pytest.skip("no pgrep here")
    p = make(env)
    tok = "ttp-probe-" + uuid.uuid4().hex   # built at run time: no command line above this test carries it
    gone = f"! pgrep -f {tok} >/dev/null"

    def answers():
        # One probe at a time: two concurrent `pgrep -f <token>` processes would match each other.
        acts = [{"type": "reply", "text": "x is gone.", "claims": [{"text": "x gone", "expect": gone}]}]
        claimcheck.prerun(p, acts)
        pend = probespawn.Pending(gone, cwd=str(p.root), env=None, stdout=False)
        pend.started.wait(10)
        pended = pend.wait(10)
        looked = looks.screen(p.db, p.root, [{"id": "l1", "at": time.time() - 1, "text": "t", "check": gone}],
                              time.time())
        return [acts[0]["claims"][0]["_rc"], pended, ends.probe_once(p, gone, 10)[0],
                schedrun.run_group(gone, cwd=str(p.root), timeout=10, env=None).returncode, 0 if not looked else 1]

    assert answers() == [0, 0, 0, 0, 0]
    live = subprocess.Popen(["sh", "-c", "sleep 30", tok], start_new_session=True)
    try:
        assert answers() == [1, 1, 1, 1, 1]
    finally:
        live.kill()
        live.wait()
    # Nothing a probe starts inherits its text, and a probe's own exit code still comes through.
    got = schedrun.run_group(f"env | grep -c {probespawn.PROBE_ENV}= ; exit 7", cwd=str(p.root), timeout=10, env=None)
    assert (got.returncode, got.stdout.strip()) == (7, "0")
    assert os.environ.get(probespawn.PROBE_ENV) is None


def test_a_cant_reach_claim_is_judged_by_each_machines_last_ssh_probe_and_sent_as_written(env):
    """Upstream note 9c67e8613069a76c: a coordinator repeated an untested 'workers can't reach these boxes'
    note and every box answered when probed. The reach record (reach.py) keeps each listed machine's last
    `ssh <alias> true` answer and time; a reply saying a machine cannot be reached is false when it answered
    within ssh.reach_fresh_min, unverified with no probe that fresh, and true when it failed one. The text always goes as written."""
    from ttp import claimcheck, coordinator as coord, machines, reach
    p = make(env)
    now = time.time()
    for h in ("box-a", "box-b", "box-c"):
        machines.add(h, hostname=f"{h}.example" if h == "box-c" else None)
    reach.record({"box-a": True, "box-b": False, "box-c": "agent", "not-listed": True}, now - 60)
    st = reach.read()
    assert st["box-a"]["ok"] is True and st["box-b"]["ok"] is False and set(st) == {"box-a", "box-b"}
    reach.record({"box-a": False}, now - 600)   # an older answer never overwrites a newer one
    assert reach.read()["box-a"]["ok"] is True
    text = "Workers can't reach box-a or box-b."
    got, false, unv = claimcheck.check(p, text, now=now)
    assert got == text and len(false) == 1 and false[0][1].startswith("box-a answered ssh at ") and not unv, (got, false)
    assert claimcheck.check(p, "box-b is unreachable.", now=now) == ("box-b is unreachable.", [], 0)
    # No probe of it (the agent answer was never kept), no machine named, or a probe past the window: unverified.
    for text in ("box-c.example is not reachable.", "The boxes are unreachable.", "box-a cannot be reached."):
        at = now + 31 * 60 if text.startswith("box-a") else now
        got, false, unv = claimcheck.check(p, text, now=at)
        assert got == text and unv == 1 and not false, (text, got)
    # A setting widens the window; a question, a condition, code and a probe that held stay as written.
    p.set_config("ssh.reach_fresh_min", 60)
    assert claimcheck.check(p, "box-a cannot be reached.", now=now + 40 * 60)[1], "40 min old is fresh under 60"
    assert claimcheck.check(p, "box-a can't be reached.", now=now)[1]
    for text in ("Can workers not reach box-a?", "If box-a is unreachable, retry later.", "Ran `ssh box-a || echo unreachable`.",
                 "While box-a can't be reached, the watcher keeps checking.", "Whenever box-a is unreachable, it retries.",
                 "During an outage box-a can't be reached.", "If the host is down, the watcher alerts after 5 minutes."):
        assert claimcheck.check(p, text, now=now) == (text, [], 0), text
    # The new words are scoped to the reach check: other claims after them stay checked.
    assert claimcheck._verbs("While you slept I restarted the daemon.")
    claims = [{"text": "box-a is unreachable", "expect": "true", "_rc": 0}]
    assert claimcheck.check(p, "box-a is unreachable.", claims, now=now)[1] == []
    # A status verb and a reach phrase in one sentence: the false one wins.
    tid = p.db.add_task("t", "s", kind="work", status="running")
    got, false, _ = claimcheck.check(p, f"Task #{tid} is running but box-a is unreachable.", now=now)
    assert got == f"Task #{tid} is running but box-a is unreachable." and "box-a answered ssh" in false[0][1]
    # Through apply: the reply goes as written and the coordinator gets the high claim_false event.
    coord.apply(p, [{"type": "reply", "text": "Workers can't reach box-a.", "chat": "c1"}], turn=1)
    assert _cc_sent(p)[-1] == "Workers can't reach box-a." and _cc_false_events(p)


def test_a_reach_claim_seen_from_another_host_never_tests_that_host_as_a_target(env):
    """Upstream note eebc378fb8d5a9c6: 'From box-a, box-b is unreachable' was marked false because box-a,
    the claim's source, answered this host's probe. The record holds probes from this host only: a claim
    seen from another host is left unverified, never judged on its source or its targets."""
    from ttp import claimcheck, machines, reach
    p = make(env)
    now = time.time()
    for h in ("box-a", "box-b"):
        machines.add(h)
    reach.record({"box-a": True, "box-b": True}, now - 60)
    for text in ("From box-a, box-b is unreachable.", "box-b can't be reached from box-a.",
                 "From the laptop, box-b is unreachable."):
        got, false, unv = claimcheck.check(p, text, now=now)
        assert not false and unv == 1, (text, got, false)
    _, false, _ = claimcheck.check(p, "box-b is unreachable from here.", now=now)
    assert false, "reach from this host is still judged"


def test_a_x_cannot_reach_y_claim_is_judged_by_the_target_never_by_the_source(env, monkeypatch):
    """Upstream note 28a36eb48e4dd603: 'host-a cannot reach any of the five boxes' (host-a being this host)
    was marked false because host-a answered ssh. The source's own answer says nothing of the targets: only
    the targets named after the verb are judged, a source that is another listed host leaves it unverified,
    and the plain 'B is unreachable' form is judged as before."""
    from ttp import claimcheck, machines, reach
    p = make(env)
    now = time.time()
    monkeypatch.setenv("TTP_HOST", "host-a")
    for h in ("host-a", "host-b", "host-c"):
        machines.add(h)
    reach.record({"host-a": True, "host-b": False, "host-c": True}, now - 60)
    # Source is this host and answered; its targets are not listed: not false.
    _, false, unv = claimcheck.check(p, "Since 14:48 host-a cannot reach any of the five boxes.", now=now)
    assert not false and unv == 1
    # Source is this host; the listed target failed its probe: the claim holds. A target that answered refutes it.
    assert claimcheck.check(p, "host-a cannot reach host-b.", now=now)[1:] == ([], 0)
    assert claimcheck.check(p, "host-a can't reach host-c.", now=now)[1]
    # Source is another listed host (down or up): never judged by this host's probes.
    for text in ("host-b cannot reach host-c.", "host-c cannot reach host-b."):
        _, false, unv = claimcheck.check(p, text, now=now)
        assert not false and unv == 1, text
    assert claimcheck.check(p, "host-c is unreachable.", now=now)[1], "the plain form still flags"
    # 'A has no route to B' is the same claim: this host's own answer never refutes it, B's does, and a
    # target that is not a listed machine (or no fresh probe of it) leaves it unverified.
    for text in ("The bridge is down, so host-a has no route to host-b.", "host-b is unreachable from host-a.",
                 "There is no route from host-a to host-b."):
        assert claimcheck.check(p, text, now=now)[1:] == ([], 0), text
    for text in ("host-a has no route to host-c.", "host-c is unreachable from host-a.", "No route from host-a to host-c."):
        assert claimcheck.check(p, text, now=now)[1], text
    for text in ("The bridge is down, so host-a has no route to the lab or the cluster.", "host-c has no route to host-b.",
                 "No route from host-c to host-b."):
        _, false, unv = claimcheck.check(p, text, now=now)
        assert not false and unv == 1, text


def test_the_digest_shows_each_machines_reach_and_the_daemon_probes_due_machines(env, monkeypatch):
    from ttp import coordinator as coord, daemon as dm, machines, netwait, reach
    p = make(env)
    now = time.time()
    for h in ("box-a", "box-b", "box-old"):
        machines.add(h, tags="retired" if h == "box-old" else None)
    assert reach.due(now) == ["box-a", "box-b"]
    reach.record({"box-a": True}, now - 60)
    assert reach.due(now) == ["box-b"] and reach.due(now + 1200) == ["box-a", "box-b"]
    lines = reach.digest_lines(p, now)
    assert lines[0].startswith("- box-a: answered ssh at ") and lines[1] == "- box-b: never probed"
    assert len(lines) == 2, "a retired machine is left out"
    d = coord.digest(p, {}, [], [])
    assert "## Machine reach" in d and "- box-a: answered ssh at " in d
    # The daemon's step probes only the due machines, in a thread, with a harmless `true`.
    asked = []
    monkeypatch.setattr(netwait, "reach", lambda names, env=None, details=None: asked.append(list(names)) or {n: False for n in names})
    monkeypatch.setenv("TTP_TEST_REACH", "1")
    d = dm.Daemon(p.base)
    d.check_reach()
    d._reach.join(5)
    assert asked == [["box-b"]] and reach.read()["box-b"]["ok"] is False
    d.check_reach()
    assert d._reach is None or not d._reach.is_alive() and asked == [["box-b"]]
    # The daemon's own probe of a waiting task's host is kept too.
    d._host_up.clear()
    monkeypatch.setattr(netwait, "reach", lambda names, env=None, details=None: {n: True for n in names})
    d._check_hosts(["box-b"], time.time())
    assert reach.read()["box-b"]["ok"] is True


def test_a_failed_reach_probe_keeps_its_exit_code_seconds_and_redacted_stderr_end_and_the_digest_shows_them(env, tmp_path):
    import os
    from ttp import machines, netwait, reach
    p = make(env)
    now = time.time()
    machines.add("box-a")
    machines.add("box-b")
    # netwait.answers fills the detail from ssh itself (a stub on PATH).
    fake = tmp_path / "fbin"
    fake.mkdir()
    (fake / "ssh").write_text("#!/bin/sh\necho 'ssh: connect to host box-a port 22: No route to host' >&2\nexit 255\n")
    (fake / "ssh").chmod(0o755)
    detail = {}
    assert netwait.answers("box-a", {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}, detail) is False
    assert detail["rc"] == 255 and detail["s"] >= 0 and "No route to host" in detail["err"]
    kind = "OPENSSH " + "PRIVATE KEY"   # built here, so no key shape sits in the file
    key = f"-----BEGIN {kind}-----\nabc\n-----END {kind}-----"
    long = key + " x" * 400 + " the end"
    reach.record({"box-a": False, "box-b": True}, now - 60,
                 {"box-a": {"rc": 255, "s": 10.04, "err": long}, "box-b": {"rc": 0, "s": 0.3, "err": ""}})
    a, b = reach.read()["box-a"], reach.read()["box-b"]
    assert a["rc"] == 255 and a["s"] == 10.0 and len(a["err"]) <= reach.ERR_CHARS and a["err"].endswith("x the end")
    assert "PRIVATE KEY" not in a["err"] and b == {"ok": True, "ts": now - 60, "rc": 0, "s": 0.3}
    reach.record({"box-a": False}, now - 30, {"box-a": {"rc": 255, "s": 1.2, "err": key + "\nNo route to host\n"}})
    assert "PRIVATE KEY" not in reach.read()["box-a"]["err"] and "abc" not in reach.read()["box-a"]["err"]
    lines = reach.digest_lines(p, now)
    assert lines[0].startswith("- box-a: no answer to ssh at ") and lines[0].endswith("(exit 255 after 1.2s: [private key redacted] No route to host)"), lines
    assert lines[1].startswith("- box-b: answered ssh at ") and "exit" not in lines[1]
    reach.record({"box-a": False}, now, {"box-a": {"rc": None, "s": 30, "err": "no answer, ssh stopped"}})
    assert reach.digest_lines(p, now)[0].endswith("(no exit (stopped) after 30.0s: no answer, ssh stopped)")


def test_machine_reach_distinguishes_forward_refusal_banner_silence_and_auth_failure(env):
    from ttp import machines, reach
    p = make(env)
    now = time.time()
    machines.add("box-a")
    refused = ("ssh box-a: route (bridge or tunnel) down: the loopback forward refused the connection; "
               "no host-limit backoff")
    silent = ("Connection timed out during banner exchange\nssh box-a: no ssh banner through the forward: "
              "the far host's ssh or the forward's far side does not answer; cannot tell which from here; "
              "no host-limit backoff")
    for err, expected in ((refused, refused),
                          (silent, "no ssh banner through the forward: the far host's ssh or the forward's far side "
                                   "does not answer; cannot tell which from here"),
                          ("box-a: Permission denied (publickey).", "box-a: Permission denied (publickey).")):
        reach.record({"box-a": False}, now, {"box-a": {"rc": 255, "s": 1.0, "err": err}})
        line = reach.digest_lines(p, now)[0]
        assert line.endswith(f"(exit 255 after 1.0s: {expected})"), line
        if err == silent:
            assert "down" not in line and "reconnect" not in line


def test_a_reach_probe_that_failed_only_on_name_lookup_shows_not_tested_and_never_backs_a_down_claim(env):
    """ssh's 'Could not resolve hostname' means the machine was never tried: its digest line says it was not
    tested by ssh name, and a claim that it cannot be reached stays unverified, never true; a probe that
    reached ssh and got no answer still backs it."""
    from ttp import machines, reach
    p = make(env)
    now = time.time()
    machines.add("box-a")
    machines.add("box-b")
    reach.record({"box-a": False, "box-b": False}, now - 60,
                 {"box-a": {"rc": 255, "s": 0.1, "err": "ssh: Could not resolve hostname box-a: Name or service not known"},
                  "box-b": {"rc": 255, "s": 10.0, "err": "ssh: connect to host box-b port 22: No route to host"}})
    st = reach.read()
    assert st["box-a"]["lookup"] is True and "lookup" not in st["box-b"]
    a, b = reach.digest_lines(p, now)
    assert a.startswith("- box-a: not tested by ssh name (name lookup failed) at ") and "no answer" not in a, a
    assert b.startswith("- box-b: no answer to ssh at "), b
    verdict, why = reach.judge(p, "box-a is unreachable.", now)
    assert verdict == "unverified" and "name lookup failed" in why, why
    assert reach.judge(p, "box-a and box-b are unreachable.", now)[0] == "unverified"
    assert reach.judge(p, "box-b is unreachable.", now)[0] == "ok"


@pytest.mark.parametrize("kind", ["hold", "outage", "pause"])
def test_the_reach_probe_makes_no_ssh_to_a_held_or_out_machine_and_shows_it_held(env, monkeypatch, kind):
    """A machine held for every project, paused for every project, or out whole, is never probed and shows held, not probed; a partial outage (its
    covers) is still probed; other machines are untouched; once it ends it is probed again."""
    from ttp import daemon as dm, fleethold, machine_ledger as ml, machines, netwait, reach, shared
    p = make(env)
    now = time.time()
    for h in ("box-a", "box-b"):
        machines.add(h)
    if kind == "hold":
        fleethold.set_hold("box-a", "lent to another team", "user", p.name, now=now)
    elif kind == "pause":
        shared.update_pause("box-a", lambda was: {"reason": "lent to another team", "by": "user"})
    else:
        ml.set_outage("box-b", "fan swap", p.name, "10d", covers="device", now=now)   # partial: still probed
        ml.set_outage("box-a", "lent to another team", p.name, "10d", now=now)
    assert reach.due(now) == ["box-b"]
    lines = reach.digest_lines(p, now)
    assert lines[0].startswith("- box-a: held, not probed (") and "lent to another team" in lines[0]
    assert lines[1] == "- box-b: never probed"
    asked = []
    monkeypatch.setattr(netwait, "reach", lambda names, env=None, details=None: asked.append(list(names)) or {n: True for n in names})
    monkeypatch.setenv("TTP_TEST_REACH", "1")
    d = dm.Daemon(p.base)
    d.check_reach()
    d._reach.join(5)
    assert asked == [["box-b"]], "no ssh goes to the held machine"
    {"hold": lambda: fleethold.lift("box-a", True, "test"), "pause": lambda: shared.update_pause("box-a", lambda was: None),
     "outage": lambda: ml.clear_outage("box-a")}[kind]()
    assert reach.due(now) == ["box-a"] and reach.digest_lines(p, now)[0] == "- box-a: never probed"




def _stub_ssh(env, tmp_path, monkeypatch):
    """A fake ssh first on PATH that logs each call; returns the log path."""
    log, bindir = tmp_path / "ssh.log", tmp_path / "stubbin"
    bindir.mkdir()
    (bindir / "ssh").write_text(f"#!/bin/sh\necho \"$@\" >> {log}\nexit 0\n")
    (bindir / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return log


def test_a_machine_with_a_reach_cmd_is_probed_by_that_command_and_never_by_ssh(env, tmp_path, monkeypatch):
    from ttp import machines, reach
    p = make(env)
    log = _stub_ssh(env, tmp_path, monkeypatch)
    for h in ("box-a", "box-b"):
        machines.add(h)
    p.set_config("ssh.reach_cmd", {"box-a": "exit 0", "box-b": "exit 3"})
    via = reach.cmds(p)
    assert {a: c.split(" && ", 1)[1] for a, c in via.items()} == {"box-a": "exit 0", "box-b": "exit 3"}
    reach.probe(["box-a", "box-b"], None, via)
    assert {a: r["ok"] for a, r in reach.read().items()} == {"box-a": True, "box-b": False}
    assert not log.exists(), "the stub ssh was never called"
    reach.probe(["box-a"], None, {})   # with no command for it, the ssh probe runs
    assert log.exists()
    (p.root / "probe.sh").write_text("exit 0\n")   # a relative path resolves from the project root, not the daemon's cwd
    p.set_config("ssh.reach_cmd", {"box-a": "sh probe.sh"})
    monkeypatch.chdir(tmp_path)
    reach.probe(["box-a"], None, reach.cmds(p))
    assert reach.read()["box-a"]["ok"] is True
    # The daemon's own check of a waiting task's host honours the command too, and records its answer.
    from ttp import daemon as dm, netwait
    monkeypatch.setattr(netwait, "reach", lambda names, env=None, details=None: {n: True for n in names})
    p.set_config("ssh.reach_cmd", {"box-a": "exit 3"})
    d = dm.Daemon(p.base)
    d._check_hosts(["box-a", "user@box-a"], time.time() + 1)
    assert d._host_up["box-a"][0] is False and reach.read()["box-a"]["ok"] is False
    assert d._host_up["user@box-a"][0] is False   # the user@ form uses its alias's command too
    t0 = time.monotonic()   # the commands run at once: the daemon's loop waits out one, not one each
    assert reach.probe(["box-a", "box-b"], None, {"box-a": "sleep 1", "box-b": "sleep 1"}) == {"box-a": True, "box-b": True}
    assert time.monotonic() - t0 < 1.9


def test_a_machine_backing_off_after_a_refused_start_is_not_probed_and_reads_as_backing_off(env, tmp_path, monkeypatch):
    from ttp import daemon as dm, machines, project, reach
    from ttp import netwait
    p = make(env)
    asked = []
    monkeypatch.setattr(netwait, "reach", lambda names, env=None, details=None: asked.append(list(names)) or {n: True for n in names})
    for h in ("box-a", "box-b"):
        machines.add(h)
    now = time.time()
    (project.HOME_DIR / "ssh-backoff").mkdir(parents=True)
    (project.HOME_DIR / "ssh-backoff" / "box-a").write_text(f"{int(now) + 600} 120\n")
    assert reach.due(now) == ["box-b"]
    line = reach.digest_lines(p, now)[0]
    assert line.startswith("- box-a: backing off until ") and "no answer" not in line and "down" not in line
    monkeypatch.setenv("TTP_TEST_REACH", "1")
    d = dm.Daemon(p.base)
    for tick in range(3):   # three probe ticks, one machine in backoff
        (project.HOME_DIR / reach.STATE).unlink(missing_ok=True)   # box-b is due again
        d._reach = None
        d.check_reach()
        d._reach.join(5)
        assert set(reach.read()) == {"box-b"}
    assert asked == [["box-b"]] * 3, "no ssh went to the machine in backoff"
    # Once the backoff ends the machine is probed again (the record only holds the step).
    assert reach.due(now + 601) == ["box-a"] and reach.digest_lines(p, now + 601)[0] == "- box-a: never probed"


@pytest.mark.parametrize("block", [
    "---\nThe smoke test is running on the box.\n---",
    "```\nThe smoke test is running on the box.\n```",
    "> The smoke test is running on the box.",
])
def test_a_claim_in_a_block_meant_for_posting_is_judged_and_the_text_sent_as_written(env, block):
    from ttp import claimcheck
    p = make(env)
    text = f"Draft for the channel:\n{block}\nThe model is running since 07:09."
    got, false, unverified = claimcheck.check(p, text)
    assert got == text and unverified == 2 and not false, got
    tid = p.db.add_task("smoke the model", "s", kind="work", status="queued")
    quoted = f"---\nTask #{tid} is running now.\n---"
    got, false, _ = claimcheck.check(p, f"{quoted}\nThat is all.")
    assert got == f"{quoted}\nThat is all."
    assert false == [(f"Task #{tid} is running now.", f"#{tid} is queued")]


def test_a_claim_whose_probe_passes_is_never_marked_though_the_daemon_did_not_run_it_first(env):
    from ttp import claimcheck, coordinator as coord
    p = make(env)
    acts = [{"type": "reply", "text": "The smoke test is running on the box.", "chat": "c1",
             "claims": [{"text": "smoke test running", "expect": "true"}]}]
    coord.apply(p, acts, turn=1)   # no prerun: a replayed batch, a worker notify
    assert _cc_sent(p)[-1] == "The smoke test is running on the box."
    # A sentence stating the claim shorter than its text still finds it.
    claims = [{"text": "the smoke test is running on the box since this morning", "expect": "true"}]
    assert claimcheck.check(p, "Smoke test running on the box.", claims)[0] == "Smoke test running on the box."


def test_a_rewritten_probe_that_cannot_tell_falls_back_to_the_probe_as_written(env, monkeypatch):
    from ttp import claimcheck, landed
    p = make(env)
    monkeypatch.setattr(landed, "probe_command", lambda expect, proj: "exit 2")   # 'ttp landed': CANNOT
    claims = [{"text": "fix landed on the branch", "expect": "true"}]
    claimcheck.prerun(p, [{"type": "reply", "text": "x", "claims": claims}])
    assert claims[0]["_rc"] == 0
    claims = [{"text": "fix landed on the branch", "expect": "false"}]
    claimcheck.prerun(p, [{"type": "reply", "text": "x", "claims": claims}])
    assert claims[0]["_rc"] == 2   # neither passes: the rewrite's answer stands


def _cc_detached_job(p, tid):
    """A run of task tid whose detached.json lists one job recorded running, and a child process holding
    that job's lock as a live `ttp detach` driver does. Returns (child, rc)."""
    import json
    import subprocess
    import sys
    import time
    from ttp import locks, runner
    run_dir = p.runs / f"job-{tid}"
    run_dir.mkdir(parents=True, exist_ok=True)
    p.db.x("INSERT INTO runs(task,role,provider,started,status,dir) VALUES(?,?,?,?,?,?)",
           (tid, "worker", "fake", time.time() - 60, "ok", str(run_dir)))
    rc = run_dir / "soak.rc"
    hold = "import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); " \
           "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)"
    child = subprocess.Popen([sys.executable, "-c", hold, str(locks.job_lock(rc))], stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "held"
    (run_dir / "detached.json").write_text(json.dumps([{
        "rc": str(rc), "name": "soak", "pid": child.pid, "pid_start": locks.start_time(child.pid),
        "boot": runner.boot_id(), "status": "running", "started": time.time() - 30, "task": tid}]))
    return child, rc


def test_a_task_handed_off_blocked_while_its_detached_jobs_run_reads_as_working(env):
    """A running claim about a task handed off blocked holds while its own detached job lives, and the
    digest row says it is working; once the job is gone, the claim is false again."""
    from ttp import coordinator as coord
    p = make(env)
    tid = p.db.add_task("soak the box", "s", kind="work", status="blocked", blocked_reason="waits on its soak")
    child, _ = _cc_detached_job(p, tid)
    try:
        coord.apply(p, [{"type": "reply", "text": f"Task #{tid} is running on the box.", "chat": "c1"}], turn=1)
        assert _cc_sent(p)[-1] == f"Task #{tid} is running on the box." and not _cc_false_events(p)
        coord.apply(p, [{"type": "reply", "text": f"Task #{tid} is stopped.", "chat": "c1"}], turn=1)
        (ev,) = _cc_false_events(p)
        assert f"#{tid} is blocked, its detached jobs still running" in ev["text"], ev["text"]
        p.db.x("DELETE FROM events")
        q = p.db.add_task("soak the other box", "s", kind="work", status="queued",
                          labels=["start_when:test -e soak.done", "start_why:the soak ends"])
        p.db.x("UPDATE runs SET task=? WHERE task=?", (q, tid))
        (row,) = [x for x in coord.digest(p, {}, [], []).splitlines() if x.startswith(f"- #{q} |")]
        assert "| queued (working: 1 detached job running; " in row, row
        p.db.x("UPDATE runs SET task=? WHERE task=?", (tid, q))
        (row,) = [x for x in coord.digest(p, {}, [], []).splitlines() if x.startswith(f"- #{tid} |")]
        assert "| blocked (working: 1 detached job running) |" in row, row
    finally:
        child.kill()
        child.wait()
    coord.apply(p, [{"type": "reply", "text": f"Task #{tid} is running again.", "chat": "c1"}], turn=2)
    (ev,) = _cc_false_events(p)
    assert f"#{tid} is blocked" in ev["text"] and "detached jobs still running" not in ev["text"], ev["text"]


def test_status_and_the_web_app_show_a_blocked_task_at_work_on_its_own_detached_job(env):
    """`ttp status` and the web app's task row read a task handed off blocked while its own detached job runs
    as working; once the job is gone neither says so."""
    import time
    from ttp import cli, web
    p = make(env)
    tid = p.db.add_task("soak the box", "s", kind="work")
    p.db.update_task(tid, status="blocked", blocked_reason="waiting for the soak")
    child, _ = _cc_detached_job(p, tid)
    row = lambda: next(t for t in web._payload_tasks(p, p.db, time.time(), None, 0) if t["id"] == tid)   # noqa: E731
    try:
        assert f"#{tid} working: 1 detached job running" in cli.status_text(p)
        assert row()["working"] == "working: 1 detached job running"
    finally:
        child.kill()
        child.wait()
    assert "detached job running" not in cli.status_text(p) and row()["working"] is None


def test_task_job_count_counts_remote_jobs_whose_host_answered(env):
    """A `ttp detach --remote` job counts as the task's own running job until its host stops answering or
    reports it ended, so a running claim about its task holds."""
    import json
    import time
    from ttp import claimcheck, jobstop
    p = make(env)
    tid = p.db.add_task("remote soak", "s", kind="work")
    p.db.update_task(tid, status="blocked", blocked_reason="waiting for the soak")
    run_dir = p.runs / f"remote-{tid}"
    run_dir.mkdir(parents=True)
    p.db.x("INSERT INTO runs(task,role,provider,started,status,dir) VALUES(?,?,?,?,?,?)",
           (tid, "worker", "fake", time.time() - 60, "ok", str(run_dir)))
    meta = run_dir / "soak.remote.json"
    meta.write_text(json.dumps({"host": "box-a", "path": "/x/soak.rc", "probe": {"state": "running"}}))
    assert jobstop.task_job_count(p, tid) == 1
    assert claimcheck.check(p, f"Task #{tid} is running on the box.")[1] == []
    meta.write_text(json.dumps({"host": "box-a", "path": "/x/soak.rc", "probe": {"state": "unreachable"}}))
    assert jobstop.task_job_count(p, tid) == 0


@pytest.mark.parametrize("text_only", [False, True])
def test_a_coordinator_runs_claim_probes_run_before_its_finish_transaction(env, tmp_path, monkeypatch, text_only):
    from ttp import claimcheck
    from ttp import daemon as dm
    from ttp.providers import fake
    p = make(env)
    run_dir = tmp_path / "coord-run"
    run_dir.mkdir()
    acts = [{"type": "reply", "text": "The smoke test is running on the box.", "chat": "c1",
             "claims": [{"text": "smoke test is running", "expect": "false"}]}]
    (run_dir / "output.jsonl").write_text(json.dumps({"actions": acts, "_cost": 0.25}))
    (run_dir / "exit.json").write_text(json.dumps({"rc": 0, "ended": time.time()}))
    p.db.x("INSERT INTO runs(role,provider,started,status,dir,boot_id,note) VALUES(?,?,?,?,?,?,?)",
           ("coordinator", "fake", time.time(), "running", str(run_dir), "x", "{}"))
    real, locked = claimcheck._probe, []

    def probe(p_, *a, **kw):
        locked.append(p_.db.conn.in_transaction)
        return real(p_, *a, **kw)
    monkeypatch.setattr(claimcheck, "_probe", probe)
    if text_only:   # a provider with no structured output: the answer is parsed from its final text
        parse = fake.Fake.parse
        monkeypatch.setattr(fake.Fake, "parse", lambda self, *a: setattr(u := parse(self, *a), "structured", None) or u)
    dm.Daemon(p.base).reap_runs()
    assert locked == [False]
    assert _cc_sent(p)[-1] == "The smoke test is running on the box.\n\nUnverified: 1 status claim did not hold"


def test_a_past_perfect_line_about_an_ended_tasks_work_is_history_and_a_present_status_claim_is_still_judged(env):
    from ttp import claimcheck
    p = make(env)
    tid = p.db.add_task("score candidates", "s", kind="work", status="cancelled")
    p.db.x("INSERT INTO runs(role,task,provider,started,status,dir,boot_id,note) VALUES(?,?,?,?,?,?,?,?)",
           ("worker", tid, "fake", time.time(), "done", "/x", "x", "{}"))
    never = p.db.add_task("never ran", "s", kind="work", status="cancelled")

    def false(text):
        return [w for _, w in claimcheck.check(p, text)[1]]

    assert false(f"Besides the arrangements, task #{tid} had also written that lane's job runner and 18 tests, "
                 "set up for the shared lock.") == []
    assert false(f"Task #{tid} was cancelled.") == []
    assert false(f"Task #{tid} is running.") == [f"#{tid} is cancelled"]
    assert false(f"Task #{tid} is running and #{never} had written the runner.") == [f"#{tid} is cancelled; #{never} is cancelled"]
    assert false(f"Task #{never} is running and #{tid} had written the runner.") == [
        f"#{never} is cancelled; #{tid} is cancelled"]   # a present claim keeps the whole sentence a status claim
    assert false(f"Task #{never} had written the runner.") == [f"#{never} is cancelled"]   # no run: no work to recall
    # The past reading binds to the verb of its own claim: a present claim beside it is still judged.
    assert false(f"Task #{tid} had pushed the branch, and #{tid} is running.")
    assert false(f"Task #{tid}, which had written the runner, is running.") == [f"#{tid} is cancelled"]
    assert false(f"Task #{tid} was running the tests until it was cancelled.") == []
    assert false(f"Task #{tid} had written the runner and is done.")
    assert false(f"Task #{tid} is done: it had written the runner.")
    assert false(f"Task #{tid} had written the runner, and #{never} finished.")
    # A done or failed task that ran is history the same way.
    for st in ("done", "failed"):
        p.db.x("UPDATE tasks SET status=? WHERE id=?", (st, tid))
        assert false(f"Task #{tid} had also written the runner.") == []
