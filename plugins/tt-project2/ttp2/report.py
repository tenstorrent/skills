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
        mine = [r for r in led if r["who"] == a["name"] and r["ts"] >= day and r.get("kind") != "warm" and r.get("role") != "do"]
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
    lines.append(f"work list: {len(open_items)} open" + (f" (oldest {store.fmt_age(now - min(i['added'] for i in open_items))})" if open_items else "")
                 + f", {len(done_24)} delivered in 24 h")
    return "\n".join(lines)


def hosted(name: str | None, since: float) -> str:
    """Paid dollars and what ran on hosted models instead. Hosted tokens at list price are not savings, so none are named."""
    names, inside = [name] if name else store.local(), lambda rows: [r for r in rows if r["ts"] >= since]  # noqa: E731
    led = [r for r in inside(budget.ledger()) if name in (None, r.get("project"))]
    paid, free = sum(r.get("usd") or 0 for r in led), [r for r in led if r.get("engine") == "tt"]
    share = lambda k: sum(r.get(k) or 0 for r in free) / (sum(r.get(k) or 0 for r in led) or 1)  # noqa: E731
    did = [r for n in names for r in inside(store.rows(store.pdir(n) / "do.jsonl")) if not r.get("usd")]
    end = collections.Counter(r["end"] if r["end"] != "passed" or r["tries"] < 2 else "retried" for r in did if r["ev"] in ("end", "wake"))
    tt = inside(store.rows(store.home() / "hosted.jsonl"))
    got, moves = [r for r in tt if r.get("status") == 200 and "waited" in r and not r["who"].startswith("bench-")], collections.Counter(r["ev"] for r in tt)
    late = sum(r["backup"] for r in got)
    return (f"paid {store.usd(paid)} ({store.usd(paid * 86400 / (store.now() - since))} a day); hosted {share('calls'):.0%} of calls, "
            f"{share('out'):.0%} of output tokens (long-term about 90%; no proof of saving by itself)" + (f"; hosted tasks: {end['passed']} passed, {end['unchecked']} had no check, {end['retried']} passed on the second "
            f"try, {end['failed'] + end['stuck'] + end['no room']} taken over by Opus; by hand on purpose {sum(r['ev'] == 'by-hand' for r in did)}; first readers of a wait: {end['handled']} handled, {end['passed on']} passed on, {end['unread']} failed; agents' messages worked on first: {end['worked']}, {end['work failed']} failed" if did else "")
            + (f"; on this machine {len(got) - late} calls answered by the first model, {late} by a backup, {sum(r['waited'] for r in got):.0f} s waited for them, {moves['paid']} turns given to paid Claude" if tt else ""))


def like(js: list, capped: bool = True) -> tuple[float, float, str] | None:
    """(saving, its variance, the figures in words) of TT first against Opus only in one kind of jobs, each side cut at its own 95th percentile (one cap for both would hide saving). A family is one unit, and 10 a side are needed."""
    got = []
    for s in ("tt", "opus"):
        xs, fam = sorted((r["usd"], r["family"]) for r in js if r["side"] == s), collections.Counter()
        if len({f for _x, f in xs}) < 10:
            return None
        mean = statistics.mean(cut := [min(x, xs[int(0.95 * (len(xs) - 1))][0]) if capped else x for x, _f in xs])
        for x, (_x, f) in zip(cut, xs):
            fam[f] += x - mean
        got += len(xs), mean, sum(d * d for d in fam.values()) / len(xs) ** 2
    n, tt, vt, m, opus, vo = got
    return opus and (1 - tt / opus, (vt + (tt / opus) ** 2 * vo) / opus ** 2, f"TT first {n} jobs at {store.usd(tt)}, Opus only {m} at {store.usd(opus)}") or None


