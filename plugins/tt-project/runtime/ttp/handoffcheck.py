# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The project's own hand-off checks (project.json `worker.handoff_checks`): model-free commands the
daemon runs on each worker's hand-off before it accepts it (Daemon._finish_worker), so a rule that
must hold every time is tested before a reply posts or a review or push is queued, not after.

Each entry is {name, run, timeout_s (60), kinds (all)}. `run` is the project's own shell command, run
from the project root; the hand-off's path is in TTP_RESULT_JSON (with TTP_TASK_ID and TTP_TASK_KIND)
and replaces a `{result}` placeholder, shell-quoted. Nothing else from the task reaches the command
line. Exit 0 passes; 1 fails: the run is sent back with the check's output, at most
`worker.handoff_check_max_sendbacks` times (2) per task, then the task goes to review for the
coordinator, its result kept. Any other exit or a timeout is a broken check: the hand-off is accepted
(a broken hook never costs work or a message) and the coordinator hears once per check signature.

Checks run on a hand-off whose status is done, needs_review, blocked or failed (a wait posts nothing
and its later hand-off is checked). They run before the transaction that records the hand-off
(prefetch, from Daemon._prefetch_lint), so the write lock never waits on them; verdict reads that
answer and runs them itself only when prefetch did not.

They also run in the worker's own session first (at_stop, from the Claude Code or Codex Stop hook in hook.py), so
a rejection is fixed by the session that wrote the hand-off rather than by a new cold run. The daemon
passes each task run its send-backs so far and the cap (SENDBACKS_ENV, "used/cap"); a check that exits 1
refuses the stop with its output while used + the run's own refusals (STOP_FILE) stay under the cap,
and the daemon counts those refusals as send-backs. A broken check, a timeout (the checks get
STOP_BUDGET_S in all) or any fault of the hook lets the run end: the daemon's check stays the final
gate. A check sees AT_ENV=stop there, with the run's own variables (RUN_VARS) left out.

A code task's hand-off also meets one built-in check (builtin_check, no setting): it must show a run line
of its new tests failing on the base commit (new_test_gap), whatever ran it, and, adding more non-test lines than
review.stack_lines, either be a stacked part or say `why this size:`; the split sends back once, with urgent
changes advised without a send-back (size_gap). Every code hand-off meets the
slop scan of its diff (slop_gate): the first one with findings is sent back with them, a later one goes
through with them noted for the reviewer, and a scan that cannot run or finish never holds the hand-off.
A done hand-off also runs the tests that cover the modules its diff touches (covering_gap), beyond the smoke set,
for at most `worker.handoff_covering_cap_s` seconds (45; 0 turns it off): the failures at the head go back in the
same session under the send-back cap, what the time did not fit is skipped and noted, and the full required suite
still runs only after landing. They run under `worker.handoff_python` when set, else the repository's venv python
(cover_python; a bare name is looked up on PATH, and a setting naming no executable is ignored and noted), and a
collection or setup error is a broken check, noted and never a failed test: a head where no covering test passed
writes no pass marker, so a fix at the same head runs them again.
The tests count only the tests its own commits add (_own_tests: never those a known base or the accepted
head it continues already reaches); a run on the GLM model is checked
further: its branch's added test lines must not name the real /tmp, /home, ~ or Path.home()
(glm_test_hygiene), its added comments and docstrings must state the rule and never tell what happened
(slop.new_noisy), and its hand-off must name each numbered spec step (handoff_gaps), and with the glm_probes flag on, a treatment-arm hand-off that
changes code carries its adversarial `probes` (probe_gap). A failure sends back like a project check, under
the same cap."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import boundedchild, gitmemo, prereview
from .project import Project, durable_write

KEY = "handoff_check_sendbacks"   # in the task's result: send-backs so far
SIZE_KEY = "handoff_check_size_told"   # kept for the task's life once its size split was sent back
BROKEN_EVENT = "handoff_check_broken"
STATUSES = ("done", "needs_review", "blocked", "failed")
DEFAULT_TIMEOUT_S = 60
DEFAULT_MAX_SENDBACKS = 2
OUTPUT_CHARS = 2000               # the tail of a check's output the next run and the coordinator get
EVENT_OUTPUT_CHARS = 1000         # of it, in a coordinator event
INPUT_FILE = "handoff_check.json"   # the hand-off checked, when it is not the run's result.json as is
SENDBACKS_ENV = "TTP_HANDOFF_CHECK_SENDBACKS"   # "used/cap", set by the daemon on a task run
STOP_FILE = "handoff_check.stops"   # in the run dir: the stops the hook refused on a failed check
SIZE_STOP_FILE = "handoff_check.size"   # this run's Stop hook already sent the size split back
SELF_FILE = "handoff_check.self"   # in the run dir: its hand-off was sent back once for the GLM self-check lines
SELF_KEY = "handoff_check_self_told"   # on the task's result: the same, once a daemon send-back made a new run dir
SELF_FAILED = "self_check_lines"   # in a built-in failure: it asks for the GLM self-check lines
SIZE_FAILED = "size_split"   # in a built-in failure: its size gap, not text another check happens to quote
COVER_LEFT = "covering test failures left for the reviewer: "   # a TT run's covering note, past its send-back
COVER_KEY = "handoff_check_cover_left"   # on the task's result: that note, which its daemon-queued review quotes
AT_ENV = "TTP_HANDOFF_CHECK_AT"   # "stop" when the Stop hook runs the check in the worker's session
STOP_BUDGET_S = 120               # all checks at a stop; one cut short is a timeout and never blocks
RUN_VARS = ("TTP_RUN_DIR", "TTP_TASK", "TTP_TASK_ID", "TTP_RUN_ID", "TTP_PROJECT", "TTP_PIDNS", "TTP_CGROUP",
            "TTP_LOCKS_HELD", "TTP_DETACHED", "TTP_OUTLIVES_RUN", "TTP_HANDOFF_GUARD", SENDBACKS_ENV)
SEEN_TTL_S = 300
KILL_WAIT_S = 5                   # the wait for a killed check's output; an escaped child is not waited for
_seen: dict[tuple[str, int, str], tuple[float, dict]] = {}
PROBE_KEYS = ("input", "output", "expected")
GLM_CHECK = "glm hand-off check"   # a GLM run's full built-in check
CODE_CHECK = "new-test check"        # any other run's: a new test must be shown failing on the base
SLOP_BUDGET_S = 60                  # the slop scan's own time box at a hand-off
SLOP_STEP_SHARE = 0.5               # inside a daemon tick step, the share of the step's time left the scan may use
SLOP_SHOW = 20                      # the findings a send-back lists
COVER_CAP_S = 45                    # the covering tests' time box at a hand-off (worker.handoff_covering_cap_s)
TT_COVER_CAP_S = 180                # the same box for a TT-served run (worker.handoff_tt_gate): its tests are not run in its session
COVER_FIRST = 0.8                   # the share of the time the first run gets: the rest reruns what failed
COVER_FLOOR_S = 1                   # the least a pytest run is given
COVER_MIN_S = 15                    # less time than this left: they are skipped, a pytest start alone takes seconds
COVER_MAX_NODES = 300               # the tests the gate names, best ranked first
COVER_HEAD = 10                     # the best-ranked tests, run on their own before the rest
COVER_SHOW = 20                     # the failing tests a send-back lists
COVER_FILE = "handoff_covering.ok"  # in the run dir: the head whose covering tests passed
FAILFIRST_CAP_S = 60                # the fail-first run's time box, head and reverted fix together (worker.handoff_failfirst_cap_s)
FAILFIRST_TEXT = "your new tests pass without your fix; write one at the entry point the spec names that fails before the fix"
ASSERT_LINE = re.compile(r"^\s*(?:assert\b|self\.assert\w*\()")
SLOP_NOTE_CHARS = 600               # the findings a passing hand-off's note carries into the log
# The real machine's paths in a test (a temp dir or the user's home): a string literal that opens with one, or
# Path.home(); tmp_path or monkeypatch on the line clears it. Paths in docstrings, comments, the middle of a string
# (fixture data) and an endswith/startswith comparison are text, not files the test touches.
REAL_PATH = re.compile(r"(?<!endswith\()(?<!startswith\()(?<![\w\"'])[rfbRFB]{0,2}[\"'](?:/tmp\b|/home/|~/)"
                       r"|\bPath\.home\(\)")
TEST_FILE = re.compile(r"(?:^|/)(?:tests?/|test_[^/]*\.py$|[^/]*_test\.py$)")
NEW_TEST = re.compile(r"^\+\s*(?:async\s+)?def (test_\w+)|^\+\s*(?:it|test)\(\s*[\"'`]([^\"'`]+)")
# A run line: the new tests fail on the base, however it is named (main, the old code, a revert, a sha).
_BEFORE = r"\b(?:base|main|master|old|before|parent|revert\w*|[0-9a-f]{7,40})\b"
BASE_FAILS = re.compile(rf"(?i){_BEFORE}.*\bfail|\bfail.*{_BEFORE}")
HEAD_SHA = re.compile(
    r"(?i)\bhead\W+(?:(?:commit|sha|at|is|was|tip)\W+){0,2}[0-9a-f]{7,40}\b")   # a sha naming the head is no base
