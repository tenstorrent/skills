# The bridge copy lane (`ttp copy`, copylane.py), of tests/test_tt_project_runtime.py, which runs this
# file in its own namespace (see _include_cases there): helpers, fixtures and imports come from that file.
# ssh and rsync are stubs on PATH; no test reaches the network.
from __future__ import annotations


def _lane_stubs(tmp_path, monkeypatch, crossing=("bridge-box",), rcs=(0,), **setting):
    """A PATH with a stub ssh (`-G HOST`: a loopback hostname for the names in `crossing`, a ProxyJump through
    one for `jump-box`) and a stub rsync (logs its arguments; exits with the next of `rcs`, then the last)."""
    import os
    import stat
    from ttp import copylane, project
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    (stubs / "ssh").write_text(
        '#!/bin/sh\nif [ "$1" = -G ]; then case "$2" in\n'
        + "".join(f"{h}) echo hostname 127.0.0.1;; " for h in crossing)
        + 'jump-box) echo hostname far; echo proxyjump me@127.0.0.1:2222;; '
        + 'via-alias) echo hostname far; echo proxyjump bridge-box;; '
        + 'cmd-alias) echo hostname far; echo proxycommand ssh -W %h:%p bridge-box;; '
        + '*) echo hostname far; echo proxyjump none;; esac; fi\n')
    (stubs / "rsync").write_text(   # a --dry-run call is logged apart and answers from dry.out / dry.rc
        f'#!/bin/sh\ncase " $* " in *" --dry-run "*) echo "$@" >> {tmp_path}/dry.log; [ -e {tmp_path}/dry.slow ] && sleep 5; cat {tmp_path}/dry.out 2>/dev/null;'
        f' exit $(cat {tmp_path}/dry.rc 2>/dev/null || echo 1);; esac\n'
        f'echo "$@" >> {tmp_path}/rsync.log\nn=$(wc -l < {tmp_path}/rsync.log)\n'
        f'set -- {" ".join(str(r) for r in rcs)}\neval "rc=\\${{$n:-\\${{$#}}}}"\nexit "$rc"\n')
    for f in stubs.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{stubs}:/usr/bin:/bin")
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "home")
    monkeypatch.setattr(copylane, "POLL_S", 0.05)
    monkeypatch.setattr(copylane, "BACKOFF_S", 0.0)

    def fake_exec(real, argv):
        with (tmp_path / "plain.log").open("a") as f:
            f.write(" ".join(argv) + "\n")
        return 0
    monkeypatch.setattr(os, "execv", fake_exec)
    for k, v in {"TTP_COPY_LANE": "1", "TTP_COPY_SMALL_MB": 0, **setting}.items():   # no small turn unless a test sets one
        monkeypatch.setenv(k, str(v))
    return tmp_path / "rsync.log"


def _lane_calls(log):
    return log.read_text().splitlines() if log.exists() else []


def test_copy_lane_settings_come_from_config_and_default_off():
    from ttp import copylane
    assert copylane.env(None) == {"TTP_COPY_LANE": "0", "TTP_COPY_SLOTS": "1", "TTP_COPY_BULK_MB": "50",
                                  "TTP_COPY_SMALL_MB": "256", "TTP_COPY_RATE_KBPS": "250", "TTP_COPY_SLICE_S": "600",
                                  "TTP_COPY_RECONNECT_S": "300", "TTP_COPY_SITES": "{}", "TTP_COPY_PUBLIC_FETCH": "1"}
    got = copylane.env({"copy": {"lane": True, "slots": 2, "bulk_mb": 10, "small_mb": 0, "rate_kbps": 100, "slice_s": 30}})
    assert got == {"TTP_COPY_LANE": "1", "TTP_COPY_SLOTS": "2", "TTP_COPY_BULK_MB": "10", "TTP_COPY_SMALL_MB": "0",
                   "TTP_COPY_RATE_KBPS": "100", "TTP_COPY_SLICE_S": "30", "TTP_COPY_RECONNECT_S": "300",
                   "TTP_COPY_SITES": "{}", "TTP_COPY_PUBLIC_FETCH": "1"}
    assert copylane.env({"copy": {"reconnect_s": 0}})["TTP_COPY_RECONNECT_S"] == "0"
    assert copylane.env({"copy": {"lane": True, "slots": "x", "rate_kbps": -5}})["TTP_COPY_SLOTS"] == "1"
    assert copylane.env({"copy": {"lane": True, "rate_kbps": -5}})["TTP_COPY_RATE_KBPS"] == "250"


def test_copy_lane_release_flag_turns_lane_on_unless_the_project_says_otherwise(monkeypatch):
    from ttp import copylane, rollout
    monkeypatch.setattr(rollout, "on", lambda *a, **k: True)
    assert copylane.ring_gate({}, "p", None)["copy"]["lane"] is True
    monkeypatch.setattr(rollout, "own_setting", lambda raw, key: True)
    assert copylane.ring_gate({"copy": {"lane": False}}, "p", {"copy": {"lane": False}}) == {"copy": {"lane": False}}


def test_copy_lane_reads_operands_and_options():
    from ttp import copylane
    args = ["-avze", "ssh -p 1", "--bwlimit", "500", "-P", "a", "u@h:/x"]
    ops, given = copylane.parse("rsync", args)
    assert ops == [5, 6] and given["-e"] == "ssh -p 1" and given["--bwlimit"] == "500" and "-P" in given
    assert copylane.parse("scp", ["-P", "22", "a", "h:b"])[0] == [2, 3]
    assert [copylane.remote_host(x) for x in ("u@h:/x", "h:x", "/a:b", "./a:b", "h::mod", "rsync://h/m", "plain")] == \
        ["h", "h", None, None, None, None, None]


def test_copy_lane_caps_the_rate_keeps_a_lower_limit_and_resumes():
    from ttp import copylane

    def cap(*args, tool="rsync", rate=250):
        return copylane.capped(tool, list(args), copylane.parse(tool, list(args))[1], rate)
    assert cap("-a", "x", "h:/y") == ["--bwlimit=250", "--partial", "-a", "x", "h:/y"]
    assert cap("-a", "--bwlimit=100", "x", "h:/y") == ["--partial", "-a", "--bwlimit=100", "x", "h:/y"]
    assert cap("--bwlimit", "5M", "x", "h:/y") == ["--partial", "--bwlimit", "250", "x", "h:/y"]
    assert cap("--bwlimit=0", "x", "h:/y") == ["--partial", "--bwlimit=250", "x", "h:/y"]
    assert "--partial" not in cap("-aP", "x", "h:/y") and "--partial" not in cap("--partial-dir=.p", "x", "h:/y")
    assert cap("-q", "x", "h:/y", tool="scp") == ["-l", "2000", "-q", "x", "h:/y"]
    assert cap("-l", "100", "x", "h:/y", tool="scp") == ["-l", "100", "x", "h:/y"]
    assert cap("-l5000", "x", "h:/y", tool="scp") == ["-l2000", "x", "h:/y"]
    assert cap("-l100", "x", "h:/y", tool="scp") == ["-l100", "x", "h:/y"]


def test_copy_lane_finds_routes_through_a_forward(tmp_path, monkeypatch):
    from ttp import copylane
    _lane_stubs(tmp_path, monkeypatch)
    assert copylane.crosses_bridge("bridge-box") and copylane.crosses_bridge("jump-box")
    assert copylane.crosses_bridge("via-alias") and copylane.crosses_bridge("cmd-alias") and not copylane.crosses_bridge("other-box")
    monkeypatch.setenv("PATH", "/nonexistent")
    assert not copylane.crosses_bridge("bridge-box"), "no ssh: the copy runs untouched"


def test_copy_lane_caps_a_download_and_a_small_upload_without_queueing(tmp_path, monkeypatch):
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch)
    (tmp_path / "small").write_text("x")
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "another copy")   # the lane is busy
    try:
        assert copylane.run("rsync", ["-a", "bridge-box:/big", str(tmp_path / "dl")]) == 0
        assert copylane.run("rsync", ["-a", str(tmp_path / "small"), "bridge-box:/y"]) == 0
    finally:
        held.close()
    assert _lane_calls(log) == [f"--bwlimit=250 --partial -a bridge-box:/big {tmp_path}/dl",
                           f"--bwlimit=250 --partial -a {tmp_path}/small bridge-box:/y"]


def test_copy_lane_leaves_other_copies_as_they_were(tmp_path, monkeypatch):
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch)
    for args in (["-a", "/a", "/b"], ["-a", "/a", "other-box:/b"], ["-e", "rsh", "/a", "bridge-box:/b"]):
        assert copylane.run("rsync", args) == 0
    monkeypatch.setenv("TTP_COPY_LANE", "0")
    assert copylane.run("rsync", ["-a", "/a", "bridge-box:/b"]) == 0
    assert not _lane_calls(log), "the stub ran only through the untouched exec"
    assert (tmp_path / "plain.log").read_text().splitlines() == [
        "rsync -a /a /b", "rsync -a /a other-box:/b", "rsync -e rsh /a bridge-box:/b", "rsync -a /a bridge-box:/b"]


def test_copy_lane_resumes_after_a_cut_and_returns_the_last_exit_code(tmp_path, monkeypatch):
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch, rcs=(255, 12, 0))
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 0
    assert len(_lane_calls(log)) == 3 and all("--partial" in c for c in _lane_calls(log))
    (tmp_path / "rsync.log").unlink()
    _lane_stubs(tmp_path, monkeypatch, rcs=(23,))   # a real error is not retried and its code comes back
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 23 and len(_lane_calls(log)) == 1


