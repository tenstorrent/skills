# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Why a tick ran long, model-free: the box's load against its cores and the tt-project service using the
most CPU (Daemon.check_overrun). Reads /proc the way the self-watch does (selfwatch.host, churnwatch.owner);
meant for the tick-watch thread, never the tick."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable

from . import churnwatch, hostcpu, selfwatch

WINDOW_S = 0.5   # how long CPU use is sampled
TOP = 2          # services named
MIN_CORES = 0.5  # a service using less is not named


def cpu_by_service(proc: Path = churnwatch.PROC, window: float = WINDOW_S, sleep: Callable[[float], None] = time.sleep) -> dict:
    """CPU cores each tt-project service (None: the rest of the box) used over `window` seconds."""
    first = hostcpu.procs(str(proc))
    sleep(window)
    last = hostcpu.procs(str(proc))
    if not first or not last or window <= 0:
        return {}
    hz, used = os.sysconf("SC_CLK_TCK"), {}
    for pid, cur in last.items():
        before = first.get(pid)
        if before and before[0] == cur[0] and cur[3] >= before[3]:   # same start time: the same process
            who = churnwatch.owner(pid, proc)
            used[who] = used.get(who, 0.0) + (cur[3] - before[3]) / hz / window
    return used


def box_load_text(base: Path, proc: Path = churnwatch.PROC, cores: int | None = None, window: float = WINDOW_S,
             sleep: Callable[[float], None] = time.sleep) -> str:
    """'box load 276 on 96 cores (2.9x); most CPU: tt-project-x 80 cores, ...', or '' where the host has no
    /proc load figure."""
    cores = cores or hostcpu.cores()
    load = selfwatch.host(Path(proc), Path(base), cores)["load1"]
    if load is None:
        return ""
    text = f"box load {load:g} on {cores} cores ({load / cores:.1f}x)"
    try:
        used = cpu_by_service(Path(proc), window, sleep)
    except Exception:   # a process vanishing mid-read never costs the alert
        used = {}
    top = sorted(((v, k or "processes outside tt-project") for k, v in used.items() if v >= MIN_CORES), reverse=True)[:TOP]
    if top:
        text += "; most CPU: " + ", ".join(f"{k} {v:.0f} cores" for v, k in top)
    return text
