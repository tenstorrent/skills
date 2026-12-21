# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""GitHub for machines that hold no GitHub login: their `gh` shim and `ttp2 push` leave requests in a spool folder;
the user's workstation pulls them over ssh, runs them and sends the results back. The lab box never holds a token."""
from __future__ import annotations

import contextlib, hashlib, json, os, re, shutil, subprocess, sys, threading, time, uuid
from urllib.parse import unquote

from . import budget, store

# What the workstation runs for a lab box: reads, and the posts an agent needs. None = any sub-command.
ALLOW = {"pr": {"view", "list", "create", "comment", "edit", "ready", "review", "checks", "diff", "status", "close", "reopen"},
         "issue": {"view", "list", "create", "comment", "edit", "close", "reopen", "status"},
         "run": {"view", "list", "watch", "rerun"}, "repo": {"view", "list"}, "release": {"view", "list"},
         "workflow": {"view", "list", "run"}, "label": {"list", "create"}, "search": None, "status": None, "api": None}


def refused(argv: list[str], stdin: str = "") -> str:
    """Why this gh call is not relayed, or "". The workstation's gh has the user's full rights and a lab agent may have read hostile text:
    no deletes, no local files, no ref or merge writes."""
    if argv[:2] == ["pr", "merge"]:
        return merge_refused(argv)
    if not argv or argv[0] not in ALLOW:
        return "this gh command"
    verbs = ALLOW[argv[0]]
    if verbs is not None and (len(argv) < 2 or argv[1] not in verbs):
        return f"gh {' '.join(argv[:2])}"
    if argv[0] != "api":
        return ""
    methods, writes = set(), False      # every token is read as a flag too: a value cannot hide one from this check
    for a, nxt in zip(argv, argv[1:] + [""]):
        if re.fullmatch(r"-[^-X].+", a):
            return "a short flag joined to its value or to other flags (write each flag and value apart)"
        if a.startswith(("-X", "--method")):
            methods.add(((a[2:].lstrip("=") if a[1] == "X" else a[9:]) or nxt).upper())
        elif a in ("-f", "-F", "--field", "--raw-field") or a.startswith(("--field=", "--raw-field=", "--input")):
            writes = True
            if "=@" in (nxt if a in ("-F", "--field") else a if a.startswith("--field=") else ""):
                return "a field read from a file on the workstation"
            if a.startswith("--input") and a != "--input=-" and (a, nxt) != ("--input", "-"):
                return "--input from a file on the workstation"
    if "DELETE" in methods:
        return "a DELETE"
    if (methods - {"GET"} or writes and not methods) and re.search(        # GitHub reads a path %-decoded
            r"/git/refs|/merges?\b|/branches/|/contents/|/hooks|/keys|/collaborators|/actions/secrets|/transfer|/rulesets|"
            r"\brepos/[^/\s]+/[^/\s]+/?(\s|$)|mutation\b.*(mergePullRequest|mergeBranch|\w+merge\b|\w+refs?\b|"
            r"\w+repository\b|protectionrule|ruleset|commitonbranch)", unquote(" ".join(argv) + " " + stdin), re.I | re.S):
        return "a write to refs, merges, files or repository settings"
    return ""


