# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Watch a pull request without a model: tell the stream that owns it only when something changed.

A stream runs `ttp2 pr watch <url>` once. The daemon polls GitHub every few minutes and sends the
stream new comments, review decisions, a changed set of failing checks, all-green, conflicts and
merge or close. Our own posts (they end "[Authored by AI]") are skipped.
"""
from __future__ import annotations

import json
import re
import shlex

MARK = "[Authored by AI]"
SEP = "===TTP2-INLINE==="
BAD = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}


def command(url: str) -> str:
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)", url)
    if not m:
        return f"echo 'not a GitHub pull request link: {url}'; exit 2"
    o, r, n = m.groups()
    fields = "number,title,state,isDraft,mergeable,reviewDecision,statusCheckRollup,comments,reviews,url"
    return (f"gh pr view {shlex.quote(url)} --json {fields} && echo && echo {SEP} && "
            f"gh api repos/{o}/{r}/pulls/{n}/comments --paginate "
            "--jq '[.[] | {id: .id, user: .user.login, body: .body, path: .path, line: .line, url: .html_url}]'")


def diff(url: str, snap: dict, code: int, output: str) -> tuple[dict, str]:
    """(new snapshot, text for the stream or "")."""
    snap = dict(snap)
    try:
        if code != 0:
            raise ValueError(output.strip()[-300:])
        head, _, inline_txt = output.partition(SEP)
        pr = json.loads(head)
        inline = [c for line in inline_txt.splitlines() if line.strip().startswith("[") for c in json.loads(line)]
    except ValueError as e:
        snap["errors"] = snap.get("errors", 0) + 1
        return snap, (f"PR {url}: GitHub could not be read {snap['errors']} times in a row ({e}). Check the link "
                      "and gh access, or stop watching it (ttp2 pr unwatch)." if snap["errors"] % 6 == 0 else "")
    snap["errors"] = 0
    first = "seen" not in snap
    seen = set(snap.get("seen", []))
    news = []
    comments = ([{"id": f"c{c.get('id')}", "user": (c.get("author") or {}).get("login", "?"), "body": c.get("body", ""),
                  "url": c.get("url", ""), "where": ""} for c in pr.get("comments", [])]
                + [{"id": f"r{c.get('id')}", "user": (c.get("author") or {}).get("login", "?"),
                    "body": f"[review: {c.get('state', '')}] {c.get('body', '')}", "url": url, "where": ""}
                   for c in pr.get("reviews", []) if c.get("body") or c.get("state") in ("CHANGES_REQUESTED", "APPROVED")]
                + [{"id": f"i{c['id']}", "user": c.get("user", "?"), "body": c.get("body", ""), "url": c.get("url", ""),
                    "where": f" on {c.get('path')}:{c.get('line')}" if c.get("path") else ""} for c in inline])
    fresh = [c for c in comments if c["id"] not in seen and not c["body"].rstrip().endswith(MARK)]
    snap["seen"] = sorted(seen | {c["id"] for c in comments})
    if first:
        if comments:
            news.append(f"- watching from now; {len(comments)} earlier comment(s) are not repeated here "
                        "(read them with gh if you have not)")
    else:
        for c in fresh:
            news.append(f"- @{c['user']}{c['where']}: {c['body'].strip()[:700]} ({c['url']})")
    checks = pr.get("statusCheckRollup") or []
    failing = sorted({c.get("name") or c.get("context") or "?" for c in checks
                      if (c.get("conclusion") or c.get("state") or "").upper() in BAD})
    pending = [c for c in checks if (c.get("status") or c.get("state") or "").upper()
               in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "EXPECTED")]
    ci = "failed:" + ",".join(failing) if failing else ("pending" if pending or not checks else "green")
    if ci != snap.get("ci") and ci != "pending":
        news.append(f"- checks: all {len(checks)} green" if ci == "green"
                    else f"- checks failing ({len(failing)}): {', '.join(failing[:12])}")
    if ci != "pending" or "ci" not in snap:
        snap["ci"] = ci
    for key, label in (("reviewDecision", "review decision"), ("mergeable", "mergeable"), ("state", "state")):
        val = pr.get(key) or ""
        if val != snap.get(key, "") and not first and (key != "mergeable" or val == "CONFLICTING"):
            news.append(f"- {label}: {val or 'none'}")
        snap[key] = val
    if pr.get("state") in ("MERGED", "CLOSED"):
        snap["closed"] = True
    if not news:
        return snap, ""
    return snap, f"PR {url} ({pr.get('title', '')}):\n" + "\n".join(news)
