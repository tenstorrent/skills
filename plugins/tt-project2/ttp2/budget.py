# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The money limit. One cap per machine and day, enforced before every model turn.

Rules the code holds, whatever a prompt says:
- There is always a cap. A missing or broken budget file means the default, never "no limit".
- A raise has an end time (at most 24 h). When it ends the base cap is back, with no one acting.
- An agent cannot change the cap: `set` and `raise` refuse when run from inside a turn.
- Every change is written to each project's chat.
"""
from __future__ import annotations

import datetime
import math
import os
import re
import zoneinfo

from . import store

DEFAULT = {
    "daily_usd": 300.0,                 # base cap for this machine
    "day_start": "08:00",
    "tz": "America/Los_Angeles",
    "raise": None,                      # {"usd":, "until":, "why":}
    "share": {"bench": 0.10, "self": 0.05},   # most of a day's cap that benchmarks / harness self-work may use
    "work_stop": 0.90,                  # background work stops here; the rest is kept for the user's own messages
    "turn_usd": {"coordinator": 6.0, "stream": 30.0},   # most one turn may spend
    "max_parallel": 4,                  # stream turns at once on this machine
    "pace_alarm_x": 3.0,                # alarm when the last hour ran this many times the even pace
}
MAX_RAISE_H = 24.0


def path():
    return store.home() / "budget.json"


def _num(v, default: float) -> float:
    try:
        v = float(v)
        return v if math.isfinite(v) and v > 0 else default
    except (TypeError, ValueError):
        return default


def load() -> dict:
    """The settings, with every broken value replaced by its default: a typo must never stop the loop
    or switch the limit off."""
    cfg = dict(DEFAULT)
    got = store.read_json(path(), {}) or {}
    for k, v in (got.items() if isinstance(got, dict) else ()):
        cfg[k] = {**DEFAULT[k], **v} if isinstance(DEFAULT.get(k), dict) and isinstance(v, dict) else v
    for k in ("daily_usd", "work_stop", "pace_alarm_x", "max_parallel"):
        cfg[k] = _num(cfg[k], DEFAULT[k])
    cfg["max_parallel"] = max(1, int(cfg["max_parallel"]))
    for k in ("share", "turn_usd"):
        d = cfg[k] if isinstance(cfg[k], dict) else {}
        cfg[k] = {kk: _num(d.get(kk, dv), dv) for kk, dv in DEFAULT[k].items()}
    try:
        zoneinfo.ZoneInfo(cfg["tz"])
    except Exception:
        cfg["tz"] = DEFAULT["tz"]
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", str(cfg["day_start"])):
        cfg["day_start"] = DEFAULT["day_start"]
    return cfg


def day_start(now: float | None = None, cfg: dict | None = None) -> float:
    cfg = cfg or load()
    now = store.now() if now is None else now
    hh, mm = (int(x) for x in cfg["day_start"].split(":"))
    t = datetime.datetime.fromtimestamp(now, zoneinfo.ZoneInfo(cfg["tz"]))
    start = t.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return (start - datetime.timedelta(days=int(start > t))).timestamp()      # the day began yesterday


def cap(now: float | None = None, cfg: dict | None = None) -> tuple[float, dict | None]:
    """Today's cap and the raise that is in force, if any. A raise counts only while it is one this
    tool could have written: set in the past, ending within 24 hours of when it was set."""
    cfg = cfg or load()
    now = store.now() if now is None else now
    r = cfg.get("raise")
    try:
        usd, until, since = float(r["usd"]), float(r["until"]), float(r["set"])
        if (math.isfinite(usd) and usd > cfg["daily_usd"] and since <= now < until
                and until - since <= MAX_RAISE_H * 3600 + 60):
            return usd, r
    except (TypeError, ValueError, KeyError):
        pass
    return float(cfg["daily_usd"]), None


_cache: dict = {}


def ledger() -> list[dict]:
    p = store.home() / "ledger.jsonl"
    try:
        st = p.stat()
    except OSError:
        return []
    key = (str(p), st.st_size, st.st_mtime_ns)
    if _cache.get("key") != key:
        _cache["key"], _cache["rows"] = key, store.rows(p)
    return _cache["rows"]


def spent(since: float, kind: str | None = None, until: float | None = None) -> float:
    return sum(float(r.get("usd") or 0) for r in ledger()
               if r.get("ts", 0) >= since and (until is None or r["ts"] < until) and (kind is None or r.get("kind") == kind))


def allow(kind: str, now: float | None = None, engine: str = "") -> tuple[bool, str, float]:
    """May a turn of this kind start now? Returns (yes, why not, dollars it may spend)."""
    if engine == "tt":
        return True, "", 1e6          # a hosted model costs nothing per token: the money stop does not hold it
    cfg = load()
    now = store.now() if now is None else now
    (limit, _), start = cap(now, cfg), day_start(now, cfg)
    left = limit - (used := spent(start))
    if left <= 0.05:
        return False, f"daily cap ${limit:.0f} reached (${used:.0f} spent)", 0.0
    if kind != "user" and used >= cfg["work_stop"] * limit:
        return False, f"${used:.0f} of ${limit:.0f} spent: the rest is kept for the user's own messages", 0.0
    share = cfg["share"].get(kind)
    if share is not None:
        k_used = spent(start, kind)
        if k_used >= share * limit:
            return False, f"{kind} work has used its {share:.0%} of today's cap (${k_used:.0f})", 0.0
        left = min(left, share * limit - k_used)
    return True, "", left


def estimate(model: str | None, secs: float) -> float:
    """A Claude turn that ended without printing its bill (killed, crashed): count it at what such
    turns cost per second this week."""
    rows = [r for r in ledger() if r.get("engine") == "claude" and r.get("ts", 0) > store.now() - 7 * 86400
            and r.get("usd") and r.get("secs") and not r.get("est")]
    same = [r for r in rows if r.get("model") == model] or rows
    if not same:
        return 0.0
    return round(secs * sum(r["usd"] for r in same) / sum(r["secs"] for r in same), 2)


def record(row: dict) -> dict:
    return store.append(store.home() / "ledger.jsonl", {"ts": store.now(), "host": store.host(), **row})


def _announce(text: str) -> None:
    for name in store.projects():
        if (store.pdir(name) / "project.json").exists():
            store.chat(name, "ttp2", "notice", text)


def _refuse_agents() -> None:
    if os.environ.get("TTP2_WHO"):
        raise SystemExit("ttp2: the spend cap is the user's to change, not an agent's. "
                         "If work is about to hit it, say so in chat with the numbers and cut the least valuable work.")


def set_base(usd: float) -> str:
    _refuse_agents()
    if not usd > 0:
        raise SystemExit("ttp2: the cap must be above 0")
    with store.locked(path()):
        cfg = store.read_json(path(), {}) or {}
        old = cfg.get("daily_usd", DEFAULT["daily_usd"])
        cfg["daily_usd"] = float(usd)
        store.write_json(path(), cfg)
    msg = f"Spend cap on {store.host()} changed from ${old:.0f} to ${usd:.0f} a day."
    _announce(msg)
    return msg


def raise_cap(usd: float, hours: float, why: str) -> str:
    _refuse_agents()
    if not 0 < hours <= MAX_RAISE_H:
        raise SystemExit(f"ttp2: a raise needs --hours between 0 and {MAX_RAISE_H:.0f}; it ends by itself")
    with store.locked(path()):
        cfg = store.read_json(path(), {}) or {}
        base = float(cfg.get("daily_usd", DEFAULT["daily_usd"]))
        if usd <= base:
            raise SystemExit(f"ttp2: ${usd:.0f} is not above the base cap ${base:.0f}")
        until = store.now() + hours * 3600
        cfg["raise"] = {"usd": float(usd), "until": until, "why": why, "set": store.now()}
        store.write_json(path(), cfg)
    end = datetime.datetime.fromtimestamp(until, zoneinfo.ZoneInfo(load()["tz"])).strftime("%m-%d %H:%M %Z")
    msg = f"Spend cap on {store.host()} raised to ${usd:.0f} a day until {end} ({why}). It returns to ${base:.0f} by itself."
    _announce(msg)
    return msg


def line(now: float | None = None) -> str:
    """One line for status headers and chat."""
    cfg = load()
    now = store.now() if now is None else now
    limit, r = cap(now, cfg)
    start = day_start(now, cfg)
    used, hour = spent(start), spent(now - 3600)
    left_h = (start + 86400 - now) / 3600
    out = f"spend today {store.usd(used)} of ${limit:.0f} cap ({used / limit:.0%}), last hour {store.usd(hour)}, day resets in {left_h:.1f} h"
    if r:
        out += f"; raise to ${r['usd']:.0f} ends in {(r['until'] - now) / 3600:.1f} h, then ${cfg['daily_usd']:.0f}"
    return out
