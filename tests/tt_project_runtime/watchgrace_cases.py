# Grace-window tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file. A command schedule's
# `grace_min` holds a keyed line until it has lasted that long, so a route that heals on its own
# raises nothing on a short blip (ttp.watchgrace).
from __future__ import annotations


def _grace_watcher(env, monkeypatch, grace_min=10):
    """A daemon whose command schedule `rt` prints `out["stdout"]`, on a clock the test moves."""
    from ttp import daemon as dm
    from ttp import screen as scr
    p = make(env)
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(scr.time, "time", lambda: clock["t"])
    monkeypatch.setattr(dm.time, "time", lambda: clock["t"])
    out = {"stdout": ""}
    monkeypatch.setattr(dm.schedrun, "run_group",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, out["stdout"], ""))
    d = dm.Daemon(p.base)
    payload = {"command": "x", "grace_min": grace_min}
    return p, d, clock, out, lambda: d._run_command_watcher({"name": "rt"}, payload)


def _raised(p):
    return [dict(r) for r in p.db.q("SELECT severity, text, status FROM events WHERE kind='observation' "
                                    "ORDER BY id")]


_DOWN = json.dumps({"text": "route to the relay: unreachable", "severity": "high", "key": "relay-route"})


def test_watchgrace_a_check_that_fails_then_recovers_inside_its_grace_raises_nothing(env, monkeypatch):
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    out["stdout"] = _DOWN
    assert run() == "ok (0 observations, 1 held in their grace)"
    clock["t"] += 5 * 60
    assert run() == "ok (0 observations, 1 held in their grace)"
    clock["t"] += 3 * 60
    out["stdout"] = ""   # healed by itself before its 10 min
    assert run() == "ok (0 observations)"
    assert _raised(p) == [] and p.db.q("SELECT id FROM issues") == []
    assert not p.db.kv("watch_grace:rt")
    # The next blip counts its grace afresh: 9 min in, still nothing.
    out["stdout"] = _DOWN
    run()
    clock["t"] += 9 * 60
    run()
    assert _raised(p) == []


def test_watchgrace_now_alerts_bypass_keyed_grace_without_touching_clocks(env, monkeypatch):
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    alert = {"text": "a safety condition needs attention", "severity": "high", "key": "safety", "now": True}
    out["stdout"] = json.dumps({k: v for k, v in alert.items() if k != "now"})
    assert run() == "ok (0 observations, 1 held in their grace)"
    before = p.db.kv("watch_grace:rt")

    out["stdout"] = json.dumps(alert)
    assert run() == "ok (1 observations)"
    assert [r["severity"] for r in _raised(p)] == ["high"]
    assert p.db.kv("watch_grace:rt") == before, "an immediate line does not reset an existing clock"
    out["stdout"] = json.dumps({**alert, "severity": "low"})
    assert run() == "ok (1 observations)"
    assert p.db.one("SELECT severity FROM issues")["severity"] == "low"
    assert p.db.kv("watch_grace:rt") == before
    out["stdout"] = "\n".join((json.dumps({k: v for k, v in alert.items() if k != "now"}),
                               json.dumps({"text": "route degraded", "severity": "normal", "key": "route"})))
    assert run() == "ok (0 observations, 2 held in their grace)"
    before = p.db.kv("watch_grace:rt")
    out["stdout"] = json.dumps(alert)
    assert run() == "ok (1 observations)"
    assert p.db.kv("watch_grace:rt") == {"safety": before["safety"]}, (
        "an immediate line preserves only its own clock; an absent unrelated key is over")

    out["stdout"] = json.dumps({**alert, "key": "another-alert"})
    assert run() == "ok (1 observations)"
    assert p.db.kv("watch_grace:rt") == {}, "an immediate line starts no clock or preserves an absent one"
    out["stdout"] = json.dumps({**alert, "key": "(check could not run)"})
    assert run() == "ok (1 observations)"
    assert _raised(p)[-1]["severity"] == "high"
    assert p.db.kv("watch_grace:rt") == {}, "a caller key never selects the error clock"

    out["stdout"] = json.dumps({"text": "the check could not run", "error": True, "now": True})
    assert run().startswith("retrying (1 lines: check could not run")
    assert "(check could not run)" in p.db.kv("watch_grace:rt")


