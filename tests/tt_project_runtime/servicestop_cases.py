# Daemon restart tests (ttp/service.py restart: the new daemon is judged only after the old one has exited,
# within its service's stop timeout) of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file, and pytest
# collects these tests under its name.
from __future__ import annotations

_SS_OLD, _SS_NEW = 4242, 4343


def _slow_stop_service(env, monkeypatch, exits_at=120.2, ready_at=5.0, show="TimeoutStopUSec=2min\nMainPID=4242",
                       starts_at=0.0, load=0.0):
    """A systemd project whose old daemon takes exits_at s (fake clock) to stop after the restart call, as
    when systemd kills it at its 120 s stop timeout. `systemctl --user restart` times out after 60 s, and
    the stopping daemon removed its pid file at once. The new daemon starts as the old one is gone and
    completes its first tick ready_at s later (None: it dies 3 s in, never ready). Its restart after a rollback comes up at once.
    `starts_at`: the seconds after the old daemon's exit before the new one writes its start marker (a slow
    import); `load`: the host's 1-minute load per core while it starts.
    Returns (project, runtime head, clock, the waits_from each start check counted from)."""
    p = make(env)
    from ttp import daemon as dm, service
    monkeypatch.setenv("HOME", str(env["tmp"] / "userhome"))
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service, "load_per_core", lambda: load)
    service._unit(p).parent.mkdir(parents=True, exist_ok=True)
    service._unit(p).write_text(service._unit_text(p))
    h = p.harness
    p.db.set_kv("harness_good", {"commit": _git_out(h, "rev-parse", "HEAD")})
    head = _runtime_change(h)
    (p.state / "daemon.pid").write_text(str(_SS_OLD))
    restarts = []

    class Clock:
        now = time.time()

        def time(self):
            return self.now

        def sleep(self, s):
            self.now += s
            self.tick()

        def tick(self):
            if not restarts:
                return
            t0, since = restarts[0], self.now - restarts[0]
            if len(restarts) == 1 and since >= exits_at + starts_at and not (p.state / "daemon.start").exists():
                (p.state / "daemon.pid").write_text(str(_SS_NEW))
                (p.state / "daemon.start").write_text(json.dumps({"pid": _SS_NEW, "started": self.now}))
            if len(restarts) == 1 and ready_at is not None and since >= exits_at + starts_at + ready_at:
                if not (p.state / "heartbeat").exists():
                    (p.state / "heartbeat").write_text(json.dumps({"pid": _SS_NEW, "started": t0 + exits_at + starts_at}))

    clock = Clock()
    alive = lambda pid: (pid == _SS_OLD and (not restarts or clock.now < restarts[0] + exits_at)  # noqa: E731
                         or pid == _SS_NEW and len(restarts) == 1 and clock.now >= restarts[0] + exits_at
                         and (ready_at is not None or clock.now < restarts[0] + exits_at + starts_at + 3))
    monkeypatch.setattr(service, "time", clock)
    monkeypatch.setattr(dm, "_alive", alive)
    monkeypatch.setattr(dm, "_is_daemon", alive)

    def run(*a):
        if a[:3] == ("systemctl", "--user", "show"):
            return subprocess.CompletedProcess(a, 0, show + "\n", "")
        if a[:3] == ("systemctl", "--user", "restart"):
            restarts.append(clock.now)
            if len(restarts) == 1:
                (p.state / "daemon.pid").unlink()       # the stopping daemon's pid file is gone at once
                clock.now += 60
                clock.tick()
                raise subprocess.TimeoutExpired(list(a), 60)
            for f in ("daemon.start", "heartbeat"):     # the rollback's restart: up on the old runtime
                (p.state / f).unlink(missing_ok=True)
            (p.state / "heartbeat").write_text(json.dumps({"pid": 4444, "started": clock.now}))
        return subprocess.CompletedProcess(a, 0, "", "")

    monkeypatch.setattr(service, "_run", run)
    froms = []
    judge = service.wait_for_start

    def wait_for_start(p, since, wait_s, tick_wait_s=None, waits_from=None, **kw):
        froms.append((waits_from or since) - restarts[0])
        return judge(p, since, wait_s, tick_wait_s, waits_from, **kw)

    monkeypatch.setattr(service, "wait_for_start", wait_for_start)
    return p, head, clock, froms


def test_an_old_daemon_slower_to_stop_than_the_start_wait_is_never_rolled_back(env, monkeypatch):
    # 0.2.932's deploy: the old daemon was killed at systemd's 120 s stop timeout, and a 60 s start wait
    # counted from the restart call rolled back a release that never had a chance to start.
    from ttp import service
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, exits_at=120.2, ready_at=8.0)
    res = service.restart(p)
    assert res.outcome == "running", res
    assert froms and froms[0] >= 120.2, f"the new daemon was judged {froms[0]:.0f}s in, before the old one exited"
    _no_rollback(p, head)
    assert not p.db.one("SELECT id FROM messages WHERE kind='alert' AND severity='high'")


def test_a_new_daemon_that_never_becomes_ready_after_a_slow_stop_still_rolls_back_naming_the_phase(
        env, monkeypatch):
    from ttp import service
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, exits_at=120.2, ready_at=None)
    res = service.restart(p)
    assert res.outcome == "rolled_back" and "running again" in res, res
    assert froms[0] >= 120.2, "the new daemon was judged before the old one exited"
    assert "Failed phase: the new daemon was not ready" in res and "took 12" in res, res
    assert _git_out(p.harness, "rev-parse", "HEAD") != head
    alert = p.db.one("SELECT text FROM messages WHERE kind='alert' AND severity='high'")
    assert alert and "Failed phase: the new daemon was not ready" in alert["text"]


def test_a_new_daemon_slow_to_start_under_host_load_is_given_a_longer_window_not_rolled_back(env, monkeypatch):
    # An upgrade on a laptop at load 57-78 on 14 cores: the new daemon had not written its start marker 61 s
    # after the old one stopped, so its release was rolled back, yet the same runtime imported in 5 s from
    # a copy. Under load the start window stretches with the load per core.
    from ttp import service
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, exits_at=1.0, starts_at=150, ready_at=5.0,
                                               load=78 / 14)
    res = service.restart(p)
    assert res.outcome == "running", res
    _no_rollback(p, head)
    assert service.start_window_s(60, 78 / 14) == service.START_WAIT_CAP_S
    assert service.start_window_s(60, 0.3) == 60 and service.start_window_s(600, 9) == 600


def test_an_idle_host_keeps_the_short_start_window_and_a_loaded_one_is_bounded(env, monkeypatch):
    from ttp import service
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, exits_at=1.0, starts_at=150, ready_at=5.0)
    t0 = clock.now
    res = service.restart(p)
    assert res.outcome == "rolled_back" and clock.now - t0 < 150, res
    assert "load is 0.0 per core, so its start window was 60s" in res, res


def test_a_new_daemon_that_never_starts_under_load_is_rolled_back_at_the_bound(env, monkeypatch):
    from ttp import service
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, exits_at=1.0, starts_at=10_000, ready_at=5.0,
                                               load=12.0)
    t0 = clock.now
    res = service.restart(p)
    assert res.outcome == "rolled_back", res
    assert service.START_WAIT_CAP_S <= clock.now - t0 <= service.START_WAIT_CAP_S + 70, clock.now - t0
    assert f"so its start window was {service.START_WAIT_CAP_S}s" in res, res


