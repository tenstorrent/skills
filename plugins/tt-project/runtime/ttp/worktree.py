# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Isolated workspaces for code tasks: one git worktree and branch per task, under the project's
ignored folder, so parallel workers never share a working tree with each other or the user."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import gitcache, gitmemo, repoid
from .db import TERMINAL_TASK_STATES, continues_id
from .project import Project, durable_write

GIT_TIMEOUT_S = 120   # a git call's default time limit
GIT_TIMEOUT_MAX_S = 900   # the ceiling git_timeout scales a limit up to under load
GIT_SLOW_TIMEOUT_S = 300   # whole-tree git reads: status, ls-files, ignored lists
GIT_STEP_TIMEOUT_S = 60   # a single restore or check step
GIT_QUICK_TIMEOUT_S = 30   # lock, unlock and the cheap state reads
MINUTE_S = 60
HOUR_S = 3600
DAY_S = 86400
BYTES_PER_MB = 1e6
PRIVATE_FILE_MODE = 0o600
LINEAGE_DEPTH = 6   # lineage: how many continues-links back it follows
STALE_NAME_TRIES = 1000   # _clear_partial: stamped names tried for a moved-aside folder
SMALL_LOG_FILES = 200   # _small_logs: the most log files one worktree lists


def _git(cwd: Path, *args: str, check: bool = True, timeout: float = GIT_TIMEOUT_S, env: dict | None = None) -> str:
    t = gitmemo.timeout(timeout, args)
    run = lambda: gitmemo.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,   # noqa: E731
                              timeout=t, env=env)
    if env is not None:
        out = run()
    elif repoid.identity(args):
        out = repoid.read(cwd, args, run)
    else:   # gitcache keeps `remote` and `remote get-url` answers
        out = gitcache.run(cwd, args, run, t) if args[:1] == ("remote",) else run()
    if check and out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip()[:300]}")
    return out.stdout.strip()


def _has_git_entry(path: Path, file: bool = False) -> bool:
    """Whether `path` has a .git entry (a file, with `file`); False when its parent folder cannot be read."""
    try:
        return (path / ".git").is_file() if file else (path / ".git").exists()
    except OSError:
        return False


def is_git(path: Path) -> bool:
    try:
        return _git(path, "rev-parse", "--is-inside-work-tree", check=False) == "true"
    except (OSError, subprocess.SubprocessError):
        return False


def unbare_root(p: Project) -> bool:
    """Heal a project root whose own .git directory says `core.bare = true` (written by something outside
    the harness): git then sees no work tree there, is_git is False, and code tasks would start in the root
    with no worktree and lose their branch record. Sets it back to false; True when it healed the root."""
    root = Path(p.root)
    try:
        if not (root / ".git").is_dir() or is_git(root) \
                or _git(root, "config", "--local", "--get", "core.bare", check=False) != "true":
            return False
        _git(root, "config", "--local", "core.bare", "false")
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False
    return is_git(root)


def worktree_branch(p: Project, task: dict) -> str:
    """The branch task `task`'s own worktree is on now, when that is a ttp/t<id>-* branch of this task
    (a worker may rename its branch inside the worktree), else "" (no worktree, detached, or not its own)."""
    path = p.worktrees / f"t{task['id']}"
    try:
        if not path.is_dir():
            return ""
        there = _git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return there if there.startswith(f"ttp/t{task['id']}-") else ""


def local_change(p: Project, ch: dict) -> str:
    """The local branch of the project's own git holding change `ch` ({"branch", "head"}, as a hand-off's
    top-level fields name it): its branch when that is a local branch and its head is a commit here, else
    a local branch containing that head (one of the task's own first), else "" (not in this project's git)."""
    root, head, name = Path(p.root), (ch.get("head") or "").strip(), (ch.get("branch") or "").strip()
    try:
        if not head or not _git(root, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}", check=False):
            return ""
        if name and _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False):
            return name
        have = _git(root, "for-each-ref", "--contains", head, "--format=%(refname:short)", "refs/heads/",
                    check=False).splitlines()
    except (OSError, subprocess.SubprocessError):
        return ""
    return next((b for b in have if b == name), next(iter(have), ""))


def git_dirs(path: Path) -> list[str]:
    """The git metadata a commit in `path` writes: the worktree's own gitdir (its index, HEAD and
    locks, under <common>/worktrees/<name>) and the shared .git directory, in that order, without
    duplicates. Codex's sandbox makes the gitdir a worktree's `.git` file points to read-only, even
    inside a writable common directory, so a worker must be granted it by name."""
    try:
        out = _git(path, "rev-parse", "--git-dir", "--git-common-dir", check=False).splitlines()
    except (OSError, subprocess.SubprocessError):
        return []
    found = [(Path(path) / line).resolve() for line in out[:2] if line]
    return list(dict.fromkeys(str(d) for d in found if d.is_dir()))


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "task"


def shared_branches(p: Project) -> list[str]:
    """`worktree.shared_branches`: more branches many tasks start from, which none claims alone."""
    v = (p.config().get("worktree") or {}).get("shared_branches") or []
    return [str(x).strip() for x in (v if isinstance(v, list) else [v]) if str(x).strip()]


def _has(p: Project, ref: str) -> bool:
    return bool(_git(p.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False))


def base_ref(p: Project) -> str:
    """Where code tasks branch from, the first of: `delivery.base_ref` as set; the project's working
    branch, `delivery.push_branch`, as origin/<name> when the remote has it (a local branch of that name may be behind; ensure()
    fetches first), else the local name; the remote's default branch (origin/HEAD); the
    checked-out branch, never a detached HEAD or a branch the root was moved to (root_base)."""
    return named_base(p) or root_base(p)


ROOT_HOME_KEY = "root_home"   # kv: the branch the daemon last saw the project root's checkout on, no alert open
CHECKOUT_TASK_RE = re.compile(r"ttp/(?:harness-)?t(\d+)(?:-.*)?")   # a task's own branch, as ensure() names it


def is_task_branch(name: str) -> bool:
    """Whether `name` is a task's own branch (ttp/t<id>-..., ttp/harness-t<id>): never where a checkout belongs."""
    return bool(CHECKOUT_TASK_RE.fullmatch(str(name or "")))


def root_branch(p: Project) -> str:
    """The branch the project root's checkout belongs on, the first of: `worktree.root_branch` as set;
    the named base's branch (`delivery.base_ref`, else the push branch) when it exists here; the one the
    daemon last saw it on with no root alert open (ROOT_HOME_KEY), never a task's branch; "" when none."""
    w = p.config().get("worktree") or {}
    if str(w.get("root_branch") or "").strip():
        return str(w["root_branch"]).strip()
    base = named_base(p).removeprefix("origin/")
    if base and not is_task_branch(base) and _has(p, f"refs/heads/{base}"):
        return base
    try:
        seen = str(p.db.kv(ROOT_HOME_KEY, "") or "")
    except Exception:
        seen = ""
    return "" if is_task_branch(seen) else seen


def root_base(p: Project) -> str:
    """base_ref's last fallback: the root's checked-out branch, unless the root is detached or on
    another branch than root_branch; then root_branch when it exists, else "" (resolve_base refuses:
    no worktree is branched from a HEAD a task moved the root to)."""
    cur = _git(p.root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    home = root_branch(p)
    if home and cur != home and _has(p, f"refs/heads/{home}"):
        return home
    return cur


def named_base(p: Project) -> str:
    """base_ref without its last fallback (the checked-out branch): "" when nothing names a base."""
    d = p.config().get("delivery") or {}
    if d.get("base_ref"):
        return d["base_ref"]
    ref = str(d.get("push_branch") or "").strip()
    for cand in (f"origin/{ref}", ref) if ref else ():
        if _has(p, cand):
            return cand
    return _git(p.root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False)


def git_timeout(p: Project, scale: float = 1.0) -> float:
    """The timeout for the git commands that make a task's workspace: `worktree.git_timeout_s`
    (default 120 s) scaled by the host's load per CPU when above 1 (a loaded host checks out
    slower) and by `scale` (a later attempt waits longer), at most `worktree.git_timeout_max_s`
    (default 900 s)."""
    w = p.config().get("worktree") or {}
    base = float(w.get("git_timeout_s") or GIT_TIMEOUT_S)
    try:
        load = os.getloadavg()[0] / (os.cpu_count() or 1)
    except (OSError, AttributeError):
        load = 0.0
    return min(float(w.get("git_timeout_max_s") or GIT_TIMEOUT_MAX_S), base * max(1.0, load) * scale)


def _worktree_records(p: Project, repo: Path | None = None) -> dict[str, dict]:
    """Path -> `git worktree list --porcelain`'s record of each worktree of the repository (`repo`,
    default the project's) ({"path", "head", "branch" ("" when detached), "locked": its reason ("" when it has
    none) or None, "prunable": bool}). Raises when git fails or times out: an unknown record is no missing one."""
    out: dict[str, dict] = {}
    rec: dict | None = None
    for line in _git(repo or p.root, "worktree", "list", "--porcelain", timeout=git_timeout(p)).splitlines() + [""]:
        key, _, val = line.partition(" ")
        if key == "worktree":
            rec = {"path": val, "head": "", "branch": "", "locked": None, "prunable": False}
        elif rec is not None and key == "HEAD":
            rec["head"] = val
        elif rec is not None and key == "branch":
            rec["branch"] = val.removeprefix("refs/heads/")
        elif rec is not None and key == "locked":
            rec["locked"] = val
        elif rec is not None and key == "prunable":
            rec["prunable"] = True
        elif not line and rec is not None:
            out[rec["path"]] = rec
            rec = None
    return out


def _record_of(records: dict[str, dict], path: Path) -> dict | None:
    want = str(path.resolve()) if path.exists() else str(path)
    return records.get(want) or records.get(str(path))


def _registered(p: Project, path: Path, repo: Path | None = None) -> dict | None:
    """git's record of the worktree at `path` (see _worktree_records), or None when git has none there."""
    return _record_of(_worktree_records(p, repo), path)


def _is_whole(p: Project, path: Path, rec: dict, branch: str) -> bool:
    """Whether the registered worktree at `path` (`rec`, from _registered) is whole and can be reused
    (True), or positively half-made, so removing it loses nothing (False): locked "initializing" by a
    `git worktree add` that never finished its checkout (no `.git` file, no index or no HEAD), so no
    task ever ran in it. Anything else is kept: a worktree with an index stays whatever it holds (a
    whole one left locked "initializing" is unlocked), an unlocked one is never removed. Raises,
    touching nothing, when a check fails or times out, or the worktree is on another branch."""
    adding = (rec["locked"] or "").startswith("initializing")
    try:
        if not (path / ".git").is_file():
            if adding:
                return False
            raise RuntimeError("it has no .git file")
        t = git_timeout(p)
        top, index = _git(path, "rev-parse", "--show-toplevel", "--git-path", "index", timeout=t).splitlines()[:2]
        if Path(top).resolve() != path.resolve():
            raise RuntimeError(f"git finds {top} there")
        if adding and not (path / index).exists():
            return False
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
                             capture_output=True, text=True, timeout=t)
        if out.returncode != 0 or not out.stdout.strip():
            if adding and out.returncode == 1 and not out.stderr.strip():
                return False
            raise RuntimeError(f"its HEAD does not resolve {out.stderr.strip()[:200]}")
        if rec["branch"] and rec["branch"] != branch:
            raise RuntimeError(f"it is on branch {rec['branch']}, not {branch}")
        if adding:
            _git(p.root, "worktree", "unlock", str(path), timeout=t)
        return True
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"worktree {path} left as it is: {e}") from e


STALE_PREFIX = ".stale-"   # worktrees/.stale-<UTC time>/<name>: a folder _clear_partial moved aside


def _clear_partial(p: Project, path: Path, rec: dict | None, repo: Path | None = None,
                   task: dict | None = None) -> None:
    """Remove what an unfinished `git worktree add` left at `path` so it can be made again: a half-made
    registered worktree (`rec`, which _is_whole found half-made), or git's record of one whose directory is
    gone. A directory git does not know holding more than a `.git` file is never deleted: it is not
    ours (a copy restored from another host, say). It moves aside to <parent>/.stale-<UTC time>/<name>
    and a worktree_recovered event says where. `repo`: the repository it belongs to (default the
    project's); `task`: the task whose worktree this is, for the event."""
    repo = repo or p.root
    if rec and not rec["prunable"]:
        _git(repo, "worktree", "remove", "--force", "--force", str(path), check=False, timeout=git_timeout(p))
    _git(repo, "worktree", "prune", check=False, timeout=git_timeout(p))
    if path.is_dir() and not _registered(p, path, repo):
        if any(c.name != ".git" for c in path.iterdir()):
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            dest = next(d for n in range(STALE_NAME_TRIES) if not (d := path.parent / f"{STALE_PREFIX}{stamp}"
                                                       f"{f'-{n}' if n else ''}" / path.name).exists())
            dest.parent.mkdir(parents=True, exist_ok=True)
            path.rename(dest)
            p.db.x("INSERT INTO events(ts,source,kind,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?)",
                   (time.time(), "daemon", RECOVERED_EVENT, "low",
                    f"{path} was a folder git does not know as a worktree: moved aside to {dest}"[:500],
                    json.dumps({"stale": str(dest), "was": str(path)}), "handled", task["id"] if task else None))
            return
        shutil.rmtree(path)


def _reusable(p: Project, path: Path, branch: str) -> tuple[bool, dict | None]:
    """(whether the worktree at `path` is whole, git's record of it); see _is_whole."""
    rec = _registered(p, path)
    if rec and not rec["prunable"] and path.is_dir():
        return _is_whole(p, path, rec, branch), rec
    return False, rec


class WorkspaceStuck(RuntimeError):
    """A workspace ensure cannot make by itself: retrying will not help, so the daemon blocks the task
    at once instead of retrying it."""
    final = True


def dangling_root(p: Project) -> str | None:
    """Why the worktrees folder cannot be made, or None: it is a symlink whose target is gone (the
    project moved hosts or a mount went away), where mkdir(exist_ok=True) fails with a bare
    [Errno 17] File exists."""
    w = p.worktrees
    if not w.is_symlink() or w.exists():
        return None
    try:
        target = os.readlink(w)
    except OSError:
        target = "?"
    return (f"the worktrees folder {w} is a symlink to {target}, which does not exist; create that folder "
            f"or point the link at an existing one")


def _make_root(p: Project) -> None:
    if (why := dangling_root(p)):
        raise WorkspaceStuck(why)
    p.worktrees.mkdir(parents=True, exist_ok=True)


RECOVERED_EVENT = "worktree_recovered"   # the task's event when ensure fixed a worktree on another branch or moved a folder aside


def lineage(p: Project, task: dict, depth: int = LINEAGE_DEPTH) -> dict[int, dict]:
    """The tasks whose work is this task's own, by id: the task, the chain it continues and, where a
    link of that chain is a review, the code task that review reviewed and the chain it continues."""
    from .db import review_subject
    out: dict[int, dict] = {}
    todo = [(task, 0)]
    while todo:
        t, d = todo.pop()
        if not t or t["id"] in out:
            continue
        out[t["id"]] = t
        if d < depth:
            todo += [(p.db.task(i), d + 1) for i in (continues_id(t), review_subject(t) if t["kind"] == "review" else None)
                     if i and i not in out]
    return out


def _owns(p: Project, task: dict, name: str) -> bool:
    """Whether branch `name` is this task's work: the own branch (ttp/t<id>-...) of a task in its
    lineage (the chain it continues, through a review parent to the code task it reviewed), or the
    branch recorded on one of their rows."""
    return any(name.startswith(f"ttp/t{i}-") or t["branch"] == name for i, t in lineage(p, task).items())


def works_on(p: Project, task: dict, name: str, live: list[dict]):
    """The running tasks in `live` that really work on task's branch (its recorded one or `name`): one
    recorded on or delivering onto (pr_branch) it, one whose lineage (continues chain, reviewed task)
    holds the task, or one whose run works in a worktree of that branch or the task's own. A task whose
    spec only mentions the task or its branch does not (unlike needers)."""
    branches = {b for b in (task.get("branch"), name) if b}
    paths = {str(p.worktrees / f"t{task['id']}")}
    try:
        paths |= {r["path"] for r in _worktree_records(p).values() if r["branch"] in branches}
    except (RuntimeError, OSError, subprocess.SubprocessError):
        pass
    for t in live:
        if t["id"] == task["id"]:
            continue
        if t.get("branch") in branches or carried_branch(t) in branches or task["id"] in lineage(p, t):
            yield t
            continue
        for r in p.db.q("SELECT dir FROM runs WHERE task=? AND status='running'", (t["id"],)):
            try:
                cwd = json.loads((Path(r["dir"] or "") / "run.json").read_text()).get("cwd")
            except (OSError, ValueError, AttributeError):
                continue
            if cwd and any(cwd == q or cwd.startswith(q.rstrip("/") + "/") for q in paths):
                yield t
                break


def adopt_branch(p: Project, tid: int, name: str, why: str = "") -> str:
    """Bind task `tid` to branch `name`, a reviewed branch its saved work is on, with a
    `branch_adopted` event. Only the task's branch changes: no checkout, delete or rename; the
    delivery target, continues link, holds and checks stay. Raises ValueError, touching nothing, when
    the task is running, a running task works on its branch (works_on) or a push is pending, the branch is missing, checked
    out with uncommitted changes, held by an open task outside the lineage, or its head is neither
    the saved result's head nor built on a lineage branch."""
    from .db import load_result
    task = p.db.task(tid)
    if not task:
        raise ValueError(f"no task {tid}")
    if task["status"] == "cancelled":
        raise ValueError(f"task {tid} is cancelled")
    if task["status"] == "running" or p.db.one("SELECT 1 FROM runs WHERE task=? AND status='running'", (tid,)):
        raise ValueError(f"task {tid} is running; adopt the branch once its run ends")
    live = p.db.q("SELECT * FROM tasks WHERE status='running'")
    user = next(works_on(p, task, name, live), None)
    if user:
        raise ValueError(f"task {user['id']} is running and works on task {tid}'s branch; "
                         f"adopt the branch once it ends")
    if p.db.one("SELECT 1 FROM push_queue WHERE task=? AND status IN ('approved','held','batched')", (tid,)):
        raise ValueError(f"task {tid} has a push pending; adopt the branch once it lands or is dropped")
    t = git_timeout(p)
    head = _git(p.root, "rev-parse", "--verify", "-q", f"refs/heads/{name}^{{commit}}", check=False, timeout=t)
    if not head:
        raise ValueError(f"no branch {name}")
    for r in _worktree_records(p).values():
        if r["branch"] == name and dirty_tracked(Path(r["path"])):
            raise ValueError(f"branch {name} is checked out in {r['path']} with uncommitted changes")
    mine = lineage(p, task)
    other = next((o for o in p.db.q("SELECT * FROM tasks WHERE branch=? AND id!=?", (name, tid))
                  if o["status"] not in TERMINAL_TASK_STATES and o["id"] not in mine), None)
    if other:
        raise ValueError(f"branch {name} belongs to open task {other['id']}, outside task {tid}'s lineage")
    saved = str(load_result(task["result"]).get("head") or "")
    tips = [t2["branch"] for t2 in mine.values() if t2["branch"]] + \
        [r["branch"] for r in _worktree_records(p).values() if any(r["branch"].startswith(f"ttp/t{i}-") for i in mine)]
    try:
        base = resolve_base(p)
    except RuntimeError:
        base = ""
    # A lineage branch still at the base carries no work of the lineage, so it proves nothing.
    built = any(_has(p, b) and is_ancestor(p, b, head) and not (base and is_ancestor(p, b, base))
                for b in dict.fromkeys(tips))
    if not ((saved and head.startswith(saved)) or built):
        raise ValueError(f"branch {name} at {head[:12]} is neither task {tid}'s saved head nor built on its lineage")
    was = task["branch"]
    p.db.update_task(tid, branch=name)
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?)",
           (time.time(), "cli", "branch_adopted", "low", f"task {tid} adopted branch {name} (was {was or 'none'})",
            json.dumps({"was": was, "branch": name, "head": head, "why": why,
                        "by": os.environ.get("TTP_TASK_ID") or "cli"}), "handled", tid))
    return f"task {tid} now works on {name} at {head[:12]} (was {was or 'none'})"


def _existing_refs(p: Project, *refs: str) -> list[str]:
    return [r for r in refs if r and _has(p, r)]


def _stdout_bytes(path: Path, *args: str, timeout: float = GIT_TIMEOUT_S) -> bytes:
    """git's output as bytes: a diff or a file name need not be UTF-8."""
    out = subprocess.run(["git", "-C", str(path), *args], capture_output=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.decode(errors='replace').strip()[:300]}")
    return out.stdout


def _git_paths(path: Path, *args: str, timeout: float = GIT_TIMEOUT_S) -> list[str]:
    """The paths a `-z` git listing names, decoded as the file system does (any bytes survive)."""
    return [e.rstrip("/") for e in (os.fsdecode(b) for b in _stdout_bytes(path, *args, "-z", timeout=timeout).split(b"\0"))
            if e.strip("/")]