def test_watchgrace_a_check_failing_past_its_grace_raises_one_normal_line_then_quiet_repeats(env, monkeypatch):
    from ttp import cli
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    out["stdout"] = json.dumps({"text": "route to the relay: unreachable", "severity": "normal", "key": "relay-route"})
    run()
    clock["t"] += 6 * 60
    run()
    assert _raised(p) == []
    clock["t"] += 5 * 60   # 11 min: past its grace
    assert run() == "ok (1 observations)"
    [raised] = _raised(p)
    assert raised["severity"] == "normal", raised
    for _ in range(3):
        clock["t"] += 10 * 60
        assert run() == "ok (1 observations)"   # never an error run
    assert len(_raised(p)) == 1, _raised(p)   # the repeats wake nobody inside the rewake window
    p.db.x("INSERT INTO schedules(name, kind, every_s, enabled, payload) VALUES(?,?,?,?,?)",
           ("rt", "command", 600, 1, json.dumps({"command": "x", "grace_min": 10})))
    assert "relay-route: down for 41 min (past its 10 min grace)" in _cli_out(cli, p, "rt")


def _cli_out(cli, p, name):
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli.main(["schedules", p.name, "grace", name])
    return buf.getvalue()


def test_watchgrace_step_forget_and_status():
    from ttp import watchgrace as wg
    assert wg.grace_s({"grace_min": 2}) == 120 and wg.grace_s({}) == 0 and wg.grace_s({"grace_min": "x"}) == 0
    st = {}
    assert wg.step(st, "k", 0, 0, "high") == (wg.PASS, "high")
    assert wg.step(st, "k", 100, 600, "high") == (wg.HOLD, None)
    assert wg.status(st, 600, now=400) == ["k: retrying for 5 min (5 min of grace left)"]
    assert wg.step(st, "k", 700, 600, "high") == (wg.PASS, "high")   # its own rating, at least normal
    assert wg.step(st, "k", 800, 600, "normal") == (wg.PASS, "normal")
    assert wg.step(st, "k", 900, 600, "low") == (wg.PASS, "normal")   # never under normal
    assert wg.step({"k": {"first": 0, "raised": "high"}}, "k", 700, 600, "normal") == (wg.PASS, "normal")   # old state loads
    assert wg.status(st, 600, "other") == ["other: ok"]
    assert wg.forget(st, set()) == {} and wg.forget(st, {"k"}) == st


def test_watchgrace_holds_no_unkeyed_line_and_a_clear_ends_the_clock(env, monkeypatch):
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    out["stdout"] = json.dumps({"text": "disk nearly full", "severity": "high"})
    assert run() == "ok (1 observations)"
    out["stdout"] = _DOWN
    run()
    out["stdout"] = json.dumps({"text": "cleared: relay route", "key": "relay-route"})
    run()
    assert "relay-route" not in (p.db.kv("watch_grace:rt") or {})


def test_watchgrace_schedule_set_takes_grace_min_and_zero_removes_it(env):
    from ttp import coordinator as coord
    p = make(env)
    base = {"type": "schedule_set", "name": "rt", "kind": "command", "every": "10m", "command": "true"}
    assert coord.apply(p, [{**base, "grace_min": 15}]) == []
    load = lambda: json.loads(p.db.one("SELECT payload FROM schedules WHERE name='rt'")["payload"])
    assert load()["grace_min"] == 15
    assert coord.apply(p, [{**base, "grace_min": None}]) == [] and load()["grace_min"] == 15   # left out: kept
    assert coord.apply(p, [{**base, "grace_min": 0}]) == [] and "grace_min" not in load()
    assert coord.apply(p, [{**base, "grace_min": -1}]) != []