_NUM = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
# a spec that is itself one part of a stack: "part N of M", a line starting "stacked part", a "part N:" title
STACKED = re.compile(rf"(?i)\bpart {_NUM} of {_NUM}\b|^[ \t>*-]*stacked part\b|^[ \t>*-]*part {_NUM}:", re.M)
RANGE = re.compile(r"\(?\b([a-z]|\d{1,2})\)?\s*(?:-|–|to)\s*\(?([a-z]|\d{1,2})\)")
STEP = re.compile(r"^\s*(?:\(([a-z]|\d{1,2})\)|(\d{1,2})[.)])\s+\S")   # a spec's numbered step: (a), (1), 1. or 1)


def rules(cfg: dict) -> tuple[list[dict], list[str]]:
    """The configured checks, normalised, and one problem line per entry skipped as malformed."""
    worker = cfg.get("worker") if isinstance(cfg.get("worker"), dict) else {}
    raw = worker.get("handoff_checks")
    if raw in (None, []):
        return [], []
    if not isinstance(raw, list):
        return [], ["worker.handoff_checks: not a list; ignored"]
    out, problems = [], []
    for i, e in enumerate(raw):
        where = f"worker.handoff_checks[{i}]"
        try:
            if not isinstance(e, dict):
                raise ValueError("not an object")
            run = e.get("run")
            if not isinstance(run, str) or not run.strip():
                raise ValueError("run must be a non-empty command")
            t = e.get("timeout_s", DEFAULT_TIMEOUT_S)
            if isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0:
                raise ValueError("timeout_s must be a positive number of seconds")
            kinds = e.get("kinds")
            if isinstance(kinds, str):
                kinds = [kinds]
            if kinds is not None and (not isinstance(kinds, list) or not all(isinstance(k, str) and k for k in kinds)):
                raise ValueError("kinds must be a list of task kinds")
            name = e.get("name")
            if name is not None and not isinstance(name, str):
                raise ValueError("name must be a string")
            out.append({"name": (name or "").strip() or where, "run": run.strip(), "timeout_s": float(t),
                        "kinds": set(kinds) if kinds else None})
        except ValueError as err:
            problems.append(f"{where}: {err}; skipped")
    cap = worker.get("handoff_check_max_sendbacks")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 0):
        problems.append(f"worker.handoff_check_max_sendbacks: {cap!r} is not a whole number >= 0; "
                        f"{DEFAULT_MAX_SENDBACKS} is used")
    return out, problems


