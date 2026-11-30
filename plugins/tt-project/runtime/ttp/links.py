# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Clickable links for every ticket, PR/issue, file path and project id a message to the user
names, model-free: the user never has to look a reference up by hand.

linkify(text, cfg, fmt) turns each reference into a link: a configured Jira key KEY-N links to the
Jira base's browse page; owner/repo#N and repo#N (a configured short name) link to the GitHub issue
URL (GitHub forwards a PR); 'PR/pull request/issue #N' links only when the project has exactly one
GitHub repo; a path in the project's repo that exists at the pushed commit links to the GitHub blob
at that commit, one on the project host to the web app's file view. A '#N' after 'task', 'run',
'review' or 'ask' (a list such as 'tasks #N, #M and #K' too) links to the web app's page for it. A
chat message's '#N' ('Re #N', 'msg #N', 'user msg #N') never links: message and task ids overlap. A
bare '#N' links as a task only when no message has that id; one naming nothing stays as written, as
does a '#N' inside a longer token (a branch name, path or URL fragment) or right after a repository
name or GitHub word ('<repo> #N', 'PR #N'). Existing URLs, markdown links, code spans, code
fences and command lines are left alone, so a second pass links nothing twice.
Stored records stay raw; callers linkify only at the outgoing boundary (the listener's line, the
web app's message list and asks, `ttp status`).
"""
from __future__ import annotations

import json
import os
import re
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

MD, TEXT = "md", "text"   # markdown [text](url) for chats, relays and the web app; 'text (url)' elsewhere

# Segments never linkified: code fences, code spans, markdown links, bare URLs, 'word (url)' and
# command lines (a line starting with a shell command, after indentation or a '$ ' prompt). The
# 'word (url)' shape covers what an earlier pass of this same linkifier wrote, so a second pass links
# nothing twice.
COMMANDS = "gh|git|ttp|ssh|sudo|python3?|curl|bash|cd|rm|cp|mv|pytest|make"
PROTECTED = re.compile(
    r"```.*?```|~~~.*?~~~|`[^`\n]*`|\[[^\]]*\]\([^)]*\)|https?://\S+|\S+ \(https?://[^)\s]+\)"
    rf"|^[ \t]*(?:(?:[-*]|\d+\.) )?(?:\$ )?(?:{COMMANDS})\b[^\n]*", re.S | re.M)
# A '#N' is a whole ref only when no word, '-', '/', '=', '@' or '.word' touches it: otherwise it
# is part of a longer token (a branch name, path or URL fragment).
BEFORE = r"(?<![\w/=@-])"
AFTER = r"(?![\w/=@-]|\.\w)"
# owner/repo#N or repo#N.
REF = r"(?<![\w/.-])(?P<rname>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)(?<!\.)#(?P<rnum>\d+)" + AFTER
# '[repo ]PR/pull request/issue [#]N': the repo is the one named before the word, else one named
# earlier in the message, else the project's single GitHub repo. A commit is a hex token after
# 'commit', 'landed as', 'sha' or a version's '('; it links only when the repo has it.
PR_PHRASE = (r"(?:(?P<qname>(?<![\w/.-])[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?(?:/[A-Za-z0-9_.-]+)?)\s+)?(?<![\w])"
             r"(?P<pword>(?i:PRs?|pull(?: requests?)?|issues?))\s*:?\s*(?P<pnum>#?\d+)" + AFTER)
SINGULAR = re.compile(r"(?i:PR|pull request|issue)\s+")
COMMIT = r"(?P<cpre>(?i:\b(?:commit|landed as|sha)\s+)|\b\d+(?:\.\d+)+\s*\()(?P<sha>[0-9a-f]{7,40})(?![\w-])"
REPO_NAMED = re.compile(r"(?<![\w/.-])([\w.-]+/[\w.-]+)(?=#\d|\s+(?i:PRs?|issues?|pull)\b)|github\.com/([\w.-]+/[\w.-]+)")
# A tt-project id: bare '#N', or with its kind word ('task #N', 'run 20240', 'review #N', 'ask #N',
# 'tasks #N, #M and #K': a list's ids share its word). Resolution (cfg's ref_url) decides whether it
# links; 'review' names the review task, 'ask' its message row. 'Re'/'msg'/'message' name a chat
# message and stay plain. Without the '#' a kind word takes only a 3+ digit id: 'run 4 at a time'
# and 'task 2 of 5' are counts.
ID_REF = (r"(?i:(?:\b(?P<ikind>tasks?|runs?|reviews?|asks?|msgs?|messages?|re)\b\s*:?\s*)?" + BEFORE +
          r"#(?P<inum>\d+)" + AFTER + r"(?P<ilist>(?:\s*,\s*(?:and\s+|or\s+)?#\d+" + AFTER
          + r"|\s+(?:and|or|&)\s+#\d+" + AFTER + r")*)"
          r"|\b(?P<kkind>task|run|review)\s+(?P<knum>\d{3,})" + AFTER + r")")
ID_REF_RE = re.compile(ID_REF)
KIND = {"task": "task", "run": "run", "review": "task", "ask": "msg"}
TABLES = {"task": "tasks", "run": "runs", "msg": "messages"}   # where each kind of id lives
PLAIN = ("msg", "msgs", "message", "messages", "re")   # chat message words: never a link (ids overlap tasks')


def _kind(word: str) -> str:
    """The kind a matched word names ('' for a bare id): plural words name their singular."""
    w = word.lower()
    return KIND.get(w) or KIND.get(w[:-1], "") if w else ""


# A path-like token: at least one '/', then an optional :line or :line-line suffix kept in the text.
PATH = r"(?<![\w`~/.-])(?P<p>(?:~|\.{1,2})?/?(?:[\w.+@-]+/)+[\w.+@-]+)(?P<line>:\d+(?:-\d+)?)?"


def _key_alts(cfg: dict) -> str:
    """The configured Jira keys as one escaped alternation, '' when there are none."""
    return "|".join(sorted({re.escape(str(k)) for k in (cfg.get("jira_keys") or []) if str(k).strip()}))


def _ticket_re(cfg: dict) -> str:
    alts = _key_alts(cfg)
    return rf"(?<![A-Za-z0-9])(?P<tkey>{alts})-(?P<tnum>\d+)\b" if alts and cfg.get("jira_base") else ""


def repo_url(owner_repo: str, n: int) -> str:
    return f"https://github.com/{owner_repo}/issues/{n}"


def _fmt(text: str, url: str, fmt: str) -> str:
    return f"[{text}]({url})" if fmt == MD else f"{text} ({url})"


def _repos(cfg: dict) -> dict:
    """links.repos keyed by lowercased short name."""
    return {str(k).lower(): v for k, v in (cfg.get("repos") or {}).items()}


def _is_sha(tok: str) -> bool:
    """Whether hex token `tok` reads as a commit: digits and letters both, so a number or a word is not one."""
    return bool(re.search(r"\d", tok) and re.search(r"[a-f]", tok))


def _is_count(m: re.Match) -> bool:
    """A PR phrase whose number has no '#' reads as a PR only after the singular word ('PR 46'): 'Open PRs: 2' is a count."""
    return not m.group("pnum").startswith("#") and not SINGULAR.fullmatch(m.group(0)[m.start("pword") - m.start():m.start("pnum") - m.start()])


def _own_repo(qn: str, repos: dict, single: str) -> str:
    """The 'owner/repo' the word `qn` before a PR phrase names, '' when it names none."""
    return qn if "/" in qn else repos.get(qn.lower()) or (single if qn and qn.lower() == single.rsplit("/", 1)[-1].lower() else "")


def _unknown_repo(qn: str, repos: dict, single: str) -> bool:
    """Whether `qn` reads as a repo name (it has a '-', '_' or '.') this project does not know:
    the PR is then of that repo, never of one named earlier or the project's own."""
    return bool(qn and re.search(r"[-_.]", qn) and not _own_repo(qn, repos, single))


def _phrase_repo(m: re.Match, text: str, off: int, repos: dict, single: str) -> str:
    """The 'owner/repo' a PR/issue phrase or commit names: its own repo word, else the last repo named
    earlier in `text` (`off`: where `m`'s text starts in it), else the project's single repo."""
    qn = m.groupdict().get("qname") or ""
    if _unknown_repo(qn, repos, single):
        return ""
    earlier = [a or b for a, b in REPO_NAMED.findall(text[:off + m.start()])]
    return _own_repo(qn, repos, single) or (earlier[-1] if earlier else "") or single


def _github_named(cfg: dict, repos: dict):
    """A test of the text before a bare '#N': whether its last word is owner/repo or names a repo
    the project configures, which makes the '#N' a GitHub ref and never one of our ids. A repo the
    project does not configure is not known by name, so its bare '#N' still reads as an id."""
    names = set(repos) | {str(v).rsplit("/", 1)[-1].lower() for v in [*repos.values(), cfg.get("single_repo")] if v}

    def named(before: str) -> bool:
        w = re.search(r"(?<![\w./-])([\w.-]+(?:/[\w.-]+)?)\s+\Z", before[-200:])   # only its tail: one word
        return bool(w and (w.group(1).lower() in names or re.fullmatch(r"[\w.-]+/[\w.-]+", w.group(1))))
    return named


def linkify(text: str, cfg: dict, fmt: str = MD) -> str:
    """`text` with every reference `cfg` can resolve turned into a link of `fmt` shape. Pure: cfg is
    plain values plus `file_url(path) -> url | None` and `is_file(path) -> bool` (a project file even
    when no link exists for it)."""
    ticket = _ticket_re(cfg)
    repos = _repos(cfg)
    single = str(cfg.get("single_repo") or "")
    file_url = cfg.get("file_url")
    ref = cfg.get("ref_url")
    github_named = _github_named(cfg, repos)
    commit_ok = cfg.get("commit_ok")
    off = [0]   # where the slice being scanned starts in `text`, for the repo an earlier mention names

    def id_link(text_: str, n: int, kind: str) -> str:
        url = ref(n, kind) if ref else None
        if url:
            return _fmt(text_, url, fmt)
        return text_   # an id naming nothing, or a chat message's, stays exactly as written

    def one_pr(text_: str, g: dict, repo: str) -> str:
        kind = "issues" if g["pword"].lower().startswith("issue") else "pull"
        return _fmt(text_, f"https://github.com/{repo}/{kind}/{int(g['pnum'].lstrip('#'))}", fmt) if repo else text_

    def one(m: re.Match) -> str:
        g = m.groupdict()   # whichever alternative matched, None for the absent groups
        if g.get("tkey") is not None:
            return _fmt(m.group(0), f"{cfg['jira_base']}/browse/{g['tkey']}-{g['tnum']}", fmt)
        if g.get("rname") is not None:
            owner_repo = m.group("rname") if "/" in m.group("rname") else repos.get(m.group("rname").lower())
            return _fmt(m.group(0), repo_url(owner_repo, int(g["rnum"])), fmt) if owner_repo else m.group(0)
        if g.get("pword") is not None:
            if _is_count(m):
                return m.group(0)
            repo = _phrase_repo(m, text, off[0], repos, single)
            lead = m.group(0)[:m.start("pword") - m.start()]   # a word before 'PR' that names no repo stays plain
            if g.get("qname") and not _own_repo(g["qname"], repos, single):
                return lead + one_pr(m.group(0)[len(lead):], g, repo)
            return one_pr(m.group(0), g, repo)
        if g.get("sha") is not None:   # a commit of the project's own repo: git must know it there
            sha = g["sha"]
            if not (single and commit_ok and _is_sha(sha) and commit_ok(sha)):
                return m.group(0)
            return g["cpre"] + _fmt(sha, f"https://github.com/{single}/commit/{sha}", fmt)
        if g.get("inum") is not None or g.get("knum") is not None:
            word = (g.get("ikind") or g.get("kkind") or "").lower()
            if word in PLAIN:
                return m.group(0)
            ilist = g.get("ilist") or ""
            head = m.group(0)[:len(m.group(0)) - len(ilist)]
            kind = _kind(word)
            if not word and github_named(m.string[:m.start()]):
                return m.group(0)   # '<repo> #N': a GitHub ref, never one of our ids

            def item(x: re.Match) -> str:   # a list id not of its word's kind reads as a bare id,
                url = ref(int(x.group(1)), kind) if ref else None   # as a second pass would read it
                return _fmt(x.group(0), url, fmt) if url else id_link(x.group(0), int(x.group(1)), "")
            return id_link(head, int(g["inum"] or g["knum"]), kind) + re.sub(r"#(\d+)", item, ilist)
        url = file_url(g["p"]) if file_url else None
        return _fmt(m.group(0), url, fmt) if url else m.group(0)

    # One pass, ref before path, so 'owner/repo#N' never reads as a path and a link this pass writes
    # is never re-read.
    scan = re.compile("|".join(x for x in (ticket, REF, PR_PHRASE, COMMIT, ID_REF, PATH) if x))
    parts, last = [], 0
    for guard in PROTECTED.finditer(text):
        off[0] = last
        parts.append(scan.sub(one, text[last:guard.start()]))
        parts.append(guard.group(0))
        last = guard.end()
    off[0] = last
    parts.append(scan.sub(one, text[last:]))
    return "".join(parts)


def problems(text: str, cfg: dict, files: bool = True) -> list[str]:
    """Why `text` leaves a reference unlinked; one line per finding, the reference named. An id
    reference that resolves to no task, run or message is a PR or issue without its repo named:
    the repo is asked for, never guessed."""
    out: list[str] = []
    alts = _key_alts(cfg)
    if not cfg.get("jira_base") and alts:
        for m in re.finditer(r"(?<![A-Za-z0-9])(" + alts + r")-\d+\b", text):
            out.append(f"{m.group(0)}: set links.jira_base to link it")
    repos = _repos(cfg)
    named = _github_named(cfg, repos)
    taken: list[tuple[int, int]] = [m.span() for m in PROTECTED.finditer(text)]   # never linked, never reported
    for m in re.finditer(REF, text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        if "/" not in m.group("rname") and not repos.get(m.group("rname").lower()):
            out.append(f"{m.group(0)} names no configured repo (links.repos)")
        taken.append(m.span())
    for m in re.finditer(PR_PHRASE, text):
        if any(a <= m.start() < b for a, b in taken) or _is_count(m):
            continue
        if not _phrase_repo(m, text, 0, repos, cfg.get("single_repo") or ""):
            out.append(f"{text[m.start('pword'):m.end()]}: name its repo (owner/repo PR N)")
        taken.append(m.span())
    for m in re.finditer(COMMIT, text):
        if any(a <= m.start() < b for a, b in taken) or not cfg.get("commit_ok") or not _is_sha(m.group("sha")):
            continue
        if not cfg.get("single_repo") and cfg["commit_ok"](m.group("sha")):
            out.append(f"commit {m.group('sha')}: the project's repo is unknown (set links.repo)")
    file_url = cfg.get("file_url")
    for m in re.finditer(PATH, text) if files else ():
        if any(a <= m.start() < b for a, b in taken):
            continue
        if cfg.get("is_file") and cfg["is_file"](m.group("p")) and not (file_url and file_url(m.group("p"))):
            out.append(f"project file {m.group('p')} has no link (no web app file view)")
    ref = cfg.get("ref_ok") or cfg.get("ref_url")
    for m in ID_REF_RE.finditer(text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        taken.append(m.span())
        word = (m.group("ikind") or m.group("kkind") or "").lower()
        if word in PLAIN or (not word and named(text[:m.start()])):
            continue   # a chat message id or a GitHub ref is left plain on purpose
        ids = [int(m.group("inum") or m.group("knum"))] + [int(x) for x in re.findall(r"#(\d+)", m.group("ilist") or "")]
        for i, n in enumerate(ids):
            kinds = [_kind(word)] + ([""] if i and word else [])   # a list id may also read as bare
            if not ref or not any(ref(n, k) or (not k and ref(n, "msg")) for k in kinds):
                out.append(f"{m.group(0)}: no task, run or message #{n} of this project; if it is a PR "
                           f"or issue, name its repo")
    return out


# --- wiring: what each project's messages link to -------------------------------------------------

SECRET_RE = re.compile(r"secret|credential|passwd|password|token|\.pem$|\.key$|\.env$|id_rsa|\.p12$|\.pfx$", re.I)
_GIT_CACHE: dict[str, tuple] = {}   # repo root -> ((sha, links.repo), {"files": set, "base": str, "single": str}): the latest only


UNSET = object()   # config(): the caller has not decided a base, so the project's own is used
FORWARDS = "link-forwards.json"   # state file: the checked bases viewers passed to this host
FORWARD_ROWS = 50   # kept entries: a viewer's proof, not a log


def config(p, db=None, base=UNSET) -> dict:
    """The `cfg` linkify() reads, from the project's settings and repo. The git lookups are cached
    for the process; a settings change is picked up on the next start. `base`: the link base the
    caller decided for its viewer ("" for the web app's own pages, None for no web links)."""
    from .push import _git
    links = p.config().get("links") or {}
    repo = _git_cfg(p, links)
    web = _web_base(p, db) if base is UNSET else base
    exists = _exists(p, db)

    def file_url(path: str) -> str | None:
        if (repo and repo["files"] and path in repo["files"] and repo["base"]):
            return repo["base"] + path
        q = readable(p, path)
        if q and web is not None:
            return f"{web}#file={quote(str(q))}"
        return None

    def is_file(path: str) -> bool:
        return bool((repo and path in (repo["files"] or set())) or readable(p, path))

    @lru_cache(maxsize=256)
    def commit_ok(sha: str) -> bool:
        return _git(Path(p.root), "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    return {"jira_base": str(links.get("jira_base") or "").rstrip("/"),
            "jira_keys": [str(k) for k in (links.get("jira_keys") or [])],
            "repos": links.get("repos") or {},
            "single_repo": (repo or {}).get("single") or str(links.get("repo") or ""),
            "file_url": file_url, "is_file": is_file, "ref_ok": exists, "ref_url": _ref_url(web, exists),
            "commit_ok": commit_ok}

def _exists(p, db):
    """Whether id `n` names a record of `kind`; a bare '#N' names a task only when no chat message
    has that id (the two id ranges overlap). `db` is the caller's own connection: p.db belongs to
    the thread that opened it."""
    def one(k: str, n: int) -> bool:
        return bool((db or p.db).one(f"SELECT 1 FROM {TABLES[k]} WHERE id=?", (n,)))

    def exists(n: int, kind: str) -> bool:
        try:
            k = KIND.get(kind, kind)
            return one(k, n) if k else (one("task", n) and not one("msg", n))
        except Exception:   # a db fault never breaks a message
            return False
    return exists


def _ref_url(web, exists):
    """A project id -> its web app page, None when the id names no record (never a guessed page)."""
    if web is None:
        return None   # no page to link to: leave ids as written rather than label every one wrong
    def ref(n: int, kind: str):
        k = KIND.get(kind, kind) or "task"   # a bare '#N' that resolves pages as the task it names
        return f"{web}#{k}={n}" if exists(n, kind) else None
    return ref


def readable(p, path: str) -> Path | None:
    """The file `path` names when it is one the web app's file view may serve: a file git tracks in
    the project's tree, or a run's output under the state's runs folder. Never a credential file,
    the secrets store, the web token or a database, whatever lists it."""
    from . import credguard, project
    from .push import _git
    from .web import token_path
    q = Path(path).expanduser()
    if not q.is_absolute():
        q = Path(p.root) / q
    try:
        q = q.resolve()
        root, runs = Path(p.root).resolve(), (Path(p.state) / "runs").resolve()
        deny = {Path(x).resolve() for x in (*credguard.credential_files(), project.secrets_path(), token_path(p))}
        if not q.is_file() or q in deny or q.suffix == ".db" or SECRET_RE.search(q.name):
            return None
        if q.is_relative_to(runs) and len(q.relative_to(runs).parts) >= 2:
            return q
        if q.is_relative_to(root) and _git(root, "ls-files", "--error-unmatch", "--",
                                           str(q.relative_to(root))).returncode == 0:
            return q
    except (OSError, ValueError):
        pass
    return None


def _web_base(p, db) -> str | None:
    """The web app's address, never its token: a link reaches chats, alerts and `ttp status`, which
    workers read, and the browser already holds the token. None when there is no web app.
    links.web_base is the address the user opens the web app at, when it differs from what the
    web app itself reports."""
    try:
        set_ = str((p.config().get("links") or {}).get("web_base") or "").rstrip("/")
        if set_:
            return f"{set_}/"
        from . import weblink
        return weblink.page(p, db)
    except Exception:
        return None


def _git_cfg(p, links: dict) -> dict | None:
    """The repo's file list at the pushed commit, the blob base for links to it, and the project's
    own GitHub repo, cached per process; None when the project has no git repo or push branch."""
    from .push import _git, targets_tip
    repo = Path(p.root)
    if _git(repo, "rev-parse", "--show-toplevel").returncode != 0:
        return None
    ref = str((p.config().get("delivery") or {}).get("push_branch") or "")
    try:
        tip = targets_tip(repo, ref) if ref else ""   # the pushed commit: only a pushed path has a public blob
    except Exception:
        tip = ""
    sha = _git(repo, "rev-parse", "--verify", "-q", tip).stdout.strip() if tip else ""
    key = (sha, str(links.get("repo") or ""))   # the commit, not the ref name: the push branch moves
    hit = _GIT_CACHE.get(str(repo))
    if not hit or hit[0] != key:
        base = files = single = ""
        if sha:
            out = _git(repo, "ls-tree", "-r", "--name-only", sha)
            files = set(out.stdout.split()) if out.returncode == 0 else set()
            single = _github_repo(p, links)
            base = f"https://github.com/{single}/blob/{sha}/" if single else ""
        hit = _GIT_CACHE[str(repo)] = (key, {"files": files, "base": base, "single": single})
    return hit[1]


def _github_repo(p, links: dict) -> str:
    """The project's own 'owner/repo' from its remotes, else links.repo (the remote may not be
    GitHub itself, e.g. a relay)."""
    from .push import _git
    from .watchers import _REPO_RE
    out = _git(Path(p.root), "remote", "-v")   # "<name>\t<url> (push)" per remote
    for line in out.stdout.split("\n"):
        w = line.split()
        if len(w) == 3 and w[2] == "(push)" and (m := _REPO_RE.search(w[1])):
            return m.group(1)
    return str(links.get("repo") or "")


def show_base(p, db=None, passed: str | None = None) -> str | None:
    """The base a message's web-app links use for a viewer on this machine: the address this
    machine reaches the project's web app at, checked to answer as this project. `passed`: a base
    the viewer's own side checked and sent along (a listener or alert poll forwarded over ssh).
    None when nothing checks out, so the message names its references with no URL: a link is never
    printed for a base that does not answer as this project, and a host never gives its own port
    to a viewer on another machine, where that port is a different app's."""
    from . import weblink
    set_ = str((p.config().get("links") or {}).get("web_base") or "").rstrip("/")
    if set_:
        return f"{set_}/"   # the user's own declared address for this project's web app
    passed = weblink.local_base(passed or "")
    if passed:
        return passed   # the viewer's side checked it; its loopback is not this host's to check
    remote = os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT")
    return None if remote else (weblink.tunnel_base(p.name)
                                or weblink.checked_base(weblink.page(p, db) or "", p.name))


def note_forward(p, chat, base: str, answered_as: str) -> None:
    """Record that a viewer's side checked a link base and passed it here: the chat it listens on,
    the base, the project name the base answered as, and when. Model-free proof the viewer's
    links land in this project's web app, kept in the project's state."""
    from .project import durable_write
    f = p.state / FORWARDS
    try:
        rows = json.loads(f.read_text() or "[]")
        if not isinstance(rows, list):
            raise ValueError
    except (OSError, ValueError):
        rows = []
    rows.append({"chat": chat, "base": base, "project": answered_as, "ts": time.time()})
    try:
        durable_write(f, json.dumps(rows[-FORWARD_ROWS:], indent=1))
    except OSError:
        pass   # a record that cannot be written must not end the listener


def for_user(p, text: str, fmt: str = MD, cfg: dict | None = None, base=UNSET) -> str:
    """One message to the user, linkified (the outgoing boundary callers use). `cfg`: a config()
    the caller built once for many messages, then `base` is its own; `base` otherwise: the link
    base this viewer's side decided, decided here when the caller leaves it unset."""
    try:
        return linkify(text, config(p, base=base) if cfg is None else cfg, fmt)
    except Exception:   # a linkifier fault must never lose a message
        return text


def repair(p, text: str) -> tuple[str, list[str]]:
    """`text` with every PR, issue, commit, ticket and task reference linked (markdown), and what still
    has no link, one line each. A task page link needs `links.web_base`: without it a task id stays as
    written and is linked by the viewer's side (the listener, the web app) with the address it reaches
    the app at, so no link here ever carries a wrong address or the web token. Files with no URL stay text."""
    set_ = str((p.config().get("links") or {}).get("web_base") or "").rstrip("/")
    cfg = config(p, base=f"{set_}/" if set_ else None)
    out = linkify(text, cfg)
    return out, problems(out, cfg, files=False)


def checked(p, text: str, what: str) -> str:
    """`text` repaired for posting as `what`; a reference that cannot be linked rejects it (ValueError
    naming each and the fix). A linker fault never loses a message."""
    try:
        out, bad = repair(p, text)
    except Exception:
        return text
    if bad:
        raise ValueError(f"{what} rejected: every reference to a PR, issue, ticket, commit or task needs a link, "
                         "and these have none:\n- " + "\n- ".join(bad) + "\nName the repo ('owner/repo PR N'), "
                         "give the task as 'task #N', set links.jira_base for a ticket, or drop the reference.")
    return out


def midnight(p) -> float:
    """The start of today in the project's home zone, for the check's message sample."""
    from datetime import datetime
    from . import timefmt
    now = datetime.now(timefmt.zone(p))
    return datetime(now.year, now.month, now.day, tzinfo=timefmt.zone(p)).timestamp()
