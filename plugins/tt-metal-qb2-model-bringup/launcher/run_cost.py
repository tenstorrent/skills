#!/usr/bin/env python3
"""run_cost.py [--checkout DIR] [--config DIR] [--overseer-log FILE] [--json]

Tokens, API-equivalent cost and time of a bring-up run, from its Claude Code transcripts (read only).
Groups: by model; by agent (main session, each subagent by its description, the overseer); and by work item, taken
from the REPORT.md status line as the session edited it (the item current when a call was made gets its cost).
Time per item: wall hours, and active hours (gaps between the main session's records under 5 min).
Prices are API list prices per 1M tokens; on a subscription login this measures usage, not what was billed."""
import argparse, collections, glob, json, os, re, subprocess

PRICE = {"opus": (4.0, 20.0, 0.20), "sonnet": (2.0, 10.0, 0.10), "haiku": (0.10, 0.50, 0.01)}  # in, out, cache read
ACTIVE_GAP = 300  # s

ap = argparse.ArgumentParser()
ap.add_argument("--checkout"); ap.add_argument("--config"); ap.add_argument("--overseer-log"); ap.add_argument("--json", action="store_true")
a = ap.parse_args()
ck = a.checkout or subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip() or os.getcwd()
cfg = a.config or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
key = re.sub(r"[^a-zA-Z0-9]", "-", os.path.realpath(ck))
projs = [d for d in glob.glob(os.path.join(cfg, "projects", "*")) if os.path.basename(d).startswith(key)]

def ts(t):  # ISO -> epoch s
    from datetime import datetime
    return datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()

try: since = ts(json.load(open(os.path.join(ck, "bringup", "run_spec.json")))["started_at"])
except (OSError, ValueError, KeyError): since = 0  # the run's start: earlier records (the setup chat) are not the run

def cost(model, u):
    fam = next((k for k in PRICE if k in (model or "")), None)
    if not fam: return None, 0.0
    pi, po, pr = PRICE[fam]
    cc = u.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens") or 0
    w5m = cc.get("ephemeral_5m_input_tokens")
    if w5m is None: w5m = (u.get("cache_creation_input_tokens") or 0) - w1h
    return fam, ((u.get("input_tokens") or 0) * pi + (u.get("output_tokens") or 0) * po
                 + (u.get("cache_read_input_tokens") or 0) * pr + w5m * pi * 1.25 + w1h * pi * 2.0) / 1e6

ITEM = re.compile(r"current(?: item)?\s*:\s*([^|\n\\]+?)\s*\|\s*started(?: at)?\s*:?\s*\(?(\d{4}-\d\d-\d\dT\d\d:\d\d)", re.I)
def status_items(text, t):
    for m in ITEM.finditer(text or ""):
        it = re.sub(r"[*_`]", "", m.group(1)).strip()[:90]
        if it: yield (ts(m.group(2) + ":00Z"), it)

calls = {}      # message id -> (t, agent, model, usage)
main_times = []  # timestamps of main-session records
items = []      # (t, item) from edits of REPORT.md
for d in projs:
    for f in glob.glob(os.path.join(d, "**", "*.jsonl"), recursive=True):
        sub = "/subagents/" in f
        agent = "main"
        if sub:
            try: agent = "subagent: " + json.load(open(f[:-6] + ".meta.json")).get("description", "?")
            except (OSError, ValueError): agent = "subagent: ?"
        for line in open(f, errors="replace"):
            try: r = json.loads(line)
            except ValueError: continue
            t = r.get("timestamp")
            if not t or ts(t) < since: continue
            if not sub: main_times.append(ts(t))
            m = r.get("message") or {}
            if isinstance(m, dict) and m.get("usage") and m.get("id"):
                calls[m["id"]] = (ts(t), agent, m.get("model"), m["usage"])
            if not sub and isinstance(m.get("content"), list):
                for c in m["content"]:
                    if c.get("type") == "tool_use":
                        inp = c.get("input") or {}
                        if c.get("name") in ("Edit", "Write", "MultiEdit"):
                            if not str(inp.get("file_path", "")).endswith("REPORT.md"): continue
                        elif "REPORT" not in json.dumps(inp): continue
                        for v in inp.values():
                            if isinstance(v, str): items.extend(status_items(v, ts(t)))

items = sorted(set(items)); main_times.sort()
def item_at(t):
    cur = "(before the first status line)"
    for ti, it in items:
        if ti > t: break
        cur = it
    return cur

by_model = collections.defaultdict(float); by_agent = collections.defaultdict(float)
by_item = collections.defaultdict(float); tok = collections.Counter()
for t, agent, model, u in calls.values():
    fam, c = cost(model, u)
    if not fam: continue
    by_model[fam] += c; by_agent[agent] += c; by_item[item_at(t)] += c
    tok["output"] += u.get("output_tokens") or 0; tok["cache read"] += u.get("cache_read_input_tokens") or 0
    tok["input + cache write"] += (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)

wall = collections.defaultdict(float); active = collections.defaultdict(float)
for x, y in zip(main_times, main_times[1:]):
    it = item_at(x); wall[it] += y - x
    if y - x < ACTIVE_GAP: active[it] += y - x

ov = 0.0
if a.overseer_log and os.path.exists(a.overseer_log):
    for line in open(a.overseer_log, errors="replace"):
        m = re.search(r"\(\d+ s, \$([0-9.]+)\)", line)
        if m: ov += float(m.group(1))
if ov: by_agent["overseer"] += ov; by_model["opus (overseer)"] += ov
total = sum(by_model.values())

if a.json:
    print(json.dumps({"total_usd": round(total, 2), "tokens": tok, "by_model": by_model, "by_agent": by_agent,
                      "by_item": {k: {"usd": round(v, 2), "wall_h": round(wall[k] / 3600, 2), "active_h": round(active[k] / 3600, 2)}
                                  for k, v in by_item.items()}}, indent=1, default=float))
    raise SystemExit
span = (main_times[-1] - main_times[0]) / 3600 if main_times else 0
print(f"API-equivalent cost: ${total:.0f} over {span:.1f} h ({len(calls)} model calls; tokens: "
      + ", ".join(f"{k} {v / 1e6:.1f}M" for k, v in tok.items()) + ")\n")
print("| Model | $ |\n|---|---|"); [print(f"| {k} | {v:.0f} |") for k, v in sorted(by_model.items(), key=lambda x: -x[1])]
print("\n| Agent | $ |\n|---|---|"); [print(f"| {k} | {v:.1f} |") for k, v in sorted(by_agent.items(), key=lambda x: -x[1])]
print("\n| Work item (status line, in order) | $ | wall h | active h |\n|---|---|---|---|")
order = ["(before the first status line)"] + [it for _, it in items]
for it in dict.fromkeys(order):
    if it in by_item or it in wall:
        print(f"| {it} | {by_item[it]:.1f} | {wall[it] / 3600:.1f} | {active[it] / 3600:.1f} |")