def _other_branch(p: Project, task: dict, path: Path, there: str, branch: str) -> str | None:
    """The task's worktree at `path` is on branch `there`, not on `branch` (the task's branch changed
    after its worktree was made). Recovered without a model, never losing work:
    - `there` has commits that neither the base nor `branch` has, and it is this task's own branch or
      the one of the task it continues (_owns): it is adopted as it is; returns `there`.
    - it has none: its untracked, ignored and modified files move to the project's
      worktree-leftovers/<t<id>-date>/ (modified tracked files with a patch, uncommitted.patch), and
      the worktree is removed, so ensure makes it again on `branch`; returns None. The branch stays.
      Ignored build and tool caches (disk.cache_dirs, as clear_caches matches them) do not move: they
      are regenerable and go with the worktree, except hand-off artifacts in them (handoff_artifacts),
      which move. prune_leftovers deletes old leftovers folders.
    Anything else (commits of another task, submodules set up in it, `branch` checked out in another
    worktree) raises WorkspaceStuck, touching nothing. Each recovery is a `worktree_recovered` event."""
    t = git_timeout(p)
    try:
        base = resolve_base(p)
    except RuntimeError:
        base = ""
    ahead = int(_git(p.root, "rev-list", "--count", there, "--not",
                     *_existing_refs(p, base, branch, f"origin/{branch}"), timeout=t) or 0)
    if ahead:
        if not _owns(p, task, there):
            raise WorkspaceStuck(f"worktree {path} left as it is: it is on branch {there}, not {branch}, and "
                                 f"{there} has {ahead} commit(s) of its own that are not this task's")
        _note_recovered(p, task, f"worktree {path} was on branch {there}, not {branch}; {there} has {ahead} commit(s) "
                   f"of this task's own, so the task now works on it", adopted=there, was=branch)
        return there
    why = inspect(path)["why"] or ""
    if why.startswith(("has submodules", "submodule ")):
        raise WorkspaceStuck(f"worktree {path} left as it is: it is on branch {there}, not {branch}, and {why}")
    held = next((r["path"] for r in _worktree_records(p).values()
                 if r["branch"] == branch and Path(r["path"]).resolve() != path.resolve()), None)
    if held:
        raise WorkspaceStuck(f"worktree {path} left as it is: it is on branch {there}, not {branch}, and {branch} "
                             f"is checked out in {held}")
    dest = p.state / LEFTOVERS_DIR / f"t{task['id']}-{time.strftime('%Y%m%d-%H%M%S')}"
    links = set((p.config().get("worktree") or {}).get("link_paths", LINK_PATHS) or [])
    patch = _stdout_bytes(path, "diff", "HEAD", "--binary", timeout=t)
    changed = [e for e in _git_paths(path, "diff", "HEAD", "--name-only", timeout=t) if (path / e).exists()]
    others = ["ls-files", "--others", "--exclude-standard", "--directory"]
    ignored = _git_paths(path, *others, "--ignored", timeout=t)
    caches = _caches(set(ignored), (p.config().get("disk") or {}).get("cache_dirs"))
    # As clear_caches' keep: a cache inside a hand-off artifact moves with it, and an artifact
    # inside a cache moves by itself.
    arts = handoff_artifacts(p, task["id"], path, ignored=set(ignored))
    caches = {c for c in caches if not any(c.startswith(a + "/") for a in arts)}
    held = [a for a in arts if any(a == c or a.startswith(c + "/") for c in caches)]
    loose: list[str] = []
    for e in sorted(dict.fromkeys(_git_paths(path, *others, timeout=t) + changed + held
                                  + [i for i in ignored if i not in caches])):
        # An entry inside a directory that moves already goes with it.
        if not any(e.startswith(d + "/") for d in loose) and not ((path / e).is_symlink() and e in links):
            loose.append(e)
    size = _size(path, loose)
    if patch:
        durable_write(dest / "uncommitted.patch", patch)
    moved = move_leftovers(path, loose, dest)
    _git(p.root, "worktree", "remove", "--force", "--force", str(path), timeout=t)
    _git(p.root, "worktree", "prune", check=False, timeout=t)
    kept = f"; its {moved} uncommitted file(s){' and patch' if patch else ''} moved to {dest}" \
        if moved or patch else "; it held no uncommitted files"
    _note_recovered(p, task, f"worktree {path} was on branch {there} with no commits of its own, not on {branch}: "
               f"made again on {branch}{kept}", leftovers=str(dest) if moved or patch else None,
               moved=loose[:50], bytes=size, caches=sorted(caches)[:50], was=there)
    return None


def _note_recovered(p: Project, task: dict, text: str, **data) -> None:
    # 2000: the text names whole paths (the worker's start note quotes it), under a deep project root too
    p.db.x("INSERT INTO events(ts,source,kind,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?)",
           (time.time(), "daemon", RECOVERED_EVENT, "low", text[:2000], json.dumps(data), "handled", task["id"]))


def recovery_note(p: Project, task: dict) -> str:
    """What ensure did to the task's worktree since its last run started (worktree_recovered events),
    for the worker's start note; "" when nothing."""
    last = p.db.one("SELECT MAX(started) s FROM runs WHERE task=?", (task["id"],))
    rows = p.db.q("SELECT text FROM events WHERE task=? AND kind=? AND ts>? ORDER BY id",
                  (task["id"], RECOVERED_EVENT, float((last["s"] if last else 0) or 0)))
    return "".join(f"Workspace recovered: {r['text']}.\n" for r in rows)


def ensure(p: Project, task: dict) -> tuple[Path, str]:
    """Create (or reuse) the task's worktree. A retried task continues on its own branch. A task
    carrying a branch (`pr_branch:<branch>`) works on that branch when it may (on_carried), else on
    its own branch from that branch's head. A git command that times out (git_timeout) or fails
    because an earlier, timed-out attempt left the branch or worktree behind is recovered here: a
    whole worktree is reused, a positively half-made one removed and made again (_is_whole), up to
    `worktree.create_attempts` (default 2) attempts, each with a longer timeout. A check that fails
    raises and leaves the worktree as it is: an error never counts as half-made. A branch is never
    deleted: one with commits beyond where it would start is checked out as it is; one without is
    reset to that start. A worktree on another branch than the task's is recovered (_other_branch)."""
    carried = on_carried(p, task) if not task.get("branch") else ""
    own = f"ttp/t{task['id']}-{slug(task['title'])}"
    path = p.worktrees / f"t{task['id']}"
    if carried and path.exists() and (_registered(p, path) or {}).get("branch") == own:
        # An earlier attempt, when the carried branch was held elsewhere, made it on the task's own
        # branch and failed before the branch was stored: it stays there.
        carried = ""
    branch = task.get("branch") or carried or own
    rec = _registered(p, path) if path.is_dir() else None
    pushing = path.is_dir() and _pushing_in(p, path.resolve())
    if rec and rec["branch"] and rec["branch"] != branch and not rec["prunable"] \
            and not (rec["locked"] or "").startswith("initializing"):
        _keep_for_push(path, pushing)
        # The task's branch changed after its worktree was made: adopt the worktree's branch, or move
        # its loose files out and make it again (_other_branch).
        branch = _other_branch(p, task, path, rec["branch"], branch) or branch
    attempts = max(1, int((p.config().get("worktree") or {}).get("create_attempts") or 2))
    for n in range(attempts):
        whole, rec = _reusable(p, path, branch)
        if whole:
            if not carried and task.get("kind") != "code" and not pushing:
                _refresh(p, path, git_timeout(p, 1))
            break
        try:
            if path.exists() or rec:
                _keep_for_push(path, pushing)
                _clear_partial(p, path, rec, task=task)
            _create(p, task, path, branch, carried, git_timeout(p, 1 + n / 2))
            break
        except (RuntimeError, subprocess.SubprocessError):
            if n + 1 == attempts:
                if _reusable(p, path, branch)[0]:
                    break
                raise
    prepare(p, path)
    return path, branch


def _keep_for_push(path: Path, pushing: bool) -> None:
    """A detached `ttp push` checks its head in the task's worktree: it is never moved, reset or removed
    under that push. The task's start waits for the push (carry.PushRuns), never counting a failed try."""
    if pushing:
        from .carry import PushRuns
        raise PushRuns(f"a detached `ttp push` still runs in {path}: the workspace is made once it ends")


def _refresh(p: Project, path: Path, timeout: float) -> None:
    """A reused worktree of a non-code task (it only reads) catches up to the current base, after a
    fetch, so a retry never judges what landed from an old tree. Fast-forward only: a worktree with
    changes or commits of its own stays as it is."""
    try:
        _git(p.root, "fetch", "--quiet", "origin", check=False, timeout=timeout)
        start = resolve_base(p)
        if _git(path, "status", "--porcelain", check=False):
            return
        if subprocess.run(["git", "-C", str(path), "merge-base", "--is-ancestor", "HEAD", start],
                          capture_output=True, timeout=timeout).returncode == 0:
            _git(path, "merge", "--ff-only", "--quiet", start, check=False, timeout=timeout, env=checkout_env(p))
    except (RuntimeError, subprocess.SubprocessError):
        pass


