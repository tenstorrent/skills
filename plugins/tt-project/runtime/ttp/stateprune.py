# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A retention-bounded prune of a project's finished state output: run folders (state/runs/<id>),
review prechecks (state/prechecks/<task>-<head>), check receipts (state/check-reports/<uuid>) and
folders the project declares (disk.state_prune_paths entries {glob, keep_newest, keep_days}).
A folder is a candidate only when its task or operation is provably terminal, and only what is
beyond both disk.state_keep_newest (200) and disk.state_keep_days (14) goes. A pruned run keeps
its result.json stub; each deletion lands in state/state-prune.jsonl. Nothing outside state/ is
touched, and never state/archive or state/worktrees."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import time
from pathlib import Path

from . import unstarted
from .db import OPEN_TASKS, TERMINAL_TASK_STATES
from .detach import QUEUE
from .project import durable_append
from .worktree import LEFTOVERS_DIR, PRIVATE_FILE_MODE

KEEP_NEWEST, KEEP_DAYS, DAY = 200, 14, 86400.0
BLOCK, GB, SHOWN = 512, 1e9, 20                 # st_blocks unit, report unit, rows printed per run
MANIFEST = "state-prune.jsonl"
NEWEST_KEY, DAYS_KEY, PRUNE_KEY = "state_keep_newest", "state_keep_days", "state_prune_paths"
# kind, state-relative folder, name pattern of a candidate folder
KINDS = (("runs", "runs", r"\d+"), ("prechecks", "prechecks", r"t\d+-[0-9a-f]+"),
         ("receipts", "check-reports", r"[0-9a-f]{32}"))
SKIP = ("archive", "worktrees", "check-runs", QUEUE) + tuple(rel for _, rel, _ in KINDS)   # a declared glob never matches these


def tree_size(path: Path) -> tuple[int, int]:
    """A tree's physically reclaimable bytes (st_blocks * 512, never its logical size) and files."""
    blocks = files = 0
    for root, dirs, names in os.walk(path):
        for name in names + dirs:
            try:
                blocks += os.stat(Path(root) / name, follow_symlinks=False).st_blocks
                files += name in names
            except OSError:
                pass
    return blocks * BLOCK, files


def _names_in(folder: Path) -> set[str] | None:
    """A folder's entry names; None when it cannot be listed (such a folder is kept)."""
    try:
        return {x.name for x in os.scandir(folder)}
    except OSError:
        return None


def _in_flight(folder: Path, names: set[str]) -> str | None:
    """Why a folder's operation is not finished (a job without its .rc, an unfiled note, a live
    wait, a held lock), or None when it is terminal."""
    from . import liveness, locks
    from .detach import open_jobs
    if "notes-to.jsonl" in names:                     # notes a sandboxed worker could not file
        return "a note is still unfiled"
    if "checks.running" in names:                      # a finished checks run marks its end in it
        try:
            info = json.loads((folder / "checks.running").read_text())
        except (OSError, ValueError):
            info = {}
        if isinstance(info, dict) and "ended" not in info and liveness.pid_alive(info.get("pid")):
            return "the checks are running"
    if any(not rc.exists() for rc in open_jobs(folder)):
        return "a job has not written its exit code"
    if any(n.endswith(".live") for n in names):
        return "a wait is live"
    if any(n.endswith(".lock") and locks.slot_taken(folder / n)[0] is not False for n in names):
        return "a lock is held"
    return None


def _subdirs(folder: Path, pattern: str | None = None) -> list[Path]:
    """A folder's direct subfolders (optionally with names fitting `pattern`), never a link; an
    unreadable or missing folder has none."""
    try:
        return [x for x in folder.iterdir() if x.is_dir() and not x.is_symlink()
                and (pattern is None or re.fullmatch(pattern, x.name))]
    except OSError:
        return []


def _task_open(p, tid) -> bool:
    """Whether `tid` is a task that is not terminal (a task with no row reads as open)."""
    row = p.db.one("SELECT status FROM tasks WHERE id=?", (tid,)) if tid else None
    return row is None or row["status"] not in TERMINAL_TASK_STATES


def _keep_reason(p, kind: str, folder: Path, names: set[str], texts: list[str]) -> str | None:
    """Why `folder` is not a prune candidate, or None when its task or operation is terminal."""
    if kind == "runs":
        row = p.db.one("SELECT status, task FROM runs WHERE id=?", (int(folder.name),))
        if row is None:
            return "it has no run record"             # an unknown folder is never provably finished
        if row["status"] == "running":
            return "the run is running"
        if row["task"] is not None and _task_open(p, row["task"]):
            return "an open task's run"                 # a run of no task is decided by its own status
        if names <= {"result.json"}:
            return "already pruned to its stub"
        if LEFTOVERS_DIR in names or any((folder / n / ".git").exists() for n in names):
            return "a worker's worktree or its leftovers are in it"   # worktree.sweep and prune_leftovers own those
    elif kind == "prechecks":
        m = re.fullmatch(r"t(\d+)-[0-9a-f]+", folder.name)
        if not m or _task_open(p, int(m.group(1))):
            return "an open task's precheck"           # a name that does not parse is kept as well
        if "checks.rc" not in names:
            return "the checks are running"            # the precheck's own exit code is missing
    elif kind == "receipts":
        alloc = p.state / "check-runs" / folder.name   # the check's allocation until it is finished
        if alloc.is_dir() and not (alloc / "finished").exists():
            return "its check has not finished"
    if (why := _in_flight(folder, names)) is not None:
        return why
    if any(str(folder) in t or f"{folder.parent.name}/{folder.name}" in t for t in texts):
        return "an open task or queued job names it"   # a probe or artifact of an open hand-off, a job to start
    return None


