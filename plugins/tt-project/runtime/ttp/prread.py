"""A run's PR body edits never overwrite a description changed on GitHub since the run last read it.

The gh wrapper (prguard.main) records a hash of each PR body a run reads (`gh pr view`, a REST GET of
the PR) in the run folder, and before each body edit (`gh pr edit --body/--body-file`, a REST PATCH
setting `body`) fetches the live body: changed, or never read in this run, the edit is refused and
the live text saved for the run to merge its change into. The body itself is compared, not updatedAt.
Not covered: GraphQL updatePullRequest, `gh issue edit` on a PR, gh aliases.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

VIEW_VALUES = {"-R", "--repo", "--json", "-q", "--jq", "-t", "--template"}
STATE = "pr-bodies.json"


def _hash(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _call(real: str, args: list[str]) -> tuple[str, str] | None:
    """(owner/repo#n, live body) of the PR `args` fetch, or None when it cannot be read."""
    from . import ghroute
    from .prguard import pr_key
    try:
        out = subprocess.run(ghroute.routed(args) or [real, *args], capture_output=True, text=True,
                             timeout=60, stdin=subprocess.DEVNULL)
        got = json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    key = pr_key(str((got or {}).get("url") or ""))
    return (key, str(got.get("body") or "")) if key and isinstance(got, dict) else None


def _target(args: list[str], stdin_text: str | None) -> tuple[str, list[str], str | None] | None:
    """("read" | "edit", the gh call fetching the PR's live body, the body an edit sets) or None."""
    from .prbody import EDIT_VALUES, _rest_bodies, _scan, _sets_body
    from .prguard import API_VALUE_OPTS, REST_PR_RE, _api_target, _opts, api_host
    if args[:2] in (["pr", "view"], ["pr", "edit"]):
        opts, pos = _scan(args[2:], VIEW_VALUES if args[1] == "view" else EDIT_VALUES)
        repo = [k for k in ("-R", "--repo") if k in opts][-1:]
        fetch = ["pr", "view", *pos[:1], *(r for k in repo for r in (k, opts[k])), "--json", "url,body"]
        if args[1] == "view":
            shown = "body" in (opts.get("--json") or "body") and not {"-w", "--web"} & set(args)
            return ("read", fetch, None) if shown else None
        if not _sets_body(opts):
            return None
        files = [opts[k] for k in ("--body-file", "-F") if k in opts]
        try:
            body = (stdin_text if files[-1] == "-" else Path(files[-1]).read_text()) if files else \
                [opts[k] for k in ("--body", "-b") if k in opts][-1]
        except (OSError, UnicodeDecodeError):
            body = None
        return "edit", fetch, body
    if args[:1] != ["api"]:
        return None
    rest = args[1:]
    endpoint, method = _api_target(rest)
    m = REST_PR_RE.match(endpoint)
    if not m or not m.group(4):
        return None
    fetch = ["api", *api_host(rest), endpoint, "--jq", "{url: .html_url, body: .body}"]
    if method == "GET":
        jq = _opts(rest, ("-q", "--jq", "-t", "--template"))
        return ("read", fetch, None) if not jq or "body" in jq[-1] else None
    bodies = _rest_bodies(rest, stdin_text, None) if method in ("PATCH", "POST", "PUT") else []
    return ("edit", fetch, bodies[-1]) if bodies else None


def gate(args: list[str], real: str, stdin_text: str | None) -> str | None:
    """Record a run's PR body read, or refuse a body edit made on a stale or missing read (None: let
    it through). Outside a run, nothing."""
    run = os.environ.get("TTP_RUN_DIR")
    what = run and _target(args, stdin_text)
    if not what:
        return None
    kind, fetch, body = what
    live = _call(real, fetch)
    state = Path(run) / STATE
    try:
        seen = json.loads(state.read_text())
    except (OSError, ValueError):
        seen = {}
    if live is None:
        return "refused: could not read the PR's live body to check this edit against it" if kind == "edit" else None
    key, text = live
    stale = kind == "edit" and seen.get(key) != _hash(text)
    seen[key] = _hash(text if kind == "read" or stale or body is None else body)
    state.write_text(json.dumps(seen))
    if not stale:
        return None
    saved = Path(run) / ("pr-body-" + re.sub(r"[^\w.-]+", "-", key) + ".md")
    saved.write_text(text)
    return (f"refused: the PR body changed since this run last read it, or it never read it; the live body "
            f"is in {saved}: merge your change into that text, then retry the edit")
