# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A mini-swe-agent bench cell's commands, ended whole on a timeout. mini-swe-agent kills only a timed-out
command's process group, then waits for its output; what the command started in a session of its own keeps
running, forking and holding that output open. Here the agent is a child subreaper, so those processes stay
its descendants, and a timeout kills every one the command started. benchrun.harness_files copies this file
next to the cell's mini.yaml (environment_class: cellprocs.CellEnvironment): it imports nothing from ttp."""
from __future__ import annotations

import os
import signal
import subprocess
import time

PR_SET_CHILD_SUBREAPER = 36
SWEEP_S = 30   # how long a timeout waits for what it killed to exit (one stuck in the kernel may never)
SCAN_GAP_S = 0.005   # between scans: a killed process exits once it next runs


def subreaper() -> bool:
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _state_letter(pid) -> str:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return "X"


def descendants(root: int, prune=frozenset()) -> set:
    """Every live descendant of `root`, from each task's children list (no scan of all of /proc), not looking
    below the pids in `prune`."""
    out, todo = set(), [root]
    while todo:
        pid = todo.pop()
        try:
            tids = os.listdir(f"/proc/{pid}/task")
        except OSError:
            continue
        for tid in tids:
            try:
                with open(f"/proc/{pid}/task/{tid}/children") as fh:
                    new = [int(k) for k in fh.read().split() if int(k) not in out]
            except OSError:
                continue
            out.update(new)
            todo += [k for k in new if k not in prune]
    return out


def end_new(before: set, wait_s: float = SWEEP_S) -> None:
    """SIGKILL every live descendant of this process not in `before` nor started by one, scan after scan (a fork
    between scans shows in the next), until each has exited or wait_s passes, reaping the ended ones (orphans
    it adopted). Only a scan that found nothing alive and no newly ended process is final: the children of a
    process that exited during a scan move to this one and may show in neither list until the next.
    wait_s=0: reap only."""
    deadline, gone = time.monotonic() + wait_s, set()
    while True:
        alive, ended = set(), False
        for pid in descendants(os.getpid(), before):
            if _state_letter(pid) in "ZX":
                ended |= pid not in gone
                gone.add(pid)
                try:
                    os.waitpid(pid, os.WNOHANG)
                except OSError:
                    pass
            elif pid not in before:
                alive.add(pid)
        if not wait_s or not (alive or ended) or time.monotonic() > deadline:
            return
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(SCAN_GAP_S)


def run_command(command: str, cwd: str, env: dict, timeout: int) -> subprocess.CompletedProcess:
    """The command runner of mini-swe-agent's local environment, with a timeout that kills every process this
    command started (in any session) before its output is read; ones an earlier command left running stay,
    with what they start."""
    before = descendants(os.getpid())
    # own session: the command's group is killed on a timeout, as mini-swe-agent's own runner does
    proc = subprocess.Popen(command, shell=True, text=True, cwd=cwd, env=env, encoding="utf-8", errors="replace",
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        end_new(before)
        out, _ = proc.communicate()
        raise subprocess.TimeoutExpired(command, timeout, output=out)
    finally:
        end_new(descendants(os.getpid()), 0)   # adopted orphans that exited never count against the cap
    return subprocess.CompletedProcess(command, proc.returncode, stdout=out)


try:
    from minisweagent.environments import local
except ImportError:   # imported outside the agent: the helpers only
    local = None

if local is not None:
    here = os.path.dirname(os.path.abspath(__file__))   # on PYTHONPATH for the agent, not for its commands
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                                               if p and os.path.abspath(p) != here)

    class CellEnvironment(local.LocalEnvironment):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            if os.path.exists(f"/proc/{os.getpid()}/task/{os.getpid()}/children") and subreaper():   # else mini's own runner
                local._run = run_command