def max_sendbacks(cfg: dict) -> int:
    v = (cfg.get("worker") or {}).get("handoff_check_max_sendbacks") if isinstance(cfg.get("worker"), dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else DEFAULT_MAX_SENDBACKS


def applies(cfg: dict, task: dict, handoff) -> list[dict]:
    """The checks that run on `task`'s hand-off: none unless it is a finished one (STATUSES)."""
    if not isinstance(handoff, dict) or handoff.get("status") not in STATUSES:
        return []
    kind = task.get("kind") or "work"
    return [c for c in rules(cfg)[0] if c["kinds"] is None or kind in c["kinds"]]


def _added(diff_text: str):
    """(path, line) for each line a unified diff adds, the line with its leading '+'."""
    path = ""
    for line in (diff_text or "").splitlines():
        if line.startswith(("diff --git", "+++ ")):
            path = line[4:].strip().removeprefix("b/") if line.startswith("+++ ") else ""
        elif line.startswith("+"):
            yield path, line


def glm_test_hygiene(diff_text: str) -> list[str]:
    """One line per added test-file line of the unified diff `diff_text` that names a real path (REAL_PATH),
    comments and lines using tmp_path or monkeypatch aside."""
    out = []
    for path, line in _added(diff_text):
        code = line[1:].split(" #")[0]
        if not TEST_FILE.search(path) or code.lstrip().startswith(("#", '"""', "'''")) \
                or "tmp_path" in code or "monkeypatch" in code:
            continue
        if m := REAL_PATH.search(code):
            real = m.group(0).lstrip("rfbRFB\"'")
            out.append(f"{path}: `{code.strip()[:160]}` uses the real {real}: use tmp_path or monkeypatch")
    return out


def _new_tests(diff_text: str) -> list[tuple[str, str]]:
    """(path, test name) for each test definition `diff_text` adds in a test file."""
    return [(path, m.group(1) or m.group(2)) for path, line in _added(diff_text) if TEST_FILE.search(path)
            for m in [NEW_TEST.match(line)] if m]


def _base_fails(line: str) -> bool:
    """One line shows a base failure; a sha that names the head does not make a head-only line one."""
    return bool(BASE_FAILS.search(HEAD_SHA.sub("", line)))


def new_test_gap(diff_text: str, handoff: dict, own: set | None = None) -> str | None:
    """The one line a hand-off adding tests owes: a run of them failing on the base commit, which stops a test
    that cannot fail (it already passed there, or its stub records too little). `own` (from _own_tests) keeps
    only the tests the task's own commits add; None counts every one the diff adds."""
    tests = [name for path, name in _new_tests(diff_text) if own is None or (path, name) in own]
    from .aitag import _leaves
    told = _leaves({k: v for k, v in handoff.items() if k != "commits"})   # its own commit ids run nothing
    if tests and not any(_base_fails(line) for text in told for line in text.splitlines()):
        return ("New tests (" + ", ".join(tests[:5]) + ") with no line showing them fail on the base commit: "
                "run them there and put the command and its failing result in your self_check.")
    return None


SIZE_MARK = "non-test lines, over review.stack_lines"   # size_gap's failure names this; accept_line finds it by it


def accept_line(output: str) -> str:
    """The coordinator's way to accept a hand-off whose failing check output is `output`, when one exists: the
    size gap clears with a `why this size:` line (ponytail.WHY, on its own line) in the task's spec, and the task
    runs its checks again once queued. '' for any other failure, which has to be fixed in the work."""
    if SIZE_MARK not in (output or ""):
        return ""
    return ("To accept the size as is (it applies only to the size gap above; any other failure must be fixed): add "
            "a line starting `why this size: <the reason it cannot be split>` on its own line to the task's spec "
            "(`task_update` `spec`), which clears the size gap, then set the task `queued` (`task_update` `status`) so "
            "the checks run again on a new hand-off.")


def size_gap(p: Project, task: dict, handoff: dict, diff_text: str,
             told: bool = False) -> tuple[str | None, str]:
    """(The split line a large code hand-off owes, or none; its advice-only note). The cap is
    review.stack_lines (0 turns it off). A stacked part or a stated reason owes none; an urgent task gets
    advice without a send-back, and after its own send-back the line becomes a note instead of
    blocking again."""
    from . import ponytail, prsize, splitgate
    cap = int((p.config().get("review") or {}).get("stack_lines") or 0)
    added = sum(1 for path, _ in _added(diff_text) if prsize.file_bucket(path) == "code")
    if not cap or added <= cap or splitgate.reason(handoff) or STACKED.search(task.get("spec") or ""):
        return None, ""
    if ponytail.WHY.search(ponytail.reason_text(task, handoff)):
        return None, ""
    try:
        deps = json.loads(task.get("depends_on") or "[]")
    except ValueError:
        deps = []
    if any((d := p.db.task(i)) and d.get("kind") == "code" for i in deps if isinstance(i, int)):
        return None, ""
    line = (f"The change adds {added} {SIZE_MARK} ({cap}): hand off only the first "
            f"self-contained part (its own tests, under {cap} lines) and the rest as a `continue:` follow-up for the "
            "next stacked part, or, if it cannot be split, put the reason on its own line of the summary, "
            "starting `why this size:`.")
    from . import alerts
    if alerts.urgent(p.db, task):
        return None, "urgent size split advice: " + line
    if told:
        return None, "size split was already sent back; not blocking again: " + line
    return line, ""


def handoff_gaps(diff_text: str, spec: str, handoff: dict, own: set | None = None) -> list[str]:
    """What a hand-off leaves out: a run line showing the tests the diff adds (of `own`, new_test_gap) fail on
    the base commit, and a self_check naming each numbered step of the spec (its own steps, glmwork.goal_spec,
    two or more)."""
    out = []
    if gap := new_test_gap(diff_text, handoff, own):
        out.append(gap)
    from .glmwork import goal_spec
    steps = list(dict.fromkeys(m.group(1) or m.group(2) for line in goal_spec(spec).splitlines()
                               for m in [STEP.match(line)] if m))
    check = handoff.get("self_check")
    check = check if isinstance(check, str) else json.dumps(check or "")
    for a, b in RANGE.findall(check.lower()):   # "(a)-(f)" names each step between
        check += "".join(f" ({x})" for x in steps if x.isdigit() == a.isdigit() == b.isdigit()
                         and (int(a) <= int(x) <= int(b) if x.isdigit() else a <= x <= b))
    missed = [s for s in steps if not re.search(rf"(?i)(?<![\w.#])(?:\({s}\)|{s}[.):]|(?:step|part|item)\s+{s}\b)", check)]
    if len(steps) > 1 and missed:
        out.append(f"Your self_check names no spec step {', '.join(missed)}: list each numbered step with done, or "
                   "not done and why.")
    return out


def selfcheck_gap(task: dict, handoff: dict, run_dir: Path | None, extra=None, labels: bool = True) -> str | None:
    """The line a GLM code run's done hand-off owes when its `self_check` lacks one of the labelled lines
    glmwork.SELF_LABELS names (a tests line also needs a count), followed by the lines `extra()` returns (the
    fail-first, kept-assert, defined, literals, callers and criteria checks), called only while the ask is still
    unmade. It asks once per task (SELF_KEY on the task's result after a daemon send-back, SELF_FILE for this run's
    Stop hook) and then accepts, so it never costs a bounce or a failure. `labels` False asks only for the `extra()`
    lines."""
    from .db import load_result
    from .glmwork import SELF_LABELS
    lines = {x: " ".join(_self_lines(handoff, x)) for x in SELF_LABELS}
    missing = [x for x in SELF_LABELS if not lines.get(x, "").strip()] if labels else []
    if labels and lines.get(SELF_LABELS[2], "").strip() and not re.search(r"\d+\s*(?:passed|failed|tests?)\b", lines[SELF_LABELS[2]], re.I):
        missing.append(f"{SELF_LABELS[2]} (with its counts)")
    if run_dir is None or (run_dir / SELF_FILE).exists() or load_result(task.get("result")).get(SELF_KEY):
        return None
    more = [x for x in (extra() if extra else []) if x]
    if not missing and not more:
        return None
    try:
        durable_write(run_dir / SELF_FILE, "1")
    except OSError:   # an ask that cannot be counted is not made
        return None
    own = ["Your self_check lacks the line(s) " + ", ".join(f"`{x}:`" for x in missing) + ": one line each, `holds:` "
           "each \"do not\" spec line with the diff hunk showing it holds, `defined:` the file:line defining every "
           "ref, tag, key or symbol you read or write, `tests:` the whole test file of each touched module run, with "
           "counts."] if missing else []
    return "\n".join(own + more + ["Asked once; fix these and hand off again."])


def _test_ids(root: Path, fork: str, head: str, diff_text: str) -> list[str]:
    """The pytest node ids of the test functions the diff adds or changes, read from the head files
    (testpick._touched); a case file `tests/<dir>/<name>_cases.py` runs under `tests/test_<dir>.py`, which includes it."""
    from . import testpick
    ids = []
    for path in dict.fromkeys(re.findall(r"^\+\+\+ b/(\S+\.py)$", diff_text or "", re.M)):
        if TEST_FILE.search(path):
            case = re.match(r"(tests/[^/]+)/[^/]+_cases\.py$", path)
            host = f"tests/test_{case.group(1).split('/')[1]}.py" if case else path
            ids += [f"{host}::{n}" for n in sorted(testpick._touched(root, fork, head, path)) if n.startswith("test_")]
    return ids


def failfirst_gap(cfg: dict, root: Path, head: str, fork: str, diff_text: str,
                  deadline: float | None = None) -> tuple[str | None, str]:
    """The fail-first run of the tests a GLM run's diff adds or changes (_test_ids): (FAILFIRST_TEXT with the ids
    and the output when they all pass at `head` and all pass too in a scratch worktree at `head` with the diff's
    non-test files put back as at `fork`; else None, a note for the log). It runs for at most
    `worker.handoff_failfirst_cap_s` seconds (FAILFIRST_CAP_S; 0 turns it off), cut to what is left before
    `deadline`. A run cut short is noted and skipped, never a failure; a collection error on the reverted tree (a
    test importing what the fix adds) is a failure there. The worktree is removed on every path."""
    cap = (cfg.get("worker") or {}).get("handoff_failfirst_cap_s", FAILFIRST_CAP_S)
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 0:
        cap = FAILFIRST_CAP_S
    ids = _test_ids(root, fork, head, diff_text)[:COVER_MAX_NODES]
    if not cap or not ids or not fork or scan_budget(cap, deadline) < COVER_MIN_S:
        return None, ""
    git = lambda *a, cwd=root: subprocess.run(["git", "-C", str(cwd), *a], capture_output=True,   # noqa: E731
                                              text=True, timeout=DEFAULT_TIMEOUT_S)
    tmp = Path(tempfile.mkdtemp(prefix="ttp-failfirst-"))
    try:
        if git("worktree", "add", "-q", "--detach", str(tmp), head).returncode:
            return None, ""
        started, python = time.monotonic(), cover_python(cfg, root)[0]
        left = lambda: scan_budget(cap, deadline) - (time.monotonic() - started)   # noqa: E731
        failed, done, errs, _ = _pytest(tmp, ids, left() / 2, python)
        if failed or errs:   # a test failing at the head is the covering run's finding, not this one's
            return None, ""
        if done < len(ids):
            return None, f"fail-first: the {len(ids)} new or changed tests did not finish at the head in the {cap:g} s cap; skipped"
        for status, path in re.findall(r"^(\w)\d*\t(.+)$", git("diff", "--name-status", "--no-renames", fork, "HEAD", cwd=tmp).stdout, re.M):
            if not TEST_FILE.search(path):
                (tmp / path).unlink(missing_ok=True) if status == "A" else git("checkout", fork, "--", path, cwd=tmp)
        env = {**{k: v for k, v in os.environ.items() if k not in RUN_VARS}, "PYTHONUNBUFFERED": "1"}
        out = boundedchild.run([python, "-m", "pytest", "-v", "-p", "no:cacheprovider", "--tb=line", "--assert=plain",
                                "--continue-on-collection-errors", *ids], max(left(), COVER_FLOOR_S),
                               cwd=str(tmp), env=env, stderr="stdout")
        text = out.out or ""
        if re.search(r"^\S+::\S+ FAILED|^ERROR \S", text, re.M):
            return None, ""
        if out.timed_out or len(re.findall(r"^\S+::\S+ PASSED", text, re.M)) < len(ids):
            return None, f"fail-first: the {len(ids)} new or changed tests did not finish without the fix in the {cap:g} s cap; skipped"
        return (f"{FAILFIRST_TEXT}. They all pass with your non-test changes reverted:\n" + "\n".join(ids[:COVER_SHOW])
                + "\n" + _tail(text)[-EVENT_OUTPUT_CHARS:], "")
    except (OSError, ValueError, subprocess.SubprocessError):   # a run that cannot happen holds nothing
        return None, ""
    finally:
        git("worktree", "remove", "--force", str(tmp))
        shutil.rmtree(tmp, ignore_errors=True)
        git("worktree", "prune")


def asserts_gap(diff_text: str, spec: str, handoff: dict) -> str | None:
    """The line a GLM run's hand-off owes for each assert line its diff removes or changes in a test file that exists
    at the base (an assert re-added as is in a test file only moved): kept, or named on a `retired:` line that
    quotes the assert and, in double quotes, the spec's words that retire it."""
    from .aitag import _leaves
    gone, kept, old, path = [], set(), "", ""
    for line in (diff_text or "").splitlines():
        if line.startswith("--- "):
            old = line[4:].strip()
        elif line.startswith("+++ "):
            path = (line[4:].strip() if line[4:].strip() != "/dev/null" else old).removeprefix("b/").removeprefix("a/")
        elif line.startswith("diff --git"):
            old = path = ""
        elif TEST_FILE.search(path) and ASSERT_LINE.match(line[1:]):
            if line.startswith("+"):
                kept.add(" ".join(line[1:].split()))
            elif line.startswith("-") and old != "/dev/null":
                gone.append((path, " ".join(line[1:].split())))
    flat = " ".join(spec.lower().split())
    retired = [r for text in _leaves(handoff) for r in re.findall(r"(?im)^[\s\-*`\"]*retired:(.+)$", text)
               if any(len(q.split()) >= 3 and " ".join(q.lower().split()) in flat for q in re.findall(r'["“]([^"”]+)["”]', r))]
    left = [f"{p}: `{a[:160]}`" for p, a in gone
            if a not in kept and not any(a in " ".join(r.split()) for r in retired)]
    if not left:
        return None
    return ("Your diff removes or changes asserts of tests that exist at the base:\n" + "\n".join(left[:COVER_SHOW]) +
            "\nKeep each, or justify it on a `retired:` line in your hand-off that quotes the assert and, in double "
            "quotes, the spec's words that retire it.")


def _labelled(v, label: str) -> list[str]:
    """The text under `label` anywhere in `v`: each leaf of a `label` key, and the rest of each `<label>:` line."""
    from .aitag import _leaves
    if isinstance(v, dict):
        return [s for k, x in v.items() for s in (_leaves(x) if str(k).lower() == label else _labelled(x, label))]
    if isinstance(v, list):
        return [s for x in v for s in _labelled(x, label)]
    return re.findall(rf"(?im)^[\s\-*`\"]*{label}[`\"]*\s*:\s*(.+)$", v) if isinstance(v, str) else []


def _self_lines(handoff: dict, label: str) -> list[str]:
    """The text after each `<label>:` line of the hand-off's self_check, or under its `label` key."""
    return _labelled(handoff.get("self_check"), label)


def _head_git(root: Path, *args: str, deadline: float | None = None) -> str:
    """A git command's stdout in `root`, "" when it fails or `deadline` (time.monotonic) has passed: the call
    gets at most the time left before it."""
    t = DEFAULT_TIMEOUT_S if deadline is None else min(DEFAULT_TIMEOUT_S, deadline - time.monotonic())
    if t <= 0:
        return ""
    try:
        got = gitmemo.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=t)
    except (OSError, subprocess.SubprocessError):
        return ""
    return got.stdout if got.returncode == 0 else ""