def test_watchgrace_passes_low_keyed_lines_through_and_still_holds_a_normal_fault(env, monkeypatch):
    # A watcher that keys its routine "in sync" line at low can use grace_min for its real fault lines.
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    seen = []
    monkeypatch.setattr(d, "observe", lambda source, text, hint=None, **kw: seen.append((text, hint, kw.get("key"))))
    routine = json.dumps({"text": "relay: in sync", "severity": "low", "key": "relay-sync"})
    fault = json.dumps({"text": "relay: behind by 3 commits", "severity": "normal", "key": "relay-behind"})
    out["stdout"] = routine
    assert run() == "ok (1 observations)"
    assert seen == [("relay: in sync", "low", "relay-sync")]   # as rated, on its first run, never raised
    assert "relay-sync" not in (p.db.kv("watch_grace:rt") or {})
    out["stdout"] = routine + "\n" + fault
    clock["t"] += 5 * 60
    assert run() == "ok (1 observations, 1 held in their grace)"
    assert seen[-1] == ("relay: in sync", "low", "relay-sync")
    clock["t"] += 11 * 60   # the fault, 11 min in: past its 10 min grace
    assert run() == "ok (2 observations)"
    assert seen[-1] == ("relay: behind by 3 commits", "normal", "relay-behind")
    assert seen[-2] == ("relay: in sync", "low", "relay-sync")   # still low, never lifted to normal
    for sev in ("info", "LOW"):   # any case of a low rating passes
        from ttp import watchgrace as wg
        assert not wg.holds(sev)
    assert wg.holds("normal") and wg.holds("high") and wg.holds(None) and wg.holds("bogus")


_GRACE_CANT = json.dumps({"text": "ssh to the relay timed out: check could not run", "error": True})


def _grace_ran(p, d, status):
    """Record one run of schedule `rt` as the daemon does, and return the fix tasks it queued."""
    if not p.db.one("SELECT name FROM schedules WHERE name='rt'"):
        p.db.x("INSERT INTO schedules(name, kind, every_s, enabled, payload) VALUES(?,?,?,?,?)",
               ("rt", "command", 600, 1, json.dumps({"command": "x", "grace_min": 10})))
    d._schedule_ran({"name": "rt"}, status, None)
    return [r["id"] for r in p.db.q("SELECT id FROM tasks WHERE title LIKE 'Fix schedule rt%'")]


def test_watchgrace_could_not_run_lines_inside_the_grace_are_a_retry_and_a_good_run_resets_them(env, monkeypatch):
    from ttp import schedule as sched
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    out["stdout"] = _DOWN
    run()   # a keyed fault's clock starts
    first = p.db.kv("watch_grace:rt")["relay-route"]["first"]
    out["stdout"] = _GRACE_CANT
    for _ in range(3):   # 0, 4 and 8 min: three could-not-run runs, all inside the 10 min grace
        status = run()
        assert status == "retrying (1 lines: check could not run, inside its grace)", status
        assert not sched.failing(status) and _grace_ran(p, d, status) == []
        clock["t"] += 4 * 60
    assert _raised(p) == [] and p.db.q("SELECT id FROM issues") == []
    # the check could not run: the keyed fault's clock is kept, not restarted
    assert p.db.kv("watch_grace:rt")["relay-route"]["first"] == first
    out["stdout"] = ""   # it ran again and found nothing: both clocks end
    assert run() == "ok (0 observations)" and _grace_ran(p, d, "ok (0 observations)") == []
    assert not p.db.kv("watch_grace:rt")
    out["stdout"] = _GRACE_CANT
    clock["t"] += 60
    assert run().startswith("retrying")   # the next outage counts its grace afresh
    out["stdout"] = json.dumps({"text": "relay: in sync", "severity": "low", "key": "relay-sync"})
    run()   # a run with no error line ends the error clock too
    assert "(check could not run)" not in (p.db.kv("watch_grace:rt") or {})


def test_watchgrace_could_not_run_lines_past_the_grace_fail_the_schedule_once(env, monkeypatch):
    from ttp import cli
    from ttp import schedule as sched
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    out["stdout"] = _GRACE_CANT
    statuses = []
    for _ in range(6):   # every 5 min for 25 min
        statuses.append(run())
        _grace_ran(p, d, statuses[-1])
        clock["t"] += 5 * 60
    assert [sched.failing(x) for x in statuses] == [False, False, True, True, True, True], statuses
    assert statuses[2] == "error (1 lines: check could not run)"
    assert len(_grace_ran(p, d, statuses[-1])) == 1   # one fix task for the stint, not one per run
    assert "(check could not run): down for" in _cli_out(cli, p, "rt")


def test_watchgrace_never_holds_a_crashed_command_or_errors_without_a_grace(env, monkeypatch):
    from ttp import daemon as dm
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    monkeypatch.setattr(dm.schedrun, "run_group",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, "", "Traceback: boom"))
    assert run().startswith("error: watcher command failed rc=2")   # the script, not the route
    p2, d2, clock2, out2, run2 = _grace_watcher(env, monkeypatch, grace_min=0)
    monkeypatch.setattr(dm.schedrun, "run_group",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, _GRACE_CANT, ""))
    assert run2() == "error (1 lines: check could not run)"   # no grace_min: as before


