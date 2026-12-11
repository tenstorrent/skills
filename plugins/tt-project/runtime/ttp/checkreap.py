# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Leftover processes and sandbox trees of `ttp checks`: none outlive the run that made them.

Every check command of one `ttp checks` run carries the run's random token in its environment
(MARKER). Once a check's exit code is known, and when the run is stopped or fails, the runner ends
every process still carrying that token (SIGTERM, a short grace, then SIGKILL): a background child a
check left behind (`&`, nohup, even one that left the check's group) dies with the check, and the
clean checkout's tree can go.

A run of a project records itself in the project's state (FOLDER/<token>/sandbox.json: runner pid,
start, boot, the check groups and the clean tree) and writes exit.json there once its checks ended.
`sweep`, at each run's start and in the daemon's housekeeping, reaps records of earlier runs past a
grace period that have an exit.json or a dead runner: it signals only processes of this user tied
to that record, by the token in their environment, or by a recorded check group together with a
working directory inside the recorded tree, so a reused pid is never signalled. A record whose
runner still runs and has no exit.json is left alone, as is one whose runner this process cannot
judge (another PID namespace). Without /proc (macOS) nothing is found to signal."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from .leftoverprocs import _ancestors

MARKER = "TTP_CHECK_SANDBOX"
FOLDER = "check-sandboxes"
RECORD, EXIT = "sandbox.json", "exit.json"
GRACE_S = 5.0          # SIGTERM to SIGKILL
SWEEP_GRACE_S = 300.0  # an earlier run's record is swept only this long after it ended or was made
PROC = Path("/proc")


def token() -> str:
    return uuid.uuid4().hex


