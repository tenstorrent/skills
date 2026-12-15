# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Which tests call which functions, recorded by a full local post-landing run and read by the smoke pick.

A static pick (testpick) cannot place a test that reaches a changed function only through other code (a
command's behaviour, a prompt built from many parts). A full local run of a plain pytest check that finds
the map older than MAX_AGE_S loads the ttp_pytest_cover plugin (`env`); `merge` folds what it recorded into
FILE in the project's state folder: {"funcs": ["<file>:<function>"], "tests": {entry: [indexes]}, "sha"}, a
newer run replacing the tests it ran. A function that more than MAX_TESTS tests call says nothing about
one of them, so it is left out. `load` gives the other way round, and `covering` the tests that call a
function a diff changes, fewest-calling function first (testpick.also ranks them). Without a map the
pick is the static one."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent / "pytest_resume"
FILE, PLUGIN = "test-cover.json", "ttp_pytest_cover"
MAX_AGE_S = 12 * 3600   # a map older than this is recorded again by the next full local run
TRIED = "test-cover.tried"
RETRY_S = 6 * 3600      # after a recording run left no fresh map (cut by a limit, say), no new one starts for this long
MAX_TESTS = 1000        # a function more tests than this call is left out


def _read(state: Path) -> dict:
    try:
        data = json.loads((Path(state) / FILE).read_text())
        return data if isinstance(data.get("funcs"), list) and isinstance(data.get("tests"), dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _age(path: Path, now: float | None) -> float | None:
    try:
        return (now or time.time()) - path.stat().st_mtime
    except OSError:
        return None


def due(state: Path, now: float | None = None) -> bool:
    age = _age(Path(state) / FILE, now)
    if age is not None and age <= MAX_AGE_S:
        return False
    tried = _age(Path(state) / TRIED, now)   # a recording that never finishes must not repeat at every landing
    return tried is None or tried > RETRY_S


def note_tried(state: Path) -> None:
    """Note that a recording run ended without leaving a fresh map: `due` stays false for RETRY_S."""
    try:
        (Path(state) / TRIED).write_text(str(time.time()))
    except OSError:
        pass


def env(folder: Path, env: dict) -> dict:
    """The variables that load the cover plugin with `folder` as the place each process writes to."""
    pp = os.pathsep.join(filter(None, (str(PLUGIN_DIR), env.get("PYTHONPATH", ""))))
    opts = " ".join(filter(None, (env.get("PYTEST_ADDOPTS", ""), f"-p {PLUGIN}")))
    return {"PYTHONPATH": pp, "PYTEST_ADDOPTS": opts, "TTP_PYTEST_COVER": str(folder)}


def merge(state: Path, folder: Path, sha: str = "") -> int:
    """Fold the files the cover plugin wrote in `folder` into the map; the number of tests recorded."""
    seen: dict[str, set[str]] = {}
    for f in Path(folder).glob("*.json"):
        try:
            for entry, funcs in json.loads(f.read_text()).items():
                seen.setdefault(entry, set()).update(funcs)
        except (OSError, ValueError, AttributeError):
            continue
    if not seen:
        return 0
    from .project import write_json
    old = _read(state)
    names = old.get("funcs", [])
    tests = {e: {names[i] for i in ix if i < len(names)} for e, ix in old.get("tests", {}).items()} | seen
    calls: dict[str, int] = {}
    for funcs in tests.values():
        for fn in funcs:
            calls[fn] = calls.get(fn, 0) + 1
    keep = sorted(fn for fn, n in calls.items() if n <= MAX_TESTS)
    at = {fn: i for i, fn in enumerate(keep)}
    write_json(Path(state) / FILE, {"funcs": keep, "sha": sha, "at": time.time(),
                                    "tests": {e: sorted(at[f] for f in fs if f in at) for e, fs in tests.items()}})
    return len(seen)


def load(state: Path) -> dict[str, list[str]]:
    """{"<file>:<function>": the tests that call it}; {} when nothing was recorded."""
    data = _read(state)
    names, out = data.get("funcs", []), {}
    for entry, ix in data.get("tests", {}).items():
        for i in ix:
            if i < len(names):
                out.setdefault(names[i], []).append(entry)
    return out


def covering(cover: dict[str, list[str]], changed: dict[str, set[str]]) -> dict[str, int]:
    """{test entry: how many tests call the changed function it calls with the fewest}, for the functions
    `changed` ({file: its changed function names}) names."""
    out: dict[str, int] = {}
    for path, names in changed.items():
        for name in names:
            tests = cover.get(f"{path}:{name}", ())
            for entry in tests:
                out[entry] = min(out.get(entry, len(tests)), len(tests))
    return out
