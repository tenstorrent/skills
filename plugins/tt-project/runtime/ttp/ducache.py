# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ttp du <path>`: a folder's size from a cache, so a run never walks a big tree for a number another run just
measured. An answer younger than FRESH_S is the cache's; an older one is given as is, marked with its age, and a
niced background `ttp du --refresh` replaces it (one at a time per path). A path never measured starts that
background walk (bounded by MEASURE_S, nothing saved when cut short) and is answered "not measured yet". Never / or a home folder
(knownpaths.walk_root_ok): the answer there is a known path (`ttp paths`)."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import knownpaths, project

FRESH_S = 600
MEASURE_S = 900
DIR = "du-cache"   # under ~/.tt-project, one file per measured path


def _file(path: Path) -> Path:
    return project.HOME_DIR / DIR / (hashlib.sha1(str(path).encode()).hexdigest()[:20] + ".json")


def measure(path: Path) -> dict:
    """One niced `du -sxk` of `path` within MEASURE_S, saved to the cache; a walk cut short saves nothing (du prints at the end)."""
    from . import boundedchild
    res = boundedchild.run(["nice", "-n", "19", "du", "-sxk", "--", str(path)], MEASURE_S, text=True, stderr="devnull", grace=1)
    kb = (res.out.split("\t")[0] if res.out else "").strip()
    if not kb.isdigit():
        return {}
    rec = {"path": str(path), "bytes": int(kb) * 1024, "at": time.time()}
    project.durable_write(_file(path), json.dumps(rec), sync=False)
    return rec


def _refresh_in_background(path: Path) -> None:
    """Start `ttp du --refresh` unless one started within MEASURE_S (its marker file says so)."""
    marker = _file(path).with_suffix(".refreshing")
    try:
        if time.time() - marker.stat().st_mtime < MEASURE_S:
            return
    except OSError:
        pass
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        x for x in (str(Path(__file__).resolve().parent.parent), os.environ.get("PYTHONPATH")) if x)}
    # own session: the niced walk must outlive the asking command; it ends itself within MEASURE_S
    subprocess.Popen([sys.executable, "-m", "ttp", "du", "--refresh", str(path)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=env)


def answer(path: str | Path, now: float | None = None) -> str | None:
    """The line `ttp du` prints for `path`, or None for a root no walk may start at."""
    path = Path(os.path.abspath(os.path.expanduser(str(path))))
    if not knownpaths.walk_root_ok(path):
        return None
    now = time.time() if now is None else now
    try:
        rec = json.loads(_file(path).read_text())
    except (OSError, ValueError):
        rec = None
    if rec is None:   # never walked in the foreground: the niced background walk fills the cache
        _refresh_in_background(path)
        return f"{path}: not measured yet; measuring in the background (niced), ask again in a few minutes"
    age = max(now - rec["at"], 0)
    if age >= FRESH_S:
        _refresh_in_background(path)
    note = f"; {int(age // 60)} min old, refreshing in the background" if age >= FRESH_S else f"; cached, {int(age // 60)} min old"
    return f"{rec['bytes'] / 2**30:.1f} GiB\t{path}{note}"