def checkout_env(p: Project) -> dict | None:
    """The environment of the git commands that check a task's worktree out: Git LFS files stay
    pointers (GIT_LFS_SKIP_SMUDGE=1), so a checkout never downloads large objects and outlasts its
    timeout; a task that needs them runs `git lfs pull` in its worktree. `worktree.lfs_smudge: true`
    downloads them at checkout. None (git's own environment) then."""
    if (p.config().get("worktree") or {}).get("lfs_smudge"):
        return None
    return {**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"}


def _create(p: Project, task: dict, path: Path, branch: str, carried: str, timeout: float) -> None:
    _make_root(p)
    env = checkout_env(p)
    exists = _git(p.root, "rev-parse", "--verify", "--quiet", branch, check=False)
    if exists and carried:
        _git(p.root, "worktree", "add", str(path), branch, timeout=timeout, env=env)
        # A local copy left behind by the remote's catches up, fast-forward only.
        _git(path, "merge", "--ff-only", "--quiet", f"origin/{branch}", check=False, timeout=timeout, env=env)
        if not fork_point(p.root, task["id"]):   # an earlier attempt's commits are the task's own
            record_fork_point(p.root, task["id"], "HEAD", path)
        return
    if not exists:
        _git(p.root, "fetch", "--quiet", "origin", check=False, timeout=timeout)
    # A rebase starts from the branch it rebases, even when it also continues a review.
    rebase = (delivery_branch(task) or ("", False))[1]
    start = carried_head(p, task) if carried or rebase else None
    started = start if rebase else None
    via = "stacked" if start else ""   # what it starts from, for its fork point (record_fork_point)
    if not start and not carried and (start := continued_head(p, task)):
        via = "continued"
    if not start and (start := carried_head(p, task)):
        via = "stacked"
    if not start and not carried and (start := early_head(p, task)):
        via = "early"
    try:
        start, via = start or resolve_base(p), via or "base"
    except RuntimeError:
        if not exists:
            raise
    if exists and (not start or subprocess.run(["git", "-C", str(p.root), "merge-base", "--is-ancestor", branch,
                                                start], capture_output=True, timeout=timeout).returncode != 0):
        # Commits beyond its start (a retried task's own work): checked out as it is, never reset.
        _git(p.root, "worktree", "add", str(path), branch, timeout=timeout, env=env)
        return
    # New, or left behind with nothing of its own by an attempt that timed out: (re)made at its start.
    # --no-track: never writes .git/config (branch.<name>.remote/merge), so a held config.lock (a
    # sandbox's placeholder, another worktree being made) cannot refuse it; nothing reads that upstream.
    _git(p.root, "worktree", "add", "--no-track", "-B" if exists else "-b", branch, str(path), start,
         timeout=timeout, env=env)
    if via in ("stacked", "base"):
        record_fork_point(p.root, task["id"], "HEAD", path)
    elif via == "continued" and (old := continues_id(task)) and (inherited := fork_point(p.root, old)):
        record_fork_point(p.root, task["id"], inherited)   # the lineage's fork, never the old head
    if started:
        record_rebase_start(p.root, task["id"], started)


# What `git check-ref-format --branch` refuses anywhere in a name: a control character, space, ~ ^ : ? * [ \,
# "..", "@{" or "//". Checked in-process: no git spawn, so no spent tick or transaction deadline refuses it.
_BAD_REF = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//")


def valid_branch(name: str) -> bool:
    """Whether `name` is one valid branch name (git's check-ref-format rules for refs/heads/<name>, as
    `git check-ref-format --branch` prints it back unchanged): never prose, several words, an option-like
    `-x`, main/master or HEAD (a task never carries a protected branch)."""
    if not name or name.startswith(("-", "/")) or name.endswith(("/", ".")) or _BAD_REF.search(name) \
            or name in ("HEAD", "main", "master"):
        return False
    return not any(c.startswith(".") or c.endswith(".lock") for c in name.split("/"))


# A spec line naming the branch a task delivers onto (coordinator: task_add labels it; push: --own
# publishes onto another task's branch only for a task whose spec has one).
# The branch may be quoted, or the whole `pr_branch: <branch>` in backticks: all read the same.
SPEC_PR_BRANCH = re.compile(r"^[ \t]*(?:[-*+][ \t]+|\d+[.)][ \t]+)?(?P<w>`?)pr_branch:[ \t]*(?P<q>[`'\"]?)"
                            r"(?P<branch>[A-Za-z0-9][\w./-]*[\w-])(?P=q)(?P=w)(?=[.,;:]?(?:[ \t]|$))", re.M)


def spec_names_pr_branch(spec: str, branch: str) -> bool:
    """Whether `spec` has a `pr_branch:` line (SPEC_PR_BRANCH) naming `branch`."""
    return any(m.group("branch") == branch for m in SPEC_PR_BRANCH.finditer(spec or ""))


# A task that carries no branch, even one the task it continues carries (push.pr_branch_of): a redo
# of a mislabelled task that lands on the push branch.
NO_PR_BRANCH = "no_pr_branch"


# A task_update appends its spec text after a line `## Update`; a `pr_branch:` line there, or
# `pr_branch: ""` (no own branch), sets the task's branch from then on (recorded_pr_branch).
UPDATE_SECTION = re.compile(r"^## Update\b.*$", re.M)
SPEC_CLEARED_PR_BRANCH = re.compile(r"^[ \t]*(?:[-*+][ \t]+|\d+[.)][ \t]+)?(?P<w>`?)pr_branch:[ \t]*(?:\"\"|''|``)"
                                    r"(?P=w)[ \t]*$", re.M)


def spec_line_branch(text: str) -> str | None:
    """The branch the last `pr_branch:` line of `text` names (SPEC_PR_BRANCH), as written; "" when it
    is `pr_branch: ""` (SPEC_CLEARED_PR_BRANCH); None when `text` has neither."""
    hits = [(m.start(), m.group("branch")) for m in SPEC_PR_BRANCH.finditer(text or "")]
    hits += [(m.start(), "") for m in SPEC_CLEARED_PR_BRANCH.finditer(text or "")]
    return max(hits)[1] if hits else None


def recorded_pr_branch(task: dict) -> str | None:
    """The branch `task` is recorded as delivering onto, as written (callers check valid_branch): the
    latest `pr_branch:` line a task_update appended to its spec (UPDATE_SECTION; `pr_branch: ""`
    clears it), else its `pr_branch:<branch>` label (task_add's, from its original spec's line, or a
    task_update's `pr_branch` or appended line: coordinator keeps the label in step). "" when it carries none (a cleared line, NO_PR_BRANCH); None when
    nothing names one, so push.pr_branch_of looks at the task it continues. Reviews and harness tasks
    (NEVER_OWN_KINDS) go by their labels only: their specs quote other tasks'."""
    try:
        labels = [lb for lb in json.loads(task.get("labels") or "[]") if isinstance(lb, str)]
    except (ValueError, TypeError):
        labels = []
    if task.get("kind") not in NEVER_OWN_KINDS:
        spec = str(task.get("spec") or "")
        latest = None
        for start in (m.end() for m in UPDATE_SECTION.finditer(spec)):
            nxt = UPDATE_SECTION.search(spec, start)
            part = spec[start:nxt.start() if nxt else len(spec)]
            if (named := spec_line_branch(part)) is not None:
                latest = named
        if latest is not None:
            return latest
    if NO_PR_BRANCH in labels:
        return ""
    return next((lb[10:] for lb in labels if lb.startswith("pr_branch:")), None)


def carried_branch(task: dict) -> str:
    """The branch a task delivers onto (recorded_pr_branch), or "" (also when it is not a valid
    branch name: valid_branch)."""
    found = recorded_pr_branch(task) or ""
    return found if valid_branch(found) else ""


def rebased_branch(task: dict) -> str:
    """The branch a task's `rebases:<branch>` label names: it starts from that branch's head on its own
    branch and delivers there (delivery.rebase_replace new_branch, the default) or back onto it under a
    lease (lease), or "": a rebase cannot fast-forward it."""
    try:
        labels = json.loads(task.get("labels") or "[]")
    except (ValueError, TypeError):
        return ""
    found = next((lb[8:] for lb in labels if isinstance(lb, str) and lb.startswith("rebases:")), "")
    return found if valid_branch(found) else ""


def named_branch(task: dict) -> str:
    """The branch `task`'s latest pr_branch record, else its `rebases:` label, names as written, even
    one valid_branch drops (main, master): `ttp push --own` refuses such a task rather than publish its
    own branch in its place."""
    named = recorded_pr_branch(task)
    if named is not None:
        return named
    try:
        labels = json.loads(task.get("labels") or "[]")
    except (ValueError, TypeError):
        return ""
    return next((lb[8:] for lb in labels if isinstance(lb, str) and lb.startswith("rebases:")), "")


REBASE_START_REF = "refs/ttp/rebase-start/t"   # + task id: the tip of the branch a rebase task started from


def record_rebase_start(repo: Path, task_id: int, sha: str) -> None:
    """Record `sha`, the tip of the branch a `rebases:` task was built on, as where its rebase
    started (REBASE_START_REF): `ttp push --own` replaces that branch only when every commit it has
    beyond this start is in the rebased HEAD (push.publish), so work pushed to it since is never lost."""
    _git(repo, "update-ref", f"{REBASE_START_REF}{task_id}", sha, check=False)


def rebase_start(repo: Path, task_id: int) -> str:
    """The commit record_rebase_start recorded for task `task_id`, or "" when none was."""
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{REBASE_START_REF}{task_id}^{{commit}}", check=False)


FORK_POINT_REF = "refs/ttp/fork-point/t"   # + task id: the commit a task's worktree was made at (its fork point)


def record_fork_point(repo: Path, task_id: int, rev: str, where: Path | None = None) -> None:
    """Record the commit `rev` names (in `where`, else `repo`) as task `task_id`'s fork point
    (FORK_POINT_REF): the tests gate in `ttp checks` compares the task's head with it, the commit
    the head was built on, even when that is a local branch past the push branch. _create records
    the base or the stacked-on branch head it starts from; a task continuing another inherits that
    one's fork point (never the old head: the earlier part's own failures stay new), and one started
    early on an unlanded change records none."""
    sha = _git(where or repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
    if sha:
        _git(repo, "update-ref", f"{FORK_POINT_REF}{task_id}", sha, check=False)


def fork_point(repo: Path, task_id: int) -> str:
    """The commit record_fork_point recorded for task `task_id`, or "" when none was."""
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{FORK_POINT_REF}{task_id}^{{commit}}", check=False)


def prune_rebase_starts(p: Project, open_tasks: list[dict]) -> list[int]:
    """Delete the REBASE_START_REF and FORK_POINT_REF of every finished task whose worktree is gone
    and that no open task still continues or names (needed_by); returns the task ids pruned. Safe to
    repeat."""
    pruned = []
    refs = _git(p.root, "for-each-ref", "--format=%(refname)", REBASE_START_REF[:-1], FORK_POINT_REF[:-1],
                check=False).split()
    for line in refs:
        tail = line.rpartition("/t")[2]
        task = p.db.task(int(tail)) if tail.isdigit() else None
        if (not task or task["status"] not in TERMINAL_TASK_STATES or (p.worktrees / f"t{task['id']}").exists()
                or needed_by(task, open_tasks)):
            continue
        _git(p.root, "update-ref", "-d", line, check=False)
        if task["id"] not in pruned:
            pruned.append(task["id"])
    return pruned


def delivery_branch(task: dict) -> tuple[str, bool] | None:
    """The one reading of the branch `task` itself builds on and delivers onto, for the dispatcher
    (carried_head, ensure) and `ttp push --own` (push.delivery_source) alike: (branch, rebase). The
    latest record wins: a `pr_branch:` line a task_update appended, else its pr_branch label
    (recorded_pr_branch; ("", False) when cleared: it lands on the push branch), else its
    `rebases:<branch>` label (rebase True: the branch is rewritten, so --own replaces it only under a
    lease). None when nothing names one (push.delivery_source then looks at the task it continues).
    A name that is no valid branch counts as none."""
    named = recorded_pr_branch(task)
    if named == "":
        return "", False
    if named is not None and valid_branch(named):
        return named, False
    if old := rebased_branch(task):
        return old, True
    return None


def on_carried(p: Project, task: dict) -> str:
    """The task's carried branch when its worktree may check it out: it exists here or on origin,
    no other worktree holds it (the task's own, which an earlier attempt made on it, does not
    count), and it is no shared branch (main/master, the push branch or the base work starts from).
    "" otherwise: the task then works on its own branch."""
    branch = carried_branch(task)
    if not branch:
        return ""
    d = p.config().get("delivery") or {}
    shared = {"main", "master"}
    for ref in (str(d.get("push_branch") or "").strip(), named_base(p)):
        shared |= {ref, ref.partition("/")[2]} if ref else set()
    if branch in shared:
        return ""
    own, path = p.worktrees / f"t{task['id']}", ""
    for line in _git(p.root, "worktree", "list", "--porcelain", check=False).splitlines():
        if line.startswith("worktree "):
            path = line[9:]
        elif line == f"branch refs/heads/{branch}" and path not in (str(own), str(own.resolve())):
            return ""
    _git(p.root, "fetch", "--quiet", "origin", check=False)
    return branch if carried_head(p, task) else ""


LINEAGE_HOLD = "waits_end:"   # + task id: task_add chained this task after an open one on its branch or lineage


def lineage_hold(task: dict) -> int | None:
    """The task id a LINEAGE_HOLD label names, or None."""
    try:
        labels = json.loads(task.get("labels") or "[]")
    except (ValueError, TypeError):
        return None
    return next((int(lb[len(LINEAGE_HOLD):]) for lb in labels if isinstance(lb, str)
                 and lb.startswith(LINEAGE_HOLD) and lb[len(LINEAGE_HOLD):].isdigit()), None)


def _shared_branches(p: Project) -> set[str]:
    """Branches many tasks start from without working on them alone: main, master, the push branch,
    delivery.base_ref and `worktree.shared_branches`, with and without `origin/`. No git command."""
    d = p.config().get("delivery") or {}
    out = {"main", "master"}
    for ref in (str(d.get("push_branch") or "").strip(), str(d.get("base_ref") or "").strip(), *shared_branches(p)):
        if ref:
            out |= {ref, ref[7:] if ref.startswith("origin/") else ref}
    return out


def claims(p: Project, task: dict) -> tuple[set[str], set[str]]:
    """(branches, worktree paths) a task outside NEVER_OWN_KINDS works on: its recorded branch, the one
    it carries (pr_branch:) or rebases, the branch of the task it continues, and its own and that task's
    worktree paths (once that one ran: a task cancelled before it started has neither) (worktrees/t<id>: in a project root that is no git repo the worker makes its worktree
    itself, and may pick the continued task's). Shared branches (_shared_branches) never count. Empty for
    a review or harness task. No git command: dispatch runs it for every ready task each tick."""
    t = dict(task)
    if t.get("kind") in NEVER_OWN_KINDS:
        return set(), set()
    branches = {t.get("branch") or "", carried_branch(t), rebased_branch(t)}
    paths = {str(p.worktrees / f"t{t['id']}")}
    from .db import continues_id
    old = p.db.task(cid) if (cid := continues_id(t)) else None
    if old and old["kind"] not in NEVER_OWN_KINDS and (old["branch"] or old["attempts"]):   # it ran
        branches.add(old["branch"] or "")
        paths.add(str(p.worktrees / f"t{old['id']}"))
    return branches - _shared_branches(p) - {""}, paths


def clash(mine: tuple[set[str], set[str]], theirs: tuple[set[str], set[str]]) -> str:
    """What two claims share, as 'branch <b>' or 'worktree <path>' (a branch first), or ""."""
    if b := sorted(mine[0] & theirs[0]):
        return f"branch {b[0]}"
    if w := sorted(mine[1] & theirs[1]):
        return f"worktree {w[0]}"
    return ""


LINK_PATHS = [".venv"]   # worktree.link_paths: the default
NEVER_OWN_KINDS = ("review", "harness")   # reviews work in the change's worktree, harness tasks in the harness


def gets_worktree(kind: str) -> bool:
    """Whether a task of this kind runs in a worktree of its own: code only (a fresh worktree lacks the
    root's untracked build trees, outputs and submodule checkouts other kinds often use; the root's
    HEAD is guarded instead: Daemon.guard_root_head)."""
    return kind == "code"


# The tasks that ran in a worktree of their own, as SQL over tasks: code, and another kind
# that had one (its branch is ttp/t<id>-...). Their commits are on that branch only.
OWN_WORKTREE_SQL = "(kind='code' OR (kind NOT IN ('review','harness') AND branch LIKE 'ttp/t' || id || '-%'))"


def own_worktree(task) -> bool:
    """OWN_WORKTREE_SQL for one task row."""
    t = dict(task)
    return t.get("kind") == "code" or (t.get("kind") not in NEVER_OWN_KINDS
                                       and str(t.get("branch") or "").startswith(f"ttp/t{t.get('id')}-"))


def _ignores(repo: Path, rel: str) -> bool:
    """Git ignores `rel` in `repo` (a tracked path never counts as ignored)."""
    return gitmemo.run(["git", "-C", str(repo), "check-ignore", "-q", "--", rel],
                       capture_output=True, timeout=GIT_TIMEOUT_S, read=True).returncode == 0


def prepare(p: Project, path: str | Path, root: str | Path | None = None) -> list[str]:
    """Set up a worktree of the project's repository the same way whatever made it: a code or fix
    task's (ensure), one a reviewer works in or made itself, the push queue's and after_push's
    checkouts, and a scratch clone that borrows its objects (`ttp checks`' and after_push's). Today
    that is link_paths from the main checkout `root` (the project root by default). Nothing happens
    for the main checkout itself or a worktree of another repository. Returns the
    entries linked; failures are skipped."""
    root = Path(root or p.root)
    try:
        path = Path(path)
        top = Path(_git(path, "rev-parse", "--show-toplevel"))
        if top.resolve() == root.resolve():
            return []
        common = lambda d: (Path(d) / _git(d, "rev-parse", "--git-common-dir")).resolve()   # noqa: E731
        mine, theirs = common(top), common(root)
        if mine != theirs and not borrows(mine, theirs):
            return []
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return []
    return link_paths(p, top, root)


def borrows(gitdir: Path, common: Path) -> bool:
    """Whether the repository at `gitdir` borrows the objects of the one at `common` (a scratch clone,
    cleantree.clone, made in place of a worktree)."""
    objects = Path(gitdir) / "objects"
    try:
        lines = (objects / "info" / "alternates").read_text().splitlines()
    except OSError:
        return False
    want = (Path(common) / "objects").resolve()
    return any(ln.strip() and not ln.startswith("#") and (objects / ln.strip()).resolve() == want for ln in lines)


def link_paths(p: Project, path: Path, root: str | Path | None = None) -> list[str]:
    """Symlink the main checkout's (`root`, the project root by default) git-ignored environment
    entries (`worktree.link_paths`, relative paths) into the worktree at `path`, so a check that runs
    `.venv/bin/python` works in a fresh worktree. An entry is linked only when it exists in the checkout, git ignores it there (so
    it is not tracked) and nothing is at its place in the worktree, tracked or not. A rule like
    `.venv/` matches directories only, not a link, so a link git would not ignore gets a `/<entry>`
    line in the repository's info/exclude: `git add -A` never commits it and the worktree still
    counts as clean. Removing the worktree deletes the link, never what it points to. Returns the
    entries linked; failures are skipped."""
    rels = (p.config().get("worktree") or {}).get("link_paths", LINK_PATHS)
    if not isinstance(rels, list):
        return []
    root, path, done = Path(root or p.root), Path(path), []
    for rel in rels:
        if not isinstance(rel, str) or not rel.strip("/") or Path(rel).is_absolute() or ".." in Path(rel).parts:
            continue
        rel = rel.strip("/")
        src, dest, made = root / rel, path / rel, False
        try:
            if (not src.exists() or os.path.lexists(dest) or not dest.parent.is_dir()
                    or not _ignores(root, rel) or _git(path, "ls-files", "--", rel, check=False)):
                continue
            os.symlink(src.resolve(), dest, target_is_directory=src.is_dir())
            made = True
            if not _ignores(path, rel):
                common = Path(path) / _git(path, "rev-parse", "--git-common-dir")
                exclude = common / "info" / "exclude"
                text = exclude.read_text() if exclude.is_file() else ""
                if f"/{rel}" not in text.splitlines():
                    durable_write(exclude, text + ("" if not text or text.endswith("\n") else "\n") + f"/{rel}\n")
            done.append(rel)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if made:   # a link git might commit goes again
                dest.unlink(missing_ok=True)
    return done


VENV_NAMES = (".venv", "venv")


def _is_venv(path: Path) -> bool:
    """A usable Python virtual environment: pyvenv.cfg and an interpreter that exists (a venv
    whose base Python was removed has a dangling bin/python)."""
    return (path / "pyvenv.cfg").is_file() and any((path / b).exists() for b in ("bin/python", "Scripts/python.exe"))


def project_venv(p: Project, cwd: str | Path | None = None) -> Path | None:
    """The project's venv for a run in `cwd` to use (see `worktree.venv` in the config), or None:
    none is set up, it is turned off, or `cwd` has another venv of its own (VENV_NAMES)."""
    want = (p.config().get("worktree") or {}).get("venv", "auto")
    if not want or not isinstance(want, str):
        return None
    if want == "auto":
        cands = [p.root / n for n in VENV_NAMES]
    else:
        q = Path(want).expanduser()
        cands = [q if q.is_absolute() else p.root / q]
    found = next((c.resolve() for c in cands if _is_venv(c)), None)
    own = [v.resolve() for n in VENV_NAMES for v in [Path(cwd or ".") / n] if cwd and _is_venv(v)]
    return None if own and found not in own else found


def venv_env(venv: Path, path: str) -> dict[str, str]:
    """Environment that activates `venv` in front of `path` (PATH), as its activate script does."""
    bindir = venv / ("Scripts" if (venv / "Scripts/python.exe").exists() else "bin")
    return {"VIRTUAL_ENV": str(venv), "PATH": f"{bindir}{os.pathsep}{path}"}


def continued_head(p: Project, task: dict) -> str | None:
    """The head of the branch of the task this one continues (one that ran in a worktree of its
    own, own_worktree), so its commits carry over; for a continued review, the head of what it
    reviewed (reviewed_head), so a re-plan of a failed review builds on the reviewed branch.
    A branch of its own lets the old worktree stay checked out until it is pruned."""
    old_id = continues_id(task)
    old = p.db.task(old_id) if old_id else None
    if old and old["kind"] == "review":
        return reviewed_head(p, old)
    if not old or not own_worktree(old) or not old["branch"]:
        return None
    for cand in (old["branch"], f"origin/{old['branch']}"):
        head = _git(p.root, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}", check=False)
        if head:
            return head
    return None


def covered_heads(p: Project, review: dict) -> list[str]:
    """The commits of the refs a review covers (reviewed_refs) that resolve here or on origin, without
    duplicates: the heads of the review's dependencies (the code tasks it reviews, and fix branches on
    them: dependency_refs) first, then the other spec-named ones."""
    cands = {ref: (ref,) if _HEX.fullmatch(ref) else (ref, f"origin/{ref}")
             for ref in _dependency_first(p, review, reviewed_refs(p, review))}
    found = _resolve_refs(p, [c for cs in cands.values() for c in cs])
    heads = [next((found[c] for c in cs if c in found), "") for cs in cands.values()]
    return list(dict.fromkeys(h for h in heads if h))


def is_ancestor(p: Project, older: str, newer: str) -> bool:
    return older == newer or gitmemo.run(["git", "-C", str(p.root), "merge-base", "--is-ancestor", older, newer],
                                         capture_output=True, timeout=GIT_TIMEOUT_S, read=True).returncode == 0


def reviewed_head(p: Project, review: dict) -> str | None:
    """The commit a review reviewed: of the heads it covers (covered_heads), the one that contains all
    the others (a fix branch on top of the reviewed branch), else, when they diverged (a rebase review
    whose spec also names the old head), the head of the newest fix task in its chain (a rebuilt fix
    branch rebased off the failed head its spec still names), and only then the first: its
    dependency's head over older spec-named ones. None when none resolves."""
    heads = covered_heads(p, review)
    on = ancestry(p, [(h, tip) for tip in heads for h in heads], resolved=True)
    for tip in heads:
        if all(on[(h, tip)] for h in heads):
            return tip
    fix = fix_head(p, review)
    if fix in heads:   # the fix a re-review follows, ahead of the failed head its spec also names
        return fix
    return heads[0] if heads else None


def ancestry(p: Project | None, pairs, resolved: bool = False, root: Path | None = None) -> dict[tuple[str, str], bool]:
    """{(older, newer): older is newer or an ancestor of it} for rev names (full or short ids,
    branches) here, in at most three git calls whatever the number of pairs (one
    `merge-base --is-ancestor` per pair, under load over a second each, held the daemon's reap and
    dispatch steps past their budgets): one `cat-file --batch-check` resolves every name (one naming
    no commit here answers no), one `merge-base --octopus` finds a commit below every input, then one
    `rev-list --parents` from the inputs down to it gives the graph each pair is answered from. An
    input the walk does not reach is below that base, so an ancestor of every input. With no common
    base (unrelated histories) the walk reads the inputs' whole history. A git call that fails or
    times out answers no, as merge-base did. `resolved`: every input is already a full commit id here
    (from _resolve_refs), so the cat-file is skipped. In repo `root`, default the project root."""
    pairs = list(dict.fromkeys(pairs))
    names = list(dict.fromkeys(c for pair in pairs for c in pair))
    root = root or p.root
    full = {n: n for n in names} if resolved else _resolve_refs(p, names, root)
    out = {(a, b): a in full and b in full and full[a] == full[b] for a, b in pairs}
    ids = list(dict.fromkeys(full.values()))
    if len(ids) < 2:
        return out
    try:
        mb = gitmemo.run(["git", "-C", str(root), "merge-base", "--octopus", *ids], capture_output=True,
                         text=True, timeout=GIT_TIMEOUT_S, read=True)
        base = (mb.stdout or "").strip() if mb.returncode == 0 else ""
        if mb.returncode not in (0, 1) or (mb.returncode == 0 and not base):
            return out
        walk = gitmemo.run(["git", "-C", str(root), "rev-list", "--parents", *ids, *([f"^{base}"] if base else [])],
                           capture_output=True, text=True, timeout=GIT_TIMEOUT_S, read=True)
    except subprocess.TimeoutExpired:
        return out
    if walk.returncode != 0:
        return out
    graph = {ln.split()[0]: ln.split()[1:] for ln in (walk.stdout or "").splitlines() if ln.strip()}
    reach: dict[str, set[str]] = {}
    for x, y in pairs:
        if out[(x, y)] or x not in full or y not in full:
            continue
        a, b = full[x], full[y]
        if a not in graph:   # below the base: an ancestor of every input (no base: walked from every one)
            out[(x, y)] = bool(base)
            continue
        if b not in reach:
            seen, todo = set(), [b] if b in graph else []
            while todo:
                c = todo.pop()
                if c not in seen:
                    seen.add(c)
                    todo.extend(q for q in graph[c] if q in graph)
            reach[b] = seen
        out[(x, y)] = a in reach[b]
    return out


def dependency_refs(p: Project, review: dict) -> list[str]:
    """The branches of the tasks a review depends on, and the fix branches built on them (fix_branches)."""
    from .db import dependency_ids
    ids = [i for i in dependency_ids(review) if i is not None]
    deps = [r["branch"] for r in p.db.q("SELECT id, branch FROM tasks WHERE branch IS NOT NULL AND branch!=''")
            if r["id"] in ids]
    return list(dict.fromkeys(deps + list(fix_branches(p, review, deps))))


def _dependency_first(p: Project, review: dict, refs: list[str]) -> list[str]:
    deps = set(dependency_refs(p, review))
    return [r for r in refs if r in deps] + [r for r in refs if r not in deps]


def fix_head(p: Project, review: dict) -> str | None:
    """The head of the newest fix task in `review`'s chain (the fix a re-review follows): the code
    task the review names as what it reviews (review_subject), or one whose `review_fix:` label
    names a review in the chain (the review itself or one it continues), whether or not that task is
    still a dependency. None when no such task's branch resolves here."""
    from .db import review_subject
    chain, task = {review.get("id")}, review
    while task is not None and (cid := continues_id(task)) is not None and cid not in chain:
        chain.add(cid)
        task = p.db.task(cid)
    ids = sorted((i for i in chain if i is not None))
    rows = list(p.db.q("SELECT id, branch FROM tasks WHERE kind='code' AND branch IS NOT NULL "
                       "AND branch!='' AND (" + " OR ".join(["labels LIKE ?"] * len(ids)) + ")",
                       tuple(f'%"review_fix:{i}"%' for i in ids))) if ids else []
    if (subj := review_subject(review)) is not None and (row := p.db.one(
            "SELECT id, branch FROM tasks WHERE kind='code' AND id=?", (subj,))):
        rows.append(row)
    for fix in sorted(rows, key=lambda r: -r["id"]):
        found = _resolve_refs(p, [fix["branch"], f"origin/{fix['branch']}"])
        head = found.get(fix["branch"]) or found.get(f"origin/{fix['branch']}")
        if head:
            return head
    return None


def review_workdir(p: Project, review: dict, prefer: str = "") -> Path | None:
    """Where a review runs, never the project root: a review that rebases or checks out a head there
    moves the checkout other tasks branch from. The worktree under worktrees/ that holds a branch the
    review covers (`prefer` first, e.g. a push-conflict fix's branch, then its dependencies' branches;
    reviewed_refs), else one of
    its own (worktrees/t<id>, detached at reviewed_head) made here. None when it reviews no commit
    found here: it then runs in the root."""
    own = p.worktrees / f"t{review['id']}"
    recs = _worktree_records(p)
    names = [r for r in dict.fromkeys([prefer] + _dependency_first(p, review, reviewed_refs(p, review)))
             if r and not _HEX.fullmatch(r)]
    base = p.worktrees.resolve()
    for name in names:
        for rec in recs.values():
            path = Path(rec["path"])
            if rec["branch"] == name and not rec["prunable"] and path.parent == base and path.is_dir():
                return path
    rec = _record_of(recs, own) if own.is_dir() else None
    if rec and not rec["prunable"] and is_git(own):
        return own   # an earlier run's: it may hold that run's rebase
    head = reviewed_head(p, review)
    if not head:
        return None
    _make_root(p)
    if own.exists() or rec:
        _clear_partial(p, own, rec)
    _git(p.root, "worktree", "add", "--detach", str(own), head, timeout=git_timeout(p), env=checkout_env(p))
    return own


# Git operations whose state files in the git directory mean one is under way in a checkout.
GIT_BUSY = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")


def restore_root(repo: Path, branch: str, run_id: int, timeout_s: float = GIT_STEP_TIMEOUT_S, tag: str = "") -> tuple[bool, str]:
    """Put the checkout at `repo` back on `branch` after a run left it detached or on another branch,
    losing nothing: a detached HEAD with commits `branch` lacks is saved first as rescue/root-run<id>-<sha>
    (rescue/root-<tag>-<sha> with a `tag`),
    then `git checkout <branch>` (never forced or reset: git refuses to overwrite uncommitted changes,
    and `branch` itself is not moved). Not while a rebase, merge, cherry-pick, revert or bisect is under
    way there, nor while tracked paths have uncommitted changes (they would move onto `branch`).
    (True, the rescue branch or "") or (False, why)."""
    try:
        gd = Path(_git(repo, "rev-parse", "--absolute-git-dir", timeout=timeout_s))
        busy = [x for x in GIT_BUSY if (gd / x).exists()]
        if busy:
            return False, f"a git operation is under way there ({busy[0]})"
        dirty = dirty_tracked(repo, timeout_s)
        if dirty is None or dirty:
            return False, (f"{len(dirty)} tracked path{'' if len(dirty) == 1 else 's'} there "
                           f"{'has' if len(dirty) == 1 else 'have'} uncommitted changes ({', '.join(dirty[:3])})"
                           if dirty else "git could not list its uncommitted changes")
        if not _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False, timeout=timeout_s):
            return False, f"branch {branch} is gone"
        head = _git(repo, "rev-parse", "HEAD", timeout=timeout_s)
        detached = not _git(repo, "symbolic-ref", "--quiet", "HEAD", check=False, timeout=timeout_s)
        rescue = ""
        if detached and subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", head,
                                        f"refs/heads/{branch}"], capture_output=True, timeout=timeout_s).returncode:
            rescue = f"rescue/root-{tag or f'run{run_id}'}-{head[:12]}"
            if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{rescue}", check=False,
                    timeout=timeout_s) != head:
                _git(repo, "branch", rescue, head, timeout=timeout_s)   # no -f: an existing one is kept
        _git(repo, "checkout", "--quiet", branch, timeout=timeout_s)
        return True, rescue
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:300]


RESCUE_TIMEOUT_S = 30