def prune_plan(p, disk: dict | None = None, now: float | None = None) -> dict:
    """What may go and what stays: {"prune": rows oldest first ({"kind", "path", "mtime",
    "bytes", "files"}), "kinds": {label: {"count", "prunable", "bytes", "kept": {why: n}}}}.
    Reading the database, the folders and their sizes is all it does; nothing is deleted."""
    disk = {} if disk is None else disk
    now = time.time() if now is None else now
    open_up = [str(x["id"]) for x in unstarted.open_followups(p.db, now)]   # follow-ups not yet taken up
    texts = [r["text"] or "" for r in p.db.q(
        f"SELECT COALESCE(result, '') || ' ' || spec AS text FROM tasks WHERE {OPEN_TASKS} "
        "UNION ALL SELECT text FROM messages WHERE handled=0 AND (direction='in' OR kind='ask') "   # unanswered asks and replies
        "UNION ALL SELECT text FROM events WHERE (kind='followup_proposed' AND (status!='handled' OR id IN "
        f"({','.join(open_up) or '0'}))) OR (kind='upstream_note' AND status='queued')")]
    for q in (p.state / QUEUE).glob("*.json"):
        try:
            texts.append(q.read_text())                    # a queued job's record names its folder
        except OSError:
            pass
    groups = [(kind, kind, int(disk.get(NEWEST_KEY, KEEP_NEWEST)), float(disk.get(DAYS_KEY, KEEP_DAYS)),
               [(_names_in(f), f) for f in _subdirs(p.state / rel, pattern)]) for kind, rel, pattern in KINDS]
    for entry in disk.get(PRUNE_KEY) or []:
        if not isinstance(entry, dict):
            continue
        pat = Path(entry.get("glob") or "!")
        matches = [] if pat.is_absolute() or ".." in pat.parts else [
            m for m in p.state.glob(str(pat)) if m.is_dir() and not m.is_symlink()
            and m.resolve().is_relative_to(p.state.resolve())
            and (rel := m.relative_to(p.state).parts) and rel[0] not in SKIP]
        groups.append(("declared", f"declared {entry.get('glob', '')}",
                       int(entry.get("keep_newest", KEEP_NEWEST)), float(entry.get("keep_days", KEEP_DAYS)),
                       [(_names_in(m), m) for m in matches]))
    prune, kinds = [], {}
    for kind, label, newest, days, items in groups:
        stats = kinds[label] = {"count": len(items), "prunable": 0, "bytes": 0, "kept": {}}
        done = []
        for names, folder in items:
            why = "the folder is unreadable" if names is None else _keep_reason(p, kind, folder, names, texts)
            if why:
                stats["kept"][why] = stats["kept"].get(why, 0) + 1
            else:
                try:
                    done.append((folder.stat().st_mtime, folder))
                except OSError:
                    stats["kept"]["the folder is unreadable"] = stats["kept"].get("the folder is unreadable", 0) + 1
        done.sort(reverse=True)                       # newest first: keep_newest counts from the top
        for i, (mtime, folder) in enumerate(done):
            if i < newest:
                stats["kept"]["within keep_newest"] = stats["kept"].get("within keep_newest", 0) + 1
            elif now - mtime < days * DAY:
                stats["kept"]["newer than keep_days"] = stats["kept"].get("newer than keep_days", 0) + 1
            else:
                b, n = tree_size(folder)
                prune.append({"kind": label, "path": str(folder), "mtime": mtime, "bytes": b, "files": n})
                stats["prunable"] += 1
                stats["bytes"] += b
    return {"prune": sorted(prune, key=lambda r: r["mtime"]), "kinds": kinds}


def prune_apply(p, rows: list[dict], dry_run: bool = False, now: float | None = None) -> tuple[list[str], list[dict]]:
    """Delete each planned row (a run keeps its result.json as a stub), logging each deletion to
    state/state-prune.jsonl; in a dry run nothing is written. Returns (what it did, per row; the
    rows it pruned — empty when a worktree prune holds the lock or a folder changed since the plan)."""
    now = time.time() if now is None else now
    out, pruned = [], []
    fd = None
    if not dry_run and rows:                              # the lock worktree.sweep holds while it moves leftovers into a run
        p.state.mkdir(parents=True, exist_ok=True)
        fd = os.open(p.state / "prune.lock", os.O_RDWR | os.O_CREAT, PRIVATE_FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return ["a worktree prune holds state/prune.lock; nothing pruned"], []
    try:
        _prune_rows(p, rows, dry_run, now, out, pruned)
    finally:
        if fd is not None:
            os.close(fd)
    return out, pruned


def _prune_rows(p, rows, dry_run, now, out, pruned) -> None:
    for row in rows:
        folder = Path(row["path"])
        if not dry_run:
            try:
                changed = folder.stat().st_mtime != row["mtime"]
            except OSError:
                changed = True
            if changed:                                   # it moved on (or is gone) since the plan: keep it whole
                out.append(f"{row['kind']} {row['path']}: changed since the plan; kept")
                continue
            if row["kind"] == "runs":                     # a run keeps its result.json and its place in the order
                for x in folder.iterdir():
                    if x.name != "result.json":
                        shutil.rmtree(x, ignore_errors=True) if x.is_dir() and not x.is_symlink() else x.unlink(missing_ok=True)
                os.utime(folder, (row["mtime"], row["mtime"]))
            else:
                shutil.rmtree(folder, ignore_errors=True)
            durable_append(p.state / MANIFEST, json.dumps(
                {"ts": round(now, 3), **row, "reason": "beyond keep_newest and keep_days"}) + "\n")
        pruned.append(row)
        out.append(f"{row['kind']} {row['path']}: {row['bytes'] / GB:.2f} GB in {row['files']} file(s)"
                   + (" would go" if dry_run else " pruned"))