def test_copy_lane_makes_a_bulk_upload_wait_for_the_slot_in_turn(tmp_path, monkeypatch):
    import threading
    import time
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    paths = locks.slot_paths(shared.root(), copylane.RESOURCE, 1)
    held = locks.try_take(paths, "another project's copy")
    done = []
    t = threading.Thread(target=lambda: done.append(copylane.run("rsync", ["-a", str(big), "bridge-box:/y"])))
    t.start()
    for _ in range(100):   # until it is in line
        if locks.queued(shared.root(), copylane.RESOURCE):
            break
        time.sleep(0.05)
    assert locks.queued(shared.root(), copylane.RESOURCE) and not _lane_calls(log) and not done
    held.close()
    t.join(30)
    assert done == [0] and len(_lane_calls(log)) == 1
    assert locks.try_take(paths, "after") is not None, "the slot is free again once the copy ends"


def _copies_in_line(resource, n):
    import time
    from ttp import locks, shared
    for _ in range(200):
        if len(locks.queued(shared.root(), resource)) >= n:
            return True
        time.sleep(0.05)
    return False


def test_copy_lane_small_copy_starts_while_a_long_one_holds_the_bulk_turn(tmp_path, monkeypatch, capsys):
    import threading
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1, TTP_COPY_SMALL_MB=5)
    small, big = tmp_path / "small", tmp_path / "big"
    small.write_bytes(b"x" * 2 * 1048576)
    big.write_bytes(b"x" * 6 * 1048576)
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "pid 1 (ttp copy rsync, 900 MB)",
                          extra={"project": "other-proj", "project_from": "registry", "mb": 900, "rate_kbps": 250})
    done = []
    t = threading.Thread(target=lambda: done.append(copylane.run("rsync", ["-a", str(big), "bridge-box:/y"])))
    try:
        t.start()
        assert _copies_in_line(copylane.RESOURCE, 1), "the long copy waits for the bulk turn"
        assert copylane.run("rsync", ["-a", str(small), "bridge-box:/y"]) == 0, "the short copy did not wait"
        assert _lane_calls(log) == [c for c in _lane_calls(log) if str(small) in c] and len(_lane_calls(log)) == 1
        assert not locks.queued(shared.root(), copylane.SMALL_RESOURCE)
        err = capsys.readouterr().err
        assert "waiting for the bridge copy lane's bulk turn" in err and "other-proj pid 1 (ttp copy rsync, 900 MB)" in err
        assert "at 250 KB/s, about 61 min left" in err, "the waiting line says how long the holder has left at its rate"
    finally:
        held.close()
        t.join(30)
    assert done == [0] and len(_lane_calls(log)) == 2


def test_copy_lane_two_long_copies_still_share_one_turn(tmp_path, monkeypatch):
    import threading
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1, TTP_COPY_SMALL_MB=5)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 6 * 1048576)
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "another project's copy")
    done = []
    ts = [threading.Thread(target=lambda: done.append(copylane.run("rsync", ["-a", str(big), "bridge-box:/y"])))
          for _ in range(2)]
    try:
        for t in ts:
            t.start()
        assert _copies_in_line(copylane.RESOURCE, 2) and not _lane_calls(log)
        assert not locks.queued(shared.root(), copylane.SMALL_RESOURCE), "a long copy never lines up for the small turn"
        assert locks.try_take(locks.slot_paths(shared.root(), copylane.SMALL_RESOURCE, 1), "probe") is not None
    finally:
        held.close()
        for t in ts:
            t.join(30)
    assert done == [0, 0] and len(_lane_calls(log)) == 2


def test_copy_lane_status_lists_each_holder_and_waiter(tmp_path, monkeypatch):
    import json
    import time
    from ttp import copylane, locks, shared, timefmt
    _lane_stubs(tmp_path, monkeypatch)
    assert copylane.status_lines() == []
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "pid 7 (ttp copy rsync, 120 MB)",
                          extra={"project": "proj-a", "project_from": "registry", "mb": 120, "rate_kbps": 1024})
    small = locks.try_take(locks.slot_paths(shared.root(), copylane.SMALL_RESOURCE, 1), "pid 8 (ttp copy scp, over 600 MB)",
                          extra={"mb": 600, "exact": False, "rate_kbps": 1024})
    since = time.time() - 120
    waiter = locks.enqueue(shared.root(), copylane.RESOURCE, "pid 9 (ttp copy rsync, 400 MB)", since=since)
    locks._owner_file(waiter).write_text(json.dumps({"project": "proj-b", "project_from": "registry"}))
    try:
        assert copylane.status_lines() == [
            "bulk turn: holds: proj-a pid 7 (ttp copy rsync, 120 MB) for 0 min at 1024 KB/s, about 2 min left",
            f"bulk turn: waits: proj-b pid 9 (ttp copy rsync, 400 MB) since {timefmt.short(since, None)}",
            "small turn: holds: pid 8 (ttp copy scp, over 600 MB) for 0 min at 1024 KB/s, at least 10 min left"]
    finally:
        locks.dequeue(waiter)
        held.close()
        small.close()


def test_copy_lane_picks_the_turn_by_the_dry_run_delta_and_labels_an_uncounted_size_as_over(tmp_path, monkeypatch):
    from ttp import copylane, locks, shared
    _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1, TTP_COPY_SMALL_MB=5)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 8 * 1048576)
    seen = []
    monkeypatch.setattr(copylane, "_wait_turn", lambda who, res, extra: seen.append((who, res, extra)) or open(big))
    monkeypatch.setattr(copylane, "_retrying", lambda argv, tries, over=None, route=None: 0)
    _dry_run(tmp_path, sent=3 * 1048576)   # 3 MB of the 8 MB tree differ: the small turn
    assert copylane.run("rsync", ["-a", str(big), "bridge-box:/y"]) == 0
    _dry_run(tmp_path, rc=1)   # no dry run: the whole tree, counted only up to the cap, takes the bulk turn
    assert copylane.run("rsync", ["-a", str(big), "bridge-box:/y"]) == 0
    assert [(r, e["exact"]) for _, r, e in seen] == [(copylane.SMALL_RESOURCE, True), (copylane.RESOURCE, False)]
    assert seen[0][2]["mb"] == 3.0
    assert seen[0][0].endswith("3 MB)") and seen[1][0].endswith("over 5 MB)")
    assert not locks.queued(shared.root(), copylane.RESOURCE)


def test_copy_lane_small_turn_slices_only_for_its_own_waiters(tmp_path, monkeypatch):
    from ttp import copylane, locks, shared
    _lane_stubs(tmp_path, monkeypatch)
    who = "pid 1 (ttp copy rsync, 90 MB)"
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.SMALL_RESOURCE, 1), who)
    over = copylane._slice_over(who, 0, copylane.SMALL_RESOURCE)
    bulk_waiter = locks.enqueue(shared.root(), copylane.RESOURCE, "a long copy")
    try:
        assert not over(), "a long copy waiting for the bulk turn never takes the small turn's slice"
        small_waiter = locks.enqueue(shared.root(), copylane.SMALL_RESOURCE, "a short copy")
        assert over()
        locks.dequeue(small_waiter)
    finally:
        locks.dequeue(bulk_waiter)
        held.close()


def _slice_stub(tmp_path, partial):
    """A rsync stub that appends to `partial` while it runs and, on SIGTERM, stops with rsync's exit 20; a later
    run resumes (exits 0) once the partial file holds 10 chunks. `events.log` gets each run's start and end."""
    (tmp_path / "stubs" / "rsync").write_text(
        f'#!/bin/sh\ncase " $* " in *" --dry-run "*) exit 1;; esac\n'   # the size check fails: the copy is bulk
        f'echo "$$ $@" >> {tmp_path}/rsync.log\necho start >> {tmp_path}/events.log\n'
        f'trap "echo end >> {tmp_path}/events.log; exit 20" TERM\n'
        f'while [ "$(wc -l < {partial} 2>/dev/null || echo 0)" -lt 10 ]; do echo chunk >> {partial}; sleep 0.3; done\n'
        f'echo end >> {tmp_path}/events.log\nexit 0\n')


def test_copy_lane_makes_a_long_copy_yield_to_a_waiter_and_resume_from_its_partial_file(tmp_path, monkeypatch):
    import threading
    import time
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1, TTP_COPY_SLICE_S=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    partial, events = tmp_path / "partial", tmp_path / "events.log"
    _slice_stub(tmp_path, partial)
    done = []
    t = threading.Thread(target=lambda: done.append(copylane.run("rsync", ["-a", str(big), "bridge-box:/y"])))
    t.start()
    for _ in range(100):   # the long copy holds the slot
        if events.exists():
            break
        time.sleep(0.05)
    waiter = locks.enqueue(shared.root(), copylane.RESOURCE, "a small copy")   # another project's copy waits
    paths = locks.slot_paths(shared.root(), copylane.RESOURCE, 1)
    got = None
    for _ in range(200):   # the long copy yields within its slice, so the waiter takes the slot in turn
        got = locks.take_in_turn(shared.root(), copylane.RESOURCE, waiter, paths, "a small copy")
        if got:
            break
        time.sleep(0.05)
    assert got is not None and not done, "the waiter got the slot while the long copy was cut short"
    assert events.read_text().split() == ["start", "end"], "the first copy had ended before the waiter held the slot"
    assert len(_lane_calls(log)) == 1
    got.close()
    locks.dequeue(waiter)
    t.join(30)
    assert done == [0] and len(_lane_calls(log)) == 2, "the yielded copy lined up again and resumed"
    assert events.read_text().split() == ["start", "end", "start", "end"], "never two copies at once"
    assert all("--bwlimit=250" in c and "--partial" in c for c in _lane_calls(log)), "the rate cap and resume hold"
    assert partial.read_text().count("chunk") == 10, "the second run continued from the partial file"
    assert locks.try_take(paths, "after") is not None


def test_copy_lane_makes_only_its_longest_holder_yield_when_it_has_several_slots(tmp_path, monkeypatch):
    import time
    from ttp import copylane, locks, shared
    _lane_stubs(tmp_path, monkeypatch, TTP_COPY_SLOTS=2)
    paths = locks.slot_paths(shared.root(), copylane.RESOURCE, 2)
    older = locks.try_take(paths, "older copy")
    time.sleep(0.05)
    newer = locks.try_take(paths, "newer copy")
    over_older, over_newer = copylane._slice_over("older copy", 0), copylane._slice_over("newer copy", 0)
    try:
        assert not over_older() and not over_newer(), "nobody waits: nobody yields"
        waiter = locks.enqueue(shared.root(), copylane.RESOURCE, "a small copy")
        try:
            assert over_older() and not over_newer(), "one waiter stops one copy, the longest holder"
        finally:
            locks.dequeue(waiter)
    finally:
        older.close()
        newer.close()


