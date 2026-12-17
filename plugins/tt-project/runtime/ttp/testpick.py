# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Targeted task checks: `ttp checks` runs only the tests a task's diff can affect, while `ttp push` and
the push queue run their own checks in full on the exact commit they push (they never call this).

A project check that is one plain local pytest run of listed test files is narrowed by the diff from the
merge base with the push target to HEAD. Its units are each top-level test function of a listed file (with
the same-file helpers and fixtures it uses), each case file `tests/X/<area>_cases.py` a listed
`tests/test_X.py` executes, and a listed file without top-level tests whole. A changed case file runs
itself and, as case files share one namespace, the units naming its changed helpers; a changed function
of a listed file runs the tests using it. A changed module `foo.py` runs the
units that import or name it (`foo.`, `import ... foo`); one named by most tests runs, instead, the units
naming the functions and methods the diff changes (a `cmd_<name>` function also by its subcommand in
quotes). Any other file runs the units naming its file (or folder) name. The whole check runs
(`full: <reason>`) on: a conftest, a test helper, fixture or data file beside the listed tests, the
checks runner, a manifest or `__init__.py`, a pytest or package config file, a module-level change
(a removed or changed top-level import included) of a case file, a listed file or a module mapped by
functions, any file nothing places, or a selection of most of the
suite. `delivery.checks_targeted_always` (default ALWAYS) always
run; `delivery.checks_targeted: false` (or `ttp checks --full`) runs every task's checks in full.

With the push queue on (project.push_queue_on), every batch runs the full suite on the merged tree before
anything is pushed and bisects a failure to the changes at fault, so a task's own checks run in full
never: the push train is the only full run. A change that would widen to the whole check (a conftest,
test helper or data file, the runner files, a manifest, `__init__.py` or config file, module-level
code) runs only the units it reaches (_reach: those importing or naming the changed module, and those
naming the functions it changes); a selection of most of the suite stays targeted, since the batch runs
every test anyway. What only the full suite would cover adds the tests it can place, and the scope line
names it as left to the batch. `ttp checks --full` from a task or review is refused there (full_refusal)
unless the user set `delivery.checks_task_full: true`. With the push queue off nothing of this applies.

Repo-wide audit tests (a test named `test_every_*` or `*_lists_every_*`) scan the source instead of calling
the changed code, so no static link places them. A change to a file outside tests/ adds (`audits`) the
audits that scan: a cheap one (it globs or reads files, parses none, starts no daemon or process) when the
files it names by suffix (`.py`, `.md`, ...) include the changed file's; a slow one (it parses every module
or runs code) when its text names the changed file, or reads every module of the runtime and a `.py` changed. Both the task's pick and a landing's smoke run
add them, beside the change's own tests."""
from __future__ import annotations

import ast
import base64
import os
import re
import shlex
import subprocess
import time
import zlib
from pathlib import Path

from . import testcover

KEY, ALWAYS_KEY = "checks_targeted", "checks_targeted_always"   # delivery.<key>
ALWAYS = ("tests/test_plugin_catalogue.py",)
AUDIT = re.compile(r"test_every_|_lists_every_")   # an audit test's name
SCANS = re.compile(r"rglob\(|\.glob\(|os\.walk|source_tree|read_text\(")   # its text reads files
SLOW = re.compile(r"ast\.(?:parse|walk)|getsource|subprocess|Daemon\(|\.tick\(|\bgit\(|_git\(|sleep|\bmake\(")   # it parses every module or runs code
TREE = re.compile(r"_ttp_sources|source_tree|glob\(.\*\.py")   # it reads every module of the runtime
SUFFIX = re.compile(r"\.(?:py|md|json|toml|sh|txt|ya?ml)\b")   # the file kinds it can scan
FILES_ENV = "TTP_PYTEST_SELECT_FILES"   # one unit per line: a source file, or <test file>::<test name>
TASK_KEY = "task_checks"   # delivery.task_checks: a task's own check list (task_set)
FILES_Z_ENV = FILES_ENV + "_Z"          # the same list, zlib-compressed and base64 (one too long for FILES_ENV)
MAX_SHARE = 0.5      # a selection of at least this share of the tests runs in full (not in a push-queue project)
MAX_ENV = 64_000     # the selection's size cap (one exported variable of the check's shell line; over it, compressed: _select)
FULL_NAMES = {"conftest.py", "__init__.py", "plugin.json", "marketplace.json", "pytest.ini", "pyproject.toml",
              "setup.cfg", "setup.py", "tox.ini", "requirements.txt"}
RUNNER = ("testpick.py", "push.py", "pushpass.py", "pytest_resume/")   # under runtime/ttp/
RUNNER_DEFS = re.compile(r"cmd_checks\Z|_checks")
GIT_TIMEOUT_S = 30
WHY_CHARS = 300   # a compared side's why line in checks-compare.json
ALSO_KEY, ALSO_MAX_KEY = "smoke_also", "smoke_also_max"   # delivery.<key>: false turns a landing's added tests off; the most it adds
MAP_SHARE = 3       # a coverage map places at most 1/MAP_SHARE of a landing's added tests ahead of the static ranking
ALSO_MAX = 150      # tests a landing adds to its smoke run, beside the change's own (about +50 s at 3 tests a second)
ALSO_ENV = "TTP_PYTEST_SELECT_ALSO"   # as FILES_ENV, tests the select plugin adds to a marker-selected run
ALSO_Z_ENV = ALSO_ENV + "_Z"


def full_refusal(cfg: dict | None) -> str:
    """Why a task's or review's `ttp checks --full` is refused, or "": with the push queue on the push train
    runs the only full suite, unless the user set delivery.checks_task_full."""
    from . import project
    d = (cfg or {}).get("delivery") or {}
    if not project.push_queue_on(cfg or {}) or d.get("checks_task_full") is True:
        return ""
    return ("--full is refused: with the push queue on, the push train runs the only full suite and a task's "
            "checks run the tests its change reaches (run `ttp checks` without --full; the user's "
            "delivery.checks_task_full: true allows it)")


def task_set(d: dict, configured, source: str, release: bool = False) -> tuple:
    """The check list a task's `ttp checks` runs and where it came from: delivery.task_checks when set (a
    project's quick per-task set, #7854), else `configured` (the push checks: the smoke set that gates a
    landing). Only for a single-repo project's own checks; a release run keeps the push checks. The
    push train (or `ttp push`) still runs the push checks on every batch, so nothing lands without them."""
    task = (d or {}).get(TASK_KEY)
    if release or source != "delivery.push_checks" or not task:
        return configured, source
    return task, f"delivery.{TASK_KEY}"


def enabled(cfg: dict | None) -> bool:
    return ((cfg or {}).get("delivery") or {}).get(KEY, True) is not False


