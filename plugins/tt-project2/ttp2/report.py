# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Self-awareness: what was spent, what was delivered, and where the waste is. No model is asked.

`header` is the short status the coordinator reads at the top of every turn.
`full` is the report behind `ttp2 report` and the daily self-review.
Everything comes from the ledger (one row per turn), the items list and the asks file.
"""
from __future__ import annotations

import collections
import statistics

from . import budget, hold, store


def items(name: str) -> dict:
    """The work list, folded from its log: id -> {text, who, added, done, evidence, dropped}."""
    out: dict = {}
    for r in store.rows(store.pdir(name) / "items.jsonl"):
        if r["op"] == "add":
            out[r["id"]] = {"id": r["id"], "text": r["text"], "who": r.get("who", ""), "added": r["ts"],
                            "done": None, "evidence": "", "dropped": None}
        elif r.get("item") in out:
            it = out[r["item"]]
            if r["op"] == "done":
                it.update(done=r["ts"], evidence=r.get("evidence", ""), by=r.get("who", ""))
            elif r["op"] == "drop":
                it.update(dropped=r["ts"], evidence=r.get("evidence", ""))
    return out


def header(name: str, cfg: dict) -> str:
    now = store.now()
    day = budget.day_start(now)
    led = [r for r in budget.ledger() if r.get("project") == name]
    today = sum(r.get("usd") or 0 for r in led if r["ts"] >= day)
    lines = [f"== {name} on {store.host()}, {store.clock(now, '%Y-%m-%d %H:%M %Z')} =="
             + (" PAUSED: no new turns start until `ttp2 resume`" if cfg.get("paused") else ""),
             f"money: {budget.line(now)}; this project today {store.usd(today)}"]
    if hold.holds():
        lines.append("on hold, never touch (`ttp2 hold ls` says why): " + ", ".join(sorted(hold.holds())))
    agents = store.agents(name)
    streams = [a for a in agents.values() if a["role"] == "stream"]
    lines.append(f"streams ({len(streams)}):" if streams else "streams: none yet")
    for a in streams:
        mine = [r for r in led if r["who"] == a["name"] and r["ts"] >= day]
        bits = [f"  {a['name']} [{a['status']}] {a.get('engine')}:{a.get('model') or 'default'}"]
        if a.get("state_text"):
            bits.append(f"- {a['state_text'][:140]}")
        bits.append(f"| last turn {store.fmt_age(now - a['last_end'])} ago" if a.get("last_end") else "| no turn yet")
        bits.append(f"| today {len(mine)} turns ${sum(r.get('usd') or 0 for r in mine):.2f}")
        if a.get("held") and a["status"] == "idle":
            bits.append(f"| {a['held']}")
        if a.get("wait"):
            w = a["wait"]
            bits.append(f"| wakes on: {w['note'][:80]} (by {store.clock(w['deadline'])})")
        if a.get("prs"):
            bits.append(f"| watches {len(a['prs'])} PR(s)")
        if a.get("inbox"):
            bits.append(f"| {len(a['inbox'])} message(s) queued")
        lines.append(" ".join(bits))
    asks = [q for q in store.read_json(store.pdir(name) / "asks.json", []) or [] if q["status"] == "open"]
    for q in asks:
        left = "waits for the user" if q.get("harm") else f"default in {max(0, (q['deadline'] - now) / 60):.0f} min"
        lines.append(f"ask #{q['id']} from {q['who']} ({left}): {q['text'][:120]}")
    its = items(name)
    open_items = [i for i in its.values() if not i["done"] and not i["dropped"]]
    done_24 = [i for i in its.values() if i["done"] and i["done"] >= now - 86400]
    spend_24 = sum(r.get("usd") or 0 for r in led if r["ts"] >= now - 86400)
    line = f"work list: {len(open_items)} open"
    if open_items:
        line += f" (oldest {store.fmt_age(now - min(i['added'] for i in open_items))})"
    line += f", {len(done_24)} delivered in 24 h for {store.usd(spend_24)}"
    if done_24:
        line += f" ({store.usd(spend_24 / len(done_24))} each)"
    lines.append(line)
    return "\n".join(lines)


def full(name: str | None, days: float = 1) -> str:
    """Numbers for one project (or the whole machine with name=None) over the last `days`."""
    now = store.now()
    since = now - days * 86400
    led = [r for r in budget.ledger() if r["ts"] >= since and (name is None or r.get("project") == name)]
    total = sum(r.get("usd") or 0 for r in led)
    label = f"last {days:g} day(s)" + (f", {name}" if name else f", all projects on {store.host()}")
    out = [f"## Report, {label}", f"- Spend: ${total:.2f} in {len(led)} turns. {budget.line(now)}."]
    if not led:
        return "\n".join(out + ["- No turns in this window."])

    def by(key):
        agg: dict = {}
        for r in led:
            k = key(r)
            a = agg.setdefault(k, [0.0, 0, 0.0, 0, 0])
            a[0] += r.get("usd") or 0
            a[1] += 1
            a[2] += r.get("secs") or 0
            a[3] += (r.get("cache_read") or 0) + (r.get("cache_write") or 0) + (r.get("in") or 0)
            a[4] += r.get("calls") or 0
        return sorted(agg.items(), key=lambda x: -x[1][0])

    def table(title, rows):
        out.append(f"- {title}: " + "; ".join(
            f"{k} {store.usd(v[0])} ({v[0] / total:.0%}, {v[1]} turns, {v[2] / 3600:.1f} h)" if total else f"{k} {v[1]} turns"
            for k, v in rows[:8]))
    per = by(lambda r: (f"{r['project']}/" if name is None else "") + r["who"])
    table("By agent", per)
    table("By kind", by(lambda r: r.get("kind", "?")))
    def model(r):
        return f"{r.get('engine')}:{r.get('model') or 'default'}:{r.get('effort') or '-'}"
    table("By model", by(model))
    cold = [r for r in led if r.get("cold")]
    failed = [r for r in led if not r.get("ok") and not r.get("stopped")]
    tok = {k: sum(r.get(k) or 0 for r in led) for k in ("in", "out", "cache_read", "cache_write")}
    out.append(f"- Tokens: output {tok['out'] / 1e6:.2f}M, context re-read from cache {tok['cache_read'] / 1e6:.1f}M, "
               f"context written to cache {tok['cache_write'] / 1e6:.2f}M, uncached input {tok['in'] / 1e6:.2f}M. "
               f"A token costs most when it is first written to the cache; re-reads grow with context size times tool calls.")
    out.append(f"- Cold starts (a session resumed more than an hour after its last turn: its cache has run out, so the whole "
               f"context is written again): {len(cold)} of {len(led)} turns, "
               f"{sum(r.get('cache_write') or 0 for r in cold) / 1e6:.2f}M tokens written to cache in them. "
               f"Failed turns: {len(failed)}, {store.usd(sum(r.get('usd') or 0 for r in failed))}.")
    out.append("- Context per model call (each call re-reads it; `context` in models.json sets where a session compacts): "
               + "; ".join(f"{k} {v[3] / v[4] / 1000:.0f}k tokens over {v[4]} calls" for k, v in per[:8] if v[4]))
    coord = [r for r in led if r.get("role") == "coordinator"]
    if coord:
        out.append(f"- Coordinator: {len(coord)} turns, {store.usd(sum(r.get('usd') or 0 for r in coord))} "
                   f"({sum(r.get('usd') or 0 for r in coord) / total:.0%} of spend)." if total else "")
    names = [name] if name else [n for n in store.projects() if (store.pdir(n) / "project.json").exists()]
    delivered, opened, cycle = [], [], []
    for n in names:
        for it in items(n).values():
            if it["done"] and it["done"] >= since:
                delivered.append((n, it))
                cycle.append(it["done"] - it["added"])
            elif not it["done"] and not it["dropped"]:
                opened.append((n, it))
    if delivered:
        out.append(f"- Delivered: {len(delivered)} items, {store.usd(total / len(delivered))} per item, median "
                   f"{statistics.median(cycle) / 3600:.1f} h from ordered to delivered.")
        for n, it in delivered[:25]:
            out.append(f"  - {it['text'][:110]} ({it['who']}; {it['evidence'][:140]})")
    else:
        out.append(f"- Delivered: nothing in this window for {store.usd(total)}. If work was done, it was not recorded "
                   "(ttp2 item done) or not finished.")
    streams = [r for r in led if r.get("role") == "stream"]      # what a model costs per item its streams deliver
    last = {(r.get("project"), r["who"]): model(r) for r in streams}
    got = collections.Counter(last.get((n, it.get("by")), "not by a stream") for n, it in delivered)
    spend = {k: sum(r.get("usd") or 0 for r in streams if model(r) == k) for k in {*map(model, streams), *got}}
    if spend:
        out.append("- Per delivered item, by the model of the stream that marked it done (its streams' spend / items): "
                   + "; ".join(f"{k} {store.usd(v)} / {got[k]}" + (f" = {store.usd(v / got[k])} each" if got[k] and v else "")
                               for k, v in sorted(spend.items(), key=lambda x: -x[1])))
    stale = [(n, it) for n, it in opened if now - it["added"] > 3 * 86400]
    if opened:
        out.append(f"- Open items: {len(opened)}, of which {len(stale)} older than 3 days"
                   + (": " + "; ".join(f"{it['text'][:60]} ({store.fmt_age(now - it['added'])})" for _n, it in stale[:6])
                      if stale else "."))
    for n in names:
        asks = [q for q in store.read_json(store.pdir(n) / "asks.json", []) or [] if q["ts"] >= since]
        if asks:
            out.append(f"- Asks ({n}): {len(asks)} asked, {sum(q['status'] == 'answered' for q in asks)} answered, "
                       f"{sum(q['status'] == 'defaulted' for q in asks)} went with the default after the wait, "
                       f"{sum(q['status'] == 'open' for q in asks)} open.")
    return "\n".join(x for x in out if x)