def test_copy_lane_never_slices_a_copy_that_cannot_resume(tmp_path, monkeypatch):
    from ttp import copylane
    _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1, TTP_COPY_SLICE_S=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    seen = []
    monkeypatch.setattr(copylane, "_retrying", lambda argv, tries, over=None, route=None: seen.append(over) or 0)
    for args in (["-a"], ["-a", "--no-partial"], ["-a", "--files-from=-"]):
        assert copylane.run("rsync", [*args, str(big), "bridge-box:/y"]) == 0
    assert [o is not None for o in seen] == [True, False, False], "only a copy that resumes from partial files is sliced"


def test_copy_lane_lets_a_long_copy_with_no_waiter_run_on_and_never_slices_a_download(tmp_path, monkeypatch):
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1, TTP_COPY_SLICE_S=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    _slice_stub(tmp_path, tmp_path / "partial")
    assert copylane.run("rsync", ["-a", str(big), "bridge-box:/y"]) == 0
    assert len(_lane_calls(log)) == 1, "past its slice with nobody waiting it was not stopped"
    assert "--bwlimit=250" in _lane_calls(log)[0]


def test_copy_lane_status_names_the_holder_how_long_it_held_and_how_many_wait(tmp_path, monkeypatch):
    from ttp import copylane, locks, shared
    _lane_stubs(tmp_path, monkeypatch)
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "another copy")
    waiter = locks.enqueue(shared.root(), copylane.RESOURCE, "waiting copy")
    try:
        assert copylane.slot_status() == "held by another copy for 0 min; 1 waiting"
    finally:
        locks.dequeue(waiter)
        held.close()


def test_copy_lane_is_off_when_the_environment_does_not_say_so(tmp_path, monkeypatch):
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch)
    monkeypatch.delenv("TTP_COPY_LANE")
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 0
    assert not _lane_calls(log) and (tmp_path / "plain.log").read_text() == "rsync -a bridge-box:/f /d\n"


def test_copy_lane_judges_scp_and_rsync_routes_by_the_callers_own_ssh_options(tmp_path, monkeypatch):
    from ttp import copylane
    _lane_stubs(tmp_path, monkeypatch)
    (tmp_path / "stubs" / "ssh").write_text(   # a route through a forward only when the caller names one
        '#!/bin/sh\ncase "$*" in *127.0.0.1*) echo hostname far; echo proxyjump me@127.0.0.1:2;; '
        '*) echo hostname far;; esac\n')
    stub_scp = tmp_path / "stubs" / "scp"
    stub_scp.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/scp.log\nexit 0\n')
    stub_scp.chmod(0o755)
    assert copylane.run("scp", ["-J", "me@127.0.0.1:2", "-q", "a", "other-box:/y"]) == 0
    assert copylane.run("scp", ["-q", "a", "other-box:/y"]) == 0   # no forward named: as it was
    assert (tmp_path / "scp.log").read_text().splitlines() == ["-l 2000 -J me@127.0.0.1:2 -q a other-box:/y"]
    monkeypatch.setenv("RSYNC_RSH", "ssh -J me@127.0.0.1:2")
    log = tmp_path / "rsync.log"
    assert copylane.run("rsync", ["-a", "other-box:/f", "/d"]) == 0 and len(_lane_calls(log)) == 1


def test_copy_lane_passes_a_killed_copy_on_as_the_shell_would_report_it(tmp_path, monkeypatch):
    from ttp import copylane
    _lane_stubs(tmp_path, monkeypatch)
    (tmp_path / "stubs" / "rsync").write_text("#!/bin/sh\nkill -9 $$\n")
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 137


def test_copy_lane_never_retries_a_copy_whose_lists_come_from_stdin(tmp_path, monkeypatch):
    from ttp import copylane
    for form in (["--files-from", "-"], ["--files-from=-"], ["--exclude-from", "-"]):
        log = _lane_stubs(tmp_path, monkeypatch, rcs=(12, 0))
        assert copylane.run("rsync", ["-a", *form, "bridge-box:/f", "/d"]) == 12 and len(_lane_calls(log)) == 1
        log.unlink()


def test_copy_lane_gives_up_a_failing_login_sooner_than_a_cut_transfer(tmp_path, monkeypatch):
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch, rcs=(255,))
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 255 and len(_lane_calls(log)) == 3


def _cut_stubs(tmp_path, monkeypatch, rcs, probe_fails, cut_s=0.0, **setting):
    """_lane_stubs plus an ssh that answers the route probe (`true`) only after `probe_fails` probes (logged to
    probes.log) and `du` with 40 MB, and a virtual clock: sleeps advance it and nothing really waits. Every try
    counts as run past its login unless `cut_s` says otherwise. Returns (rsync log, the clock's sleeps)."""
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch, rcs=rcs, **setting)
    ssh = tmp_path / "stubs" / "ssh"
    ssh.write_text(ssh.read_text() + f'''case "$*" in
*" true") echo p >> {tmp_path}/probes.log; [ "$(wc -l < {tmp_path}/probes.log)" -gt {probe_fails} ]; exit;;
*" du -sb "*) echo "$*" >> {tmp_path}/du.log; printf '41943040\\tx\\n'; exit 0;;
esac
''')
    sleeps: list[float] = []

    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        time = monotonic

        def sleep(self, s):
            sleeps.append(s)
            self.now += s
    monkeypatch.setattr(copylane, "time", Clock())
    monkeypatch.setattr(copylane, "CUT_S", cut_s)
    return log, sleeps


