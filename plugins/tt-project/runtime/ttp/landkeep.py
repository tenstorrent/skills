# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What the daemon's dropped-landing sweep (landed.drops) already judged, kept across a restart.

The sweep reads git several times per done code task of the last two weeks. The daemon runs it once
per push-branch tip and remembers the tasks it found carried, so a tip that moves judges only the
rest. That memory lived in the process: every restart (each deploy restarts the daemon) judged every
task again, minutes of git calls a restart. It is kept in kv KEY instead, and trusted for
config landed.drops_recheck_h hours (default RECHECK_H; 0: never kept, as before), after which one full
sweep re-reads every task, so a revert taken in meanwhile is still found.
"""
from __future__ import annotations

KEY = "landing_drops_ok"   # kv: {"since": when the oldest kept answer was judged, "ok": [task ids found carried]}
RECHECK_H = 6


def recheck_s(cfg: dict) -> float:
    """Seconds a kept answer stays trusted, from config landed.drops_recheck_h."""
    try:
        return max(0.0, float((cfg.get("landed") or {}).get("drops_recheck_h", RECHECK_H))) * 3600
    except (TypeError, ValueError):
        return RECHECK_H * 3600.0


def load(db, cfg: dict, now: float) -> tuple[set[int], float]:
    """(task ids the sweep found carried, when the oldest was judged); empty once past the trust time."""
    rec = db.kv(KEY, {})
    try:
        since, ok = float(rec["since"]), {int(t) for t in rec["ok"]}
    except (KeyError, TypeError, ValueError):
        return set(), now
    return (ok, since) if ok and now - since < recheck_s(cfg) else (set(), now)


def save(db, cfg: dict, ok: set[int], since: float) -> None:
    """Keep `ok`, judged from `since` on (nothing is kept when the trust time is 0)."""
    if recheck_s(cfg) > 0:
        db.set_kv(KEY, {"since": since, "ok": sorted(ok)})
