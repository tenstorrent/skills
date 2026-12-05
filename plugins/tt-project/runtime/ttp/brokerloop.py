# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Broker jobs of this project's own runs that keep failing within seconds (Daemon._self_broker_loops).
A device broker runs its jobs outside the project's process tree, so selfwatch's spawn rate never sees a
helper that resubmits a failing job every few seconds, and each failed job costs the box a health gate.
The broker writes one readable log per job (LOGS; no root, no broker call): its header names the job's
WORKSPACE, its footer the STATUS and RUNTIME. A job whose workspace is a folder under this project's runs
folder is this project's, and the run folder names the task. fast_failures() lists, per run folder, the
jobs of the last window that ended `failed` within fast_s seconds; the daemon stops the task's live
detached jobs (jobstop.end) once a run has broker_fast_n of them and records one event. Only logs the
watch can read count; a missing log folder (a host with no broker) lists nothing.
Settings: selfwatch.broker_fast_n (0 turns it off), broker_window_s, broker_fast_s, broker_logs."""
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


def _fast_failure(path: Path, runs: Path, fast_s: float) -> tuple[str, int] | None:
    """(run folder name, job id) when this log is a job of a run folder that failed within fast_s."""
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        text = path.read_text(errors="replace")
    except OSError:
        return None
    f = dict(_FIELD.findall(text))
    try:
        run = Path(os.path.realpath(f["WORKSPACE"])).relative_to(runs).parts[0]
        failed = f["STATUS"] == "failed" and float(f["RUNTIME"].rstrip("s")) < fast_s
        return (run, int(path.stem.rsplit("_", 1)[1])) if failed else None
    except (KeyError, ValueError, IndexError):
        return None


def fast_failures(logs: Path, runs: Path, now: float, window_s: float, fast_s: float) -> dict[str, list[int]]:
    """Run folder name -> ids of its broker jobs that failed within fast_s and were logged in the last window_s."""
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
        job = _fast_failure(logs / name, runs, fast_s)
        if job:
            out.setdefault(job[0], []).append(job[1])
    return out
