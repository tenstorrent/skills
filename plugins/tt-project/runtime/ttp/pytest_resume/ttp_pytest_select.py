# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""pytest plugin the push queue loads (`-p ttp_pytest_select`) to run only a check's prompt size cap
tests (a cap probe, pushpass.select_env), or only a tests gate's failing ids (gatejudge.select_env).

TTP_PYTEST_SELECT is a regex (delivery.push_cap_tests): this run keeps only the tests whose name, the
part of the node id after its last `::`, it matches (re.search, as conflictfix.cap_failure reads a
failing id) and deselects the rest. TTP_PYTEST_SELECT_IDS, one full node id per line, keeps only the
tests with one of those ids (as pytest's node id or relative to the current directory, as its summary
prints them; set but empty: none), so a same-named test in another file never runs. Each of those ids
the collection does not have is named in a "ttp select: not collected: <id>" line of the terminal
summary (gatejudge.not_collected; under xdist the workers' lists reach it), never dropped silently.
TTP_PYTEST_SELECT_ALSO (compressed: _Z) with TTP_PYTEST_SELECT_ALSO_MARK adds tests to a run selected by a
marker (`-m smoke`): the tests matching an entry, in FILES' form, get that marker, so the run keeps them beside
the marked ones (testpick.widen: the tests a landing's diff reaches join the smoke run).
TTP_PYTEST_SELECT_FILES, one entry per line (testpick, a task's targeted `ttp checks`), keeps only the
tests matching an entry: a path keeps the tests defined in that file (a case file an aggregator test
file executes, or a test file), `path::name` the test function `name` of test file `path` (or of the
case file `path`, wherever it is collected). The filters
combine (a test must pass each one set). A list too long for one variable comes zlib-compressed and base64 in
TTP_PYTEST_SELECT_FILES_Z. A run that keeps none exits 5, pytest's "no tests" status.
It acts only in the pytest process it was loaded into and its xdist workers: it takes its load, its
TTP_PYTEST_SELECT* settings and its folder on PYTHONPATH out of the environment, so a pytest a test
starts runs without it. The folder stays while PYTEST_ADDOPTS still loads another plugin from it. An xdist controller, which runs no test, keeps them: its workers, started after
it loads, load the plugin from the environment they inherit and get the settings from the controller.
Loaded through pytest's pythonpath option naming its folder (pushpass.select_opts: a check script may set
its own PYTHONPATH), it puts the run's own ini pythonpath, which that option replaced, back on sys.path."""
from __future__ import annotations

import base64
import configparser
import inspect
import os
import re
import shlex
import sys
import zlib
from pathlib import Path

import pytest

ENV = "TTP_PYTEST_SELECT"
IDS_ENV = "TTP_PYTEST_SELECT_IDS"
FILES_ENV = "TTP_PYTEST_SELECT_FILES"
FILES_Z_ENV = FILES_ENV + "_Z"   # the same list zlib-compressed and base64 (testpick.pack)
ALSO_ENV = ENV + "_ALSO"         # entries (as FILES) a marker-selected run (-m <ALSO_MARK_ENV>) runs besides its own
ALSO_MARK_ENV = ENV + "_ALSO_MARK"
ALSO_Z_ENV = ALSO_ENV + "_Z"
NAME = "ttp_pytest_select"
MISSING = "ttp select: not collected:"
_KEY = "ttp_select_missing"


def _strip_env() -> None:
    """Take the plugin's load, settings and folder out of the environment children inherit."""
    for k in [k for k in os.environ if k.startswith(ENV)]:
        os.environ.pop(k, None)
    here = os.path.dirname(os.path.realpath(__file__))
    try:
        words = shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))   # as pytest reads it: a quoted folder is one word
    except ValueError:
        words = os.environ.get("PYTEST_ADDOPTS", "").split()
    kept = [w for i, w in enumerate(words) if not (w == "-p" and words[i + 1:i + 2] == [NAME]
                                                   or w == NAME and words[i - 1:i] == ["-p"] or w == "-p" + NAME
                                                   or w == "-o" and _ours(words[i + 1:i + 2], here)
                                                   or _ours([w], here) and words[i - 1:i] == ["-o"])]
    if kept:
        os.environ["PYTEST_ADDOPTS"] = shlex.join(kept)
    else:
        os.environ.pop("PYTEST_ADDOPTS", None)
    pp = os.environ.get("PYTHONPATH")
    if pp is not None and not _loads_from(kept, here):
        rest = [e for e in pp.split(os.pathsep) if not e or os.path.realpath(e) != here]
        if any(rest):
            os.environ["PYTHONPATH"] = os.pathsep.join(rest)
        else:
            os.environ.pop("PYTHONPATH", None)