def jobs(name: str | None, since: float) -> list[str]:
    """Saving on like jobs, quality on both sides, and waste (user 12-29, #176; the rules: DESIGN.md, What it saves). Cost is never divided by delivered items."""
    names, every, cost, turns, end = [name] if name else store.local(), [r for r in budget.ledger() if r["ts"] >= since and r.get("kind") != "bench"], collections.Counter(), collections.Counter(), {}
    paid = lambda r: (r.get("usd") or 0) if r.get("engine") != "tt" else 0  # noqa: E731
    for r in every:
        for j in r.get("job") or ["-"]:
            end[j] = max(r["ts"], end.get(j, 0))
            cost[j] += paid(r) / len(r.get("job") or "-")
            turns[j] += (r.get("engine") != "tt" and "turn" in r) / len(r.get("job") or "-")
    led = [r for r in every if name in (None, r.get("project"))]
    total, share = sum(map(paid, led)) or 1, lambda rows: sum(map(paid, rows)) / total  # noqa: E731
    all_ = {f"{r['id']}-{r['side']}": r | {"family": r.get("root") or r["id"]} for r in store.rows(store.home() / "jobs.jsonl")}
    live = {j for n in names for a in store.agents(n).values() for m in [*(m for m in a.get("inbox", []) if not m.get("quiet")), a.get("wait") or {}, a.get("turn") and store.read_json(store.pdir(n) / "turns" / f"{a['turn']}.json") or {}]
            for j in m.get("job") or []} | {j for n in names for q in store.read_json(store.pdir(n) / "asks.json", []) or [] if q["status"] == "open" for j in q.get("job") or []}
    mine = [r | {"usd": cost[j], "turns": turns[j], "live": j in live, "secs": end.get(j, r["ts"]) - r["ts"]} for j, r in all_.items() if r["ts"] >= since and r["project"] in names]
    kinds, bill, before = collections.defaultdict(list), collections.Counter(), 0.0        # the bill counts every job of a kind, the comparison those begun in this window
    for r, j in ((r, all_[j]) for r in led for j in r.get("job") or [] if j in all_):
        before += (usd := paid(r) / len(r["job"]) / total) * (j["ts"] < since)
        bill[j["kind"]] += usd * j["route"]
    [kinds[r["kind"]].append(r) for r in mine if r["route"]] + [kinds[k] for k, usd in bill.items() if usd]
    small = [k for k, js in kinds.items() if not like([r for r in js if not r["live"]])]
    if small:
        kinds["stream/other"], bill["stream/other"] = [r for k in small for r in kinds.pop(k)], sum(bill[k] for k in small)
    saved, plain, var, said, none = 0.0, 0.0, 0.0, [], 1.0
    for k, js in sorted(kinds.items(), key=lambda x: -bill[x[0]]):
        w, done = bill[k], [r for r in js if not r["live"]]
        none -= w
        if got := like(done):
            raw = like(done, False)         # its variance: that of the capped means is too small, as the cap is an estimate too
            saved, plain, var = saved + w * got[0], plain + w * raw[0], var + w * w * raw[1]
            said.append(f"{k} {got[0]:.0%} of {w:.0%} of the bill ({got[2]})")
        else:
            said.append(f"{k} too few jobs to tell, {w:.0%} of the bill, counted as 0%")
    wide = 1.96 * var ** 0.5
    out = ["- Saved on like jobs, TT first against Opus only by lot, of the whole bill (target 50%): " + (f"{saved:.0%}, likely {saved - wide:.0%} to {saved + wide:.0%}" + " (wider than 20 points either way: no verdict)" * (wide > 0.2)
           + f"; {plain:.0%} by plain means, without the cap at the 95th percentile" if var else "no number yet") + f". By kind: {'; '.join(said) or '-'}; no hosted route or no job known, 0%: {none:.0%} of the bill."]
    out.append(f"- Jobs: {len(mine)} started, {sum(r['live'] for r in mine)} still open ({before:.0%} of the bill went to jobs begun before this window), {sum(r['turns'] for r in mine) / (len(mine) or 1):.1f} paid turns per job; "
               f"{share([r for r in led if len({j.rpartition('-')[2] for j in r.get('job') or []}) > 1]):.0%} of the dollars went to turns with jobs of both sides.")
    bad, back, ended = collections.Counter(store.side(r.get("job")) for r in led if paid(r) and not r.get("ok") and not r.get("stopped")), collections.Counter(), collections.Counter()
    owns, again, of = {}, {}, {}        # family -> were all its items dropped; family -> when an item was reopened in it
    fams = lambda r: {all_[j]["family"] for j in r.get("job") or [] if j in all_}  # noqa: E731
    for n in names:
        by, its = {}, items(n)
        for r in store.rows(store.pdir(n) / "items.jsonl"):
            if r["op"] == "add":
                of[n, r["id"]] = fams(r)
                [owns.setdefault(f, []).append(bool(its[r["id"]]["dropped"])) for f in fams(r)]
            elif r["op"] == "done":
                by[r["item"]] = store.side(r.get("job"))
                ended[by[r["item"]]] += r["ts"] >= since
            elif r["op"] == "reopen":
                back[by.get(r["item"], "")] += r["ts"] >= since
                [again.setdefault(f, r["ts"]) for f in fams(r) | of.get((n, r["item"]), set())]
    out.append("- Delivered work (TT first may be reopened at most 25 points more often and take at most 25% longer; failed turns are only for information): " + "; ".join(
        f"{what} {back[s]} of {ended[s]} items reopened, median job {statistics.median([r['secs'] for r in mine if r['route'] and r['side'] == s and not r['live']] or [0]) / 3600:.1f} h, {bad[s]} failed turns"
        for s, what in (("tt", "TT first"), ("opus", "Opus only"), ("", "no lot"))) + ".")
    waste, last = collections.Counter(), {}
    for r in sorted((r for r in led if paid(r) and r.get("turn")), key=lambda r: r["ts"]):        # each turn once: the first rule that fits
        state = re.findall(r"STATE:.*", (store.read_json(store.pdir(r["project"]) / "turns" / f"{r['turn']}.json") or {}).get("result") or "")[-1:]
        same, last[r["project"], r["who"]] = state and state == last.get((r["project"], r["who"])), state
        waste["failed turns" if not r.get("ok") and not r.get("stopped") else "dropped items" if any(all(owns.get(f, [False])) for f in fams(r)) else "work after an item was reopened"
              if any(r["ts"] > again.get(f, 1e12) for f in fams(r)) else "turns that changed nothing" if same or r["role"] == "coordinator" and r.get("calls") == 1 else ""] += paid(r)
    waste.pop("", None)
    return out + [f"- Waste (target under 10%): {sum(waste.values()) / total:.0%} of paid spend" + "".join(f"; {k} {store.usd(v)}" for k, v in waste.most_common()) + "."]