def test_an_old_daemon_that_outlives_its_stop_timeout_defers_without_rollback_within_the_bound(env, monkeypatch):
    from ttp import service
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, exits_at=10_000,
                                               show="TimeoutStopUSec=1min 30s\nMainPID=4242")
    t0 = clock.now
    res = service.restart(p)
    assert res.outcome == "deferred" and "old daemon has not exited" in res and "(90s)" in res, res
    assert not froms, "a new daemon was judged while the old one still ran"
    assert 90 <= clock.now - t0 <= 90 + service.STOP_MARGIN_S + 2, "the wait is bounded by the stop timeout"
    _no_rollback(p, head)


def test_the_restart_reads_the_stop_timeout_from_the_service_manager(env, monkeypatch):
    from ttp import service
    span = service._systemd_span_s
    assert (span("2min"), span("1min 30s"), span("500ms"), span("45"), span("1h")) == (120, 90, 0.5, 45, 3600)
    assert span("infinity") == float("inf") and span("") is None and span("soon") is None
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, show="TimeoutStopUSec=infinity\nMainPID=77")
    assert service._manager_view(p) == (service.STOP_WAIT_CAP_S, 77)
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, show="no such property")
    assert service._manager_view(p) == (service.STOP_TIMEOUT_S, None)
    # launchd: the agent's ExitTimeOut, else launchd's own default.
    import plistlib
    monkeypatch.setattr(service.sys, "platform", "darwin")
    service._agent(p).parent.mkdir(parents=True, exist_ok=True)
    service._agent(p).write_bytes(plistlib.dumps({"Label": "x"}))
    assert service._manager_view(p) == (service.LAUNCHD_EXIT_TIMEOUT_S, None)
    service._agent(p).write_bytes(plistlib.dumps({"Label": "x", "ExitTimeOut": 45}))
    assert service._manager_view(p) == (45, None)
    # launchd reads ExitTimeOut 0 as no timeout: the wait is the cap, not launchd's default.
    service._agent(p).write_bytes(plistlib.dumps({"Label": "x", "ExitTimeOut": 0}))
    assert service._manager_view(p) == (service.STOP_WAIT_CAP_S, None)


def _ss_deferred(env, monkeypatch, ready_at):
    """A restart deferred because the old daemon (90 s stop timeout) exits only 200 s in."""
    from ttp import service
    p, head, clock, froms = _slow_stop_service(env, monkeypatch, exits_at=200, ready_at=ready_at,
                                               show="TimeoutStopUSec=1min 30s\nMainPID=4242")
    assert service.restart(p).outcome == "deferred"
    assert service.check_deferred(p) == "pending", "judged while the old daemon still ran"
    clock.sleep(120)                           # the old daemon exits; the new one starts on the new runtime
    return p, head, clock


def test_a_deferred_restart_whose_new_daemon_dies_is_rolled_back_later_once(env, monkeypatch):
    from ttp import service
    p, head, clock = _ss_deferred(env, monkeypatch, ready_at=None)
    # A newer restart's record written between the read and the claim is put back, not judged.
    path, replace = p.state / service.RESTART_DEFERRED, service.os.replace

    def newer_first(src, dst):
        if Path(dst).name != f"{service.RESTART_DEFERRED}.{os.getpid()}":   # only the claim
            return replace(src, dst)
        rec = json.loads(path.read_text())
        path.write_text(json.dumps({**rec, "at": rec["at"] + 1}))
        monkeypatch.setattr(service.os, "replace", replace)
        replace(src, dst)
    monkeypatch.setattr(service.os, "replace", newer_first)
    assert service.check_deferred(p) == "pending" and _git_out(p.harness, "rev-parse", "HEAD") == head
    assert path.exists() and not p.db.one("SELECT id FROM messages WHERE kind='alert'")
    assert service.check_deferred(p) == "rolled_back"
    assert _git_out(p.harness, "rev-parse", "HEAD") != head
    alerts = p.db.q("SELECT text FROM messages WHERE kind='alert' AND severity='high'")
    assert len(alerts) == 1 and "deferred" in alerts[0]["text"] and "watchdog" in alerts[0]["text"], alerts
    assert "running again" in alerts[0]["text"]
    assert service.check_deferred(p) is None and service.check_deferred(p, "new daemon") is None
    assert len(p.db.q("SELECT id FROM messages WHERE kind='alert' AND severity='high'")) == 1


def test_a_deferred_restart_whose_new_daemon_runs_is_left_alone(env, monkeypatch):
    from ttp import service
    p, head, clock = _ss_deferred(env, monkeypatch, ready_at=8.0)
    assert service.check_deferred(p, "new daemon") == "running"
    assert not (p.state / service.RESTART_DEFERRED).exists()
    _no_rollback(p, head)


def test_a_deferred_restart_is_never_rolled_back_again_once_the_harness_moved_on(env, monkeypatch):
    from ttp import service
    # The updater already rolled back (or deployed again): the harness moved past the deferred commit.
    p, head, clock = _ss_deferred(env, monkeypatch, ready_at=None)
    _runtime_change(p.harness)
    assert service.check_deferred(p) == "superseded"
    assert not p.db.one("SELECT id FROM messages WHERE kind='alert' AND severity='high'")
    # A later restart judges the daemon itself: it drops the deferred record.
    service._defer(p, clock.now, "restarted", set(), 90, 60, None)
    service.restart(p, restart_fn=lambda p: "restarted")
    assert not (p.state / service.RESTART_DEFERRED).exists()


def test_a_deferred_restart_survives_a_commit_outside_the_runtime(env, monkeypatch):
    from ttp import service
    # A memory or charter commit after the deploy leaves the runtime it was to start: still judged.
    p, head, clock = _ss_deferred(env, monkeypatch, ready_at=None)
    (p.harness / "MEMORY.md").write_text("a memory entry\n")
    _git_out(p.harness, "add", "MEMORY.md")
    _git_out(p.harness, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "memory: an entry")
    assert service.check_deferred(p) == "rolled_back"
    assert p.db.one("SELECT id FROM messages WHERE kind='alert' AND severity='high'")


def _ss_slow_rollback(env, monkeypatch, budget_s):
    """A deferred restart whose new daemon died, judged by a watchdog run killed budget_s from now: the
    rollback's restart starts no new daemon, so its judge would wait out a 600 s start window."""
    from ttp import service
    p, head, clock = _ss_deferred(env, monkeypatch, ready_at=None)
    path = p.state / service.RESTART_DEFERRED
    path.write_text(json.dumps({**json.loads(path.read_text()), "wait_s": 600}))
    clock.sleep(5)                             # the dead new daemon started before this run
    killed_at, sleep = clock.now + budget_s, clock.sleep

    def sleep_until_killed(s):
        if clock.now + s > killed_at:
            raise SystemExit("the watchdog's unit timed out")
        sleep(s)
    clock.sleep = sleep_until_killed
    res = service.check_deferred(p, restart_fn=lambda p: "restarted", budget_s=budget_s)
    return p, head, clock, res, killed_at


