# Orphaned remote `ttp checks` run tests of tests/test_tt_project_runtime.py, which runs this file in its
# own namespace (see _include_cases there): helpers, fixtures and imports come from that file (the fake ssh
# from remotecheck_cases). Every process stopped here is one the test started itself, in a group of its own.
from __future__ import annotations

# A stand-in for a check's process on the host: a session (and group) of its own, its pid in OC_PID,
# then sleeps in the folder it was started in.
_OC_SLEEPER = ("import os, sys, time\nos.setsid()\nopen(sys.argv[1] + '.tmp', 'w').write(str(os.getpid()))\n"
               "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\ntime.sleep(120)\n")


def _oc_checkout(remote, name, owner, age_s=600):
    d = remote / f"ttp-check.{name}"
    (d / ".git").mkdir(parents=True)
    (d / ".git" / "ttp-owner").write_text(owner + "\n")
    t = time.time() - age_s
    os.utime(d, (t, t))
    return d


def _oc_sleep_in(d, tmp_path):
    pidf = tmp_path / f"{d.name}.pid"
    proc = subprocess.Popen([sys.executable, "-c", _OC_SLEEPER, str(pidf)], cwd=d, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 10
    while not pidf.exists() and time.time() < deadline:
        time.sleep(0.05)
    return proc


def _oc_env(tmp_path, monkeypatch):
    from ttp import remotecheck
    bin_, remote = _rc_fake_ssh(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_REMOTE_TMP", str(remote))
    monkeypatch.setattr(remotecheck, "paused", lambda host, where=None: "")
    return remote


def _oc_dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def test_a_remote_check_whose_local_owner_is_gone_is_stopped_by_its_group_and_its_folder_removed(tmp_path, monkeypatch):
    """The scan stops the process group of a checkout of this machine whose owner (pid and start time) is
    gone, and removes its folder; a checkout whose owner lives, one of another machine, and a young one stay."""
    from ttp import checkcap, orphanchecks
    remote = _oc_env(tmp_path, monkeypatch)
    tag = checkcap.host_tag()
    orphan = _oc_checkout(remote, "orphan", f"{tag} {_oc_dead_pid()} 12345")
    live = _oc_checkout(remote, "live", orphanchecks.owner_line())
    other = _oc_checkout(remote, "other", f"otherhst {_oc_dead_pid()} 12345")
    young = _oc_checkout(remote, "young", f"{tag} {_oc_dead_pid()} 12345", age_s=0)
    procs = {d.name: _oc_sleep_in(d, tmp_path) for d in (orphan, live, other, young)}
    try:
        assert [r["dir"] for r in orphanchecks.scan("box1", dry_run=True)] == [str(orphan)]
        assert procs[orphan.name].poll() is None and orphan.exists(), "a dry run stops nothing"
        (rec,) = orphanchecks.scan("box1")
        assert rec["dir"] == str(orphan) and rec["groups"] == str(procs[orphan.name].pid)
        assert "stopped orphaned check" in rec["text"] and "folder removed" in rec["text"]
        assert procs[orphan.name].wait(timeout=15) is not None and not orphan.exists()
        for d in (live, other, young):
            assert procs[d.name].poll() is None and d.exists(), d.name
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.kill()
            p.wait()


def test_a_remote_check_still_running_in_a_removed_checkout_is_stopped(tmp_path, monkeypatch):
    """A check whose folder was removed under it (its local side cleaned up while the run went on) has no
    owner left: the scan finds it by its working folder and stops its group."""
    from ttp import checkcap, orphanchecks
    remote = _oc_env(tmp_path, monkeypatch)
    gone = _oc_checkout(remote, "gone", orphanchecks.owner_line())
    proc = _oc_sleep_in(gone, tmp_path)
    try:
        shutil.rmtree(gone)
        (rec,) = orphanchecks.scan("box1")
        assert rec["dir"] == str(gone) and rec["groups"] == str(proc.pid)
        assert proc.wait(timeout=15) is not None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_a_removed_checkout_is_found_when_the_hosts_temp_folder_sits_in_a_ttp_check_folder(tmp_path, monkeypatch):
    """A spill run's own temp folder is <run>/.git/ttp-temp of a ttp-check.* folder: the scan names the removed
    checkout inside the temp folder, never that outer folder."""
    from ttp import orphanchecks
    _oc_env(tmp_path, monkeypatch)
    remote = tmp_path / "ttp-check.outer0001" / ".git" / "ttp-temp"
    remote.mkdir(parents=True)
    monkeypatch.setenv("FAKE_REMOTE_TMP", str(remote))
    gone = _oc_checkout(remote, "gone", orphanchecks.owner_line())
    proc = _oc_sleep_in(gone, tmp_path)
    try:
        shutil.rmtree(gone)
        (rec,) = orphanchecks.scan("box1")
        assert rec["dir"] == str(gone) and rec["groups"] == str(proc.pid)
        assert proc.wait(timeout=15) is not None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_a_remote_check_names_its_owner_and_its_cleanup_stops_what_the_run_left_behind(tmp_path):
    """remotecheck writes this machine's tag and its own pid into the checkout (outside the work tree), and
    once the run ends its cleanup stops a process the run left running there, not only removes the folder."""
    from ttp import checkcap
    repo = _rc_repo(tmp_path)
    out = tmp_path / "seen"
    out.mkdir()
    cmd = (f"cat .git/ttp-owner > {out}/owner; git status --porcelain > {out}/status; "
           f"{shlex.quote(sys.executable)} -c {shlex.quote(_OC_SLEEPER)} {out}/left </dev/null >/dev/null 2>&1 & "
           f"while [ ! -e {out}/left ]; do sleep 0.05; done")
    rc, said = _rc_run(tmp_path, repo, cmd)
    assert rc == 0, said
    tag, pid, start = (out / "owner").read_text().split()
    assert tag == checkcap.host_tag() and pid.isdigit() and start.isdigit()
    assert (out / "status").read_text() == ""
    left = int((out / "left").read_text())
    deadline = time.time() + 15
    while Path(f"/proc/{left}").exists() and time.time() < deadline:
        time.sleep(0.1)
    alive = Path(f"/proc/{left}").exists()
    if alive:
        os.kill(left, signal.SIGKILL)   # the test's own process
    assert not alive, "the process the run left behind is stopped by the cleanup"
    assert _rc_left(tmp_path) == []


def test_the_reap_finds_a_checkouts_processes_with_one_find_not_a_readlink_per_process(tmp_path):
    """The reap's scan of /proc is one find call where find has -lname, not a readlink fork per process of
    the account (on a busy host that ran the cleanup after every check for minutes); a folder name with glob
    characters matches only itself, so a sibling it would match as a pattern keeps running."""
    from ttp import orphanchecks
    if not Path("/proc/self/cwd").exists() or subprocess.run(
            ["find", "/proc/self/cwd", "-maxdepth", "0", "-lname", "x"], capture_output=True).returncode:
        pytest.skip("needs /proc and a find with -lname")
    remote = tmp_path / "remote"
    target = _oc_checkout(remote, "a*b", "x")
    sibling = _oc_checkout(remote, "aXb", "x")
    stub = tmp_path / "stub"
    stub.mkdir()
    calls = tmp_path / "readlink-calls"
    (stub / "readlink").write_text(f"#!/bin/sh\necho x >> {calls}\nexec /bin/readlink \"$@\"\n")
    (stub / "readlink").chmod(0o755)
    procs = {d.name: _oc_sleep_in(d, tmp_path) for d in (target, sibling)}
    try:
        out = subprocess.run(["sh", "-c", orphanchecks.reap_script([str(target)], 1)], capture_output=True,
                             text=True, timeout=60, env={**os.environ, "PATH": f"{stub}{os.pathsep}{os.environ['PATH']}"})
        assert out.stdout.split() == [orphanchecks.REAP_MARK, str(target), str(procs[target.name].pid)], out
        assert procs[target.name].wait(timeout=15) is not None and not target.exists()
        assert procs[sibling.name].poll() is None and sibling.exists()
        assert not calls.exists(), "no readlink per process"
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.kill()
            p.wait()


def test_a_spilled_runs_cleanup_reaps_only_stale_unused_pytest_temp_folders_of_its_user(tmp_path):
    """pytest_reap_script on a fake host dir: a folder untouched for hours goes; a fresh one, one a live process
    works in, one whose session (the pid in its .lock) still runs, the pytest-current link and another user's
    folder stay; one whose .lock names a gone pid goes."""
    from ttp import orphanchecks
    if not Path("/proc/self/cwd").exists():
        pytest.skip("needs /proc")
    import getpass
    me = getpass.getuser()
    shm, tmp = (tmp_path.resolve() / n for n in ("shm", "tmp"))
    old_s = time.time() - 7 * 3600

    def folder(root, user, name, old=True):
        d = root / f"pytest-of-{user}" / name
        (d / "test_x0").mkdir(parents=True)
        (d / "test_x0" / "f").write_text("x")
        if old:
            for q in (d / "test_x0" / "f", d / "test_x0", d):
                os.utime(q, (old_s, old_s))
        return d
    stale, fresh = folder(shm, me, "pytest-1"), folder(tmp, me, "pytest-2", old=False)
    busy, other = folder(tmp, me, "pytest-3"), folder(shm, me + "-other", "pytest-1")
    locked, dead = folder(tmp, me, "pytest-4"), folder(tmp, me, "pytest-5")
    gone = subprocess.Popen(["true"])
    gone.wait()
    for d, pid in ((locked, os.getpid()), (dead, gone.pid)):
        (d / ".lock").write_text(str(pid))
        os.utime(d / ".lock", (old_s, old_s))
        os.utime(d, (old_s, old_s))
    (shm / f"pytest-of-{me}" / "pytest-current").symlink_to(stale)
    proc = _oc_sleep_in(busy / "test_x0", tmp_path)
    for q in (busy / "test_x0", busy):
        os.utime(q, (old_s, old_s))
    try:
        out = subprocess.run(["sh", "-c", orphanchecks.pytest_reap_script([str(shm), str(tmp)], 360)],
                             capture_output=True, text=True, timeout=60)
        assert out.stdout.split() == [orphanchecks.PYTEST_MARK, str(stale), orphanchecks.PYTEST_MARK, str(dead)], out
        assert not stale.exists() and not dead.exists()
        assert fresh.exists() and busy.exists() and other.exists() and locked.exists()
        assert (shm / f"pytest-of-{me}" / "pytest-current").is_symlink()
    finally:
        proc.kill()
        proc.wait()
    assert orphanchecks.pytest_reap_script([]) == ""


def test_orphan_check_sweep_scans_each_check_host_once_per_window_for_all_projects(tmp_path, monkeypatch):
    """sweep covers the spill hosts and delivery.checks_host, never "local"; a host scanned within the
    window (by any project of this user: a stamp in the tt-project home) is skipped."""
    from ttp import orphanchecks, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "home")
    calls = []

    def run(host, script):
        calls.append(host)
        return 0, f"{orphanchecks.LIST_MARK} /tmp/ttp-check.x 1 2 9999\n" if "ttp-orphan-dir" in script else \
            f"{orphanchecks.REAP_MARK} /tmp/ttp-check.x 4242\n"

    from ttp import remotecheck
    monkeypatch.setattr(remotecheck, "paused", lambda host, where=None: "")
    cfg = {"delivery": {"checks_spill_hosts": ["h1", "h2"], "checks_host": "h3"}}
    assert orphanchecks.hosts(cfg)[:3] == ["h1", "h2", "h3"]
    recs = orphanchecks.sweep(cfg, now=1000.0, run=run, alive=lambda pid, st: False)
    assert [r["host"] for r in recs][:3] == ["h1", "h2", "h3"] and recs[0]["groups"] == "4242"
    n = len(calls)
    assert orphanchecks.sweep(cfg, now=1060.0, run=run, alive=lambda pid, st: False) == [] and len(calls) == n
    assert orphanchecks.sweep(cfg, now=1000.0 + orphanchecks.EVERY_S, run=run, alive=lambda pid, st: False)
    assert orphanchecks.hosts({"delivery": {"checks_spill_hosts": [], "checks_host": "local"}}) == []
    assert orphanchecks.orphans(f"{orphanchecks.LIST_MARK} /tmp/ttp-check.y 1 2 5\n") == [], "within the grace"


def test_reap_report_removes_only_this_machines_dead_checkouts_and_tallies_each_host(tmp_path, monkeypatch):
    """The `ttp checks --reap` report on a fake host: an own dead checkout is removed; an own live one, a
    foreign one and one with no owner file stay; the line counts found, live, reaped and skipped."""
    from ttp import checkcap, orphanchecks
    remote = _oc_env(tmp_path, monkeypatch)
    tag = checkcap.host_tag()
    dead = _oc_checkout(remote, "dead", f"{tag} {_oc_dead_pid()} 12345")
    live = _oc_checkout(remote, "live", orphanchecks.owner_line())
    foreign = _oc_checkout(remote, "foreign", f"otherhst {_oc_dead_pid()} 12345")
    unmarked = remote / "ttp-check.unmarked"
    unmarked.mkdir()
    os.utime(unmarked, (time.time() - 600, time.time() - 600))
    cfg = {"delivery": {"checks_spill_hosts": ["box1"]}}
    dry = orphanchecks.reap_report(cfg, dry_run=True)
    assert dry[-1] == "box1: found 2, live 1, would reap 1, skipped 2 (not this machine's, or no owner file)"
    assert dead.exists(), "a dry run removes nothing"
    lines = orphanchecks.reap_report(cfg)
    assert lines[-1] == "box1: found 2, live 1, reaped 1, skipped 2 (not this machine's, or no owner file)"
    assert any(str(dead) in ln and "folder removed" in ln for ln in lines[:-1])
    assert not dead.exists()
    assert live.exists() and foreign.exists() and unmarked.exists()


def test_reap_report_skips_an_unreachable_or_paused_host_and_still_reports_the_rest(tmp_path, monkeypatch):
    """A host ssh cannot reach, one that is paused, and one that raises are each one skipped line; the next
    host is still reaped, and nothing raises."""
    from ttp import orphanchecks, remotecheck
    monkeypatch.setattr(remotecheck, "paused", lambda host, where=None: "paused by a hold" if host == "held" else "")

    def run(host, script):
        if host == "down":
            return 255, "ssh: no route"
        if host == "odd":
            raise ValueError("boom")
        return 0, f"{orphanchecks.SKIP_MARK} 0\n"

    cfg = {"delivery": {"checks_spill_hosts": ["down", "held", "odd", "up"]}}
    assert orphanchecks.reap_report(cfg, run=run) == [
        "down: skipped (unreachable)", "held: skipped (paused by a hold)", "odd: skipped (error: ValueError)",
        "up: found 0, live 0, reaped 0, skipped 0 (not this machine's, or no owner file)"]


def test_checks_reap_prints_the_report_of_each_check_host_and_exits_zero(tmp_path, monkeypatch, capsys):
    """`ttp checks --reap` runs the local reap, then the per-host report, and exits 0 even for a host out of reach."""
    import argparse
    from ttp import cli, leftoverchecks, orphanchecks
    p = types.SimpleNamespace(config=lambda: {"delivery": {"checks_spill_hosts": ["down"]}})
    monkeypatch.setattr(cli, "here", lambda *a, **k: p)
    monkeypatch.setattr(leftoverchecks, "reap", lambda *a, **k: [])
    monkeypatch.setattr(leftoverchecks, "test_orphans", lambda *a, **k: [])
    monkeypatch.setattr(orphanchecks, "reap_report", lambda cfg, dry_run=False: ["down: skipped (unreachable)"])
    monkeypatch.setattr("ttp.daemon.log", lambda *a, **k: None)
    a = argparse.Namespace(reap=True, dry_run=False, result=None, gap=None)
    with pytest.raises(SystemExit) as e:
        cli.cmd_checks(a)
    assert e.value.code == 0 and "down: skipped (unreachable)" in capsys.readouterr().out