def test_copy_lane_waits_for_the_route_after_cuts_and_resumes_with_a_line_each(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    log, sleeps = _cut_stubs(tmp_path, monkeypatch, rcs=(255, 255, 0), probe_fails=4)
    (tmp_path / "f").write_text("x")
    assert copylane.run("rsync", ["-a", str(tmp_path / "f"), "bridge-box:/dst/"]) == 0
    assert len(_lane_calls(log)) == 3 and all("--partial" in c for c in _lane_calls(log))
    assert sum(sleeps) == 40 and (tmp_path / "probes.log").read_text().count("p") == 6   # 4 refused, then both cuts answered
    assert {ln.split()[-1] for ln in (tmp_path / "du.log").read_text().splitlines()} == {"/dst/f"}   # the file, not the folder
    err = capsys.readouterr().err.splitlines()
    assert [ln for ln in err if "resuming" in ln] == [
        "ttp copy: rsync cut (exit 255); bridge-box answers again after 40 s; resuming, try 2 (40 MB already there)",
        "ttp copy: rsync cut (exit 255); bridge-box answers again after 0 s; resuming, try 3 (40 MB already there)"]


def test_copy_lane_names_no_far_side_size_when_the_target_may_be_a_folder(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    log, _ = _cut_stubs(tmp_path, monkeypatch, rcs=(255, 0), probe_fails=0)
    (tmp_path / "f").write_text("x")
    assert copylane.run("rsync", ["-a", str(tmp_path / "f"), "bridge-box:/dst"]) == 0 and len(_lane_calls(log)) == 2
    assert "resuming, try 2\n" in capsys.readouterr().err and not (tmp_path / "du.log").exists()
    for opt in ("--partial-dir=.p", "-R"):   # the partial or the file lands elsewhere than dst/f
        copylane.run("rsync", ["-a", opt, str(tmp_path / "f"), "bridge-box:/dst/"])
    assert not (tmp_path / "du.log").exists()


def test_copy_lane_a_cut_bulk_upload_waits_for_the_route_and_frees_its_slot(tmp_path, monkeypatch):
    from ttp import copylane, locks, shared
    log, _ = _cut_stubs(tmp_path, monkeypatch, rcs=(255, 0), probe_fails=0, TTP_COPY_BULK_MB=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    assert copylane.run("rsync", ["-a", str(big), "bridge-box:/y/"]) == 0 and len(_lane_calls(log)) == 2
    assert (tmp_path / "probes.log").exists() and (tmp_path / "du.log").read_text().split()[-1] == "/y/big"
    assert locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "after") is not None


def test_copy_lane_a_cut_box_to_box_copy_waits_for_the_source_box_and_resumes(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    log, ssh = _site_stubs(tmp_path, monkeypatch)
    monkeypatch.setattr(copylane, "CUT_S", 0.0)
    (tmp_path / "box" / "rsync").write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/box.log\n[ "$(wc -l < {tmp_path}/box.log)" -gt 1 ]\nexit $(( $? * 255 ))\n')
    assert copylane.run("rsync", ["-a", "box-a:/src/dir", "box-b:/dst/"]) == 0
    assert len(_lane_calls(tmp_path / "box.log")) == 2
    assert "box-a answers again" in capsys.readouterr().err and ssh.read_text().count(" true\n") >= 1


def test_copy_lane_cuts_do_not_use_up_the_tries_a_failing_login_gets(tmp_path, monkeypatch):
    from ttp import copylane
    log, _ = _cut_stubs(tmp_path, monkeypatch, rcs=(255, 12, 255, 255, 30, 0), probe_fails=0)
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 0 and len(_lane_calls(log)) == 6


def test_copy_lane_pauses_before_resuming_a_cut_whose_route_answers_at_once(tmp_path, monkeypatch):
    from ttp import copylane
    log, sleeps = _cut_stubs(tmp_path, monkeypatch, rcs=(12,), probe_fails=0)
    monkeypatch.setattr(copylane, "BACKOFF_S", 5.0)
    monkeypatch.setattr(copylane, "MAX_CUTS", 3)
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 12 and len(_lane_calls(log)) == 3
    assert sleeps == [5.0, 5.0]


def test_copy_lane_counts_cuts_apart_from_quick_failures_and_ends_at_max_cuts(tmp_path, monkeypatch):
    from ttp import copylane
    _cut_stubs(tmp_path, monkeypatch, rcs=(12,), probe_fails=0, cut_s=5.0)
    monkeypatch.setattr(copylane, "MAX_CUTS", 3)
    lengths = iter([6.0, 1.0] * 20)   # a cut, a quick failure, and so on
    runs = []

    def once(argv, over):
        runs.append(1)
        copylane.time.now += next(lengths)
        return 12
    monkeypatch.setattr(copylane, "_rsync_once", once)
    assert copylane._retrying(["rsync"], 8, route=(["ssh"], "bridge-box", None)) == 12 and len(runs) == 5


@pytest.mark.parametrize("operand, path", [("host:/a/b", "/a/b"), ("me@host:rel", "rel"), ("[::1]:/a:b", "/a:b"),
                                           ("me@[fe80::1]:/x/", "/x/"), ("/local/a:b", "/local/a:b")])
def test_far_path_splits_where_remote_host_does(operand, path):
    from ttp import copylane
    assert copylane.far_path(operand) == path


def test_copy_lane_names_the_far_file_of_an_ipv6_upload(tmp_path, monkeypatch):
    from ttp import copylane
    assert copylane._far_file(["f", "[::1]:/dst/"], [0, 1], {}) == "/dst/f"


def test_copy_lane_never_reruns_a_cut_copy_that_cannot_resume(tmp_path, monkeypatch):
    from ttp import copylane
    for tool, args in (("rsync", ["-a", "--files-from=-", "bridge-box:/f", "/d"]), ("scp", ["-i", "key", "bridge-box:/f", "/d"])):   # scp with an option rsync has no plain form for
        log, _ = _cut_stubs(tmp_path, monkeypatch, rcs=(255, 0), probe_fails=0)
        if tool == "scp":
            (tmp_path / "stubs" / "scp").write_text((tmp_path / "stubs" / "rsync").read_text())
            (tmp_path / "stubs" / "scp").chmod(0o755)
        assert copylane.run(tool, args) == 255 and len(_lane_calls(log)) == 1 and not (tmp_path / "probes.log").exists()
        log.unlink()


def test_copy_lane_a_login_that_fails_at_once_stops_after_three_tries_without_waiting(tmp_path, monkeypatch):
    from ttp import copylane
    log, sleeps = _cut_stubs(tmp_path, monkeypatch, rcs=(255,), probe_fails=0, cut_s=5.0)   # each try ends in no time
    monkeypatch.setattr(copylane, "BACKOFF_S", 5.0)
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 255 and len(_lane_calls(log)) == 3
    assert sleeps == [5.0, 10.0] and not (tmp_path / "probes.log").exists()


def test_copy_lane_reconnect_s_zero_keeps_the_fixed_backoff(tmp_path, monkeypatch):
    from ttp import copylane
    log, sleeps = _cut_stubs(tmp_path, monkeypatch, rcs=(255,), probe_fails=0, TTP_COPY_RECONNECT_S=0)
    monkeypatch.setattr(copylane, "BACKOFF_S", 5.0)
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 255 and len(_lane_calls(log)) == 3
    assert sleeps == [5.0, 10.0] and not (tmp_path / "probes.log").exists()


def test_copy_lane_the_route_wait_ends_at_reconnect_s_with_the_last_exit_code(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    log, sleeps = _cut_stubs(tmp_path, monkeypatch, rcs=(12, 0), probe_fails=10 ** 6, TTP_COPY_RECONNECT_S=30)
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 12 and len(_lane_calls(log)) == 1
    assert sum(sleeps) == 30 and "did not answer for 30 s; giving up" in capsys.readouterr().err


def test_copy_lane_command_runs_the_copy_and_its_exit_code(tmp_path, monkeypatch):
    import argparse
    import pytest
    from ttp import cli
    log = _lane_stubs(tmp_path, monkeypatch, rcs=(23,))
    with pytest.raises(SystemExit) as e:
        cli.cmd_copy(argparse.Namespace(cmd=["--", "rsync", "-a", "bridge-box:/f", "/d"]))
    assert e.value.code == 23 and _lane_calls(log) == ["--bwlimit=250 --partial -a bridge-box:/f /d"]
    with pytest.raises(SystemExit) as e:
        cli.cmd_copy(argparse.Namespace(cmd=["cp", "a", "b"]))
    assert e.value.code not in (0, 23)


def test_copy_lane_status_command_says_idle_with_no_copy(tmp_path, monkeypatch, capsys):
    import argparse
    from ttp import cli
    _lane_stubs(tmp_path, monkeypatch)
    cli.cmd_copy(argparse.Namespace(status=True, cmd=[]))
    assert capsys.readouterr().out == "ttp copy: the bridge copy lane is idle\n"


def test_copy_lane_reaches_schedules_and_checks_as_well_as_workers_when_a_ring_turns_it_on(env, monkeypatch):
    from ttp import project, rollout
    p = make(env)
    assert project.command_env(p)["TTP_COPY_LANE"] == "0"
    monkeypatch.setattr(rollout, "on", lambda *a, **k: True)
    assert project.command_env(p)["TTP_COPY_LANE"] == "1" and p.config()["copy"]["lane"] is True


def test_copy_lane_rsync_wrapper_on_path_routes_bridge_copies_and_leaves_others(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    import sys
    log = _lane_stubs(tmp_path, monkeypatch)
    plugin = RUNTIME.parent
    harness = tmp_path / "harness"
    (harness / "bin").mkdir(parents=True)
    shutil.copy(plugin / "template" / "bin" / "rsync", harness / "bin" / "rsync")
    os.symlink(plugin / "runtime", harness / "runtime")
    env = {**os.environ, "PATH": f"{harness / 'bin'}:{os.environ['PATH']}", "TTP_PYTHON": sys.executable}

    def rsync(*args, **extra):
        return subprocess.run(["rsync", *args], env={**env, **extra}, capture_output=True, text=True, timeout=60)
    got = rsync("-a", "bridge-box:/f", "/d")
    assert got.returncode == 0, got.stderr
    assert _lane_calls(log) == ["--bwlimit=250 --partial -a bridge-box:/f /d"], "the real rsync behind the wrapper, capped"
    assert rsync("-a", "/a", "/b").returncode == 0 and _lane_calls(log)[-1] == "-a /a /b", "a local copy: as given"
    assert rsync("-a", "/a", "other-box:/b").returncode == 0 and _lane_calls(log)[-1] == "-a /a other-box:/b"
    assert rsync("-a", "bridge-box:/f", "/d", TTP_COPY_LANE="0").returncode == 0
    assert _lane_calls(log)[-1] == "-a bridge-box:/f /d", "the off switch turns the wrapper off"
    (tmp_path / "rsync.log").unlink()
    _lane_stubs(tmp_path, monkeypatch, rcs=(23,))
    assert rsync("-a", "bridge-box:/f", "/d").returncode == 23, "the real rsync's exit code comes back"


def _site_stubs(tmp_path, monkeypatch, trust_rc=0, flock=True):
    """The lane stubs with every box behind a forward, and an ssh that logs each call (`-G` aside), answers the
    box-to-box login check with `trust_rc` (3: the source box cannot log in, 255: it did not answer) and runs any
    other command as the box would: with the box's rsync (logs to box.log) and, when `flock`, its flock (logs the lock it takes)."""
    import os
    log = _lane_stubs(tmp_path, monkeypatch, crossing=("box-a", "box-b", "box-c"))
    box = tmp_path / "box"
    box.mkdir()
    (box / "rsync").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/box.log\n')
    if flock:
        (box / "flock").write_text(f'#!/bin/sh\necho "$1" >> {tmp_path}/flock.log\nshift\nexec "$@"\n')
    for f in box.iterdir():
        f.chmod(0o755)
    (box / "sh").symlink_to("/bin/sh")
    ssh = tmp_path / "stubs" / "ssh"
    ssh.write_text('#!/bin/sh\ncase " $* " in *" -G "*) echo hostname 127.0.0.1; exit 0;; esac\n'
                   f'printf "%s\\n" "$*" >> {tmp_path}/ssh.log\n'
                   f'case "$*" in *" true || exit 3") exit {trust_rc};; esac\n'
                   f'for cmd; do :; done\nPATH={box}' + (':$PATH' if flock else '') + f' TMPDIR={tmp_path} exec sh -c "$cmd"\n')
    monkeypatch.setenv("TTP_COPY_SITES", '{"s1": ["box-a", "box-b"], "s2": ["box-c"]}')
    assert os.access(ssh, os.X_OK)
    return log, tmp_path / "ssh.log"


def test_copy_lane_runs_a_same_site_copy_on_the_source_box_and_takes_no_slot(tmp_path, monkeypatch):
    import os
    from ttp import copylane, locks, shared
    log, ssh = _site_stubs(tmp_path, monkeypatch)
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "another copy")   # the lane is busy
    try:
        assert copylane.run("rsync", ["-a", "box-a:/src/dir", "u@box-b:/dst/"]) == 0
        assert copylane.run("rsync", ["-a", "--bwlimit=100", "-f", "- *.tmp", "box-a:/src/a b", "u@box-b:/dst/"]) == 0
        assert copylane.run("rsync", ["box-a:/src/dir", "box-b:/other/"]) == 0
    finally:
        held.close()
    assert not _lane_calls(log), "no local rsync, no file data through this host"
    calls = _lane_calls(ssh)
    opts = "-o BatchMode=yes -o ForwardAgent=no"
    assert calls[0] == f"-a {opts} -o ConnectTimeout=10 box-a ssh -a {opts} -o ConnectTimeout=10 u@box-b true || exit 3"
    assert calls[1].startswith(f"-n -a {opts} box-a sh -c "), "no agent, the caller's stdin kept, one word for the box"
    assert len(calls) == 5 and "box-b true" in calls[3], "the login is checked once per host pair"
    assert _lane_calls(tmp_path / "box.log") == [
        f"-e ssh {opts} --bwlimit=250 --partial -a /src/dir u@box-b:/dst/",
        f"-e ssh {opts} --partial -a --bwlimit=100 -f - *.tmp /src/a b u@box-b:/dst/",
        f"-e ssh {opts} --bwlimit=250 --partial /src/dir box-b:/other/"]
    locks_taken = _lane_calls(tmp_path / "flock.log")
    assert locks_taken[0] == locks_taken[1] != locks_taken[2], "one lock per destination on the box"
    assert locks_taken[0].startswith(f"{tmp_path}/ttp-copy-{os.getuid()}-")


def test_copy_lane_names_the_destination_box_by_its_own_hostname(tmp_path, monkeypatch):
    import json
    from ttp import copylane, project
    log, ssh = _site_stubs(tmp_path, monkeypatch, flock=False)
    (project.HOME_DIR / "machines.json").parent.mkdir(parents=True, exist_ok=True)
    (project.HOME_DIR / "machines.json").write_text(json.dumps({"machines": {"box-b": {"hostname": "b.site"}}}))
    assert copylane.run("rsync", ["-a", "box-a:/src", "u@box-b:/dst/"]) == 0
    assert _lane_calls(ssh)[0].endswith(" box-a ssh -a -o BatchMode=yes -o ForwardAgent=no -o ConnectTimeout=10 u@b.site true || exit 3")
    assert _lane_calls(tmp_path / "box.log")[0].endswith(" -a /src u@b.site:/dst/"), "runs without flock too"
    assert not (tmp_path / "flock.log").exists() and not _lane_calls(log)


def test_copy_lane_keeps_other_copies_on_the_lane(tmp_path, monkeypatch):
    from ttp import copylane
    log, ssh = _site_stubs(tmp_path, monkeypatch)
    monkeypatch.setenv("TTP_COPY_BULK_MB", "0")
    (tmp_path / "f").write_text("x")
    cases = (["box-a:/x", "box-c:/y"],                      # another site
             ["box-a:/x", "box-d:/y"],                      # a host no site names
             ["box-a:/x", "box-a:/y"],                      # the same host
             ["-e", "ssh -F cfg", "box-a:/x", "box-b:/y"],  # the caller's own command
             ["--files-from=/list", "box-a:/x", "box-b:/y"],
             ["--password-file=/pw", "box-a:/x", "box-b:/y"],
             ["--filter=merge /rules", "box-a:/x", "box-b:/y"],   # filter rules read here
             ["-f", ". /rules", "box-a:/x", "box-b:/y"],
             ["-f", "merge,- /rules", "-f", "- *.tmp", "box-a:/x", "box-b:/y"],
             ["box-a:/d/*.bin", "box-b:/y"],                # paths the box's shell would expand
             ["box-a:/d/?", "box-b:/y"],
             ["box-a:/d/[ab]", "box-b:/y"],
             ["box-a:~/x", "box-b:/y"],
             ["box-a:", "box-b:/y"],
             [str(tmp_path / "f"), "box-b:/y"])            # an upload
    for args in cases:
        assert copylane.run("rsync", args) == 0
    assert not _lane_calls(ssh), "no box ran anything"
    assert len(_lane_calls(log)) == len(cases)
    monkeypatch.delenv("TTP_COPY_SITES")
    assert copylane.run("rsync", ["box-a:/x", "box-b:/y"]) == 0 and not _lane_calls(ssh)


def test_copy_lane_runs_box_to_box_only_when_every_source_is_on_the_same_host(tmp_path, monkeypatch):
    from ttp import copylane
    log, ssh = _site_stubs(tmp_path, monkeypatch)
    assert copylane.run("rsync", ["box-a:/x", "box-a::mod/y", "box-b:/z"]) == 0
    assert copylane.run("rsync", ["box-a:/x", "box-a:/w", "box-a::mod", "box-b:/z"]) == 0
    assert copylane.run("rsync", ["box-a::mod/y", "box-b:/z"]) == 0
    assert copylane.run("rsync", ["box-a:/x", "rsync://box-a/mod/y", "box-b:/z"]) == 0
    assert not _lane_calls(ssh), "a daemon source is never run on the box as a local path"
    assert len(_lane_calls(log)) == 4
    assert copylane.run("rsync", ["box-a:/x", "box-a:/w", "box-b:/z"]) == 0
    assert _lane_calls(tmp_path / "box.log")[-1].endswith(" /x /w box-b:/z") and len(_lane_calls(log)) == 4


def test_copy_lane_trust_file_keeps_every_checks_answer(tmp_path, monkeypatch):
    import threading
    import time
    from ttp import copylane, project, shared, util
    _site_stubs(tmp_path, monkeypatch)
    real = project.write_json

    def slow(path, data, *a):   # both checks have read the file before either writes it
        time.sleep(0.3)
        real(path, data, *a)
    monkeypatch.setattr(project, "write_json", slow)
    pairs = [("box-a", "box-b"), ("box-b", "box-a")]
    threads = [threading.Thread(target=copylane.trusted, args=(["ssh"], *pair)) for pair in pairs]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert set(util.read_dict(shared.root() / "copy-trust.json")) == {"box-a box-b", "box-b box-a"}


def test_copy_lane_stops_with_its_own_exit_when_the_source_box_cannot_log_in(tmp_path, monkeypatch, capsys):
    from ttp import copylane, shared, util
    log, ssh = _site_stubs(tmp_path, monkeypatch, trust_rc=3)
    for _ in range(2):
        assert copylane.run("rsync", ["-a", "box-a:/x", "box-b:/y"]) == copylane.NO_TRUST == 7
    assert len(_lane_calls(ssh)) == 1, "one login check; the failure is kept"
    assert not _lane_calls(log) and not _lane_calls(tmp_path / "box.log"), "no rsync here or on the box"
    lines = capsys.readouterr().err.splitlines()
    assert lines == ["ttp copy: cannot copy from box-a to box-b: box-a cannot log in to box-b, and a copy between two "
                     "remote boxes needs that box-to-box trust; no key is created and no hop through this host is "
                     "offered (exit 7)"] * 2, "said on every refused copy, a kept failure too"
    kept = shared.root() / "copy-trust.json"
    kept.write_text(json.dumps({k: {**v, "at": v["at"] - copylane.TRUST_FAIL_S - 1} for k, v in util.read_dict(kept).items()}))
    assert copylane.run("rsync", ["-a", "box-a:/x", "box-b:/y"]) == copylane.NO_TRUST
    assert len(_lane_calls(ssh)) == 2, "a kept failure older than TRUST_FAIL_S is asked again"
    assert copylane.run("rsync", ["-a", "box-a:/x", "box-c:/y"]) == 0 and len(_lane_calls(log)) == 1, \
        "another site's pair is never checked and runs as before"


def test_copy_lane_asks_again_when_the_source_box_did_not_answer(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    log, ssh = _site_stubs(tmp_path, monkeypatch, trust_rc=255)
    for _ in range(2):
        assert copylane.run("rsync", ["box-a:/x", "box-b:/y"]) == 0
    assert len(_lane_calls(ssh)) == 2 and len(_lane_calls(log)) == 2, "nothing kept; each copy asks and runs as before"
    err = capsys.readouterr().err
    assert err.count("did not answer") == 2 and "cannot log in" not in err


def test_copy_lane_env_always_carries_the_sites():
    import json
    from ttp import copylane
    assert copylane.env({"copy": {"lane": True, "sites": {"s": []}}})["TTP_COPY_SITES"] == "{}", "a reload empties it"
    got = copylane.env({"copy": {"sites": {"s": ["a", "b", 3], "bad": "x"}}})
    assert json.loads(got["TTP_COPY_SITES"]) == {"s": ["a", "b"]}
    from ttp import project
    assert project.unknown_key_hint("copy.sites") is None, "ttp config takes copy.sites"


def test_copy_lane_keeps_the_exit_code_of_a_copy_that_ended_as_its_slice_did(monkeypatch):
    from ttp import copylane
    monkeypatch.setattr(copylane, "POLL_S", 0.2)
    calls = []

    def over():
        calls.append(1)
        time.sleep(0.5)   # the copy (exit 23) is gone by the time the slice is judged over
        return True
    assert copylane._rsync_once(["sh", "-c", "sleep 0.3; exit 23"], over) == 23
    assert calls


def _dry_run(tmp_path, sent=None, rc=0):
    """What the stub rsync's dry run reports: `sent` bytes to send (None: no total printed) and exit code `rc`."""
    (tmp_path / "dry.out").write_text(
        "" if sent is None else f"Number of files: 2\nTotal transferred file size: {sent:,} bytes\n")
    (tmp_path / "dry.rc").write_text(str(rc))


def _copy_in_background(args):
    import threading
    import time
    from ttp import copylane, locks, shared
    done = []
    t = threading.Thread(target=lambda: done.append(copylane.run("rsync", args)))
    t.start()
    for _ in range(100):   # until it ended or is in line
        if done or locks.queued(shared.root(), copylane.RESOURCE):
            break
        time.sleep(0.05)
    return t, done


def test_copy_lane_sends_a_small_delta_of_a_big_tree_capped_without_waiting_for_the_slot(tmp_path, monkeypatch, capsys):
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    _dry_run(tmp_path, sent=4096)
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "a stalled copy")
    try:
        assert copylane.run("rsync", ["-avh", str(big), "bridge-box:/y"]) == 0
    finally:
        held.close()
    assert _lane_calls(log) == [f"--bwlimit=250 --partial -avh {big} bridge-box:/y"], "capped, and no wait for the slot"
    assert (tmp_path / "dry.log").read_text().strip() == (
        f"--dry-run --stats --no-human-readable --info=stats2 --bwlimit=250 --partial -avh {big} bridge-box:/y")
    assert "sending 0.0 MB of a larger tree" in capsys.readouterr().err, "the lane says it let the delta through"


@pytest.mark.parametrize("args, dry", [
    (["-a", "--", "BIG", "bridge-box:/y"], "--bwlimit=250 --partial -a -- BIG bridge-box:/y"),
    (["-aq", "BIG", "bridge-box:/y"], "--bwlimit=250 --partial -a BIG bridge-box:/y"),
    (["--quiet", "-a", "BIG", "bridge-box:/y"], "--bwlimit=250 --partial -a BIG bridge-box:/y"),
])
def test_copy_lane_dry_run_puts_its_flags_first_and_drops_the_callers_quiet(tmp_path, monkeypatch, args, dry):
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    _dry_run(tmp_path, sent=4096)
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "a stalled copy")
    try:
        assert copylane.run("rsync", [str(big) if a == "BIG" else a for a in args]) == 0
    finally:
        held.close()
    assert (tmp_path / "dry.log").read_text().strip() == (
        "--dry-run --stats --no-human-readable --info=stats2 " + dry.replace("BIG", str(big)))
    assert len(_lane_calls(log)) == 1, "sized as a small delta: sent without waiting for the slot"


def test_unquiet_keeps_option_values_and_paths_after_a_double_dash():
    from ttp import copylane
    u = copylane._unquiet
    assert u(["-qe", "ssh -q", "-avq", "--", "-q", "--quiet"]) == ["-e", "ssh -q", "-av", "--", "-q", "--quiet"]
    assert u(["-essh -q", "-q"]) == ["-essh -q"]
    assert u(["--remote-option", "-q", "-r", "a", "b"]) == ["--remote-option", "-q", "-r", "a", "b"]
    assert u(["-f", "- *.qcow2", "--exclude", "-q*", "--filter=- q*", "-q", "a", "b"]) == [
        "-f", "- *.qcow2", "--exclude", "-q*", "--filter=- q*", "a", "b"]


def test_delta_mb_sizes_with_a_real_rsync_whatever_the_caller_passes(tmp_path):
    import shutil
    from ttp import copylane
    real = shutil.which("rsync")
    if not real:
        pytest.skip("no rsync")
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "f").write_bytes(b"x" * 1048576)
    for extra in ([], ["-q"], ["--quiet"]):
        got = copylane.delta_mb([real, "-a", *extra, "--", f"{src}/", f"{dst}/"])
        assert got == 1.0, extra


def test_copy_lane_makes_a_big_delta_wait_and_treats_a_failed_dry_run_as_bulk(tmp_path, monkeypatch):
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    paths = locks.slot_paths(shared.root(), copylane.RESOURCE, 1)
    for n, (sent, rc, args) in enumerate(((3 * 1048576, 0, ["-a"]), (None, 0, ["-a"]), (4096, 23, ["-a"]),
                                          (10, 0, ["-a", "--files-from=-"]))):   # big, no total, failed, a list on stdin
        _dry_run(tmp_path, sent=sent, rc=rc)
        held = locks.try_take(paths, "another project's copy")
        t, done = _copy_in_background([*args, str(big), "bridge-box:/y"])
        try:
            assert locks.queued(shared.root(), copylane.RESOURCE) and not done and len(_lane_calls(log)) == n
        finally:
            held.close()
        t.join(30)
        assert done == [0]
    assert len(_lane_calls(log)) == 4 and all("--bwlimit=250" in c for c in _lane_calls(log))
    assert not (tmp_path / "dry.log").exists() or "--files-from=-" not in (tmp_path / "dry.log").read_text(), "a list on stdin is never sized"


def test_copy_lane_treats_a_dry_run_that_times_out_as_bulk(tmp_path, monkeypatch):
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1)
    (tmp_path / "dry.slow").write_text("")
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    monkeypatch.setattr(copylane, "SIZE_TIMEOUT_S", 0.3)
    _dry_run(tmp_path, sent=4096)
    held = locks.try_take(locks.slot_paths(shared.root(), copylane.RESOURCE, 1), "another project's copy")
    t, done = _copy_in_background(["-a", str(big), "bridge-box:/y"])
    try:
        assert locks.queued(shared.root(), copylane.RESOURCE) and not done, "never an uncapped or unqueued copy"
    finally:
        held.close()
    t.join(30)
    assert done == [0]


def test_copy_lane_wrapper_sizes_a_delta_the_same_way(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    import sys
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1)
    harness = tmp_path / "harness"
    (harness / "bin").mkdir(parents=True)
    shutil.copy(RUNTIME.parent / "template" / "bin" / "rsync", harness / "bin" / "rsync")
    os.symlink(RUNTIME.parent / "runtime", harness / "runtime")
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    _dry_run(tmp_path, sent=10)   # a small delta takes no slot, so the host's real lock folder is never touched
    env = {**os.environ, "PATH": f"{harness / 'bin'}:{os.environ['PATH']}", "TTP_PYTHON": sys.executable,
           "TTP_HOME": str(tmp_path / "home")}
    got = subprocess.run(["rsync", "-a", str(big), "bridge-box:/y"], env=env, capture_output=True, text=True, timeout=60)
    assert got.returncode == 0, got.stderr
    assert _lane_calls(log) == [f"--bwlimit=250 --partial -a {big} bridge-box:/y"]
    assert "--dry-run --stats" in (tmp_path / "dry.log").read_text()


def test_copy_lane_makes_a_holder_that_moves_no_bytes_yield_after_its_slice(tmp_path, monkeypatch):
    import threading
    import time
    from ttp import copylane, locks, shared
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_BULK_MB=1, TTP_COPY_SLICE_S=1)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 2 * 1048576)
    (tmp_path / "stubs" / "rsync").write_text(   # stalled: it never writes a byte; a later run finishes
        f'#!/bin/sh\ncase " $* " in *" --dry-run "*) exit 1;; esac\n'
        f'echo "$$ $@" >> {tmp_path}/rsync.log\n[ "$(wc -l < {tmp_path}/rsync.log)" -gt 1 ] && exit 0\n'
        f'trap "exit 20" TERM\nwhile :; do sleep 0.2; done\n')
    done = []
    t = threading.Thread(target=lambda: done.append(copylane.run("rsync", ["-a", str(big), "bridge-box:/y"])))
    t.start()
    for _ in range(100):
        if _lane_calls(log):
            break
        time.sleep(0.05)
    waiter = locks.enqueue(shared.root(), copylane.RESOURCE, "a small copy")
    paths = locks.slot_paths(shared.root(), copylane.RESOURCE, 1)
    got = None
    for _ in range(200):
        got = locks.take_in_turn(shared.root(), copylane.RESOURCE, waiter, paths, "a small copy")
        if got:
            break
        time.sleep(0.05)
    assert got is not None and not done, "the stalled holder gave the slot to the waiter"
    got.close()
    locks.dequeue(waiter)
    t.join(30)
    assert done == [0] and len(_lane_calls(log)) == 2