def test_a_watchdog_rollback_posts_its_alert_before_the_unit_timeout_kills_it(env, monkeypatch):
    from ttp import service
    p, head, clock, res, killed_at = _ss_slow_rollback(env, monkeypatch, budget_s=service.WATCHDOG_RUN_S - 40)
    assert res == "rolled_back" and _git_out(p.harness, "rev-parse", "HEAD") != head
    alert = p.db.one("SELECT text FROM messages WHERE kind='alert' AND severity='high'")
    assert alert and "not confirmed" in alert["text"] and "Rolled back:" in alert["text"], alert
    assert clock.now <= killed_at - service.JUDGE_MARGIN_S + 2


def test_a_watchdog_run_with_too_little_time_left_leaves_the_rollback_to_a_later_run(env, monkeypatch):
    from ttp import service
    budget = service.JUDGE_MARGIN_S + service.ROLLBACK_MIN_S - 1
    p, head, clock, res, killed_at = _ss_slow_rollback(env, monkeypatch, budget_s=budget)
    assert res == "pending" and (p.state / service.RESTART_DEFERRED).exists()
    _no_rollback(p, head)


def test_the_watchdog_run_judges_a_deferred_restart(env, monkeypatch):
    from ttp import service, watchdog
    p, head, clock = _ss_deferred(env, monkeypatch, ready_at=None)
    monkeypatch.setattr(watchdog, "check", lambda p: "ok")
    monkeypatch.setattr(watchdog.sys, "argv", ["ttp.watchdog", str(p.base)])
    assert watchdog.main() == 0
    assert not (p.state / service.RESTART_DEFERRED).exists()
    assert _git_out(p.harness, "rev-parse", "HEAD") != head
    alert = p.db.one("SELECT text FROM messages WHERE kind='alert' AND severity='high'")
    assert alert and "the watchdog checked" in alert["text"] and "running again" in alert["text"], alert


def test_a_new_daemons_first_tick_ends_a_deferred_restart(env):
    p = make(env)
    from ttp import service
    from ttp.daemon import Daemon
    service._defer(p, time.time() - 5, "restarted", set(), 90, 60, None)
    assert json.loads((p.state / service.RESTART_DEFERRED).read_text())["runtime"]
    Daemon(p.base)._beat()
    assert not (p.state / service.RESTART_DEFERRED).exists(), "the new daemon's tick left the restart unjudged"



class _FakeLaunchd:
    """launchctl as launchd answers it, with nothing run: `print` exits 0 for a loaded job and 113 for
    none; `bootstrap` of a loaded job fails (5, as launchd's "Input/output error"); `bootout` unloads
    the job only after `linger` more `print`s (launchd still ending its processes), or never (None).
    `refuse` > 0: that many bootstraps fail with the job left unloaded. Records every call but `print`
    in `calls`; `clock` is the fake time service sleeps on."""

    def __init__(self, loaded=(), linger=0, refuse=0):
        self.loaded, self.linger, self.refuse = set(loaded), linger, refuse
        self.ending: dict[str, int | None] = {}
        self.calls, self.prints, self.clock = [], 0, [1000.0]

    def __call__(self, *a):
        ok = lambda rc=0, err="": subprocess.CompletedProcess(a, rc, "", err)
        if a[0] != "launchctl":
            return ok()
        if a[1] != "print":
            self.calls.append(a)
        if a[1] == "print":
            self.prints += 1
            t = a[2]
            if t in self.ending:
                left = self.ending[t]
                if left is not None and left <= 0:
                    del self.ending[t]
                    self.loaded.discard(t)
                elif left is not None:
                    self.ending[t] = left - 1
            return ok(0 if t in self.loaded else 113, "" if t in self.loaded else "Could not find service")
        if a[1] == "bootout":
            if a[2] not in self.loaded:
                return ok(3, "Boot-out failed: 3: No such process")
            if self.linger == 0:
                self.loaded.discard(a[2])
            else:
                self.ending[a[2]] = self.linger
            return ok()
        if a[1] == "bootstrap":
            import plistlib
            t = f"{a[2]}/{plistlib.loads(pathlib.Path(a[3]).read_bytes())['Label']}"
            if t in self.loaded:
                return ok(5, "Bootstrap failed: 5: Input/output error")
            if self.refuse:
                self.refuse -= 1
                return ok(5, "Bootstrap failed: 5: Input/output error")
            self.loaded.add(t)
            return ok()
        if a[1] == "kickstart":
            return ok(0 if a[-1] in self.loaded else 113, "" if a[-1] in self.loaded else "Could not find service")
        return ok()

    def sleep(self, s):
        self.clock[0] += s


def _launchd_calls(monkeypatch, fake=None):
    """service and tunnel on macOS with nothing run and a fake clock; returns the launchctl calls
    (but `print`) of `fake` (default: a launchd with nothing loaded)."""
    from ttp import service, tunnel
    fake = fake or _FakeLaunchd()
    monkeypatch.setattr(service, "_run", fake)
    monkeypatch.setattr(tunnel, "_run", fake)
    monkeypatch.setattr(service, "time", types.SimpleNamespace(time=lambda: fake.clock[0], sleep=fake.sleep))
    monkeypatch.setattr(service.sys, "platform", "darwin")
    return fake.calls


def _targets(p):
    from ttp import service
    uid = os.getuid()
    return tuple(f"gui/{uid}/{service.launchd_label(p, wd)}" for wd in (False, True))


def test_the_daemon_and_watchdog_plists_run_standard_and_tunnels_stay_background(env, monkeypatch):
    """ProcessType Background puts the daemon and every child (workers, git, pytest) on efficiency cores
    with throttled I/O: the daemon is Standard (its workers and checks stay niced) and keeps
    AbandonProcessGroup. The watchdog is Standard too: on a loaded host a Background one is starved past
    the hang it should end. Kept tunnels stay Background."""
    import plistlib
    from ttp import service, tunnel
    p = make(env)
    monkeypatch.setenv("HOME", str(env["tmp"] / "userhome"))
    calls = _launchd_calls(monkeypatch)
    assert service._install_launchd(p).endswith(" with a watchdog"), calls
    daemon, watchdog = (plistlib.loads(service._agent(p, wd).read_bytes()) for wd in (False, True))
    assert daemon["ProcessType"] == "Standard" and daemon["AbandonProcessGroup"] is True, daemon
    assert watchdog["ProcessType"] == "Standard", watchdog
    assert tunnel.launchd_plist("host-a", ["ssh", "host-a"])["ProcessType"] == "Background"


@pytest.mark.parametrize("old", [{"ProcessType": "Background", "AbandonProcessGroup": True},
                                 {"ProcessType": "Background"}, {"ProcessType": "Standard"}])
