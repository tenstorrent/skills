# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""pytest plugin a full local post-landing run loads (`-p ttp_pytest_cover`, testcover.env) to record which
functions each test calls.

TTP_PYTEST_COVER names a folder. Each test runs under a profile hook that notes every function it calls
whose code file is inside the run's root and outside the tests; at the session's end each process (the
main one, each xdist worker) writes `<pid>.json` there: {test entry: ["<file>:<function>", ...]}. A test entry
is `<file of the test function>::<its name>`, the selection plugin's form (a case file's test under its own
file), a parametrized test under its function's name. It selects, skips and changes nothing else. It
acts only in the pytest process it was loaded into: it takes its load and folder out of the environment,
so a pytest a test starts runs without it."""
from __future__ import annotations

import inspect
import json
import os
import sys
import threading
from pathlib import Path

import pytest

ENV, NAME = "TTP_PYTEST_COVER", "ttp_pytest_cover"


def _strip_env() -> str:
    path = os.environ.pop(ENV, "")
    words = os.environ.get("PYTEST_ADDOPTS", "").split()
    kept = [w for i, w in enumerate(words) if not (w == "-p" and words[i + 1:i + 2] == [NAME]
                                                   or w == NAME and words[i - 1:i] == ["-p"])]
    if kept:
        os.environ["PYTEST_ADDOPTS"] = " ".join(kept)
    else:
        os.environ.pop("PYTEST_ADDOPTS", None)
    return path


class Cover:
    def __init__(self, path: str, root: Path):
        self.path, self.root, self.me = path, str(root) + os.sep, os.path.abspath(__file__)
        self.seen: set = set()
        self.keys: dict = {}   # code object: "<file>:<function>", or "" for one that is not source under the root
        self.tests: dict[str, list[str]] = {}

    def _profile(self, frame, event, _arg):
        if event != "call":
            return
        code = frame.f_code
        key = self.keys.get(code)
        if key is None:
            name, file = code.co_name, code.co_filename
            ok = code.co_flags & inspect.CO_NEWLOCALS and file.startswith(self.root) and file != self.me and not name.startswith("<") \
                and "/tests/" not in file[len(self.root) - 1:]
            key = self.keys[code] = f"{file[len(self.root):]}:{name}" if ok else ""
        if key:
            self.seen.add(key)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item):
        self.seen = set()
        threading.setprofile(self._profile)
        sys.setprofile(self._profile)
        try:
            yield
        finally:
            sys.setprofile(None)
            threading.setprofile(None)
            try:
                file = item.reportinfo()[0]
                entry = f"{Path(file).resolve().relative_to(self.root)}::{getattr(item, 'originalname', None) or item.name}"
            except (ValueError, OSError):
                entry = ""
            if entry:
                self.tests[entry] = sorted(set(self.tests.get(entry, ())) | self.seen)

    def pytest_sessionfinish(self):
        if not self.tests:
            return
        tmp = Path(self.path) / f"{os.getpid()}.json.tmp"
        try:
            tmp.write_text(json.dumps(self.tests))
            os.replace(tmp, tmp.with_suffix(""))
        except OSError:   # a coverage note never fails the run
            tmp.unlink(missing_ok=True)


def pytest_configure(config):
    if hasattr(config, "workerinput") or getattr(config.option, "dist", "no") == "no":   # not xdist's controller
        path = _strip_env()
    else:   # the workers it starts inherit the folder, and take it out
        path = ""
    if path:
        config.pluginmanager.register(Cover(path, config.rootpath.resolve()), "ttp-pytest-cover")