def _ini_pythonpath(inipath) -> str | None:
    """The ini file's own `pythonpath` value, read with the standard library: configparser parses
    the ini files pytest reads (pytest.ini, tox.ini, setup.cfg). A pyproject.toml value has no
    Python 3.9 parser, so a toml-only config restores nothing (its inicfg value stays as it is)."""
    if inipath is None or str(inipath).endswith(".toml"):
        return None
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(str(inipath), encoding="utf-8")
        section = "tool:pytest" if str(inipath).endswith(".cfg") else "pytest"
        return parser.get(section, "pythonpath", fallback=None)
    except (configparser.Error, OSError, ValueError):
        return None


def _ours(words: list, here: str) -> bool:
    """An option-value word that names this plugin's folder first, with any of the project's ini
    pythonpath entries after it (pushpass.select_opts): a child's own ini file supplies those."""
    value = (words or [""])[0]
    k, eq, v = value.partition("=")
    if k != "pythonpath" or not eq or not v:
        return False
    try:
        entries = shlex.split(v)   # as pytest's ini "paths" value splits it
    except ValueError:
        return False
    return bool(entries) and os.path.realpath(entries[0]) == here


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config):
    """Loaded through pytest's pythonpath option naming this folder first (pushpass.select_opts): the
    option's copy of the tree top's ini pythonpath is resolved against the run's own ini folder, so the
    run's own ini pythonpath, which the option replaced — a run under another ini (a nested folder's
    own ini, `-c`) would otherwise lose its own entries — goes back on sys.path, as pytest puts it,
    before any conftest imports from it. Entries pytest already put on sys.path are left as they are."""
    here = os.path.dirname(os.path.realpath(__file__))
    try:
        given = [os.path.realpath(p) for p in early_config.getini("pythonpath")]
    except ValueError:   # a pytest older than its pythonpath option
        return
    if not given or given[0] != here:
        return
    top = early_config.inipath.parent if early_config.inipath else early_config.invocation_params.dir

    def resolved_paths(raw):
        """An ini pythonpath value as path strings, resolved the way pytest resolves it (against the
        ini's own folder), as its `-o` override is resolved too: a string is split as the ini
        `paths` type splits it; a list value (toml) holds each entry by itself."""
        if isinstance(raw, str):
            raw = shlex.split(raw)
        return [str(top / p) for p in (raw if isinstance(raw, list) else [])]

    raw = early_config.inicfg.get("pythonpath")
    raw = getattr(raw, "value", raw)   # pytest 9 wraps every inicfg value in a ConfigValue
    if raw is None or [os.path.realpath(p) for p in resolved_paths(raw)] == given:
        # pytest 9 merges `-o` overrides into the config's inicfg, so the project's
        # own value survives only in the ini file (pytest 8 and older keep inicfg as the file's own).
        raw = _ini_pythonpath(early_config.inipath)
    had = {os.path.realpath(p) for p in sys.path}
    add = [p for p in resolved_paths(raw) if os.path.realpath(p) not in had]
    sys.path[:0] = add
    early_config.add_cleanup(lambda: [sys.path.remove(p) for p in add if p in sys.path])


def _loads_from(words: list, folder: str) -> bool:
    """PYTEST_ADDOPTS `words` still load another plugin from `folder` (`-p name` or `-pname`), as the
    added-tests rerun's ttp_pytest_rerun does: a pytest a test starts imports it from there."""
    names = [words[i + 1] for i, w in enumerate(words[:-1]) if w == "-p"]
    names += [w[2:] for w in words if w.startswith("-p") and len(w) > 2]
    return any(n.isidentifier() and os.path.isfile(os.path.join(folder, n + ".py")) for n in names)