def test_an_upgrade_over_an_old_daemon_plist_rewrites_it_standard_and_reloads_it(env, monkeypatch, old):
    """`ttp upgrade` restarts through restart_service: a daemon plist an older tt-project installed
    (Background, or without AbandonProcessGroup) gets DAEMON_KEYS, keeps its other keys, and is
    reloaded by bootout and bootstrap (kickstart keeps the loaded job). An older Background watchdog
    gets WATCHDOG_KEYS and its own reload; a second restart only kickstarts."""
    import plistlib
    from ttp import service
    p = make(env)
    monkeypatch.setenv("HOME", str(env["tmp"] / "userhome"))
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    calls = _launchd_calls(monkeypatch, _FakeLaunchd(loaded=_targets(p)))
    for wd in (False, True):
        f = service._agent(p, wd)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(plistlib.dumps({"Label": service.launchd_label(p, wd), "Extra": "kept",
                                      **(old if not wd else {"ProcessType": "Background"})}))
    uid, label = os.getuid(), service.launchd_label(p)
    assert service.restart_service(p) == "restarted"
    job = plistlib.loads(service._agent(p).read_bytes())
    assert job == {"Label": label, "Extra": "kept", "ProcessType": "Standard", "AbandonProcessGroup": True}, job
    assert plistlib.loads(service._agent(p, True).read_bytes())["ProcessType"] == "Standard"
    wd_target = _targets(p)[1]
    reload_wd = [("launchctl", "bootout", wd_target),
                 ("launchctl", "bootstrap", f"gui/{uid}", str(service._agent(p, True)))]
    assert calls == reload_wd + ([("launchctl", "bootout", f"gui/{uid}/{label}"),
                                  ("launchctl", "bootstrap", f"gui/{uid}", str(service._agent(p)))]
                                 if old != {"ProcessType": "Standard", "AbandonProcessGroup": True} else
                                 [("launchctl", "kickstart", "-k", f"gui/{uid}/{label}")]), calls
    calls.clear()
    assert service.restart_service(p) == "restarted"
    assert calls == [("launchctl", "kickstart", "-k", f"gui/{uid}/{label}")], calls


def test_the_daemon_reloading_its_own_rewritten_plist_does_it_from_a_new_session(env, monkeypatch):
    """The daemon (or a worker under it) restarting itself: bootout would end the caller before its
    bootstrap, so both run in a new session, which waits for the unload and retries the bootstrap. From the
    watchdog's job they run in the foreground; a bootstrap refused is reported, never a hand start, and the
    watchdog never rewrites or boots out its own job."""
    import plistlib
    from ttp import service
    p = make(env)
    monkeypatch.setenv("HOME", str(env["tmp"] / "userhome"))
    calls = _launchd_calls(monkeypatch, _FakeLaunchd(loaded=_targets(p)))
    spawned, popen = [], []
    monkeypatch.setattr(service, "_spawn", lambda p: spawned.append(p))
    monkeypatch.setattr(service.subprocess, "Popen", lambda argv, **kw: popen.append((argv, kw)))

    def old():
        f = service._agent(p)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(plistlib.dumps({"Label": service.launchd_label(p), "ProcessType": "Background"}))
    label = service.launchd_label(p)
    old()
    service._agent(p, watchdog=True).write_bytes(plistlib.dumps({"Label": "w", "ProcessType": "Background"}))
    monkeypatch.setenv("XPC_SERVICE_NAME", label)
    assert service.restart_service(p) == "restarted" and not spawned
    (argv, kw), = popen
    assert argv[:2] == ["sh", "-c"] and kw["start_new_session"], popen
    target = f"gui/{os.getuid()}/{label}"
    assert argv[2].startswith(f"launchctl bootout {target} ") and str(service._agent(p)) in argv[2]
    assert argv[2].index(f"while launchctl print {target} ") < argv[2].index("launchctl bootstrap"), argv[2]
    # The watchdog plist was rewritten and reloaded from the daemon (not its own job): calls are its reload.
    assert [c[1] for c in calls] == ["bootout", "bootstrap"] and calls[0][2] == _targets(p)[1], calls
    old()
    service._agent(p, watchdog=True).write_bytes(plistlib.dumps({"Label": "w", "ProcessType": "Background"}))
    popen.clear()
    calls.clear()
    monkeypatch.setenv("XPC_SERVICE_NAME", service.launchd_label(p, watchdog=True))
    fake = _FakeLaunchd(loaded=_targets(p), refuse=99)
    _launchd_calls(monkeypatch, fake)
    said = service.restart_service(p)
    assert said != "restarted" and "Bootstrap failed: 5" in said, said
    assert not spawned and not popen, "a refused bootstrap started the daemon by hand"
    # Its reload's bootstrap tried BOOTSTRAP_TRIES times, then the not-loaded fallback's as often.
    assert [c[1] for c in fake.calls] == ["bootout"] + ["bootstrap"] * (2 * service.BOOTSTRAP_TRIES), fake.calls
    assert fake.calls[0][2] == target, "the watchdog booted out its own job"
    assert "not started by hand" in (p.logs / "daemon.out").read_text()
    assert plistlib.loads(service._agent(p).read_bytes())["ProcessType"] == "Standard"
    assert plistlib.loads(service._agent(p, True).read_bytes())["ProcessType"] == "Background", \
        "the watchdog rewrote its own plist from inside its job"


@pytest.mark.parametrize("pris, plist_type, want, cleared", [
    ([4, 31], None, "normal (pri 31; left the background priority it inherited from its starter)", True),
    ([4, 31], "Standard", "normal (pri 31; left the background priority it inherited from its starter)", True),
    ([31], "Standard", "normal (pri 31)", False),
    ([4], "Background", "background (pri 4; its launchd plist sets ProcessType Background)", False),
    ([None], None, "unknown (ps could not read it)", False)])
def test_a_daemon_started_from_a_background_parent_leaves_background_unless_its_plist_says_so(
        env, monkeypatch, pris, plist_type, want, cleared):
    """The start log reports the priority `ps` reads (what the kernel applies), not getpriority's darwin
    background flag, which misses launchd's Background process type. A ProcessType Background the user or
    a coordinator set in its plist is kept."""
    import plistlib
    from ttp import service
    monkeypatch.setattr(service.sys, "platform", "darwin")
    left = []
    monkeypatch.setattr(service, "_ps_pri", lambda pid=None: pris[min(len(left), len(pris) - 1)])
    monkeypatch.setattr(service, "_leave_darwin_bg", lambda: left.append(1))
    plist = env["tmp"] / "agent.plist"
    if plist_type:
        plist.write_bytes(plistlib.dumps({"Label": "x", "ProcessType": plist_type}))
    assert service.leave_background(plist if plist_type else None) == f"cpu priority: {want}"
    assert left == ([1] if cleared else [])


def test_a_daemon_still_background_without_its_plist_saying_so_logs_a_warning(env, monkeypatch):
    """launchd's Background process type survives setpriority: the log says so, never 'normal'."""
    from ttp import service
    monkeypatch.setattr(service.sys, "platform", "darwin")
    monkeypatch.setattr(service, "_ps_pri", lambda pid=None: 4)
    monkeypatch.setattr(service, "_leave_darwin_bg", lambda: None)
    out = service.leave_background(None)
    assert out.startswith("warning: cpu priority: background (pri 4)") and "normal" not in out, out


