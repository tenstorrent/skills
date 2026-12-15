# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A run's cost comparison before a measurement leaves the worker's lifetime.

Use the same job classification as the ETA. Bind it to this run's directory so a
check or nested project inheriting the environment never needs its parent's note.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import eta

ENV = "TTP_SCALE_RUN"
RULE = ('Before this run’s first `ttp detach` launch, write '
        '`ttp note "scale: <pilot time> vs <total time> | <smallest useful check or saved result> '
        '| <what result justifies going larger>"`. Use positive s/m/h/d estimates, pilot <= total across repeats. '
        'Reuse evidence or time one small case. Stop there unless the result warrants more.')


def needs_measurement_cost_check(task: dict) -> bool:
    return task.get("kind") not in ("question", "review") and eta.long_job(task) is not None


# Only timestamped progress entries from this run. Plain mentions in a spec or note do not count.
_TIME = r"([0-9]{1,9}(?:\.[0-9]+)?)\s*([smhd])"
_COST = re.compile(rf"\d\d:\d\d:\d\d \S+ scale:\s*{_TIME}\s+vs\s+{_TIME}")
_SECOND = 1
_MINUTE = 60 * _SECOND
_HOUR = 60 * _MINUTE
_DAY = 24 * _HOUR
_SECONDS = {"s": _SECOND, "m": _MINUTE, "h": _HOUR, "d": _DAY}


def compared(line: str) -> bool:
    fields = line.strip().split("|")
    if len(fields) != 3 or not all(any(c.isalpha() for c in s) for s in fields[1:]):
        return False
    match = _COST.fullmatch(fields[0].rstrip().lower())
    if not match:
        return False
    small, unit, total, full_unit = match.groups()
    return 0 < float(small) * _SECONDS[unit] <= float(total) * _SECONDS[full_unit]


def needs_measurement_cost_comparison(env: dict) -> bool:
    run = env.get(ENV)
    if not run or run != env.get("TTP_RUN_DIR"):
        return False
    try:
        with (Path(run) / "progress.md").open(errors="replace") as notes:
            return not any(compared(line) for line in notes)
    except OSError:
        return True
