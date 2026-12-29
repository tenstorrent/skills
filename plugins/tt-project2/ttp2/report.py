# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What was spent, delivered and wasted, from the ledger, items and asks (no model is asked): `header` tops every coordinator
turn, `full` is `ttp2 report` and the daily self-review."""
from __future__ import annotations

import collections, re, statistics

from . import budget, hold, links, store


def items(name: str) -> dict:
    """The work list, folded from its log: id -> {text, who, added, done, evidence, dropped}."""
    out: dict = {}
    for r in store.rows(store.pdir(name) / "items.jsonl"):
        if r["op"] == "add":
            out[r["id"]] = {"id": r["id"], "text": r["text"], "who": r.get("who", ""), "added": r["ts"], "done": None, "evidence": "", "dropped": None}
        elif r.get("item") in out:
            ev = r.get("evidence", "")            # reopen: it was not done after all
            out[r["item"]].update({"done": {"done": r["ts"], "evidence": ev, "by": r.get("who", "")}, "drop": {"dropped": r["ts"], "evidence": ev},
                                   "reopen": {"done": None, "dropped": None, "evidence": f"reopened: {ev}"}}.get(r["op"], {}))
    return out


def ask_text(q: dict, said: str = "") -> str:
    """An ask in full, quoted: the question with its options, the recommendation, how it ended. "" for what `said` holds already."""
    flat = lambda s: " ".join(["", *re.findall(r"\w+", links.plain(s).lower()), ""])  # noqa: E731
    whole, answer, said = flat(q["text"]) in flat(said) and flat(q["default"]) in flat(said), q.get("answer") or "", flat(said)
    if whole and (q["status"] == "open" or q["status"] != "defaulted" and len(answer) > 20 and flat(answer) in said):    # a bare "no" proves nothing
        return ""
    end = {"open": "Still open: it waits for the user's word.", "answered": f"Answer: {answer}",
           "defaulted": "Outcome: no answer came, the recommendation was taken."}.get(q["status"], f"Outcome: closed with no answer from the user: {answer}")
    return "> " + "\n".join([f"Ask #{q['id']} from {q['who']}, {store.clock(q['ts'])}:"] + ([] if whole else [q["text"], f"Recommendation: {q['default']}"])
                     + [end]).replace("\n", "\n> ")


def header(name: str, cfg: dict) -> str:
    day, led = budget.day_start(now := store.now()), [r for r in budget.ledger() if r.get("project") == name]
    lines = [f"== {name} on {store.host()}, {store.clock(now, '%Y-%m-%d %H:%M %Z')} ==" + " PAUSED: no new turns start until `ttp2 resume`" * bool(cfg.get("paused")),
             f"money: {budget.line(now)}; this project today {store.usd(sum(r.get('usd') or 0 for r in led if r['ts'] >= day))}"]
    if hold.holds():
        lines.append("on hold, never touch (`ttp2 hold ls` says why): " + ", ".join(sorted(hold.holds())))
    lines.append(f"streams ({len(streams)}):" if (streams := [a for a in store.agents(name).values() if a["role"] == "stream"]) else "streams: none yet")
    for a in streams:
        mine = [r for r in led if r["who"] == a["name"] and r["ts"] >= day and r.get("kind") not in ("warm", "do")]
        bits = [f"  {a['name']} [{a['status']}] {a.get('engine')}:{a.get('model') or 'default'}", f"- {a['state_text'][:140]}" if a.get("state_text") else "",
                f"| last turn {store.fmt_age(now - a['last_end'])} ago" if a.get("last_end") else "| no turn yet", f"| today {len(mine)} turns ${sum(r.get('usd') or 0 for r in mine):.2f}",
                f"| {a['held']}" if a.get("held") and a["status"] == "idle" else "",
                f"| wakes on: {w['note'][:80]} (by {store.clock(w['deadline'])})" if (w := a.get("wait")) else "",
                f"| watches {len(a['prs'])} PR(s)" if a.get("prs") else "", f"| {len(a['inbox'])} message(s) queued" if a.get("inbox") else ""]
        lines.append(" ".join(filter(None, bits)))
    lines += [ask_text(q) for q in store.read_json(store.pdir(name) / "asks.json", []) or [] if q["status"] == "open"]
    its = items(name)
    open_items = [i for i in its.values() if not i["done"] and not i["dropped"]]
    done_24 = [i for i in its.values() if i["done"] and i["done"] >= now - 86400]
    spend_24 = sum(r.get("usd") or 0 for r in led if r["ts"] >= now - 86400)
    lines.append(f"work list: {len(open_items)} open" + (f" (oldest {store.fmt_age(now - min(i['added'] for i in open_items))})" if open_items else "")
                 + f", {len(done_24)} delivered in 24 h for {store.usd(spend_24)}" + (f" ({store.usd(spend_24 / len(done_24))} each)" if done_24 else ""))
    return "\n".join(lines)


BASE = 1798041600, 1798473600        # 12-23 to 12-28, 08:00 PST: the five days before work moved to hosted models (user #165)


def hosted(name: str | None, since: float, until: float) -> str:
    """Paid dollars and what ran on hosted models instead, in one window. Hosted tokens at list price are not savings, so none are named."""
    names, inside = [name] if name else store.local(), lambda rows: [r for r in rows if since <= r["ts"] < until]  # noqa: E731
    led = [r for r in inside(budget.ledger()) if name in (None, r.get("project"))]
    paid, free = sum(r.get("usd") or 0 for r in led), [r for r in led if r.get("engine") == "tt"]
    share = lambda k: sum(r.get(k) or 0 for r in free) / (sum(r.get(k) or 0 for r in led) or 1)  # noqa: E731
    did = [r for n in names for r in inside(store.rows(store.pdir(n) / "do.jsonl"))]
    end, back = collections.Counter(r["end"] if r["end"] != "passed" or r["tries"] < 2 else "retried" for r in did if r["ev"] in ("end", "wake")), sum(
        r["op"] == "reopen" for n in names for r in inside(store.rows(store.pdir(n) / "items.jsonl")))
    done, tt = sum(bool(i["done"]) and since <= i["done"] < until for n in names for i in items(n).values()), inside(store.rows(store.home() / "hosted.jsonl"))
    got, moves = [r for r in tt if r.get("status") == 200 and "waited" in r and not r["who"].startswith("bench-")], collections.Counter(r["ev"] for r in tt)
    late = sum(r["backup"] for r in got)
    return (f"paid {store.usd(paid)} ({store.usd(paid * 86400 / (until - since))} a day), {store.usd(paid / done) if done else '-'} per delivered item ({done}), {back} reopened; hosted "
            f"{share('calls'):.0%} of calls, {share('out'):.0%} of output tokens" + (f"; hosted tasks: {end['passed']} passed, {end['unchecked']} had no check, {end['retried']} passed on the second "
            f"try, {end['failed'] + end['stuck'] + end['no room']} taken over by Opus; by hand on purpose {sum(r['ev'] == 'by-hand' for r in did)}; first readers of a wait: {end['handled']} handled, {end['passed on']} passed on, {end['unread']} failed; agents' messages worked on first: {end['worked']}, {end['work failed']} failed" if did else "")
            + (f"; on this machine {len(got) - late} calls answered by the first model, {late} by a backup, {sum(r['waited'] for r in got):.0f} s waited for them, {moves['paid']} turns given to paid Claude" if tt else ""))


def full(name: str | None, days: float = 1) -> str:
    """Numbers for one project (or the whole machine with name=None) over the last `days`."""
    since = (now := store.now()) - days * 86400
    every = [r for r in budget.ledger() if r["ts"] >= since and (name is None or r.get("project") == name)]
    led, noops = [r for r in every if r.get("kind") not in ("warm", "do")], [r for r in every if r.get("kind") == "warm"]
    total = sum(r.get("usd") or 0 for r in every)
    label = f"last {days:g} day(s)" + (f", {name}" if name else f", all projects on {store.host()}")
    out = [f"## Report, {label}", f"- Spend: ${total:.2f} in {len(led)} turns and {len(noops)} no-ops. {budget.line(now)}.",
           f"- Hosted instead of paid: {hosted(name, since, now)}.", f"  - Before (12-23 to 12-28): {hosted(name, *BASE)}."][:4 if any(r["ts"] < BASE[1] for r in budget.ledger()) else 3]
    for n in (names := [name] if name else store.local()):     # first: a project held all day has no turns
        if hl := [r for r in store.rows(store.pdir(n) / "held.jsonl") if r["ts"] >= since]:
            out.append(f"- Turns held for money ({n}, once per agent, rule and day): " + ", ".join(f"{k} {v}" for k, v in collections.Counter(r["rule"] for r in hl).most_common()) + ".")
    if not led:
        return "\n".join(out + ["- No turns in this window."])

    def by(key):
        agg: dict = {}
        for r in led:
            k = key(r)      # spend, turns, seconds, context tokens, model calls
            agg[k] = [x + y for x, y in zip(agg.get(k, [0] * 5), (r.get("usd") or 0, 1, r.get("secs") or 0, (
                r.get("cache_read") or 0) + (r.get("cache_write") or 0) + (r.get("in") or 0), r.get("calls") or 0))]
        return sorted(agg.items(), key=lambda x: -x[1][0])

    def table(title, rows):
        out.append(f"- {title}: " + "; ".join(
            f"{k} {store.usd(v[0])} ({v[0] / total:.0%}, {v[1]} turns, {store.usd(v[0] / v[1])} each, {v[2] / 3600:.1f} h)" if total else f"{k} {v[1]} turns" for k, v in rows[:8]))
    table("By agent", per := by(lambda r: (f"{r['project']}/" if name is None else "") + r["who"]))
    table("By kind", by(lambda r: r.get("kind", "?")))
    model = lambda r: f"{r.get('engine')}:{(r.get('ran') or r.get('model') or 'default').removeprefix('claude-')}:{r.get('effort') or '-'}"  # noqa: E731
    table("By model", by(model))
    cold, failed = [r for r in led if r.get("cold")], [r for r in led if not r.get("ok") and not r.get("stopped")]
    tok = {k: sum(r.get(k) or 0 for r in led) for k in ("in", "out", "cache_read", "cache_write")}
    out.append(f"- Tokens: output {tok['out'] / 1e6:.2f}M, context re-read from cache {tok['cache_read'] / 1e6:.1f}M, context written to cache {tok['cache_write'] / 1e6:.2f}M, uncached input "
               f"{tok['in'] / 1e6:.2f}M. A token costs most when it is first written to the cache; re-reads grow with context size times tool calls.")
    out.append(f"- Cold starts (a session resumed more than an hour after its last model call: its cache has run out, so the whole context is written again): {len(cold)} of {len(led)} turns, "
               f"{sum(r.get('cache_write') or 0 for r in cold) / 1e6:.2f}M tokens written to cache in them. Failed turns: {len(failed)}, {store.usd(sum(r.get('usd') or 0 for r in failed))}.")
    if noops:
        out.append(f"- Kept warm (a no-op after 55 idle minutes reads the context, so the cache lasts; no turn, not in the figures by agent, kind and "
                   f"model): {len(noops)} no-ops, {store.usd(sum(r['usd'] for r in noops))}, {sum(r['cache_read'] for r in noops) / 1e6:.2f}M tokens read, "
                   f"{sum(r['cache_write'] for r in noops) / 1e6:.2f}M written; {sum(r['cache_read'] <= r['cache_write'] for r in noops)} missed the cache.")
    out.append("- Context per model call (each call re-reads it; `context` in models.json sets where a session compacts): "
               + "; ".join(f"{k} {v[3] / v[4] / 1000:.0f}k tokens over {v[4]} calls" for k, v in per[:8] if v[4]))
    its = [(n, it) for n in names for it in items(n).values()]
    delivered = [(n, it) for n, it in its if it["done"] and it["done"] >= since]
    opened = [(n, it) for n, it in its if not it["done"] and not it["dropped"]]
    if delivered:
        out.append(f"- Delivered: {len(delivered)} items, {store.usd(total / len(delivered))} per item, median "
                   f"{statistics.median(it['done'] - it['added'] for _n, it in delivered) / 3600:.1f} h from ordered to delivered.")
        out += [f"  - {it['text'][:110]} ({it['who']}; {it['evidence'][:140]})" for _n, it in delivered[:25]]
    else:
        out.append(f"- Delivered: nothing in this window for {store.usd(total)}. If work was done, it was not recorded " "(ttp2 item done) or not finished.")
    streams = [r for r in led if r.get("role") == "stream"]      # what a model costs per item its streams deliver
    got = collections.Counter(next((model(r) for w in (it.get("by"), it["who"]) for r in reversed(streams) if (r.get("project"), r["who"]) == (n, w)
                                    and r["ts"] - (r.get("secs") or 0) <= it["done"] + 5), "not by a stream") for n, it in delivered)   # its last turn begun by then
    spend = {k: sum(r.get("usd") or 0 for r in streams if model(r) == k) for k in {*map(model, streams), *got}}
    if spend:
        out.append("- Per delivered item, by the model of its stream (its turn that marked it done, else its owner's last; " "their spend / items): "
                   + "; ".join(f"{k} {store.usd(v)} / {got[k]}" + (f" = {store.usd(v / got[k])} each" if got[k] and v else "")
                               for k, v in sorted(spend.items(), key=lambda x: -x[1])))
    stale = [(n, it) for n, it in opened if now - it["added"] > 3 * 86400]
    if opened:
        out.append(f"- Open items: {len(opened)}, of which {len(stale)} older than 3 days"
                   + (": " + "; ".join(f"{it['text'][:60]} ({store.fmt_age(now - it['added'])})" for _n, it in stale[:6]) if stale else "."))
    for n in names:
        ops = collections.Counter(r["op"] + "/user" * (r.get("who") == "user") for r in store.rows(store.pdir(n) / "items.jsonl") if r["ts"] >= since)
        if ops["done"] + ops["done/user"]:
            out.append(f"- Accuracy ({n}): {ops['done'] + ops['done/user']} marked done, {ops['reopen'] + ops['reopen/user']} reopened, {ops['reopen/user']} of them by the user.")
        js = [r for r in store.rows(store.pdir(n) / "screen.jsonl") if r["ts"] >= since]
        if sc := [r for r in js if r.get("use", "message") == "message"]:
            out.append(f"- Judge calls on messages ({n}): {len(sc)}, {sum(not r['wake'] for r in sc)} held for the next turn, {sum(r['wake'] for r in sc)} woke the receiver, "
                       f"{sum(bool(r.get('failed')) for r in sc)} of them because every judge failed, ${sum(r['usd'] for r in sc):.4f}, median {statistics.median(r['secs'] for r in sc):.1f} s.")
            out += [f"  - held, spot-check: [{store.clock(r['ts'])} to {r['to']}] {' '.join(r['text'].split())[:200]}" for r in sc if r.get("text")][-5:]
        for file, what in (("chat", "chat messages"), ("posts", "posts on Jira, Slack and GitHub")):
            if said := [r for r in store.rows(store.pdir(n) / f"{file}.jsonl") if r["ts"] >= since and r["from"] not in ("user", "chat", "ttp2")]:
                out.append(f"- Agents' {what} ({n}): {len(said)}, {sum(bool(r.get('held')) for r in said)} held back. Was one of these wanted?")
                out += [f"  - #{r['id']} {r['from']}: {' '.join(r['text'].split())[:200]}" for r in said if r.get("held")][-8:]
        if wj := [r for r in js if r.get("use") == "wait"]:
            said = collections.Counter(r["verdict"] for r in wj)
            out.append(f"- Judge calls on waits ({n}): {len(wj)}: {said['met']} said it had happened, {said['broken']} that it broke, "
                       f"{said['wait']} not yet (no model turn), {sum(bool(r.get('failed')) for r in wj)} got no answer, ${sum(r['usd'] for r in wj):.4f}.")
        if wk := [r for r in js if r.get("use") == "woken"]:
            back, jd = [r for r in wk if r["again"]], [r for r in wk if r.get("judged")]
            out.append(f"- Wakes by a wait ({n}): {len(wk)} ({store.usd(sum(r['turn_usd'] for r in wk))}), {len(back)} of them changed nothing "
                       f"({store.usd(sum(r['turn_usd'] for r in back))}); of {len(jd)} judged, {sum(r['again'] for r in jd)} changed nothing.")
        if asks := [q for q in store.read_json(store.pdir(n) / "asks.json", []) or [] if max(q["ts"], q.get("closed") or 0) >= since]:
            out.append(f"- Asks ({n}): {len(asks)} asked, {sum(q['status'] == 'answered' for q in asks)} answered, {sum(q['status'] == 'open' for q in asks)} open"
                       + "".join(f"; #{q['id']} closed with no answer from the user: {q['answer']}" for q in asks if q["status"] == "superseded") + ".")
    return "\n".join(x for x in out if x)