def test_off_macos_leave_background_does_nothing(env, monkeypatch):
    from ttp import service
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service, "_ps_pri", lambda pid=None: pytest.fail("read on linux"))
    assert service.leave_background(None) == ""


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("taskpolicy"), reason="macOS taskpolicy only")
def test_on_macos_a_process_started_under_taskpolicy_b_leaves_it_and_says_so(env):
    """taskpolicy -b (a cron or shell start at background priority; not the watchdog, whose launchd
    Background type is the next test's): setpriority clears it, and the report matches ps."""
    code = ("from ttp import service; print(service._ps_pri()); print(service.leave_background(None)); "
            "print(service._ps_pri())")
    r = subprocess.run(["taskpolicy", "-b", sys.executable, "-c", code], capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(RUNTIME)}, timeout=60)
    before, said, after = r.stdout.split("\n")[:3]
    assert int(before) <= 4 < int(after), r.stdout + r.stderr
    assert said == f"cpu priority: normal (pri {after}; left the background priority it inherited from its starter)"


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("launchctl"), reason="macOS launchd only")
def test_on_macos_under_a_real_launchd_background_agent_the_reported_priority_matches_ps(env):
    """The watchdog runs as a launchd agent with ProcessType Background. A process started that way (as a
    hand restart from the watchdog would be) reports the priority ps reads, not 'normal' while at pri 4."""
    import plistlib
    import uuid
    label = f"com.tt-project.test-prio.{uuid.uuid4().hex[:12]}"
    out, plist = env["tmp"] / "probe.out", env["tmp"] / f"{label}.plist"
    code = ("import os, subprocess; from ttp import service; said = service.leave_background(None); "
            "pri = subprocess.run(['ps', '-o', 'pri=', '-p', str(os.getpid())], capture_output=True, "
            f"text=True).stdout.strip(); open({str(out)!r}, 'w').write(said + '\\n' + pri + '\\n')")
    plist.write_bytes(plistlib.dumps({
        "Label": label, "ProgramArguments": [sys.executable, "-c", code], "ProcessType": "Background",
        "RunAtLoad": True, "EnvironmentVariables": {"PYTHONPATH": str(RUNTIME)},
        "StandardErrorPath": str(env["tmp"] / "probe.err")}))
    domain = f"gui/{os.getuid()}"
    try:
        r = subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            pytest.skip(f"no launchd gui domain here: {r.stderr.strip()}")
        deadline = time.time() + 60
        while time.time() < deadline and len(out.read_text().splitlines() if out.exists() else []) < 2:
            time.sleep(0.2)
        said, pri = out.read_text().splitlines()[:2]
    finally:
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True, timeout=30)
        plist.unlink(missing_ok=True)
    assert f"(pri {pri}" in said, (said, pri)
    assert ("normal" in said.split("(")[0]) == (int(pri) > 4), (said, pri)


class _PriorityChecked(BaseException):
    pass


def test_the_daemon_leaves_background_at_start_before_any_worker_with_its_own_plist(env, monkeypatch):
    """Every restart route (launchd kickstart or reload, the hand fallback the watchdog calls, cron)
    starts `python -m ttp.daemon`, whose run() sets its priority from its own plist before it starts any
    run, and logs the priority it runs at."""
    from ttp import service
    from ttp.daemon import Daemon
    p = make(env)
    seen = []

    def check(plist):
        seen.append(plist)
        raise _PriorityChecked
    monkeypatch.setattr(service, "leave_background", check)
    try:
        Daemon(p.base).run()
    except _PriorityChecked:
        pass
    assert seen == [service._agent(p)], seen
    assert not p.db.q("SELECT id FROM runs"), "a run started before the daemon set its priority"


def _darwin_agent(env, monkeypatch, plist=True):
    import plistlib
    from ttp import service
    p = make(env)
    monkeypatch.setenv("HOME", str(env["tmp"] / "userhome"))
    monkeypatch.setattr(service.sys, "platform", "darwin")
    if plist:
        f = service._agent(p)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(plistlib.dumps({"Label": service.launchd_label(p), **service.DAEMON_KEYS}))
    monkeypatch.setattr(service, "refresh", lambda p: False)   # its plists are current
    popen = []
    monkeypatch.setattr(service.subprocess, "Popen", lambda argv, **kw: popen.append(argv))
    return p, popen


def test_a_restart_of_a_not_loaded_agent_bootstraps_its_plist_and_never_starts_the_daemon_by_hand(env, monkeypatch):
    """The watchdog (Background) calls restart_service: when kickstart finds the agent not loaded, the
    daemon is started by launchd from its plist (its ProcessType), not as a child of the watchdog."""
    from ttp import service
    p, popen = _darwin_agent(env, monkeypatch)
    calls = []

    def run(*a):
        calls.append(a[:2])
        return subprocess.CompletedProcess(a, 113 if a[1] == "kickstart" and "-k" in a else 0, "", "")
    monkeypatch.setattr(service, "_run", run)
    assert service.restart_service(p) == "restarted"
    assert calls == [("launchctl", "kickstart"), ("launchctl", "bootstrap"), ("launchctl", "kickstart")], calls
    assert popen == [], "the daemon was started by hand from the caller"


def test_a_restart_without_a_plist_starts_the_daemon_module_by_hand_as_cron_does(env, monkeypatch):
    """With no launchd agent installed a restart starts the daemon by hand, as cron's lines do, and logs
    why; both start the daemon module, whose start reports the priority it runs at."""
    from ttp import service
    p, popen = _darwin_agent(env, monkeypatch, plist=False)
    monkeypatch.setattr(service, "_run", lambda *a: pytest.fail(f"launchctl without a plist: {a}"))
    assert service.restart_service(p) == "restarted"
    assert "no launchd agent is installed" in (p.logs / "daemon.out").read_text()
    (argv,), daemon = popen, " ".join(shlex.quote(a) for a in service.daemon_argv(p))
    assert argv[:2] == ["sh", "-c"] and daemon in argv[2], argv
    assert service.daemon_argv(p)[1:3] == ["-m", "ttp.daemon"]
    assert all(daemon in line for line in service._cron_lines(p))