def compared(names: list[str]) -> str:
    """Hosted and paid models on the same kind of tasks: those with a check since the lot began (do.lot), each counted for the model that had it first."""
    by = collections.defaultdict(list)
    for r in (r for n in names for r in store.rows(store.pdir(n) / "do.jsonl") if r.get("first")):
        by[r["first"]].append(r | {"won": r["tries"] * (r["end"] == "passed" and r["model"] == r["first"])})
    return "; ".join(f"{m} {len(rs)} tasks, {(won := [r['won'] for r in rs]).count(1)} passed first try, {won.count(2)} second try, {won.count(0)} failed or stuck, median "
                     f"{statistics.median(r['secs'] for r in rs):.0f} s, {store.usd(sum(r['usd'] for r in rs) / len(rs))} paid per task" for m, rs in sorted(by.items()))


def full(name: str | None, days: float = 1) -> str:
    """Numbers for one project (or the whole machine with name=None) over the last `days`."""
    since = (now := store.now()) - days * 86400
    every = [r for r in budget.ledger() if r["ts"] >= since and (name is None or r.get("project") == name)]
    led, noops = [r for r in every if r.get("kind") not in ("warm", "do")], [r for r in every if r.get("kind") == "warm"]
    total = sum(r.get("usd") or 0 for r in every)
    label = f"last {days:g} day(s)" + (f", {name}" if name else f", all projects on {store.host()}")
    out = [f"## Report, {label}", f"- Spend: ${total:.2f} in {len(led)} turns and {len(noops)} no-ops. {budget.line(now)}.",
           *jobs(name, since), f"- Hosted instead of paid: {hosted(name, since)}."]
    if by := compared([name] if name else store.local()):
        out.append(f"- Handed-over tasks with a check, by lot, all since it began: {by}.")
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
        out.append(f"- Kept warm (after 55 idle minutes; in no other figure by agent, kind or model): {len(noops)} no-ops, {store.usd(sum(r['usd'] for r in noops))}, "
                   f"{sum(r['cache_read'] <= r['cache_write'] for r in noops)} missed the cache.")
    out.append("- Context per model call (each call re-reads it; `context` in models.json sets where a session compacts): "
               + "; ".join(f"{k} {v[3] / v[4] / 1000:.0f}k tokens over {v[4]} calls" for k, v in per[:8] if v[4]))
    its = [(n, it) for n in names for it in items(n).values()]
    delivered = [(n, it) for n, it in its if it["done"] and it["done"] >= since]
    opened = [(n, it) for n, it in its if not it["done"] and not it["dropped"]]
    if delivered:
        out.append(f"- Delivered: {len(delivered)} items, median {statistics.median(it['done'] - it['added'] for _n, it in delivered) / 3600:.1f} h to deliver.")
        out += [f"  - {it['text'][:110]} ({it['who']}; {it['evidence'][:140]})" for _n, it in delivered[:25]]
    else:
        out.append("- Delivered: nothing in this window. If work was done, it was not recorded (ttp2 item done) or not finished.")
    stale = [(n, it) for n, it in opened if now - it["added"] > 3 * 86400]
    if opened:
        out.append(f"- Open items: {len(opened)}, of which {len(stale)} older than 3 days" + (": " + "; ".join(f"{it['text'][:60]} ({store.fmt_age(now - it['added'])})" for _n, it in stale[:6]) if stale else "."))
    for n in names:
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
            out.append(f"- Judge calls on waits ({n}): {len(wj)}: {said['met']} said it had happened, {said['broken']} that it broke, {said['wait']} not yet (no model turn), "
                       f"{sum(bool(r.get('failed')) for r in wj)} got no answer, ${sum(r['usd'] for r in wj):.4f}.")
        if asks := [q for q in store.read_json(store.pdir(n) / "asks.json", []) or [] if max(q["ts"], q.get("closed") or 0) >= since]:
            out.append(f"- Asks ({n}): {len(asks)} asked, {sum(q['status'] == 'answered' for q in asks)} answered, {sum(q['status'] == 'open' for q in asks)} open"
                       + "".join(f"; #{q['id']} closed with no answer from the user: {q['answer']}" for q in asks if q["status"] == "superseded") + ".")
    return "\n".join(x for x in out if x)