def _cut(deadline: float | None) -> bool:
    """Whether `deadline` has passed, so a _head_git read may have been cut short: git could not tell."""
    return deadline is not None and time.monotonic() >= deadline


def defined_gap(root: Path, head: str, handoff: dict, deadline: float | None = None) -> str | None:
    """The line a GLM hand-off owes for each file:line on its self-check's `defined:` line that the head does not
    hold: no such file (a path matches a head file exactly or as its unique suffix), a line past the file's end, or
    a line without the name the entry cites (its backticked or quoted names, else its identifier-like words; a
    dotted name or a ref also matches by its last part or the part before a placeholder)."""
    from .glmwork import SELF_LABELS
    files = _head_git(root, "ls-tree", "-r", "--name-only", head, deadline=deadline).splitlines()
    bad = []
    for item in (i for text in _self_lines(handoff, SELF_LABELS[1]) for i in re.split(r"[;,]\s+|\s+and\s+", text)):
        cite = re.search(r"([\w./-]+\.\w+):(\d+)", item)
        if not cite or not files:
            continue
        path, num = cite.group(1).lstrip("./"), int(cite.group(2))
        found = [f for f in files if f == path or f.endswith("/" + path)]
        if len(found) != 1:
            bad.append(f"{cite.group(0)}: " + (f"{len(found)} files at your head end so; give more of its path"
                                                if found else "no such file at your head"))
            continue
        lines = _head_git(root, "show", f"{head}:{found[0]}", deadline=deadline).splitlines()
        rest = re.sub(rf"[`'\"]?{re.escape(cite.group(0))}[`'\"]?", " ", item)
        names = [n for n in re.findall(r"[`'\"]([^`'\"]+)[`'\"]", rest) if n.strip()] or [
            w for w in re.findall(r"[A-Za-z_][\w./-]*", rest) if re.search(r"[_./A-Z]", w) and len(w) > 2]
        if num < 1 or num > len(lines):
            bad.append(f"{cite.group(0)}: the file has {len(lines)} lines")
        elif names and not any(n in lines[num - 1] or re.split(r"[<{*]", n)[0] in lines[num - 1]
                               or n.rsplit(".", 1)[-1] in lines[num - 1] for n in names):
            bad.append(f"{cite.group(0)}: the line does not hold `{names[0]}`: {lines[num - 1].strip()[:120]}")
    if not bad or _cut(deadline):
        return None
    return ("Your `defined:` line cites what your head does not hold:\n" + "\n".join(bad[:COVER_SHOW]) +
            "\nCite the file:line that defines each name (grep it at your head), or stop using a name nothing defines.")


LITERAL = re.compile(r"(?<!\w)[rbfuRBFU]{0,2}([\"'])((?:\\.|(?!\1).)*)\1")
GIT_REFS = {"refs/heads/", "refs/tags/", "refs/remotes/", "refs/notes/"}   # git's own namespaces
NOT_A_KEY = {"json", "jsonl", "md", "py", "txt", "log", "lock", "sh", "toml", "yaml", "yml", "db", "out", "err", "html"}


def literals_gap(root: Path, fork: str, diff_text: str, deadline: float | None = None) -> str | None:
    """The line a GLM hand-off owes for each name its diff's non-test string literals introduce that neither the
    base (at `fork`) holds nor the diff defines: a git ref namespace (`refs/...` up to its last `/` before any
    placeholder; git's own GIT_REFS aside), a dotted config key whose first part is a config section
    (project.DEFAULT_CONFIG, EXTRA_KEYS), or a `--flag` of a `ttp` command. A constant's own assignment defines its ref or key, a quoted key part in an
    added line defines a key, an added `add_argument` line defines a flag."""
    from .project import DEFAULT_CONFIG, EXTRA_KEYS
    sections, added = set(DEFAULT_CONFIG) | set(EXTRA_KEYS), [(p, l[1:]) for p, l in _added(diff_text)]
    text, found = "\n".join(l for _, l in added), {}
    for path, line in added:
        if TEST_FILE.search(path) or line.lstrip().startswith("#"):
            continue
        const = re.match(r"\s*[A-Z][A-Z0-9_]*\s*[:=]", line)
        for lit in (m.group(2) for m in LITERAL.finditer(line)):
            ref = re.match(r"refs/(?:[\w.-]+/)+", re.split(r"[{<*]", lit)[0])
            key = re.fullmatch(r"([a-z_]+)\.[a-z_]+(?:\.[a-z_]+)*", lit)
            if ref and not const:
                found.setdefault(ref.group(0), f"{path}: the ref namespace `{ref.group(0)}`")
            elif key and key.group(1) in sections and lit.rsplit(".", 1)[-1] not in NOT_A_KEY and not const \
                    and not re.search(rf"[\"']{re.escape(lit.rsplit('.', 1)[-1])}[\"']", text):
                found.setdefault(lit, f"{path}: the config key `{lit}`")
            elif re.match(r"ttp\s", lit) or (re.fullmatch(r"--[a-z][\w-]*", lit) and re.search(r"[\"']ttp[\"']", line)):
                for flag in re.findall(r"(?<!\S)--[a-z][\w-]*", lit):
                    if not re.search(rf"add_argument\([^)]*[\"']{re.escape(flag)}[\"']", text):
                        found.setdefault(flag, f"{path}: the `ttp` flag `{flag}`")
    if not found or not fork:
        return None
    held = _head_git(root, "grep", "-h", "-o", "-F", *(a for n in found for a in ("-e", n)), fork, "--", deadline=deadline)
    if _cut(deadline):
        return None
    known = GIT_REFS | set(held.split("\n"))
    left = [why for name, why in found.items() if name not in known]
    if not left:
        return None
    return ("Your diff adds names that neither the base holds nor your diff defines:\n" + "\n".join(left[:COVER_SHOW]) +
            "\nUse the name the harness already defines (grep the base for where it is written), or define it in your "
            "diff.")


def changed_lines(diff_text: str) -> dict[str, set[int]]:
    """Path -> the head lines the diff adds, or that sit after a deletion-only hunk, in each non-test Python file."""
    changed, path, at, hunk, cut = {}, "", 0, False, False
    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git"):
            path, hunk = "", False
        elif hunk and line[:1] in ("+", "-", " "):
            at += line[0] != "-"
            if (line[0] == "+" or cut and line[0] == "-") and path.endswith(".py") and not TEST_FILE.search(path):
                changed.setdefault(path, set()).add(max(at, 1))
        elif line.startswith("+++ "):
            path = line[4:].strip().removeprefix("b/")
        elif m := re.match(r"@@ -\S+ \+(\d+)(,0)?", line):
            at, hunk, cut = int(m.group(1)) - (not m.group(2)), True, bool(m.group(2))
    return changed


def callers_gap(root: Path, fork: str, head: str, diff_text: str, handoff: dict, deadline: float | None = None,
                shown: dict | None = None, found: list | None = None, git=None) -> str | None:
    """The line a code hand-off owes for the call sites, outside its diff, of each module- or class-level function
    whose signature or body its diff changes and the base (at `fork`) already defines: `git grep` over the head's
    Python files, tests and `def` lines aside. A site named on a hand-off `callers:` line (its file name and
    line) counts as checked. `shown` caches each file read at `head`, `found` gets each site's (path, line), `git`
    reads (default: _head_git by `deadline`)."""
    import ast
    git = git or (lambda r, *a: _head_git(r, *a, deadline=deadline))
    shown = {} if shown is None else shown
    changed = changed_lines(diff_text)
    names, defs = set(), {}   # defs: name -> [(path, is a method)]
    for path, lines in changed.items():
        try:
            tree = ast.parse(shown_at(root, head, path, shown, git))
        except (SyntaxError, ValueError):
            continue
        old = git(root, "show", f"{fork}:{path}") if fork else ""
        for top in tree.body:
            for node in top.body if isinstance(top, ast.ClassDef) else [top]:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or len(node.name) <= 3 \
                        or node.name.startswith("__") or not re.search(rf"def {node.name}\(", old):
                    continue
                doc = node.body[0] if isinstance(node.body[0], ast.Expr) and isinstance(
                    getattr(node.body[0], "value", None), ast.Constant) and isinstance(node.body[0].value.value, str) else None
                span = set(range(node.lineno, node.end_lineno + 1)) - (
                    set(range(doc.lineno, doc.end_lineno + 1)) if doc else set())
                if lines & span:   # its signature or body, its docstring aside
                    names.add(node.name)
                    defs.setdefault(node.name, []).append((path, top is not node))
    if not names:
        return None
    pat = r"(^|[^A-Za-z0-9_])(" + "|".join(sorted(names)) + r")\("
    sites = [s for s in git(root, "grep", "-n", "-E", pat, head, "--", ":(glob)**/*.py",
                            ":(exclude,glob)**/tests/**", ":(exclude,glob)**/test_*.py").splitlines()
             if (m := re.match(r"[^:]+:([^:]+):(\d+):(.*)$", s)) and not TEST_FILE.search(m.group(1))
             and int(m.group(2)) not in changed.get(m.group(1), ()) and not re.match(r"\s*(async\s+)?def\s", m.group(3))
             and _calls_changed(root, head, m.group(1), m.group(3), defs, shown, git)]
    if found is not None:
        found += [(m.group(1), int(m.group(2))) for s in sites for m in [re.match(r"[^:]+:([^:]+):(\d+):", s)]]
    named = " ".join(_labelled(handoff, "callers"))
    left = [f"{m.group(1)}:{m.group(2)}: {m.group(3).strip()[:120]}" for s in sites
            for m in [re.match(r"[^:]+:([^:]+):(\d+):(.*)$", s)] if f"{Path(m.group(1)).name}:{m.group(2)}" not in named]
    if not left:
        return None
    return (f"Your diff changes {', '.join(f'`{n}`' for n in sorted(names))}; these call sites outside it are "
            "unchanged:\n" + "\n".join(left[:COVER_SHOW]) + ("\n..." if len(left) > COVER_SHOW else "") +
            "\nCheck each: add a `callers:` line to your hand-off naming each site (file:line) and why it still holds, "
            "or change it.")


