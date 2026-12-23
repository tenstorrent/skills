from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts" / "landlock_write_restrict.c"


def compile_helper(tmp_path: Path) -> Path:
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("C compiler is unavailable")

    executable = tmp_path / "landlock-write-restrict"
    subprocess.run(
        [compiler, "-O2", "-Wall", "-Wextra", "-Werror", str(SOURCE), "-o", str(executable)],
        check=True,
    )
    return executable


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock is Linux-only")
def test_landlock_write_restrict_allows_only_named_tree(tmp_path: Path) -> None:
    executable = compile_helper(tmp_path)

    allowed = tmp_path / "allowed"
    denied = tmp_path / "denied"
    allowed.mkdir()
    denied.mkdir()
    script = """
from pathlib import Path
import sys

allowed = Path(sys.argv[1])
denied = Path(sys.argv[2])
(allowed / "created").write_text("ok", encoding="utf-8")
try:
    (denied / "blocked").write_text("bad", encoding="utf-8")
except PermissionError:
    pass
else:
    raise SystemExit("write outside Landlock allowlist succeeded")
"""
    result = subprocess.run(
        [
            str(executable),
            "--allow",
            str(allowed),
            "--",
            sys.executable,
            "-c",
            script,
            str(allowed),
            str(denied),
        ],
        text=True,
        capture_output=True,
    )
    if result.returncode != 0 and "landlock ABI query" in result.stderr:
        pytest.skip(f"Landlock is unavailable: {result.stderr.strip()}")
    assert result.returncode == 0, result.stderr
    assert (allowed / "created").read_text(encoding="utf-8") == "ok"
    assert not (denied / "blocked").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock is Linux-only")
def test_landlock_write_restrict_rejects_path_lookup(tmp_path: Path) -> None:
    executable = compile_helper(tmp_path)
    allowed = tmp_path / "allowed"
    allowed.mkdir()

    result = subprocess.run(
        [str(executable), "--allow", str(allowed), "--", "python3", "-c", "pass"],
        text=True,
        capture_output=True,
    )
    if result.returncode != 0 and "landlock ABI query" in result.stderr:
        pytest.skip(f"Landlock is unavailable: {result.stderr.strip()}")
    assert result.returncode != 0
    assert "COMMAND must be an absolute path" in result.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock is Linux-only")
def test_landlock_write_restrict_does_not_interpret_shell_metacharacters(tmp_path: Path) -> None:
    executable = compile_helper(tmp_path)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    injected = allowed / "injected"
    literal_argument = f"; touch {injected}"

    result = subprocess.run(
        [
            str(executable),
            "--allow",
            str(allowed),
            "--",
            sys.executable,
            "-c",
            "import sys; raise SystemExit(sys.argv[1] != sys.argv[2])",
            literal_argument,
            literal_argument,
        ],
        text=True,
        capture_output=True,
    )
    if result.returncode != 0 and "landlock ABI query" in result.stderr:
        pytest.skip(f"Landlock is unavailable: {result.stderr.strip()}")
    assert result.returncode == 0, result.stderr
    assert not injected.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock is Linux-only")
def test_landlock_write_restrict_forwards_termination_signal(tmp_path: Path) -> None:
    executable = compile_helper(tmp_path)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    child_pid_file = allowed / "child.pid"
    child_script = (
        "import os, pathlib, sys, time; "
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8'); "
        "time.sleep(30)"
    )

    helper = subprocess.Popen(
        [
            str(executable),
            "--allow",
            str(allowed),
            "--",
            sys.executable,
            "-c",
            child_script,
            str(child_pid_file),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 5
        while not child_pid_file.exists() and helper.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if helper.poll() is not None:
            stderr = helper.communicate()[1]
            if "landlock ABI query" in stderr:
                pytest.skip(f"Landlock is unavailable: {stderr.strip()}")
            pytest.fail(f"helper exited before starting child: {stderr}")
        assert child_pid_file.exists(), "child did not start"
        child_pid = int(child_pid_file.read_text(encoding="utf-8"))

        helper.send_signal(signal.SIGTERM)
        assert helper.wait(timeout=5) == 128 + signal.SIGTERM
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
    finally:
        if helper.poll() is None:
            helper.kill()
            helper.wait()