def merge_refused(argv: list[str]) -> str:
    """`gh pr merge` runs only for a repository the user listed, only of the tested head, never with --admin, --auto or a delete."""
    f = store.home() / "merge-repos"
    listed = {x.split("#")[0].strip().lower() for x in (f.read_text().splitlines() if f.exists() else [])} - {""}
    args, repos, sha = [p for a in argv[2:] for p in (a.split("=", 1) if a.startswith("--") else [a])], set(), ""
    while args:
        a = args.pop(0)
        if a in ("-R", "--repo", "--match-head-commit") and args:
            repos, sha = (repos, args.pop(0)) if a == "--match-head-commit" else (repos | {args.pop(0).lower()}, sha)
        elif m := re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/\d+", a):
            repos.add(m[1].lower())
        elif not (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", a) or a in ("--squash", "-s", "--merge", "-m", "--rebase", "-r")):
            return f"gh pr merge {a}"
    if not repos or not repos <= listed:
        return (f"gh pr merge in {', '.join(sorted(repos)) or 'a repository not named with -R'}: not on the user's list. "
                f"The user adds a repository on the workstation, one owner/repo per line: echo owner/repo >> {f}")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return "gh pr merge without --match-head-commit <full sha of the head that was tested>"
    return ""


SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/ttp2-%C", "-o", "ControlPersist=600"]


def spool():
    d = store.home() / "gh-spool"
    for sub in ("req", "res", "taken"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return d


def logged_in(gh: str | None) -> bool:
    return bool(gh) and subprocess.run([gh, "auth", "status"], capture_output=True).returncode == 0


def request(kind: str, payload: dict, wait_s: int = 180) -> tuple[int, str, str]:
    """Lab side: ask the workstation to run something. Returns (code, stdout, stderr)."""
    d, rid = spool(), uuid.uuid4().hex
    store.write_json(d / "req" / f"{rid}.json", {"id": rid, "kind": kind, "ts": store.now(), **payload})
    t0 = store.now()
    while store.now() - t0 < wait_s:
        if res := store.read_json(d / "res" / f"{rid}.json"):
            os.unlink(d / "res" / f"{rid}.json")
            return res["code"], res.get("out", ""), res.get("err", "")
        time.sleep(0.5)
    for sub in ("req", "taken"):
        (d / sub / f"{rid}.json").unlink(missing_ok=True)
    return 75, "", (f"ttp2: no GitHub relay answered in {wait_s} s (this machine has no gh login; the user's "
                    "workstation runs gh for it and may be asleep). Nothing was sent. Go on with other work and "
                    "retry later: ttp2 wait --minutes 20 --note 'GitHub relay'\n")


def cmd_spool(a) -> None:
    """Workstation calls these over ssh. Never an agent: `budget` carries the cap."""
    if os.environ.get("TTP2_WHO"):
        raise SystemExit("ttp2: gh-spool is the relay's, not an agent's")
    d = spool()
    if a.op == "pull":
        out = []
        for p in sorted((d / "req").glob("*.json")):
            if r := store.read_json(p):
                os.replace(p, d / "taken" / p.name)
                out.append(r)
        print(json.dumps(out))
    elif a.op == "budget":
        print(json.dumps(budget.exchange(json.loads(sys.stdin.read()))))
    else:
        res = json.loads(sys.stdin.read())
        store.write_json(d / "res" / f"{res['id']}.json", res)
        (d / "taken" / f"{res['id']}.json").unlink(missing_ok=True)


def serve_one(host: str, req: dict, gh: str) -> dict:
    """Workstation side: run one request with the local login."""
    if req["kind"] == "gh":
        argv = req["argv"]
        if why := refused(argv, req.get("stdin") or ""):
            return {"code": 2, "err": f"ttp2 relay: not relayed to the workstation: {why}\n"}
        (empty := store.home() / "relay-cwd").mkdir(parents=True, exist_ok=True)   # no checkout: no local files or repo
        r = subprocess.run([gh, *argv], input=req.get("stdin") or "", capture_output=True, text=True, timeout=150, cwd=empty)
        return {"code": r.returncode, "out": r.stdout, "err": r.stderr}
    if req["kind"] == "push":
        branch, url, path, force = req["branch"], req["url"], req["path"], []
        if (branch in ("main", "master") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch)
                or not url.startswith(("https://github.com/", "git@github.com:")) or not path.startswith("/")):
            return {"code": 2, "err": "ttp2 relay: only branches other than main/master are pushed, and only to GitHub\n"}
        if req.get("force"):
            if not re.fullmatch(r"[0-9a-f]{40}", req.get("expect") or ""):
                return {"code": 2, "err": "ttp2 relay: a forced push needs the commit this machine last saw on the "
                                          "remote branch; run `git fetch` there first\n"}
            force = [f"--force-with-lease=refs/heads/{branch}:{req['expect']}"]
        name = re.sub(r"^(https://github\.com/|git@github\.com:)|\.git$", "", url).lower()    # one copy per repository,
        repo = store.home() / "relay-git" / hashlib.sha1(name.encode()).hexdigest()[:16]      # however its URL is spelt
        with _push_lock:                            # pushes share these copies: one at a time
            subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)            # harmless when it exists
            for junk in (repo / "objects" / "pack").glob("tmp_pack_*"):    # left by a fetch that timed out
                if store.now() - junk.stat().st_mtime > 900:
                    junk.unlink(missing_ok=True)
            # The link to the box can be slow and the history large: first take what GitHub already has from GitHub (the branch, the
            # branches the box builds on, the default branch), so only new commits come from the box. Best effort: a new branch has no ref.
            bases = [b for b in req.get("bases") or [] if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", b)][:3]
            for ref, to in [(f"refs/heads/{b}", f"refs/ttp2/github/{b}") for b in [branch, *bases]] + \
                           [("HEAD", "refs/ttp2/github/HEAD")]:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    subprocess.run(["git", "-C", str(repo), "fetch", "-q", "--no-tags", url, f"+{ref}:{to}"], capture_output=True, text=True, timeout=1800)
            try:
                f = subprocess.run(["git", "-C", str(repo), "fetch", "-q", "--no-tags", f"{host}:{path}",
                                    f"+{branch}:refs/heads/{branch}"], capture_output=True, text=True, timeout=600)
            except subprocess.TimeoutExpired:
                return {"code": 75, "err": f"ttp2 relay: copying {branch} from {host} did not finish in 600 s. What "
                                           "was copied is kept, so a retry goes on from there: run ttp2 push again.\n"}
            if f.returncode != 0:
                return {"code": f.returncode, "err": f"fetch from {host} failed: {f.stderr[-500:]}"}
            p = subprocess.run(["git", "-C", str(repo), "push", *force, url,
                                f"refs/heads/{branch}:refs/heads/{branch}"], capture_output=True, text=True, timeout=600)
            return {"code": p.returncode, "out": p.stdout, "err": p.stderr[-2000:]}
    return {"code": 2, "err": f"ttp2 relay: unknown request kind {req['kind']}\n"}


def answer(host: str, req: dict, gh: str) -> None:
    try:
        res = serve_one(host, req, gh)
    except Exception as e:      # a bad request must not stop the relay
        res = {"code": 1, "err": f"ttp2 relay: {type(e).__name__}: {e}\n"}
    subprocess.run(SSH + [host, "$HOME/.tt-project2/bin/ttp2 gh-spool put"], input=json.dumps({"id": req["id"], **res}), text=True, timeout=60)


def relay_loop(host: str) -> None:
    gh, back, synced = shutil.which("gh"), 5.0, 0.0
    while True:
        try:
            if time.time() - synced > 60:       # the day's spend, both ways: one cap for all projects on every machine
                synced = time.time()
                r = subprocess.run(SSH + [host, "$HOME/.tt-project2/bin/ttp2 gh-spool budget"], input=json.dumps(budget.exchange({})),
                                   capture_output=True, text=True, timeout=60)
                if r.returncode == 0:
                    budget.exchange(json.loads(r.stdout))
            r = subprocess.run(SSH + [host, "$HOME/.tt-project2/bin/ttp2 gh-spool pull"], capture_output=True, text=True, timeout=60)
            reqs = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else []
            back = (1.0 if reqs else 5.0) if r.returncode == 0 else min(back * 2, 120)
            for req in reqs:
                if req.get("kind") == "push":       # can take minutes: gh calls must not wait behind it
                    threading.Thread(target=answer, args=(host, req, gh), daemon=True).start()
                else:
                    answer(host, req, gh)
        except Exception:
            back = min(back * 2, 120)
        time.sleep(back)


_serving: set = set()
_push_lock = threading.Lock()


def start_threads() -> None:
    """On a machine with a gh login, serve every other machine that holds one of our projects."""
    hosts = {e["host"] for e in store.projects().values() if e.get("host") and e["host"] != store.host()} - _serving
    if hosts and logged_in(shutil.which("gh")):
        for h in sorted(hosts):
            _serving.add(h)
            threading.Thread(target=relay_loop, args=(h,), daemon=True).start()
