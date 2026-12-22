# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Every reference in chat is a link: bare Jira keys, PR/issue numbers and commit hashes get one, or the post is refused.
The user's chat sessions get the same check as a Stop hook (hooks/check_links.py)."""
from __future__ import annotations

import re, subprocess

JIRA = "https://tenstorrent.atlassian.net/browse/{key}-{n}"
NOT_JIRA = {"UTF", "SHA", "ISO", "CVE", "RFC", "GPT", "GLM", "DDR", "GDDR", "LPDDR", "PCIE", "BF", "FP"}   # no ticket; a key with digits needs `links`
KEEP = r"```[\s\S]*?```|`[^`\n]*`|\[[^\]\n]*\]\([^)\s]*\)|<?https?://[^\s>)]*"            # code spans, links and URLs stay as they are
REF = re.compile(KEEP + r"|(?<![\w/.-])(?P<key>[A-Z][A-Z0-9]+)-(?P<n>\d+)\b(?![.-]\w)"
                 r"|\b(?P<kind>PRs?(?= #?\d)|[Pp]ulls?(?= #)|[Ii]ssues?(?= #)) (?P<nums>#?\d+(?:(?:, | and | or )#?\d+)*)\b"
                 r"|(?<![\w/.-])(?P<repo>[\w.-]+/[\w.-]+)#(?P<rn>\d+)\b|(?<![\w/.:-])(?P<sha>(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40})\b")
PATH = re.compile(KEEP + r"|(?<![\w/.:~-])(?P<p>(?:~|\.\.?)/[\w.-]+(?:/[\w.-]+)*|/[\w.-]+(?:/[\w.-]+)+|[\w.-]+(?:/[\w.-]+)+\.[A-Za-z]\w{0,4}\b)")


def git(root: str, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True)


def linkify(text: str, links: dict | None = None, root: str = "") -> tuple[str, list, list]:
    """(text with links added, every bare reference found, those it could not link)."""
    links, found, missing = links or {}, [], []
    m = root and re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", git(root, "remote", "get-url", "origin").stdout.strip())
    repo = m and m.group(1)

    def one(m):
        g, url = m.groupdict(), None
        if g["key"]:
            url = links.get(g["key"], JIRA if g["key"].isalpha() and g["key"] not in NOT_JIRA else "").format(key=g["key"], n=g["n"])
        elif g["kind"] and (url := links.get("PR") or repo and f"https://github.com/{repo}/{'issues' if g['kind'][0] in 'Ii' else 'pull'}/{{n}}"):
            found.append(m[0])
            return f"{g['kind']} " + re.sub(r"#?(\d+)", lambda k: f"[{k[0]}]({url.format(n=k[1])})", g["nums"])
        elif g["repo"]:
            url = f"https://github.com/{g['repo']}/issues/{g['rn']}"
        elif g["sha"] and repo and not git(root, "cat-file", "-e", g["sha"] + "^{commit}").returncode:
            url = f"https://github.com/{repo}/commit/{g['sha']}"
        found.extend([m[0]] * bool(url or g["kind"] or g["sha"]))
        missing.extend([m[0]] * bool(not url and (g["kind"] or g["sha"])))
        return f"[{m[0]}]({url})" if url else m[0]
    return REF.sub(one, text), found, missing


def for_chat(cfg: dict, *texts: str) -> list[str]:
    """An agent's chat post with its links added; refused if a reference in it cannot be linked."""
    out = [linkify(t, cfg.get("links"), cfg.get("root", "")) for t in texts]
    if miss := list(dict.fromkeys(r for _, _, m in out for r in m)):
        raise SystemExit(f"ttp2: not sent: no link for {', '.join(miss)} (a PR or issue number needs its repo, a commit must be in "
                         f"{cfg.get('root')} with a GitHub origin). Write each as a [markdown link](url), or in backticks if it is no reference.")
    return [t for t, _, _ in out]
