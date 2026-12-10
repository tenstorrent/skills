# The bridge copy lane (`ttp copy`, copylane.py, bin/rsync), of tests/test_tt_project_runtime.py, which runs this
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
        + '*) echo hostname far; echo proxyjump none;; esac; fi\n')
    (stubs / "rsync").write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/rsync.log\nn=$(wc -l < {tmp_path}/rsync.log)\n'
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
    for k, v in {"TTP_COPY_LANE": "1", **setting}.items():
        monkeypatch.setenv(k, str(v))
    return tmp_path / "rsync.log"


def _calls(log):
    return log.read_text().splitlines() if log.exists() else []


def test_copy_lane_settings_come_from_config_and_default_off():
    from ttp import copylane
    assert copylane.env(None) == {"TTP_COPY_LANE": "0", "TTP_COPY_SLOTS": "1", "TTP_COPY_BULK_MB": "50",
                                  "TTP_COPY_RATE_KBPS": "250"}
    got = copylane.env({"copy": {"lane": True, "slots": 2, "bulk_mb": 10, "rate_kbps": 100}})
    assert got == {"TTP_COPY_LANE": "1", "TTP_COPY_SLOTS": "2", "TTP_COPY_BULK_MB": "10", "TTP_COPY_RATE_KBPS": "100"}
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


def test_copy_lane_finds_routes_through_a_forward(tmp_path, monkeypatch):
    from ttp import copylane
    _lane_stubs(tmp_path, monkeypatch)
    assert copylane.crosses_bridge("bridge-box") and copylane.crosses_bridge("jump-box")
    assert copylane.crosses_bridge("via-alias") and not copylane.crosses_bridge("other-box")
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
    assert _calls(log) == [f"--bwlimit=250 --partial -a bridge-box:/big {tmp_path}/dl",
                           f"--bwlimit=250 --partial -a {tmp_path}/small bridge-box:/y"]


def test_copy_lane_leaves_other_copies_as_they_were(tmp_path, monkeypatch):
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch)
    for args in (["-a", "/a", "/b"], ["-a", "/a", "other-box:/b"], ["-e", "rsh", "/a", "bridge-box:/b"]):
        assert copylane.run("rsync", args) == 0
    monkeypatch.setenv("TTP_COPY_LANE", "0")
    assert copylane.run("rsync", ["-a", "/a", "bridge-box:/b"]) == 0
    assert not _calls(log), "the stub ran only through the untouched exec"
    assert (tmp_path / "plain.log").read_text().splitlines() == [
        "rsync -a /a /b", "rsync -a /a other-box:/b", "rsync -e rsh /a bridge-box:/b", "rsync -a /a bridge-box:/b"]


def test_copy_lane_resumes_after_a_cut_and_returns_the_last_exit_code(tmp_path, monkeypatch):
    from ttp import copylane
    log = _lane_stubs(tmp_path, monkeypatch, rcs=(255, 12, 0))
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 0
    assert len(_calls(log)) == 3 and all("--partial" in c for c in _calls(log))
    (tmp_path / "rsync.log").unlink()
    _lane_stubs(tmp_path, monkeypatch, rcs=(23,))   # a real error is not retried and its code comes back
    assert copylane.run("rsync", ["-a", "bridge-box:/f", "/d"]) == 23 and len(_calls(log)) == 1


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
    assert locks.queued(shared.root(), copylane.RESOURCE) and not _calls(log) and not done
    held.close()
    t.join(30)
    assert done == [0] and len(_calls(log)) == 1
    assert locks.try_take(paths, "after") is not None, "the slot is free again once the copy ends"


def test_copy_lane_wrapper_runs_the_real_rsync_beyond_its_own_directory(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path
    log = _lane_stubs(tmp_path, monkeypatch)
    plugin = Path(__file__).resolve().parents[1] / "plugins" / "tt-project"
    harness = tmp_path / "harness"
    (harness / "bin").mkdir(parents=True)
    shutil.copy(plugin / "template" / "bin" / "rsync", harness / "bin" / "rsync")
    os.symlink(plugin / "runtime", harness / "runtime")
    env = {**os.environ, "PATH": f"{harness / 'bin'}:{os.environ['PATH']}", "TTP_PYTHON": sys.executable}
    got = subprocess.run(["rsync", "-a", "bridge-box:/f", "/d"], env=env, capture_output=True, text=True, timeout=60)
    assert got.returncode == 0, got.stderr
    assert _calls(log) == ["--bwlimit=250 --partial -a bridge-box:/f /d"]
    got = subprocess.run(["rsync", "-a", "/a", "/b"], env=env, capture_output=True, text=True, timeout=60)
    assert got.returncode == 0 and _calls(log)[-1] == "-a /a /b", "a local copy: the real rsync, as given"