def shown_at(root: Path, head: str, path: str, shown: dict, git) -> str:
    """`path` at `head`, read once per `shown` cache."""
    return shown[path] if path in shown else shown.setdefault(path, git(root, "show", f"{head}:{path}"))


def _calls_changed(root: Path, head: str, path: str, text: str, defs: dict, shown: dict, git) -> bool:
    """Whether `text` at `path` may call one of the changed functions in `defs`: any call in the file that defines
    it, an attribute call of a method, else `module.name(` or a bare call in a file importing it from its module."""
    for name, where in defs.items():
        if not re.search(rf"(^|[^\w]){name}\(", text):
            continue
        for dpath, method in where:
            stem = Path(dpath).stem
            if dpath == path or (method and f".{name}(" in text) or re.search(rf"\b{stem}\.{name}\(", text):
                return True
            if not method and re.search(rf"(^|[^\w.]){name}\(", text):
                if re.search(rf"from\s+[\w.]*\b{stem}\s+import\s+(\([^)]*|[^\n]*)\b{name}\b", shown_at(root, head, path, shown, git)):
                    return True
    return False


def criteria_gap(run_dir: Path | None, handoff: dict) -> str | None:
    """The line a plan-first GLM code run's hand-off owes for each acceptance item of its plan on record
    (glmassist.plan_items) that its self-check's `criteria:` line does not name."""
    from . import glmassist
    items = glmassist.plan_items(run_dir) if run_dir else []
    named = re.sub(r"\bA(\d+)\s*[-–]\s*A?(\d+)\b", lambda m: " ".join(f"A{i}" for i in range(int(m[1]), int(m[2]) + 1)),
                   " ".join(_self_lines(handoff, glmassist.CRITERIA)))   # a range "A1-A3" names each item
    left = [i for i in items if not re.search(rf"\b{i}\b", named)]
    if not left:
        return None
    return (f"Your `{glmassist.CRITERIA}:` line maps {len(items) - len(left)} of the {len(items)} acceptance items of "
            f"your plan; it misses {', '.join(left)}. Map each to the diff hunk and the test that meet it, or say why "
            "no test can.")


def probe_gap(p: Project, task: dict, handoff: dict, diff_text: str) -> str | None:
    """The line a treatment-arm GLM hand-off that changes code owes without `probes` (the glm_probes flag): at
    least two {input, output, expected} entries, in the hand-off or its self_check, each filled in."""
    from . import codearm, costlevers, reviewstats
    if (codearm.probe_arm(task["id"]) != "treatment" or handoff.get("status") not in ("done", "needs_review")
            or not costlevers.lever_on(p, "glm_probes")
            or not any(reviewstats.area(path) == "runtime" for path, _ in _added(diff_text))):
        return None
    check = handoff.get("self_check")
    got = handoff.get("probes") or (check.get("probes") if isinstance(check, dict) else None)
    ok = [x for x in got if isinstance(x, dict) and all(str(x.get(k) or "").strip() for k in PROBE_KEYS)] \
        if isinstance(got, list) else []
    if len(ok) < 2:
        return ("The change has no adversarial probes: run each changed function or rule on 2-3 inputs (a boundary "
                "value, an empty input, the spec's failure case) and put the actual outputs in `probes`: "
                '[{"input", "output", "expected"}].')
    return None


def scan_budget(cap: float, deadline: float | None = None) -> float:
    """The seconds a slop scan may run: `cap`, cut to what is left before `deadline` (time.monotonic) and,
    inside a daemon tick step, to SLOP_STEP_SHARE of the step's time left. The gate and the review block use it."""
    from . import stepclock
    step_left = stepclock.left()
    return min([cap, *([] if deadline is None else [deadline - time.monotonic()]),
                *([] if step_left is None else [step_left * SLOP_STEP_SHARE])])


def slop_gate(p: Project, cfg: dict, root, fork: str, head: str, sendbacks: int,
              deadline: float | None = None, no_push: bool = False) -> tuple[str | None, str, set[str]]:
    """The de-slop scan of the run's diff (slop.delta, model-free) as a hand-off gate: the first
    hand-off whose diff adds what the scan counts is sent back with the findings listed, a later one
    goes through with them left for the reviewer (the review spec carries its own slop block). A
    scan that cannot run or finish in its time box (SLOP_BUDGET_S, cut to what is left before
    `deadline`, time.monotonic, and inside a daemon tick step to SLOP_STEP_SHARE of the step's time
    left) never holds a hand-off: it passes with a note. (line, note, the new_noisy `at`s the line
    lists). `worker.handoff_slop_check` in `cfg` set to false turns the gate off (on by default). A `no_push`
    change (its hand-off or spec says so, push.kept_off) leaves its notes files out of the scan (slop.NOTES_PATHS)."""
    from . import slop
    if (cfg.get("worker") or {}).get("handoff_slop_check") is False:
        return None, "", set()
    budget = scan_budget(SLOP_BUDGET_S, deadline)
    try:
        if budget <= 0:   # slop.delta reads a budget of 0 as none
            raise slop.Deadline()
        d = slop.delta(root, fork, head, cfg.get("deslop"), str(p.state / "slop-cache.json"), budget, skip_notes=no_push)
    except slop.Deadline:
        return None, "the hand-off's slop scan did not finish in its time budget; the hand-off stands with its findings unchecked", set()
    except Exception as e:
        return None, f"the hand-off's slop scan did not run ({type(e).__name__}: {event_tail(str(e))}); the hand-off stands", set()
    rows = d["subsystems"]
    if not (d["new_duplicates"] or d["new_noisy"]
            or any(v > 0 for r in rows.values() for k, v in r.items() if k != "fn_max")):
        return None, "", set()   # a change that only removes what the scan counts is no finding
    lines = "\n".join(slop.delta_lines(d, show=SLOP_SHOW))
    if sendbacks:
        return None, "slop findings left for the reviewer: " + lines[:SLOP_NOTE_CHARS], set()
    return ("The de-slop scan of this change counts (findings to fix or answer, never verdicts):\n" + lines +
            "\nFix each finding: reuse the function that already decides the rule, drop the copy or the layer "
            "it does not need, and make each comment state the rule, never an incident. Or say in your hand-off "
            "why each stays; the next hand-off goes through with what is left listed for the reviewer.", "",
            {n["at"] for n in d["new_noisy"][:SLOP_SHOW]})


