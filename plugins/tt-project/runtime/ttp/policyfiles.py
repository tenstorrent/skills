# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A project's policy files: the code that decides what needs an audit record, a review, an approval, a budget or
a push. Judgment about them belongs to the strongest model, so the code arm keeps them off the cheaper one.

Each project keeps its own list in its harness, `harness/policy_files.txt`: one glob per line, relative to the
code repo root; `#` starts a comment; `**` crosses directories, `*` and `?` stay inside one; a pattern with no
`/` matches that name at any depth. The plugin ships no list, only this format. A project with no list (missing or
empty) cannot run the arm live (codearm.refusal): the share is 0 until it has one.

A line `[review]` starts a second tier, `[stay]` goes back to the first (the default). The first tier is the high-risk
code (guards, push and delivery, budgets, secrets, device and power paths): it stays on Opus and bounces. The review
tier is broad modules that mix policy with ordinary code: a task naming one can take the coin and a branch touching one
is not bounced; the Opus review is told which review-tier files the change touches (review_line) and reads them line
by line. `load` returns the first tier only, so every stay and bounce check reads the narrow list.

Two model-free uses (codearm): before the coin, a task is policy-class when its title, spec or `Where:` line names
a listed file or has a policy term (TERMS) in its title; after a run on the arm, a branch that changes a first-tier file is refused
(bounce_diff) and the task goes to Opus. A task the user ordered onto the arm (codearm.user_arm) skips both; its
Opus review still reads the whole diff.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path

from . import gitmemo

FILE = "policy_files.txt"
EVIDENCE_REF = "refs/ttp/policy-bounce/t"   # + task id: the branch tip a refused hand-off was saved at
# Policy terms: a task about these decides what the project audits, reviews, approves, budgets or pushes.
# Plain words like "push" or "approved" are not here: every spec says "land with ttp push".
TERMS = re.compile(
    r"(?i)\baudit (?:records?|logs?|trails?)\b|\breview (?:gates?|polic(?:y|ies)|requirements?|rules?)\b"
    r"|\bapproval (?:gates?|rules?|checks?|flow|polic(?:y|ies))\b|\b(?:budget|spend)[ -](?:caps?|gates?|limits?|guards?)\b"
    r"|\bpush[ -](?:gates?|checks?|queue|rules?|polic(?:y|ies)|guards?)\b|\bask[ -]gates?\b"
    r"|\b(?:restriction|charter)[ -](?:gates?|checks?|guards?|rules?)\b|\bdelivery[ -](?:gates?|checks?|rules?|polic(?:y|ies))\b"
    r"|\brequired checks?\b|\bwhat needs (?:an? )?(?:audit|review|approval)\b")
PATH_TOKEN = re.compile(r"[\w./*-]*[\w*]\.\w+|[\w.*-]+/[\w./*-]+")
MODULE_TOKEN = re.compile(r"\b([A-Za-z_]\w*)\.(_?[A-Za-z_]\w*)\b")


def load_tiers(harness_dir) -> tuple[list[str], list[str]]:
    """The project's (stay, review) globs ([] each when the file is missing, unreadable or empty)."""
    try:
        text = (Path(harness_dir) / FILE).read_text()
    except (OSError, UnicodeDecodeError):
        return [], []
    tiers: dict[str, list[str]] = {"stay": [], "review": []}
    tier = "stay"
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line in ("[stay]", "[review]"):
            tier = line[1:-1]
        elif line:
            tiers[tier].append(line.lstrip("/"))
    return tiers["stay"], tiers["review"]


def load(harness_dir) -> list[str]:
    """The project's stay-tier globs ([] when the file is missing, unreadable or empty)."""
    return load_tiers(harness_dir)[0]


def _regex(glob: str) -> re.Pattern:
    out, i = "", 0
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif c == "*":
            out, i = out + "[^/]*", i + 1
        elif c == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(c), i + 1
    return re.compile(out + r"\Z")


def matches(patterns: list[str], path: str) -> str:
    """The first glob of `patterns` that names repo-relative `path`, '' when none does."""
    path = path.strip()
    if path.startswith("./"):
        path = path[2:]
    for g in patterns:
        if _regex(g if "/" in g else f"**/{g}").match(path):
            return g
    return ""


def hits(patterns: list[str], paths) -> list[str]:
    return sorted(p for p in paths if matches(patterns, p))


def _concrete(patterns: list[str]) -> list[str]:
    return [g for g in patterns if not any(ch in g for ch in "*?")]


def task_reason(patterns: list[str], task: dict) -> str:
    """Why `task` is policy-class ('' when it is not): a listed file named in its title or spec (a full path, a
    path tail such as `ttp/daemon.py`, a bare file name, or a dotted module name such as `coordfix._python_reads`
    whose module is a listed file's) or a policy term in its title (a spec's boilerplate such as "approve for the push
    queue" is not a policy change; a change that touches a first-tier file is still bounced after the run)."""
    text = f"{task.get('title') or ''}\n{task.get('spec') or ''}"
    concrete = _concrete(patterns)
    stems = {Path(g).stem: g for g in concrete if g.endswith(".py")}
    for tok in PATH_TOKEN.findall(text):
        tok = tok.strip(".,;:)(`'\"")
        if not tok:
            continue
        if g := matches(patterns, tok):
            return f"names {tok} (policy file {g})"
        if "." in tok and (g := next((c for c in concrete if c == tok or c.endswith("/" + tok)), "")):
            return f"names {tok} (policy file {g})"
    for mod, ident in MODULE_TOKEN.findall(text):
        if mod in stems and not mod[0].isupper():
            return f"names {mod}.{ident} (policy file {stems[mod]})"
    if m := TERMS.search(str(task.get("title") or "")):
        return f"policy term: {m.group(0).lower()}"
    return ""