def test_a_paged_to_line_is_filed_once_per_key_across_quiet_runs_until_a_day_passes_or_it_clears(env, monkeypatch):
    """A flapping condition (reported, a clean run, reported again) files one note per key, not one per
    flap: a filed key outlives quiet and failed runs for PAGED_TTL_S after its last report, or until a
    line with its key says "cleared": true (told to the target once). Upstream note 1058fac64646f600."""
    # cells: to_line_once_per_key
    from ttp import daemon as dm
    from ttp import screen as scr
    p = make(env)
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(scr.time, "time", lambda: clock["t"])
    monkeypatch.setattr(dm.time, "time", lambda: clock["t"])
    out = {"stdout": "", "rc": 0}
    monkeypatch.setattr(dm.schedrun, "run_group",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, out["rc"], out["stdout"], ""))
    d = dm.Daemon(p.base)
    _peer(env, "ops")
    line = {"text": "box-a: held", "severity": "high", "key": "hold:A", "to": "ops"}

    def run(*lines, rc=0, dt=60):
        clock["t"] += dt
        out["stdout"], out["rc"] = "\n".join(json.dumps(x) for x in lines), rc
        d._run_command_watcher({"name": "hw"}, {"command": "x"})

    for _ in range(5):   # held, healthy, held, a run without it, a failed run: one note
        run(line)
        run()
        run(dict(line, key="other", to=None, text="something else"))
        run(rc=2)
    assert len(_notes_to("ops")) == 1
    run(dict(line, cleared=True, text="box-a: hold over"))   # told once, and forgotten
    run(dict(line, cleared=True, text="box-a: hold over"))
    assert [n["spec"].split(": ", 1)[1] for n in _notes_to("ops")] == ["box-a: held", "box-a: hold over"]
    run(line)   # a recurrence after its clear files again
    assert len(_notes_to("ops")) == 3
    run(dt=dm.PAGED_TTL_S - 120)
    run(line)   # reported within the day: the same key, past its rewake, so a reminder of it
    assert len(_notes_to("ops")) == 4 and "(still reported: note 2)" in _notes_to("ops")[-1]["spec"]
    run(dt=dm.PAGED_TTL_S + 1)
    assert not p.db.kv(dm.PAGED_KEY + "hw"), "a day unreported: forgotten"
    run(line)
    assert len(_notes_to("ops")) == 5 and "still" not in _notes_to("ops")[-1]["spec"]


def test_watchgrace_repeats_keep_the_keyed_issue_reminding_and_a_fixed_watcher_still_lowers_it(env, monkeypatch):
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    down = {"text": "route to the relay: unreachable", "severity": "normal", "key": "relay-route"}
    out["stdout"] = json.dumps(down)
    run()
    clock["t"] += 11 * 60
    run()
    assert [r["severity"] for r in _raised(p)] == ["normal"]
    for _ in range(7):   # an hour apart, past the default 6 h rewake
        clock["t"] += 3600
        run()
    assert [r["severity"] for r in _raised(p)] == ["normal", "normal"], _raised(p)
    assert p.db.one("SELECT severity, status FROM issues") == {"severity": "normal", "status": "open"}
    # The watcher fixed to print the key at info (never held): the issue follows it down.
    clock["t"] += 3600
    out["stdout"] = json.dumps({**down, "severity": "info"})
    run()
    assert p.db.one("SELECT severity, status FROM issues") == {"severity": "info", "status": "ignored"}



def test_watchgrace_counts_only_awake_time_across_a_detected_host_sleep(env, monkeypatch):
    from ttp import cli
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    t0 = clock["t"]
    out["stdout"] = _DOWN
    assert run() == "ok (0 observations, 1 held in their grace)"
    p.db.set_kv("host_sleeps", [[t0 + 60, t0 + 3600]])   # the daemon saw a 59 min sleep
    clock["t"] = t0 + 3600 + 5 * 60   # 6 min awake
    assert run() == "ok (0 observations, 1 held in their grace)" and _raised(p) == []
    p.db.x("INSERT INTO schedules(name, kind, every_s, enabled, payload) VALUES(?,?,?,?,?)",
           ("rt", "command", 600, 1, json.dumps({"command": "x", "grace_min": 10})))
    assert "relay-route: retrying for 6 min (4 min of grace left)" in _cli_out(cli, p, "rt")
    clock["t"] += 4 * 60   # 10 min awake: its grace
    assert run() == "ok (1 observations)" and len(_raised(p)) == 1


