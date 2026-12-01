#!/usr/bin/env python3
"""Price the coordinator wakes that follow a gap over 1 h against keeping the cache warm.

Replays the coordinator run folders under a project's state/runs: for each wake whose gap
since the previous wake's end is over GAP_MIN minutes, it prices what the wake paid for its
cold 1-hour cache writes against what the shipped refresh would have cost: one context re-read
at the cache-read price every WAKE_S after the last use, at most MAX_REFRESH in a row, then the
cache goes cold (so a gap past WAKE_S * MAX_REFRESH + TTL_S is still a cold wake, plus the refreshes
it paid). The records do not say whether work was open or a look due within the hour, which gates
the refresh, so every figure is an upper bound on what the rule saves. With --json it prints the
same replay as one JSON row per wake (before/after USD per cell). Off-switch: coordinator.cache_wake_s=0.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time

GAP_MIN = 60.0
# coordinator.cache_wake_s, coordinator.cache_wake_max and the 1-hour cache lifetime, in seconds.
WAKE_S, MAX_REFRESH, TTL_S = 3000.0, 2, 3600.0
# List prices per million tokens of the project's coordinator model (Opus): input, output,
# cache read, 5-minute cache write, 1-hour cache write.
PRICES = {"in": 4.0, "out": 20.0, "read": 0.2, "w5": 5.0, "w1": 8.0}


def tokens_of(run: str, runs_dir: str) -> dict:
    """input, cache-read, 5-minute and 1-hour cache-write and output tokens of one run, and "rewrite"
    the writes of its first call: after a gap that is the session's old context written again. The
    CLI logs one assistant event per content block, each repeating its call's usage: a call counts once."""
    calls: dict[str, dict] = {}
    try:
        with open(os.path.join(runs_dir, run, "output.jsonl"), errors="replace") as f:
            for n, line in enumerate(f):
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                m = j.get("message") or {}
                if j.get("type") == "assistant" and m.get("usage"):
                    calls[m.get("id") or f"line{n}"] = m["usage"]
    except OSError:
        return {}
    tot = {"in": 0, "read": 0, "w5": 0, "w1": 0, "out": 0, "f5": 0, "f1": 0}
    for i, u in enumerate(calls.values()):
        c = u.get("cache_creation") or {}
        w5, w1 = c.get("ephemeral_5m_input_tokens") or 0, c.get("ephemeral_1h_input_tokens") or 0
        for k, v in (("in", u.get("input_tokens")), ("read", u.get("cache_read_input_tokens")),
                     ("w5", w5), ("w1", w1), ("out", u.get("output_tokens"))):
            tot[k] += v or 0
        if i == 0:
            tot["f5"], tot["f1"] = w5, w1
    return tot if calls else {}


def wake_rows(runs_dir: str, days: float) -> list[dict]:
    """One row per coordinator wake in the window: its gap, tokens and both prices."""
    now = time.time()
    wake = []
    for d in os.listdir(runs_dir):
        pfx = os.path.join(runs_dir, d, "prefix.json")
        ex = os.path.join(runs_dir, d, "exit.json")
        if not d.isdigit() or not (os.path.exists(pfx) and os.path.exists(ex)):
            continue
        try:
            ex = json.load(open(os.path.join(runs_dir, d, "exit.json")))
        except (OSError, ValueError):
            continue
        if not ex.get("started") or not ex.get("ended") or ex["started"] < now - days * 86400:
            continue
        u = tokens_of(d, runs_dir)
        if not u:
            continue
        wake.append({"run": int(d), "started": ex["started"], "ended": ex["ended"], **u})
    wake.sort(key=lambda w: w["started"])
    prev = None
    out = []
    for w in wake:
        gap = (w["started"] - prev) / 60 if prev else None
        prev = w["ended"]
        cold = (w["in"] * PRICES["in"] + w["read"] * PRICES["read"] + w["w5"] * PRICES["w5"]
                + w["w1"] * PRICES["w1"] + w["out"] * PRICES["out"]) / 1e6
        # The refresh: one per WAKE_S after the last use, MAX_REFRESH at most, each extending the cache by
        # TTL_S. A wake inside that reach reads the old context on its first call instead of writing it
        # (its later calls' writes of new tool results stay writes); past it the cache went cold.
        refreshes = min(MAX_REFRESH, int((gap or 0) * 60 // WAKE_S))
        kept = bool(gap) and gap * 60 <= WAKE_S * refreshes + TTL_S
        context = w["read"] + w["w1"] + w["w5"]
        warm = cold + refreshes * context * PRICES["read"] / 1e6
        if kept:
            warm -= (w["f1"] * PRICES["w1"] + w["f5"] * PRICES["w5"]) / 1e6 \
                - (w["f1"] + w["f5"]) * PRICES["read"] / 1e6
        out.append({"run": w["run"], "gap_min": round(gap, 1) if gap else None, "cold_usd": round(cold, 2),
                    "warm_usd": round(warm, 2), "context_tokens": context,
                    "read": w["read"], "w1": w["w1"], "w5": w["w5"], "in": w["in"], "rewrite": w["f1"] + w["f5"] if kept else 0,
                    "read_share": round(w["read"] / max(context + w["in"], 1), 3)})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("runs_dir", help="the project's state/runs folder")
    ap.add_argument("--days", type=float, default=3.0)
    ap.add_argument("--json", action="store_true", help="one JSON row per wake instead of the table")
    ap.add_argument("--cells", action="store_true", help="the cache_hit_after_gap cell, before and after")
    a = ap.parse_args()
    rs = [r for r in wake_rows(a.runs_dir, a.days) if r["gap_min"] is not None and r["gap_min"] > GAP_MIN]
    if a.cells:
        # cache_hit_after_gap: the cache-read share of a post-gap wake's prompt tokens as recorded
        # (before), and as the refresh replays it (after, an upper bound: the refresh runs only while
        # work is open or a look is due, which the records do not show): the first call of a wake the
        # refreshes kept warm reads the old context it re-wrote cold.
        prompt = sum(r["read"] + r["w1"] + r["w5"] + r["in"] for r in rs)
        read = sum(r["read"] for r in rs)
        warm = read + sum(r["rewrite"] for r in rs)
        print(json.dumps({"cache_hit_after_gap": {"before": round(read / max(prompt, 1), 3),
                                                  "after_upper_bound": round(warm / max(prompt, 1), 3)}}))
        return
    if a.json:
        print(json.dumps(rs))
        return
    cold = sum(r["cold_usd"] for r in rs)
    warm = sum(r["warm_usd"] for r in rs)
    for r in rs:
        print(f"run {r['run']}: gap {r['gap_min']:.0f} min, cold ${r['cold_usd']:.2f}, "
              f"keep-warm ${r['warm_usd']:.2f} (re-written {r['rewrite']} tokens, read share "
              f"{r['read_share']:.0%})")
    print(f"total: {len(rs)} wake(s) after a gap over {GAP_MIN:.0f} min: cold ${cold:.2f} vs "
          f"keep-warm ${warm:.2f} (an upper bound on the saving: the refresh runs only while work is open or a look is due)")


if __name__ == "__main__":
    main()
