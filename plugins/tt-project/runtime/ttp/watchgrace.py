"""A command schedule's grace window for keyed lines (payload `grace_min`, default 0: off).

A check of a route that heals on its own (a tunnel, a relay, a flaky link) would otherwise wake the
coordinator, page another project or open an issue on a short blip that is gone by the next run.
With `grace_min` set, a keyed line (one with a JSON `"key"`) at `normal` or above (or with no
severity) is held until that key has been reported for that long: before then nothing is observed,
paged or counted. Every run past the grace reports it at the line's own severity but at least
`normal`; the screen decides what that wakes (its open issue reminds by its rewake rule). Keyed `low`
and `info` lines (a routine "in sync") are never held: they pass through as rated (holds). A non-error
keyed JSON line with `"now": true` is also never held: it passes at its own severity and neither starts
nor resets a grace clock, including one already stored for its key.

Error lines (`"error": true` or `"side"`: the check could not run) share one clock, ERROR_KEY: inside
the grace they are a retry, held like a keyed line, so the run is not a failed run and the schedule's
failure count waits; past it they are reported as errors again and the run fails as it would without
a grace. A crash or timeout of the command itself is never held: that is the script, not the route.

The first time each key was seen is kept on disk (kv `watch_grace:<schedule>`), so the window spans
runs and daemon restarts. A run that ends normally without the key, or that reports it cleared,
forgets it: the next sighting counts afresh (a run with no error line ends the error clock). A run
that could not run (only error lines, or a failed command) keeps the keyed clocks: it says nothing
about the route. Unkeyed lines are never held: their text may change every run, so no clock could
span them. Only awake time counts: a host sleep the daemon detected (`sleeps`, its kv `host_sleeps`)
pauses every clock, so a laptop's night never runs a grace out.
"""
from __future__ import annotations

import time

from . import schedule

KV = "watch_grace:"   # + schedule name: {"<key>": {"first": ts, "last": ts}}
HOLD, PASS = "hold", "pass"
_RANK = {"info": 0, "low": 0, "normal": 1, "high": 2, "critical": 3}
ERROR_KEY = "(check could not run)"   # the one clock of a schedule's error lines


def holds(severity) -> bool:
    """Whether a keyed line at `severity` is held in the grace: not a `low` or `info` one."""
    return not (isinstance(severity, str) and _RANK.get(severity.strip().lower(), 1) < _RANK["normal"])


def grace_s(payload: dict | None) -> float:
    """The schedule's grace in seconds (0: off, also for a bad value)."""
    try:
        v = float((payload or {}).get("grace_min") or 0)
    except (TypeError, ValueError):
        return 0.0
    return v * 60 if v == v and v > 0 else 0.0


def _age(e: dict, now: float, sleeps: list | None) -> float:
    """Awake seconds since `e` was first seen."""
    first = float(e["first"])
    return max(0.0, now - first - schedule.idle_s(sleeps, first, now))


def step(state: dict, key: str, now: float, grace: float, severity: str | None,
         sleeps: list | None = None) -> tuple[str, str | None]:
    """One sighting of `key`: (HOLD, None) while inside the grace, (PASS, its rating but at least
    normal) past it. Updates `state` in place."""
    if grace <= 0:
        return PASS, severity
    e = state.get(key)
    if not isinstance(e, dict) or not isinstance(e.get("first"), (int, float)):
        e = state[key] = {"first": now}
    e["last"] = now
    if _age(e, now, sleeps) < grace:
        return HOLD, None
    return PASS, severity if _RANK.get(severity or "", -1) > _RANK["normal"] else "normal"


def forget(state: dict, seen: set[str]) -> dict:
    """The keys still reported this run (a normal run: a key it no longer prints is over)."""
    return {k: v for k, v in state.items() if k in seen}


def status(state: dict, grace: float, key: str | None = None, now: float | None = None,
           sleeps: list | None = None) -> list[str]:
    """One line per key: `ok`, `retrying` (inside its grace) or `down` (past it)."""
    now = time.time() if now is None else now
    keys = [key] if key else sorted(state)
    out = []
    for k in keys:
        e = state.get(k)
        if not isinstance(e, dict) or not isinstance(e.get("first"), (int, float)):
            out.append(f"{k}: ok")
            continue
        age = _age(e, now, sleeps)
        if grace > 0 and age < grace:
            out.append(f"{k}: retrying for {age / 60:.0f} min ({(grace - age) / 60:.0f} min of grace left)")
        else:
            out.append(f"{k}: down for {age / 60:.0f} min (past its {grace / 60:g} min grace)")
    return out