def covering_nodes(root: Path, diff: str, fork: str) -> list[str]:
    """The pytest node ids of the tests that cover the modules `diff` (from `fork` to HEAD) touches, best
    first: the tests naming a function removed or renamed in that module, then those naming one changed
    there, then the rest. In each group a module's own tests (`tests/test_<module>.py`, or
    `tests/<dir>/<module>_cases.py`, run under `tests/test_<dir>.py`, which includes them) come before any other test, in a case file too, that names the module."""
    from . import testpick
    funcs: dict[str, set[str]] = {}   # each touched module's changed functions
    gones: dict[str, set[str]] = {}   # of them, the ones removed or renamed
    plugins: list[str] = []
    touched = [(path, hunks, False) for path, hunks in re.findall(r"^\+\+\+ b/([^\n]+\.py)$(.*?)(?=^\+\+\+ |\Z)", diff, re.M | re.S)]
    touched += [(path, hunks, True) for path, hunks in   # a module the diff deletes whole: all its functions are gone
                re.findall(r"^--- a/([^\n]+\.py)\n\+\+\+ /dev/null$(.*?)(?=^(?:diff --git |--- a/|--- /dev/null)|\Z)", diff, re.M | re.S)]
    for path, hunks, deleted in touched:
        if not TEST_FILE.search(path) and Path(path).stem != "__init__":
            exact = None if deleted else testpick.changed_defs(root, fork, "HEAD", path)   # a module-level change: the touched functions alone
            defs = [set(re.findall(rf"^\{sign}(?:async\s+)?def (\w+)", hunks, re.M)) for sign in "-+"]
            gone = defs[0] - defs[1]   # a removed or renamed function breaks its callers' tests
            gones.setdefault(Path(path).stem, set()).update(gone)
            funcs.setdefault(Path(path).stem, set()).update(
                gone, set() if deleted else testpick._touched(root, fork, "HEAD", path) if exact is None else exact)
            plugins += re.findall(r"^plugins/([^/]+)/", path)
    prefixes = tuple(f"test_{p.replace('-', '_')}" for p in plugins)   # a plugin's tests only
    ranked: dict[str, tuple[bool, bool, bool]] = {}
    texts: dict[Path, str | None] = {}
    tops: dict[Path, list] = {}   # each file's top-level functions, parsed once and only where a module is named

    def add(path: Path, host: str, mod: str, own: bool) -> None:
        if path not in texts:
            try:
                texts[path] = path.read_text(encoding="utf-8")
            except (OSError, ValueError):
                texts[path] = None
        text = texts[path]
        if text is None or (not own and not testpick._naming({"": text}, mod, True)):
            return
        if path not in tops:
            try:
                tops[path] = testpick._top(text)
            except (SyntaxError, ValueError):
                tops[path] = []
        lines = text.splitlines()
        func_re, gone_re = (re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(names))) + r")\b") if names else None
                            for names in (funcs[mod], gones[mod]))
        for name, first, last in tops[path]:
            body = "\n".join(lines[first - 1:last])
            if name.startswith("test_") and (own or testpick._naming({"": body}, mod, True)):
                key = (not (gone_re and gone_re.search(body)), not (func_re and func_re.search(body)), not own)   # callers first, wherever they are
                ranked[f"{host}::{name}"] = min(key, ranked.get(f"{host}::{name}", key))

    for mod in sorted(funcs):
        for case in sorted((root / "tests").glob("*/*_cases.py"), key=lambda c: c.stem != f"{mod}_cases"):   # its own first
            add(case, f"tests/test_{case.parent.name}.py", mod, case.stem == f"{mod}_cases")
        for path in sorted((root / "tests").glob("test_*.py")):
            own = path.stem in (f"test_{mod}", f"{mod}_test")
            if own or not prefixes or path.stem.startswith(prefixes):
                add(path, f"tests/{path.name}", mod, own)
    return sorted(ranked, key=lambda n: ranked[n])


def cover_python(cfg: dict, root: Path) -> tuple[str, str]:
    """The interpreter the covering tests run under, and why `worker.handoff_python` was ignored ("" if it was not):
    the setting when it names an executable (a bare name such as python3 is looked up on PATH), else the repository's
    venv (push.venv_python: the one its own checks use), else the daemon's, which lacks the project's packages."""
    from . import push
    set_ = (cfg.get("worker") or {}).get("handoff_python")
    found = shutil.which(set_) if isinstance(set_, str) and set_ else None
    if found:
        return found, ""
    python = str(push.venv_python(root) or sys.executable)
    why = "no executable file there" if "/" in str(set_) else "not found on PATH"
    return python, f"worker.handoff_python {set_!r} ignored ({why}): ran under {python}" if set_ else ""


def _pytest(root: Path, nodes: list[str], seconds: float,
            python: str = sys.executable) -> tuple[list[str], int, int, int]:
    """Run `nodes` under pytest (`python`) in `root` for at most `seconds`: (the ids that failed, the ids that
    finished, the collection or setup errors, the ids that passed). The run is killed at the limit, and what
    finished counts. An error is a broken check, not a failing test (a package the interpreter lacks, pytest
    itself included), and fails no id. With no tracebacks, asserts are not rewritten: rewriting a large test module
    on a cold cache takes most of the cap."""
    env = {**{k: v for k, v in os.environ.items() if k not in RUN_VARS}, "PYTHONUNBUFFERED": "1"}   # a kill keeps what ran
    out = boundedchild.run([python, "-m", "pytest", "-v", "-p", "no:cacheprovider", "--tb=no", "--assert=plain",
                            "--continue-on-collection-errors", *nodes],
                           max(seconds, COVER_FLOOR_S), cwd=str(root), env=env, stderr="stdout").out or ""
    return (sorted(set(re.findall(r"^(\S+::\S+) FAILED", out, re.M))),
            len(re.findall(r"^\S+::\S+ (?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)", out, re.M)),
            len(re.findall(r"^ERROR \S|: No module named pytest$", out, re.M)),   # pytest's short summary: one line per error
            len(re.findall(r"^\S+::\S+ PASSED", out, re.M)))


def covering_gap(cfg: dict, root: Path, head: str, diff: str, handoff: dict, run_dir: Path | None = None,
                 deadline: float | None = None, fork: str | None = None, tt: bool = False) -> tuple[str | None, str]:
    """The run of the tests that cover the modules the diff touches (covering_nodes), beyond the smoke
    set, as a done hand-off's gate: (a send-back line naming the ones that fail at the head twice, or None;
    a note for the log saying what was skipped). It runs only where the checkout is at `head`, for at most
    `worker.handoff_covering_cap_s` seconds (COVER_CAP_S; 0 turns it off), cut to what is left before `deadline`
    (scan_budget): the best-ranked tests run first and the rest are skipped and counted. A test the hand-off
    names is taken as answered, and a passing head is not run again (COVER_FILE). It never holds a hand-off it
    cannot run."""
    cap = (cfg.get("worker") or {}).get("handoff_covering_cap_s", COVER_CAP_S)
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 0:
        cap = COVER_CAP_S
    cap = max(cap, TT_COVER_CAP_S) if tt and cap else cap   # `tt`: the larger box, unless the gate is off (0)
    marker = None if run_dir is None else run_dir / COVER_FILE
    try:
        revs = ["HEAD", head]
        shas = subprocess.run(["git", "-C", str(root), "rev-parse", *revs], capture_output=True, text=True,
                              timeout=DEFAULT_TIMEOUT_S).stdout.split()
        if not cap or not fork or len(shas) != len(revs) or shas[0] != shas[1] or scan_budget(cap, deadline) < COVER_MIN_S:
            return None, ""
        if marker and marker.exists():   # a head that passed is not run again; its note is kept
            sha, _, saved = marker.read_text().partition("\n")
            if sha == shas[0]:
                return None, saved
        picked = covering_nodes(root, diff, fork)
        nodes = picked[:COVER_MAX_NODES]
        budget = scan_budget(cap, deadline)   # after the selection, which counts against the time too
        if not nodes or budget < COVER_MIN_S:
            return None, ""
        started = time.monotonic()
        bad, ran, broken, passed = [], 0, 0, 0
        python, ignored = cover_python(cfg, root)
        for part in (nodes[:COVER_HEAD], nodes[COVER_HEAD:]):   # the best first: a test runner may reorder one run's ids
            left = budget * COVER_FIRST - (time.monotonic() - started)
            if part and left >= (COVER_FLOOR_S if not ran else COVER_MIN_S):
                failed, done, errs, ok = _pytest(root, part, left, python)
                bad, broken, passed = bad + failed, broken + errs, passed + ok
                ran += min(done, len(part))   # a parametrized test finishes more ids than it was named by
        if bad:   # a flake is no finding: what failed runs once more in the time left; a rerun that cannot finish confirms nothing
            again, done, _, ok = _pytest(root, bad, max(budget - (time.monotonic() - started), COVER_FLOOR_S), python)
            bad, passed = (again if done >= len(bad) else bad), passed + ok
        named = json.dumps(handoff)
        answered = [b for b in bad if re.search(rf"\b{re.escape(b.rsplit('::', 1)[-1])}\b", named)]
        bad = [b for b in bad if b not in answered]
        note = f"covering tests: {ran} of {len(picked)} ran in the {cap:g} s cap, {len(picked) - ran} skipped"
        if ignored:
            note += f"; {ignored}"
        if broken:   # the interpreter lacks a package the tests import: no finding, and the reviewer sees it
            note += f"; {broken} collection or setup errors, a broken check and not counted as failures"
        if answered:   # no base check: the reviewer sees which failures the hand-off took on itself
            note += "; failing and named in the hand-off: " + ", ".join(answered[:COVER_SHOW])
        if not bad:
            if marker and passed:   # only a passing test makes a pass: all errors run again after a fix at this head
                durable_write(marker, f"{shas[0]}\n{note}")
            return None, note
        return (f"{len(bad)} of the tests that cover the modules this change touches fail at your head "
                f"({note}; the full required suite is not re-run here):\n" + "\n".join(bad[:COVER_SHOW]) +
                "\nRun them, fix what your change broke and stop again. A failure that is on the base too: name "
                "the test in your hand-off and it passes.", note)
    except (OSError, ValueError, subprocess.SubprocessError):   # a run that cannot happen holds nothing
        return None, ""


