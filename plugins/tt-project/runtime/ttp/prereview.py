# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Pre-review lines for a TT-arm code hand-off, read from its branch diff and the repo without a model
(handoffcheck.builtin_check asks once, with the self-check lines, then accepts: it never costs a bounce):
callers (handoffcheck.callers_gap), entry (an added test named in the hand-off calls a function holding such a
call site) and scope (each changed code file is named by the spec's goal or the hand-off).
`worker.handoff_prereview`: unset runs it for TT-arm runs, true for every code run, false never."""
from __future__ import annotations

import re

from . import drift, gitmemo, prsize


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


def gaps(root, fork: str, head: str, diff: str, spec: str, handoff: dict, deadline: float | None = None) -> list[str]:
    """The lines a hand-off owes for the three checks above; raises on a git failure, a parse error or the deadline."""
    from .aitag import _leaves
    from .glmwork import goal_spec
    from .handoffcheck import _added, _new_tests, callers_gap, shown_at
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
    extra = drift.outside([f for f in dict.fromkeys(path for path, _ in _added(diff)) if prsize.file_bucket(f) == "code"
                           and not f.endswith(("plugin.json", "marketplace.json"))],
                          drift.spec_paths(goal_spec(spec) + "\n" + told))
    if extra:
        out.append("The diff changes files the spec and your hand-off never name (" + ", ".join(extra[:8])
                   + "): revert them, or say in your summary why each changed.")
    return out
