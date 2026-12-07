"""A run's PR body edits never overwrite a description changed on GitHub since the run last read it.

The gh wrapper (prguard.main) records a hash of each PR body a run reads (`gh pr view`, a REST GET of
the PR) in the run folder, and before each body edit (`gh pr edit --body/--body-file`, a REST PATCH
setting `body`, the same on an issue that is a PR) fetches the live body: changed, or never read in
this run, the edit is refused and the live text saved for the run to merge its change into. The body
itself is compared, not updatedAt. A GraphQL edit fetches its PR by node id for the same check; gh
aliases are not covered.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from .project import durable_write
from .util import flocked, read_dict

VIEW_VALUES = {"-R", "--repo", "--json", "-q", "--jq", "-t", "--template"}
STATE, LIVE_STATE = "pr-bodies.json", "pr-live.json"
FETCH_TIMEOUT_S = 60
GQL_EDIT_RE = re.compile(r"\b(updatePullRequest|updateIssue)\b")


def _body_hash(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _gh_fetch(real: str, args: list[str]) -> tuple[str, str, str] | None:
    """(owner/repo#n, live body, node id) of the PR `args` fetch, or None when it cannot be read."""
    from . import ghroute
    from .prguard import pr_key
    try:
        out = subprocess.run(ghroute.command(real, args), capture_output=True, text=True,
                             timeout=FETCH_TIMEOUT_S, stdin=subprocess.DEVNULL)
        got = json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    key = pr_key(str((got or {}).get("url") or ""))
    if key and isinstance(got, dict):
        return key, str(got.get("body") or ""), str(got.get("id") or got.get("node_id") or "")
    return None


def _edit_target(args: list[str], stdin_text: str | None, real: str) -> tuple[str, list[str], str | None] | str | None:
    """("read" | "edit", the gh call fetching the PR's live body, the body an edit sets), a refusal, or
    None. An issue edit is checked unless the issue reads as a plain issue."""
    from .prbody import (API_ISSUE_RE, EDIT_VALUES, ISSUE_URL_RE, _Unread, _graphql_bodies, _read, _repo_host,
                         _repo_name, _rest_bodies, _scan, _sets_body, is_graphql, is_pull)
    from .prguard import REST_PR_RE, _api_target, _opts, api_host
    if args[:2] in (["pr", "view"], ["pr", "edit"], ["issue", "edit"]):
        opts, pos = _scan(args[2:], VIEW_VALUES if args[1] == "view" else EDIT_VALUES)
        repo = [k for k in ("-R", "--repo") if k in opts][-1:]

        def fetch(target: str) -> list[str]:   # gh pr view reads a PR's link only as /pull/
            url = ISSUE_URL_RE.match(target)
            target = f"https://{url[1]}/{url[2]}/{url[3]}/pull/{url[5]}" if url else target
            return ["pr", "view", *([target] if target else []), *(r for k in repo for r in (k, opts[k])),
                    "--json", "url,body,id"]
        if args[1] == "view":
            jq = [opts[k] for k in ("-q", "--jq", "-t", "--template") if k in opts]
            shown = "body" in (opts.get("--json") or "body") and "body" in (jq or ["body"])[-1]
            return ("read", fetch((pos or [""])[0]), None) if shown and not {"-w", "--web"} & set(args) else None
        if not _sets_body(opts):
            return None
        given = opts[repo[0]] if repo else os.environ.get("GH_REPO", "")

        def maybe_pr(target: str) -> bool:
            url = ISSUE_URL_RE.match(target)
            host, path, number = (url[1], f"repos/{url[2]}/{url[3]}", url[5]) if url else \
                (_repo_host(given), f"repos/{_repo_name(given) or '{owner}/{repo}'}", target.lstrip("#"))
            return args[0] == "pr" or is_pull(real, path, number, ["--hostname", host] if host else []) is not False
        prs = [t for t in pos or [""] if maybe_pr(t)]   # gh issue edit takes several issues
        if not prs:
            return None   # plain issues, not PRs
        if len(prs) > 1:
            return "refused: edit one PR body per call in a run, so each is checked against its live body"
        files = [opts[k] for k in ("--body-file", "-F") if k in opts]
        try:
            body = _read(files[-1], stdin_text, None, "body file") if files else \
                [opts[k] for k in ("--body", "-b") if k in opts][-1]
        except _Unread:
            body = None
        return "edit", fetch(prs[0]), body
    if args[:1] != ["api"]:
        return None
    rest = args[1:]
    endpoint, method = _api_target(rest)
    if is_graphql(endpoint):
        edits = []
        bodies = _graphql_bodies(rest, stdin_text, None, real, api_host(rest), match=GQL_EDIT_RE.search,
                                 edits=edits)[1]
        if not bodies:
            return None
        if len(edits) != 1 or not edits[0][0]:
            return "refused: edit one PR body per call in a run, so each is checked against its live body"
        node, body = edits[0]
        query = "query=query($id:ID!){node(id:$id){... on PullRequest {url body id}}}"
        fetch = ["api", *api_host(rest), "graphql", "-f", query, "-f", f"id={node}",
                 "--jq", ".data.node | {url, body}"]
        return "edit", fetch, body
    m = REST_PR_RE.match(endpoint) or API_ISSUE_RE.match(endpoint)
    if not m or not m.group(4):
        return None
    pulls = re.sub(r"/issues/(\d+)/?$", r"/pulls/\1", endpoint)
    fetch = ["api", *api_host(rest), pulls, "--jq", "{url: .html_url, body: .body, id: .node_id}"]
    if method == "GET":
        jq = _opts(rest, ("-q", "--jq", "-t", "--template"))
        return ("read", fetch, None) if pulls == endpoint and (not jq or "body" in jq[-1]) else None
    bodies = _rest_bodies(rest, stdin_text, None) if method in ("PATCH", "POST", "PUT") else []
    if not bodies or pulls != endpoint and is_pull(real, endpoint.split("/issues/")[0].lstrip("/"), m.group(4),
                                                   api_host(rest)) is False:
        return None   # no body set, or a plain issue
    return "edit", fetch, bodies[-1]


def _fetch_alias(fetch: list[str]) -> str:
    return "fetch:" + _body_hash(json.dumps(fetch))


def _fetch_host(fetch: list[str]) -> str:
    """The GitHub host a live-body fetch targets, defaulting as gh does."""
    from .prbody import _repo_host
    from .prguard import api_host
    default = os.environ.get("GH_HOST", "github.com").lower()
    if fetch[:1] == ["api"]:
        host = api_host(fetch[1:])
        return host[-1].lower() if host else default
    repo = next((fetch[i + 1] for i, x in enumerate(fetch[:-1]) if x in ("-R", "--repo")), "")
    target = fetch[2] if fetch[2:] and not fetch[2].startswith("-") else ""
    return _repo_host(target) or _repo_host(repo) or default


def _node_alias(fetch: list[str], node: str) -> str:
    return f"node:{_fetch_host(fetch)}:{node}"


def recorded_body(args: list[str], stdin_text: str | None) -> str | None:
    """The live body this run recorded for this edit's exact target, if it read it."""
    run = os.environ.get("TTP_RUN_DIR")
    what = run and _edit_target(args, stdin_text, "")
    if not what or isinstance(what, str) or what[0] != "edit":
        return None
    fetch = what[1]
    aliases = [_fetch_alias(fetch)]
    aliases += [_node_alias(fetch, x[3:]) for x in fetch if x.startswith("id=")]
    state = Path(run) / STATE
    with flocked(state.with_name(f"{STATE}.lock")):
        records = read_dict(Path(run) / LIVE_STATE)
        return next((records[k] for k in aliases if k in records), None)

def gate_body_edit(args: list[str], real: str, stdin_text: str | None,
                   live_body: list[str] | None = None, allow=None) -> str | None:
    """Record a run's PR body read, or refuse a body edit made on a stale or missing read (None: let
    it through). Outside a run, nothing. `live_body` receives the fetched text for the caller's other
    edit checks, without another fetch; `allow` runs those checks before an edit's new hash is saved."""
    run = os.environ.get("TTP_RUN_DIR")
    what = run and _edit_target(args, stdin_text, real)
    if isinstance(what, str):
        return what
    if not what:
        return allow() if allow else None
    kind, fetch, body = what
    live = _gh_fetch(real, fetch)
    state = Path(run) / STATE
    if live is None:
        if kind == "edit":
            return "refused: could not read the PR's live body to check this edit against it"
        return allow() if allow else None
    key, text, node = live
    if live_body is not None:
        live_body.append(text)
    saved = Path(run) / ("pr-body-" + re.sub(r"[^\w.-]+", "-", key) + ".md")
    lock_path = state.with_name(f"{STATE}.lock")
    with flocked(lock_path):
        records = read_dict(Path(run) / LIVE_STATE)
        records.update({_fetch_alias(fetch): text, **({_node_alias(fetch, node): text} if node else {})})
        durable_write(Path(run) / LIVE_STATE, json.dumps(records))
        seen = read_dict(state)
        stale = kind != "read" and seen.get(key) != _body_hash(text)
        if kind == "read" or stale:
            seen[key] = _body_hash(text)
            durable_write(state, json.dumps(seen))
        if stale:
            durable_write(saved, text)
    if stale:
        return (f"refused: the PR body changed since this run last read it, or it never read it; the live body "
                f"is in {saved}: merge your change into that text, then retry the edit")
    if allow and (why := allow()):
        return why
    if kind == "edit":
        with flocked(lock_path):
            seen = read_dict(state)
            # Save the new body only after every other guard accepts the edit.
            seen[key] = _body_hash(text if body is None else body)
            durable_write(state, json.dumps(seen))
    return None
