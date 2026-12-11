# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Pre-review lines for a TT-arm code hand-off, read from its branch diff and the repo without a model
(handoffcheck.builtin_check asks once, with the self-check lines, then accepts: it never costs a bounce):
callers (handoffcheck.callers_gap), entry (an added test named in the hand-off calls a function holding such a
call site), scope (each changed code file is named by the spec's goal or the hand-off), acceptance (each acceptance
item of the spec names a test, or `unmet`, and no named added test patches a changed function), siblings (the
unchanged branches of an if-chain the diff edits are listed) and rerun (a review-fix task reruns the reviewer's repro).
`worker.handoff_prereview`: unset runs it for TT-arm runs, true for every code run, false never."""
from __future__ import annotations

import ast
import re
from pathlib import Path

from . import drift, gitmemo, prsize


PROMPT_LINE = ("\n\n## Before you hand off: three more `self_check` lines\n"
               "- `acceptance:` one entry per acceptance item of the spec: the test that drives the real entry point "
               "(it loads config the way the daemon does and never monkeypatches the unit under test), or `unmet`.\n"
               "- `siblings:` when you edit one branch of a predicate or rule with several branches (an if/elif chain, "
               "and/or clauses, a rule table), each other branch (file:line) and the test that drives it.\n"
               "- `rerun:` in a `Fix review` task, the reviewer's repro or finding, run at your head, with its output.\n")
PATCH = re.compile(r"(?:setattr|patch(?:\.object|\.dict)?)\(([^)]*)")


def applies(p, cfg: dict, task: dict) -> bool:
    """Whether the checks run for `task`: its own setting, else when its last worker run ran on a TT model."""
    on = (cfg.get("worker") or {}).get("handoff_prereview")
    if isinstance(on, bool):
        return on
    from .glmshare import row_on_tt
    r = p.db.one("SELECT provider, model, note, dir FROM runs WHERE task=? AND role='worker' ORDER BY id DESC LIMIT 1",
                 (task["id"],))
    return bool(r) and row_on_tt(dict(r))


def _git(deadline: float | None):
    """A git read that raises when git fails (a path missing at that commit aside) or the deadline passes."""
    from .handoffcheck import DEFAULT_TIMEOUT_S, scan_budget
    def git(root, *args) -> str:
        left = scan_budget(DEFAULT_TIMEOUT_S, deadline)
        if left <= 0:
            raise TimeoutError("out of time")
        got = gitmemo.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=left)
        if got.returncode > 1 and "exist" not in got.stderr:
            raise RuntimeError(f"git {args[0]} failed: {got.stderr.strip()[:200]}")
        return got.stdout if got.returncode == 0 else ""
    return git


def gaps(root, fork: str, head: str, diff: str, spec: str, handoff: dict, deadline: float | None = None,
         title: str = "") -> list[str]:
    """The lines a hand-off owes for the three checks above; raises on a git failure, a parse error or the deadline."""
    from .aitag import _leaves
    from .glmwork import goal_spec
    from .handoffcheck import _added, _labelled, _new_tests, callers_gap, shown_at
    from .testpick import _defs
    told = "\n".join(_leaves({k: v for k, v in handoff.items() if k != "commits"}))
    git, shown, found, parsed = _git(deadline), {}, [], {}   # parsed: each file's testpick._defs, parsed once
    out = [g for g in [callers_gap(root, fork, head, diff, handoff, deadline, shown, found, git)] if g]
    read = lambda path: shown_at(root, head, path, shown, git)
    spans = lambda path: parsed[path] if path in parsed else parsed.setdefault(path, _defs(read(path)))
    entry = {n for path, line in found for n, a, b in [s for s in spans(path) if s[1] <= line <= s[2]][-1:]}   # innermost
    if entry and not any(re.search(rf"\b({'|'.join(map(re.escape, entry))})\(", "\n".join(read(path).splitlines()[a - 1:b]))
                         for path, t in _new_tests(diff) if re.search(rf"\b{re.escape(t)}\b", told)
                         for n, a, b in spans(path) if n == t):
        out.append("No added test named in your hand-off calls a caller of the changed code (" + ", ".join(sorted(entry)[:5])
                   + "): add one through the production entry point, not only the helper, and list it in your tests line.")
    out += _rule_gaps(diff, spec, handoff, read, spans)
    if title.startswith("Fix review #") and not any(_labelled(handoff.get("self_check"), "rerun")):
        out.append("Add a `rerun:` line to your self_check: the reviewer's repro or finding from your spec, run at your "
                   "head, with its output.")
    extra = drift.outside([f for f in dict.fromkeys(path for path, _ in _added(diff)) if prsize.file_bucket(f) == "code"
                           and not f.endswith(("plugin.json", "marketplace.json"))],
                          drift.spec_paths(goal_spec(spec) + "\n" + told))
    if extra:
        out.append("The diff changes files the spec and your hand-off never name (" + ", ".join(extra[:8])
                   + "): revert them, or say in your summary why each changed.")
    return out


def _acceptance(spec: str) -> int:
    """How many acceptance items the spec's `Acceptance:` block lists (bullets or numbers, else one); 0 without one."""
    m = re.search(r"(?im)^\W*acceptance\b[^\n:]*:(.*?)(?:\n\s*\n|\Z)", spec or "", re.S)
    body = m.group(1) if m else ""
    return len(re.findall(r"(?m)^\s*(?:[-*]|\d+[.)])\s", body)) or int(bool(body.strip()))


def _untouched_sibling_branches(src: str, lines: set[int]) -> list[tuple[int, list[int]]]:
    """For each if/elif/else chain of `src` with a branch the diff's head `lines` touch and another it does not:
    (the chain's first line, the first line of each untouched branch). Raises SyntaxError on unparsable source."""
    tree, elifs, out = ast.parse(src), set(), []
    for n in ast.walk(tree):
        if isinstance(n, ast.If) and len(n.orelse) == 1 and isinstance(n.orelse[0], ast.If):
            elifs.add(id(n.orelse[0]))
    for n in ast.walk(tree):
        if not isinstance(n, ast.If) or id(n) in elifs:
            continue
        spans, cur = [], n
        while True:
            spans.append((cur.lineno, cur.body[-1].end_lineno))
            if len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
                cur = cur.orelse[0]
                continue
            if cur.orelse:
                spans.append((cur.orelse[0].lineno, cur.orelse[-1].end_lineno))
            break
        hit = [any(a <= x <= b for x in lines) for a, b in spans]
        if any(hit) and not all(hit):
            out.append((n.lineno, [a for (a, b), h in zip(spans, hit) if not h]))
    return out


def _rule_gaps(diff: str, spec: str, handoff: dict, read, spans) -> list[str]:
    """The acceptance, patched-unit and sibling-branch lines a hand-off owes for `diff`."""
    from .handoffcheck import _labelled, _new_tests, changed_lines
    out, told = [], " ".join(_labelled(handoff.get("self_check"), "acceptance"))
    items = _acceptance(spec)
    if items and len(re.findall(r"\btest_\w+|\bunmet\b", told)) < items:
        out.append(f"The spec lists {items} acceptance item(s): add an `acceptance:` line to your self_check with one entry per "
                   "item, the test that drives the real entry point, or `unmet`.")
    edits = changed_lines(diff)
    units, edits = set(), {k: v for k, v in edits.items() if k.endswith(".py")}
    for path, lines in list(edits.items()):
        try:
            for x in lines:   # the innermost def holding each changed line
                units |= {n for n, a, b in [d for d in spans(path) if d[1] <= x <= d[2]][-1:]}
        except SyntaxError:
            del edits[path]
    for path, t in _new_tests(diff):
        if not re.search(rf"\b{re.escape(t)}\b", told):
            continue
        for n, a, b in spans(path):
            if n != t:
                continue
            body = "\n".join(read(path).splitlines()[a - 1:b])
            hit = [u for m in PATCH.finditer(body) for u in sorted(units) if re.search(rf"\b{re.escape(u)}\b", m.group(1))]
            if hit:
                out.append(f"`{t}`, named on your `acceptance:` line, patches `{hit[0]}`, which your diff changes: "
                           "drive the real entry point instead.")
    named = " ".join(_labelled(handoff.get("self_check"), "siblings"))
    for path, lines in edits.items():
        try:
            sibs = [x for _, sib in _untouched_sibling_branches(read(path), lines) for x in sib] if path.endswith(".py") else []
        except SyntaxError:
            continue
        left = [f"{path}:{x}" for x in sibs
                if not any(re.search(rf"{re.escape(Path(path).name)}:{x}\b", e) and re.search(r"\btest_\w+", e)
                           for e in re.split(r"[,;\n]", named))]
        if left:
            out.append("Your diff edits one branch of an if/elif chain; its other branches are unchanged: " + ", ".join(left[:8])
                       + ". Add a `siblings:` line naming each (file:line) and the test that drives it, or change it.")
    return out