RANGE = re.compile(r"\b([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})\b")   # a commit range a spec names (a re-apply or revert)
GIT_TIMEOUT_S = 120
_RANGE_CACHE_MAX = 256


_RANGE_PATHS: OrderedDict[tuple[str, str, str], tuple[str, ...]] = OrderedDict()


def _commit_range_paths(root: str, a: str, b: str) -> tuple[str, ...]:
    key = (root, a, b)
    if key in _RANGE_PATHS:
        _RANGE_PATHS.move_to_end(key)
        return _RANGE_PATHS[key]
    got = gitmemo.run(["git", "-C", root, "diff", "--name-only", f"{a}..{b}"],
                      capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if got.returncode:
        return ()   # an unreadable range stays fail-open and is retried on the next peek
    paths = tuple(got.stdout.strip().splitlines())
    _RANGE_PATHS[key] = paths
    if len(_RANGE_PATHS) > _RANGE_CACHE_MAX:
        _RANGE_PATHS.popitem(last=False)
    return paths


def range_paths(root, task: dict) -> list[str]:
    """The paths the commit ranges named in `task`'s spec change, read in `root` ([] when none resolves): a post-landing
    fix that re-applies landed work names its range, not its files, so the pre-route reads them here. Model-free."""
    out: list[str] = []
    for a, b in RANGE.findall(str(task.get("spec") or "")):
        for path in _commit_range_paths(str(root), a, b):
            if path not in out:
                out.append(path)
    return out[:200]


def with_range_paths(root, task: dict) -> dict:
    """`task` with its named commit ranges' files added to its spec as a `Where:` line (the words policy checks read)."""
    paths = range_paths(root, task)
    return {**task, "spec": f"{task.get('spec') or ''}\nWhere: {' '.join(paths)}"} if paths else task


def _git(cwd, *args: str) -> str:
    got = gitmemo.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    return got.stdout.strip() if got.returncode == 0 else ""


def task_diff(p, task: dict, branch: str) -> tuple[Path, dict | None, str]:
    """(repo, changed paths, error) of task `task`'s `branch` in the task's own code repository: its worktree
    when it has one (a linked worktree reads the refs of the repository it belongs to, wherever that is), else
    the project root. The base is the task's own start there (worktree.own_base). The
    error ('' when none) names a branch or base that does not resolve there: the caller fails loudly on it."""
    from . import worktree
    path = Path(p.worktrees) / f"t{task['id']}"
    root = path if worktree.is_git(path) else Path(p.root)
    if not branch:
        return root, None, f"task #{task['id']} has no branch on record and no worktree branch"
    if not _git(root, "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"):
        return root, None, f"branch {branch} of task #{task['id']} does not exist in {root}"
    base = worktree.own_base(p, task, branch, root)[0]
    if not base or not _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"):
        return root, None, f"no base of task #{task['id']} resolves in {root}"
    return root, worktree.diff_lines(p, [branch], base=base, root=root) or {}, ""


def bounce_diff(p, task: dict, patterns: list[str], changed: dict | None) -> str:
    """After a run on the arm: the reason to bounce its task to Opus ('' when its branch touches no policy file).
    `changed` is the branch's paths against its base (worktree.diff_lines). The branch tip is saved first
    (EVIDENCE_REF) and the task's branch goes back to its fork point, so the Opus run starts clean."""
    from . import codearm, worktree
    found = hits(patterns, changed or {})
    if not found:
        return ""
    if codearm.user_arm(p.db, task)[0]:
        return ""   # the user ordered it onto the arm
    tid, branch = task["id"], task.get("branch") or ""
    path = Path(p.worktrees) / f"t{tid}"
    root = path if path.is_dir() else p.root   # the task's own repository: a worktree shares its repo's refs
    try:
        tip = _git(root, "rev-parse", "--verify", "--quiet", branch or "HEAD")
        if tip:
            _git(root, "update-ref", f"{EVIDENCE_REF}{tid}", tip)
        fork = worktree.fork_point(root, tid)
        if tip and fork and fork != tip:
            if path.is_dir() and worktree.worktree_branch(p, task):
                _git(path, "reset", "--hard", fork)
            elif branch:
                _git(root, "update-ref", f"refs/heads/{branch}", fork)
    except Exception:   # the evidence and reset are best effort: the refusal stands
        pass
    return "policy files touched: " + ", ".join(found)[:240]


def review_line(p, task: dict, branch: str) -> str:
    """A review note naming the listed policy files a change touches ('' for none, no list or no readable diff). On a
    project the GLM work route covers, stay-tier files are written on GLM and not bounced; review-tier files never
    bounce on any project. Either way the reviewer looks at them line by line."""
    from . import glmwork
    if not branch:
        return ""
    covered = bool(glmwork.settings(p.config()))
    try:
        stay, review = load_tiers(p.harness)
        patterns = (stay if covered else []) + review
        found = hits(patterns, task_diff(p, task, branch)[1] or {}) if patterns else []
    except Exception:   # best effort: the review goes on without the note
        return ""
    return ("It touches policy files (harness/" + FILE + "): " + ", ".join(found)[:240] + ". They may be written on a "
            "cheaper model and are not bounced to Opus here; review these files line by line.") if found else ""