def rescue_detached(p: Project, task: dict, result: dict | None, cwd: str = "",
                    timeout_s: float = RESCUE_TIMEOUT_S) -> tuple[str, str]:
    """For a task that ends with no branch on record: the commit it left its work on as a detached HEAD,
    kept on branch rescue/t<id>-<sha12> (reused when it is there; never moved or forced), so its reviews
    and the push queue resolve it (named_refs reads the branches of the tasks a review depends on). The
    commit is, in this order: its hand-off's top-level `head` with no `branch` or `repo`; the HEAD of the
    checkout it ran in (`cwd`), when that is a detached worktree of the project's repository other than
    the root (restore_root keeps a detached root's commits); the HEAD of the one detached worktree whose
    path names the task (a component <id>, .<id>, t<id> or t<id>-...). One that adds no commit beyond
    the local and remote-tracking branches is no work to keep. (branch, head) or ("", "")."""
    tid = int(task["id"])
    heads: list[str] = []
    res = result if isinstance(result, dict) else {}
    named = res.get("head")
    if isinstance(named, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", named.strip()) \
            and not res.get("branch") and not res.get("repo"):
        heads.append(named.strip().lower())
    try:
        recs = [r for r in _worktree_records(p).values() if not r["branch"] and r["head"]
                and os.path.realpath(r["path"]) != os.path.realpath(p.root)]
    except (RuntimeError, OSError, subprocess.SubprocessError):
        recs = []
    if cwd:
        heads += [r["head"] for r in recs if os.path.realpath(r["path"]) == os.path.realpath(cwd)]
    own = re.compile(rf"\.?t?{tid}(?:-.*)?")
    mine = {r["head"] for r in recs if any(own.fullmatch(c) for c in Path(r["path"]).parts)}
    heads += sorted(mine) if len(mine) == 1 else []
    for head in dict.fromkeys(heads):
        full = _git(p.root, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}", check=False, timeout=timeout_s)
        if not full:
            continue
        branch = f"rescue/t{tid}-{full[:12]}"
        if _git(p.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False,
                timeout=timeout_s) == full:
            return branch, full
        if not _git(p.root, "rev-list", "-n", "1", full, "--not", "--branches", "--remotes", check=False,
                    timeout=timeout_s):
            continue   # every commit of it is on a branch already
        try:
            _git(p.root, "branch", branch, full, timeout=timeout_s)   # no -f: an existing one is kept
        except RuntimeError:
            continue
        return branch, full
    return "", ""


def own_branch(p: Project, task: dict, timeout_s: float = RESCUE_TIMEOUT_S, earlier: tuple = (),
               taken: frozenset = frozenset()) -> str:
    """The one local branch named after `task` (ttp/t<id>-...) that adds a commit its base lacks, or '' (none,
    several, or git failing): a task of a kind that gets no worktree (a question, say) whose worker made its
    own task branch and committed its change there. Only that name ties the branch to this task. With none,
    the same for each id in `earlier` in turn (the earlier hops of a `continue:` chain, latest first, that hold
    no branch on record): the hop that carried on an earlier hop's branch. A branch in `taken` (on record
    for some task) is never one."""
    try:
        refs = _git(p.root, "for-each-ref", "--format=%(refname:short)", "refs/heads/ttp/", check=False,
                    timeout=timeout_s).split()
        base = None
        for tid in (task["id"], *earlier):
            names = [n for n in refs if n.startswith(f"ttp/t{int(tid)}-") and n not in taken]
            if not names:
                continue
            if len(names) != 1:
                return ""
            base = base or resolve_base(p)
            return names[0] if _git(p.root, "rev-list", "-n", "1", names[0], "--not", base, check=False,
                                    timeout=timeout_s) else ""
        return ""
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return ""


def carried_head(p: Project, task: dict) -> str | None:
    """The head of the task's carried branch (carried_branch), so it builds on what it delivers onto,
    or of the branch it rebases (rebased_branch)."""
    branch = (delivery_branch(task) or ("", False))[0]
    for cand in (branch, f"origin/{branch}") if branch else ():
        head = _git(p.root, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}", check=False)
        if head:
            return head
    return None


def start_head(p: Project, task: dict) -> str | None:
    """The commit a new worktree of `task` starts from (_create's order), None for the base: the branch
    it rebases, or carries when no other task shares it (_shared_branches), else the head of the task it
    continues, else its carried branch, else its early start. Local refs only: no fetch, no worktree list."""
    named, rebase = delivery_branch(task) or ("", False)
    first = carried_head(p, task) if rebase or (named and named not in _shared_branches(p)) else None
    return first or continued_head(p, task) or carried_head(p, task) or early_head(p, task)


def early_head(p: Project, task: dict) -> str | None:
    """The approved head of the change a task started on before it landed (lanewait.START_FROM), when
    it resolves here; else None (the base)."""
    from .lanewait import START_FROM, label_value
    sha = label_value(task, START_FROM)
    if not sha or not _HEX.fullmatch(sha):
        return None
    return _git(p.root, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False) or None


def branches_early(p: Project, task: dict) -> bool:
    """Whether a task would branch a new worktree from early_head (lanewait's early start): it gets a
    worktree of its own in the root's repository (gets_worktree), carries no branch, fixes no PR in
    another repository and continues no task whose head it would take instead. Any other task runs on
    the code as it is, so it must wait for the real landing."""
    t = dict(task)
    if not gets_worktree(t.get("kind") or ""):
        return False
    if carried_branch(t) or pr_repo(p, t) or not is_git(p.root):
        return False
    return not continued_head(p, t)


def resolve_base(p: Project) -> str:
    """The configured base as a commit git can find: the name itself, else the remote's branch of
    that name (a fresh clone has `origin/<name>` but no local `<name>`). A miss names close matches,
    so whoever set it can fix it in one step."""
    ref = base_ref(p)
    if not ref:
        raise RuntimeError("the project root's checkout is on a detached HEAD and no base branch is named or "
                           "known: set delivery.base_ref (or worktree.root_branch), or put the root back on its "
                           "branch; no worktree is branched from a detached HEAD")
    for cand in (ref, f"origin/{ref}"):
        if _git(p.root, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}", check=False):
            return cand
    tail = ref.split("/")[-1]
    near = [b for b in _git(p.root, "branch", "-a", "--format=%(refname:short)", check=False).split()
            if tail and tail in b][:5]
    raise RuntimeError(f"base branch {ref!r} not found here or on origin"
                       + (f"; similar: {', '.join(near)}" if near else ""))


def remove(p: Project, task_id: int, force: bool = False) -> None:
    """Remove a task's worktree; its branch stays. Call only once keep_reason() found nothing to lose.
    Ignored files go with it (sweep archives hand-off artifacts first). No --force: git itself then
    refuses a worktree with changes or with submodules, whose commits may live only in the worktree's
    own git directory. `force` only once its tracked changes are in a verified archived patch."""
    path = p.worktrees / f"t{task_id}"
    # a PR fix's may be a worktree of another clone (ensure_in)
    remove_path(_repo_of(path) or p.root, path, force, git_timeout(p))


def remove_path(repo: Path, path: Path, force: bool = False, timeout: float = GIT_TIMEOUT_S) -> None:
    """remove() for the worktree at `path` of the repository `repo`, then `git worktree prune` there.
    The harness's own keep lock (keep) is lifted just before; any other lock makes git refuse. `timeout`
    bounds each git call (git_timeout(p) where the caller has the project). `path` is a harness worktree path:
    with `force`, a worktree git can no longer see (no `.git` at all, as after a removal cut off midway, or a
    `.git` file naming an admin dir that is gone) is never left half removed: its folder goes and its entry is
    pruned, unless another tool's lock keeps the entry. Any other `.git` (a directory: a clone of its own, whose
    commits may live nowhere else; a dangling link; a file git cannot read) keeps git's refusal."""
    if path.exists():
        unkeep(path)
        try:
            _git(repo, "worktree", "remove", *(["--force"] if force else []), str(path), timeout=timeout)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            gitdir = _gitdir(path)
            if force and (not os.path.lexists(path / ".git") or (gitdir is not None and not gitdir.exists())):
                shutil.rmtree(path, ignore_errors=True)
                if path.exists():
                    raise RuntimeError(f"{path} is half removed and the rest could not be deleted") from e
            elif isinstance(e, subprocess.TimeoutExpired) or force or "submodules" not in str(e) or inspect(path)["why"]:
                raise
            else:   # git refuses any worktree with submodules: inspect found theirs safe to lose
                _git(repo, "worktree", "remove", "--force", str(path), timeout=timeout)
    _git(repo, "worktree", "prune", check=False, timeout=timeout)


KEEP_LOCK = "ttp: task worktree, kept until the harness removes it"


def _gitdir(path: Path) -> Path | None:
    """The admin dir (<common dir>/worktrees/<name>) the `.git` file at `path` names, without running
    git; None when `path` holds no such file."""
    try:
        text = (path / ".git").read_text()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gd = Path(text[len("gitdir:"):].strip())
    return gd if gd.is_absolute() else path / gd


def _admin_dir(path: Path) -> Path | None:
    """_gitdir() of the linked worktree at `path` when that admin dir exists."""
    gd = _gitdir(path)
    return gd if gd is not None and gd.is_dir() else None


def keep(path: Path) -> None:
    """Lock the task worktree at `path` (KEEP_LOCK) unless it is locked already. git never prunes a
    locked worktree, so a `git worktree prune` run where this folder is out of view (a sandbox that
    mounts only part of the tree, another clone's owner) cannot delete its admin dir and orphan it:
    `git worktree repair` cannot make a deleted one again. Only the harness's own removal steps lift
    it (remove_path, harnesstree.land for a harness task's); a half-made one goes with `remove --force --force` (_clear_partial)."""
    ad = _admin_dir(path)
    if ad is not None and not (ad / "locked").exists():
        try:   # best effort: a git that hangs or fails never stops a run or a sweep
            _git(path, "worktree", "lock", "--reason", KEEP_LOCK, str(path), check=False, timeout=GIT_QUICK_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            pass


def unkeep(path: Path) -> None:
    """Lift keep()'s lock from the worktree at `path`; a lock anyone else set stays."""
    ad = _admin_dir(path)
    try:
        ours = ad is not None and (ad / "locked").read_text().startswith(KEEP_LOCK)
    except OSError:
        ours = False
    if ours:
        try:   # best effort, as keep(): a removal after a failed unlock reports the lock itself
            _git(path, "worktree", "unlock", str(path), check=False, timeout=GIT_QUICK_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            pass


def _repo_of(path: Path) -> Path | None:
    """The repository whose linked worktree is at `path`, read from its `.git` file (gitdir: <common
    dir>/worktrees/<name>, whose commondir file names the common dir) without running git; None when
    `path` holds no linked worktree of a non-bare repository."""
    if (gd := _gitdir(path)) is None:
        return None
    try:
        common = (gd / (gd / "commondir").read_text().strip()).resolve()
    except OSError:
        common = gd.parent.parent.resolve()
    return common.parent if common.name == ".git" else None


def _origin_slug(repo: Path) -> str:
    """"owner/repo" (lower case) of `repo`'s origin URL, or "" when it has none."""
    try:
        url = _git(repo, "config", "--get", "remote.origin.url", check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"[/:]([^/:]+)/([^/]+?)(?:\.git)?/*$", url)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


def pr_clone(p: Project, key: str) -> Path | None:
    """A local clone of the repository of PR `key` ("owner/repo#N") when that is not the project
    root's own repository (a root that is no git repository, or a clone of another one): a clone
    directly in the root, or the repository of a linked worktree one folder below the root or in the
    project's worktrees folder (one a task made by hand). None when the root is that repository or
    no clone of it is found."""
    want = (key or "").partition("#")[0].lower()
    root = p.root.resolve()
    if not want or (is_git(root) and _origin_slug(root) == want):
        return None
    base, dirs = p.base.resolve(), []
    for top in (root, p.worktrees):
        try:
            dirs += sorted(Path(d.path) for d in os.scandir(top) if d.is_dir(follow_symlinks=False)
                           and Path(d.path).resolve() != base)
        except OSError:
            pass
    for d in [d for d in dirs if d.parent == root and not (d / ".git").exists()]:
        try:
            dirs += sorted(Path(k.path) for k in os.scandir(d) if k.is_dir(follow_symlinks=False))
        except OSError:
            pass
    seen = set()
    for d in dirs:
        git = d / ".git"
        repo = d if git.is_dir() else _repo_of(d) if git.is_file() else None
        if repo and repo.resolve() not in seen:
            seen.add(repo.resolve())
            if _origin_slug(repo) == want:
                return repo.resolve()
    return None


def pr_repo(p: Project, task: dict) -> Path | None:
    """pr_clone for the PR a PR-fix task fixes (its `pr_fix:<owner/repo>#<n>` label), or None."""
    try:
        labels = json.loads(task.get("labels") or "[]")
    except (ValueError, TypeError):
        return None
    key = next((lb[7:] for lb in labels if isinstance(lb, str) and lb.startswith("pr_fix:")), "")
    return pr_clone(p, key) if key else None


def ensure_in(p: Project, task: dict, repo: Path) -> tuple[Path, str]:
    """ensure() for a task whose PR is in another repository than the project root's (pr_repo): its
    worktree at worktrees/t<id> is a linked worktree of `repo`, reused as it is by a retry. A new one
    checks out the task's stored branch, else its carried branch (the PR's) when no other worktree of
    `repo` holds it, else a branch of its own from that branch's head (the local one first, so a
    holder's unpushed commits carry over). Raises when neither branch is found."""
    path, t, env = p.worktrees / f"t{task['id']}", git_timeout(p), checkout_env(p)
    if path.is_dir() and _repo_of(path) == repo.resolve() and is_git(path):
        return path, _git(path, "rev-parse", "--abbrev-ref", "HEAD")

    def ref(b: str) -> str:
        return next((c for c in (b, f"origin/{b}") if b and _git(
            repo, "rev-parse", "--verify", "--quiet", f"{c}^{{commit}}", check=False, timeout=t)), "")
    _git(repo, "fetch", "--quiet", "origin", check=False, timeout=t)
    _git(repo, "worktree", "prune", check=False, timeout=t)
    held = {r["branch"] for r in _worktree_records(p, repo).values() if not r["prunable"]}
    want = task.get("branch") or carried_branch(task)
    _make_root(p)
    if want and want not in held and (start := ref(want)):
        branch = want
        if start == want:
            _git(repo, "worktree", "add", str(path), want, timeout=t, env=env)
            _git(path, "merge", "--ff-only", "--quiet", f"origin/{want}", check=False, timeout=t, env=env)
        else:
            _git(repo, "worktree", "add", "--no-track", "-b", want, str(path), start, timeout=t, env=env)
    else:
        if not (start := ref(want)):
            raise RuntimeError(f"branch {want or '(none)'} not found in {repo}")
        branch = f"ttp/t{task['id']}-{slug(task['title'])}"
        exists = _git(repo, "rev-parse", "--verify", "--quiet", branch, check=False, timeout=t)
        _git(repo, "worktree", "add", *((str(path), branch) if exists else ("--no-track", "-b", branch, str(path), start)),
             timeout=t, env=env)
    prepare(p, path, repo)
    return path, branch


def run_worktree_dirs(p: Project) -> list[Path]:
    """Run directories' subfolders holding a `.git` file (state/runs/<id>/<name>/.git): the linked
    worktrees workers made there, found by listing two levels without running git."""
    if not p.runs.is_dir():
        return []
    runs = p.runs.resolve()
    try:
        dirs = [d.path for d in os.scandir(runs) if d.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    out = []
    for d in dirs:
        try:
            out += [Path(k.path) for k in os.scandir(d)
                    if k.is_dir(follow_symlinks=False) and os.path.isfile(os.path.join(k.path, ".git"))]
        except OSError:
            continue
    return sorted(out)


def run_worktrees(p: Project) -> list[dict]:
    """The git worktrees inside run directories (state/runs/<run id>/...), which workers make for
    themselves and which neither a task's end nor the task-worktree sweep knew of. Found from git's
    records (`git worktree list`) of the project's repository and of each repository that a `.git`
    file directly in a run directory's subfolder points to; nothing else is scanned. One whose
    directory is gone is left to `git worktree prune`. Each is {"path", "repo", "run" (its runs row,
    None when no run of this project owns the folder), "rec" (git's record, see _worktree_records)}; a
    repository whose git fails is skipped."""
    if not p.runs.is_dir():
        return []
    runs = p.runs.resolve()
    repos = {p.root.resolve()} | {r for r in map(_repo_of, run_worktree_dirs(p)) if r is not None}
    out = []
    for repo in sorted(repos):
        try:
            recs = _worktree_records(p, repo)
        except Exception:
            continue
        for rec in recs.values():
            if rec["prunable"]:
                continue
            path = Path(rec["path"]).resolve()
            try:
                rel = path.relative_to(runs)
            except ValueError:
                continue
            if len(rel.parts) < 2:
                continue
            name = rel.parts[0]
            run = p.db.one("SELECT * FROM runs WHERE id=?", (int(name),)) if name.isdigit() else None
            if run and run["dir"] and Path(run["dir"]).resolve() != runs / name:
                run = None
            out.append({"path": path, "repo": repo, "run": dict(run) if run else None, "rec": rec})
    return sorted(out, key=lambda w: str(w["path"]))


STRAY_NAME = re.compile(r"(?:wt-|t|r)(\d+)(?!\d)")   # a stray worktree's folder name: its task id first
STRAY_ARCHIVE_DIR = "archive/worktrees"   # under state/: a stray worktree's dirty files, by folder name
STRAY_ARCHIVE_MAX_MB = 5   # a stray worktree with more dirty files than this is kept, not archived
NAMED_SCAN_MAX_FILES = 1000   # files read per open task's folder when checking whether it names a stray worktree
NAMED_SCAN_MAX_BYTES = 1 << 20   # a larger file there (a log, a build output) is not read for the path


def named_by(p: Project, paths, open_tasks: list[dict]) -> str | None:
    """'named by open task #<id> (<where>)' when an open task's spec or a file in its task folder
    (<project folder>/t<id>/, where workers keep job scripts) names one of `paths`, absolute or
    relative to the project folder or root (`$P/worktrees/t12-land`), else None: a job that runs a
    build out of a worktree by path keeps that worktree until its task closes. Reads at most
    NAMED_SCAN_MAX_FILES files of at most NAMED_SCAN_MAX_BYTES each per task; symlinks are skipped."""
    names = set()
    for x in map(Path, paths):
        names.add(str(x))
        for top in (p.base, p.root, p.base.resolve(), p.root.resolve()):
            if top in x.parents:
                names.add(str(x.relative_to(top)))
    alts = b"|".join(re.escape(n.encode()) for n in sorted(names, key=len, reverse=True))
    pat = re.compile(rb"(?<![\w.-])(?:" + alts + rb")(?![\w.-])")
    for t in open_tasks:
        if pat.search((t.get("spec") or "").encode()):
            return f"named by open task #{t['id']} (its spec)"
        n = 0
        for dirpath, _dirs, files in os.walk(p.base / f"t{t['id']}"):
            for name in sorted(files):
                n += 1
                if n > NAMED_SCAN_MAX_FILES:
                    break
                fp = Path(dirpath) / name
                try:
                    if fp.is_symlink() or fp.stat().st_size > NAMED_SCAN_MAX_BYTES or not pat.search(fp.read_bytes()):
                        continue
                except OSError:
                    continue
                return f"named by open task #{t['id']} ({fp.relative_to(p.base)})"
            if n > NAMED_SCAN_MAX_FILES:
                break
    return None


def stray_worktrees(p: Project) -> list[dict]:
    """Linked worktrees under the project root that neither the task sweep (worktrees/t<id>) nor the
    run-directory sweep (run_worktrees) looks at: ones workers made elsewhere (state/worktrees/t<id>,
    state/wt-<id>, worktrees/t<id>-review or r<id>, <repo>/.wt/t<id>). Found from git's records of
    the project's repository and of each repository directly in the project root; nothing else is
    scanned. Only a folder whose name starts with t, r or wt- and a number counts: that number is
    its task's id. Left out: the harness's own worktrees and anything inside another tt-project
    project's folder. Each is {"path", "repo", "task" (the id), "rec" (git's record, see _worktree_records)};
    a repository whose git fails is skipped."""
    root = p.root.resolve()
    base, runs, own = p.base.resolve(), p.runs.resolve(), p.worktrees.resolve()
    repos = {root} if is_git(root) else set()
    try:
        repos |= {Path(d.path) for d in os.scandir(root) if d.is_dir(follow_symlinks=False)
                  and Path(d.path) != base and os.path.isdir(os.path.join(d.path, ".git"))}
    except OSError:
        pass
    out, seen = [], set()
    for repo in sorted(repos):
        try:
            recs = _worktree_records(p, repo)
        except Exception:
            continue
        for rec in recs.values():
            path = Path(rec["path"]).resolve()
            m = STRAY_NAME.match(path.name)
            if (rec["prunable"] or not m or path in seen or path == repo or root not in path.parents
                    or runs in path.parents or (path.parent == own and re.fullmatch(r"t\d+", path.name))
                    or (p.state.resolve() / "harness-worktrees") in path.parents):
                continue
            # Another project's folder below this root (<dir>/tt-project) holds its own tasks' worktrees.
            if base not in path.parents and any((a / base.name).is_dir() for a in path.parents if root in a.parents):
                continue
            seen.add(path)
            out.append({"path": path, "repo": repo, "task": int(m.group(1)), "rec": rec})
    return sorted(out, key=lambda w: str(w["path"]))


def _sweep_stray(p: Project, w: dict, open_tasks: list[dict], now: float, older_than_s: float,
                 entries: list, dry_run: bool, pushes: list[dict] | None = None) -> dict:
    """Sweep one stray worktree (see stray_worktrees): it goes once its task is done or cancelled, no
    run, process or other task holds it (held_by), no open task names its path (named_by) and its
    HEAD is on a remote branch. Its dirty files
    (changed tracked and untracked ones, and hand-off artifacts) are first copied to
    state/archive/worktrees/<folder name>/ with a patch of the tracked changes, when they total at
    most STRAY_ARCHIVE_MAX_MB; more keeps it. A worktree of an open task is never touched."""
    path, rec = w["path"], w["rec"]
    task = p.db.task(w["task"])
    res = {"task": w["task"], "run": None, "stray": True, "path": str(path),
           "branch": rec["branch"] or (task or {}).get("branch"), "status": (task or {}).get("status") or "?",
           "updated": (task or {}).get("updated"), "cleared": []}
    held = None
    if task is None:
        why = f"no task #{w['task']} in this project"
    elif task["status"] not in TERMINAL_TASK_STATES:
        why = held = f"its task #{task['id']} ({task['status']}) is still open"
    elif task["status"] not in ("done", "cancelled"):
        why = f"its task #{task['id']} {task['status']}: only a done or cancelled task's stray worktree goes"
    elif now - float(task["updated"] or now) < older_than_s:
        why = held = "its task ended within disk.worktree_retention_days"
    elif p.db.one("SELECT id FROM runs WHERE task=? AND status='running' LIMIT 1", (task["id"],)):
        why = held = f"a run of task #{task['id']} is still going"
    else:
        why = held = (held_by(p, task, open_tasks, now, path=path, pushes=pushes)
                      or named_by(p, {path, Path(rec["path"])}, open_tasks))
    users = [] if why else _users(path)
    if users:
        why = held = f"process {users[0]} runs in it" + (f" (+{len(users) - 1} more)" if len(users) > 1 else "")
    if why:
        return {**res, "why": why, **({"held": True} if held else {})}
    if rec["locked"] is not None:
        return {**res, "why": f"locked ({rec['locked'] or 'no reason given'})"}
    if not is_git(path):
        return {**res, "why": "not a git checkout"}
    head = _git(path, "rev-parse", "HEAD", check=False).strip()
    if not _git(path, "for-each-ref", "--count=1", "--contains", "HEAD", "refs/remotes", check=False).strip():
        return {**res, "why": "its HEAD is on no remote branch"}
    info = inspect(path)
    if info["why"] and not info["dirty"]:   # a submodule's work, or git failed
        return {**res, "why": info["why"]}
    tracked = [f for f in _git(path, "diff", "HEAD", "--name-only", "-z", check=False).split("\0") if f]
    untracked = [f for f in _git(path, "ls-files", "--others", "--exclude-standard", "-z", check=False).split("\0") if f]
    arts = handoff_artifacts(p, w["task"], path, entries=entries)
    files = [f for f in dict.fromkeys(tracked + untracked + arts) if (path / f).exists() or (path / f).is_symlink()]
    if tracked or files:
        size = _size(path, files)
        if size > STRAY_ARCHIVE_MAX_MB * BYTES_PER_MB:
            return {**res, "why": f"{len(files)} uncommitted file(s) of {size / BYTES_PER_MB:.1f} MB, over the "
                                  f"{STRAY_ARCHIVE_MAX_MB} MB archived before a stray worktree goes"}
        dest = p.state / STRAY_ARCHIVE_DIR / path.name
        n = 1
        while dest.exists():
            dest, n = p.state / STRAY_ARCHIVE_DIR / f"{path.name}.{n}", n + 1
        res["archived"] = {"files": len(files), "bytes": size, "dir": str(dest), "dropped": 0, "dropped_bytes": 0}
        if not dry_run:
            dest.mkdir(parents=True)
            for f in files:
                src, to = path / f, dest / "files" / f
                to.parent.mkdir(parents=True, exist_ok=True)
                if src.is_dir() and not src.is_symlink():
                    shutil.copytree(src, to, symlinks=True)
                else:
                    shutil.copy2(src, to, follow_symlinks=False)
            if tracked:
                patch = gitmemo.run(["git", "-C", str(path), "diff", "HEAD", "--binary"], capture_output=True,
                                    timeout=GIT_SLOW_TIMEOUT_S, read=True, check=True).stdout
                durable_write(dest / "tracked.patch", patch)
            durable_write(dest / "manifest.json", json.dumps(
                {"path": str(path), "repo": str(w["repo"]), "task": w["task"], "branch": res["branch"], "head": head,
                 "tracked": tracked, "files": files, "bytes": size, "at": now}, indent=1))
    if not dry_run and _pushing_in(p, Path(path).resolve()):
        return {**res, "why": "a detached `ttp push` runs in it", "held": True}   # began after the snapshot
    if not dry_run:
        remove_path(w["repo"], path, force=bool(tracked or files), timeout=git_timeout(p))
    return {**res, "why": None}


def keep_reason(path: Path) -> str | None:
    """Why this worktree must stay, or None when removing it loses nothing: each submodule clean with its
    HEAD recorded or on a remote branch, no uncommitted or untracked files, and its HEAD is on a local or remote branch (the task's
    own branch is never deleted, so its commits stay reachable)."""
    return inspect(path)["why"]


def inspect(path: Path) -> dict:
    """keep_reason with what lies behind it: `why` (None: nothing to lose), `dirty` "untracked" (the
    only dirty entries are untracked files, `untracked` lists them, HEAD is on a branch, submodules safe)
    or "tracked" (modified tracked files, `tracked` lists their paths, `fingerprint` hashes the
    status and diff), else None."""
    import hashlib

    def git(*args: str, text: bool = True) -> subprocess.CompletedProcess:
        # all of them only read (submodule status too), so a bounded() scope caps each (see sweep)
        return gitmemo.run(["git", "-C", str(path), *args], capture_output=True, text=text,
                           timeout=GIT_SLOW_TIMEOUT_S, read=True)
    out = {"why": None, "dirty": None}
    # A submodule's repository lives in the worktree's own git directory (modules/), so its changes and
    # commits may exist nowhere else. The worktree stays unless each submodule is clean and its HEAD is
    # kept elsewhere: on one of its remote branches, or the recorded commit and in the main checkout's
    # copy of that submodule (a recorded commit the task made in the worktree is in neither).
    gd = git("rev-parse", "--absolute-git-dir", "--git-common-dir")
    if gd.returncode != 0:
        return {**out, "why": "git rev-parse failed"}
    own, common = gd.stdout.splitlines()[:2]
    modules = Path(own) / "modules"
    subs = git("submodule", "status", "--recursive")
    if subs.returncode != 0:
        return {**out, "why": "git submodule status failed"}
    inited = [(ln[0], ln[1:].split()[1]) for ln in subs.stdout.splitlines() if ln.strip() and ln[0] != "-"]
    pairs = [(mark, sub, git("-C", sub, "rev-parse", "--absolute-git-dir")) for mark, sub in inited]
    unread = next((sub for _, sub, r in pairs if r.returncode != 0), None)
    if unread:
        return {**out, "why": f"submodule {unread} could not be read"}
    pairs = [(mark, sub, Path(r.stdout.strip())) for mark, sub, r in pairs]
    if modules.is_dir() and any(not any(m == d or m in d.parents for *_, d in pairs) for m in modules.iterdir()):
        return {**out, "why": "has submodules set up (modules/) that are not checked out; their commits may "
                "exist only here, so it is never removed automatically"}
    for mark, sub, d in pairs:
        main = (path / common).resolve() / "modules" / d.relative_to(modules) if modules in d.parents else None
        why = _submodule_loss(path / sub, mark, main)
        if why:
            return {**out, "why": f"submodule {sub} {why}"}
    st = git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")
    if st.returncode != 0:
        return {**out, "why": "git status failed"}
    dirty = st.stdout.splitlines()
    held = git("for-each-ref", "--count=1", "--contains", "HEAD", "--format=%(refname)", "refs/heads", "refs/remotes")
    if held.returncode != 0:
        return {**out, "why": "git for-each-ref failed"}
    detached = None if held.stdout.strip() else "commits on no branch (detached HEAD)"
    if not dirty:
        return {**out, "why": detached}
    why = f"uncommitted changes in {len(dirty)} path(s), e.g. {dirty[0][3:].strip()[:80]}"
    tracked = [ln[3:].strip() for ln in dirty if not ln.startswith("??")]
    if tracked:
        diff = git("diff", "HEAD", "--binary", text=False)
        fp = hashlib.sha256(st.stdout.encode() + b"\0" + diff.stdout).hexdigest()[:16]
        return {**out, "why": why, "dirty": "tracked", "tracked": tracked, "fingerprint": fp}
    if detached:
        return {**out, "why": f"{why}; {detached}"}
    files = git("ls-files", "--others", "--exclude-standard", "-z")
    if files.returncode != 0:
        return {**out, "why": why}
    return {**out, "why": why, "dirty": "untracked", "untracked": [e for e in files.stdout.split("\0") if e]}


def _submodule_loss(sub: Path, mark: str, main: Path | None) -> str | None:
    """What removing the worktree would lose of the submodule checked out at `sub` (`mark`: its
    `git submodule status` flag, " " when HEAD is the recorded commit; `main`: the main checkout's
    repository of it), or None when nothing: it is clean and its HEAD is on one of its remote
    branches, or is the recorded commit and `main` has it too."""
    def git(*args: str) -> subprocess.CompletedProcess:
        return gitmemo.run(["git", "-C", str(sub), *args], capture_output=True, text=True, timeout=GIT_SLOW_TIMEOUT_S, read=True)
    st = git("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=all")
    if st.returncode != 0:
        return "could not be read (git status failed)"
    if st.stdout.strip():
        return f"has uncommitted changes, e.g. {st.stdout.splitlines()[0][3:].strip()[:80]}"
    held = git("for-each-ref", "--count=1", "--contains", "HEAD", "--format=%(refname)", "refs/remotes")
    if held.returncode == 0 and held.stdout.strip():
        return None
    if mark == " " and main is not None and main.is_dir() and gitmemo.run(
            ["git", f"--git-dir={main}", "cat-file", "-e", git("rev-parse", "HEAD").stdout.strip() + "^{commit}"],
            capture_output=True, timeout=GIT_STEP_TIMEOUT_S, read=True, env=gitmemo.no_lazy_env()).returncode == 0:
        return None
    return "has commits on none of its remote branches and not in the main checkout's copy of it"


def move_leftovers(path: Path, rels: list[str], dest: Path) -> int:
    """Move these untracked files (relative to the worktree) under `dest`, keeping their relative
    paths; a name already there gets a numbered suffix. Returns how many moved."""
    import shutil
    moved = 0
    for rel in rels:
        src, to = path / rel, dest / rel
        n = 1
        while to.exists() or to.is_symlink():
            to = dest / f"{rel}.{n}"
            n += 1
        to.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(to))
        moved += 1
    return moved


def _size(path: Path, rels: list[str]) -> int:
    """Bytes these entries take (a directory: everything in it), links not followed. A directory
    holding a network or FUSE mount is skipped: a hung one would block the walk in D state."""
    from .daemon import network_mounts
    nets = network_mounts()
    total = 0
    for rel in rels:
        full = path / rel
        if any(m == full or full in m.parents for m in nets):
            continue
        try:
            if full.is_dir() and not full.is_symlink():
                total += sum(f.lstat().st_size for f in full.rglob("*") if f.is_symlink() or f.is_file())
            else:
                total += full.lstat().st_size
        except OSError:
            continue
    return total


def last_run_dir(p: Project, task_id: int) -> Path | None:
    r = p.db.one("SELECT id, dir FROM runs WHERE task=? ORDER BY id DESC LIMIT 1", (task_id,))
    return (Path(r["dir"]) if r["dir"] else p.runs / str(r["id"])) if r else None


LEFTOVERS_DIR = "worktree-leftovers"
DIRTY_EVENT = "worktree_uncommitted"   # the coordinator's event for a finished worktree's tracked changes
LEFTOVERS_MAX_MB = 50   # disk.worktree_leftovers_max_mb: untracked files up to this total move out (see sweep)
LEFTOVERS_KEEP_DAYS = 30   # disk.worktree_leftovers_keep_days: recovered leftovers folders kept this long


def prune_leftovers(p: Project, keep_days: float | None = None, now: float | None = None) -> list[str]:
    """Delete the project's worktree-leftovers/ folders (written by _other_branch's recovery) older
    than `keep_days` (null: LEFTOVERS_KEEP_DAYS; 0 or less: keep all). A folder's age counts from the
    later of the time in its name (t<id>-YYYYmmdd-HHMMSS) and its own mtime, so none newer than that
    goes. Returns the names deleted."""
    days = LEFTOVERS_KEEP_DAYS if keep_days is None else float(keep_days)
    root = p.state / LEFTOVERS_DIR
    if days <= 0 or not root.is_dir():
        return []
    now = time.time() if now is None else now
    gone = []
    for d in sorted(root.iterdir()):
        if d.is_symlink() or not d.is_dir():
            continue
        try:
            made = d.stat().st_mtime
        except OSError:
            continue
        m = re.search(r"-(\d{8}-\d{6})$", d.name)
        if m:
            try:
                made = max(made, time.mktime(time.strptime(m.group(1), "%Y%m%d-%H%M%S")))
            except ValueError:
                pass
        if now - made < days * DAY_S:
            continue
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            gone.append(d.name)
    return gone


# Build output and tool caches: regenerated on demand, often gigabytes. Only ignored entries are
# cleared, so a tracked file or an uncommitted new one (which keeps the worktree) is never touched.
CACHE_DIRS = ["build", "_build", "cmake-build-*", ".cache", "__pycache__", ".pytest_cache", ".mypy_cache",
              ".ruff_cache", ".tox", ".nox", ".venv", "venv", "node_modules", "*.egg-info", ".eggs",
              ".gradle", ".ccache"]


def _ignored(path: Path) -> set[str] | None:
    """Git-ignored entries in a worktree, relative to it. With --directory git lists a directory
    itself only when everything in it is ignored. None when git fails."""
    out = gitmemo.run(["git", "-C", str(path), "ls-files", "--others", "--ignored", "--exclude-standard",
                          "--directory", "-z"], capture_output=True, text=True,
                      timeout=GIT_SLOW_TIMEOUT_S, read=True)
    return {e.rstrip("/") for e in out.stdout.split("\0") if e} if out.returncode == 0 else None


def handoff_paths(p: Project) -> list[tuple[int, str]]:
    """(task, entry) for each `artifacts` entry of every hand-off (result.json) any run wrote. Other
    tasks often leave files in an earlier task's worktree, so a sweep reads them all, once."""
    import json
    out = []
    for r in p.db.q("SELECT id, task, dir FROM runs WHERE task IS NOT NULL"):
        try:
            data = json.loads(((Path(r["dir"]) if r["dir"] else p.runs / str(r["id"])) / "result.json").read_text())
        except (OSError, ValueError):
            continue
        arts = data.get("artifacts") if isinstance(data, dict) else None
        out += [(r["task"], a) for a in arts if isinstance(a, str)] if isinstance(arts, list) else []
    return out


def _existing(entry: str, bases: list[Path]) -> list[Path]:
    """The files an artifact entry names. Entries may be absolute or relative to one of `bases`,
    may be globs (tmp/*.pt), and may carry trailing text ("out.bin (the result)", "run.log:12"),
    so the longest leading part that exists wins."""
    import glob
    words = entry.strip().split()
    for n in range(len(words), 0, -1):
        text = " ".join(words[:n])
        for cand in dict.fromkeys((text, text.rstrip(".,;:)]}'\"`"), re.sub(r"(:\d+)+[.,;:]?$", "", text))):
            cand = cand.strip("'\"`(")
            if not cand or "://" in cand:
                continue
            q = Path(cand).expanduser()
            for full in ([q] if q.is_absolute() else [b / q for b in bases]):
                try:
                    if full.exists():
                        return [full]
                    found = [Path(m) for m in glob.glob(str(full), recursive=True)] if any(
                        c in cand for c in "*?[") else []
                    if found:
                        return found
                except OSError:
                    continue
    return []


def handoff_artifacts(p: Project, task_id: int, path: Path, ignored: set[str] | None = None,
                      entries: list[tuple[int, str]] | None = None) -> list[str]:
    """Hand-off artifacts (any task's result.json `artifacts`, see handoff_paths) that still exist
    inside this task's worktree and that git ignores, relative to the worktree. An entry is read
    relative to its own task's worktree or the project. `git worktree remove` deletes ignored files,
    and only those: tracked ones are on the branch, other untracked ones keep the worktree. A named
    directory git does not ignore wholly gives only the ignored entries inside it, never itself, so
    its tracked files are never archived (and so never taken out of the worktree)."""
    ignored = _ignored(path) if ignored is None else ignored
    if not ignored:
        return []
    root = path.resolve()
    found: list[str] = []
    for tid, entry in handoff_paths(p) if entries is None else entries:
        for full in _existing(entry, [path if tid == task_id else p.worktrees / f"t{tid}", p.root, p.base]):
            try:
                rel = full.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if rel == ".":
                continue
            if any(rel == e or rel.startswith(e + "/") for e in ignored):
                hits = [rel]
            else:
                hits = sorted(e for e in ignored if e.startswith(rel + "/"))
            found += [h for h in hits if h not in found]
    return found


def _caches(listed: set[str], names: list[str] | None = None) -> set[str]:
    """The cache entries among a worktree's ignored ones (`listed`, as _ignored gives them): an
    ignored entry named like one of `names` (null: CACHE_DIRS), or the first such directory in an
    ignored entry's path that git lists itself."""
    import fnmatch
    pats = CACHE_DIRS if names is None else names
    found: set[str] = set()
    for entry in listed:
        parts = entry.split("/")
        for i, part in enumerate(parts):
            prefix = "/".join(parts[:i + 1])
            if prefix in listed and any(fnmatch.fnmatchcase(part, pat) for pat in pats):
                found.add(prefix)
                break
    return found


def clear_caches(path: Path, names: list[str] | None = None, keep: list[str] = ()) -> list[str]:
    """Delete ignored build and cache directories in a worktree. A cache-named directory goes only
    when git ignores it wholly; else just the ignored entries named like one inside it. Nothing that
    is, holds or lies in a path of `keep` (hand-off artifacts) goes. Returns what went."""
    import shutil
    listed = _ignored(path)
    if listed is None:
        return []
    found = _caches(listed, names)
    gone = []
    for rel in sorted(found):
        if any(rel.startswith(g + "/") for g in gone) or any(
                k == rel or k.startswith(rel + "/") or rel.startswith(k + "/") for k in keep):
            continue
        target = path / rel
        try:
            if target.is_symlink() or not target.is_dir():
                target.unlink()
            else:
                shutil.rmtree(target)
            gone.append(rel)
        except FileNotFoundError:
            continue
        except OSError:
            pass
    return gone


def needers(task: dict, open_tasks: list[dict]):
    """The unfinished tasks that may still need this task's worktree, in order: each depends on or
    continues the task, or its spec names the task's branch or id (#12, t12, task 12, worktrees/t12)."""
    from .db import dependency_ids
    tid, branch = task["id"], task.get("branch")
    named = re.compile(rf"(?<![\w.-])(?:#|t|task\s+){tid}(?!\d)"
                       + (rf"|(?<![\w/.-]){re.escape(branch)}(?![\w/-])" if branch else ""), re.I)
    for t in open_tasks:
        if t["id"] != tid and (tid in dependency_ids(t) or continues_id(t) == tid or named.search(t.get("spec") or "")):
            yield t


def needed_by(task: dict, open_tasks: list[dict]) -> dict | None:
    """The first unfinished task that may still work in this task's worktree (a review that runs
    `ttp push` there, say): it depends on or continues the task, or its spec names the task's
    branch or id (#12, t12, task 12, worktrees/t12)."""
    return next(needers(task, open_tasks), None)


def may_work_in(task: dict, user: dict) -> bool:
    """Whether `user`, an unfinished task that needs `task`, may work in task's worktree rather than
    only read its commits: a code task (it may branch from it), a review (it runs `ttp push` there),
    a task continuing it, one whose spec names the worktree's path, and a row whose kind is not
    known."""
    kind = user.get("kind")
    return (not kind or kind in ("code", "review") or continues_id(user) == task["id"]
            or task["id"] in worktree_refs(user.get("spec")))


def reader_hold(p: Project, task: dict, users: list[dict], path: Path, memo: dict | None = None) -> str | None:
    """Whether the tasks that need `task` (needers) still hold its worktree at `path`: "" when one may
    work in it (may_work_in) or the task kept no branch; else, all of them only reading its commits
    from its kept branch, a clause saying what removing it would lose (changes not committed, commits
    not landed); None when nothing (it is clean and landed: its branch and the push branch keep them).
    `memo` (the daemon's sweeps share one: path -> (key, checked, answer)) keeps that git-read answer
    while the task, its needers, whether it landed and the worktree's HEAD, index and reflog are
    unchanged, for at most READER_RECHECK_S; a removal still inspects the worktree itself."""
    if not task.get("branch") or any(may_work_in(task, u) for u in users):
        return ""
    if memo is None:
        return _reader_loss(p, task, path)
    from .tried import landed_tasks
    gd = _gitdir(path)

    # The push branch tip is not in the key: commits that reach it with no landing record keep the hold
    # up to READER_RECHECK_S longer, which only keeps the worktree.
    def key() -> tuple:   # read after the git reads too: `git status` may rewrite the index
        stats = []
        for name in ("HEAD", "index", "logs/HEAD"):
            try:
                st = (gd / name).stat() if gd else None
                stats.append(st and (st.st_mtime_ns, st.st_size))
            except OSError:
                stats.append(None)
        return (task["id"], task.get("updated"), task["branch"], task["id"] in landed,
                tuple((u["id"], u["status"]) for u in users), tuple(stats))
    landed = landed_tasks(p.db)
    seen = memo.get(str(path))
    if seen and seen[0] == key() and time.time() - seen[1] < READER_RECHECK_S:
        return seen[2]
    why = _reader_loss(p, task, path)
    memo[str(path)] = (key(), time.time(), why)
    return why


def _reader_loss(p: Project, task: dict, path: Path) -> str | None:
    """reader_hold's git reads: what removing the worktree at `path` would lose, or None."""
    if inspect(path)["why"]:
        return "; it holds work that is not committed"
    from .tried import landed_tasks
    if task["id"] in landed_tasks(p.db):
        return None
    try:
        head = _git(path, "rev-parse", "HEAD", check=False)
        if head and is_ancestor(p, head, resolve_base(p)):
            return None
    except (RuntimeError, OSError, subprocess.SubprocessError):
        pass
    return "; its commits have not landed"


# What needed_by's pattern matches, read once per spec: a task id named as #12, t12 or task 12, and the
# runs of branch characters a branch name must start (and end at the end of, or before a dot in).
_NAMED_ID = re.compile(r"(?<![\w.-])(?:#|t|task\s+)(\d+)", re.I)
_BRANCH_RUN = re.compile(r"[\w/.-]+")
# Longest branch the index keeps a run's prefixes for; a longer one is matched by needed_by's pattern.
_BRANCH_INDEX_MAX = 255


class NeededIndex:
    """needed_by for many tasks against one list of unfinished tasks, in time linear in their specs:
    each spec is scanned once for the ids and branch prefixes it names, and its dependencies and
    `continues:` label are read once. needed(task) is needed_by(task, open_tasks), the same task.
    A branch with characters other than ASCII letters, digits, _/.- or longer than _BRANCH_INDEX_MAX, and a spec whose branch-like
    runs hold other characters (where case-insensitive matching is not plain ASCII), fall back to
    needed_by's own pattern."""

    def __init__(self, open_tasks: list[dict]):
        from .db import dependency_ids
        self.tasks = list(open_tasks)
        self.ids: dict = {}       # an id (int, from depends_on or continues:) -> indexes of the tasks
        self.named: dict = {}     # an id as named in a spec (its digits) -> indexes
        self.branches: dict = {}  # a lower-cased branch prefix -> indexes
        self.odd: list[int] = []  # indexes whose spec has a non-ASCII branch-like run
        for i, t in enumerate(self.tasks):
            spec = t.get("spec") or ""
            for k in {*dependency_ids(t), continues_id(t)} - {None}:
                self.ids.setdefault(k, []).append(i)
            for k in {m.group(1) for m in _NAMED_ID.finditer(spec)}:
                self.named.setdefault(k, []).append(i)
            prefixes, odd = set(), False
            for m in _BRANCH_RUN.finditer(spec):
                run = m.group(0)
                if not run.isascii():
                    odd = True
                    continue
                low = run.lower()
                prefixes.update(low[:j] for j, c in enumerate(low[:_BRANCH_INDEX_MAX + 1]) if c == ".")
                if len(low) <= _BRANCH_INDEX_MAX:
                    prefixes.add(low)
            for k in prefixes:
                self.branches.setdefault(k, []).append(i)
            if odd:
                self.odd.append(i)

    def needed(self, task: dict) -> dict | None:
        tid, branch = task["id"], task.get("branch")
        hits = set(self.ids.get(tid, ())) | set(self.named.get(str(tid), ()))
        if branch:
            if branch.isascii() and len(branch) <= _BRANCH_INDEX_MAX and _BRANCH_RUN.fullmatch(branch):
                hits.update(self.branches.get(branch.lower(), ()))
                scan = self.odd
            else:
                scan = range(len(self.tasks))
            pat = re.compile(rf"(?<![\w/.-]){re.escape(branch)}(?![\w/-])", re.I)
            hits.update(i for i in scan if i not in hits and pat.search(self.tasks[i].get("spec") or ""))
        return next((self.tasks[i] for i in sorted(hits) if self.tasks[i]["id"] != tid), None)


# A task worktree's path in a probe: <root>/tt-project/worktrees/t<id>, or relative from the project root.
WORKTREE_REF = re.compile(r"(?<![\w.-])worktrees/t(\d+)(?![\w-])")


def worktree_refs(text: str | None, own: int | None = None) -> list[int]:
    """The ids of the task worktrees `text` (a probe) names by path, its own task `own` left out."""
    return sorted({int(m.group(1)) for m in WORKTREE_REF.finditer(text or "")} - {own})


def probe_hold_text(tid: int, probe: str | None) -> str | None:
    """One line saying which other tasks' worktrees task `tid`'s probe reads (probed_by keeps them
    from pruning while it waits), or None when it reads none."""
    refs = worktree_refs(probe, tid)
    return (f"task {tid} retry_when reads the worktree of task(s) {', '.join(f'#{r}' for r in refs)}: "
            f"kept from pruning while it waits") if refs else None


def probed_by(task: dict, open_tasks: list[dict]) -> dict | None:
    """The first unfinished task whose probe (its waiting hand-off's retry_when, or its start_when)
    reads this task's worktree: removing the worktree would leave that probe failing forever."""
    from .db import deferral, load_result
    for t in open_tasks:
        if t["id"] == task["id"]:
            continue
        probes = (load_result(t.get("result")).get("retry_when"), deferral(t).get("when"))
        if any(isinstance(pr, str) and task["id"] in worktree_refs(pr, t["id"]) for pr in probes):
            return t
    return None


# A `cd <dir>` that starts a command in a probe (at its start or after &&, ||, ;, | or a newline).
CD_TARGET = re.compile(r"(?:^|&&|\|\||[;|(\n])\s*cd\s+('[^']*'|\"[^\"$`]*\"|[^\s;&|()'\"$`]+)(?=[\s;&|)]|$)")


def missing_cd_worktree(probe: str | None, p: Project) -> str | None:
    """The first `cd` target in `probe` that lies in a task worktree under this project's worktrees
    folder which no longer exists (pruned), or None. Such a probe can never pass: `cd` fails, and
    under bash (or with `|| exit 1`) that reads as "not yet" forever. A directory a job may still
    make is not one of these: worktrees are made only by the harness, at a task's start."""
    root = p.worktrees.resolve()
    for m in CD_TARGET.finditer(probe or ""):
        arg = m.group(1).strip("'\"")
        target = Path(os.path.expanduser(arg))
        target = (target if target.is_absolute() else p.root / target).resolve()
        if target == root or root not in target.parents:
            continue
        top = root / target.relative_to(root).parts[0]
        if re.fullmatch(r"t\d+", top.name) and not top.exists():
            return str(target)
    return None


# A finished task's worktree stays at least this long, and while the coordinator has not yet seen how
# the task ended: the review that pushes from it is often queued only after that.
FINISH_GRACE_S = 3600


_HOLDER_STATUS = re.compile(r"\b(task #\d+) \([\w-]+\)")


def keep_key(why: str | None) -> str | None:
    """A keep reason without its holder task's status, so the daemon logs a worktree's reason again
    when the holder changes, not each time that task goes queued, running or pushing."""
    return _HOLDER_STATUS.sub(r"\1", why) if why else why


def _pushing_in(p: Project, path: Path, pushes: list[dict] | None = None) -> bool:
    """Whether a detached `ttp push` of this project runs or waits in `path`; `pushes` is a sweep's one
    push.running() snapshot (None: read them now)."""
    from .push import running
    return any(Path(m.get("repo") or "/").resolve() == path for m in (running(p) if pushes is None else pushes))


def held_by(p: Project, task: dict, open_tasks: list[dict], now: float, path: Path | None = None,
            pushes: list[dict] | None = None, memo: dict | None = None) -> str | None:
    """Why a finished task's worktree (or another worktree of the task, at `path`) must stay
    untouched for now, or None. `pushes`: a sweep's one push.running() snapshot (None: read them now);
    `memo`: reader_hold's."""
    path = (path or p.worktrees / f"t{task['id']}").resolve()
    if _pushing_in(p, path, pushes):
        return "a detached `ttp push` runs in it"
    user = probed_by(task, open_tasks)
    if user:
        return f"task #{user['id']} ({user['status']}) waits on a probe that reads it"
    users = list(needers(task, open_tasks))
    if users and (why := reader_hold(p, task, users, path, memo)) is not None:
        user = next((u for u in users if may_work_in(task, u)), users[0])
        return f"task #{user['id']} ({user['status']}) may still use it{why}"
    if p.db.one("SELECT id FROM events WHERE task=? AND status='queued' AND kind!=? LIMIT 1",
                (task["id"], DIRTY_EVENT)):
        return "the coordinator has not yet seen how it ended"
    if now - float(task["updated"] or now) < FINISH_GRACE_S and not review_over(p, task):
        return f"it ended under {FINISH_GRACE_S // MINUTE_S} min ago; kept for a review"
    return None


def run_held(p: Project, w: dict, task: dict | None, open_tasks: list[dict], now: float,
             older_than_s: float = 0, pushes: list[dict] | None = None, memo: dict | None = None) -> str | None:
    """Why the worktree `w` in a run directory (see run_worktrees) must stay for now, or None: no run
    of this project owns it, its run is still going, its task is still open, its run ended under
    FINISH_GRACE_S (or `older_than_s`) ago, or the task's own worktree would be held (held_by)."""
    run = w["run"]
    if run is None:
        return "no run of this project owns its folder"
    if run["status"] == "running" or not run["ended"]:
        return f"its run #{run['id']} is still going"
    if task and task["status"] not in TERMINAL_TASK_STATES:
        return f"its task #{task['id']} ({task['status']}) is still open"
    age, grace = now - float(run["ended"]), max(FINISH_GRACE_S, older_than_s)
    if age < grace:
        return f"its run #{run['id']} ended under {grace / HOUR_S:g} h ago"
    if task:
        return held_by(p, task, open_tasks, now, path=w["path"], pushes=pushes, memo=memo)
    if _pushing_in(p, w["path"], pushes):
        return "a detached `ttp push` runs in it"
    return None


def review_over(p: Project, task: dict) -> bool:
    """Whether the review a finished task's worktree is kept for is over: the task is itself a
    review, or a review of it has ended (passed or failed) and the coordinator has seen that. A failed
    review's fix continues the task, so needed_by keeps the worktree for it."""
    from .db import dependency_ids
    if task.get("kind") == "review":
        return True
    rows = p.db.q("SELECT id, depends_on FROM tasks WHERE kind='review' AND status IN (%s) AND depends_on LIKE ?"
                  % ",".join("?" * len(TERMINAL_TASK_STATES)), (*TERMINAL_TASK_STATES, f"%{task['id']}%"))
    return any(task["id"] in dependency_ids(r) and not p.db.one(
        "SELECT id FROM events WHERE task=? AND status='queued' LIMIT 1", (r["id"],)) for r in rows)


def _listing(d: Path) -> set[str] | None:
    """The names in folder `d`, or None when it is missing or unreadable."""
    try:
        return set(os.listdir(d))
    except OSError:
        return None


def gone_kept(p: Project) -> list[dict]:
    """The project repository's worktree records that keep() locked (KEEP_LOCK) whose folder is really
    gone (deleted outside the harness): no prune removes a locked record, so its branch would stay
    'already checked out' for good. Only a record under p.worktrees or the runs dir, both readable,
    whose own parent folder is listed and lacks it: a missing or unreadable parent is a partial view,
    and its record stays. Call only where the whole tree is in view (the daemon's sweep)."""
    bases = [b.resolve() for b in (p.worktrees, p.runs) if _listing(b) is not None]
    out = []
    for rec in _worktree_records(p).values():
        if not (rec["locked"] or "").startswith(KEEP_LOCK):
            continue
        path = Path(rec["path"])
        if not any(path.is_relative_to(b) and path != b for b in bases):
            continue
        names = _listing(path.parent)
        if names is not None and path.name not in names and not os.path.lexists(path):
            out.append(rec)
    return out


def _forget_gone(p: Project, dry_run: bool) -> list[dict]:
    """Unlock and drop each gone_kept() record (that one record only: `git worktree remove` of a
    missing folder deletes just its admin dir), so its branch can be checked out again. Results as
    sweep's, with `gone` set."""
    out = []
    for rec in gone_kept(p):
        m = re.fullmatch(r"t(\d+)", Path(rec["path"]).name)
        res = {"task": int(m.group(1)) if m else None, "path": rec["path"], "branch": rec["branch"],
               "status": "gone", "updated": None, "cleared": [], "gone": True, "why": None}
        if not dry_run:
            try:
                _git(p.root, "worktree", "unlock", rec["path"], timeout=git_timeout(p))
                _git(p.root, "worktree", "remove", rec["path"], timeout=git_timeout(p))
            except Exception as e:
                res["why"] = f"error: {e}"[:300]
        out.append(res)
    return out


HARNESS_LOCKS = ("initializing",)   # worktree lock reasons git or the harness sets; cleared once stale
# The daemon's sweep (full_view) runs within its tick: each git read it makes (inspect's too) ends
# within SWEEP_GIT_S, and none starts on another worktree past SWEEP_BUDGET_S; the rest are deferred
# to the next timed sweep (the next tick for a forced one). A git read that times out keeps its worktree (`why` 'error: ...'), never removes it.
SWEEP_GIT_S = 5.0
SWEEP_BUDGET_S = 5.0
BUDGET_SPENT = "the sweep's time budget is spent: checked at the next sweep"
READER_RECHECK_S = 1800   # reader_hold's memo: its git answer is read again after this, unchanged or not
ARCHIVE_MAX_MB = 200   # disk.worktree_archive_max_mb: unnamed untracked files archived per task, the rest dropped


def _small_logs(path: Path, limit: int = SMALL_LOG_FILES) -> list[str]:
    """Ignored *.log files of at most archive.LOG_MAX_MB each (up to `limit`), relative to the worktree:
    `git worktree remove` would delete them, and they are cheap to keep."""
    from . import archive
    out = []
    for f in archive.files_of(path, sorted(_ignored(path) or [])):
        try:
            if f.endswith(".log") and not (path / f).is_symlink() and (path / f).stat().st_size <= archive.LOG_MAX_MB * BYTES_PER_MB:
                out.append(f)
        except OSError:
            continue
        if len(out) >= limit:
            break
    return out


def _users(path: Path) -> list[int]:
    """Live processes whose working directory is in `path` (from /proc; none known without it)."""
    root = path.resolve()
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return []
    out = []
    for pid in pids:
        try:
            cwd = Path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            continue
        if cwd == root or root in cwd.parents:
            out.append(int(pid))
    return out


class _Sweeper:
    """One sweep's options and running state: sweep documents the rules, each method keeps one of them."""

    DEFERRED = "archiving deferred to a later sweep (each daemon tick step archives at most one worktree)"

    def __init__(self, p: Project, stop: float | None, *, older_than_s, names, skip, leftovers_max_mb, archive_max_mb,
                 patch_tracked, archive_limit, deadline, reserve_bytes, progress, dry_run, skip_run, full_view,
                 reader_memo) -> None:
        self.p, self.stop, self.out = p, stop, []
        self.older_than_s, self.names, self.skip, self.skip_run = older_than_s, names, skip, skip_run   # sweep's options
        self.leftovers_max_mb, self.archive_max_mb, self.patch_tracked = leftovers_max_mb, archive_max_mb, patch_tracked
        self.archive_limit, self.deadline, self.reserve_bytes = archive_limit, deadline, reserve_bytes
        self.progress, self.dry_run, self.full_view, self.reader_memo = progress, dry_run, full_view, reader_memo
        self.now = time.time()
        self.entries = None
        self.records: dict | None = None
        self.archived = 0
        self.pushes_now: list[list[dict]] = []
        self.limit = LEFTOVERS_MAX_MB if self.leftovers_max_mb is None else float(self.leftovers_max_mb)
        self.cap = ARCHIVE_MAX_MB if self.archive_max_mb is None else max(float(self.archive_max_mb), 0.0)
        self.open_tasks = p.db.q("SELECT id, kind, status, spec, depends_on, labels, result FROM tasks WHERE status NOT IN (%s)"
                                 % ",".join("?" * len(TERMINAL_TASK_STATES)), TERMINAL_TASK_STATES)

    def costly_ok(self) -> bool:
        return self.dry_run or ((self.archive_limit is None or self.archived < self.archive_limit)
                                and (self.deadline is None or time.time() < self.deadline))

    def pushes(self) -> list[dict]:
        """The detached pushes, read once per sweep (not once per worktree); a removal rechecks live."""
        if not self.pushes_now:
            from .push import running
            self.pushes_now.append(running(self.p))
        return self.pushes_now[0]

    def entries_now(self):
        if self.entries is None:
            self.entries = handoff_paths(self.p)
        return self.entries

    def over_budget(self, res: dict) -> bool:
        if self.stop is None or time.monotonic() <= self.stop:
            return False
        self.out.append({**res, "why": BUDGET_SPENT, "deferred": True})
        return True

    def targets(self) -> list[tuple[Path, dict | None, dict | None]]:
        """(path, task, run worktree or None): finished tasks' worktrees, then the ones inside finished runs."""
        p, found = self.p, []
        for path in sorted(p.worktrees.iterdir()) if p.worktrees.is_dir() else []:
            m = re.fullmatch(r"t(\d+)", path.name)
            task = p.db.task(int(m.group(1))) if m else None
            if (not task or task["status"] not in TERMINAL_TASK_STATES
                    or self.now - float(task["updated"] or self.now) < self.older_than_s or self.skip(task)
                    or p.db.one("SELECT id FROM runs WHERE task=? AND status='running' LIMIT 1", (task["id"],))):
                continue
            found.append((path, task, None))
        for w in run_worktrees(p):
            tid = (w["run"] or {}).get("task")
            if not self.skip_run(w):
                found.append((w["path"], p.db.task(tid) if tid else None, w))
        return found

    def admit(self, path: Path, w: dict | None) -> tuple[dict | None, str | None, bool] | str | None:
        """(git's record, the lock reason, whether it is half-made) for a worktree this sweep may touch;
        None when it is not a worktree; the enclosing checkout's top folder when it is a plain folder inside one
        (git reads there would give that checkout's status)."""
        if w is not None:
            rec = w["rec"]
        else:
            if self.records is None:
                try:
                    self.records = _worktree_records(self.p)
                except Exception:
                    self.records = {}
            rec = _record_of(self.records, path)
        lock = rec["locked"] if rec else None
        half = lock is not None and lock.startswith(HARNESS_LOCKS) and not _has_git_entry(path, file=True)
        # git's own record (one `git worktree list` for all) and a .git entry say it is a worktree without
        # a git call per worktree; only one git does not list (another repository's, a prunable one) runs is_git
        if not half and not (rec and not rec["prunable"] and _has_git_entry(path)):
            try:
                top = _git(path, "rev-parse", "--show-toplevel", check=False)
            except (OSError, subprocess.SubprocessError):
                return None
            if not top:
                return None
            if Path(top).resolve() != path.resolve():
                return top
        if w is None and lock is None and not self.dry_run:
            keep(path)   # one made before keep() existed: from now on no partial-view prune orphans it
        elif w is not None and (lock or "").startswith(KEEP_LOCK) and not self.dry_run:
            unkeep(path)   # a run-folder worktree stays unlocked, so its worker can remove it itself
        if (lock or "").startswith(KEEP_LOCK):
            lock = None   # the harness's own keep lock: remove_path lifts it if the worktree goes
        return rec, lock, half

    @staticmethod
    def result(path: Path, task: dict | None, w: dict | None, rec: dict | None) -> dict:
        if w is None:
            return {"task": task["id"], "path": str(path), "branch": task["branch"], "status": task["status"],
                    "updated": task["updated"], "cleared": []}
        run = w["run"] or {}
        return {"task": task["id"] if task else None, "run": run.get("id"), "path": str(path),
                "branch": rec["branch"] or (task or {}).get("branch"),
                "status": (task or run).get("status") or "?", "updated": run.get("ended"), "cleared": []}

    def held(self, path: Path, task: dict | None, w: dict | None, res: dict) -> bool:
        """Whether something still wants the worktree (reported with `held` set)."""
        p = self.p
        try:   # held_by may inspect (reader_hold): a git read that timed out keeps the worktree
            why = held_by(p, task, self.open_tasks, self.now, pushes=self.pushes(), memo=self.reader_memo) if w is None else \
                run_held(p, w, task, self.open_tasks, self.now, self.older_than_s, self.pushes(), self.reader_memo)
        except subprocess.TimeoutExpired as e:
            self.out.append({**res, "why": f"error: {e}"[:300]})
            return True
        users = [] if why else _users(path)
        if users:
            why = f"process {users[0]} runs in it" + (f" (+{len(users) - 1} more)" if len(users) > 1 else "")
        if why:
            self.out.append({**res, "held": True, "why": why})
        return bool(why)

    def one(self, path: Path, task: dict | None, w: dict | None) -> None:
        """Sweep one worktree: one result appended to `out`."""
        admitted = self.admit(path, w)
        if admitted is None:
            return
        if isinstance(admitted, str):
            self.out.append({**self.result(path, task, w, w["rec"] if w else None), "plain": True,
                             "why": f"no git worktree: a plain folder inside the checkout at {admitted}"})
            return
        rec, lock, half = admitted
        res = self.result(path, task, w, rec)
        if self.over_budget(res) or self.held(path, task, w, res):
            return
        self.progress()
        try:
            if not self._work(path, task, w, res, rec, lock, half):
                self.out.append(res)
        except Exception as e:
            res["why"] = f"error: {e}"[:300]
            self.out.append(res)

    def _stale_lock(self, path: Path, w: dict | None, res: dict, rec: dict | None, lock: str, half: bool) -> bool:
        """A locked worktree: only a stale lock git or the harness set is cleared. True once reported."""
        if not lock.startswith(HARNESS_LOCKS):
            self.out.append({**res, "why": f"locked ({lock or 'no reason given'}): only a stale lock git "
                                           f"or the harness set is cleared"})
            return True
        res["unlocked"] = lock
        if not self.dry_run:
            if half:
                _clear_partial(self.p, path, rec, w["repo"] if w else None)
            else:
                _git(w["repo"] if w else self.p.root, "worktree", "unlock", str(path), timeout=git_timeout(self.p))
        if half:
            self.out.append({**res, "why": None, "half": True})
        return half

    @staticmethod
    def _beyond(files: list[str], arts: list[str]) -> list[str]:
        """The files that are no hand-off artifact and sit under none."""
        return [f for f in files if not any(f == a or f.startswith(a + "/") for a in arts)]

    def _classify(self, path: Path, task: dict | None, w: dict | None, res: dict) -> tuple | None:
        """Clear caches and sort the worktree's files: (why it stays or None, hand-off files, other files to
        keep, tracked patch, inspect); None once reported as deferred."""
        from . import archive
        tid = task["id"] if task else None
        entries = self.entries_now()
        arts = handoff_artifacts(self.p, tid, path, entries=entries)
        res["cleared"] = [] if self.dry_run else clear_caches(path, self.names, keep=arts)
        info = inspect(path)
        why = info["why"]
        others: list[str] = []
        patch = None
        if info["dirty"] == "tracked" and self.patch_tracked and task and task["status"] in ("done", "cancelled") \
                and _git(path, "for-each-ref", "--count=1", "--contains", "HEAD", "refs/heads", "refs/remotes",
                         check=False).strip():
            if not self.costly_ok():
                self.out.append({**res, "why": self.DEFERRED, "deferred": True})
                return None
            patch = archive.tracked_patch(path)
            res["patched"] = info["tracked"]
            untracked = _git(path, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
            untracked = [u for u in untracked if u]
            arts += handoff_artifacts(self.p, tid, path, ignored=set(untracked), entries=entries)
            others = self._beyond(untracked, arts)
            why = None
        elif info["dirty"] == "tracked":
            res.update(tracked=info["tracked"], fingerprint=info["fingerprint"])
        elif info["dirty"] == "untracked" and self.limit <= 0:
            why = (f"uncommitted untracked files only ({len(info['untracked'])}); moving them out is off "
                   f"(disk.worktree_leftovers_max_mb)")
        elif info["dirty"] == "untracked":
            untracked = info["untracked"]
            arts += handoff_artifacts(self.p, tid, path, ignored=set(untracked), entries=entries)
            others = self._beyond(untracked, arts)
            why = None
            home = self.p.runs / str(w["run"]["id"]) if w else last_run_dir(self.p, task["id"])
            size, run = (_size(path, others), home) if others else (0, None)
            if others and size <= self.limit * BYTES_PER_MB and run is not None:
                res["moved"] = {"files": len(others), "bytes": size, "to": str(run / LEFTOVERS_DIR)}
                if not self.dry_run:
                    move_leftovers(path, others, run / LEFTOVERS_DIR)
                others = []
        if why is None:
            others += [f for f in self._beyond(_small_logs(path), arts) if f not in others]
        return why, arts, others, patch, info

    def _store(self, path: Path, task: dict, res: dict, arts: list, others: list, patch, info: dict) -> bool:
        """Archive the files that are not in git. True when it did not fit (reported)."""
        from . import archive
        if not self.dry_run:
            self.archived += 1
        try:
            res["archived"] = (archive.plan(path, arts, others, self.cap, patch) if self.dry_run else archive.store(
                self.p, task, path, arts, others, self.cap, head=_git(path, "rev-parse", "HEAD", check=False),
                patch=patch, tracked=res.get("patched") or [], reserve_bytes=self.reserve_bytes,
                progress=self.progress))
        except archive.NoRoom as e:
            self.archived -= 1   # nothing was written: it does not use up the step's archiving
            if res.pop("patched", None):
                res.update(tracked=info["tracked"], fingerprint=info["fingerprint"])
            self.out.append({**res, "why": str(e)})
            return True
        except Exception:
            if not self.dry_run:
                self.archived -= 1   # failed (store rolled it back): the next worktree gets the slot
            raise
        return False

    def _work(self, path: Path, task: dict | None, w: dict | None, res: dict, rec: dict | None,
              lock: str | None, half: bool) -> bool:
        """Archive what is not in git, then remove the worktree. True once it has reported itself."""
        from . import archive
        p = self.p
        if not self.dry_run and task and archive.task_dir(p, task["id"]).is_dir():
            archive.recover(p, task["id"])
        if lock is not None and self._stale_lock(path, w, res, rec, lock, half):
            return True
        staged = self._classify(path, task, w, res)
        if staged is None:
            return True
        why, arts, others, patch, info = staged
        if why is None and (arts or others or patch):
            if task is None:
                why = f"no task to archive its {len(arts) + len(others)} file(s) under"
            elif not self.costly_ok():
                self.out.append({**res, "why": self.DEFERRED, "deferred": True})
                return True
            elif self._store(path, task, res, arts, others, patch, info):
                return True
        if why is None and not self.dry_run and not patch and (res.get("moved") or res.get("archived")):
            why = keep_reason(path)
        if why is None and not self.dry_run and _pushing_in(p, Path(path).resolve()):
            why, res["held"] = "a detached `ttp push` runs in it", True   # began after the snapshot
        res["why"] = why
        if why is None and not self.dry_run:
            if w is not None:
                remove_path(w["repo"], path, force=bool(patch), timeout=git_timeout(p))
            else:
                remove(p, task["id"], force=bool(patch))
        return False

    def strays(self) -> None:
        """Worktrees workers made elsewhere under the project root, swept last."""
        for w in stray_worktrees(self.p):
            if self.skip_run(w):
                continue
            res = {"task": w["task"], "run": None, "stray": True, "path": str(w["path"]),
                   "branch": w["rec"]["branch"], "status": "?", "updated": None, "cleared": []}
            if self.over_budget(res):
                continue
            self.progress()
            entries = self.entries_now()
            try:
                self.out.append(_sweep_stray(self.p, w, self.open_tasks, self.now, self.older_than_s, entries,
                                             self.dry_run, self.pushes()))
            except Exception as e:
                self.out.append({**res, "why": f"error: {e}"[:300]})

    def finish(self) -> list[dict]:
        if not self.dry_run:
            try:
                prune_rebase_starts(self.p, self.open_tasks)
            except Exception:
                pass
        if self.full_view:
            try:
                self.out += _forget_gone(self.p, self.dry_run)
            except Exception:   # git's records unreadable now: the next sweep tries again
                pass
        self.strays()
        return self.out


def sweep(p: Project, *, older_than_s: float = 0, names: list[str] | None = None,
          skip=lambda task: False, leftovers_max_mb: float | None = None, archive_max_mb: float | None = None,
          patch_tracked: bool = False, archive_limit: int | None = None, deadline: float | None = None,
          reserve_bytes: float = 0, progress=lambda: None, dry_run: bool = False,
          skip_run=lambda w: False, full_view: bool = False, reader_memo: dict | None = None) -> list[dict]:
    """Tidy the worktrees of finished tasks (done, failed, cancelled) with no run or process still
    going, and the worktrees workers made inside finished runs' directories (run_worktrees; reported
    with `run` set, kept while run_held says so; `skip_run(w)` leaves one out): clear their build and
    cache directories, then remove each one whose removal loses nothing
    (see keep_reason). A worktree that may still be wanted (see held_by: an unfinished task needs it,
    the coordinator has not seen the finish yet, or it ended under FINISH_GRACE_S ago and its review
    is not over) is left as it is, and reported with `held` set.
    Files outside git go first: hand-off artifacts (any task's result.json `artifacts`, see
    handoff_artifacts; ignored or untracked) are archived (archive.store, state/archive/tasks/<id>/,
    reported in `archived`). Other untracked files (HEAD on a branch) move to the last run's
    directory when they total at most `leftovers_max_mb` (see leftovers; reported in `moved`); larger
    ones are listed in the archive's manifest and kept there up to `archive_max_mb` (None:
    ARCHIVE_MAX_MB), smallest first, the rest dropped. Small ignored logs (*.log up to
    archive.LOG_MAX_MB each) are archived with them. With `patch_tracked` (the disk guard's sweep,
    `ttp prune --patch-tracked`), a done or cancelled task's tracked changes go into a binary patch
    verified to apply to its head (archive.tracked_patch) and the worktree is removed, when that head
    is on a branch. `leftovers_max_mb` 0 or less keeps the worktree
    of untracked files as it is. One with modified tracked files is kept and reported with `tracked`
    (paths) and `fingerprint`. A stale lock git or the harness set (HARNESS_LOCKS: a `git worktree
    add` that never finished) is cleared (`unlocked`); a half-made worktree goes. Any other lock keeps
    the worktree. Branches stay, so a task that `continues` one starts from its commits. `dry_run`
    changes nothing and reports what a sweep would do (`why` None: it would go). Worktrees workers made
    elsewhere under the project root (stray_worktrees) are swept last (_sweep_stray), reported with
    `stray` set (and `run` None; `skip_run(w)` leaves one out). One sweep at a time
    per project; a busy lock returns no results.
    Removing, unlocking and clearing caches is cheap and always done. Archiving (hashing, compressing,
    patching) is the costly part: `archive_limit` caps how many worktrees one call archives, and none
    starts after `deadline` (a time.time()); the others are kept with `deferred` set, for a later
    call (the daemon archives one per tick step, `ttp prune` all). `progress()` is called per worktree
    and, while archiving, per file. An archive that does not fit with `reserve_bytes` free on
    state/'s filesystem is skipped and the worktree kept (archive.NoRoom; `why` names the sizes); an
    archiving cut off part way is finished or rolled back first (archive.recover). Neither a skipped
    nor a failed archive (`why` 'error: ...') counts against `archive_limit`.
    `full_view` (the daemon, which sees the whole tree): a record keep() locked whose folder was
    deleted outside the harness is unlocked and dropped (gone_kept; reported with `gone` set), and the
    sweep is bounded by time (SWEEP_GIT_S, SWEEP_BUDGET_S): the worktrees it did not reach are reported
    `deferred` (`why` BUDGET_SPENT). `reader_memo`: reader_hold's memo, kept by the caller across sweeps."""
    import contextlib
    import fcntl
    if not p.worktrees.is_dir() and not p.runs.is_dir():
        return []
    p.state.mkdir(parents=True, exist_ok=True)
    fd = os.open(p.state / "prune.lock", os.O_RDWR | os.O_CREAT, PRIVATE_FILE_MODE)
    bound = contextlib.ExitStack()
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []
        if full_view:
            bound.enter_context(gitmemo.bounded(SWEEP_GIT_S))
        sw = _Sweeper(p, time.monotonic() + SWEEP_BUDGET_S if full_view else None,
            older_than_s=older_than_s, names=names, skip=skip, leftovers_max_mb=leftovers_max_mb,
            archive_max_mb=archive_max_mb, patch_tracked=patch_tracked, archive_limit=archive_limit,
            deadline=deadline, reserve_bytes=reserve_bytes, progress=progress, dry_run=dry_run,
            skip_run=skip_run, full_view=full_view, reader_memo=reader_memo)
        for path, task, w in sw.targets():
            sw.one(path, task, w)
        return sw.finish()
    finally:
        bound.close()
        os.close(fd)


_HEX = re.compile(r"\b[0-9a-f]{7,40}\b")


def reviewed_refs(p: Project, task: dict) -> list[str]:
    """What a review task reviews: named_refs, and the fix branches that build on them (fix_branches)."""
    refs = named_refs(p, task)
    return list(dict.fromkeys(refs + list(fix_branches(p, task, refs))))


# What follows a branch a review spec says it reviews: "branch B, head H", "B at H", "B rebased as H".
_SAID_HEAD = re.compile(r"(?:,?\s*head:?|\s+(?:rebased\s+)?(?:at|as))\s+([0-9a-f]{7,40})\b")


# A finished task's named refs, kept for _NAMED_MEMO_S: fix_branches asks for those of every earlier
# review a code task continues, on each dispatch and review sweep. With thousands of tasks, recomputing
# each one (a scan of the task table plus git ancestry calls) every tick ran every daemon step past its
# budget, so nothing was dispatched or reaped. A task that is still open is always computed afresh.
_NAMED_MEMO: dict[tuple, tuple[float, list[str]]] = {}
_NAMED_MEMO_S = 900.0
_NAMED_MEMO_MAX = 20000
_FINISHED = frozenset({"done", "failed", "cancelled", "superseded"})


def named_refs(p: Project, task: dict) -> list[str]:
    """_named_refs, remembered for a finished task (see _NAMED_MEMO)."""
    if task.get("status") not in _FINISHED or task.get("id") is None:
        return _named_refs(p, task)
    key = (str(getattr(p, "root", "")), task["id"], task.get("status"), task.get("spec") or "",
           str(task.get("depends_on") or ""), str(task.get("labels") or ""))
    now = time.monotonic()
    hit = _NAMED_MEMO.get(key)
    if hit and now - hit[0] < _NAMED_MEMO_S:
        return list(hit[1])
    refs = _named_refs(p, task)
    if len(_NAMED_MEMO) >= _NAMED_MEMO_MAX:
        _NAMED_MEMO.clear()
    _NAMED_MEMO[key] = (now, list(refs))
    return refs


def _named_refs(p: Project, task: dict) -> list[str]:
    """The branches of the tasks a review depends on, and the task branches and commit hashes its
    spec names. With such a branch, a spec-quoted hash counts only when it is on one of them (an
    ancestor of its head), builds on one (a descendant: a fix or a settled push conflict), or is the
    head the spec says it reviews ("branch B, head H", "B at H", "B rebased as H"): a spec often
    quotes other commits as evidence, and their files are not the change under review.
    When none of those branches resolves here, every quoted hash counts."""
    from .db import dependency_ids, names_branch
    spec = task.get("spec") or ""
    ids = [i for i in dependency_ids(task) if i is not None]
    # SQLite narrows the rows to the dependencies and the branches the spec contains (instr, in C), so
    # the Python check runs on those only: the cost does not grow with the project's task history.
    deps = ",".join(str(int(i)) for i in ids)
    branches = list(dict.fromkeys(
        r["branch"] for r in p.db.q("SELECT id, branch FROM tasks WHERE branch IS NOT NULL AND branch!='' AND ("
                                    + (f"id IN ({deps}) OR " if deps else "") + "instr(?, branch) > 0) ORDER BY id",
                                    (spec,))
        if r["id"] in ids or names_branch(spec, r["branch"])))
    hashes = list(dict.fromkeys(_HEX.findall(spec)))
    found = _resolve_refs(p, [c for b in branches for c in (b, f"origin/{b}")]) if hashes else {}
    heads = list(dict.fromkeys(h for b in branches if (h := found.get(b) or found.get(f"origin/{b}"))))
    if heads:
        said = {m.group(1) for b in branches for i in _find_all(spec, b)
                if (m := _SAID_HEAD.match(spec, i + len(b)))}
        hashes = _on_heads(p, hashes, heads, said)
    return list(dict.fromkeys(branches + hashes))


def _on_heads(p: Project, hashes: list[str], heads: list[str], said: set[str]) -> list[str]:
    """The quoted `hashes` that are in `said`, or on one of `heads` (an ancestor) or build on one (a
    descendant). At most three git calls however many hashes and heads: one `cat-file --batch-check`
    drops the hashes that name no commit here, then ancestry answers every (hash, head) pair both ways
    (a pairwise `merge-base --is-ancestor` kept the daemon's reap step on one review for 40 minutes,
    run 247; one `rev-list` per head still read each head's whole history). A git call that fails or
    hangs counts as no."""
    todo = [h for h in hashes if h not in said and not any(tip.startswith(h) for tip in heads)]
    full = _commit_ids(p, todo)
    on = ancestry(p, [pair for h in todo if h in full for tip in heads for pair in ((full[h], tip), (tip, full[h]))],
                  resolved=True)
    found = {h for h in todo if h in full and any(on[(full[h], tip)] or on[(tip, full[h])] for tip in heads)}
    return [h for h in hashes if h not in todo or h in found]


def _commit_ids(p: Project, hashes: list[str]) -> dict[str, str]:
    """{hash: full commit id} for the `hashes` that name one commit here, in one git call."""
    return {h: c for h, c in _resolve_refs(p, hashes).items() if c.startswith(h)}


def _resolve_refs(p: Project | None, names: list[str], root: Path | None = None) -> dict[str, str]:
    """{name: full commit id} for the rev `names` (branches, hashes) that name one commit here (in repo
    `root`, default the project root), as `rev-parse --verify <name>^{commit}` would, in one
    `cat-file --batch-check` call for all of them; {} when it fails or times out."""
    names = list(dict.fromkeys(n for n in names if n and not n.isspace() and "\n" not in n))
    if not names:
        return {}
    try:
        out = gitmemo.run(["git", "-C", str(root or p.root), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                          input="".join(f"{n}^{{commit}}\n" for n in names), capture_output=True, text=True,
                          timeout=GIT_TIMEOUT_S, read=True, env=gitmemo.no_lazy_env())
    except subprocess.TimeoutExpired:
        return {}
    lines = (out.stdout or "").splitlines() if out.returncode == 0 else []
    if len(lines) != len(names):
        return {}
    return {n: ln.split()[0] for n, ln in zip(names, lines) if ln.endswith(" commit")}


def branch_heads(p: Project, branches: list[str]) -> dict[str, str] | None:
    """{branch: its head commit} for the `branches` that name a commit here, in one `cat-file --batch-check`
    (a sweep that ran `rev-parse` per branch made one git call per task). None when the read failed or
    timed out: the caller then reads each head on its own."""
    names = list(dict.fromkeys(b for b in branches if b and not any(c in b for c in "\n\r")))
    if not names:
        return {}
    try:
        out = gitmemo.run(["git", "-C", str(p.root), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                          input="".join(f"{b}^{{commit}}\n" for b in names), capture_output=True, text=True,
                          timeout=GIT_TIMEOUT_S, read=True, env=gitmemo.no_lazy_env())
    except subprocess.TimeoutExpired:
        return None
    lines = (out.stdout or "").splitlines() if out.returncode == 0 else []
    if len(lines) != len(names):
        return None
    return {b: ln.split()[0] for b, ln in zip(names, lines) if ln.endswith(" commit")}


def _branch_head(p: Project, branch: str) -> str:
    for cand in (branch, f"origin/{branch}"):
        if head := _git(p.root, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}", check=False):
            return head
    return ""


def _find_all(text: str, sub: str) -> list[int]:
    out, i = [], text.find(sub)
    while i >= 0:
        out.append(i)
        i = text.find(sub, i + 1)
    return out


# The code tasks that may carry one of the branches `names` (fix_branches), narrowed in SQLite so the
# Python check reads only those rows, never the project's whole history: a superset of the carriers,
# each still checked exactly. A task carries a branch its labels or spec name (carried_branch), or one its
# continued task has (that task's branch), or one a continued review names (named_refs: a dependency's
# branch or one its spec contains). Parameters: `names` as a JSON list, then the review's id.
_CARRIERS_SQL = (
    "WITH nm(name) AS (SELECT value FROM json_each(?)), "
    "lb(task, value) AS (SELECT t.id, j.value FROM tasks t, json_each(CASE WHEN json_valid(t.labels) "
    "  THEN t.labels ELSE '[]' END) j WHERE t.kind='code' AND (t.labels LIKE '%\"pr_branch:%' "
    "  OR t.labels LIKE '%\"continues:%')) "
    "SELECT * FROM tasks t WHERE kind='code' AND branch IS NOT NULL AND branch!='' AND id!=? "
    "AND status NOT IN ('failed','cancelled') AND (labels LIKE '%\"pr_branch:%' OR labels LIKE '%\"continues:%') "
    "AND (EXISTS (SELECT 1 FROM nm WHERE instr(t.spec, nm.name) > 0) "
    "  OR EXISTS (SELECT 1 FROM lb, nm WHERE lb.task = t.id AND lb.value = 'pr_branch:' || nm.name) "
    "  OR EXISTS (SELECT 1 FROM lb JOIN tasks prev ON prev.id = CAST(substr(lb.value, 11) AS INTEGER) "
    "             WHERE lb.task = t.id AND lb.value LIKE 'continues:%' AND ("
    "               (prev.kind != 'review' AND prev.branch IN (SELECT name FROM nm)) "
    "               OR (prev.kind = 'review' AND (EXISTS (SELECT 1 FROM nm WHERE instr(prev.spec, nm.name) > 0) "
    "                 OR EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(prev.depends_on) "
    "                            THEN prev.depends_on ELSE '[]' END) d JOIN tasks b "
    "                            ON b.id = CAST(d.value AS INTEGER) WHERE b.branch IN (SELECT name FROM nm)))))))"
    " ORDER BY id")


def fix_branches(p: Project, task: dict, refs: list[str]) -> dict[str, str]:
    """{fix branch: the reviewed branch it builds on}: for each branch in `refs`, the own branch of
    the newest code task that carries it, other than the review itself. A fix or re-plan of a failed
    review often cannot check the reviewed branch out (the reviewed task's worktree still holds it),
    so it commits on its own ttp/t<id>-... branch from that branch's head (ensure); its re-review,
    queued with it, names only the reviewed branch. A task carries a branch it labels
    `pr_branch:<branch>`, or the branch of the task it continues (a code task's branch, or a branch
    a continued review reviews). Failed and cancelled tasks carry nothing."""
    from .db import continues_id
    names = {r for r in refs if not _HEX.fullmatch(r)}
    if not names:
        return {}
    newest: dict[str, tuple[int, str]] = {}
    for t in p.db.q(_CARRIERS_SQL, (json.dumps(sorted(names)), task["id"])):
        if t["branch"] in names:
            continue
        on = {carried_branch(t)} & names
        prev = p.db.task(c) if not on and (c := continues_id(t)) is not None else None
        if prev and prev["kind"] == "review":
            on = set(named_refs(p, prev)) & names
        elif prev:
            on = {prev.get("branch")} & names
        for ref in on:
            if ref not in newest or t["id"] > newest[ref][0]:
                newest[ref] = (t["id"], t["branch"])
    return {b: ref for ref, (_, b) in sorted(newest.items(), key=lambda kv: kv[1][0])}


# diff_lines' numstat per (repo, base commit, ref commit): the same two commits always diff the same, and
# on a loaded machine one numstat took seconds, read again for each review on every dispatch pass.
_NUMSTAT: dict[tuple[str, str, str], str] = {}
NUMSTAT_KEEP = 512


def diff_lines(p: Project | None, refs: list[str], base: str = "", root: Path | None = None,
               added: bool = False) -> dict[str, int | None] | None:
    """Lines changed (with `added`, only added) per file by `refs` since they left the base branch (or
    `base`; in repo `root`, default the project root) (None for a binary file), or None when they change
    nothing measurable, such as a commit already on the base."""
    root = root or p.root
    base = base or resolve_base(p)
    out: dict[str, int | None] = {}
    found = _resolve_refs(p, [*refs, base], root)   # one git call for all of them, not a rev-parse per ref
    base_sha = found.get(base, "")
    for ref in refs:
        if not (sha := found.get(ref)):
            continue
        key = (str(root), base_sha, sha)
        stat = _NUMSTAT.get(key) if base_sha else None
        if stat is None:
            stat = _git(root, "diff", "--numstat", "--no-renames", f"{base}...{ref}")
            if base_sha:
                _NUMSTAT[key] = stat
                while len(_NUMSTAT) > NUMSTAT_KEEP:
                    del _NUMSTAT[next(iter(_NUMSTAT))]
        for line in stat.splitlines():
            plus, minus, path = line.split("\t", 2)
            prev = out.get(path, 0)
            n = None if plus == "-" else int(plus) + (0 if added else int(minus))
            out[path] = None if n is None or prev is None else max(n, prev)
    return out or None


def own_base(p: Project, task: dict, ref: str, root: Path | None = None) -> tuple[str, str]:
    """(base, its name) a task's change on `ref` is measured from by size (the split check): of the
    task's fork point (the commit its worktree started from), the configured base (resolve_base), the
    push branch, the remote's default branch (a pull request's usual target) and the push branch's
    retired tips (landed.retired_tips: their commits landed before a history rewrite), the one leaving the
    fewest commits on `ref` (`git rev-list --count base..ref`); ties keep that order. A branch the worker
    made from another base than the project's (a draft PR's branch from the default branch), or from the
    push branch's history before a rewrite, is then measured by its own commits, not by the gap between
    the two bases, a branch rebased onto a newer base by its commits past that base, and a task continuing a
    code task on that task's unlanded head (a branch of its own) by its commits past that head, and a head
    already on a base by its commits past that base's tip before it landed (landed_from). Refs are read in
    repo `root` (default the project root). Accepted gap: a PR's target is
    not read from the forge (no network here): the remote's default branch stands for it."""
    from .landed import retired_tips
    d = p.config().get("delivery") or {}
    push = str(d.get("push_branch") or "").strip()
    try:
        configured = resolve_base(p)
    except RuntimeError:
        configured = ""
    repo = root or p.root
    default = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False)
    old = p.db.task(old_id) if (old_id := continues_id(task)) else None
    parent = old["branch"] if old and old["kind"] == "code" and old["branch"] else ""   # started on its unlanded head
    cands = [f"{FORK_POINT_REF}{task['id']}", configured, *((f"origin/{push}", push) if push else ()), default,
             *retired_tips(p), parent]
    found = _resolve_refs(p, [*cands, ref], repo)
    if not found.get(ref):
        return configured, configured
    best, seen = None, set()
    for cand in cands:
        sha = found.get(cand)
        if not sha or sha in seen or cand in (ref, task.get("branch")):   # a branch is never its own base (a root on it)
            continue
        seen.add(sha)
        n = _git(repo, "rev-list", "--count", f"{sha}..{found[ref]}", check=False)
        name = (f"the commit its worktree started from, {sha[:12]}" if cand.startswith(FORK_POINT_REF) else
                f"a retired push-branch tip, {sha[:12]}" if cand == sha else cand)
        if n == "0" and not cand.startswith(FORK_POINT_REF):   # it landed there: from the tip just before
            sha = landed_from(repo, cand, found[ref])
            if not sha or sha in seen:
                continue
            seen.add(sha)
            n, cand, name = (_git(repo, "rev-list", "--count", f"{sha}..{found[ref]}", check=False), sha,
                             f"the tip {name} had before the head landed, {sha[:12]}")
        if n.isdigit() and (best is None or int(n) < best[0]):
            best = (int(n), cand, name)
    return (best[1], best[2]) if best else (configured, configured)


REFLOG_SCAN = 50   # reflog entries landed_from reads at most, newest first


def contains(root: Path, tip: str, commit: str) -> bool:
    """Whether commit `commit` is `tip` or an ancestor of it, in repo `root`."""
    return gitmemo.run(["git", "-C", str(root), "merge-base", "--is-ancestor", commit, tip],
                       capture_output=True, timeout=GIT_TIMEOUT_S, read=True).returncode == 0


def landed_from(root: Path, base: str, head: str) -> str:
    """The tip `base` had just before `head` landed on it, from its reflog in repo `root`: of the
    entries, newest first (REFLOG_SCAN at most), the first that does not contain `head`; '' when the
    reflog does not reach back that far or `base` has none. One ancestry batch for all the entries,
    not a merge-base per entry."""
    shas = _git(root, "reflog", "show", "--format=%H", f"-n{REFLOG_SCAN}", base, "--", check=False).split()
    on = ancestry(None, [(head, sha) for sha in shas], root=root)
    return next((sha for sha in shas if not on[(head, sha)]), "")


def delta_lines(p: Project, failed: str, new: str) -> tuple[dict[str, int | None] | None, str]:
    """Lines changed per file by a re-review's fix delta `failed..new` (None for a binary file), and
    why it is None: a head that does not resolve, or a delta that spans a rebase onto new upstream
    code (`new` does not contain `failed`, or the two leave the base branch at different commits:
    a rebase or an upstream merge), whose upstream part the delta does not show."""
    for sha in (failed, new):
        if not sha or not _git(p.root, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False):
            return None, f"head {sha[:12] or '(none recorded)'} not found"
    base = resolve_base(p)
    if not is_ancestor(p, failed, new) or (_git(p.root, "merge-base", base, failed, check=False)
                                           != _git(p.root, "merge-base", base, new, check=False)):
        return None, f"fix delta {failed[:12]}..{new[:12]} spans a rebase onto new upstream code"
    out: dict[str, int | None] = {}
    for line in _git(p.root, "diff", "--numstat", "--no-renames", f"{failed}..{new}").splitlines():
        added, deleted, path = line.split("\t", 2)
        out[path] = None if added == "-" else int(added) + int(deleted)
    return out, ""


def _closest_ancestor(p: Project, heads: list[str], ref: str) -> str | None:
    """The head in `heads` that is an ancestor of `ref` with the fewest commits between them."""
    best: tuple[int, str] | None = None
    for head in heads:
        if not _git(p.root, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}", check=False):
            continue
        if gitmemo.run(["git", "-C", str(p.root), "merge-base", "--is-ancestor", head, ref],
                       capture_output=True, timeout=GIT_TIMEOUT_S, read=True).returncode != 0:
            continue
        n = int(_git(p.root, "rev-list", "--count", f"{head}..{ref}") or 0)
        if best is None or n < best[0]:
            best = (n, head)
    return best[1] if best else None


FETCH_TIMEOUT_S = 30   # the local-only check's fetch; an unreachable remote must not hold up the tick


def dirty_tracked(repo: Path, timeout_s: float = GIT_QUICK_TIMEOUT_S) -> list[str] | None:
    """The tracked paths with uncommitted changes (staged or not) in the checkout at `repo`, sorted;
    untracked files and changes inside submodules are left out. None when `repo` is not a git work
    tree or git fails or is slow. Reads only: nothing is staged, committed or changed."""
    try:
        out = gitmemo.run(["git", "-C", str(repo), "status", "--porcelain=v1", "-z", "--untracked-files=no",
                              "--ignore-submodules=dirty"], capture_output=True, text=True,
                          timeout=timeout_s, read=True,
                          stdin=subprocess.DEVNULL, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    paths, items = set(), iter(out.stdout.split("\0"))
    for e in items:
        if len(e) > 3:
            paths.add(e[3:])
            if e[0] in "RC":
                next(items, None)   # a rename's or copy's source follows its new path
    return sorted(paths)


CHECKOUT_DIRTY_MAX = 2000   # checkout_state: past this many dirty paths, `dirty` is None (not compared)


def checkout_state(repo: Path, timeout_s: float = GIT_QUICK_TIMEOUT_S, dirty: bool = True) -> dict | None:
    """Where the checkout at `repo` stands: `branch` (its short name, "" when HEAD is detached),
    `head` (the commit) and `dirty` (dirty_tracked; None past CHECKOUT_DIRTY_MAX, when git
    failed or without `dirty`). None when `repo` is not a git work tree or git fails. Reads only."""
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        head = gitmemo.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
                           capture_output=True, text=True, timeout=timeout_s, read=True, stdin=subprocess.DEVNULL, env=env)
        if head.returncode != 0:
            return None
        branch = gitmemo.run(["git", "-C", str(repo), "symbolic-ref", "--quiet", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=timeout_s, read=True, stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    dirty = dirty_tracked(repo, timeout_s) if dirty else None
    return {"branch": branch.stdout.strip() if branch.returncode == 0 else "", "head": head.stdout.strip(),
            "dirty": dirty if dirty is not None and len(dirty) <= CHECKOUT_DIRTY_MAX else None}


def local_only(repo: Path, branches: list[str], targets: list[str] = (), known: set = frozenset(),
               timeout_s: float = FETCH_TIMEOUT_S, pushed: set | frozenset = frozenset(),
               superseded: dict | None = None) -> tuple[dict, bool, dict] | None:
    """Which of `branches` hold finished work whose only copy is on this machine. Returns ({branch:
    (head, commits on no remote)}, whether the fetch of every remote worked, {branch: head} of the
    others), after that fetch; with a failed fetch the remote refs may be old, so a branch may be
    listed that the remote has. A branch is on a remote when a remote-tracking branch contains its
    head, or when its changes already are in one of `targets` (the branch it is delivered to, as
    `origin/<name>` or `<name>`, and each remote's default branch) although its head is not: a
    reviewer rebased, amended, squashed or batched it (see delivered). A (branch, head) in `known`
    was found on a remote before and is not looked at again. So is a branch whose head the push
    queue pushed or landed (`pushed`, see pushq.pushed_heads), or an ancestor of one, and a branch
    a task recorded as superseded (`superseded`, {branch: [(head, sha)]}, see is_superseded). A
    branch that no longer exists is left out. None when `repo` is not a git repository or has no remote: there
    is nothing to compare with. Pushes nothing."""
    try:
        if not _git(repo, "remote", check=False).split():
            return None
        fetched = subprocess.run(["git", "-C", str(repo), "fetch", "--all", "--quiet"], capture_output=True,
                                 text=True, timeout=timeout_s, stdin=subprocess.DEVNULL,
                                 env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).returncode == 0
    except subprocess.TimeoutExpired:
        fetched = False
    except (OSError, subprocess.SubprocessError):
        return None
    refs: list[str] = []
    for t in [*targets, *_git(repo, "for-each-ref", "--format=%(symref)", "refs/remotes/*/HEAD", check=False).split()]:
        for cand in (t, f"refs/remotes/{t}", f"refs/remotes/origin/{t}"):
            full = _git(repo, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", cand, check=False)
            if full.startswith("refs/remotes/"):
                if full not in refs:
                    refs.append(full)
                break
    out, clean = {}, {}
    for b in dict.fromkeys(branches):
        head = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}^{{commit}}", check=False)
        if not head:
            continue
        if ((b, head) in known or queue_pushed(repo, head, pushed)
                or is_superseded(repo, head, (superseded or {}).get(b, ()))
                or _git(repo, "branch", "-r", "--contains", head, check=False)
                or any(delivered(repo, head, ref) for ref in refs)):
            clean[b] = head
            continue
        ahead = _git(repo, "rev-list", "--count", head, "--not", "--remotes", check=False)
        out[b] = (head, int(ahead) if ahead.isdigit() else 0)
    return out, fetched, clean


def is_superseded(repo: Path, head: str, records) -> bool:
    """Whether a task recorded `head`'s work as superseded by a commit a remote has: a record
    (recorded head, sha) whose head is `head` or contains it, and whose sha a remote-tracking branch
    contains. A branch that moved past its recorded head has work the record does not cover."""
    for rec_head, sha in records:
        if rec_head != head and gitmemo.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", head, rec_head],
                                            capture_output=True, timeout=GIT_TIMEOUT_S, read=True).returncode != 0:
            continue
        if _git(repo, "branch", "-r", "--contains", sha, check=False):
            return True
    return False


def queue_pushed(repo: Path, head: str, pushed: set | frozenset) -> bool:
    """Whether the push queue pushed or landed `head` or a commit that contains it: `pushed` holds
    the heads of its pushed and landed rows (pushq.pushed_heads). Heads git no longer has count
    only by name."""
    if not pushed:
        return False
    if head in pushed:
        return True
    r = gitmemo.run(["git", "-C", str(repo), "rev-list", "--ignore-missing", "-n1", head, "--not", *sorted(pushed)],
                    capture_output=True, text=True, timeout=GIT_TIMEOUT_S, read=True)
    return r.returncode == 0 and not r.stdout.strip()


_DELIVERED: dict[tuple[str, str, str], bool] = {}   # (repo, head, ref commit) -> delivered(): both fixed, so is the answer
_DELIVERED_MAX = 4096


def delivered(repo: Path, head: str, ref: str, pushed: set | frozenset = frozenset()) -> bool:
    """Whether the changes of `head` since it left `ref` are already in `ref`: the push queue pushed
    or landed it (`pushed`, see queue_pushed), every commit has a patch-equivalent one there (`git
    cherry`: rebased or cherry-picked) or one with the same author, author date and subject (a rebase
    with conflicts, or an amend, keeps them; a subject alone is not enough), its whole change has the
    patch-id of one commit there (squashed into one), every file it changed is the same there
    (amended or squashed, maybe with other work), or its whole diff reverts cleanly from `ref`'s tree (batched, and later work
    touched the same files elsewhere). Remembered per (repo, head, commit of `ref`). The revert is only
    tried when `ref` changed every file `head` did since they parted (else it cannot apply): against
    a far-behind branch of a large repository the binary diff can take minutes. A git call that times
    out counts as not delivered."""
    if queue_pushed(repo, head, pushed):
        return True
    ref_commit = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if not ref_commit:
        return False
    key = (str(repo), head, ref_commit)
    if key not in _DELIVERED:
        if len(_DELIVERED) >= _DELIVERED_MAX:
            _DELIVERED.clear()
        try:
            _DELIVERED[key] = _delivered(repo, head, ref_commit)
        except subprocess.TimeoutExpired:
            _DELIVERED[key] = False   # too big to tell: not delivered, and the other branches still get checked
    return _DELIVERED[key]


def _patch_ids(repo: Path, cmd: list[str]) -> set[str]:
    """The `git patch-id --stable` ids of the patches git `cmd` prints."""
    out = gitmemo.run(["git", "-C", str(repo), *cmd], capture_output=True, timeout=GIT_TIMEOUT_S, read=True).stdout
    ids = gitmemo.run(["git", "-C", str(repo), "patch-id", "--stable"], input=out, capture_output=True,
                      timeout=GIT_TIMEOUT_S, read=True).stdout.decode(errors="replace")
    return {ln.split()[0] for ln in ids.splitlines() if ln.split()}


def _delivered(repo: Path, head: str, ref: str) -> bool:
    import tempfile
    base = _git(repo, "merge-base", ref, head, check=False)
    if not base:
        return False
    cherry = gitmemo.run(["git", "-C", str(repo), "cherry", ref, head], capture_output=True, text=True,
                         timeout=GIT_TIMEOUT_S, read=True)
    if cherry.returncode == 0 and not any(line.startswith("+") for line in cherry.stdout.splitlines()):
        return True
    fmt = "--format=%an%x00%ae%x00%at%x00%s"
    mine = _git(repo, "log", "--no-merges", fmt, f"{base}..{head}", check=False).splitlines()
    if mine and set(mine) <= set(_git(repo, "log", "--no-merges", fmt, f"{base}..{ref}", check=False).splitlines()):
        return True
    files = _git(repo, "diff", "--no-renames", "--name-only", "-z", base, head, check=False).split("\0")
    files = [f for f in files if f]
    # A squash of exactly this change touches only these files: scan only them, not the whole range.
    if len(mine) > 1 and files and (whole := _patch_ids(repo, ["diff", "--no-renames", base, head])) and (
            whole <= _patch_ids(repo, ["log", "-p", "--no-renames", "--no-merges", "--format=commit %H",
                                       f"{base}..{ref}", "--", *files])):
        return True
    if not files or not _git(repo, "diff", "--no-renames", "--name-only", ref, head, "--", *files, check=False):
        return True
    theirs = set(_git(repo, "diff", "--no-renames", "--name-only", "-z", base, ref, check=False).split("\0"))
    if not set(files) <= theirs:
        return False   # a file `ref` left as it was at `base` cannot hold `head`'s change to it
    patch = gitmemo.run(["git", "-C", str(repo), "diff", "--binary", "--no-renames", base, head],
                        capture_output=True, timeout=GIT_TIMEOUT_S, read=True).stdout
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if gitmemo.run(["git", "-C", str(repo), "read-tree", ref], capture_output=True, env=env,
                       timeout=GIT_TIMEOUT_S, read=True).returncode != 0:
            return False
        return gitmemo.run(["git", "-C", str(repo), "apply", "--cached", "--reverse", "--check"], input=patch,
                           capture_output=True, env=env, timeout=GIT_TIMEOUT_S, read=True).returncode == 0
