# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A retention-bounded prune of a project's finished state output: run folders (state/runs/<id>),
the daemon's review prechecks (state/prechecks/<task>-<head>), check receipts
(state/check-reports/<uuid>) and folders the project declares itself (disk.state_prune_paths,
each entry {glob, keep_newest, keep_days} under state/, for its own schedule or watcher output).
A folder is a candidate only when its task or operation is provably terminal, and only what is
beyond both disk.state_keep_newest (200, the newest completed of a kind) and
disk.state_keep_days (14) goes. A pruned run keeps a stub (its result.json), so task and run
lookups still find the outcome; each deletion is logged to state/state-prune.jsonl. Nothing
outside state/ is touched, and never state/archive or state/worktrees.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

from .project import durable_append

KEEP_NEWEST, KEEP_DAYS, DAY = 200, 14, 86400.0
MANIFEST = "state-prune.jsonl"
NEWEST_KEY, DAYS_KEY, PRUNE_KEY = "state_keep_newest", "state_keep_days", "state_prune_paths"
# kind, state-relative folder, name pattern of a candidate folder
KINDS = (("runs", "runs", r"\d+"), ("prechecks", "prechecks", r"t\d+-[0-9a-f]+"),
         ("receipts", "check-reports", r"[0-9a-f]{32}"))
SKIP = ("archive", "worktrees")   # state/ children a prune never touches
OPEN_TASKS_SQL = "SELECT result FROM tasks WHERE status NOT IN ('done','failed','cancelled')"


def measure(path: Path) -> tuple[int, int]:
    """A tree's physically reclaimable bytes (st_blocks * 512, never its logical size) and files."""
    blocks = files = 0
    for root, dirs, names in os.walk(path):
        for name in names + dirs:
            try:
                blocks += os.stat(Path(root) / name, follow_symlinks=False).st_blocks
                files += name in names
            except OSError:
                pass
    return blocks * 512, files


def _names(folder: Path) -> set[str] | None:
    """A folder's entry names; None when it cannot be listed (such a folder is kept)."""
    try:
        return {x.name for x in os.scandir(folder)}
    except OSError:
        return None


def _in_flight(folder: Path, names: set[str]) -> str | None:
    """Why the operation in a folder is not finished, or None when it is terminal: a job its
    detached.json records that has not written its exit code (.rc), a note the run could not file
    itself, a live wait marker, or a lock file in it that is still held (a lock of unknown state
    counts as held)."""
    from . import locks
    from .detach import CLOSED
    if "notes-to.jsonl" in names:                     # notes a sandboxed worker could not file
        return "a note is still unfiled"
    if "checks.running" in names:                      # a checks run in flight writes this marker
        return "the checks are running"
    if "detached.json" in names:
        try:
            jobs = json.loads((folder / "detached.json").read_text())
        except (OSError, ValueError):
            return "its job record is unreadable"
        if any(not isinstance(j, dict) or j.get("status") not in CLOSED
               or f"{j.get('name') or ''}.rc" not in names for j in jobs if isinstance(jobs, list)):
            return "a job has not written its exit code"   # the registry itself says it is open
    if any(n.endswith(".live") for n in names):
        return "a wait is live"
    if any(n.endswith(".lock") and locks.slot_taken(folder / n)[0] is not False for n in names):
        return "a lock is held"
    return None


def _kids(folder: Path, pattern: str | None = None) -> list[Path]:
    """A folder's direct subfolders (optionally with names fitting `pattern`), never a link; an
    unreadable or missing folder has none."""
    try:
        return [x for x in folder.iterdir() if x.is_dir() and not x.is_symlink()
                and (pattern is None or re.fullmatch(pattern, x.name))]
    except OSError:
        return []


def _task_open(p, tid) -> bool:
    """Whether `tid` is a task that is not terminal (a task with no row reads as open)."""
    from .db import TERMINAL_TASK_STATES
    row = p.db.one("SELECT status FROM tasks WHERE id=?", (tid,)) if tid else None
    return row is None or row["status"] not in TERMINAL_TASK_STATES


def _reason(p, kind: str, folder: Path, names: set[str], texts: list[str], queued: set[str]) -> str | None:
    """Why `folder` is not a prune candidate, or None when its task or operation is terminal."""
    if folder.name in queued:
        return "a job of it is queued"
    if kind == "runs":
        row = p.db.one("SELECT status, task FROM runs WHERE id=?", (int(folder.name),))
        if row is None:
            return "it has no run record"             # an unknown folder is never provably finished
        if row["status"] == "running":
            return "the run is running"
        if _task_open(p, row["task"]):
            return "an open task's run"
    elif kind == "prechecks":
        m = re.fullmatch(r"t(\d+)-[0-9a-f]+", folder.name)
        if not m or _task_open(p, int(m.group(1))):
            return "an open task's precheck"           # a name that does not parse is kept as well
        if "checks.rc" not in names:
            return "the checks are running"            # the precheck's own exit code is missing
    if (why := _in_flight(folder, names)) is not None:
        return why
    if any(str(folder) in t or f"{folder.parent.name}/{folder.name}" in t for t in texts):
        return "an open task names it"                 # a probe or artifact of an open hand-off
    return None


