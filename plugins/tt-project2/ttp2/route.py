# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Which model does which kind of work: the cheapest whose valid benchmark rows pass within `margin` of the best, the
fastest among equally cheap ones, else the class default. models.json (in the ttp2 home) overrides DEFAULT. The validity rules are in
DESIGN.md (Measured routing); `_judge` applies them. Reserved hosted models (tt.reserved) are never used."""
from __future__ import annotations

from . import store

DEFAULT = {"roles": {"coordinator": {"engine": "claude", "model": "opus", "effort": "high"}}, "classes": {
        "code": {"engine": "claude", "model": "opus", "effort": "high"}, "device": {"engine": "claude", "model": "opus", "effort": "high"},
        "research": {"engine": "claude", "model": "opus", "effort": "high"}, "optimize": {"engine": "claude", "model": "opus", "effort": "xhigh"},
        "mechanical": {"engine": "claude", "model": "sonnet", "effort": "medium"}}, # cheapest first; "tt" models cost us nothing per token
    "cost_rank": ["tt", "codex", "claude:haiku", "claude:sonnet", "claude:opus", "claude:fable"],
    "routed": ["mechanical"],     # the only classes a benchmark moves off their default (user 12-22: hard work stays on Opus)
    "margin": 0.10, "min_n": 10, "origin_min": 0.80,
    # Tokens at which Claude Code compacts a session (at least 100000; 0: the CLI's own rule, up to 1M). Each call re-reads them all.
    "context": {"coordinator": 150000, "stream": 200000}, "tt": {"base_url": "https://console.tenstorrent.com/v1",
        "secret": "tt-cloud",            # `ttp2 secret set tt-cloud`; or key_file + key_path to read another store
        "key_file": "", "key_path": [], "default": "zai-org/GLM-5.3", "min_b": 100, "max_inflight": 7, "turns": 2, "models": {
            "zai-org/GLM-5.3": {"context": 128000, "extra": {"temperature": 1.0, "top_p": 0.95, "reasoning_effort": "max"}},
            "moonshotai/Kimi-K3.1-Pro": {"context": 300000, "extra": {"temperature": 1.0, "top_p": 0.95, "reasoning_effort": "high"}},},},
    "bench": {}}      # class -> list of result rows (ttp2 bench record)


def path():
    return store.home() / "models.json"


def load(gone: bool = True) -> dict:
    """The settings now. A hosted model that TT Cloud no longer lists (discover.py) is in none of its lists, unless `gone` is False."""
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT.items()}
    for k, v in (store.read_json(path(), {}) or {}).items():
        cfg[k] = {**cfg[k], **v} if isinstance(cfg.get(k), dict) and isinstance(v, dict) and k != "bench" else v
    if away := gone and (store.read_json(store.home() / "hosted.json", {}) or {}).get("gone"):
        cfg["bench"] = {k: [r | {"valid": False} if r["engine"] == "tt" and r["model"] in away else r for r in rows] for k, rows in cfg["bench"].items()}
        tt = cfg["tt"] = cfg["tt"] | {"models": {m: v for m, v in cfg["tt"]["models"].items() if m not in away}}
        if tt["default"] in away:
            tt["default"] = next((m for m in [*backups(cfg), *tt["models"]] if m not in reserved(cfg)), tt["default"])
    return cfg


def reserved(cfg: dict | None = None) -> dict:
    """The hosted models never used, and why: kept for others (tt.reserved), or not known to have tt.min_b billion parameters (user 12-28, #168)."""
    tt = (cfg or load())["tt"]
    sizes = {**((store.read_json(store.home() / "hosted.json", {}) or {}).get("sizes") or {}), **(tt.get("sizes") or {})}
    kept = r if isinstance(r := tt.get("reserved") or {}, dict) else dict.fromkeys(r, "kept for others' work (tt.reserved in models.json)")
    return {m: f"too small: {n:g} billion parameters, the floor is {tt['min_b']}" if n else "its size is not known: say it in tt.sizes"
            for m, n in sizes.items() if isinstance(n, (int, float)) and n < tt["min_b"]} | kept


def hosted(cfg: dict, model: str) -> dict:
    """A hosted model's settings; for a new one only the window discover.py measured."""
    return cfg["tt"]["models"].get(model) or {"context": ((store.read_json(store.home() / "hosted.json", {}) or {}).get("windows") or {}).get(model, 128000)}


def model_cfg(engine: str, model: str | None, role: str = "stream") -> dict | None:
    """The engine settings for a model; refuses a reserved one, so neither a turn nor a benchmark arm can use it."""
    cfg = load()
    if engine == "tt" and (why := reserved(cfg).get(model := model or cfg["tt"]["default"])):
        raise SystemExit(f"ttp2: {model} is reserved, never used by ttp2: {why}")
    return {"context": cfg["context"].get(role, 0)} if engine == "claude" else (hosted(cfg, model or cfg["tt"]["default"]) if engine == "tt" else None)


def _rank(cfg: dict, row: dict) -> int:
    keys, order = [row["engine"], f"{row['engine']}:{row.get('model')}"], cfg["cost_rank"]
    return min((order.index(k) for k in keys if k in order), default=len(order))


def too_easy(cfg: dict, klass: str, r: dict) -> str:
    """Why a set does not count for this class ('' if it does)."""
    d, o = cfg["classes"].get(klass) or cfg["classes"]["code"], r.get("origin") or ""
    if not o or _rank(cfg, dict(zip(("engine", "model"), o.split(":", 1)))) >= _rank(cfg, d):
        return ""
    return f"set '{r['set']}' comes from {o}'s work, cheaper than the class default {d['engine']}:{d['model']}"


def backups(cfg: dict) -> list[str]:
    """The hosted models that take over a call another one failed: those with a valid row for plain work within `margin` of all it passes, fastest first."""
    rows = [r for r in cfg["bench"].get("mechanical", []) if r["engine"] == "tt" and r.get("valid") and r["n"] >= cfg["min_n"] and r["pass"] / r["n"] >= 1 - cfg["margin"]]
    return [r["model"] for r in sorted(rows, key=lambda r: r.get("secs") or float("inf"))]


def pick(klass: str, skip=frozenset()) -> tuple[dict, str]:
    """The model for a class of work and the reason, in words. A hosted model with no room on TT Cloud now is passed over."""
    from . import bridge                  # bridge imports route
    cfg = load()
    if klass not in cfg["routed"]:
        return dict(cfg["classes"].get(klass) or cfg["classes"]["code"]), f"class default ('{klass}' is hard work: only {', '.join(cfg['routed'])} is routed)"
    rows = [r for r in cfg["bench"].get(klass, []) if r.get("valid") and r["n"] >= cfg["min_n"] and r["model"] not in {*reserved(cfg), *skip}]
    out = sorted({too_easy(cfg, klass, r) for r in rows} - {""})
    rows, note = [r for r in rows if not too_easy(cfg, klass, r)], "".join(f"; left out: {w}" for w in out)
    while rows:
        best = max(r["pass"] / r["n"] for r in rows)
        good = [r for r in rows if r["pass"] / r["n"] >= best - cfg["margin"]]
        r = min(good, key=lambda r: (_rank(cfg, r), r.get("secs") or float("inf"), -r["pass"] / r["n"]))
        if r["engine"] == "tt" and not bridge.usable(r["model"]):
            rows, note = [x for x in rows if x is not r], note + f"; {r['model']} skipped: no room on TT Cloud now"
            continue
        return ({"engine": r["engine"], "model": r["model"], "effort": r.get("effort", "")},
                f"cheapest within {cfg['margin']:.0%} of the best on '{r['set']}': {r['pass']}/{r['n']} (best {best:.0%}"
                + (f", {r['secs']:.0f} s a case" if r.get("secs") else "") + f"){note}")
    return dict(cfg["classes"].get(klass) or cfg["classes"]["code"]), f"class default (no valid benchmark with room for '{klass}' now{note})"


def record(klass: str, row: dict) -> tuple[dict, str]:
    """Store one benchmark result and re-judge every row of the same set. Returns (row, verdict)."""
    if path().exists() and store.read_json(path()) is None:
        raise SystemExit(f"ttp2: {path()} is not valid JSON: nothing recorded, so nothing in it is lost")
    with store.edited(path(), {}) as user:
        cfg = load()
        rows = [r for r in user.get("bench", {}).get(klass, []) if (r["engine"], r["model"], r.get("effort"), r["set"]) !=
                (row["engine"], row["model"], row.get("effort"), row["set"])] + [row]
        same = [r for r in rows if r["set"] == row["set"]]
        for r in same:
            r["valid"], r["why"] = _judge(cfg, r, same)
        user.setdefault("bench", {})[klass] = rows
    return row, row["why"] + (f"; not used for '{klass}': {e}" if (e := too_easy(cfg, klass, row)) else "")


def _judge(cfg: dict, r: dict, same_set: list[dict]) -> tuple[bool, str]:
    if r.get("aside"):                    # set aside by hand: a new row on the set does not bring it back
        return False, r["aside"]
    if r["n"] < cfg["min_n"]:
        return False, f"only {r['n']} cases; at least {cfg['min_n']} are needed"
    o = next((x for x in same_set if f"{x['engine']}:{x['model']}" == (origin := r.get("origin"))), None)
    if o is None:
        return False, f"the origin model {origin} is not measured on this set yet; run it first"
    if o["pass"] / o["n"] < cfg["origin_min"]:
        return False, (f"the origin model {origin} passes only {o['pass']}/{o['n']} of cases taken from its own work: the cases or the grader are broken. Fix them before comparing models")
    return True, f"origin model {origin} passes {o['pass']}/{o['n']}"