def test_a_watcher_issue_and_its_episode_stay_open_across_a_detected_host_sleep(env, monkeypatch):
    # The watcher did not run while the host slept: that is no quiet run, so its keyed issue stays open
    # and its next sighting is the same episode, never a reopen the noisy-watcher count would see.
    from ttp import watchdup
    p, d, clock, out, run = _grace_watcher(env, monkeypatch, grace_min=0)
    t0 = clock["t"]
    out["stdout"] = _DOWN
    run()
    [issue] = p.db.q("SELECT id, source, status FROM issues")
    p.db.set_kv("host_sleeps", [[t0 + 60, t0 + 30 * 3600]])   # a 30 h sleep
    clock["t"] = t0 + 30 * 3600 + 60
    d.sweep_watcher_issues()
    run()
    assert [dict(r) for r in p.db.q("SELECT id, status, history FROM issues")] == \
        [{"id": issue["id"], "status": "open", "history": None}]
    assert watchdup.counts(p.db, issue["source"], clock["t"]) == []
    # A day of awake quiet still closes it.
    clock["t"] += 25 * 3600
    assert d.sweep_watcher_issues() == 1


_ROUTE_LINE = ("ssh box-a: route (bridge or tunnel) down: the loopback forward refused the connection; "
               "no host-limit backoff")
_NO_BANNER_LINE = ("ssh box-a: no ssh banner through the forward: the far host's ssh or the forward's far side "
                   "does not answer; cannot tell which from here; no host-limit backoff")


def _route_watcher(env, monkeypatch):
    """_grace_watcher whose stubbed command also sets its exit code and stderr (no real ssh)."""
    from ttp import daemon as dm
    p, d, clock, out, run = _grace_watcher(env, monkeypatch)
    out.update(rc=0, stderr="")
    monkeypatch.setattr(dm.schedrun, "run_group", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, out["rc"], out["stdout"], out["stderr"]))
    return p, d, clock, out, run


def test_a_command_schedule_whose_ssh_route_is_down_waits_for_it_without_failing_or_a_fix_task(env, monkeypatch):
    from ttp import schedule as sched
    p, d, clock, out, run = _route_watcher(env, monkeypatch)
    out.update(stdout=_GRACE_CANT)
    assert run().startswith("retrying")   # a could-not-run clock from before the route went down
    # ssh failed through the wrapper: no stdout, exit 255, the wrapper's route-down line on stderr.
    out.update(stdout="", rc=255, stderr="ssh: connect to host 127.0.0.1 port 2201: Connection refused\n" + _ROUTE_LINE)
    first = run()
    assert first.startswith("route down (box-a, since ") and not sched.failing(first)
    assert "(check could not run)" not in (p.db.kv("watch_grace:rt") or {})
    # Hours past its grace, as stderr, as the script's own could-not-run lines (another route of it down
    # too) or as stderr merged into stdout: never failed, no fix task.
    other = _ROUTE_LINE.replace("box-a", "box-b")
    shapes = [dict(stdout=json.dumps({"text": f"probe failed: {_ROUTE_LINE}", "error": True}) + "\n"
                   + json.dumps({"text": other, "error": True}), rc=0, stderr=""),
              dict(stdout="ssh: connect to host 127.0.0.1 port 2201: Connection refused\n" + _ROUTE_LINE, rc=255),
              dict(stdout="", rc=255, stderr=other)]
    for i in range(9):
        clock["t"] += 1800
        out.update(shapes[i % 3])
        status = run()
        assert status.startswith("route down (box-") and status.endswith(first[first.index(", since"):])
        assert _grace_ran(p, d, status) == []
    said = [r for r in _raised(p) if "route" in r["text"]]
    assert len(said) == 1 and "box-a" in said[0]["text"] and "since" in said[0]["text"], said
    # The route answers: normal runs resume, and the next time it goes down is said again.
    out.update(stdout="", rc=0, stderr="")
    assert run() == "ok (0 observations)" and not p.db.kv("watch_route_down:rt")
    out.update(rc=255, stderr=_ROUTE_LINE)
    assert run().startswith("route down (box-a")
    assert len([r for r in _raised(p) if "route" in r["text"]]) == 2