def test_a_hand_started_daemon_never_inherits_its_starters_run_env(env, monkeypatch):
    """A restart or upgrade run from a worker or coordinator shell starts the project's daemon by hand
    (no service): it must not inherit that run's TTP_ variables (role, run id, project) or its agent's
    per-command env file, as a service or cron start would not. An inherited CLAUDE_ENV_FILE naming the
    starter's loopproxy.sh broke every Bash call of the new daemon's workers. The run is the project's
    own: a run of another project is refused before any start (test_a_run_of_another_project_*)."""
    from ttp import hoststate, service
    p = make(env)
    popen = []
    monkeypatch.setattr(service.subprocess, "Popen", lambda argv, **kw: popen.append((argv, kw)))
    leaked = {"TTP_ROLE": "reviewer", "TTP_RUN_ID": "16596", "TTP_PROJECT": str(p.base),
              "TTP_RUN_DIR": "/other/run", "CLAUDE_ENV_FILE": "/other/ttp/loopproxy.sh",
              "TTP_PREV_CLAUDE_ENV_FILE": "/other/ttp/loopproxy.sh", "CLAUDECODE": "1",
              "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
    for k, v in leaked.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv(hoststate.MARKER, str(env["tmp"] / "hoststate"))
    service._spawn(p)
    [(argv, kw)] = popen
    assert argv[:2] == ["sh", "-c"] and kw["start_new_session"] is True
    assert not set(leaked) & set(kw["env"]), sorted(set(leaked) & set(kw["env"]))
    assert kw["env"]["SSH_AUTH_SOCK"] == "/tmp/agent.sock"
    assert kw["env"][hoststate.MARKER] == str(env["tmp"] / "hoststate")   # a test's fake host state stays
    monkeypatch.setenv("TTP_HOME", str(env["tmp"] / "home"))
    service._spawn(p)
    assert popen[-1][1]["env"]["TTP_HOME"] == str(env["tmp"] / "home")   # a host-wide setting stays


def _svc_run_of(env, monkeypatch, same=False):
    """A project and this process in a run (TTP_RUN_ID) of another project, or of the same one."""
    from ttp import service
    p = make(env)
    monkeypatch.setenv("TTP_RUN_ID", "16840")
    monkeypatch.setenv("TTP_PROJECT", str(p.base if same else env["tmp"] / "other" / "tt-project"))
    real = service.subprocess.Popen

    def popen(argv, *a, **kw):
        if list(argv[:2]) == ["sh", "-c"] and "ttp.daemon" in str(argv):
            pytest.fail(f"a daemon was started: {argv}")
        return real(argv, *a, **kw)
    monkeypatch.setattr(service.subprocess, "Popen", popen)
    return p, service


def test_a_run_of_another_project_never_starts_restarts_or_reinstalls_this_projects_daemon(env, monkeypatch):
    """A worker, review or coordinator shell of one project upgrading or repairing another must not start,
    restart or reinstall that project's daemon or services: each refusal names the rule."""
    from ttp import cli, watchdog
    p, service = _svc_run_of(env, monkeypatch)
    for call in (service._spawn, service.install):
        with pytest.raises(service.ForeignRun, match="never starts, restarts or reinstalls another project"):
            call(p)
    assert service.NO_FOREIGN_START in service.restart_service(p)
    res = service.restart(p, restart_fn=lambda q: pytest.fail("restarted from another project's run"))
    assert res.outcome == "refused" and service.NO_FOREIGN_START in res
    ok, why = watchdog._restart(p, 4242, 0)
    assert not ok and service.NO_FOREIGN_START in why
    for cmd in ("start", "restart"):
        with pytest.raises(SystemExit) as e:
            cli.main([cmd, "demo"])
        assert e.value.code == 2
    # Its own run, the daemon, cron and a push batch (no TTP_RUN_ID) are not foreign.
    assert service.foreign_refusal(p, "start")
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    assert not service.foreign_refusal(p, "start")
    monkeypatch.setenv("TTP_PROJECT", str(env["tmp"] / "other" / "tt-project"))
    monkeypatch.delenv("TTP_RUN_ID")
    assert not service.foreign_refusal(p, "start")


def test_an_upgrade_never_starts_a_stopped_daemon_and_asks_another_projects_running_one_to_restart_itself(env, monkeypatch):
    """`ttp upgrade` (and so a push's deploy) applies the files and leaves a stopped daemon stopped, for its
    next start; from another project's run a running daemon is asked to restart itself, never restarted."""
    from ttp import upjournal
    p, service = _svc_run_of(env, monkeypatch)
    monkeypatch.setattr(service, "restart", lambda *a, **kw: pytest.fail("restart from an upgrade"))
    assert service.daemon_stopped.real(p), "a test project has no daemon"
    monkeypatch.setattr(service, "daemon_stopped", lambda q: True)
    res = service.restart_running(p)
    assert res.outcome == "stopped" and "not started" in res
    asked = []
    monkeypatch.setattr(service, "daemon_stopped", lambda q: False)
    monkeypatch.setattr(service, "request_restart", lambda q, why, *a, **kw: asked.append(why) or service._said(why, "running"))
    assert service.restart_running(p).outcome == "running"
    assert asked and service.NO_FOREIGN_START in asked[0]
    # Its own run restarts it the usual way.
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    monkeypatch.setattr(service, "restart", lambda q, **kw: service._said("restarted", "running"))
    assert service.restart_running(p) == "restarted" and len(asked) == 1
    # A journalled upgrade a later run finishes leaves a stopped daemon stopped too.
    upjournal.begin(p, "upgrade")
    upjournal.step(p, "merged", base="x", merged="y")
    monkeypatch.setattr(upjournal, "dead", lambda rec: True)
    monkeypatch.setattr(upjournal, "_daemon_up", lambda q: False)
    monkeypatch.setattr(upjournal, "_put_back", lambda *a: [])
    monkeypatch.setattr(upjournal, "_touched", lambda *a: [])
    line = upjournal.recover(p, restart=lambda q: pytest.fail("recover started the daemon"), log=lambda m: None)
    assert "not started" in line, line


def test_a_project_stopped_on_purpose_is_left_out_of_deploys_rollout_counts_and_deploy_alerts(env, tmp_path, monkeypatch):
    """A project whose daemon was stopped on purpose (no service, no daemon) gets no verdict, no place in
    `ttp deployed`'s count and no deploy alert: one "stopped on purpose" line instead, until it starts again."""
    from ttp import deploy, overview, service
    p = make(env)
    monkeypatch.setattr(service, "installed", lambda q: None)
    monkeypatch.setattr(service, "daemon_stopped", lambda q: True)
    assert service.stopped_on_purpose(p)
    monkeypatch.setattr(service, "installed", lambda q: {"kind": "systemd", "watchdog": True})
    assert not service.stopped_on_purpose(p), "a service keeps it: not stopped on purpose"
    monkeypatch.setattr(service, "installed", lambda q: None)
    real = service.stopped_at.real
    assert not real("x", {}, {}) and not real("x", {"dir": "/nowhere"}, {"daemon_alive": True})
    assert not real("x", {"dir": "/nowhere"}, {"upgrading": True}), "its own upgrade restarts it"
    assert real("x", {"dir": "/nowhere"}, {"daemon_alive": False})
    _deploy_lib("0.5.0")
    _deploy_project(tmp_path, "alpha", "0.4.9")
    _deploy_project(tmp_path, "beta", "0.4.9")
    stopped = set()
    monkeypatch.setattr(service, "stopped_at", lambda n, e, row: n in stopped)
    now = time.time()
    deploy.record(p, overview.deployed(names=["alpha", "beta"]), now)   # beta's check opens while it runs
    stopped.add("beta")
    report = overview.deployed()
    names = [r["name"] for r in report["projects"]]
    assert "alpha" in names and "beta" not in names and report["stopped"] == ["beta"]
    assert f"beta\t{service.STOPPED_ON_PURPOSE}" in report["text"]
    assert f" of {len(names)} running it" in report["text"] or f"all {len(names)} project" in report["text"]
    pages = []
    deploy.tick(p, lambda key, text, severity, **_: pages.append(key), now + 10 * deploy.GRACE_S)
    beta = [r for r in (p.db.kv(deploy.CHECKS) or {}).values() if r.get("name") == "beta"]
    assert beta and all(r.get("closed") and r.get("outcome") == "stopped" for r in beta)
    assert not any("beta" in k for k in pages) and not deploy.holds_behind(p.db, "beta", now + 10 * deploy.GRACE_S)
    named = overview.deployed(names=["beta"])
    assert [r["name"] for r in named["projects"]] == ["beta"], "named on purpose: still checked"


def test_a_restart_launchd_refuses_is_reported_and_never_starts_the_daemon_by_hand(env, monkeypatch):
    """A hand start runs outside launchd at its starter's priority (nice 19 under a niced caller) with no
    KeepAlive: when launchd refuses the agent the restart fails with launchctl's own words, logged, and
    `ttp restart` reports it."""
    from ttp import service
    p, popen = _darwin_agent(env, monkeypatch)
    fake = _FakeLaunchd(refuse=99)
    _launchd_calls(monkeypatch, fake)
    said = service.restart_service(p)
    assert said != "restarted" and "Bootstrap failed: 5: Input/output error" in said, said
    assert popen == [], "the daemon was started by hand"
    log = (p.logs / "daemon.out").read_text()
    assert "restart failed, the daemon was not started by hand" in log and "Input/output error" in log, log


def test_a_reload_waits_for_the_bootout_to_unload_the_job_before_its_bootstrap(env, monkeypatch):
    """`launchctl bootout` returns while launchd still ends the job's processes: a bootstrap at once fails
    ("Input/output error") and leaves the agent unloaded. The reload polls `launchctl print` until the
    label is gone, then bootstraps once."""
    from ttp import service
    p, popen = _darwin_agent(env, monkeypatch)
    daemon_t = _targets(p)[0]
    fake = _FakeLaunchd(loaded={daemon_t}, linger=4)
    calls = _launchd_calls(monkeypatch, fake)
    r = service._reload(service.launchd_label(p), service._agent(p))
    assert r.returncode == 0, r
    assert [c[1] for c in calls] == ["bootout", "bootstrap"], calls
    assert daemon_t in fake.loaded and fake.prints >= 5 and not popen


def test_a_reload_whose_job_never_unloads_gives_up_within_its_bound_and_says_so(env, monkeypatch):
    from ttp import service
    p, _ = _darwin_agent(env, monkeypatch)
    fake = _FakeLaunchd(loaded={_targets(p)[0]}, linger=None)
    calls = _launchd_calls(monkeypatch, fake)
    r = service._reload(service.launchd_label(p), service._agent(p))
    assert r.returncode != 0 and f"still loaded {service.UNLOAD_WAIT_S}s" in r.stderr, r
    assert [c[1] for c in calls] == ["bootout"], "it bootstrapped a job still loaded"
    assert service.UNLOAD_WAIT_S <= fake.clock[0] - 1000 <= service.UNLOAD_WAIT_S + 1, fake.clock


def test_a_bootstrap_is_retried_and_a_job_already_loaded_counts_as_loaded(env, monkeypatch):
    from ttp import service
    p, _ = _darwin_agent(env, monkeypatch)
    label, plist = service.launchd_label(p), service._agent(p)
    fake = _FakeLaunchd(refuse=service.BOOTSTRAP_TRIES - 1)
    _launchd_calls(monkeypatch, fake)
    assert service.bootstrap(label, plist).returncode == 0
    assert [c[1] for c in fake.calls] == ["bootstrap"] * service.BOOTSTRAP_TRIES, fake.calls
    fake = _FakeLaunchd(loaded={_targets(p)[0]})   # KeepAlive or another restart loaded it first
    _launchd_calls(monkeypatch, fake)
    assert service.bootstrap(label, plist).returncode == 0
    assert [c[1] for c in fake.calls] == ["bootstrap"], fake.calls


def test_an_install_over_a_job_still_ending_waits_and_loads_both_agents(env, monkeypatch):
    from ttp import service
    p = make(env)
    monkeypatch.setenv("HOME", str(env["tmp"] / "userhome"))
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    fake = _FakeLaunchd(loaded=_targets(p), linger=3)
    _launchd_calls(monkeypatch, fake)
    said = service._install_launchd(p)
    assert said.endswith(" with a watchdog") and "failed" not in said, said
    assert fake.loaded == set(_targets(p))


def test_the_watchdog_never_reinstalls_its_own_job_from_inside_it(env, monkeypatch):
    import plistlib
    from ttp import service
    p = make(env)
    monkeypatch.setenv("HOME", str(env["tmp"] / "userhome"))
    calls = _launchd_calls(monkeypatch, _FakeLaunchd(loaded=_targets(p)))
    monkeypatch.setenv("XPC_SERVICE_NAME", service.launchd_label(p, watchdog=True))
    assert "this runs inside it" in service._install_launchd_watchdog(p)
    assert calls == [] and not service._agent(p, watchdog=True).exists()


def test_the_watchdog_bootstraps_an_unloaded_agent_after_ending_a_hung_daemon(env, monkeypatch):
    """KeepAlive restarts a daemon only while its agent is loaded: after a bootout whose bootstrap failed
    the watchdog's restart (and its look when no daemon runs) bootstraps the agent from its plist."""
    from ttp import service, watchdog
    p, popen = _darwin_agent(env, monkeypatch)
    fake = _FakeLaunchd()   # the agent is not loaded
    _launchd_calls(monkeypatch, fake)
    monkeypatch.setattr(service, "installed", lambda p: {"kind": "launchd"})
    monkeypatch.setattr(watchdog, "_end", lambda pid, grace: True)
    ok, how = watchdog._restart(p, 424242, 0)
    assert ok and "bootstrapped its unloaded launchd agent" in how, how
    assert _targets(p)[0] in fake.loaded and not popen
    ok, how = watchdog._restart(p, 424242, 0)   # loaded: KeepAlive does it, nothing run
    assert ok and "its launchd service starts a new daemon" in how and [c[1] for c in fake.calls] == ["bootstrap"]
    fake.loaded.clear()
    fake.refuse = 99
    ok, how = watchdog._restart(p, 424242, 0)
    assert not ok and "not loaded" in how and "Input/output error" in how, how
    fake.refuse, fake.calls[:] = 0, []
    monkeypatch.setattr(watchdog, "check", lambda p: "not running")
    monkeypatch.setattr(service, "check_deferred", lambda p, budget_s: None)
    monkeypatch.setattr(watchdog.sys, "argv", ["watchdog", str(p.base)])
    assert watchdog.main() == 0
    assert [c[1] for c in fake.calls] == ["bootstrap"] and _targets(p)[0] in fake.loaded, fake.calls


def test_a_reload_from_inside_its_job_waits_for_the_unload_and_retries_its_bootstrap(env, monkeypatch, tmp_path):
    """The reload a daemon runs on itself goes to a shell in a new session: run that script against a
    fake launchctl on PATH whose bootout lingers, then one that always refuses."""
    from ttp import service
    p = make(env)
    p.logs.mkdir(parents=True, exist_ok=True)
    bin_, st = tmp_path / "bin", tmp_path / "state"
    bin_.mkdir()
    st.mkdir()
    (bin_ / "launchctl").write_text(f"""#!/bin/sh
s={shlex.quote(str(st))}
echo "$1" >> "$s/log"
case "$1" in
print) if [ -f "$s/linger" ]; then n=$(cat "$s/linger"); if [ "$n" -gt 0 ]; then echo $((n-1)) > "$s/linger"; exit 0; fi
         rm -f "$s/linger" "$s/loaded"; fi; [ -f "$s/loaded" ] && exit 0; exit 113;;
bootout) echo 2 > "$s/linger"; exit 0;;
bootstrap) if [ -f "$s/refuse" ] || [ -f "$s/loaded" ] || [ -f "$s/linger" ]; then
             echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; fi; touch "$s/loaded"; exit 0;;
esac
""")
    (bin_ / "launchctl").chmod(0o755)
    environ = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}
    (st / "loaded").touch()
    script = service._reload_script("gui/501/x", "gui/501", service._agent(p), p.logs / "daemon.out")
    assert subprocess.run(["sh", "-c", script], env=environ, timeout=30).returncode == 0
    assert (st / "log").read_text().split() == ["bootout", "print", "print", "print", "bootstrap"]
    assert (st / "loaded").exists()
    (st / "refuse").touch()
    (st / "log").unlink()
    monkeypatch.setattr(service, "BOOTSTRAP_TRIES", 2)
    script = service._reload_script("gui/501/x", "gui/501", service._agent(p), p.logs / "daemon.out")
    assert subprocess.run(["sh", "-c", script], env=environ, timeout=30).returncode == 1
    assert (st / "log").read_text().split().count("bootstrap") == 2
    assert "reload of gui/501/x failed: launchctl bootstrap: Bootstrap failed: 5" in (p.logs / "daemon.out").read_text()


