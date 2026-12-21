# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The money limit: one cap a day for all projects on every machine, enforced before every model turn. Machines swap their
figures through the hub (relay.py); one that cannot be reached counts at its last figure. Its rules: DESIGN.md, Money rules."""
from __future__ import annotations

import datetime, glob, json, math, os, re, time, zoneinfo

from . import store

DEFAULT = {"daily_usd": 1000.0,                # base cap for all projects on every machine (the user's word, 12-17)
    "day_start": "08:00", "tz": "America/Los_Angeles", "raise": None,                      # {"usd":, "until":, "why":}
    "share": {"bench": 0.10, "self": 0.05},   # most of a day's cap that benchmarks / harness self-work may use
    "work_stop": 0.98,                  # background work stops here; the rest is kept for the user's own messages
    "turn_usd": {"coordinator": 6.0, "stream": 30.0},   # most one turn may spend
    "max_parallel": 4,                  # stream turns at once on this machine
    "pace_alarm_x": 3.0,                # alarm when the last hour ran this many times the even pace
    "projects": {},                     # project -> its budget, a share of a day's cap (`ttp2 budget share`): a yardstick, never a stop
}
LAST_STRETCH = 0.10    # the last tenth of the cap before work stops: there, projects under their budget go first
# $ per million input and cache-read tokens. Output costs 5x input, a 5-minute cache write 1.25x, a 1-hour one 2x.
# A model not listed counts at the dearest rates: the cap errs on the safe side.
PRICES = {"fable-5-2": (8, .2), "opus-5-5": (4, .2), "sonnet-5-5": (2, .1), "haiku-5-5": (.1, .01),
          "opus-4": (5, .5), "sonnet-4": (3, .3), "haiku-4": (1, .1)}
MAX_RAISE_H = 24.0


def path():
    return store.home() / "budget.json"


def _num(v, default: float) -> float:
    try:
        return v if math.isfinite(v := float(v)) and v > 0 else default
    except (TypeError, ValueError):
        return default


def _nums(d: dict, *keys) -> bool:
    return all(isinstance(d.get(k), (int, float)) and not isinstance(d[k], bool) and math.isfinite(d[k]) for k in keys)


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
        if (math.isfinite(usd) and usd > cfg["daily_usd"] and since <= now < until and until - since <= MAX_RAISE_H * 3600 + 60):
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
    call (logged once per content block) counted once. Looked at once in 5 minutes at most (a look stats every log file), at once
    again while a look left data unread. A log never read before is read from near the day's first line."""
    p, since = store.home() / "sessions.json", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(start))
    if (st := store.read_json(p, {}) or {}).get("day") == start and store.now() - st.get("ts", 0) < 300:
        return st["usd"]
    with store.locked(p):
        st = store.read_json(p, {}) or {}
        if st.get("day") != start:
            st = {"day": start, "usd": 0.0, "keys": [], "at": st.get("at", {})}
        keys, behind = set(st["keys"]), False
        root, mtime = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude") + "/projects", {}
        for f in glob.glob(f"{root}/*/*.jsonl") + glob.glob(f"{root}/*/*/subagents/*.jsonl"):
            try:
                mtime[f] = os.path.getmtime(f)
                if mtime[f] < start or os.path.getsize(f) <= st["at"].get(f, 0):
                    continue
                with open(f, "rb") as fh:
                    if f not in st["at"]:
                        st["at"][f] = _day_at(fh, os.path.getsize(f), since)
                    fh.seek(st["at"][f])
                    data = fh.read(64 << 20)                    # a huge file is read on over several looks
                    behind |= len(data) == 64 << 20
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
        st["keys"], st["at"], st["ts"] = sorted(keys), {f: n for f, n in st["at"].items() if mtime.get(f, 0) > start - 86400}, store.now() * (not behind)
        store.write_json(p, st)
    return st["usd"]