def _git(top: Path, *args: str) -> str | None:
    from . import gitmemo
    try:
        r = gitmemo.run(["git", "-C", str(top), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _args(cmd: str) -> list[str]:
    """The words from `pytest` on of a plain one-run local pytest check line, else []."""
    from . import push
    if push.pytest_runs(cmd) != 1 or push.remote_host(cmd) or re.search(r"[;&|<>`$(){}*?\[\]]|PYTHONPATH|ADDOPTS", cmd):
        return []
    try:
        words = shlex.split(cmd)
    except ValueError:
        return []
    return words[next((i for i, w in enumerate(words) if w.rsplit("/", 1)[-1] == "pytest"), 0):]


def test_files(cmd: str, top: Path) -> list[str]:
    """The test files a plain one-run pytest check lists (repo-relative), or [] when it is not one."""
    args = _args(cmd)
    files = [w for w in args if w.endswith(".py") and "::" not in w and (top / w).is_file()]
    return files if files and not any(w.startswith("-k") or w.startswith("-m") for w in args) else []


def marker_files(cmd: str, top: Path) -> tuple[list[str], str]:
    """(test files, marker) of a plain one-run `pytest -m <marker> <files>` check (a smoke suite), else ([], "")."""
    args = _args(cmd)
    files = [w for w in args if w.endswith(".py") and "::" not in w and (top / w).is_file()]
    marks = [args[i + 1] for i, w in enumerate(args[:-1]) if w == "-m"]
    if len(marks) != 1 or not marks[0].isidentifier() or any(w.startswith("-k") for w in args):
        return [], ""
    return (files, marks[0]) if files else ([], "")


def _first(n) -> int:
    return min([n.lineno, *(d.lineno for d in getattr(n, "decorator_list", ()))])


def _top(text: str) -> list[tuple[str, int, int]]:
    """(name, first line, last line) of each top-level function and class, decorators included."""
    return [(n.name, _first(n), n.end_lineno or n.lineno) for n in ast.parse(text).body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]


def _defs(text: str) -> list[tuple[str, int, int]]:
    """_top's entries, each class followed by its methods (the innermost def holding a line comes last)."""
    out = []
    for n in ast.parse(text).body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.append((n.name, _first(n), n.end_lineno or n.lineno))
            out += [(m.name, _first(m), m.end_lineno or m.lineno) for m in getattr(n, "body", ())
                    if isinstance(n, ast.ClassDef) and isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return out


class _Units(dict):
    """`units`' result: a dict that also keeps each unit's words (tokens), so a unit naming a word is one
    set lookup, not a regex over every unit's text."""
    _words: dict | None = None

    def tokens(self) -> dict[str, set]:
        if self._words is None:
            self._words = {k: set(re.findall(r"[\w-]+", t)) for k, t in self.items()}
        return self._words


def _tests(text: str) -> dict[str, str]:
    """Each top-level test function of `text` with the same-file functions it uses (its fixtures and
    helpers, transitively)."""
    lines = text.splitlines()
    src = {name: "\n".join(lines[a - 1:b]) for name, a, b in _top(text)}
    uses = {n: set(re.findall(r"\w+", t)) & src.keys() for n, t in src.items()}
    out = {}
    for name in (n for n in src if n.startswith("test_")):
        seen, todo = {name}, [name]
        while todo:
            new = uses[todo.pop()] - seen
            seen |= new
            todo += new
        out[name] = "\n".join(src[n] for n in sorted(seen))
    return out


def _case_dir(f: str) -> str:
    """The folder of test file `f`'s case files (tests/test_X.py: tests/X/), "" for a file not named test_*."""
    stem = Path(f).stem
    return f"{Path(f).parent / stem[len('test_'):]}/" if stem.startswith("test_") else ""


def units(top: Path, files: list[str]) -> dict[str, str]:
    """Each unit's selection entry and the text that names what it tests: a listed file's top-level test
    function with the same-file functions it uses (its fixtures and helpers, transitively), each case file
    of a listed `tests/test_X.py` (tests/X/*_cases.py), and a listed file without top-level tests whole."""
    out = _Units()
    for f in files:
        text = (top / f).read_text(encoding="utf-8", errors="replace")
        cases = sorted((top / _case_dir(f)).glob("*_cases.py")) if _case_dir(f) else []
        for c in cases:
            out[str(c.relative_to(top))] = c.read_text(encoding="utf-8", errors="replace")
        if not (tests := _tests(text)):
            out[f] = text
            continue
        out.update({f"{f}::{name}": t for name, t in tests.items()})
    return out


def changed_defs(top: Path, base: str, head: str, path: str) -> set[str] | None:
    """The top-level functions and classes of `path` the diff changes; None when it also changes code
    outside them (module level) or cannot tell."""
    diff, text = _git(top, "diff", "-U0", "--no-renames", f"{base}...{head}", "--", path), _git(top, "show", f"{head}:{path}")
    if diff is None or text is None:
        return None
    try:
        defs = _defs(text)
    except (SyntaxError, ValueError):
        return None
    names: set[str] = set()
    for hunk in re.split(r"^(?=@@ )", diff, flags=re.M)[1:]:
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", hunk)
        if not m:
            return None
        start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
        body = [ln for ln in hunk.splitlines()[1:] if ln[:1] in "+-"]
        plus = [(start + i, ln[1:]) for i, ln in enumerate(x for x in body if x[0] == "+")]
        gone = [_bound(ln[1:]) for ln in body if ln[0] == "-" and _import(ln[1:])]
        if gone and (None in set().union(*gone) or not set().union(*gone) <= set().union(*(_bound(ln[1:]) for ln in body
                                                               if ln[0] == "+" and _import(ln[1:])))):
            return None   # a top-level import removed or changed: another function may still use it
        real = [ln[1:] for ln in body if _counts(ln[1:])]
        if not real:
            continue   # blank lines, comments and imports only
        if any(ln[0] == "-" and re.match(r"(?:async\s+)?(?:def|class)\s", ln[1:]) for ln in body):
            return None   # a top-level function or class removed or renamed
        lines = [n for n, t in plus if _counts(t)] or ([start] if not count else list(range(start, start + count)))
        for n in lines:
            hit = [d for d in defs if d[1] <= n <= d[2]]
            if not hit:
                return None
            names.add(hit[-1][0])
    return names


def _import(line: str) -> bool:
    return bool(re.match(r"(?:from\s+\S+\s+)?import\s", line))


def _bound(line: str) -> set:
    """What a one-line top-level import binds ({(level, module, name, as)}); {None} when it cannot tell."""
    try:
        nodes = ast.parse(line.strip()).body
    except (SyntaxError, ValueError):
        return {None}
    return {(getattr(n, "level", 0), getattr(n, "module", None), a.name, a.asname)
            for n in nodes if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names} or {None}


def _counts(line: str) -> bool:
    """Whether an added line can change behaviour: not blank, a comment or a top-level import (a removed
    import is module level: changed_defs checks it first)."""
    t = line.strip()
    return bool(t) and not t.startswith("#") and not _import(line)


def _weight(us: dict[str, str], keys) -> int:
    """How many tests `keys` hold (a test function unit is one)."""
    return sum(1 if "::" in k else max(1, len(re.findall(r"^(?:async )?def test_", us[k], re.M))) for k in keys)


def _naming(us: dict[str, str], word: str, module: bool) -> set[str]:
    if not module and isinstance(us, _Units) and re.fullmatch(r"[\w-]+", word):
        return {k for k, w in us.tokens().items() if word in w}
    w = re.escape(word)
    rx = re.compile(rf"(?<![\w.]){w}\.\w|^\s*(?:from|import)\b[^\n]*\b{w}\b|ttp\.{w}\b" if module
                    else rf"(?<![\w-]){w}(?![\w-])", re.M)
    return {k for k, t in us.items() if word in t and rx.search(t)}


def _place(top: Path, base: str, head: str, path: str, us: dict[str, str], listed: list[str],
           cases: set[str], soft: list[str] | None = None) -> tuple[set[str], str]:
    """The units `path` maps to, or (set(), why it runs the whole check). With `soft` (a push-queue project)
    a reason only the full suite covers is appended there and the units placed so far are returned."""
    p, name = Path(path), Path(path).name

    def left(got: set[str], why: str) -> tuple[set[str], str]:
        if soft is None:
            return set(), why
        soft.append(why)
        return got, ""

    if path in us:   # a case file: itself, and the units naming a changed helper (case files share one namespace)
        defs = changed_defs(top, base, head, path)
        if defs is None:
            return set(), f"module-level code of {path} changed"
        got = {path}
        for d in (d for d in defs if not d.startswith("test_")):
            got |= _naming(us, d, False)
        return got, ""
    if path in listed:   # its changed tests and helpers: the tests using them, and case files naming a helper
        defs = changed_defs(top, base, head, path)
        if defs is None:
            return set(), f"module-level code of {path} changed"
        got = {k for k in us if k.startswith(f"{path}::")
               and any(re.search(rf"^(?:async )?(?:def|class) {re.escape(d)}\b", us[k], re.M) for d in defs)}
        for d in defs - {k.partition("::")[2] for k in got}:
            got |= _naming({k: us[k] for k in cases}, d, False)
        return (got, "") if got else left(set(), f"no test uses what {path} changes")
    if path in cases:
        return set(), ""   # a case file the head deletes: none of its tests remain
    if name in FULL_NAMES:
        return set(), f"{path} changed"
    if any(path.endswith("runtime/ttp/" + r) or ("runtime/ttp/" + r) in path for r in RUNNER):
        return set(), f"the checks runner changed ({path})"
    test_dirs = {str(Path(f).parent) for f in listed}
    if any(path.startswith(d + "/") for d in test_dirs):
        if re.match(r"test_.*\.py\Z|.*_test\.py\Z", name) and str(p.parent) in test_dirs:
            return set(), ""   # another check's test file
        return set(), f"shared test file {path} changed"
    if p.suffix != ".py":   # its file name, else its folder's (a test that globs the folder)
        got = _naming(us, name, False) or (_naming(us, p.parent.name, False) if p.parent.name else set())
        return (got, "") if got else left(set(), f"no test names {path} or its folder")
    got = _naming(us, p.stem, True)
    if not got:
        return left(set(), f"no test imports or names {path}")
    if _weight(us, got) < MAX_SHARE * _weight(us, us):
        return got, ""
    defs = changed_defs(top, base, head, path)
    if defs is None:
        return left(set(), f"module-level code of {path} changed")
    runner = any(RUNNER_DEFS.match(d) for d in defs)
    if runner and soft is None:
        return set(), f"the checks runner changed ({path})"
    got = set()
    for d in defs:
        got |= _naming(us, d, False)
        if d.startswith("cmd_"):
            sub = re.escape(d[4:].replace("_", "-"))
            got |= {k for k, t in us.items() if re.search(rf"[\"']{sub}[\"']", t)}
    if runner:
        return left(got, f"the checks runner changed ({path})")
    return (got, "") if got else left(set(), f"no test names what {path} changes")


def _touched(top: Path, base: str, head: str, path: str) -> set[str]:
    """The top-level functions and classes of `path` whose lines the diff adds or changes, module-level
    changes left out (changed_defs gives up on those)."""
    diff, text = _git(top, "diff", "-U0", "--no-renames", f"{base}...{head}", "--", path), _git(top, "show", f"{head}:{path}")
    try:
        defs = _defs(text) if diff and text else []
    except (SyntaxError, ValueError):
        return set()
    names: set[str] = set()
    for m in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff or "", re.M):
        start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
        for n in range(start, start + max(count, 1)):
            names |= {d[0] for d in defs if d[1] <= n <= d[2]}
    return names


def _reach(top: Path, base: str, head: str, path: str, us: dict[str, str], listed: list[str]) -> set[str]:
    """In a push-queue project, the units a change that would widen to the whole check reaches: a case
    file itself, a listed file's own units, the units that import or name the changed module (never for
    a conftest or `__init__.py`, which every test loads), and those naming a function or fixture it
    changes. The push train runs the rest."""
    p = Path(path)
    got = {path} if path in us else {k for k in us if k.startswith(f"{path}::")} if path in listed else set()
    if p.suffix != ".py":
        return got | _naming(us, p.name, False)
    if p.name not in ("conftest.py", "__init__.py"):
        got |= _naming(us, p.stem, True)
    for d in _touched(top, base, head, path):
        got |= _naming(us, d, False)
    return got


def audits(us: dict[str, str], paths: list[str]) -> list[str]:
    """The repo-wide audit tests a diff's source changes can break (the module docstring): a cheap
    scanning audit whose text names a file suffix a changed file outside tests/ and .changeset/ has,
    a slow one whose text names the changed file or reads every module while a `.py` changed."""
    src = [Path(p) for p in paths if not p.startswith(("tests/", ".changeset/"))]
    if not src:
        return []
    kinds = {p.suffix for p in src}
    out = []
    for key, text in us.items():
        if "::" in key:
            found = {key: text}
        elif key.endswith("_cases.py"):
            found = {f"{key}::{n}": t for n, t in _tests(text).items()}
        else:
            found = {}
        for entry, body in found.items():
            if not AUDIT.search(entry.rpartition("::")[2]) or not SCANS.search(body):
                continue
            if SLOW.search(body):
                hit = any(p.name in body or f'"{p.stem}"' in body for p in src) or (".py" in kinds and TREE.search(body))
            else:
                hit = kinds & set(SUFFIX.findall(body))
            if hit:
                out.append(entry)
    return out


def pick(top: Path, base: str, head: str, files: list[str], always=ALWAYS,
         soft: list[str] | None = None, sizes: dict | None = None, audit: bool = True) -> tuple[list[str], str]:
    """(selection entries, "") for a narrowed check, else ([], why it runs in full). With `soft` (a
    push-queue project) what only the full suite covers is left to the push batch and listed there. A
    narrowed check's size goes in `sizes`: {"tests": the selected tests, "of": the check's tests} (_weight).
    `audit` False leaves out the audit tests (`audits`), for a caller that adds them itself (`also`)."""
    if not base:
        return [], "no push target to diff against"
    diff = _git(top, "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}")
    if diff is None:
        return [], "the diff from the push target could not be read"
    paths = [x for x in diff.split("\0") if x]
    if not paths:
        return [], "no changed files"
    us = units(top, files)
    cases = {k for k in us if k.endswith("_cases.py")}
    chosen: set[str] = set()
    for path in paths:
        got, why = _place(top, base, head, path, us, files, cases, soft)
        if why and soft is not None:   # the push train runs the whole check: only what the change reaches
            soft.append(why)
            got, why = _reach(top, base, head, path, us, files), ""
        if why:
            return [], why
        chosen |= got
    if not chosen and soft is None:
        return [], "nothing in the diff maps to a test"
    chosen |= {k for k in us for a in always if k == a or k.startswith(f"{a}::")}
    if audit:
        chosen |= {e for e in audits(us, paths) if e.partition("::")[0] not in chosen}
    if not chosen:
        return [], "nothing in the diff maps to a test"
    n, total = _weight(us, chosen), max(1, _weight(us, us))
    if soft is None and (share := n / total) >= MAX_SHARE:   # a push batch runs the whole suite anyway
        return [], f"the diff reaches {share:.0%} of the tests"
    out = sorted(chosen)
    if len(text := "\n".join(out)) > MAX_ENV and len(pack(text)) > MAX_ENV:
        return [], "the selection is too long"
    if sizes is not None:
        sizes.update(tests=n, of=total)
    return out, ""


def pack(text: str) -> str:
    """`text` as FILES_Z_ENV carries it (the select plugin unpacks it)."""
    return base64.b64encode(zlib.compress(text.encode(), 9)).decode()


def unpack(value: str) -> str:
    return zlib.decompress(base64.b64decode(value)).decode()


def summary(entries: list[str]) -> str:
    cases = sum(e.endswith("_cases.py") for e in entries)
    tests = [e.partition("::")[0] for e in entries if "::" in e]
    rest = len(entries) - cases - len(tests)
    return (f"targeted: {cases} case files, {len(tests)} tests in {len(set(tests))} test files"
            + (f", {rest} whole files" if rest else ""))


def _select(entries: list[str]) -> dict[str, str]:
    """The variable carrying `entries`: plain while it fits MAX_ENV, else compressed (#7854: a long
    selection ran the whole suite alone)."""
    text = "\n".join(entries)
    return {FILES_ENV: text} if len(text) <= MAX_ENV else {FILES_Z_ENV: pack(text)}


def _with_env(c, top: Path, env: dict[str, str]):
    """A copy of check `c` that loads the select plugin and exports `env` (its settings)."""
    from . import push, pushpass
    c2 = push.Check(str(c))
    if isinstance(c, push.Check):
        c2.__dict__.update(c.__dict__)
    c2.env = tuple(sorted({**dict(getattr(c, "env", ()) or ()),   # the check's own stays
                           "PYTHONPATH": f"{pushpass.PLUGIN_DIR}${{PYTHONPATH:+:$PYTHONPATH}}",
                           "PYTEST_ADDOPTS": pushpass.select_opts(str(pushpass.PLUGIN_DIR),
                                                                    "${PYTEST_ADDOPTS}", str(top)),
                           **env}.items()))
    return c2


# closeness of a test to a change (lower is nearer): a named function costs its name count plus HOP_COST per caller hop;
# the other signals are fixed ranks, a file the test names outranks a quoted module stem, a folder scan and a stem in its name
HOP_COST = 20
NAMED_FILE = 10   # divided by the number of changed files a unit names
SOURCE_STEM = 6   # a unit that parses a source file and quotes a changed module's stem: any edit of the module can break it
QUOTED_STEM = 14
FOLDER_SCAN = 12
NAME_STEM = 30
FAR = 99_999   # no signal
MIN_NAME = 4   # a changed name or module stem shorter than this names too many tests to rank by
HOT_HOPS = 2   # how far up its callers (in the same module) a changed function's name reaches


def _hot(top: Path, base: str, head: str, paths: list[str], us: dict[str, str]) -> dict[str, int]:
    """The names a smoke run looks for in the tests: each non-test function or class the diff changes
    (depth 0) and the functions of its module that call it, up to HOT_HOPS up (depth 1, 2). A name's
    depth is the least over the changed files."""
    hot: dict[str, int] = {}
    for p in paths:
        if not p.endswith(".py") or p in us or any(k.startswith(f"{p}::") for k in us):
            continue
        near = {d: 0 for d in _touched(top, base, head, p) if not d.startswith("test_")}
        text = _git(top, "show", f"{head}:{p}") or ""
        try:
            lines, tops = text.splitlines(), _top(text) if near else []
        except (SyntaxError, ValueError):
            tops = []
        uses = {n: set(re.findall(r"\w+", "\n".join(lines[a - 1:b]))) - {n} for n, a, b in tops}
        for hop in range(1, HOT_HOPS + 1):
            near |= {n: hop for n, u in uses.items() if n not in near and any(near.get(w) == hop - 1 for w in u)}
        for w, d in near.items():
            if len(w) >= MIN_NAME and w != "main" and d < hot.get(w, HOT_HOPS + 1):
                hot[w] = d
    return hot


PARSES = re.compile(r"\bast\.parse\b|\bgetsource\b")
SCAN = re.compile(r"\b(?:r?glob|iterdir|listdir|walk)\b[^\n]*\.py\b|\bls-files\b")


def _closeness(key: str, text: str, hot: dict[str, int], stems: set[str], folders: set[str],
               df: dict[str, int], files: set[str]) -> int:
    """How near a unit is to the change (lower is nearer), from these signals: a function the change makes
    or one of its callers named in the unit (the fewer units name it, the stronger; a caller weighs 20 more
    per step), a unit naming a changed file that is not code (a test of a prompt's wording), a unit naming
    a changed module as a string or in its own name (a unit that also parses source weighs most), and a unit scanning the folder of a changed file (a
    test over every module of the runtime, a new module there). FAR when none."""
    words = set(re.findall(r"[\w-]+", text))
    near = [df[w] + HOP_COST * hot[w] for w in hot.keys() & words]
    name = key.rpartition("::")[2] if "::" in key else Path(key).stem
    if named := sum(f in text for f in files):
        near.append(NAMED_FILE // named)
    if any(f'"{m}"' in text for m in stems):
        near.append(SOURCE_STEM if PARSES.search(text) else QUOTED_STEM)
    if any(m in name for m in stems):
        near.append(NAME_STEM)
    if folders and SCAN.search(text) and folders & {w.lower() for w in words}:
        near.append(FOLDER_SCAN)
    return min(near, default=FAR)


def also(top: Path, base: str, head: str, files: list[str], cap: int = ALSO_MAX,
         cover: dict | None = None) -> tuple[list[str], str]:
    """The tests a smoke run adds for the diff base...head: (entries, note). First the change's own: each
    test function it adds or changes in a test or case file (the whole file would run hundreds). Then the
    units its other files reach (pick, in its push-queue form: a manifest, `__init__.py` or conftest widens
    nothing, where the whole check would run), the nearest first (the tests naming a function the change
    makes, then those naming its callers, then the rest), the lightest first within one, up to `cap` tests
    in all. A case file reached through a changed function adds only the tests of it that name one. With
    `cover` (testcover.load) the tests that call a function the change makes join them, ranked by how few
    tests call it: the tests no static link places. The rest runs after landing."""
    diff = _git(top, "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}")
    paths = [x for x in (diff or "").split("\0") if x]
    if not paths:
        return [], "no changed files"
    us = units(top, files)
    own: set[str] = set()
    whole: set[str] = set()   # changed test files whose helpers changed too: their tests come from pick
    for p in paths:
        if p in us or any(k.startswith(f"{p}::") for k in us):
            touched = _touched(top, base, head, p)
            own |= {f"{p}::{d}" for d in touched if d.startswith("test_")}
            if not touched or any(not d.startswith("test_") for d in touched):
                whole.add(p)
    hot = _hot(top, base, head, paths, us)
    code = [Path(p) for p in paths if p.endswith(".py") and p not in us and not any(k.startswith(f"{p}::") for k in us)]
    stems = {p.stem for p in code if len(p.stem) >= MIN_NAME and p.stem not in ("conftest", "__init__")}
    added = set((_git(top, "diff", "--name-only", "--diff-filter=A", "--no-renames", "-z", f"{base}...{head}") or "").split("\0"))
    folders = {p.parent.name.lower() for p in code if str(p) in added and p.parent.name not in ("", "tests")}
    words = us.tokens()
    df = {w: sum(w in t for t in words.values()) for w in hot}
    named = {Path(p).name for p in paths if not p.endswith(".py") and not p.startswith(".changeset/")
             and Path(p).name not in FULL_NAMES}
    near = lambda key, text: _closeness(key, text, hot, stems, folders, df, named)
    picked, _ = pick(top, base, head, files, (), [], audit=False)
    rank: dict[str, tuple[int, int]] = {}   # entry: (closeness, tests)
    for e in picked:
        f = e.partition("::")[0]
        if e in own or (f in paths and "::" not in e and f not in whole):
            continue
        if "::" in e:   # a changed test file's other tests come only when they name a changed function
            c = near(e, us[e])
            if f not in paths or f in whole or c < FAR:
                rank[e] = (c, 1)
        elif e.endswith("_cases.py") and (tests := {n: near(n, x) for n, x in _tests(us[e]).items()}) \
                and any(c < FAR for c in tests.values()):
            rank |= {f"{e}::{n}": (c, 1) for n, c in tests.items() if c < FAR}
        else:
            rank[e] = (near(e, us[e]), _weight(us, [e]))
    changed = {str(p): {d for d in _touched(top, base, head, str(p)) if not d.startswith("test_")} for p in code}
    mapped = {}
    for e, c in testcover.covering(cover or {}, changed).items():
        f, _, name = e.partition("::")
        if e not in own and (e in rank or e in us or (f in us and f.endswith("_cases.py") and name in _tests(us[f]))):
            mapped[e] = c
            rank[e] = (min(c, rank[e][0]) if e in rank else c, 1)
    aud = [e for e in audits(us, paths) if e not in own]   # always added: the cap counts them, never drops one
    for e in aud:
        rank.pop(e, None)
        mapped.pop(e, None)
    order = sorted(rank.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[0]))
    reserved, first = cap // MAP_SHARE, []   # the map's own band: its fewest-calling tests go first, whatever their static rank
    for e in sorted(mapped, key=lambda e: (mapped[e], e)):
        if rank[e][1] <= reserved:
            first.append(e)
            reserved -= rank[e][1]
    out, n, left = sorted(own) + aud, len(own) + len(aud), []
    for e, (_, w) in [(e, rank[e]) for e in first] + [kv for kv in order if kv[0] not in first]:
        w -= sum(a.partition("::")[0] == e for a in aud)   # a whole case file's weight holds its audits, counted above
        if n + w > cap:
            left.append(e)
            continue
        out.append(e)
        n += w
    out = [e for e in out if e not in aud or e.partition("::")[0] not in out]   # a case file listed whole runs its audits
    more = sum(rank[e][1] for e in left)
    note = f"{n} tests added" + (f", {more} more in {len(left)} units left to the run after landing" if left else "")
    return out, note


def smoke_checks(top: Path, todo: list, cfg: dict | None) -> list[tuple[int, list[str], str]]:
    """(index in `todo`, test files, marker) of each plain `pytest -m <marker> <files>` smoke check a landing
    may add tests to; none when delivery.smoke_also is false."""
    if ((cfg or {}).get("delivery") or {}).get(ALSO_KEY, True) is False:
        return []
    out = []
    for i, c in enumerate(todo):
        files, mark = marker_files(str(c), top) if not getattr(c, "env", ()) and not getattr(c, "host", "") else ([], "")
        if files:
            out.append((i, files, mark))
    return out


def also_cap(cfg: dict | None) -> int:
    v = ((cfg or {}).get("delivery") or {}).get(ALSO_MAX_KEY)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else ALSO_MAX


def widen(c, mark: str, entries: list[str], top: Path):
    """A copy of smoke check `c` (a `pytest -m <mark>` run) that also runs `entries` (the select plugin
    marks them `mark`)."""
    return _with_env(c, top, _also(mark, entries))


def _also(mark: str, entries: list[str]) -> dict[str, str]:
    """The variables that make the select plugin mark `entries` with `mark`."""
    text = "\n".join(entries)
    return {"TTP_PYTEST_SELECT_ALSO_MARK": mark,
            **({ALSO_ENV: text} if len(text) <= MAX_ENV else {ALSO_Z_ENV: pack(text)})}


SELECT_ENV = ("PYTHONPATH", "PYTEST_ADDOPTS")   # what the selection sets: a check's own would be lost


def _narrowable(c, named: bool = False) -> bool:
    """Whether check `c` is local with no env of its own, the only kind a selection can narrow. `named` (for
    `ttp checks --tests`): a check that keeps itself here (`"host": "local"`) and one whose own env leaves
    SELECT_ENV alone count too, their env kept."""
    if named:
        from . import push
        return not push.remote_host(c) and not set(SELECT_ENV) & dict(getattr(c, "env", ()) or ()).keys()
    return not (getattr(c, "env", ()) or getattr(c, "host", ""))


def _why_whole(c, top: Path) -> str:
    """Why `ttp checks --tests` leaves check `c` whole, with what to change, or "" for one that runs no pytest or
    that it narrows (a check that lists the files, or marks them, the named tests are not in)."""
    from . import push
    cmd = str(c)
    if not (push.pytest_runs(cmd) or push.one_pytest_run(c)) \
            or _narrowable(c, named=True) and (test_files(cmd, top) or marker_files(cmd, top)[0]):
        return ""
    if host := push.remote_host(c):
        return f"`{cmd}` runs on {host}, where the selection is not installed (set \"host\": \"local\" to run it here)"
    if clash := sorted(set(SELECT_ENV) & dict(getattr(c, "env", ()) or ()).keys()):
        return f"`{cmd}` sets {', '.join(clash)} itself (the selection needs them: pass its own through the command)"
    if not _args(cmd):
        return f"`{cmd}` is not one plain pytest run (no shell syntax, PYTHONPATH or ADDOPTS in the command)"
    if any(w.startswith("-k") for w in _args(cmd)):
        return f"`{cmd}` selects with -k, which may deselect a named test (list the test files without it)"
    return f"`{cmd}` lists no test file or marker the selection can use (name its test files, `-m <marker>` at most)"


def _spelling(us: dict[str, str], e: str) -> str:
    """`e` as a unit of `us` holds it: <test file>::<test> for a test that lives in one of the file's case files
    (tests/<X>/<area>_cases.py) is that case file's; as it is when it matches a unit already or none can say."""
    f, _, name = e.partition("::")
    if not name or any(_unit_meets_entry(k, e) for k in us):
        return e
    d = _case_dir(f)
    own = [k for k, t in us.items() if d and k.startswith(d) and k.endswith("_cases.py") and "/" not in k[len(d):]
           and name in _tests(t)]
    return f"{own[0]}::{name}" if len(own) == 1 else e


def _unit_meets_entry(k: str, e: str) -> bool:
    """Whether unit `k` and entry `e` are one, or one holds the other."""
    return k == e or k.startswith(e + "::") or e.startswith(k + "::")


def _targeted(c, top: Path, entries: list[str], sizes: dict, mark: str = ""):
    """A copy of pytest check `c` that runs only `entries` (all of them, though not marked `mark`, the marker
    a smoke check selects by)."""
    c2 = _with_env(c, top, {**_select(entries), **(_also(mark, entries) if mark else {})})
    c2.targeted = True   # a part of the suite: never a verified-through marker
    c2.scope = sizes     # its size, and the full check it narrows, price its lane (checklane.cost)
    c2.full = c
    return c2


def _cases_in(top: Path, head: str, f: str) -> list[str]:
    """The case files (tests/X/*_cases.py) `head` holds for test file `f` (tests/test_X.py)."""
    if not (d := _case_dir(f)):
        return []
    return [x for x in (_git(top, "ls-tree", "-r", "--name-only", head, "--", d) or "").splitlines()
            if x.endswith("_cases.py") and "/" not in x[len(d):]]


def _not_committed(top: Path, head: str, entries: list[str]) -> str:
    """The entries whose test file `head` does not hold as a file (the checks run on a clean checkout of it), else ""."""
    gone = [e for e in entries if (_git(top, "cat-file", "-t", f"{head}:{e.partition('::')[0]}") or "").strip() != "blob"]
    return f"no such test file in {head[:12]} (commit it first): {', '.join(gone)}" if gone else ""


TESTS_CMD = "tests_cmd"   # checks.tests_cmd: the pytest command `ttp checks --tests` runs named tests with (named_run)
TESTS_FIX = f"set checks.{TESTS_CMD} to the pytest command the named tests run with"
TESTS_HINT = f" Or {TESTS_FIX}."


def _pytest_host(own: list) -> str:
    """The host (`local` too) the project's pytest checks pin themselves to, when they all name the same one, else ""."""
    from . import push
    hosts = {getattr(c, "host", "") for c in own if push.pytest_runs(str(c)) or push.one_pytest_run(c)}
    return hosts.pop() if len(hosts) == 1 else ""


def named_run(entries: list[str], cfg: dict | None, host: str = ""):
    """The check `ttp checks --tests` runs `entries` with when no plain pytest check of the project can: the
    ids as arguments of checks.tests_cmd (a project whose wrapper or script checks give pytest an env of
    their own, PYTHONPATH and such, sets it), else of `python3 -m pytest`. Like every check it runs in the
    project's checks env (the pinned env's and the project venv's bin first on PATH), so its python3 is the
    one a wrapper check's python3 resolves to. `host`: where the project's own pytest check runs, else the
    default host of its checks."""
    from . import push
    cmd = ((cfg or {}).get("checks") or {}).get(TESTS_CMD) or ""
    cmd = (shlex.join(map(str, cmd)) if isinstance(cmd, list) else str(cmd)).strip()
    c = push.Check(" ".join([cmd or "python3 -m pytest", *map(shlex.quote, entries)]))
    c.targeted = c.named = True   # a part of the suite: never a verified-through marker
    c.default_cmd = not cmd   # ttp's default command, not one the project chose: an import failure of it is its env's, never a host's
    c.scope = {"tests": len(entries), "of": len(entries)}   # priced as the targeted run it is (checklane.cost)
    c.host = host
    return c


def narrow_to_entries(top: Path, head: str, own: list, entries: list[str], cfg: dict | None = None) -> tuple[list, str]:
    """(each plain local pytest check of `own` (a smoke check selecting by one marker too) narrowed to those of
    the named `entries` (a test file, or <file>::<test name>) it holds, "") for `ttp checks --tests`; ([], why)
    when `head` lacks an entry's file, no check holds an entry or no check can be narrowed. The entries no check holds
    run through named_run instead when the project sets checks.tests_cmd, or has no plain pytest check at all."""
    if why := _not_committed(top, head, entries):
        return [], why
    got, held, listed = [], set(), set()
    for c in own:
        if not _narrowable(c, named=True):
            continue
        files, mark = (test_files(str(c), top), "")
        files, mark = (files, mark) if files else marker_files(str(c), top)
        listed.update(files)
        if files:
            us = units(top, files)
            spelt = {e: _spelling(us, e) for e in entries}
            mine = {e: s for e, s in spelt.items() if any(_unit_meets_entry(k, s) for k in us)}
            if mine:
                hit = [k for k in us if any(_unit_meets_entry(k, s) for s in mine.values())]
                held.update(mine)
                got.append(_targeted(c, top, list(mine.values()),
                                     {"tests": max(1, _weight(us, hit)), "of": max(1, _weight(us, us))}, mark))
    rest = [e for e in entries if e not in held]
    if rest and (((cfg or {}).get("checks") or {}).get(TESTS_CMD) or not got and not any(_args(str(c)) for c in own)):
        return got + [named_run(rest, cfg, _pytest_host(own))], ""
    spell = ("; name a test as <test file>::<test> where that file defines it, or <case file>::<test> "
             "(tests/<X>/<area>_cases.py) for one in a case file")
    if not got:
        left = [f"no test {e.partition('::')[2]} in {e.partition('::')[0]}" for e in entries
                if "::" in e and e.partition("::")[0] in listed] \
            + [x for c in own if (x := _why_whole(c, top))]
        return [], ("no plain local pytest check of the project holds the named tests"
                    + (": " + "; ".join(left) if left else "")
                    + ". By hand: run the check's own command with the test id (and its own env or host) once at the "
                      "base and once at the head" + (spell if any("::" in e for e in entries) else "") + "." + TESTS_HINT)
    if not rest:
        return got, ""
    return [], (f"no check of the project runs: {', '.join(sorted(rest))}" + (spell if any("::" in e for e in rest) else "")
                + "." + TESTS_HINT)


def narrow(top: Path, base: str, head: str, todo: list, own: list, cfg: dict | None,
           full: bool = False) -> tuple[list, list[str]]:
    """`todo` with each eligible project pytest check narrowed to its selection, and the scope lines
    ('<check>: targeted: ...' or '<check>: full: <reason>') to print and record. In a push-queue project
    a targeted line also names what it leaves to the push batch's full run ('; the push batch runs the
    rest: <reasons>')."""
    from . import project, push
    out, lines = [], []
    own_s = {str(c) for c in own}
    always = tuple(((cfg or {}).get("delivery") or {}).get(ALWAYS_KEY, ALWAYS) or ())
    queued = project.push_queue_on(cfg or {})
    for c in todo:
        files = test_files(str(c), top) if str(c) in own_s and _narrowable(c) else []
        if not files:
            out.append(c)
            continue
        why = "--full" if full else "" if enabled(cfg) else f"delivery.{KEY} is false"
        soft: list[str] | None = [] if queued else None
        sizes: dict = {}
        entries, why = ([], why) if why else pick(top, base, head, files, always, soft, sizes)
        if not entries:
            out.append(c)
            lines.append(f"{c}: full: {why}")
            continue
        out.append(_targeted(c, top, entries, sizes))
        lines.append(f"{c}: {summary(entries)}"
                     + (f"; the push batch runs the rest: {'; '.join(dict.fromkeys(soft))}" if soft else ""))
    return out, lines


def _side_verdict(rc: int, sub: Path, since: float) -> str:
    """pass or fail only when the side's own narrow record, written once its tests ran, agrees with its exit code;
    a refusal, a busy slot or an env, infra or kill fault leaves no verdict."""
    import json
    from . import prguard
    try:
        rec = json.loads((sub / prguard.NARROW_FILE).read_text())
    except (OSError, ValueError):
        rec = {}
    ran = (isinstance(rec, dict) and float(rec.get("ts") or 0) >= since and rec.get("passed") is (rc == 0)
           and not {"env_fault", "infra_fault", "killed", "held_by_pause"} & rec.keys())
    return {0: "pass", 1: "fail"}[rc] if ran and rc in (0, 1) else f"no verdict (exit {rc})"


SIDE_WAIT_S = 3600.0   # base_vs_head: how long one side's detached run may take when the project sets no finite checks limits
SIDE_POLL_S = 5.0
COMPARE_FILE = "checks-compare.json"
OWNER_FILE = "owner.pid"   # the pid of the invocation that owns a compare folder


def side_wait_s(p) -> float:
    """How long `base_vs_head` waits for one side's detached run: the project's checks.max_wait_s plus checks.wall_cap_s."""
    from . import checklane
    lim = checklane.limits(p)
    s = sum(float(lim[k]["s"]) for k in ("max_wait_s", "wall_cap_s"))
    return s if 0 < s < float("inf") else SIDE_WAIT_S


def _sub_checks(entry: str, tree: str, sub: Path, env: dict) -> int:
    """Exit code of `ttp checks --tests ENTRY` on `tree`, its output in `sub`."""
    import sys
    with open(sub / "checks.out", "wb") as out:
        return subprocess.run([sys.executable, "-m", "ttp", "checks", "--tests", entry, "--worktree", tree],
                              env=env, stdout=out, stderr=subprocess.STDOUT).returncode


def _side_ended(sub: Path) -> bool:
    """Whether the detached run in `sub` has ended (its report prints nothing here)."""
    import contextlib
    import io
    from . import cli
    with contextlib.redirect_stdout(io.StringIO()):
        return cli._checks_report(sub) == 0


def _await_side(sub: Path, wait_s: float) -> int | str | None:
    """The exit code (or "killed") of a side's detached run once it ends, None when it still runs after `wait_s`."""
    from . import cli
    end = time.monotonic() + wait_s
    while True:
        if _side_ended(sub):
            word = (sub / cli.CHECKS_RC).read_text().split()[:1] or ["killed"]
            return int(word[0]) if word[0].isdigit() else word[0]
        if time.monotonic() >= end:
            return None
        time.sleep(SIDE_POLL_S)


def _run_side(entry: str, tree: str, sub: Path, env: dict, wait_s: float) -> tuple[str, int | str | None]:
    """One side's (verdict (_side_verdict), exit code), or ("running", None) when its detached run is still going after `wait_s`. A side that
    exits 75 after starting detached (every host-wide checks slot busy) is waited for; any other 75 (a box a realtime
    stream holds) is no verdict."""
    from . import cli, detach
    since = time.time()
    (sub / cli.CHECKS_PID).unlink(missing_ok=True)
    rc: int | str | None = _sub_checks(entry, tree, sub, env)
    if rc == cli.UPGRADE_BUSY and ((sub / cli.CHECKS_PID).exists() or detach.pending(sub / cli.CHECKS_RC)):   # started, or queued for the daemon
        if (rc := _await_side(sub, wait_s)) is None:
            return "running", None
    return _side_verdict(rc, sub, since), rc


def _side_why(rc: int | str | None, sub: Path) -> str:
    """Why a compared side that exited `rc` did not give the verdict a proof needs, from its checks.out: when its tests ran or were
    refused (exit 1 or 2) its last --tests line (a refusal, or the hint to set
    checks.tests_cmd), else (a busy slot, an infra fault) its last ttp line."""
    from . import cli
    out = sub / "checks.out"
    said = [x for x in (out.read_text(errors="replace") if out.exists() else "").splitlines() if x.startswith("ttp")]
    ran = rc in (1, cli.REFUSED_RC)
    return (([x for x in said if "--tests:" in x] if ran else []) or said or [""])[-1][:WHY_CHARS]


def checks_children(run_dir: Path, over: bool = False) -> list[Path]:
    """The side folders under `run_dir`'s compare/ tree that hold a checks record (checks.pid): one
    `ttp checks --tests` run per side of a base-vs-head comparison (base_vs_head); the base tree holds
    none. With `over`, an invocation's sides come only once the invocation is over (its comparison is
    recorded or its owner process is gone, the rule sweep_bases uses), so a live invocation's sides,
    whose results it still reads, are left."""
    from . import cli, liveness
    compare = Path(run_dir) / "compare"
    out: list[Path] = []
    try:
        for mine in compare.iterdir():
            if not mine.is_dir():
                continue
            if over:
                owner = mine / OWNER_FILE
                if not (mine / COMPARE_FILE).exists() and liveness.not_dead(
                        owner.read_text() if owner.exists() else 0):
                    continue
            out += [d for d in mine.iterdir() if d.is_dir() and d.name != "base"
                    and (d / cli.CHECKS_PID).is_file()]
    except OSError:   # a folder that vanishes or cannot be read mid-walk is skipped on its own
        pass
    return out


def sweep_bases(compare: Path) -> None:
    """Remove the base tree of each compare/<id>/ folder under `compare` whose invocation is over (it recorded its
    comparison, or its process is gone) and whose detached sides have all ended; the side logs and the record stay.
    Anything else (another folder, a path that is no compare folder) is left alone. Best effort: a stray file, or a
    folder that vanishes or cannot be read mid-sweep (another invocation removing it), is skipped on its own."""
    import shutil
    from . import liveness
    if compare.name != "compare":
        return
    for mine in compare.glob("*/"):
        try:
            if not mine.is_dir():
                continue
            sides = [d for d in mine.iterdir() if d.is_dir() and d.name != "base"]
            owner = mine / OWNER_FILE
            over = (mine / COMPARE_FILE).exists() or not liveness.not_dead(owner.read_text() if owner.exists() else 0)
            if over and (mine / "base").is_dir() and all(_side_ended(d) for d in sides):
                shutil.rmtree(mine / "base", ignore_errors=True)
        except OSError:
            continue


def base_vs_head(top: str, head: str, ref: str, entries: list[str], run_dir: Path, wait_s: float = SIDE_WAIT_S) -> int:
    """`ttp checks --tests ... --base REF`: each entry alone on the base (a scratch worktree of REF holding the
    named test files as the head has them, committed there; a clean checkout that runs no repo hook) and on the head, each through `ttp checks --tests`
    in a run folder of its own. Everything of one invocation lives in a folder of its own under compare/, so two
    invocations in one run folder never share a tree, a log or a record. Prints and records (checks-compare.json
    in that folder) fail-on-base / pass-on-head per entry;
    0 only when every entry fails on the base and passes on the head, 75 while a side still runs after `wait_s`
    (its folder is named; the base worktree stays until a later call sees every side ended: sweep_bases); ValueError for a ref or test file the comparison cannot
    start from."""
    import json
    import shutil
    import tempfile
    from . import cleantree, cli
    from .project import durable_write
    base = (_git(Path(top), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}") or "").strip()
    if not base:
        raise ValueError(f"--base {ref} names no commit here (fetch it first)")
    if why := _not_committed(Path(top), head, entries):
        raise ValueError(why)
    files = sorted({e.partition("::")[0] for e in entries})
    files = sorted({*files, *(c for f in files for c in _cases_in(Path(top), head, f))})
    (run_dir / "compare").mkdir(parents=True, exist_ok=True)
    sweep_bases(run_dir / "compare")
    mine = Path(tempfile.mkdtemp(dir=run_dir / "compare"))
    (mine / OWNER_FILE).write_text(str(os.getpid()))
    wt = mine / "base"
    git = ["git", "-C", str(wt), "-c", "user.name=ttp", "-c", "user.email=ttp@localhost", "-c", "commit.gpgsign=false",
           "-c", "core.hooksPath=/dev/null"]
    got: dict[str, dict] = {}
    running = ""
    try:
        try:
            cleantree.clone(top, wt, base, hooks=False)
        except cleantree.Error as e:
            shutil.rmtree(mine, ignore_errors=True)   # nothing of this invocation is worth keeping
            raise ValueError(str(e)) from e
        for f in files:   # the head's test files on the base's tree
            (wt / f).parent.mkdir(parents=True, exist_ok=True)
            (wt / f).write_bytes(subprocess.run(["git", "-C", top, "show", f"{head}:{f}"], capture_output=True,
                                                check=True).stdout)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "the head's test files on the base"], check=True)
        runtime = str(Path(__file__).resolve().parent.parent)
        for n, e in enumerate(entries):
            row = got[e] = {}
            for side, tree in (("base", str(wt)), ("head", top)):
                sub = mine / f"{n}-{side}"
                sub.mkdir(parents=True, exist_ok=True)
                env = {**os.environ, "TTP_RUN_DIR": str(sub),
                       "PYTHONPATH": os.pathsep.join(filter(None, [runtime, os.environ.get("PYTHONPATH", "")]))}
                row[side], rc = _run_side(e, tree, sub, env, wait_s)
                if row[side] == "running":
                    running = str(sub)
                    print(f"ttp checks: {e}: the {side} run is still going after {wait_s:g} s: not decided; "
                          f"retry_when: ttp checks --result {sub}", flush=True)
                    break
                if row[side] not in ({"base": "fail", "head": "pass"}[side], "pass"):   # a base pass needs no why
                    row[f"{side}_why"] = _side_why(rc, sub)
            if running:
                break
            ok = row["base"] == "fail" and row["head"] == "pass"
            why = "".join(f"; {side}: {row[k]}" for side in ("base", "head") if (k := f"{side}_why") in row)
            print(f"ttp checks: {e}: base {row['base']}, head {row['head']}: "
                  + ("fails on the base, passes on the head" if ok else "NOT proven (a new test fails on the base "
                                                                        "and passes on the head)" + why), flush=True)
    finally:
        if not running:
            shutil.rmtree(wt, ignore_errors=True)
    proven = None if running else all(r["base"] == "fail" and r["head"] == "pass" for r in got.values())
    durable_write(mine / COMPARE_FILE, json.dumps(
        {"head": head, "base": base, "narrow": entries, "files": got, "proven_new": proven}, indent=1) + "\n")
    print(f"ttp checks: the comparison is recorded in {mine / COMPARE_FILE}", flush=True)
    return cli.UPGRADE_BUSY if running else 0 if proven else 1
