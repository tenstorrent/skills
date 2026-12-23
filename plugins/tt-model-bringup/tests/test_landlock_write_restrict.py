from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts" / "landlock_write_restrict.c"


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock is Linux-only")
def test_landlock_write_restrict_allows_only_named_tree(tmp_path: Path) -> None:
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("C compiler is unavailable")

    executable = tmp_path / "landlock-write-restrict"
    subprocess.run(
        [compiler, "-O2", "-Wall", "-Wextra", "-Werror", str(SOURCE), "-o", str(executable)],
        check=True,
    )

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