def _stat(pid: int) -> tuple[str, int] | None:
    """(state, pgid) of `pid`, or None when it is gone."""
    try:
        f = (PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return f[0], int(f[2])
    except (OSError, IndexError, ValueError):
        return None


def _start(pid: int) -> int | None:
    """The start time of `pid` in clock ticks since boot, or None when it is gone: with the pid,
    it names one process, even after the process stops showing its environment as it exits."""
    try:
        return int((PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def _inside(path: str, root: str) -> bool:
    return bool(root) and (path == root or path.startswith(root.rstrip("/") + "/"))


def check_marker(tok: str) -> str:
    """The marker value a check of run `tok` gets: the run's token, then the marker this process already
    carries (it runs inside an outer run), so the outer run finds the check even when this runner is gone."""
    return ",".join(filter(None, (tok, os.environ.get(MARKER, ""))))


def _has_token(environ: bytes, tok: str) -> bool:
    """Whether the environment block `environ` marks a check of run `tok`."""
    prefix = f"{MARKER}=".encode()
    return any(e.startswith(prefix) and tok.encode() in e[len(prefix):].split(b",") for e in environ.split(b"\0"))


def _mine(pid: int) -> bool:
    """Whether `pid` is a process of this user."""
    try:
        return (PROC / str(pid)).stat().st_uid == os.getuid()
    except OSError:
        return False


def _other_check(pid: int, tok: str) -> bool:
    """Whether `pid` runs under a live check of another run: the nearest of it and its ancestors whose
    environment carries a check marker carries one without `tok` (a check's child started with an
    environment of its own still has that check above it while the check runs; `tied` also asks this of
    its group's leader, for a child whose parent has gone)."""
    for _ in range(64):
        if pid <= 1:
            return False
        try:
            env = (PROC / str(pid) / "environ").read_bytes()
        except OSError:
            env = b""
        if f"\0{MARKER}=".encode() in b"\0" + env:
            return not _has_token(env, tok)
        try:
            pid = int((PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            return False
    return False


def tied(pid: int, tok: str, pgids=(), root: str = "", tmp: str = "") -> str:
    """Which rule ties live process `pid` of this user to the check run `tok`, or "": "token" (its
    environment carries the token, alone or beside an outer run's), "pgid+cwd" (it is in one of the run's
    check groups with its working directory in `root`) or "tmp" (in any group, its working directory or an
    argument is in `tmp`, the run's own managed scratch: a test that started it with an environment of its
    own and a session of its own). The "tmp" rule never takes a process under a live check of another run:
    a nested run inherits its outer run's scratch, which that run's running checks share.
    A zombie, another user's process or an unreadable one is never tied."""
    st = _stat(pid)
    if not tok or st is None or st[0] in ("Z", "X") or not _mine(pid):
        return ""
    try:
        if _has_token((PROC / str(pid) / "environ").read_bytes(), tok):
            return "token"
    except OSError:
        pass
    try:
        cwd = os.path.realpath(os.readlink(PROC / str(pid) / "cwd"))
    except OSError:
        return ""
    if st[1] in set(pgids) and root and _inside(cwd, os.path.realpath(root)):
        return "pgid+cwd"
    if tmp and len(Path(tmp).parts) >= 4:   # never a shared folder such as /tmp itself
        tmp = os.path.realpath(tmp)
        try:
            hit = _inside(cwd, tmp) or f"{tmp}/" in (PROC / str(pid) / "cmdline").read_bytes().replace(
                b"\0", b"/").decode(errors="replace")
        except OSError:
            return ""
        return "tmp" if hit and not (_other_check(pid, tok) or _other_check(st[1], tok)) else ""
    return ""


def _inside_run(tok: str) -> bool:
    """Whether this process itself was started carrying run `tok` (its environment at exec, which a
    later os.environ change never alters): one of that run's checks, never its runner."""
    try:
        return _has_token((PROC / "self" / "environ").read_bytes(), tok)
    except OSError:
        return False


def members(tok: str, pgids=(), root: str = "", tmp: str = "", groups=()) -> list[int]:
    return list(_members(tok, pgids, root, tmp, groups))


def _members(tok: str, pgids=(), root: str = "", tmp: str = "", groups=()) -> dict[int, str]:
    """The live processes tied to run `tok`, or in a process group of `groups` (the group of a check whose
    leader just ended: a group exists only while a member does, so its id is no other process's), never
    this process or its ancestors. None when this process is itself inside run `tok`: the runner never
    carries its own token, so a check (or a test worker under it) that reaps its own run would only end
    its siblings, e.g. the other test workers. Each pid maps to the rule that took it (tied, or "group")."""
    if not (tok or groups) or not PROC.is_dir() or tok and _inside_run(tok):
        return {}
    mine = _ancestors()
    out = {}
    try:
        names = os.listdir(PROC)
    except OSError:
        return {}
    for name in names:
        if not name.isdigit() or int(name) in mine:
            continue
        st = _stat(int(name))
        if rule := tied(int(name), tok, pgids, root, tmp) or (
                st and st[0] not in ("Z", "X") and st[1] in groups and _mine(int(name)) and "group"):
            out[int(name)] = rule
    return out


def _cmdline(pid: int) -> str:
    try:
        return (PROC / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()[:200]
    except OSError:
        return ""


def _logged(state, tok: str, pid: int, sig: int, why: str, cmd: str, rule: str = "") -> None:
    """One job-signals.jsonl row (detach.signals_file) for a signal sent to `pid`, with the rule that
    took it and its argv (never its environment), so no reap is silent."""
    from .detach import SIGNALS, _me
    from .project import durable_append
    row = {"ts": time.time(), "job": "checkreap", "rc": "", "pid": pid, "group": False,
           "signal": signal.Signals(sig).name, "reason": "checkreap.reap", "why": why or f"tied to check run {tok}",
           "by": "checkreap", "by_pid": os.getpid(), "by_cmd": _me(), "target_cmd": cmd, "rule": rule, "task": None}
    try:
        durable_append(Path(state) / SIGNALS, json.dumps(row) + "\n")
    except OSError:
        pass


def reap(tok: str, pgids=(), root: str = "", grace_s: float = GRACE_S, state=None, why: str = "",
         tmp: str = "", groups=()) -> tuple[int, int]:
    """End every process tied to run `tok` or in a process group of `groups`: SIGTERM, up to `grace_s` for
    them to go, then SIGKILL those still there. Returns (processes found, processes still there, e.g. stuck in D state).
    A found process counts as there until it is gone or a zombie, by its pid and start time: one
    that is exiting no longer shows its environment, yet still runs. Each signal sent writes a
    job-signals.jsonl row naming the process and its rule (`why`: the caller's reason) under the project
    `state` (every caller in a project passes it)."""
    rules = _members(tok, pgids, root, tmp, groups)
    found = {pid: _start(pid) for pid in rules}
    cmds = {pid: _cmdline(pid) for pid in found} if state is not None else {}

    def there(pid: int) -> bool:
        st = _stat(pid)
        return st is not None and st[0] not in ("Z", "X") and _start(pid) == found[pid]

    left = list(found)
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, min(grace_s, 2.0))):
        left = [pid for pid in left if there(pid)]
        for pid in left:
            try:
                os.kill(pid, sig)
            except OSError:
                continue
            if state is not None:
                _logged(state, tok, pid, sig, why, cmds.get(pid, ""), rules[pid])
        deadline = time.monotonic() + wait
        while left and time.monotonic() < deadline:
            # A zombie has ended: never reaped here, so whoever started it still gets its exit code.
            left = [pid for pid in left if there(pid)]
            if left:
                time.sleep(0.05)
        if not left:
            return len(found), 0
    return len(found), len(left)


def said(procs: int, trees: int) -> str:
    """The check log's line for what a reap ended and removed."""
    return (f"ttp checks: reaped {procs} leftover process{'es' if procs != 1 else ''} and "
            f"{trees} sandbox tree{'s' if trees != 1 else ''}")


def _write(path: Path, data: dict) -> None:
    from .project import durable_write
    durable_write(path, json.dumps(data))


class Record:
    """This run's record in the project's state; every method is safe to call twice."""

    def __init__(self, state: Path, tok: str, tree: str = "", top: str = ""):
        from .push import pid_ns
        from .runner import boot_id, proc_start
        self.dir = Path(state) / FOLDER / tok
        self.tok, self.data = tok, {"token": tok, "pid": os.getpid(), "started": proc_start(os.getpid()),
                                    "boot": boot_id(), "pidns": pid_ns(), "tree": tree, "top": top,
                                    "pgids": [], "ts": time.time()}
        self.dir.mkdir(parents=True, exist_ok=True)
        _write(self.dir / RECORD, self.data)

    def group(self, pgid: int) -> None:
        if pgid not in self.data["pgids"]:
            self.data["pgids"].append(pgid)
            _write(self.dir / RECORD, self.data)

    def exit(self, rc) -> None:
        _write(self.dir / EXIT, {"rc": rc, "ts": time.time()})

    def forget(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def _remove_tree(tree: str, top: str) -> int:
    """Remove a recorded clean checkout folder (only one of cleantree's, of this user); 1 if removed."""
    from . import cleantree, shorttmp
    d = Path(tree) if tree else None
    try:
        if (d is None or not d.name.startswith(cleantree.PREFIX) or d.is_symlink() or not d.is_dir()
                or d.stat().st_uid != os.getuid() or (Path(os.path.realpath(d.parent)) !=
                Path(os.path.realpath(tempfile.gettempdir())) and not shorttmp.on_tmpfs(os.path.realpath(d.parent)))):
            return 0
    except OSError:
        return 0
    worktrees = cleantree.legacy(d)
    shutil.rmtree(d, ignore_errors=True)
    if top and worktrees:
        try:
            subprocess.run(["git", "-C", top, "worktree", "prune"], capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            pass
    return 0 if d.exists() else 1


def sweep(state: Path, grace_s: float = SWEEP_GRACE_S, term_s: float = GRACE_S) -> tuple[int, int]:
    """Reap the leftovers of this project's earlier check runs (see the module's doc). Returns
    (processes found, trees removed)."""
    from .project import zombie
    from .push import pid_ns
    from .runner import proc_start, same_boot
    folder = Path(state) / FOLDER
    procs = trees = 0
    try:
        dirs = [d for d in folder.iterdir() if d.is_dir() and not d.is_symlink()]
    except OSError:
        return 0, 0
    now = time.time()
    for d in dirs:
        try:
            info = json.loads((d / RECORD).read_text())
            info = info if isinstance(info, dict) and info.get("token") == d.name else {}
        except (OSError, ValueError):
            info = {}
        ended = d / EXIT
        try:
            since = (ended if ended.exists() else d / RECORD if info else d).stat().st_mtime
        except OSError:
            continue
        if now - since < grace_s:
            continue
        if not info:
            shutil.rmtree(d, ignore_errors=True)   # a record cut off as it was written: nothing to tie
            continue
        this_boot = same_boot(info.get("boot"))
        pid = info.get("pid")
        if this_boot and info.get("pidns") and pid_ns() and info["pidns"] != pid_ns():
            continue   # its runner cannot be judged from here
        alive = (this_boot and isinstance(pid, int) and bool(info.get("started"))
                 and proc_start(pid) == info["started"] and not zombie(pid))
        if alive and not ended.exists():
            continue   # still running
        left = 0
        if this_boot:
            found, left = reap(d.name, info.get("pgids") or (), str(info.get("tree") or ""), term_s, state=state,
                                   why=f"sweep: check run {d.name} of pid {pid} " + ("ended" if ended.exists() else "has a dead runner"))
            procs += found
        trees += _remove_tree(str(info.get("tree") or ""), str(info.get("top") or ""))
        if not left:
            shutil.rmtree(d, ignore_errors=True)
    return procs, trees