def _sendbacks(task: dict, run_dir: Path | None) -> int:
    """The send-backs this task's hand-offs have used: the count its last recorded hand-off carries
    (KEY) plus this run's Stop-hook refusals, so the slop gate never sends the same hand-off twice."""
    from .db import load_result
    return int(load_result(task.get("result")).get(KEY) or 0) + stop_sendbacks(run_dir)


def size_told(task: dict, run_dir: Path | None) -> bool:
    """Whether a previous hand-off was sent back with the size split, not merely another check's failure."""
    from .db import load_result
    if load_result(task.get("result")).get(SIZE_KEY):
        return True
    try:
        return bool(run_dir and (run_dir / SIZE_STOP_FILE).exists())
    except OSError:
        return False


def _glm_run(p: Project, task: dict) -> bool:
    """Whether `task` is a code task whose last worker run ran on the GLM model (glmshare.on_glm)."""
    if task.get("kind") != "code" or not task.get("id"):
        return False
    from . import glmshare
    r = p.db.one("SELECT provider, model, note FROM runs WHERE task=? AND role='worker' ORDER BY id DESC LIMIT 1",
                 (task["id"],))
    return bool(r) and glmshare.on_glm(r["provider"], r["model"], r["note"])


def _tt_run(p: Project, cfg: dict, task: dict) -> bool:
    """Whether the TT-served gate (`worker.handoff_tt_gate`, on unless false) applies: a code task whose last
    worker run was served by a TT model (glmshare.row_on_tt). Claude and other core runs never are."""
    if (cfg.get("worker") or {}).get("handoff_tt_gate") is False or task.get("kind") != "code" or not task.get("id"):
        return False
    from . import glmshare
    r = p.db.one("SELECT provider, model, note, dir FROM runs WHERE task=? AND role='worker' ORDER BY id DESC LIMIT 1",
                 (task["id"],))
    return bool(r) and glmshare.row_on_tt(dict(r))


def builtin_applies(task: dict, handoff) -> bool:
    """Whether the built-in check looks at this hand-off: a finished one (STATUSES) of a code task."""
    return task.get("kind") == "code" and isinstance(handoff, dict) and handoff.get("status") in STATUSES


def _branch_diff(p: Project, task: dict):
    """A code task's branch diff: (repo root, head, diff text, fork point), or None when git cannot tell."""
    from . import worktree
    try:
        wt = Path(p.worktrees) / f"t{task['id']}"
        root = wt if worktree.is_git(wt) else Path(p.root)
        head = task.get("branch") or ("HEAD" if root == wt else "")
        base = head and worktree.own_base(p, task, head, root)[0]   # rebased onto a newer base: from that base
        if not base:
            return None
        got = subprocess.run(["git", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "-U0", f"{base}...{head}"],
                             capture_output=True, text=True, timeout=DEFAULT_TIMEOUT_S)
        if got.returncode != 0:
            return None
        fork = subprocess.run(["git", "-C", str(root), "merge-base", base, head], capture_output=True, text=True,
                              timeout=DEFAULT_TIMEOUT_S).stdout.strip()
        return root, head, got.stdout, fork or base
    except (OSError, RuntimeError, subprocess.SubprocessError):   # git cannot tell: the hand-off stands
        return None


def _own_tests(p: Project, task: dict, root: Path, head: str, fork: str) -> set | None:
    """The (path, test) pairs the task's own commits add: those of its non-merge commits that no known base
    reaches (`git log <head> --not <bases>`). The bases are the recorded fork, the resolved base, the remote's
    default branch, main, master, the push branch, delivery.base_ref and worktree.shared_branches (each local and
    on origin) and the accepted head it continues (worktree.continued_head, unless it shares this task's branch).
    A test a base holds is inherited, whether a merge brought it or the branch started past the fork. None
    (count all) when git cannot tell."""
    from . import worktree
    git = lambda *a, **k: subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True,   # noqa: E731
                                         timeout=DEFAULT_TIMEOUT_S, **k)
    try:
        old = p.db.task(worktree.continues_id(task)) if worktree.continues_id(task) else None
        accepted = worktree.continued_head(p, task) if old and old.get("branch") != task.get("branch") else None
        try:
            main = worktree.resolve_base(p)
        except RuntimeError:   # no base branch here: the other bases still scope it
            main = ""
        names = [n for b in sorted(worktree._shared_branches(p)) for n in (b, f"origin/{b}")]
        cands = list(dict.fromkeys(c for c in (fork, accepted, main, "origin/HEAD", *names) if c))
        found = git("cat-file", "--batch-check=%(objectname)", input="".join(f"{c}^{{commit}}\n" for c in cands))
        bases = [line for line in found.stdout.splitlines() if line and " " not in line]   # "<name> missing"
        if found.returncode != 0 or not bases:
            return None
        got = git("log", "-p", "--no-merges", "--no-color", "--no-ext-diff", "-U0", "--format=", head, "--not", *bases)
        return set(_new_tests(got.stdout)) if got.returncode == 0 else None
    except (OSError, RuntimeError, subprocess.SubprocessError):   # git cannot tell: every new test counts
        return None


def builtin_check(p: Project, cfg: dict, task: dict, handoff, run_dir: Path | None = None,
                  deadline: float | None = None) -> tuple[dict | None, list[str]]:
    """The built-in check's ({name, output}, notes for the log) on a code task's hand-off: glm_test_hygiene,
    slop.new_noisy and handoff_gaps on a GLM run's branch diff, else only its new tests' base-failing run
    line (new_test_gap); the slop gate adds its line on every provider. None when it passes, does not
    apply or git cannot tell. The slop scan stops by `deadline` (time.monotonic), as run's checks do."""
    if not builtin_applies(task, handoff):
        return None, []
    got = _branch_diff(p, task)
    if got is None:
        return None, []
    root, head, diff, fork = got
    own = _own_tests(p, task, root, head, fork) if _new_tests(diff) else None
    done = handoff.get("status") in ("done", "needs_review")   # a blocked or failed hand-off owes no size split
    from . import push
    no_push = bool(push._no_push_of({**task, "result": json.dumps(handoff)}, "its")) if done else False
    line, note, listed = slop_gate(p, cfg, root, fork, head, _sendbacks(task, run_dir), deadline, no_push) if done else (None, "", set())
    size, size_note = size_gap(p, task, handoff, diff, size_told(task, run_dir)) if done else (None, "")
    tt = done and _tt_run(p, cfg, task)
    cover, cover_note = covering_gap(cfg, root, head, diff, handoff, run_dir, deadline, fork, tt) if done else (None, "")
    if tt and cover and _sendbacks(task, run_dir):   # a TT run's covering failure goes back once; then the reviewer gets it
        cover, cover_note = None, COVER_LEFT + cover[:SLOP_NOTE_CHARS]
    notes = [n for n in (note, size_note, cover_note) if n]
    def pre() -> list:   # the pre-review lines; past the deadline or when git fails, none and a note
        try:
            return prereview.gaps(root, fork, head, diff, task.get("spec") or "", handoff, deadline, task.get("title") or "")
        except (OSError, RuntimeError, SyntaxError, ValueError, subprocess.SubprocessError) as e:
            notes.append(f"pre-review lines skipped: {e}")
        return []
    if not _glm_run(p, task):   # nor a run: it could not run the test
        gaps = [g for g in (new_test_gap(diff, handoff, own), size) if g] if done else []
        own_gap = selfcheck_gap(task, handoff, run_dir, pre, labels=False) if done and prereview.applies(p, cfg, task) else None
        gaps += [g for g in (cover, line, own_gap) if g]
        return ({"name": CODE_CHECK, "output": "\n".join(gaps), **({SIZE_FAILED: True} if size else {}),
                 **({SELF_FAILED: True} if own_gap else {})}, notes) if gaps else (None, notes)
    from . import slop
    try:
        noisy = slop.new_noisy(root, fork, head)
    except (OSError, RuntimeError, subprocess.SubprocessError):   # git cannot tell: the rest of the check still stands
        noisy = []
    noisy = [n for n in noisy if n["at"] not in listed]   # the slop gate's line already lists it
    bad = glm_test_hygiene(diff)
    def extra() -> list:   # the fail-first, kept-assert, defined, literals, callers and criteria lines: one ask
        first, first_note = failfirst_gap(cfg, root, head, fork, diff, deadline)
        notes.extend([first_note] if first_note else [])
        return [first, asserts_gap(diff, task.get("spec") or "", handoff), defined_gap(root, head, handoff, deadline),
                literals_gap(root, fork, diff, deadline), criteria_gap(run_dir, handoff),
                *(pre() if prereview.applies(p, cfg, task) else [callers_gap(root, fork, head, diff, handoff, deadline)])]
    own_gap = selfcheck_gap(task, handoff, run_dir, extra) if done else None
    out = (["Tests must not touch the real machine's paths:", *bad[:20]] if bad else []) \
        + (["Comments and docstrings state the rule, never an incident (a date, id or host):",
            *(f"{n['at']}: {n['text']}" for n in noisy[:20])] if noisy else []) \
        + handoff_gaps(diff, task.get("spec") or "", handoff, own) \
        + [gap for gap in [probe_gap(p, task, handoff, diff), size, own_gap] if gap] \
        + [g for g in (cover, line) if g]
    return ({"name": GLM_CHECK, "output": "\n".join(out), **({SIZE_FAILED: True} if size else {}),
             **({SELF_FAILED: True} if own_gap else {})},
            notes) if out else (None, notes)


