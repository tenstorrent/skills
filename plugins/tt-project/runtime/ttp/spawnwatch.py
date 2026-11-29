# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A model-free alarm for a daemon that keeps starting too many processes.

Daemon._log_spawns measures the processes the daemon itself started in each window. selfwatch.py watches
the worker runs' trees, never the daemon's own, so a loop inside a tick step (a git call per task per
tick) loaded the host for hours with nobody told. check() raises one `spawn_rate` event to the
coordinator once the rate stays at or above config spawnwatch.per_min (default PER_MIN, 0: off) for
spawnwatch.sustain_min minutes (default SUSTAIN_MIN), naming the steps and programs behind it; a window
below the limit ends the episode, so the next one raises again, and so does a stop of the daemon longer than the
sustain time (an episode not yet raised starts over).
"""
from __future__ import annotations

KEY = "spawnwatch"   # kv: {"since": when the rate first passed the limit, "raised": the event went out}
KIND = "spawn_rate"
PER_MIN = 600
SUSTAIN_MIN = 20


def _setting(cfg: dict, key: str, default: float) -> float:
    try:
        return float((cfg.get("spawnwatch") or {}).get(key, default))
    except (TypeError, ValueError):
        return float(default)


def check(db, cfg: dict, rec: dict, now: float) -> bool:
    """Judge one spawn window `rec` (Daemon._log_spawns: ts, window_s, per_min, steps, programs); True
    when it raised the event."""
    limit = _setting(cfg, "per_min", PER_MIN)
    state = db.kv(KEY, {})
    if limit <= 0 or rec["per_min"] < limit:
        if state:
            db.set_kv(KEY, {})
        return False
    sustain = _setting(cfg, "sustain_min", SUSTAIN_MIN) * 60
    since = state.get("since") or now - rec["window_s"]
    if not state.get("raised") and now - since > sustain + rec["window_s"]:
        since = now - rec["window_s"]   # unraised yet no check for longer than that: the daemon was stopped, the episode starts over
    raised = bool(state.get("raised"))
    if not raised and now - since >= sustain - 1:
        say = lambda d: ", ".join(f"{k} {v}" for k, v in d.items()) or "none"
        db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
             (now, "daemon", KIND, f"{KIND}:{since:.0f}", "high",
              f"The daemon has started {rec['per_min']:.0f} processes a minute for {(now - since) / 60:.0f} min "
              f"(limit {limit:.0f}); steps: {say(rec['steps'])}; programs: {say(rec['programs'])}. "
              f"A tick step is likely looping over tasks: find it in daemon.log 'spawns:' lines and fix it.",
              "queued"))
        raised = True
    db.set_kv(KEY, {"since": since, "raised": raised})
    return raised and not state.get("raised")