def plan(p, disk: dict | None = None, now: float | None = None) -> dict:
    """What may go and what stays: {"prune": rows oldest first ({"kind", "path", "mtime",
    "bytes", "files"}), "kinds": {label: {"count", "prunable", "bytes", "kept": {why: n}}}}.
    Reading the database, the folders and their sizes is all it does; nothing is deleted."""
    disk = {} if disk is None else disk
    now = time.time() if now is None else now
    texts = [r["result"] or "" for r in p.db.q(OPEN_TASKS_SQL)]
    try:
        queued = {x.name.split("-", 1)[0] for x in (p.state / "detach-queue").iterdir()}
    except OSError:
        queued = set()
    groups = [(kind, kind, int(disk.get(NEWEST_KEY, KEEP_NEWEST)), float(disk.get(DAYS_KEY, KEEP_DAYS)),
               [(_names(f), f) for f in _kids(p.state / rel, pattern)]) for kind, rel, pattern in KINDS]
    for entry in disk.get(PRUNE_KEY) or []:
        matches = [m for m in p.state.glob(entry.get("glob") or "!")
                   if m.is_dir() and not m.is_symlink()
                   and str(m.relative_to(p.state)).split(os.sep)[0] not in SKIP]
        groups.append(("declared", f"declared {entry.get('glob', '')}",
                       int(entry.get("keep_newest", KEEP_NEWEST)), float(entry.get("keep_days", KEEP_DAYS)),
                       [(_names(m), m) for m in matches]))
    prune, kinds = [], {}
    for kind, label, newest, days, items in groups:
        stats = kinds[label] = {"count": len(items), "prunable": 0, "bytes": 0, "kept": {}}
        done = []
        for names, folder in items:
            why = "the folder is unreadable" if names is None else _reason(p, kind, folder, names, texts, queued)
            if why:
                stats["kept"][why] = stats["kept"].get(why, 0) + 1
            else:
                try:
                    done.append((folder.stat().st_mtime, folder))
                except OSError:
                    stats["kept"]["the folder is unreadable"] = 1
        done.sort(reverse=True)                       # newest first: keep_newest counts from the top
        for i, (mtime, folder) in enumerate(done):
            if i < newest:
                stats["kept"]["within keep_newest"] = stats["kept"].get("within keep_newest", 0) + 1
            elif now - mtime < days * DAY:
                stats["kept"]["newer than keep_days"] = stats["kept"].get("newer than keep_days", 0) + 1
            else:
                b, n = measure(folder)
                prune.append({"kind": label, "path": str(folder), "mtime": mtime, "bytes": b, "files": n})
                stats["prunable"] += 1
                stats["bytes"] += b
    return {"prune": sorted(prune, key=lambda r: r["mtime"]), "kinds": kinds}


def apply(p, rows: list[dict], dry_run: bool = False, now: float | None = None) -> list[str]:
    """Delete each planned row (a run keeps a stub: its result.json), logging each deletion to
    state/state-prune.jsonl; in a dry run nothing is written. Returns what it did, per row."""
    now = time.time() if now is None else now
    out = []
    for row in rows:
        folder = Path(row["path"])
        stub = None
        if row["kind"] == "runs":
            try:
                stub = (folder / "result.json").read_bytes()
            except OSError:
                pass                                   # no result.json: nothing to keep
        if not dry_run:
            try:
                changed = folder.stat().st_mtime != row["mtime"]
            except OSError:
                changed = False
            if changed:                                   # it moved on since the plan: keep it whole
                out.append(f"{row['kind']} {row['path']}: changed since the plan; kept")
                continue
            shutil.rmtree(folder, ignore_errors=True)
            if row["kind"] == "runs":
                folder.mkdir(parents=True, exist_ok=True)
                if stub:
                    (folder / "result.json").write_bytes(stub)
            durable_append(p.state / MANIFEST, json.dumps(
                {"ts": round(now, 3), **row, "reason": "beyond keep_newest and keep_days"}) + "\n")
        out.append(f"{row['kind']} {row['path']}: {row['bytes'] / 1e9:.2f} GB in {row['files']} file(s)"
                   + (" would go" if dry_run else " pruned"))
    return out
