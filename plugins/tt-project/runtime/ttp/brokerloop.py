# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Broker jobs of this project's own runs that keep ending within seconds (Daemon._self_broker_loops).
A device broker runs its jobs outside the project's process tree, so selfwatch's spawn rate never sees a
helper that resubmits a failing job every few seconds, and each failed job costs the box a health gate.
The broker writes one readable log per job (LOGS; no root, no broker call): its header names the job's
WORKSPACE, its footer the STATUS and RUNTIME. A job whose workspace is a folder under this project's runs
folder is this project's, and the run folder names the task; one whose workspace lies elsewhere is the run's
whose live detached job names a file in that workspace (names_workspace: a driver started from its own
folder). fast_failures() lists, per run folder or workspace, the jobs of the last window that did no work:
ended `failed` within fast_s seconds, or `completed` within idle_s (a job that exits at once, finding
nothing to do). The daemon stops the task's live detached jobs (jobstop.end) once a run has broker_fast_n
of them and records one event. Only logs the watch can read count; a missing log folder (a host with no
broker) lists nothing.
Settings: selfwatch.broker_fast_n (0 turns it off), broker_window_s, broker_fast_s, broker_idle_s (0 counts
no completed job), broker_logs."""
from __future__ import annotations

import os
import re
from pathlib import Path

KV = "selfwatch_brokerloop"   # run folder -> [highest job id said, when, jobs stopped]
LOGS = "/var/log/tt-device-broker"
MAX_LOGS = 3000              # the newest job logs read per scan
MAX_BYTES = 65536             # a job that failed within seconds wrote a short log
_NAME = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}_\d+\.log")   # a job log; the folder holds stats and rotated server logs too
_FIELD = re.compile(r"^(WORKSPACE|STATUS|RUNTIME):\s*(\S.*?)\s*$", re.M)


def _fast_failure(path: Path, runs: Path, fast_s: float, idle_s: float = 0.0) -> tuple[str, int] | None:
    """(run folder name, job id) when this log is a job of a run folder that failed within fast_s or
    completed within idle_s; (its workspace, job id) for a workspace outside the runs folder."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        text = path.read_text(errors="replace")
    except OSError:
        return None
    f = dict(_FIELD.findall(text))
    try:
        ws = Path(os.path.realpath(f["WORKSPACE"]))
        run = ws.relative_to(runs).parts[0] if ws.is_relative_to(runs) else str(ws)
        took = float(f["RUNTIME"].rstrip("s"))
        idle = (f["STATUS"] == "failed" and took < fast_s) or (f["STATUS"] == "completed" and took < idle_s)
        return (run, int(path.stem.rsplit("_", 1)[1])) if idle else None
    except (KeyError, ValueError, IndexError):
        return None


def fast_failures(logs: Path, runs: Path, now: float, window_s: float, fast_s: float,
                  idle_s: float = 0.0) -> dict[str, list[int]]:
    """Run folder name (or outside workspace) -> ids of its broker jobs logged in the last window_s that
    failed within fast_s or completed within idle_s."""
    try:
        names = sorted(filter(_NAME.fullmatch, os.listdir(logs)), reverse=True)[:MAX_LOGS]   # newest queued first
    except OSError:
        return {}
    out: dict[str, list[int]] = {}
    for name in names:
        try:
            if (logs / name).stat().st_mtime < now - window_s:   # a job queued long ago may still end now: skip, not stop
                continue
        except OSError:
            continue
        job = _fast_failure(logs / name, runs, fast_s, idle_s)
        if job:
            out.setdefault(job[0], []).append(job[1])
    return out


def names_workspace(job: dict, ws: str) -> bool:
    """A detached job's command names a file inside broker workspace `ws`. A shallow workspace (a home
    folder or above) names too much to tell whose job it is."""
    if len(Path(ws).parts) < 4:
        return False
    args = job.get("argv") if isinstance(job.get("argv"), list) else str(job.get("command") or "").split()
    return any(str(a).startswith("/") and os.path.realpath(str(a)).startswith(ws + "/") for a in args)