def _controller(config) -> bool:
    """This process is an xdist controller that starts workers (they inherit its environment)."""
    o = getattr(config, "option", None)
    return not hasattr(config, "workerinput") and getattr(o, "dist", "no") not in ("no", None) \
        and bool(getattr(o, "tx", None)) and not getattr(o, "collectonly", False)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    given = getattr(config, "workerinput", None)
    if given is not None and given.get(NAME) is not None:
        config._ttp_select_env = dict(given[NAME])
    else:   # read before the strip
        config._ttp_select_env = {k: v for k, v in os.environ.items() if k.startswith(ENV)}
    if not _controller(config):
        _strip_env()


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    node.workerinput[NAME] = getattr(node.config, "_ttp_select_env", {})


def _entries(text: str | None) -> tuple[set, set]:
    """(paths, (path, test name) pairs) of the entries in `text`, one per line."""
    paths, tests = set(), set()
    for e in (text or "").splitlines():
        if e.strip():
            p, _, name = e.strip().partition("::")
            (tests.add((p, name)) if name else paths.add(p))
    return paths, tests


@pytest.hookimpl(tryfirst=True)   # before pytest's own -m filter, so the added tests count as marked
def pytest_collection_modifyitems(config, items):
    env = getattr(config, "_ttp_select_env", None)
    env = {k: v for k, v in os.environ.items() if k.startswith(ENV)} if env is None else env
    also = env.get(ALSO_ENV)
    if also is None and env.get(ALSO_Z_ENV):
        also = zlib.decompress(base64.b64decode(env[ALSO_Z_ENV])).decode()
    if also and (mark := env.get(ALSO_MARK_ENV)):
        a_paths, a_tests = _entries(also)
        for item in items:
            if _in_files(item, a_paths, a_tests):
                item.add_marker(mark)
    pattern, ids, files = env.get(ENV), env.get(IDS_ENV), env.get(FILES_ENV)
    if files is None and env.get(FILES_Z_ENV):
        files = zlib.decompress(base64.b64decode(env[FILES_Z_ENV])).decode()
    if not pattern and ids is None and files is None:
        return
    paths, tests = _entries(files)
    rx = re.compile(pattern) if pattern else None
    want = {i.strip() for i in (ids or "").splitlines() if i.strip()}
    have = {n for i in items for n in (i.nodeid, _cwd_relative(config, i.nodeid))}
    missing = sorted(want - have)
    setattr(config, "_" + _KEY, missing)
    if hasattr(config, "workeroutput"):   # an xdist worker: the controller prints them
        config.workeroutput[_KEY] = missing

    def keep(item) -> bool:
        if rx is not None and not rx.search(item.nodeid.rpartition("::")[2]):
            return False
        if files is not None and not _in_files(item, paths, tests):
            return False
        return ids is None or item.nodeid in want or _cwd_relative(config, item.nodeid) in want
    gone = [i for i in items if not keep(i)]
    if gone:
        items[:] = [i for i in items if keep(i)]
        config.hook.pytest_deselected(items=gone)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    got = getattr(node, "workeroutput", {}).get(_KEY)
    if got:
        cfg = node.config
        setattr(cfg, "_" + _KEY, sorted(set(getattr(cfg, "_" + _KEY, [])) | set(got)))


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    for i in getattr(config, "_" + _KEY, []):
        terminalreporter.write_line(f"{MISSING} {i}")


def _ends(path: str, rel: str) -> bool:
    path = path.replace(os.sep, "/")
    return path == rel or path.endswith("/" + rel)


def _in_files(item, paths: set, tests: set) -> bool:
    where = str(getattr(item, "path", "") or getattr(item, "fspath", ""))
    fn = getattr(item, "function", None)
    try:
        code = inspect.unwrap(fn).__code__.co_filename if fn is not None else ""
    except (AttributeError, ValueError):
        code = ""
    name = getattr(item, "originalname", None) or item.name.partition("[")[0]
    return any(_ends(code, p) or _ends(where, p) for p in paths) \
        or any(n == name and (_ends(where, p) or _ends(code, p)) for p, n in tests)


def _cwd_relative(config, nodeid: str) -> str:
    """`nodeid` relative to the current directory, as pytest's summary prints it. Computed here, not by
    config.cwd_relative_nodeid: pytest 9 takes a node id object there, not the item's string."""
    try:
        root, here = Path(config.rootpath), Path(config.invocation_params.dir)
    except (AttributeError, TypeError):
        return nodeid
    if root == here:
        return nodeid
    path, sep, rest = nodeid.partition("::")
    return Path(os.path.relpath(root / path, here)).as_posix() + sep + rest