def _day_at(fh, size: int, since: str) -> int:
    """A byte offset in a log at or before its first line from `since` on (logs are written in time order), found by bisection."""
    lo, hi = 0, size
    while hi - lo > 1 << 20:
        fh.seek(mid := (lo + hi) // 2)
        m = re.search(rb'"timestamp": ?"([^"]+)"', (chunk := fh.read(1 << 16))[chunk.find(b"\n") + 1:])
        lo, hi = (mid, hi) if m and m[1].decode(errors="replace") < since else (lo, mid)
    return lo


def used(start: float) -> float:
    return max(spent(start), sessions(start))


def figure() -> dict:
    """This machine's spend today, as it goes to the other machines."""
    cfg, start = load(), day_start()
    return {"day": start, "usd": used(start), "ts": store.now(), "cap": cfg["daily_usd"], "cap_ts": cfg.get("cap_ts", 0), "raise": cap()[1],
            "projects": {p: spent(start, project=p) for p in {r.get("project") for r in ledger() if r.get("ts", 0) >= start} - {None}}}


def elsewhere(start: float) -> dict:
    """The last figure each other machine sent for this day."""
    return {h: f for h, f in (store.read_json(store.home() / "elsewhere.json", {}) or {}).items() if f.get("day") == start and h != store.host()}


def exchange(got: dict) -> dict:
    """Keep the newer figures another machine sent (a newer cap set there holds here too); answer with this machine's and those it knows."""
    p = store.home() / "elsewhere.json"
    with store.locked(p):
        known = store.read_json(p, {}) or {}
        known.update({h: f for h, f in got.items() if h != store.host() and f.get("ts", 0) > known.get(h, {}).get("ts", 0)})
        store.write_json(p, known)
    cfg, soon = load(), store.now() + 300                 # a cap or raise set in the future (beyond clock skew) is not believed
    caps = [f for f in known.values() if _nums(f, "cap", "cap_ts") and f["cap"] > 0 and f["cap_ts"] <= soon]
    if (new := max(caps, key=lambda f: f["cap_ts"], default={})).get("cap_ts", 0) > cfg.get("cap_ts", 0):
        set_base(new["cap"], new["cap_ts"])
    r = max((r for f in known.values() if isinstance(r := f.get("raise"), dict) and _nums(r, "usd", "set", "until")
             and r["set"] <= soon and r["until"] - r["set"] <= MAX_RAISE_H * 3600 + 60), key=lambda r: r["set"], default={})
    if r.get("set", 0) > (cfg["raise"] if isinstance(cfg["raise"], dict) else {}).get("set", 0):
        def adopt(c):
            c["raise"] = r
            return (f"Spend cap for all projects raised to ${r['usd']:.0f} a day until {store.clock(r['until'])} ({r.get('why', '')}), "
                    "set on another machine.")
        _edit(adopt)
    return {store.host(): figure(), **{h: f for h, f in known.items() if h not in got}}


def allow(kind: str, now: float | None = None, engine: str = "", project: str = "") -> tuple[bool, str, float]:
    """May a turn of this kind start now? Returns (yes, why not, dollars it may spend)."""
    if engine == "tt":
        return True, "", 1e6          # a hosted model costs nothing per token: the money stop does not hold it
    cfg = load()
    now = store.now() if now is None else now
    (limit, _), start = cap(now, cfg), day_start(now, cfg)
    far = elsewhere(start).values()
    left = limit - (all_in := used(start) + sum(f["usd"] for f in far))
    if left <= 0.05:
        return False, f"daily cap: ${limit:.0f} for all projects reached (${all_in:.0f} spent)", 0.0
    if kind != "user" and (left := min(left, cfg["work_stop"] * limit - all_in)) <= 0:
        return False, f"work stop: ${all_in:.0f} of ${limit:.0f} spent, the rest is kept for the user's own messages", 0.0
    if (share := cfg["share"].get(kind)) is not None:
        if (k_used := spent(start, kind)) >= share * limit:
            return False, f"{kind} share: {kind} work has used its {share:.0%} of today's cap (${k_used:.0f})", 0.0
        left = min(left, share * limit - k_used)
    if project and kind != "user" and all_in >= (cfg["work_stop"] - LAST_STRETCH) * limit:
        free = unused(start, far, cfg, limit)       # only in the last stretch: a project past its budget gives way to those under theirs
        held = sum(v for q, v in free.items() if v < cfg["projects"][q] * limit)        # that are at work today
        if not free.get(project) and (left := left - held) <= 0.05:
            return False, f"last stretch: projects under their budget go first (${held:.0f} of theirs unused)", 0.0
    return True, "", left


def unused(start: float, far, cfg: dict, limit: float) -> dict:
    """What each project with a budget has not yet spent of it today, on every machine."""
    return {q: max(0, b * limit - spent(start, project=q) - sum(f.get("projects", {}).get(q, 0) for f in far)) for q, b in cfg["projects"].items()}


def over(project: str, now: float | None = None) -> str:
    """'' or, for a project past its budget today, the numbers. A yardstick: nothing is held for it."""
    if not (b := (cfg := load())["projects"].get(project)):
        return ""
    now = store.now() if now is None else now
    (limit, _), start = cap(now, cfg), day_start(now, cfg)
    used_p = spent(start, project=project) + sum(f.get("projects", {}).get(project, 0) for f in elsewhere(start).values())
    return f"{project} has spent ${used_p:.0f} today, past its budget of {b:.0%} (${b * limit:.0f}) of the ${limit:.0f} cap" if used_p > b * limit else ""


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


def _edit(change) -> str:
    """Refuse agents, change the settings file under its lock, tell every project's chat."""
    if os.environ.get("TTP2_WHO"):
        raise SystemExit("ttp2: the spend cap is the user's to change, not an agent's. "
                         "If work is about to hit it, say so in chat with the numbers and cut the least valuable work.")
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
        cfg["projects"] = {**{k: v for k, v in (cfg.get("projects") or {}).items() if k != project}, **({project: float(share)} if share != "off" else {})}
        return (f"Project {project} has no budget now." if share == "off" else f"Project {project}'s budget: {float(share):.0%} of the day's cap. "
                f"A yardstick, not a stop: past it, chat says so once a day, and in the last {LAST_STRETCH:.0%} of the day's money "
                "projects under their budget go first.")
    return _edit(change)


def set_base(usd: float, ts: float | None = None) -> str:
    """The cap for all projects on every machine; `ts`: when it was set on another machine."""
    def change(cfg):
        if not usd > 0:
            raise SystemExit("ttp2: the cap must be above 0")
        old, cfg["daily_usd"], cfg["cap_ts"] = cfg.get("daily_usd", DEFAULT["daily_usd"]), float(usd), ts or store.now()
        return f"Spend cap for all projects on every machine changed from ${old:.0f} to ${usd:.0f} a day."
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
        return f"Spend cap for all projects raised to ${usd:.0f} a day until {end} ({why}). It returns to ${base:.0f} by itself."
    return _edit(change)


def line(now: float | None = None) -> str:
    """One line for status headers and chat."""
    cfg = load()
    now = store.now() if now is None else now
    (limit, r), start = cap(now, cfg), day_start(now, cfg)
    here, far, own, hour = used(start), elsewhere(start), spent(start), spent(now - 3600)
    claude = sum(float(x.get("usd") or 0) for x in ledger() if x.get("ts", 0) >= start and x.get("engine") == "claude")
    out = (f"spend today {store.usd(all_in := here + sum(f['usd'] for f in far.values()))} of ${limit:.0f} cap for all projects "
           f"({all_in / limit:.0%}; {store.host()}: ttp2 turns {store.usd(own)}, Claude outside projects {store.usd(max(0, here - claude))}"
           + "".join(f"; {h} {store.usd(f['usd'])}, {store.fmt_age(now - f['ts'])} old" for h, f in sorted(far.items()))
           + f"), ttp2 last hour {store.usd(hour)}, day resets in {(start + 86400 - now) / 3600:.1f} h")
    if r:
        out += f"; raise to ${r['usd']:.0f} ends in {(r['until'] - now) / 3600:.1f} h, then ${cfg['daily_usd']:.0f}"
    return out