def _digest(handoff: dict) -> str:
    return hashlib.sha256(json.dumps(handoff, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _input_file(handoff: dict, run_dir: Path | None) -> Path:
    """The run's result.json when it holds `handoff` as is, else a copy of `handoff` in the run dir."""
    if run_dir is not None:
        own = run_dir / "result.json"
        try:
            if json.loads(own.read_text()) == handoff:
                return own
        except (OSError, ValueError):
            pass
        try:
            durable_write(run_dir / INPUT_FILE, json.dumps(handoff, indent=1))
            return run_dir / INPUT_FILE
        except OSError:
            pass
    fd, path = tempfile.mkstemp(prefix="ttp-handoff-", suffix=".json")
    os.close(fd)
    durable_write(Path(path), json.dumps(handoff))
    return Path(path)


def _tail(text: str) -> str:
    text = text.strip()
    return text if len(text) <= OUTPUT_CHARS else "…" + text[-OUTPUT_CHARS:]


def _run_handoff_check(p: Project, check: dict, task: dict, path: Path,
             base_env: dict | None = None) -> tuple[int | str, str]:
    """(exit code, or "timeout" or "error: ..."; its output's tail). The command's process group is
    killed on a timeout."""
    env = dict(os.environ if base_env is None else base_env, TTP_RESULT_JSON=str(path), TTP_TASK_ID=str(task["id"]),
               TTP_TASK_KIND=str(task.get("kind") or "work"))
    if task.get("kind") == "harness":   # the daemon's own verdict, so a check never asks for a merge the run cannot make
        from . import harnesstree
        try:
            env["TTP_HARNESS_LANDING"], env["TTP_HARNESS_LANDING_WHY"] = harnesstree.handoff_landing(
                p, dict(task, result=path.read_text()))   # the hand-off checked, not the stored one
        except (OSError, subprocess.SubprocessError) as e:
            env["TTP_HARNESS_LANDING"], env["TTP_HARNESS_LANDING_WHY"] = "", f"git could not tell: {e}"
    cmd = check["run"].replace("{result}", shlex.quote(str(path)))
    res = boundedchild.run(cmd, check["timeout_s"], shell=True, cwd=str(p.root), env=env, text=False,
                           stderr="stdout", grace=KILL_WAIT_S)
    out = _tail(res.out.decode(errors="replace"))
    if res.timed_out:
        return "timeout", out
    if res.rc is None:
        return f"error: {res.error.removeprefix('could not start: ')}", ""
    return res.rc, out


def run(p: Project, cfg: dict, task: dict, handoff, run_dir: Path | None, deadline: float | None = None,
        base_env: dict | None = None) -> dict:
    """Runs builtin_check, then the checks that apply, in order, up to the first that fails. {"failed": {name, output} or
    None, "broken": [{name, run, why, output}], "notes": lines for the log}; {} when none apply. By `deadline`
    (time.monotonic) each check's timeout is cut to the time left, and none starts after it."""
    notes: list[str] = []
    bad, gate_notes = builtin_check(p, cfg, task, handoff, run_dir, deadline)
    notes += gate_notes
    if bad:
        return {"failed": bad, "broken": [], "notes": notes}
    checks = applies(cfg, task, handoff)
    if not checks:
        return {"failed": None, "broken": [], "notes": notes} if notes else {}
    path = _input_file(handoff, run_dir)
    got: dict = {"failed": None, "broken": [], "notes": notes}
    for c in checks:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                got["broken"].append({"name": c["name"], "run": c["run"], "why": "timeout", "output": ""})
                break
            c = dict(c, timeout_s=min(c["timeout_s"], left))
        rc, output = _run_handoff_check(p, c, task, path, base_env)
        if rc == 0:
            continue
        if rc == 1:
            got["failed"] = {"name": c["name"], "output": output}
            break
        why = rc if isinstance(rc, str) else f"exit {rc}"
        got["broken"].append({"name": c["name"], "run": c["run"], "why": why, "output": output})
    return got


def prefetch(p: Project, cfg: dict, task: dict, handoff, run_dir: Path | None) -> None:
    """Runs the checks before the transaction that records `task`'s hand-off; verdict reads it."""
    if not applies(cfg, task, handoff) and not builtin_applies(task, handoff):
        return
    now = time.time()
    for k in [k for k, (until, _) in _seen.items() if until <= now]:
        _seen.pop(k, None)
    got = run(p, cfg, task, handoff, run_dir)   # its expiry counts from the answer, however long the checks took
    _seen[(str(p.root), int(task["id"]), _digest(handoff))] = (time.time() + SEEN_TTL_S, got)


def verdict(p: Project, cfg: dict, task: dict, handoff, run_dir: Path | None) -> dict:
    """prefetch's answer for this hand-off, else the checks run now; {} when none apply."""
    if not applies(cfg, task, handoff) and not builtin_applies(task, handoff):
        return {}
    hit = _seen.pop((str(p.root), int(task["id"]), _digest(handoff)), None)
    if hit and hit[0] > time.time():
        return hit[1]
    return run(p, cfg, task, handoff, run_dir)


def cover_left(checked: dict) -> str:
    """The covering-failure note among a verdict's notes, which the task's review must see; "" when none."""
    return next((n for n in checked.get("notes") or [] if n.startswith(COVER_LEFT)), "")


def stop_sendbacks(run_dir: Path | None) -> int:
    """The stops the Stop hook refused in this run on a failed check (at_stop)."""
    try:
        return max(0, int((run_dir / STOP_FILE).read_text())) if run_dir is not None else 0
    except (OSError, ValueError):
        return 0


def at_stop(run_dir: Path) -> str | None:
    """In the worker's Stop hook: the reason to refuse the stop when a check fails (exit 1) on the run's
    result.json and the send-back cap leaves room, else None. The refusal is counted (STOP_FILE) before
    it is returned: a count that cannot be written never refuses. Raises on faults; the hook fails open."""
    try:
        used, cap = (int(x) for x in os.environ.get(SENDBACKS_ENV, "").split("/"))
    except ValueError:
        return None
    stops = stop_sendbacks(run_dir)
    if used + stops >= cap:
        return None
    handoff = json.loads((run_dir / "result.json").read_text())
    if not isinstance(handoff, dict) or handoff.get("status") not in STATUSES:
        return None
    p = Project(os.environ["TTP_PROJECT"])
    if not p.exists():   # never a database made where no project is
        return None
    cfg = p.config()
    task = p.db.task(int(os.environ["TTP_TASK"]))
    if not task or not (applies(cfg, task, handoff) or builtin_applies(task, handoff)):
        return None
    env = {k: v for k, v in os.environ.items() if k not in RUN_VARS}
    env[AT_ENV] = "stop"
    bad = run(p, cfg, task, handoff, run_dir, time.monotonic() + STOP_BUDGET_S, env).get("failed")
    if not bad:
        return None
    durable_write(run_dir / STOP_FILE, str(stops + 1))
    out = bad["output"] or "(no output)"
    if bad.get(SIZE_FAILED):
        durable_write(run_dir / SIZE_STOP_FILE, "1")
    return (f"tt-project: the project's hand-off check '{bad['name']}' rejected your hand-off (send-back "
            f"{used + stops + 1} of {cap}); nothing was posted or queued. Fix what it names, write "
            f"$TTP_RUN_DIR/result.json again, then stop. Its output:\n{out}")


def reason(failed: dict, n: int, cap: int) -> str:
    """What the sent-back run is told: the check, its output and how to pass it."""
    out = failed["output"] or "(no output)"
    return (f"the project's hand-off check '{failed['name']}' rejected your hand-off (send-back {n} of {cap}); "
            f"nothing was posted or queued. Fix what it names and write result.json again. Its output:\n{out}")


def event_tail(output: str) -> str:
    """A check's output as a coordinator event shows it: its last EVENT_OUTPUT_CHARS."""
    output = (output or "").strip() or "(none)"
    return output if len(output) <= EVENT_OUTPUT_CHARS else "…" + output[-EVENT_OUTPUT_CHARS:]


def broken_fingerprint(b: dict) -> str:
    sig = f"{b['name']}\0{b['run']}\0{b['why']}"
    return f"{BROKEN_EVENT}:{hashlib.sha256(sig.encode()).hexdigest()[:12]}"


def broken_text(task: dict, b: dict) -> str:
    return (f"The project's hand-off check '{b['name']}' is broken ({b['why']}; only exit 0 = pass and 1 = send "
            f"back are valid), first on #{task['id']} {task['title']}: hand-offs are accepted without it until it "
            f"is fixed (worker.handoff_checks). Command: {b['run'][:300]}. Its output:\n{event_tail(b['output'])}")