def test_a_units_daemon_waits_for_its_outside_daemon_instead_of_restart_looping(env, monkeypatch):
    """cell unit_no_restart_loop: the unit's daemon that finds this project's daemon running outside the unit
    (started from an ssh session's scope) waits, feeding the watchdog, and takes over once it exits; it never
    exits 1 for Restart=always to relaunch every 10 s. Outside a unit, or for another folder's daemon, it
    does not wait. The unit's restart asks only that outside daemon (the pid in daemon.pid) to stop."""
    import os
    from ttp import daemon as dm, projectremove, service
    p = make(env)
    (p.state / "daemon.pid").write_text("777777")
    d = dm.Daemon(p.base)
    monkeypatch.setattr(dm, "OUTSIDE_WAIT_S", 0)
    monkeypatch.setattr(dm, "_alive", lambda pid: pid == 777777)
    monkeypatch.setattr(projectremove, "pid_dir", lambda pid: p.base)
    beats = []
    monkeypatch.setattr(dm, "sd_notify", lambda msg, addr: beats.append(msg) or True)
    tries = iter([False, False, True])
    monkeypatch.setattr(d, "_single_instance", lambda: next(tries))
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    assert d._await_outside_daemon(p.state / "daemon.pid") is False   # a shell start: no unit, no wait
    monkeypatch.setenv("INVOCATION_ID", "abc")
    assert d._await_outside_daemon(p.state / "daemon.pid") is True and beats == ["WATCHDOG=1"] * 3
    monkeypatch.setattr(projectremove, "pid_dir", lambda pid: env["home"] / "elsewhere" / "tt-project")
    assert d._await_outside_daemon(p.state / "daemon.pid") is False   # another folder's daemon: never waited on
    # the unit's restart ends only the outside daemon named in daemon.pid, and only when it is outside the unit
    monkeypatch.setattr(projectremove, "pid_dir", lambda pid: p.base)
    monkeypatch.setattr(dm, "_is_daemon", lambda pid: pid == 777777)
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(service, "_manager_view", lambda q: (0.0, 555))
    assert service._end_outside_daemon(p, wait_s=0) == 777777 and killed == [(777777, 15)]
    killed.clear()
    monkeypatch.setattr(service, "_manager_view", lambda q: (0.0, 777777))   # it is the unit's own main process
    assert service._end_outside_daemon(p, wait_s=0) is None and not killed
    monkeypatch.setattr(service, "_manager_view", lambda q: (0.0, 555))
    monkeypatch.setattr(dm, "_is_daemon", lambda pid: False)   # a recycled pid: no daemon, never signalled
    assert service._end_outside_daemon(p, wait_s=0) is None and not killed