def _sum_stubs(tmp_path, monkeypatch, trust_rc=0, **have):
    """The site stubs (box-a and box-b one site) plus a 2 MB local file over a 1 MB bulk size; each box's
    `sha256sum` answers from `have[host]` ({path: sha256}). Returns (args for an upload of the file, rsync log, box log, ssh log)."""
    import hashlib
    log, ssh = _site_stubs(tmp_path, monkeypatch, trust_rc=trust_rc)
    monkeypatch.setenv("TTP_COPY_BULK_MB", "1")
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (2 << 20))
    real = tmp_path / "stubs" / "ssh"
    real.rename(tmp_path / "stubs" / "ssh.real")
    real.write_text('#!/bin/sh\nfor a; do last=$a; done\ncase "$last" in sha256sum*) printf "%s\\n" "$*" >> '
                    f'{tmp_path}/ssh.log; cat {tmp_path}/sums.$(echo "$*" | sed \'s/.*[ @]\\(box-[a-z]\\) sha256sum.*/\\1/\')'
                    f' 2>/dev/null; exit 0;; esac\nexec {tmp_path}/stubs/ssh.real "$@"\n')
    real.chmod(0o755)
    sha = hashlib.sha256(big.read_bytes()).hexdigest()
    for host, paths in have.items():
        (tmp_path / f"sums.{host.replace('_', '-')}").write_text("".join(f"{sha if ok else '0' * 64}  {p}\n" for p, ok in paths.items()))
    return str(big), log, tmp_path / "box.log", ssh


