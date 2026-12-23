# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Every reference in chat is a link: bare Jira keys, PR/issue numbers, commit hashes and this host's paths get one, or the post is
refused (user #114, #117). The user's side copies the files a chat names (fetch); its chat sessions get a Stop hook (hooks/check_links.py)."""
from __future__ import annotations

import hashlib, os, re, subprocess

JIRA = "https://tenstorrent.atlassian.net/browse/{key}-{n}"
NOT_JIRA = {"UTF", "SHA", "ISO", "CVE", "RFC", "GPT", "GLM", "DDR", "GDDR", "LPDDR", "PCIE", "BF", "FP"}   # no ticket; a key with digits needs `links`
KEEP = r"```[\s\S]*?```|`[^`\n]*`|\[[^\]\n]*\]\([^)\s]*\)|<?https?://[^\s>)]*"            # code spans, links and URLs stay as they are
REF = re.compile(KEEP + r"|(?<![\w/.-])(?P<key>[A-Z][A-Z0-9]+)-(?P<n>\d+)\b(?![.-]\w)"
                 r"|\b(?P<kind>PRs?(?= #?\d)|[Pp]ulls?(?= #)|[Ii]ssues?(?= #)) (?P<nums>#?\d+(?:(?:, | and | or )#?\d+)*)\b"
                 r"|(?<![\w/.-])(?P<repo>[\w.-]+/[\w.-]+)#(?P<rn>\d+)\b|(?<![\w/.:-])(?P<sha>(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40})\b")
HOSTPATH = re.compile(r"\[([^\]\n]*)\]\((/[^)\s]+)\)|`(/[^`\s]+)`|(?<![\w/.:~-])(/[\w.-]+(?:/[\w.-]+)+)")    # a link to, code span or bare path
# one thing that has a link (user #117), not kinds of things (lead #124); the group is case-blind, so "pr 23" counts too
KIND = r"(?:table|report|log|result|plot|chart|dashboard|page|doc|write-?up|sheet|PR|pull request|issue|ticket|commit|thread)"
NAMED = re.compile(rf"(?i:\b(?:the|this|that|these|those|its|our|my|your|their)\s+(?:{KIND}s?\b|"
                   rf"(?:(?!(?:an?|any|every|each|no)\s)\S+\s+){{1,4}}{KIND}\b(?!s))|(?<![\w./-])(?:PRs?|pull requests?) #?\d)")
PATH = re.compile(KEEP + r"|(?<![\w/.:~-])(?P<p>(?:~|\.\.?)/[\w.-]+(?:/[\w.-]+)*|/[\w.-]+(?:/[\w.-]+)+|[\w.-]+(?:/[\w.-]+)+\.[A-Za-z]\w{0,4}\b)")
ASK = re.compile(r"\b(?:asks?|questions?) (?:no\.? ?)?#\d+(?:(?:, | and | or |, and )#\d+)*\b|\bask \d+(?= (?:is|was|has|about|stays)\b|[.,:;)]|$)", re.I | re.M)


def plain(text: str) -> str:
    return re.sub(r"\[([^\]\n]*)\]\([^)\s]*\)", r"\1", text)       # a link's words without its address


def git(root: str, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True)


def linkify(text: str, links: dict | None = None, root: str = "") -> tuple[str, list, list]:
    """(text with links added, every bare reference found, those it could not link)."""
    links, found, missing = links or {}, [], []
    m = root and re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", git(root, "remote", "get-url", "origin").stdout.strip())
    repo = m and m.group(1)

    def one(m):
        g, url = m.groupdict(), None
        if (h := re.fullmatch(r"`([0-9a-f]{7,40})`", m[0])) and repo and not git(root, "cat-file", "-e", h[1] + "^{commit}").returncode:
            return f"[{h[1]}](https://github.com/{repo}/commit/{h[1]})"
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


def paths(text: str, gone: list) -> str:
    """This host's files named in a post become links (the user's side copies them); a bare path not here goes to `gone`."""
    def one(m):
        span = m[0][1:-1] if re.fullmatch(r"`/[^`\s]+`", m[0]) else None
        if not (p := m["p"] or span):
            return m[0]
        if os.path.isfile(full := os.path.abspath(os.path.expanduser(p))):
            return f"[{os.path.basename(full)}]({full})"
        gone.extend([p] * (not span and not os.path.isdir(full)))   # in backticks and not here: on another machine, it stays
        return p if os.path.isdir(full) else m[0]                   # a folder has no link
    return PATH.sub(one, text)


def unlinked(text: str) -> list[str]:
    """Clauses naming a table, report, PR or the like with no link in them, and commits or paths left in backticks."""
    body = re.sub(r"```[\s\S]*?```|(?<!\w)\"[^\"\n]*\"|“[^”\n]*”", "", text)        # code blocks and quotes are no reference
    return [c.strip(" .")[:80] for c in re.split(r"[;:,]\s|\.\s|\s(?:and|or)\s|\n", body)
            if NAMED.search(re.sub(r"`[^`]*`", "", c)) and not re.search(r"\]\(|https?://", c)] + re.findall(r"`(?:[0-9a-f]{7,40}|/[^`\s]+)`", body)


def for_chat(cfg: dict, *texts: str, who: str = "") -> list[str]:
    """An agent's chat post with its links added; refused if a reference or path in it cannot be linked, and once if it still names
    something with no link (the same text sent again goes: the agent looked, and those have none)."""
    from . import store
    gone: list = []
    out = [linkify(paths(t, gone), cfg.get("links"), cfg.get("root", "")) for t in texts]
    if miss := list(dict.fromkeys(r for _, _, m in out for r in m)) + gone:
        raise SystemExit(f"ttp2: not sent: no link for {', '.join(miss)} (a PR or issue number needs its repo, a commit must be in "
                         f"{cfg.get('root')} with a GitHub origin, a file must be on this host: give its absolute path). Write each as a "
                         "[markdown link](url), or in backticks if it is no reference or lives on another machine.")
    sent, key = store.home() / "links-refused.json", hashlib.sha1("".join(texts).encode()).hexdigest()
    if (bare := unlinked("\n".join(t for t, _, _ in out))) and (store.read_json(sent, {}) or {}).get(who) != key:
        store.write_json(sent, {**(store.read_json(sent, {}) or {}), who: key})
        raise SystemExit(f"ttp2: not sent: these name something with no link: {' | '.join(bare)}. Every table, report, log, result, PR, "
                         "ticket, commit, file, page or thread you name gets its link on every mention (a file on this host: its absolute path). "
                         "If one truly has none, send the same text again and it goes.")
    return [t for t, _, _ in out]


def fetch(text: str, host: str, into, again: bool = True) -> str:
    """On the user's side: each far-side file a chat line names is copied to `into` and linked there, or the line says why not."""
    def one(m):
        if not re.fullmatch(r"(/[\w.-]+)+", path := m[2] or m[3] or m[4]) or "/../" in path + "/":
            return m[0]                         # chat text names it: no shell character or parent step reaches either side
        if again or not (dest := into / path.lstrip("/")).is_file():
            (dest := into / path.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
            try:
                r = subprocess.run(["rsync", "-t", "--max-size=200m", f"{host}:{path}" if host else path, f"{dest.parent}/"],
                                   capture_output=True, text=True, timeout=120)
                why = (r.stderr.strip().splitlines() or ["rsync failed"])[-1][:120] if r.returncode else "" if dest.is_file() else "a folder, or gone"
            except subprocess.TimeoutExpired:
                why = "took over 120 s"
            if why:
                return f"{m[0]} (not copied from {host}: {why})"
        return f"[{m[1] or os.path.basename(path)}](file://{dest})"
    return HOSTPATH.sub(one, text)
