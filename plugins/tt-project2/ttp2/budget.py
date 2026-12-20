# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The money limit. One cap per machine and day, enforced before every model turn.

The day's spend is the larger of ttp2's own ledger and every Claude Code session on this machine (ttp2 turns,
the old harness, the user's chats), priced from their logs.

Rules the code holds, whatever a prompt says:
- There is always a cap. A missing or broken budget file means the default, never "no limit".
- A raise has an end time (at most 24 h). When it ends the base cap is back, with no one acting.
- An agent cannot change the cap: `set` and `raise` refuse when run from inside a turn.
- Every change is written to each project's chat.
"""
from __future__ import annotations

import datetime
import glob
import json
import math
import os
import re
import time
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
    "projects": {},                     # project -> most of a day's cap it may use (`ttp2 budget share`)
}
# $ per million input and cache-read tokens. Output costs 5x input, a 5-minute cache write 1.25x, a 1-hour one 2x.
# A model not listed counts at the dearest rates: the cap errs on the safe side.
PRICES = {"fable-5-2": (8, .2), "opus-5-5": (4, .2), "sonnet-5-5": (2, .1), "haiku-5-5": (.1, .01),
          "opus-4": (5, .5), "sonnet-4": (3, .3), "haiku-4": (1, .1)}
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
    """The settings, every broken value replaced by its default: a typo must never stop the loop or switch the limit off."""
    cfg = dict(DEFAULT)
    got = store.read_json(path(), {}) or {}
    for k, v in (got.items() if isinstance(got, dict) else ()):
        cfg[k] = {**DEFAULT[k], **v} if isinstance(DEFAULT.get(k), dict) and isinstance(v, dict) else v
    for k in ("daily_usd", "work_stop", "pace_alarm_x", "max_parallel"):
        cfg[k] = _num(cfg[k], DEFAULT[k])
    cfg["max_parallel"] = max(1, int(cfg["max_parallel"]))
    cfg["projects"] = {k: _num(v, 0) for k, v in cfg["projects"].items() if 0 < _num(v, 0) <= 1} if isinstance(cfg["projects"], dict) else {}
    for k in ("share", "turn_usd"):
        cfg[k] = {kk: _num((cfg[k] if isinstance(cfg[k], dict) else {}).get(kk, dv), dv) for kk, dv in DEFAULT[k].items()}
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
    """Today's cap and the raise in force, if any. A raise counts only if this tool could have written it: set in the past, ending within 24 h."""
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


def spent(since: float, kind: str | None = None, until: float | None = None, project: str = "") -> float:
    return sum(float(r.get("usd") or 0) for r in ledger() if r.get("ts", 0) >= since and (until is None or r["ts"] < until)
               and (kind is None or r.get("kind") == kind) and project in ("", r.get("project")))


def call_usd(model: str, u: dict) -> float:
    i, read = (0, 0) if "/" in model else next((p for k, p in PRICES.items() if k in model), (10, 1))   # a/b: a tt model, free
    w1 = int((u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0)
    usd = i * (u.get("input_tokens", 0) + 5 * u.get("output_tokens", 0) + 2 * w1
               + 1.25 * max(0, (u.get("cache_creation_input_tokens") or 0) - w1)) + read * u.get("cache_read_input_tokens", 0)
    return usd / 1e6 * (2 if u.get("speed") == "fast" else 1) * (1.1 if u.get("inference_geo") == "us" else 1)


def sessions(start: float) -> float:
    """What every Claude Code session here spent since `start`, from its logs. Each byte is read once (read offsets are kept) and each
    call (logged once per content block) counted once. Looked at once in 5 minutes at most: a look stats every log file."""
    p, since = store.home() / "sessions.json", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(start))
    if (st := store.read_json(p, {}) or {}).get("day") == start and store.now() - st.get("ts", 0) < 300:
        return st["usd"]
    with store.locked(p):
        st = store.read_json(p, {}) or {}
        if st.get("day") != start:
            st = {"day": start, "usd": 0.0, "keys": [], "at": st.get("at", {})}
        keys = set(st["keys"])
        root, mtime = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude") + "/projects", {}
        for f in glob.glob(f"{root}/*/*.jsonl") + glob.glob(f"{root}/*/*/subagents/*.jsonl"):
            try:
                mtime[f] = os.path.getmtime(f)
                if mtime[f] < start or os.path.getsize(f) <= st["at"].get(f, 0):
                    continue
                with open(f, "rb") as fh:
                    fh.seek(st["at"].get(f, 0))
                    data = fh.read(64 << 20)                    # a huge file is read on over several looks
            except OSError:
                continue
            st["at"][f] = st["at"].get(f, 0) + data.rfind(b"\n") + 1           # a half-written line waits
            for line in data[:data.rfind(b"\n")].splitlines():
                if b'"usage"' not in line or b'"assistant"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                    m, key = rec["message"], rec["message"]["id"] + rec.get("requestId", "")
                    if rec["type"] == "assistant" and rec["timestamp"] >= since and key not in keys:
                        keys.add(key)
                        st["usd"] += call_usd(m.get("model") or "", m["usage"])
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
        st["keys"], st["at"], st["ts"] = sorted(keys), {f: n for f, n in st["at"].items() if mtime.get(f, 0) > start - 86400}, store.now()
        store.write_json(p, st)
    return st["usd"]


def used(start: float) -> float:
    return max(spent(start), sessions(start))


def allow(kind: str, now: float | None = None, engine: str = "", project: str = "") -> tuple[bool, str, float]:
    """May a turn of this kind start now? Returns (yes, why not, dollars it may spend)."""
    if engine == "tt":
        return True, "", 1e6          # a hosted model costs nothing per token: the money stop does not hold it
    cfg = load()
    now = store.now() if now is None else now
    (limit, _), start = cap(now, cfg), day_start(now, cfg)
    left = limit - (all_in := used(start))
    if left <= 0.05:
        return False, f"daily cap ${limit:.0f} reached (${all_in:.0f} spent)", 0.0
    if kind != "user" and all_in >= cfg["work_stop"] * limit:
        return False, f"${all_in:.0f} of ${limit:.0f} spent: the rest is kept for the user's own messages", 0.0
    for who, share, k_used in ((f"{kind} work", cfg["share"].get(kind), spent(start, kind)),
                               (project, cfg["projects"].get(project), spent(start, project=project))):
        if share is not None:
            if k_used >= share * limit:
                return False, f"{who} has used its {share:.0%} of today's cap (${k_used:.0f})", 0.0
            left = min(left, share * limit - k_used)
    return True, "", left


def estimate(model: str | None, secs: float) -> float:
    """A Claude turn that ended without printing its bill (killed, crashed) counts at what such turns cost per second this week."""
    rows = [r for r in ledger() if r.get("engine") == "claude" and r.get("ts", 0) > store.now() - 7 * 86400
            and r.get("usd") and r.get("secs") and not r.get("est")]
    same = [r for r in rows if r.get("model") == model] or rows
    return round(secs * sum(r["usd"] for r in same) / sum(r["secs"] for r in same), 2) if same else 0.0


def record(row: dict) -> dict:
    return store.append(store.home() / "ledger.jsonl", {"ts": store.now(), "host": store.host(), **row})


def _announce(text: str) -> None:
    for name in store.local():
        store.chat(name, "ttp2", "notice", text)


def _refuse_agents() -> None:
    if os.environ.get("TTP2_WHO"):
        raise SystemExit("ttp2: the spend cap is the user's to change, not an agent's. "
                         "If work is about to hit it, say so in chat with the numbers and cut the least valuable work.")


def _edit(change) -> str:
    """Refuse agents, change the settings file under its lock, tell every project's chat."""
    _refuse_agents()
    with store.locked(path()):
        cfg = store.read_json(path(), {}) or {}
        msg = change(cfg)
        store.write_json(path(), cfg)
    _announce(msg)
    return msg


def set_share(project: str, share: str) -> str:
    def change(cfg):
        if share != "off" and not 0 < _num(share, 0) <= 1:
            raise SystemExit("ttp2: a share is a fraction of the day's cap above 0 and at most 1, or off")
        cfg["projects"] = {k: v for k, v in (cfg.get("projects") or {}).items() if k != project}
        cfg["projects"].update({project: float(share)} if share != "off" else {})
        return f"Project {project} may now use {'any part' if share == 'off' else f'{float(share):.0%}'} of the day's spend cap."
    return _edit(change)


def set_base(usd: float) -> str:
    def change(cfg):
        if not usd > 0:
            raise SystemExit("ttp2: the cap must be above 0")
        old, cfg["daily_usd"] = cfg.get("daily_usd", DEFAULT["daily_usd"]), float(usd)
        return f"Spend cap on {store.host()} changed from ${old:.0f} to ${usd:.0f} a day."
    return _edit(change)


def raise_cap(usd: float, hours: float, why: str) -> str:
    def change(cfg):
        if not 0 < hours <= MAX_RAISE_H:
            raise SystemExit(f"ttp2: a raise needs --hours between 0 and {MAX_RAISE_H:.0f}; it ends by itself")
        base = float(cfg.get("daily_usd", DEFAULT["daily_usd"]))
        if usd <= base:
            raise SystemExit(f"ttp2: ${usd:.0f} is not above the base cap ${base:.0f}")
        until = store.now() + hours * 3600
        cfg["raise"] = {"usd": float(usd), "until": until, "why": why, "set": store.now()}
        end = datetime.datetime.fromtimestamp(until, zoneinfo.ZoneInfo(load()["tz"])).strftime("%m-%d %H:%M %Z")
        return f"Spend cap on {store.host()} raised to ${usd:.0f} a day until {end} ({why}). It returns to ${base:.0f} by itself."
    return _edit(change)


def line(now: float | None = None) -> str:
    """One line for status headers and chat."""
    cfg = load()
    now = store.now() if now is None else now
    limit, r = cap(now, cfg)
    start = day_start(now, cfg)
    all_in, own, hour = used(start), spent(start), spent(now - 3600)
    out = (f"spend today {store.usd(all_in)} of ${limit:.0f} cap ({all_in / limit:.0%}; every Claude session on this machine, "
           f"ttp2 turns {store.usd(own)}), ttp2 last hour {store.usd(hour)}, "
           f"day resets in {(start + 86400 - now) / 3600:.1f} h")
    if r:
        out += f"; raise to ${r['usd']:.0f} ends in {(r['until'] - now) / 3600:.1f} h, then ${cfg['daily_usd']:.0f}"
    return out