def test_copy_lane_skips_a_big_file_already_on_the_target(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    big, log, box, ssh = _sum_stubs(tmp_path, monkeypatch, box_b={"/dst/big.bin": True})
    assert copylane.run("rsync", ["-a", big, "u@box-b:/dst/"]) == 0
    assert not _lane_calls(log) and not _lane_calls(box), "nothing copied, here or box to box"
    assert "already on u@box-b (same sha256)" in capsys.readouterr().err
    assert "box-b sha256sum -- /dst/big.bin" in _lane_calls(ssh)[0]


def test_copy_lane_copies_a_big_file_box_to_box_from_a_same_site_box_that_has_it(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    big, log, box, _ = _sum_stubs(tmp_path, monkeypatch, box_a={"/dst/big.bin": True}, box_b={"/dst/big.bin": False})
    assert copylane.run("rsync", ["-a", big, "box-b:/dst/"]) == 0
    assert not _lane_calls(log), "no copy across the bridge"
    assert _lane_calls(box)[0].endswith("/dst/big.bin box-b:/dst/")
    assert "is on box-a (same sha256)" in capsys.readouterr().err


def test_copy_lane_copies_normally_when_no_box_has_the_same_file(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, box, _ = _sum_stubs(tmp_path, monkeypatch, box_a={"/dst/big.bin": False})   # a mismatch there, nothing on the target
    assert copylane.run("rsync", ["-a", big, "box-b:/dst/"]) == 0
    assert len(_lane_calls(log)) == 1 and "--bwlimit=250" in _lane_calls(log)[0] and not _lane_calls(box)


@pytest.mark.parametrize("trust_rc", (3, 255))
def test_copy_lane_copies_normally_when_the_same_site_box_cannot_send(tmp_path, monkeypatch, trust_rc):
    from ttp import copylane
    big, log, box, _ = _sum_stubs(tmp_path, monkeypatch, trust_rc=trust_rc, box_a={"/dst/big.bin": True})
    copylane.run("rsync", ["-a", big, "box-b:/dst/"])
    assert len(_lane_calls(log)) == 1 and not _lane_calls(box)


def test_copy_lane_leaves_only_the_files_not_already_on_the_target(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, box, _ = _sum_stubs(tmp_path, monkeypatch, box_b={"/dst/big.bin": True})
    other = tmp_path / "other.bin"
    other.write_bytes(b"y" * (2 << 20))
    assert copylane.run("rsync", ["-a", big, str(other), "box-b:/dst/"]) == 0
    sent = _lane_calls(log)
    assert len(sent) == 1 and str(other) in sent[0] and big not in sent[0]


def test_copy_lane_hashes_a_local_file_once_per_path_size_and_mtime(tmp_path, monkeypatch):
    import os
    from ttp import copylane
    big, *_ = _sum_stubs(tmp_path, monkeypatch)
    first, st = copylane.local_sha(big), os.stat(big)
    open(big, "r+b").write(b"y")   # same size, mtime put back: the cache cannot tell
    os.utime(big, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert copylane.local_sha(big) == first
    os.utime(big, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert copylane.local_sha(big) != first


def test_copy_lane_copies_normally_when_the_target_has_a_different_file_and_no_box_has_it(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, box, _ = _sum_stubs(tmp_path, monkeypatch, box_b={"/dst/big.bin": False})
    assert copylane.run("rsync", ["-a", big, "box-b:/dst/"]) == 0
    assert len(_lane_calls(log)) == 1 and not _lane_calls(box)


def test_copy_lane_skips_a_big_scp_upload_already_on_the_target(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, *_ = _sum_stubs(tmp_path, monkeypatch, box_b={"/dst/big.bin": True})
    assert copylane.run("scp", [big, "box-b:/dst/"]) == 0 and not _lane_calls(log)


def test_copy_lane_never_reroutes_a_big_scp_upload_box_to_box(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, box, _ = _sum_stubs(tmp_path, monkeypatch, box_a={"/dst/big.bin": True})
    scp = tmp_path / "stubs" / "scp"
    scp.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/scp.log\nexit 0\n')
    scp.chmod(0o755)
    copylane.run("scp", ["-i", "key", big, "box-b:/dst/"])   # a form rsync has no plain version of
    assert len((tmp_path / "scp.log").read_text().splitlines()) == 1 and not _lane_calls(box)


@pytest.mark.parametrize("opt", ("-n", "--dry-run", "--remove-source-files", "-R", "--relative"))
def test_copy_lane_never_skips_a_dry_run_or_a_copy_that_removes_its_source(tmp_path, monkeypatch, opt):
    from ttp import copylane
    big, log, box, ssh = _sum_stubs(tmp_path, monkeypatch, box_b={"/dst/big.bin": True})
    copylane.run("rsync", [opt, "-a", big, "box-b:/dst/"])
    assert not any("sha256sum" in c for c in _lane_calls(ssh)), "no check, so no skip"


def _fetch_stubs(tmp_path, monkeypatch, origin=b"same", head="size", sidecar="https://example.test/files/big.bin"):
    """`_sum_stubs` plus a box `curl` that copies tmp_path/origin.bin (no file: a failed download) and logs its arguments,
    a sidecar for the big file and a `_head` that answers its size (or `head`). Returns (big path, rsync log, curl log, destination dir)."""
    big, log, box, ssh = _sum_stubs(tmp_path, monkeypatch)
    content = open(big, "rb").read()
    if origin is not None:
        (tmp_path / "origin.bin").write_bytes(content if origin == b"same" else origin)
    curl = tmp_path / "box" / "curl"
    curl.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/curl.log\nwhile [ $# -gt 1 ]; do [ "$1" = -o ] && out=$2; shift; done\n'
                    f'cp {tmp_path}/origin.bin "$out"\n')
    curl.chmod(0o755)
    if sidecar:
        open(big + ".url", "w").write(sidecar + "\n")
    from ttp import copylane
    answer = (len(content), None) if head == "size" else (head, None) if isinstance(head, int) else head
    monkeypatch.setattr(copylane, "_head", lambda url: answer)
    dst = tmp_path / "dst"
    dst.mkdir()
    return big, log, tmp_path / "curl.log", dst


def _no_temp_files(dst):
    return [f.name for f in dst.iterdir() if "ttp-fetch" in f.name] == []


def test_copy_lane_has_a_public_file_fetched_by_the_target_box_not_copied(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch)
    assert copylane.run("rsync", ["-a", big, f"box-b:{dst}/"]) == 0
    assert not _lane_calls(log), "nothing crossed the bridge"
    assert "https://example.test/files/big.bin" in curl.read_text()
    assert (dst / "big.bin").read_bytes() == open(big, "rb").read() and _no_temp_files(dst)
    assert "fetched" in capsys.readouterr().err


def test_copy_lane_fetches_a_hub_cache_file_from_its_public_resolve_url(tmp_path, monkeypatch):
    import shutil
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch, sidecar=None)
    cached = tmp_path / "hub" / "models--org--name" / "snapshots" / "abc123" / "sub" / "big.bin"
    cached.parent.mkdir(parents=True)
    shutil.copy(big, cached)
    assert copylane.run("rsync", ["-a", str(cached), f"box-b:{dst}/big.bin"]) == 0
    assert "https://huggingface.co/org/name/resolve/abc123/sub/big.bin" in curl.read_text()
    assert (dst / "big.bin").exists() and not _lane_calls(log)


@pytest.mark.parametrize("path,url", (
    ("/c/models--org--name/snapshots/r1/a b/w.bin", "https://huggingface.co/org/name/resolve/r1/a%20b/w.bin"),
    ("/c/datasets--org--ds/snapshots/r2/d.parquet", "https://huggingface.co/datasets/org/ds/resolve/r2/d.parquet"),
    ("/c/models--gpt2/snapshots/r3/w.bin", "https://huggingface.co/gpt2/resolve/r3/w.bin"),
    ("/c/spaces--org--app/snapshots/r4/w.bin", None),
    ("/c/blobs/w.bin", None)))
def test_public_origin_maps_a_hub_cache_path(path, url):
    from ttp import copylane
    assert copylane.public_origin(path) == url


@pytest.mark.parametrize("line", ("file:///etc/passwd", "https://u:p@example.test/x", "https://example.test/x?sig=abc",
                                  "https://example.test/x#f", "ftp://example.test/x", ""))
def test_public_origin_ignores_a_sidecar_that_is_no_plain_public_url(tmp_path, line):
    from ttp import copylane
    (tmp_path / "f.bin.url").write_text(line + "\n")
    assert copylane.public_origin(str(tmp_path / "f.bin")) is None


@pytest.mark.parametrize("origin,head", ((b"other bytes", "size"),   # the box downloads a different file: the sha256 check refuses it
                                         (None, "size"),   # the download fails
                                         (b"same", None),   # the origin is private, gated or unreachable
                                         (b"same", 12345),   # the origin's size is not the file's
                                         (b"same", (2 * 1024 * 1024, "f" * 64))))   # the origin's own sha256 is not the file's
def test_copy_lane_copies_normally_when_a_public_fetch_cannot_be_trusted(tmp_path, monkeypatch, capsys, origin, head):
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch, origin=origin, head=head)
    assert copylane.run("rsync", ["-a", big, f"box-b:{dst}/"]) == 0
    assert len(_lane_calls(log)) == 1 and "--bwlimit=250" in _lane_calls(log)[0], "the capped copy ran"
    assert not (dst / "big.bin").exists() and _no_temp_files(dst), "nothing wrong left on the box"
    assert head in (None, 12345) or isinstance(head, tuple) or "could not fetch" in capsys.readouterr().err


def test_public_head_sends_no_credential_and_stays_a_head_across_a_redirect(tmp_path, monkeypatch):
    import http.server
    import threading
    from ttp import copylane
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            seen.append((self.command, self.path, dict(self.headers)))
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/final")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Length", "42")
                self.send_header("X-Linked-Etag", '"' + "ab" * 32 + '"')
                self.end_headers()

        do_GET = do_HEAD

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for var in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "GH_TOKEN"):
        monkeypatch.setenv(var, "secret-token-value")
    try:
        assert copylane._head(f"http://127.0.0.1:{srv.server_port}/start") == (42, "ab" * 32)
    finally:
        srv.shutdown()
    assert [(m, p) for m, p, _ in seen] == [("HEAD", "/start"), ("HEAD", "/final")]
    assert not any("secret-token-value" in str(h) or "authorization" in {k.lower() for k in h} for *_, h in seen)


def test_copy_lane_never_gives_the_box_a_token_for_a_public_fetch(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch)
    monkeypatch.setenv("HF_TOKEN", "secret-token-value")
    assert copylane.run("rsync", ["-a", big, f"box-b:{dst}/"]) == 0
    assert "secret-token-value" not in (tmp_path / "ssh.log").read_text() + curl.read_text()


def test_copy_lane_public_fetch_can_be_turned_off(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch)
    monkeypatch.setenv("TTP_COPY_PUBLIC_FETCH", "0")
    assert copylane.run("rsync", ["-a", big, f"box-b:{dst}/"]) == 0
    assert len(_lane_calls(log)) == 1 and not curl.exists()
    assert copylane.env({})["TTP_COPY_PUBLIC_FETCH"] == "1"
    assert copylane.env({"copy": {"public_fetch": False}})["TTP_COPY_PUBLIC_FETCH"] == "0"


@pytest.mark.parametrize("opt", ("-n", "--dry-run", "--remove-source-files", "-R", "--relative", "--list-only", "--write-batch=b"))
def test_copy_lane_never_fetches_for_a_copy_the_lane_does_not_reroute(tmp_path, monkeypatch, opt):
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch)
    copylane.run("rsync", [opt, "-a", big, f"box-b:{dst}/"])
    assert not curl.exists() and not (dst / "big.bin").exists()


def test_public_origin_and_head_treat_a_malformed_origin_as_none(monkeypatch, tmp_path):
    from ttp import copylane
    (tmp_path / "f.bin.url").write_text("https://[x/f\n")
    assert copylane.public_origin(str(tmp_path / "f.bin")) is None
    import http.client
    monkeypatch.setattr(copylane.urllib.request.OpenerDirector, "open",
                        lambda *a, **k: (_ for _ in ()).throw(http.client.BadStatusLine("x")))
    assert copylane._head("http://127.0.0.1:1/f") is None


def test_copy_lane_fetches_into_a_directory_when_several_files_are_sent(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch)
    small = tmp_path / "small.txt"
    small.write_text("x")
    assert copylane.run("rsync", ["-a", big, str(small), f"box-b:{dst}/"]) == 0
    assert (dst / "big.bin").exists() and curl.exists() and len(_lane_calls(log)) == 1 and "small.txt" in _lane_calls(log)[0]
    curl.unlink()
    (dst / "big.bin").unlink()
    copylane.run("rsync", ["-a", big, str(small), f"box-b:{dst}/new"])   # no trailing slash: rsync makes the directory
    assert not curl.exists() and len(_lane_calls(log)) == 2


def test_public_fetch_script_uses_wget_without_curl_and_leaves_nothing_without_a_downloader(tmp_path):
    import hashlib
    import shutil
    import subprocess
    from ttp import copylane
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for tool in ("sh", "cp", "mv", "rm", "sha256sum"):
        os.symlink(shutil.which(tool), bin_ / tool)
    (tmp_path / "origin.bin").write_bytes(b"payload")
    sha = hashlib.sha256(b"payload").hexdigest()
    (bin_ / "timeout").write_text('#!/bin/sh\nshift\nexec "$@"\n')
    (bin_ / "wget").write_text(f'#!/bin/sh\nwhile [ $# -gt 1 ]; do [ "$1" = -O ] && out=$2; shift; done\ncp {tmp_path}/origin.bin "$out"\n')
    for tool in ("timeout", "wget"):
        (bin_ / tool).chmod(0o755)
    dst = tmp_path / "dst"
    dst.mkdir()

    def fetch():
        return subprocess.run(["sh", "-c", copylane.FETCH_SCRIPT, "sh", f"{dst}/", "https://example.test/f", sha, "f.bin", "5"],
                              env={"PATH": str(bin_)}, capture_output=True).returncode
    assert fetch() == 0 and (dst / "f.bin").read_bytes() == b"payload"
    (bin_ / "wget").unlink()
    (dst / "f.bin").unlink()
    assert fetch() == 127 and list(dst.iterdir()) == []


def test_copy_lane_never_public_fetches_to_a_home_relative_path(tmp_path, monkeypatch):
    from ttp import copylane
    big, log, curl, dst = _fetch_stubs(tmp_path, monkeypatch)
    copylane.run("rsync", ["-a", big, "box-b:~/models/"])
    assert not curl.exists()


def test_copy_lane_reads_the_project_config_as_it_is_now_not_the_run_start_values(tmp_path, monkeypatch, env):
    from ttp import copylane
    p = make(env)
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_RATE_KBPS=500)   # what the run started with
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    p.set_config("copy.lane", True)
    p.set_config("copy.rate_kbps", 2000)   # changed after the run started
    assert copylane.run("rsync", ["-a", "bridge-box:/big", str(tmp_path / "dl")]) == 0
    assert _lane_calls(log) == [f"--bwlimit=2000 --partial -a bridge-box:/big {tmp_path}/dl"]
    assert copylane.run("rsync", ["-a", "--bwlimit=100", "bridge-box:/big", str(tmp_path / "dl")]) == 0
    assert "--bwlimit=100" in _lane_calls(log)[1] and "--bwlimit=2000" not in _lane_calls(log)[1], "a caller's own limit stays"


def test_copy_lane_keeps_the_run_start_values_when_the_config_cannot_be_read(tmp_path, monkeypatch, env):
    from ttp import copylane
    from ttp.project import Project
    log = _lane_stubs(tmp_path, monkeypatch, TTP_COPY_RATE_KBPS=500)
    p = make(env)
    p.set_config("copy.rate_kbps", 2000)
    monkeypatch.setenv("TTP_PROJECT", str(p.base))
    (p.state / "project.last-good.json").unlink(missing_ok=True)
    p.config_path.write_text("{ not json")
    (p.state / "project.db").touch()   # an established project whose config is gone and has no last good copy
    fresh = Project(p.base)
    fresh.config()
    assert fresh.config_status == "unavailable"
    assert copylane.run("rsync", ["-a", "bridge-box:/big", str(tmp_path / "dl")]) == 0
    assert _lane_calls(log) == [f"--bwlimit=500 --partial -a bridge-box:/big {tmp_path}/dl"]


def _scp_stubs(tmp_path, monkeypatch, remote_rsync=True, **kw):
    """_cut_stubs plus a stub scp (logs its arguments) and a far box whose rsync check runs the script it is sent on
    these local paths, with rsync there only when `remote_rsync`."""
    log, sleeps = _cut_stubs(tmp_path, monkeypatch, **kw)
    ssh, scp = tmp_path / "stubs" / "ssh", tmp_path / "stubs" / "scp"
    ssh.write_text(ssh.read_text().replace("#!/bin/sh\n", f'#!/bin/sh\n[ "$1" = -G ] || echo "$*" >> {tmp_path}/ssh.log\n', 1))   # every call
    ssh.write_text(ssh.read_text() + f'case "$*" in *"command -v rsync"*) [ {int(remote_rsync)} = 1 ] || exit 1; eval "$(for l; do :; done; echo "$l")";; esac\n')
    scp.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/scp.log\nexit 0\n')
    scp.chmod(0o755)
    return log, sleeps


def test_copy_lane_runs_a_plain_scp_as_rsync_that_resumes_after_cuts(tmp_path, monkeypatch, capsys):
    from ttp import copylane
    log, sleeps = _scp_stubs(tmp_path, monkeypatch, rcs=(255, 255, 0), probe_fails=4)
    (tmp_path / "d").mkdir()
    (tmp_path / "far").mkdir()
    assert copylane.run("scp", ["-r", "-p", "-P", "2222", "-q", str(tmp_path / "d"), f"bridge-box:{tmp_path}/far/"]) == 0
    calls = _lane_calls(log)
    assert len(calls) == 3 and not (tmp_path / "scp.log").exists() and sum(sleeps) == 40
    assert calls[0] == f"--bwlimit=250 --partial -r -L -tp -q -e ssh -p 2222 {tmp_path}/d bridge-box:{tmp_path}/far/"
    assert "resuming, try 3" in capsys.readouterr().err


def test_copy_lane_runs_a_plain_scp_download_as_rsync(tmp_path, monkeypatch):
    from ttp import copylane
    log, _ = _scp_stubs(tmp_path, monkeypatch, rcs=(0, 0), probe_fails=0)
    assert copylane.run("scp", ["-r", "bridge-box:/a", "bridge-box:/b", str(tmp_path)]) == 0
    assert _lane_calls(log) == [f"--bwlimit=250 --partial -r -L -e ssh bridge-box:/a bridge-box:/b {tmp_path}"]
    (tmp_path / "file").write_text("x")
    assert copylane.run("scp", [f"bridge-box:{tmp_path}/file", "/d"]) == 0 and len(_lane_calls(log)) == 2


def test_copy_lane_waits_for_a_converted_scp_s_route_with_its_port_and_user(tmp_path, monkeypatch):
    from ttp import copylane
    log, _ = _scp_stubs(tmp_path, monkeypatch, rcs=(255, 0), probe_fails=1)
    assert copylane.run("scp", ["-P", "2222", f"me@bridge-box:{tmp_path}/f", "me@bridge-box:/g", "/d"]) == 0
    probes = [ln for ln in (tmp_path / "ssh.log").read_text().splitlines() if ln.endswith(" true")]
    assert len(probes) == 2 and all(ln.startswith("-p 2222 ") and ln.endswith(" me@bridge-box true") for ln in probes)


@pytest.mark.parametrize("args, rsync_there", [
    (["f", "bridge-box:/dst/"], False),                  # no rsync on the far end
    (["-r", "d", "bridge-box:/dst"], True),              # -r into a name that may not be a folder yet
    (["-r", "d", "bridge-box:{t}/missing/"], True),      # a trailing slash on a folder that does not exist yet
    (["-r", "d/", "bridge-box:{t}/far/"], True),         # a trailing slash puts the contents elsewhere in rsync
    (["-i", "key", "f", "bridge-box:/dst/"], True),      # an option rsync has no plain form for
    (["bridge-box:/a", "other-box:/b"], True),           # no local side
    (["d", "bridge-box:/dst/"], True),                   # a folder without -r: scp refuses it, rsync would skip it
    (["bridge-box:{t}/far", "/d"], True),                # a far folder without -r, the same
    (["bridge-box:~/x", "/d"], True),                    # a far path the check cannot read
    (["bridge-box:", "/d"], True),                       # the far home folder
])
def test_copy_lane_keeps_scp_and_says_a_cut_copy_starts_over(tmp_path, monkeypatch, capsys, args, rsync_there):
    from ttp import copylane
    log, _ = _scp_stubs(tmp_path, monkeypatch, remote_rsync=rsync_there, rcs=(0,), probe_fails=0)
    (tmp_path / "f").write_text("x")
    (tmp_path / "d").mkdir()
    (tmp_path / "far").mkdir()
    monkeypatch.chdir(tmp_path)
    assert copylane.run("scp", [a.replace("{t}", str(tmp_path)) for a in args]) == 0
    assert not _lane_calls(log) and len((tmp_path / "scp.log").read_text().splitlines()) == 1
    assert "a cut copy starts over" in capsys.readouterr().err