def test_an_ssh_banner_timeout_through_a_forward_waits_without_blaming_the_forward(env, monkeypatch):
    from ttp import schedule as sched
    p, d, clock, out, run = _route_watcher(env, monkeypatch)
    out.update(stdout="", rc=255, stderr="Connection timed out during banner exchange\n" + _NO_BANNER_LINE)
    first = run()
    assert first.startswith("route wait (box-a: no ssh banner, since ") and not sched.failing(first)
    assert "down" not in first and "reconnect" not in first
    assert _grace_ran(p, d, first) == []
    said = _raised(p)
    assert len(said) == 1 and "no ssh banner through the forward" in said[0]["text"], said
    assert "down" not in said[0]["text"] and "reconnect" not in said[0]["text"]
    clock["t"] += 1800
    out.update(stdout=json.dumps({"text": _NO_BANNER_LINE, "error": True}) + "\n", rc=0, stderr="")
    assert run() == first and _raised(p) == said
    out.update(stdout="", rc=255, stderr=_ROUTE_LINE)
    assert run().startswith("route down (box-a") and p.db.kv("watch_route_down:rt")["kind"] == "down"
    assert _raised(p) == said, "a kind change within one outage says nothing new"
    out.update(stderr=_NO_BANNER_LINE)
    assert run().startswith("route wait (box-a: no ssh banner, since ")
    assert p.db.kv("watch_route_down:rt")["kind"] == "no_banner" and _raised(p) == said
    out.update(stdout="", rc=0, stderr="")
    assert run() == "ok (0 observations)" and not p.db.kv("watch_route_down:rt")


def test_route_changes_within_one_outage_are_one_issue_and_a_new_outage_a_new_one(env, monkeypatch):
    p, d, clock, out, run = _route_watcher(env, monkeypatch)
    issues = lambda: [dict(r) for r in p.db.q("SELECT status, watch_key, episode FROM issues ORDER BY id")]   # noqa: E731
    out.update(stdout="", rc=255, stderr=_ROUTE_LINE)
    run()
    clock["t"] += 1800
    out.update(stderr=_NO_BANNER_LINE)
    run()
    clock["t"] += 1800
    out.update(stderr=_ROUTE_LINE)
    run()
    got = issues()
    assert len(got) == 1 and got[0]["watch_key"] == "schedule:rt:route" and got[0]["episode"], got
    out.update(stdout="", rc=0, stderr="")
    run()
    clock["t"] += 1800
    out.update(stdout="", rc=255, stderr=_ROUTE_LINE)
    run()
    assert len(issues()) == 2, "the next outage is a new episode, a new issue"


def test_an_ssh_start_a_proxy_command_or_config_fence_refused_reads_no_route_down(env, monkeypatch):
    from ttp import schedule as sched
    p, d, clock, out, run = _route_watcher(env, monkeypatch)
    out.update(stdout="", rc=255, stderr="Connection closed by UNKNOWN port 65535\nssh box-a: refused by a proxy "
               "command or ssh config fence (not the forward); no host-limit backoff")
    status = run()
    assert status.startswith("error: watcher command failed rc=255") and sched.failing(status), status
    assert not p.db.kv("watch_route_down:rt")


def test_an_ssh_failure_that_is_not_a_route_outage_still_could_not_run(env, monkeypatch):
    from ttp import schedule as sched
    p, d, clock, out, run = _route_watcher(env, monkeypatch)
    out.update(stdout="", rc=255, stderr="box-a: Permission denied (publickey).")
    status = run()
    assert status.startswith("error: watcher command failed rc=255") and sched.failing(status)
    assert _grace_ran(p, d, status) == [] and _grace_ran(p, d, run()) != []
    # One route down beside another host's auth failure: the auth failure still could not run.
    clock["t"] += 1800
    out.update(stdout=json.dumps({"text": _ROUTE_LINE, "error": True}) + "\n"
               + json.dumps({"text": "box-b: Permission denied (publickey)", "error": True}), rc=0, stderr="")
    assert "2 lines: check could not run" in run()
    # A route-down line beside a real report is not a check that could not run: the report stands.
    out.update(stdout=json.dumps({"text": "disk on box-b is full", "severity": "normal"}) + "\n"
               + json.dumps({"text": _ROUTE_LINE, "error": True}), rc=0, stderr="")
    assert run().startswith("ok (1 observations")
    assert not p.db.kv("watch_route_down:rt")
