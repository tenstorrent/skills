# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Which model does which kind of work, decided from benchmark results that passed a validity check.

models.json (in the ttp2 home) overrides the defaults below. A stream is created with a class
(code, device, research, optimize, mechanical); `pick` returns the cheapest model whose measured
pass rate is within `margin` of the best one for that class, the fastest (seconds per case) among
equals. With no valid result the class default is used, so an unmeasured model never gets work by
accident. Cases taken from a model cheaper than the class default are too easy to judge that class:
such a set counts for a class only if its origin costs at least as much as the default, or it is public.

A benchmark row counts only when:
- it has at least `min_n` cases, and
- the cases are known to be solvable: the model whose own past work produced them (the origin)
  passes at least `origin_min` of them on the same set, or, for a public set, the reference
  solutions pass at least `reference_min`.
A set that its own origin model fails measures the cases or the grader, not the models.
"""
from __future__ import annotations

from . import store

DEFAULT = {
    "roles": {
        "coordinator": {"engine": "claude", "model": "fable", "effort": "high"},
    },
    "classes": {
        "code": {"engine": "claude", "model": "opus", "effort": "high"},
        "device": {"engine": "claude", "model": "opus", "effort": "high"},
        "research": {"engine": "claude", "model": "opus", "effort": "high"},
        "optimize": {"engine": "claude", "model": "opus", "effort": "xhigh"},
        "mechanical": {"engine": "claude", "model": "sonnet", "effort": "medium"},
    },
    # cheapest first; "tt" models cost us nothing per token
    "cost_rank": ["tt", "codex", "claude:haiku", "claude:sonnet", "claude:opus", "claude:fable"],
    "margin": 0.10, "min_n": 10, "origin_min": 0.80, "reference_min": 0.95,
    # Tokens at which Claude Code compacts a Claude session (at least 100000; 0: the CLI's own rule, which
    # can be 1M). Every call re-reads the whole context, so cost per call grows with this number.
    "context": {"coordinator": 150000, "stream": 200000},
    "tt": {
        "base_url": "https://console.tenstorrent.com/v1",
        "secret": "tt-cloud",            # `ttp2 secret set tt-cloud`; or key_file + key_path to read another store
        "key_file": "", "key_path": [],
        "default": "zai-org/GLM-5.3", "max_inflight": 7,
        "models": {
            "zai-org/GLM-5.3": {"context": 128000, "extra": {"temperature": 1.0, "top_p": 0.95, "reasoning_effort": "max"}},
            "moonshotai/Kimi-K3.1-Pro": {"context": 128000, "extra": {"temperature": 1.0, "top_p": 0.95, "reasoning_effort": "high"}},
        },
    },
    "bench": {},      # class -> list of result rows (ttp2 bench record)
}


def path():
    return store.home() / "models.json"


def load() -> dict:
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT.items()}
    for k, v in (store.read_json(path(), {}) or {}).items():
        cfg[k] = {**cfg[k], **v} if isinstance(cfg.get(k), dict) and isinstance(v, dict) and k != "bench" else v
    return cfg


def model_cfg(engine: str, model: str | None, role: str = "stream") -> dict | None:
    cfg = load()
    if engine == "claude":
        return {"context": cfg["context"].get(role, 0)}
    return cfg["tt"]["models"].get(model or cfg["tt"]["default"], {}) if engine == "tt" else None


def _rank(cfg: dict, row: dict) -> int:
    keys, order = [row["engine"], f"{row['engine']}:{row.get('model')}"], cfg["cost_rank"]
    return min((order.index(k) for k in keys if k in order), default=len(order))


def too_easy(cfg: dict, klass: str, r: dict) -> str:
    """Why a set does not count for this class ('' if it does)."""
    d, o = cfg["classes"].get(klass) or cfg["classes"]["code"], r.get("origin") or ""
    if o in ("", "none", "public") or _rank(cfg, dict(zip(("engine", "model"), o.split(":", 1)))) >= _rank(cfg, d):
        return ""
    return f"set '{r['set']}' comes from {o}'s work, cheaper than the class default {d['engine']}:{d['model']}"


def pick(klass: str) -> tuple[dict, str]:
    """The model for a class of work and the reason, in words."""
    cfg = load()
    rows = [r for r in cfg["bench"].get(klass, []) if r.get("valid") and r["n"] >= cfg["min_n"]]
    out = sorted({too_easy(cfg, klass, r) for r in rows} - {""})
    rows, note = [r for r in rows if not too_easy(cfg, klass, r)], "".join(f"; left out: {w}" for w in out)
    if not rows:
        return dict(cfg["classes"].get(klass) or cfg["classes"]["code"]), f"class default (no valid benchmark for '{klass}' yet{note})"
    best = max(r["pass"] / r["n"] for r in rows)
    ok = [r for r in rows if r["pass"] / r["n"] >= best - cfg["margin"]]
    r = min(ok, key=lambda r: (_rank(cfg, r), -r["pass"] / r["n"], r.get("secs") or float("inf")))
    return ({"engine": r["engine"], "model": r["model"], "effort": r.get("effort", "")},
            f"cheapest within {cfg['margin']:.0%} of the best on '{r['set']}': {r['pass']}/{r['n']} (best {best:.0%}"
            + (f", {r['secs']:.0f} s a case" if r.get("secs") else "") + f"){note}")


def record(klass: str, row: dict) -> tuple[dict, str]:
    """Store one benchmark result and re-judge every row of the same set. Returns (row, verdict)."""
    with store.locked(path()):
        user = store.read_json(path(), {}) or {}
        cfg = load()
        rows = [r for r in user.get("bench", {}).get(klass, [])
                if (r["engine"], r["model"], r.get("effort"), r["set"]) !=
                (row["engine"], row["model"], row.get("effort"), row["set"])] + [row]
        same = [r for r in rows if r["set"] == row["set"]]
        for r in same:
            r["valid"], r["why"] = _judge(cfg, r, same)
        user.setdefault("bench", {})[klass] = rows
        store.write_json(path(), user)
    return row, row["why"] + (f"; not used for '{klass}': {e}" if (e := too_easy(cfg, klass, row)) else "")


def _judge(cfg: dict, r: dict, same_set: list[dict]) -> tuple[bool, str]:
    if r["n"] < cfg["min_n"]:
        return False, f"only {r['n']} cases; at least {cfg['min_n']} are needed"
    origin = r.get("origin") or ""
    if origin in ("", "none", "public"):
        ref = r.get("reference_pass")
        if ref is None or ref < cfg["reference_min"]:
            return False, ("no origin model and no reference pass rate: show that the reference solutions pass "
                           f"at least {cfg['reference_min']:.0%} of the cases (--reference-pass)")
        return True, f"reference solutions pass {ref:.0%}"
    o = next((x for x in same_set if f"{x['engine']}:{x['model']}" == origin), None)
    if o is None:
        return False, f"the origin model {origin} is not measured on this set yet; run it first"
    if o["pass"] / o["n"] < cfg["origin_min"]:
        return False, (f"the origin model {origin} passes only {o['pass']}/{o['n']} of cases taken from its own work: "
                       "the cases or the grader are broken. Fix them before comparing models")
    return True, f"origin model {origin} passes {o['pass']}/{o['n']}"