def test_an_upgrades_restart_stops_waiting_at_its_budget_and_leaves_the_rest_pending(env, monkeypatch):
    """`ttp upgrade` must not wait silently past its caller's limit: past budget_s the restart is left pending
    for the watchdog (outcome `deferred`, nothing rolled back), whether the old daemon is still stopping or the
    new one is not yet confirmed, and the waits it makes are stated first."""
    from ttp import service
    p = make(env)
    monkeypatch.setattr(service, "_manager_view", lambda q: (120.0, None))
    line = service.restart_waits_line(p, 420)
    assert f"up to {120 + service.STOP_MARGIN_S:.0f}s" in line and "stops waiting after 420s" in line
    seen, deferred = [], []
    monkeypatch.setattr(service, "foreign_refusal", lambda q, what: None)
    monkeypatch.setattr(service, "occupied", lambda q: None)
    monkeypatch.setattr(service, "_running_daemons", lambda q, m: set())
    monkeypatch.setattr(service, "_defer", lambda *a, **kw: deferred.append(a))
    monkeypatch.setattr(service, "_roll_back", lambda *a, **kw: pytest.fail("a slow upgrade is not a broken daemon"))
    monkeypatch.setattr(service, "_judge_start", lambda q, t0, old, stop_s, wait_s, tick, until=None:
                        seen.append(until) or ("unconfirmed", 0.0, set()))
    t0 = time.time()
    res = service.restart(p, wait_s=1, restart_fn=lambda q: "restarted", budget_s=420)
    assert res.outcome == "deferred" and "420s limit" in res and deferred
    assert abs(seen[0] - (t0 + 420 - service.JUDGE_MARGIN_S)) < 5
    seen.clear()
    monkeypatch.setattr(service, "_judge_start", lambda q, t0, old, stop_s, wait_s, tick, until=None:
                        seen.append(until) or ("running", 0.0, set()))
    assert service.restart(p, wait_s=1, restart_fn=lambda q: "restarted").outcome == "running"
    assert seen == [None], "no budget keeps the unbounded waits"


def test_restart_running_passes_the_upgrade_budget_to_restart(env, monkeypatch):
    from ttp import service
    p = make(env)
    got = []
    monkeypatch.setattr(service, "daemon_stopped", lambda q: False)
    monkeypatch.setattr(service, "foreign_run", lambda q: None)
    monkeypatch.setattr(service, "restart", lambda q, **kw: got.append(kw) or service._said("restarted", "running"))
    monkeypatch.setattr(service, "restart_waits_line", lambda q, b: "waits")
    service.restart_running(p, 420)
    service.restart_running(p)
    assert got == [{"budget_s": 420}, {"budget_s": None}]


def test_upgrade_output_is_flushed_line_by_line(tmp_path):
    """A kill of a timed-out `ttp upgrade` (a pipe or file buffers stdout) must not drop its progress lines."""
    import io
    from ttp import cli
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8")
    out.write("early")
    assert raw.getvalue() == b""
    cli._line_buffered(out)
    out.write(" line\n")
    assert raw.getvalue() == b"early line\n"
    cli._line_buffered(object())    # a stream that cannot be reconfigured is left alone
