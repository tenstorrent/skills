# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The project's web app: a JSON API plus a static single-page UI, served by the daemon.
Bound to localhost by default and guarded by a per-project token; reach it from another machine
through an SSH local forward (see the `tt-project` skill's tunnels notes)."""
from __future__ import annotations

import functools
import json
import secrets
import socket
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, urlparse

from . import alerts, awake, chatgone, configwho
from . import budget as bud
from . import globalcap as gcap
from . import coordinator as coord
from . import credits, eta, fleethold, heal, identity, lockprobe, mcpgap, obligations, outagetask, projpause, pushq, redact, release, responsibilities, route, selfwatch, sweep, timefmt, urgent, waits
from . import schedule as sched
from . import pauseends, selfreview, spendproj, startgate, sweepskip, timefmt, topup, trend, upstream
from .daemon import (AUTH_PROBE_S, HEARTBEAT_STALE_S, KV_LOCAL_ONLY, KV_WORKTREES_DIRTY, LOGGED_OUT_NOTE, NET_HELD_NOTE,
                     SLACK_ERROR_KEY, WAIT_KEYS, heartbeat, idle_wake)
from .alerts import cleared  # noqa: F401  (readers import it from here)
from .db import (DB, NOT_ABANDONED_SQL, SEVERITY_RANK, pick_fields, chat_floor, continues_id, deferral, dependency_ids, dump_result, host_line,
                 load_result, task_outcome)
from .project import Project, durable_write, secrets_state
from .providers import get_provider
from .providers.base import FUNDS_RE
from .watchdog import settings as watchdog_settings
from .runner import stop_runs
from .service import down_note, installed

STATIC = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript", ".css": "text/css",
         ".svg": "image/svg+xml", ".json": "application/json"}


def token_path(p: Project) -> Path:
    """The web app's token: whoever reads it acts as the user there, so workers are denied it."""
    return p.state / "web.token"


def token(p: Project) -> str:
    f = token_path(p)
    try:
        have = f.read_text().strip()
    except OSError:
        have = ""
    if not have:   # missing, or emptied by a cut write: an empty token must never let anyone in
        have = secrets.token_hex(16)
        durable_write(f, have, mode=0o600)
    return have


def free_port(start: int = 18700) -> int:
    for port in range(start, start + 500):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("no free port")


DAY, WEEK = 86400, 7 * 86400
RELAY_LATE_S = 600   # an open question no chat has read for this long: the relay is not delivering


def fix_for(provider: str, note: str) -> str:
    if note == "logged out":
        try:
            hint = get_provider(provider).login_hint
        except KeyError:
            hint = "log in to the agent CLI there"
        return f"log in once on the project's machine: {hint}"
    if FUNDS_RE.search(note):
        return "the account needs more credits or a higher spend limit"
    return "resumes by itself when the limit resets"


def at(ts: float | None, now: float | None = None, where=None) -> str:
    """'23:32 UTC' (or 'Fri 23:32 UTC') in the project's home zone (`where`: a Project, its settings,
    a zone name or ZoneInfo); never the zone of the machine the daemon runs on."""
    if not ts:
        return "—"
    return timefmt.short(float(ts), where, now if now else None)


def since(ts: float, now: float | None = None) -> str:
    s = max((now or time.time()) - ts, 0)
    return f"{int(s // 60)} min" if s < 7200 else f"{s / 3600:.0f} h" if s < 2 * DAY else f"{s / DAY:.0f} days"


def gate_detail(g: dict, now: float | None = None, where=None, gates: dict | None = None) -> str:
    """One gate's detail line. On the dollar caps, an unset (0) cap shows its spend as a plain figure,
    never 'of $0', and with neither cap set the line opens 'no dollar cap' ('(plan windows apply)' when
    a gate in `gates` is on plan windows)."""
    n = g.get("numbers") or {}
    if g.get("regime") == "windows":
        wins = n.get("plan") or [n]
        parts = []
        for w in wins:
            s = f"{w.get('window')} {w.get('utilization')}%"
            if w.get("resets_at"):
                s += f", resets {at(w['resets_at'], now, where)}"
            parts.append(s)
        # Plan-billed dollars are bounded by the windows, so the dollar caps do not apply to them.
        return (f"account use: {'; '.join(parts)}. The project stops at {n.get('limit')}% "
                f"(plan-billed, so the dollar caps do not apply)")
    if g.get("regime") == "plan":
        return "on a plan with no meter (declared in providers.<name>.billing), so the dollar caps do not apply"
    est = f" (~${n['estimated_24h']:.2f} estimated)" if n.get("estimated_24h") else ""
    day_cap, week_cap = float(n.get("daily_cap") or 0), float(n.get("weekly_cap") or 0)

    def one(spent: float, cap: float, span: str) -> str:
        return f"${spent:.2f} of ${cap:.0f} {span}" if cap > 0 else f"${spent:.2f} {span}"
    day = (one(n["spent_today"], day_cap, "today") if "spent_today" in n
           else one(n.get("spent_24h", 0), day_cap, "per 24h"))
    out = f"{day}{est}, {one(n.get('spent_7d', 0), week_cap, 'per 7d')}"
    if day_cap <= 0 and week_cap <= 0:
        plan = any(x.get("regime") == "windows" for x in (gates or {}).values())
        out = f"no dollar cap{' (plan windows apply)' if plan else ''}: {out}"
    if "global_today" in n:
        out += (f"; {'project cap' if gcap.project_cap(n) else 'global'} {gcap.money(n['global_today'])} of "
                f"${float(n.get('global_cap') or 0):.0f} today: {n.get('global_includes') or 'this account'}"
                + (f" ({gcap.vs_account(n)})" if gcap.project_cap(n) else ""))
    return out


def offline_help(name: str) -> str:
    """What the web page says once it cannot reach the daemon. Only the viewer's computer can reopen
    a tunnel, so the command is given as information; the daemon's own service restarts it."""
    return (f"If {name} runs on another machine, the SSH tunnel from this computer is down: "
            f"`ttp web {name} --tunnel` reopens it, and `ttp web {name} --tunnel --keep` keeps it up across "
            f"reboots and network drops. If it runs on this computer, its daemon is down and its service "
            f"restarts it within a few minutes, unless `ttp stop` stopped it.")


FIVE_HOUR, SEVEN_DAY = ("five_hour", "5h"), ("seven_day", "7d")


def window_peaks(db: DB, provider: str, names: tuple[str, ...], now: float, span_s: float,
                 account: str | None = None) -> list[float]:
    """The peak reading of each completed period of a plan window with readings in the last span_s,
    only `account`'s when given. A period is told apart by its reset: readings of one period jitter
    by seconds, periods are a window's length apart."""
    rows = db.q(f"SELECT utilization, resets_at FROM snapshots WHERE provider=? AND window IN "
                f"({','.join('?' * len(names))}) AND resets_at IS NOT NULL AND resets_at<=? AND ts>=? "
                f"AND (? IS NULL OR COALESCE(account,'')=?) ORDER BY resets_at",
                (provider, *names, now, now - span_s, account, account))
    gap = bud.WINDOW_HOURS.get(names[0], 168.0) * 3600 / 2
    peaks: list[float] = []
    last = None
    for r in rows:
        reset, util = float(r["resets_at"]), float(r["utilization"] or 0)
        if last is None or reset - last > gap:
            peaks.append(util)
        else:
            peaks[-1] = max(peaks[-1], util)
        last = reset
    return peaks


def holding(db: DB, now: float, core: str = "claude", gates: dict | None = None) -> list[str]:
    """Each provider that holds ready work now, core or not, as 'codex 7d 93% holding 1 task': a
    window at or near its line (its fullest window), a red gate, a limit pause or a logout. Ready
    tasks without a provider run on the core one."""
    gates = db.kv("gates", {}) if gates is None else gates
    count: dict[str, int] = {}
    for t in db.ready_tasks():
        prov = t["provider"] or core
        count[prov] = count.get(prov, 0) + 1
    out = []
    for prov in sorted(count, key=lambda x: (x != core, x)):
        g = gates.get(prov) or {}
        n = g.get("numbers") or {}
        if alerts.breaker(db, prov):
            why = "logged out"
        elif float((db.kv(f"limited:{prov}") or {}).get("until") or 0) > now:
            why = "limit"
        elif g.get("level") == "red" or g.get("allow_new_work") is False or n.get("starts") is False:
            plan = [w for w in n.get("plan") or [] if w.get("utilization") is not None]
            w = max(plan, key=lambda w: w["utilization"]) if g.get("regime") == "windows" and plan else None
            label = next((lb for lb, names in (("5h", FIVE_HOUR), ("7d", SEVEN_DAY)) if w and w["window"] in names),
                         w["window"] if w else "")
            why = f"{label} {w['utilization']:.0f}%" if w else "red"
            if (g.get("lane") or {}).get("max_parallel"):   # the coordinator turn guard: routine work only
                why += " (runaway guard: routine work held; urgent and user-ordered tasks still start)"
        else:
            continue
        k = count[prov]
        out.append(f"{prov} {why} holding {k} task{'s' if k != 1 else ''}")
    return out


def budget_line(db: DB, now: float | None = None, core: str = "claude", gate: dict | None = None,
                spent_24h: float | None = None, gates: dict | None = None, where=None) -> str:
    """The budget in one line, for the web app's header and `ttp status`:
    '5h 4% - resets in 3.9 h, 7d 21% - resets in 6.0 d, 24h $0.17 virtual, 5h avg 31%, 7d avg 72%'.
    The windows and averages are the current account's, from its plan readings (none once the
    provider moved to another account until that one reports, and none while the gate is on the dollar
    caps: a plan that lapsed into billing by use); an average is the mean of
    each completed period's peak, 5-hour windows over 7 days and weekly ones over 3 weeks. The
    dollars are this project's last 24 h: 'virtual' (list-price equivalent) on a plan, 'actual' when
    billed by use, which counts only spend whose account was billed by use when it was spent
    (billing.py), not an earlier plan account's. Free window resets and paid credits follow
    ('2 free resets', 'paid credits'; another provider's with its fullest window: 'codex 7d 93%, 2 free
    resets'), and every other provider on plan windows its share of them ('codex plan 5h 4%, 7d 21%').
    Every provider holding ready work, core or not, is named at the end (holding):
    '..., codex 7d 93% holding 1 task'. An item without data is left out. Pacing, targets, caps
    and routing (the last 24 h of it, health()['spend']['route_line']) are in the Budget tab."""
    now = now or time.time()
    held = holding(db, now, core, gates)
    provs = [r["provider"] for r in db.q("SELECT DISTINCT provider FROM snapshots WHERE ts>=? ORDER BY provider",
                                         (now - 3 * WEEK,))]
    prov = core if core in provs else provs[0] if provs else ""
    wins = {w.window: w for w in bud.plan_windows(db, now) if w.provider == prov}
    if (gate or {}).get("regime") and gate["regime"] != "windows":
        wins = {}   # the gate is on dollar caps (the plan lapsed): its old readings are history
    parts = []
    for label, names, unit, secs in (("5h", FIVE_HOUR, "h", 3600), ("7d", SEVEN_DAY, "d", DAY)):
        w = next((wins[n] for n in names if n in wins), None)
        if w:
            parts.append(f"{label} {w.utilization:.0f}%" +
                         (f" - resets in {max(w.resets_at - now, 0) / secs:.1f} {unit}" if w.resets_at else ""))
    plan = gate["regime"] in ("windows", "plan") if (gate or {}).get("regime") else bool(wins)
    n = (gate or {}).get("numbers") or {}
    if not plan and ("spent_today" in n or "global_today" in n):
        return ", ".join([usage_line(n, now, where), *other_plans(db, prov, now, []), *held])
    actual = db.spent_since(now - DAY, billed=True)
    if plan:
        total = db.spent_since(now - DAY) if spent_24h is None else spent_24h
        parts.append(f"24h ${max(total - actual, 0):.2f} virtual" + (f", ${actual:.2f} actual" if actual > 0 else ""))
    else:
        parts.append(f"24h ${actual:.2f} actual")
    account = next(iter(wins.values())).account if wins else None
    for label, names, span in (("5h avg", FIVE_HOUR, WEEK), ("7d avg", SEVEN_DAY, 3 * WEEK)):
        peaks = window_peaks(db, prov, names, now, span, account) if account is not None else []
        if peaks:
            parts.append(f"{label} {sum(peaks) / len(peaks):.0f}%")
    credit = credit_parts(db, prov, now)
    return ", ".join(parts + credit + other_plans(db, prov, now, credit) + held)


def other_plans(db: DB, shown: str, now: float, credit: list[str]) -> list[str]:
    """Every other provider on plan windows, with its windows' share used: 'codex plan 5h 4%, 7d 21%'
    (a prepaid plan's windows are the usage that counts, not its virtual dollars). A
    provider credit_parts already named is left out."""
    out, by = [], {}
    for w in bud.plan_windows(db, now):
        if w.provider != shown:
            by.setdefault(w.provider, []).append(w)
    for prov in sorted(by):
        if any(c.startswith(f"{prov} ") for c in credit):
            continue
        ws = sorted(by[prov], key=lambda w: (w.window not in FIVE_HOUR, w.window not in SEVEN_DAY, w.window))
        out.append(f"{prov} plan " + ", ".join(f"{_label(w.window)} {w.utilization:.0f}%" for w in ws))
    return out


def credit_parts(db: DB, shown: str, now: float) -> list[str]:
    """Credits and free window resets for the budget line: '2 free resets' for the provider the
    line shows, 'codex 7d 93%, 2 free resets' (its fullest window) for any other that reports some."""
    out = []
    windows = bud.plan_windows(db, now)
    for r in db.q("SELECT key FROM kv WHERE key LIKE ? ORDER BY key", (credits.KV + "%",)):
        prov = r["key"][len(credits.KV):]
        text = credits.summary(credits.latest(db, prov, now))
        if not text:
            continue
        if prov != shown:
            w = max((w for w in windows if w.provider == prov), key=lambda w: w.utilization, default=None)
            text = f"{prov} {_label(w.window)} {w.utilization:.0f}%, {text}" if w else f"{prov} {text}"
        out.append(text)
    return out


def _label(window: str) -> str:
    return "5h" if window in FIVE_HOUR else "7d" if window in SEVEN_DAY else window


def usage_line(n: dict, now: float, where=None) -> str:
    """The one budget line of a usage-billed account, from its gate's numbers:
    'today $1.20 this project, $85 of $200 global; not counted: $96 subscription plan, $3 stale - resets
    in 6.5 h (1 machine stale)'.
    'Today' is the budget day (budget.day_start in budget.timezone), else the last 24 h; the global
    part is left out when budget.global_daily_usd is 0. The global part ends with when that cap is
    reached at the current rate, against its reset, in the zone of `where` (spendproj.line):
    '...; at $86/h: not reached before the reset at 08:00 PST'."""
    mine = n["spent_today"] if "spent_today" in n else n.get("spent_24h", 0)
    line = f"{'today' if 'spent_today' in n else '24h'} {gcap.money(mine)} this project"
    if "global_today" in n:
        line += (f", {gcap.money(n['global_today'])} of ${float(n.get('global_cap') or 0):.0f} "
                 + (f"project cap ({gcap.vs_account(n)})" if gcap.project_cap(n) else "global"))
        line += gcap.uncounted(n)
    end = n.get("day_end") or n.get("global_resets_at")
    if end:
        line += f" - resets in {max(end - now, 0) / 3600:.1f} h"
    stale = len(n.get("global_stale") or []) if "global_today" in n else 0
    if stale:
        line += f" ({stale} machine{'s' if stale != 1 else ''} stale)"
    if "global_today" in n:
        ahead = spendproj.line(float(n["global_today"]), float(n.get("global_cap") or 0), n.get("global_per_h"),
                               n.get("global_resets_at"), now, where)
        line += f"; {ahead}" if ahead else ""
    return line


def last_note(run_dir: str | None) -> str:
    """The run's latest `ttp note`: what a worker says it is doing, without opening its log."""
    f = Path(run_dir) / "progress.md" if run_dir else None
    if not f or not f.is_file():
        return ""
    with open(f, "rb") as fh:
        fh.seek(max(f.stat().st_size - 2048, 0))
        lines = [ln for ln in fh.read().decode(errors="replace").splitlines() if ln.strip()]
    return lines[-1].strip()[:200] if lines else ""


def health(p: Project, db: DB, alive: bool = True, now: float | None = None, fixes: bool = True) -> dict:
    """Spend, coordinator health, waiting work and why nothing runs: what `ttp status` and the web
    app's header show, so both answer "is it working, what is it costing, what is it waiting for".
    `fixes` False leaves the slow scan for unacked upstream fixes out of `upstream`."""
    now = now or time.time()
    cfg = p.config()
    tz = timefmt.zone(p)
    core, notify = cfg.get("core_provider", "claude"), cfg["notify"]
    gates = db.kv("gates", {})
    last_turn = float(db.kv("last_coordinator_turn", 0))
    backoff = float(db.kv("coordinator_backoff_until", 0))
    from .coordroute import OWN_SQL   # the coordinator's own turn, not a routine lane or shadow turn
    last_run = db.one("SELECT status, ended FROM runs WHERE role='coordinator' AND status!='running' AND "
                      + OWN_SQL + " ORDER BY id DESC LIMIT 1")
    paused_providers = []
    for r in db.q("SELECT key, value FROM kv WHERE key LIKE 'limited:%'"):
        v = json.loads(r["value"] or "{}")
        if float(v.get("until") or 0) > now:
            note = str(v.get("note") or "limit reached")
            paused_providers.append({"provider": r["key"].split(":", 1)[1], "note": note, "until": v["until"],
                                     "fix": fix_for(r["key"].split(":", 1)[1], note)})
    paused_resources = [{"resource": k, **v, "end": pauseends.describe(v, tz, pauseends.passed_at(db, k, v), now)}
                        for k, v in sorted(db.paused_resources().items())]
    # A deferred task waits to start (start_after / start_when, or a daemon's not_before such as a deflake
    # batch): a plan, not a problem or a retry (starts_text says '' for a retry, which stays in `waiting`).
    start_gates, warn_s = db.kv(startgate.KEY, {}) or {}, startgate.warn_after(cfg)
    deferred = [{"id": t["id"], "title": t["title"], "starts": coord.starts_text(t, now, plain=True, where=tz, db=db),
                 "gate": startgate.view(db, t, now, warn_s, start_gates)}   # its last result, age, stale warning
                for t in db.q("SELECT * FROM tasks WHERE status='queued' AND (labels LIKE '%\"start_%' "
                              "OR not_before>?) ORDER BY COALESCE(not_before, 0), id", (now,))]
    deferred = [t for t in deferred if t["starts"]]
    later = {t["id"] for t in deferred}
    waiting = [t for t in db.q("SELECT id, title, not_before, blocked_reason, result FROM tasks WHERE status='queued' "
                               "AND not_before>? ORDER BY not_before", (now,)) if t["id"] not in later]
    probed: dict = {}   # a wait on locks names their holders now, not the ones its stored note saw
    for t in waiting:
        t["blocked_reason"] = lockprobe.live_note(p, cfg, load_result(t.pop("result")), t["blocked_reason"], probed)
    queued = [t for t in db.q("SELECT * FROM tasks WHERE status='queued' AND (not_before IS NULL OR "
                              "not_before<=?)", (now,)) if t["id"] not in later]
    # A task on a paused resource is held, not ready: it is listed under its resource instead.
    from .coordinator import task_resources
    due = db.ready_tasks()
    # A queued task held by a dependency names it and its state: the hold dispatch keeps it for.
    due_ids = {t["id"] for t in due}
    unmet = db.unmet_dependencies([t for t in queued if t["id"] not in due_ids])
    dep_held = []
    for t in queued:
        on = [d for d in unmet.get(t["id"]) or [] if d is not None]
        if on:
            deps = [db.task(d) for d in on]
            dep_held.append({"id": t["id"], "title": t["title"], "on": [
                {"id": d, "status": (x or {}).get("status") or "missing", "title": (x or {}).get("title") or ""}
                for d, x in zip(on, deps)]})
    # A task on a logged-out provider is held too, until its breaker closes.
    breakers = breaker_lines(db, now, tz)
    out = {b["provider"] for b in breakers}
    logged_out = [t for t in due if (t["blocked_reason"] or "").startswith(LOGGED_OUT_NOTE)
                  and (t["provider"] or core) in out]
    # A task whose provider's API host does not resolve is held until it does (the daemon clears the note).
    net_held = [t for t in due if (t["blocked_reason"] or "").startswith(NET_HELD_NOTE)]
    held_ids = {t["id"] for t in logged_out + net_held}
    ready = sum(1 for t in due if not task_resources(t) & {r["resource"] for r in paused_resources}
                and t["id"] not in held_ids)
    # Only a blocked task that truly waits on the user counts as waiting on you (waits.split);
    # the rest wait on the coordinator, a resource or a time and get a neutral 'held' line.
    wy = waits.on_user(db, now, tz, ages=False)
    held_tasks = wy["held"]
    blocked = len(wy["tasks"]) + len(wy["gated"])
    running = db.one("SELECT COUNT(*) n FROM runs WHERE status='running'")["n"]
    asks = db.q("SELECT id, ts, text FROM messages WHERE kind='ask' AND handled=0 ORDER BY id DESC LIMIT 5")
    top = db.one("SELECT source, ROUND(SUM(usd),2) usd FROM ledger WHERE ts>=? GROUP BY source ORDER BY SUM(usd) DESC "
                 "LIMIT 1", (now - WEEK,))
    # Asks and alerts no reader got: relay chats still reading (a gone one, chatgone, no longer counts),
    # the web app's visible tab, Slack. A chat that read past one below its severity floor skipped it.
    relay = chatgone.chats(p, db, cfg, now)
    # (read up to, floor, from): a say chat reads only what came after it was made (chatgone.read_from).
    readers = [(c["read_id"], c["floor"], c["from"]) for c in relay if not c["gone"]]
    web_read = db.one("SELECT last_read FROM chats WHERE id='web'")
    if web_read:
        readers.append((int(web_read["last_read"] or 0), 0, 0))
    if notify.get("slack"):
        slack_floor = SEVERITY_RANK.get(notify.get("slack_min_severity", "high"), 2)
        readers.append((int(db.kv("slack_last_out", 0)), slack_floor, 0))
    undelivered = None
    if relay or notify.get("slack"):   # a project with no relay has no gap to report
        # A reply to a `ttp say` caller's own chat (cli.SAY_CHAT_PREFIX) reaches that chat or the web view.
        said = {c["id"]: c["read_id"] for c in relay if c["id"].startswith(chatgone.SAY_CHAT_PREFIX)}
        web_seen = int(web_read["last_read"] or 0) if web_read else 0
        late = [a for a in db.q("SELECT id, ts, kind, severity, ref, chat FROM messages WHERE direction='out' AND "
                                "(chat IS NULL OR chat LIKE ?) AND channel!='quiet' AND (kind='ask' AND handled=0 OR kind!='ask' AND severity IN "
                                "('normal','high','critical')) AND ts>?", (chatgone.SAY_CHAT_PREFIX + "%", now - 14 * DAY))
                if (max(said.get(a["chat"], 0), web_seen) < a["id"] if a["chat"] else
                    not any(start < a["id"] <= seen and SEVERITY_RANK.get(a["severity"], 1) >= floor
                            for seen, floor, start in readers))
                and not cleared(db, a, now)]
        since = min((a["ts"] for a in late), default=now)
        if late and since < now - RELAY_LATE_S:
            lowest = min((floor for _, floor, _ in readers), default=0)
            asks = [a for a in late if a["kind"] == "ask"]
            silent = [c for c in relay if c["read_id"] < min(a["id"] for a in late)]
            line = (f"{len(asks)} question(s) and {len(late) - len(asks)} alert(s) reached no chat or web view since "
                    f"{at(since, now, tz)}" + "".join(
                        f"; chat {c['label']} last read {at(c['read_at'], now, tz)}, "
                        f"{'listener running' if c['listener'] else 'no listener running'}" for c in silent))
            undelivered = {"asks": len(asks), "alerts": len(late) - len(asks), "since": since, "line": line,
                           "below_floor": sum(SEVERITY_RANK.get(a["severity"], 1) < lowest for a in asks)}
    wake = idle_wake(p, cfg, gates, now, db=db) if last_turn else {"at": None, "held": None}
    next_wake = max(wake["at"], backoff, now) if wake["at"] else None

    # What keeps ready tasks from starting; shown even while other runs work.
    stops = []
    if not alive:
        stops.append(f"the daemon is not running: {down_note(p)}")
    if pause := projpause.current(db, now):
        stops.append(f"the project is {projpause.describe(pause, tz, now)} (`ttp resume {p.name}` or the web app)")
    for pp in paused_providers:
        stops.append(f"{pp['provider']} is paused until {at(pp['until'], now, tz)}: {pp['note']}")
    for prov, pg in sorted(gates.items(), key=lambda kv: kv[0] != core):
        if pg.get("level") == "red":
            stops.append(("budget is red: " if prov == core else f"budget for {prov} is red: ")
                         + "; ".join(pg.get("reasons") or []))
    g = gates.get(core) or {}
    if g.get("regime") == "windows" and g.get("level") == "orange" and (g.get("numbers") or {}).get("starts") is False:
        stops.append("no new starts near the plan line: " + "; ".join(g.get("reasons") or []))
    settle = float(db.kv("settle_until", 0) or 0)
    sleep_line = awake.line(db.kv(awake.KV), (db.kv("daemon", {}) or {}).get("pid")) if alive else ""
    if awake.pause_line(sleep_line):
        stops.append(sleep_line)   # says why, where the wake line below would only say that it slept
    elif settle > now and alive:
        stops.append(f"the host just woke from sleep; new work starts at {at(settle, now, tz)} if it stays awake")
    disk = db.kv("disk_low")
    if disk:
        stops.append(f"disk is low ({disk['free_gb']} GB free), so only questions and plans start")
    you = (f"waiting on you: {wy['count']} ({len(wy['asks'])} ask(s), {blocked} task(s))" if wy["count"] else "")
    why = list(stops)
    if backoff > now:
        why.append(f"the coordinator is backing off after failed turns, next try {at(backoff, now, tz)}")
    if ready:
        why.append(f"{ready} task(s) ready to start")
    for pr in paused_resources:
        # The action before the reason: a line cut short loses reason text, never how to lift it.
        why.append(f"{pr['resource']} is paused"
                   + (f": held machine-wide by {pr.get('project')} (hold {pr['fleet']}); its tasks wait; {fleethold.LIFT}"
                      if pr.get("fleet") and pr.get("by") == "user" else
                      f": held machine-wide by {pr.get('project')} (hold {pr['fleet']}); its tasks wait "
                      f"(`ttp resume {p.name} --machine {pr.get('machine')}`)"
                      if pr.get("fleet") else
                      f": its tasks wait (`ttp resume {p.name} --resource {pr['resource']}`)")
                   + (f"; why: {pr['reason']}" if pr.get("reason") else ""))
    if logged_out:
        provs = sorted({t["provider"] or core for t in logged_out})
        why.append(f"{len(logged_out)} task(s) held: logged out ({', '.join(provs)}); they start once a login "
                   f"check passes: {'; '.join(sorted({fix_for(x, 'logged out') for x in provs}))}")
    if net_held:
        provs = sorted({t["provider"] or core for t in net_held})
        why.append(f"{len(net_held)} task(s) held: network ({', '.join(provs)}); they start once the API host "
                   f"resolves")
    if waiting:
        why.append(f"{len(waiting)} task(s) waiting, " + ("next try" if waiting[0]["blocked_reason"] else "deferred until")
                   + f" {at(waiting[0]['not_before'], now, tz)}")
    if deferred:
        why.append(f"{len(deferred)} task(s) deferred, first {deferred[0]['starts']}")
    retry = db.kv(coord.RETRY_WAKE_KEY) or {}
    if retry.get("at"):
        review = bool(retry.get("review"))
        what = "review tasks" if review else "new tasks"
        if retry["at"] - now >= 365 * 86400 or coord.task_cap(cfg, review) == 0:
            why.append(f"the cap on {what} is 0: none are added until it is raised")
        else:
            why.append(f"the 24 h cap on {what} is full; the coordinator adds held work at {at(retry['at'], now, tz)}")
    if len(queued) > len(due):
        why.append(f"{len(queued) - len(due)} queued task(s) wait on other tasks")
    if held_tasks:
        why.append(waits.held_line(held_tasks))
    if you:
        why.append(you)
    if not why and next_wake:
        why.append(f"nothing queued; the coordinator checks in at {at(next_wake, now, tz)}")
    elif not why and wake["held"]:
        why.append(f"nothing queued; the coordinator's idle check is {wake['held']}")
    held = ""
    if running and ready and stops:
        held = f"{ready} ready task(s) not starting: " + "; ".join(stops + ([you] if you else []))
    working = db.q("SELECT r.id run, r.task, r.role, r.provider, r.model, r.effort, r.started, r.cost_usd, r.dir, "
                   "r.note run_note, t.title FROM runs r "
                   "LEFT JOIN tasks t ON t.id=r.task WHERE r.status='running' ORDER BY r.id")
    from . import batchrun, modelrank, runwatch   # the daemon's live record of each run; the progress.md tail is the fallback
    live = runwatch.load(p)["runs"] if working else {}
    for w in working:
        rw = live.get(str(w["run"])) or {}
        w["model"] = modelrank.label(w["model"], w["run_note"], w["dir"])   # a stand-in shows as one
        w["note"] = rw.get("note") or last_note(w.pop("dir"))
        w.pop("dir", None)
        w["doing"], w["checks"], w["files_n"] = runwatch.doing(rw), rw.get("checks") or "", rw.get("files_n") or 0
        w["cpu"] = rw.get("cpu") or ""   # the run's CPU ceiling, or why it has none (workercpu)
        w["floor"] = run_floor(w["run_note"])
        w["wake"] = run_wake(w.pop("run_note"))
        w["batch"] = batchrun.view(db, w["task"])   # a batch run: one run, its member tasks (batchrun.py)
    spend = {"spent_24h": round(db.spent_since(now - DAY), 2), "spent_7d": round(db.spent_since(now - WEEK), 2),
             "top_7d": top if top and top["usd"] else None, "in_flight": round(bud.in_flight(db), 2)}
    from . import audit   # runs by provider and how their cost was known: measured apart from guessed $
    spend["bases_7d"] = audit.cost_bases(db, since=now - WEEK)
    spend["bases_line"] = audit.bases_text(spend["bases_7d"]) if spend["bases_7d"] else ""
    spend["headline"] = budget_line(db, now, core, g, spend["spent_24h"], gates, where=tz)
    spend["route_line"] = route.phrase(db, now)   # routing stats: the Budget tab and ttp status --verbose
    from . import glmquota   # the chat endpoint's token quota: used, size, reset and whether pacing acts
    spend["quota_line"] = glmquota.line(cfg, now, lambda ts: at(ts, now, tz))
    # A provider whose budget gate allows fewer worker slots than budget.max_parallel_workers: ttp status
    spend["slot_lines"] = bud.slot_lines(gates, int(cfg["budget"].get("max_parallel_workers", 6) or 0), {
        r["provider"]: r["n"] for r in db.q("SELECT provider, COUNT(*) n FROM runs WHERE status='running' "
                                             "AND role!='coordinator' GROUP BY provider")})
    spend["slot_lines"] += bud.waste_hold_lines(gates, now, lambda ts: at(ts, now, tz))   # tasks held by the waste guard
    spend["detail"] = gate_detail(g, now, tz, gates) if g else ""
    # The project caps once, with the 7 days' plan-paid spend beside the billed figure (budget.caps_line).
    spend["caps_line"] = bud.caps_line(db, gates or {}, p.config()["budget"], now, where=tz)
    return {
        "zone": timefmt.zone_name(p.raw_config()),   # the home zone every time here is shown in
        "spend": spend,
        "coordinator": {"last_turn": last_turn or None, "last_status": last_run["status"] if last_run else None,
                        "failures": int(db.kv("coordinator_failures", 0)),
                        "backoff_until": backoff if backoff > now else None,
                        "summary": (db.kv("last_coordinator_summary", {}) or {}).get("summary", ""),
                        "idle_wake": next_wake, "idle_held": wake["held"],
                        "route": coord.coordinator_route(cfg), "route_line": coord.route_line(cfg)},
        "providers_paused": paused_providers, "resources_paused": paused_resources, "waiting": waiting,
        "deferred": deferred, "dep_held": dep_held,
        "logged_out": [{**{k: t[k] for k in ("id", "title", "provider")}, "fix": fix_for(t["provider"] or core, "logged out")}
                       for t in logged_out],
        "net_held": [{k: t[k] for k in ("id", "title", "provider")} for t in net_held],
        "breakers": breakers,
        "asks": asks, "running": running, "working": working,
        "waiting_on_user": wy["count"], "held_blocked": len(held_tasks),   # blocked tasks, as waits.split counts them
        "undelivered": undelivered,
        "why_idle": "; ".join(why) if not running else "", "held": held,
        "host": host_line(db.boots(now - DAY), tz),
        "idle_sleep": "" if awake.pause_line(sleep_line) and (held or not running) else sleep_line,   # said once
        "release": release.line(p, db, cfg),
        "mcp_gap": mcpgap.line(p.state, cfg),   # the cached probe only (the daemon refreshes it)
        "runtime": runtime_receipt(p, db, alive, now, tz),
        "schedules_broken": sched.broken_line(db),
        "schedules_waiting": sched.waiting_line(db),
        "self_review": selfreview.line(db, now, cfg.get("created")),
        "health": heal.line(db, now),
        "coverage": responsibilities.line(db),
        "drivers_stalled": drivers_stalled(p, cfg, now, tz),
        "obligations": obligations.lines(db, now=now, where=cfg, open_only=True),
        "outages": outagetask.lines(db, now, where=cfg),
        "local_only": local_only_line(db),
        "uncommitted": uncommitted_line(db),
        "upstream": "; ".join(x for x in (upstream.status_line(db, cfg),
                                          fixes and upstream.fixes_line(p.name, cfg, now),
                                          upstream.forward_line(now)) if x),
    }


def drivers_stalled(p: Project, cfg: dict, now: float, tz) -> list[str]:
    """One line per detached or looping driver whose process still runs but whose last reports are
    refusals, stalls or failures with no result (progress.stalled): stalled, not running."""
    from . import progress
    try:
        found = progress.stalled(p.state, cfg, now)
    except Exception:   # a bad report file must not break the status page
        return []
    return [f"driver {d['key']} stalled, its process still running: {d['line']} (since {at(d['since'], now, tz)}; "
            f"{d['source']})" for d in found[:8]]


def runtime_receipt(p: Project, db: DB, alive: bool = True, now: float | None = None, where=None) -> dict:
    """What code the running daemon loaded (identity.summary): its version, commit, instance, last
    completed tick, and whether the files on disk differ ("restart pending")."""
    from .project import hostname
    s = identity.probe(p.state, db.kv("daemon", {}), hostname(), now)
    out = identity.summary(p.state, s["pid"] if alive and s["alive"] else 0, p.harness / "runtime", where, now)
    return {**out, "source": s["source"] if alive and s["alive"] else None}


def breaker_lines(db: DB, now: float, where=None) -> list[dict]:
    """Each open auth breaker (Daemon.check_logins) in one plain line: since when, and when the
    harness checks the login again. The fix is a login only the user can do, named by the alert."""
    out = []
    for r in db.q("SELECT key FROM kv WHERE key LIKE ? ORDER BY key", (alerts.BREAKER + "%",)):
        prov = r["key"][len(alerts.BREAKER):]
        b = alerts.breaker(db, prov)
        if not b:
            continue
        nxt = (f"one run checks the login every {AUTH_PROBE_S // 60} min" if b.get("probe")
               else f"next login check {at(max(float(b.get('next_check') or now), now), now, where)}")
        out.append({"provider": prov, "opened": b.get("opened"), "next_check": b.get("next_check"),
                    "checks": int(b.get("checks") or 0),
                    "line": f"{prov} is logged out since {at(b.get('opened'), now, where)}: no runs start on it; {nxt}, "
                            f"and work resumes by itself once it passes"})
    return out


def local_only_line(db: DB) -> str:
    """Done code tasks whose branch exists only on this machine (Daemon.check_local_only), in one
    line; "" when there are none. A task no longer done (cancelled) drops out at once."""
    flagged = db.kv(KV_LOCAL_ONLY) or {}
    if not flagged:
        return ""
    done = {str(r["id"]) for r in db.q(f"SELECT id FROM tasks WHERE status='done' AND {NOT_ABANDONED_SQL} AND id IN "
                                       f"({','.join('?' * len(flagged))})", [int(k) for k in flagged])}
    items = [(k, flagged[k]) for k in sorted(flagged, key=int) if k in done]
    if not items:
        return ""
    shown = ", ".join(f"#{k} {v['branch']} ({v['ahead']} commit{'' if v['ahead'] == 1 else 's'})" for k, v in items[:5])
    more = f" and {len(items) - 5} more" if len(items) > 5 else ""
    return (f"{len(items)} done task{'' if len(items) == 1 else 's'} with work only on this machine "
            f"(branch not on any remote): {shown}{more}")


def uncommitted_line(db: DB) -> str:
    """Finished tasks' worktrees kept for modified tracked files (Daemon._uncommitted), in one line;
    "" when there are none."""
    kept = db.kv(KV_WORKTREES_DIRTY) or {}
    if not kept:
        return ""
    ids = sorted(kept, key=int)
    shown = ", ".join(f"#{k}" for k in ids[:8]) + (f" and {len(ids) - 8} more" if len(ids) > 8 else "")
    return (f"{len(ids)} finished task worktree{'' if len(ids) == 1 else 's'} kept with uncommitted changes "
            f"(raised to the coordinator): {shown}")


def uncommitted_feed(db: DB) -> list[dict]:
    """Feed rows (not the top section) for the worktrees uncommitted_line counts."""
    return [{"id": None, "ts": v.get("since") or 0, "kind": "worktree", "severity": "normal", "state": "fyi",
             "text": f"#{k} ({v.get('status')}) left uncommitted changes in {v.get('count')} tracked file(s), "
                     f"e.g. {', '.join(v.get('paths') or [])}; its worktree is kept"}
            for k, v in (db.kv(KV_WORKTREES_DIRTY) or {}).items()]


def slots_feed(now: float, p=None) -> list[dict]:
    """Feed rows (state 'status': not the top section) for the host's test and build slots in use and
    project `p`'s checks lanes, the limit each of its live checks runs is under and the spill hosts kept off for
    a device job, the lines `ttp status` prints (testslots.use_lines, checklane.lane_lines,
    checkspill.limit_lines, checkspill.skip_lines)."""
    from . import checklane, checkspill, testslots
    lanes = checklane.lane_lines(p.name, p.config(), now) + checkspill.limit_lines(p.name) if p else []
    return [{"id": None, "ts": now, "kind": "slots", "severity": "low", "state": "status", "text": line}
            for line in testslots.use_lines() + lanes + checkspill.skip_lines(now)]


def run_wake(note: str | None) -> str | None:
    """The tier of a run that wakes a waiting task, from its run note; None for any other run."""
    try:
        wake = json.loads(note or "{}").get("wake")
    except (ValueError, AttributeError):
        return None
    return str(wake.get("tier")) if isinstance(wake, dict) and wake.get("tier") else None


def run_floor(note: str | None) -> str | None:
    """The tier floor's lift of a run (tierfloor.py), from its run note, as one phrase: 'floor
    light->standard (device or machine resource); kept off chat:glm-x'; None when it had none."""
    try:
        f = json.loads(note or "{}").get("conclusion_floor")
    except (ValueError, AttributeError):
        return None
    if not isinstance(f, dict):
        return None
    parts = [f"floor {f['from']}->{f['tier']}" if f.get("from") and f.get("tier") != f.get("from")
             else "floor" + (f" effort {f['effort']}" if f.get("effort") else "")]
    if f.get("why"):
        parts[0] += f" ({'; '.join(map(str, f['why']))})"
    if f.get("kept_core"):
        parts.append(f"kept off {f['kept_core']}")
    if f.get("unpinned"):
        parts.append(f"pin dropped: {f['unpinned']}")
    return "; ".join(parts)


def attention(db: DB, now: float, p: Project | None = None) -> list[dict]:
    """The top section: open asks and alerts about problems active now (see alerts.needs_you). With
    `p`, an ask that auto-resolves carries `auto`: 'acts on <recommendation> at HH:MM <zone> unless answered'."""
    out = alerts.needs_you(db, now)
    if p is not None:
        from . import askauto
        cfg = p.config()
        for m in out:
            if m["kind"] == "ask" and (line := askauto.shown(db, cfg, m, p, now)):
                m["auto"] = line
    return out


def notify_state(p: Project, db: DB) -> dict:
    """The optional Slack channel's state for the web app's notifications card (the browser's own
    permission is known only in the browser)."""
    from . import slack
    return {"slack": slack.status(p.config(), db.kv(SLACK_ERROR_KEY))}


def notify_test(p: Project, body: dict) -> dict:
    """The web app's 'Send test': the notification the browser shows, through the same code as a real
    alert, and with {"slack": true} one test message to Slack with its outcome."""
    out = {"title": f"{p.name}: test", "body": "Test notification: tt-project alerts from this page reach you."}
    if body.get("slack"):
        from . import slack
        ok, text = slack.send_test(p.name)
        out["slack"] = {"ok": ok, "text": text}
    return out


def archived_files(p: Project, task_id: int | None) -> list[dict]:
    """The files the worktree sweep archived from a task's worktree (archive.where), so a run's
    hand-off artifacts are still found once its worktree is gone: path, size, sha256, where."""
    from . import archive
    if task_id is None:
        return []
    m = archive.manifest(p, task_id) or {}
    out = []
    for e in (m.get("files") or [])[:200]:
        out.append({"path": e.get("path"), "size": e.get("size"), "sha256": e.get("sha256"),
                    "stored": e.get("stored"), "named": bool(e.get("named")), "location": archive.where(p, task_id, e)})
    return out


def web_seen(db: DB, seen: int) -> None:
    """A poll from the web app's visible tab, which has shown every message up to `seen` (its open
    asks too): the 'web' chat's read cursor. Best effort: a busy database only delays it to the next poll."""
    top = int(db.one("SELECT COALESCE(MAX(id),0) m FROM messages")["m"])
    try:
        with db.tx():
            db.x("INSERT OR IGNORE INTO chats(id,created,label,last_active) VALUES('web',?, 'web app', ?)",
                 (time.time(), time.time()))
            db.x("UPDATE chats SET last_read=MAX(COALESCE(last_read,0), ?), last_active=? WHERE id='web'",
                 (min(seen, top), time.time()))
    except sqlite3.OperationalError:
        pass


def state_payload(p: Project, db: DB, base: str = "", fields: Iterable[str] | None = None) -> dict:
    """`base`: what this payload's links are built on: "" (the page's own origin) for a browser,
    the decided base for a payload read outside one (`ttp status --json`). `fields`: build only these
    top-level keys (`ttp status --json --fields`), so a script on a loaded host skips the slow ones;
    their health leaves out the unacked upstream fixes scan, as `ttp status` does without --verbose."""
    from . import links   # the web app's rendering of what chats read: references linkified
    now = time.time()
    tz = timefmt.zone(p)
    warn_s = startgate.warn_after(p.config())
    health_now = functools.cache(lambda: health(p, db, now=now, fixes=fields is None))
    gates = db.kv("gates", {})
    parts = {
        "project": lambda: {"name": p.name, "root": str(p.root), "config": p.config(),
                            "zone": timefmt.zone_name(p.raw_config())},   # the web app shows every time in it
        "daemon": lambda: db.kv("daemon", {}), "paused": lambda: db.kv("paused", False),
        "pause": lambda: ({**pause, "text": projpause.describe(pause, tz, now)}
                          if (pause := projpause.current(db, now)) else None),
        "gates": lambda: {k: {**g, "detail": gate_detail(g, now, tz, gates)} for k, g in gates.items()},
        "heartbeat": lambda: heartbeat(p), "runtime": lambda: health_now()["runtime"],
        "heartbeat_stale_s": lambda: HEARTBEAT_STALE_S, "watchdog_s": lambda: int(watchdog_settings(p)["hang_s"]),
        "service": lambda: installed(p), "disk_low": lambda: db.kv("disk_low"),
        "disk": lambda: db.kv("disk"), "selfwatch": lambda: selfwatch.line(db.kv(selfwatch.KV)),
        "worktrees_kept": lambda: db.kv("worktrees_kept"),
        "branches": lambda: db.kv("branchcap"),
        "tasks": lambda: _payload_tasks(p, db, now, tz, warn_s), "task_counts": db.status_counts,
        "runs": lambda: _payload_runs(db),
        "issues": lambda: db.q("SELECT id,source,title,severity,status,count,first_seen,last_seen,task FROM issues "
                               "WHERE status IN ('open','tracking') ORDER BY last_seen DESC LIMIT 100"),
        "schedules": lambda: sched.with_costs(db, timefmt.home(p)),
        # the web app's rendering of the same messages the user reads in chats: links, not raw text
        "attention": lambda: (lambda lc: [{**a, "text": links.linkify(a["text"], lc)} for a in attention(db, now, p)])(
            links.config(p, db, base=base)),
        "notify": lambda: notify_state(p, db),
        "secrets": secrets_state,
        "feed": lambda: sorted(alerts.feed(db, now) + uncommitted_feed(db) + startgate.feed(db, warn_s, now)
                               + sweepskip.feed(db, now, tz) + slots_feed(now, p), key=lambda m: -float(m["ts"] or 0)),
        "offline_help": lambda: offline_help(p.name),
        "budget": lambda: bud.history(db),
        "coordinator": lambda: db.kv("last_coordinator_summary", {}),
        "health": health_now,
        "push_queue": lambda: pushq.web(p, db, now),
        "blocker_sweep": lambda: sweep.open_sweep(db),   # the open sweep's items and fingerprints; null when none is open
        "accounts": lambda: db.q("SELECT provider, account, MAX(started) last FROM runs WHERE account IS NOT NULL "
                                 "GROUP BY provider, account ORDER BY last DESC"),
        "now": lambda: now,
    }
    fields = None if fields is None else pick_fields(fields, parts)
    return {k: build() for k, build in parts.items() if fields is None or k in fields}


def _payload_tasks(p: Project, db: DB, now: float, tz, warn_s: float) -> list[dict]:
    """The open and recent tasks with what the board shows for each (state_payload's `tasks`)."""
    cfg = p.config()
    import types
    from . import jobstop, onhost
    jp = types.SimpleNamespace(db=db, runs=p.runs)   # this request's own connection, not the daemon thread's
    tasks = db.q("SELECT id,title,kind,status,priority,tier,provider,budget_usd,spent_usd,attempts,max_attempts,"
                 "origin,branch,pr_url,blocked_reason,not_before,created,updated,stuck_since,result,labels,depends_on,spec FROM tasks WHERE status NOT IN ('done','failed',"
                 "'cancelled') OR updated>? ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'blocked' THEN 1 "
                 "WHEN 'review' THEN 2 WHEN 'pushing' THEN 2 WHEN 'queued' THEN 3 ELSE 4 END, priority, id DESC LIMIT 200",
                 (now - 7 * 86400,))
    in_review = db.review_since()
    start_gates = db.kv(startgate.KEY, {}) or {}
    # The dependency graph and start/retry conditions, so outside tools need not infer them.
    unmet = db.unmet_dependencies(db.q("SELECT * FROM tasks WHERE status='queued'"))
    asks = waits.open_asks(db)
    job_use = db.kv("job_use", {}) or {}
    paused = db.paused_resources()
    entered = sweep.entered_map(db, [t for t in tasks if t["status"] == "blocked"], now)
    probed = {}
    est = eta._Est(db, now, core=eta.core_of(cfg), delivery=eta.delivery_of(cfg))
    topped = topup.counts(db)   # budget top-ups of urgent or user-ordered tasks (topup.py)
    try:   # each open task's live landing step and how long it has been in it (landings.py)
        from . import landings
        blk = landings.blocking(db, tasks, now)
    except Exception:
        blk = {}
    for t in tasks:
        t["blocking_step"] = landings.blocking_words(blk[t["id"]]) if t["id"] in blk else None
        t["budget_topups"] = topped.get(t["id"])
        t["job_use"] = [f"job {j['name']}: {j['line']}" for j in job_use.values() if j.get("task") == t["id"]] or None
        t["review_since"] = in_review.get(t["id"])
        # The urgent lane (ttp/urgent.py): the spec is read for its `urgent:` line, never sent.
        t["urgent"] = urgent.shown_why(db, t, now) or None
        t["waited_s"] = round(urgent.waited_s(db, t, now)) if t["urgent"] else None
        try:   # expected finish from the critical path (eta.py), for urgent tasks
            t["eta"] = eta.field(est.task(t["id"]), cfg, now) if t["urgent"] else None
        except Exception:
            t["eta"] = None
        t.pop("spec", None)
        t["waiting"] = coord.handoff_wait(t, now) or None   # 'waiting 2h13m': its own wait's age
        n = jobstop.task_job_count(jp, t["id"], now) if t["status"] in onhost.OPEN_IDLE else 0
        t["working"] = jobstop.working_text(n) if n else None   # handed off, its jobs live
        t["outcome"] = task_outcome(t)   # changes_needed for a review that asked for changes
        # Plain words for the board; the probe itself stays in start_when, the task's detail; read
        # before its result is cut to a summary, so starts_text and wait_kind see the raw hand-off.
        t["starts"] = coord.starts_text(t, now, plain=True, where=tz, db=db) if t["status"] == "queued" else ""
        t["wait"] = waits.wait_kind(t, asks, now, tz, paused, entered.get(t["id"]), cfg, p.root, db) \
            if t["status"] == "blocked" else None
        result = load_result(t["result"])
        t["result"] = str(result.get("summary") or "")[:600]
        if t["status"] == "queued":   # a wait on locks names their holders now (lockprobe.live_note)
            t["blocked_reason"] = lockprobe.live_note(p, cfg, result, t["blocked_reason"], probed)
        pushed = result.get("pushed")
        t["pushed"] = [{k: x.get(k) for k in ("branch", "sha", "version", "status")} for x in pushed
                       if isinstance(x, dict)] or None if isinstance(pushed, list) else None   # what the push queue pushed for a review
        t["gate"] = startgate.view(db, t, now, warn_s, start_gates) if t["status"] == "queued" else None
        d = deferral(t)
        t.update(depends_on=dependency_ids(t), waits_on=unmet.get(t["id"], []), continues=continues_id(t),
                 start_after=d.get("after"), start_when=d.get("when"), start_why=d.get("why"),
                 retry={**{k: result[k] for k in WAIT_KEYS if k in result}, "next_try": t["not_before"]}
                 if t["status"] == "queued" and result.get("status") == "waiting" else None)
        del t["labels"]
    trends = trend.for_tasks(db, [t["id"] for t in tasks], tz, now)   # each chain's metrics across its runs
    for t in tasks:
        if t["id"] in trends:
            t["trend"] = trends[t["id"]]
    return tasks


def _payload_runs(db: DB) -> list[dict]:
    runs = db.q("SELECT id,task,role,provider,model,effort,status,started,ended,cost_usd,note FROM runs "
                "ORDER BY id DESC LIMIT 40")
    from . import modelrank
    for r in runs:   # 'B (stand-in for A)' after a mid-run swap: a stand-in's run never shows as A's
        r["model"] = modelrank.label(r["model"], r.pop("note"))
    return runs


# What a handler raises on a malformed path, query or body (int("x"), float(None), a list body's .get).
BAD_REQUEST = (ValueError, TypeError, AttributeError)


class Handler(BaseHTTPRequestHandler):
    daemon_ref = None
    server_version = "tt-project"

    def log_message(self, *args):  # keep the daemon log quiet
        pass

    def _proj(self) -> Project:
        return self.daemon_ref.p

    def _auth(self) -> bool:
        """Only the X-TTP-Token header counts, never a cookie: browsers do not scope cookies by
        port, so one would reach every service on 127.0.0.1 and other projects' apps."""
        return secrets.compare_digest(self.headers.get("X-TTP-Token") or "", token(self._proj()))

    def _post_refusal(self) -> tuple[int, str] | None:
        """A change needs the token header, a JSON body and no foreign Origin: a page on another
        localhost port counts as same-site and could post a plain form."""
        origin = self.headers.get("Origin")
        if origin is not None and origin.rstrip("/") not in {f"{s}://{self.headers.get('Host') or ''}" for s in ("http", "https")}:
            return 403, "foreign origin"
        if not self._auth():
            return 401, "token header required"
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return 415, "application/json required"
        return None

    def end_headers(self) -> None:
        # Every response, send_error's included: no other site may frame the app (clickjacking).
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        super().end_headers()

    def _send(self, code: int, body, ctype: str = "application/json") -> None:
        # Every API answer (state, messages, run views) is masked: a running worker's files are not yet.
        data = body if isinstance(body, bytes) else redact.scrub(json.dumps(body, default=str)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        if not url.path.startswith("/api/"):
            name = "index.html" if url.path in ("/", "") else url.path.lstrip("/")
            f = (STATIC / name).resolve()
            if STATIC.resolve() not in f.parents or not f.is_file():
                return self._send(404, {"error": "not found"})
            return self._send(200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream"))
        if url.path == "/api/name":
            # Token-free: the name check a message link's base has to pass before it is printed,
            # so a viewer never opens another project's app that listens on the same port.
            return self._send(200, {"project": self._proj().name})
        if not self._auth():
            return self._send(401, {"error": "token required"})
        db = self._proj().open_db()
        try:
            if url.path == "/api/state":
                q = parse_qs(url.query)
                if q.get("visible") == ["1"] and q.get("seen", [""])[0].isdigit():
                    web_seen(db, int(q["seen"][0]))
                return self._send(200, state_payload(self._proj(), db))
            if url.path == "/api/overview":
                from . import overview
                data = overview.overview()
                return self._send(200, {**data, "footer": overview.footer(data["global"]),
                                        "spend": {r["name"]: overview.spend(r) for r in data["projects"] if r["ok"]}})
            if url.path == "/api/machines":
                from . import responsibilities
                return self._send(200, {"machines": responsibilities.machine_status()})
            if url.path == "/api/messages":
                q = parse_qs(url.query)
                after = int(q.get("after", ["0"])[0])
                from . import links
                # its own origin: the page's links are relative, so a browser on any machine
                # (its own port, a tunnel) opens this project and never another app's port
                cfg = links.config(self._proj(), db, base="")
                rows = db.q("SELECT m.id,m.ts,m.direction,m.chat,m.channel,m.kind,m.severity,"
                            # a relayer's findings have no user's words: show the findings, labeled
                            "CASE m.kind WHEN 'finding' THEN 'relayer findings: ' || COALESCE(m.context,'') "
                            "ELSE m.text END text,c.label chat_label FROM messages m LEFT JOIN chats c ON c.id=m.chat "
                            "WHERE m.id>? ORDER BY m.id LIMIT 300", (after,))
                for r in rows:
                    r["text"] = links.linkify(r["text"], cfg)
                return self._send(200, rows)
            if url.path == "/api/file":
                # The read-only file view a message's file link opens: files git tracks in the
                # project tree and run outputs only; credentials, tokens and databases refused
                # (links.readable).
                from . import links
                q = parse_qs(url.query)
                f = links.readable(self._proj(), q.get("path", [""])[0])
                why = "not a readable project file" if f is None else \
                    "too large to show" if f.stat().st_size > 256 * 1024 else ""
                if why:
                    return self._send(404, {"error": why})
                return self._send(200, {"name": f.name, "text": f.read_text(errors="replace")[:256 * 1024]})
            if url.path.startswith("/api/run/"):
                run_id = int(url.path.rsplit("/", 1)[-1])
                r = db.one("SELECT dir, task FROM runs WHERE id=?", (run_id,))
                if not r:
                    return self._send(404, {"error": "no run"})
                d = Path(r["dir"])
                tail = lambda n: redact.scrub((d / n).read_text(errors="replace"))[-8000:] if (d / n).exists() else ""  # noqa: E731
                return self._send(200, {"progress": tail("progress.md"), "result": tail("result.json"),
                                        "stderr": tail("stderr.log"), "archived": archived_files(self._proj(), r["task"])})
            return self._send(404, {"error": "unknown endpoint"})
        except BAD_REQUEST as e:   # a bad id, number or body shape: the caller's mistake, never a dropped connection
            return self._send(400, {"error": f"bad request: {type(e).__name__}: {str(e)[:200]}"})
        finally:
            db.close()

    def do_POST(self):
        url = urlparse(self.path)
        refused = self._post_refusal()
        if refused:
            return self._send(refused[0], {"error": refused[1]})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0:
                raise ValueError("negative length")
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        p = self._proj()
        db = p.open_db()
        try:
            if url.path == "/api/say":
                text = (body.get("text") or "").strip()
                if not text:
                    return self._send(400, {"error": "empty"})
                mid = db.post("in", text, chat="web", channel="web", kind="user", provenance="web")
                db.x("INSERT OR IGNORE INTO chats(id,created,label,last_active) VALUES('web',?, 'web app', ?)",
                     (time.time(), time.time()))
                return self._send(200, {"id": mid})
            if url.path.startswith("/api/schedule/"):
                name = url.path.rsplit("/", 1)[-1]
                row = db.one("SELECT * FROM schedules WHERE name=?", (name,))
                if not row:
                    return self._send(404, {"error": "no schedule"})
                own = Project(p.base)   # this thread's connection, not the daemon's
                own._db = db
                try:
                    sched.before_change(own)
                except ValueError as e:
                    return self._send(409, {"error": str(e)})
                if "enabled" in body:
                    with db.tx():   # judged against the row as the file sync (before_change) left it
                        row = db.one("SELECT * FROM schedules WHERE name=?", (name,))
                        sched.set_enabled(db, name, bool(body["enabled"]), home=timefmt.home(own))
                        if row and heal.tries(row, row["kind"], json.loads(row["payload"] or "{}"), bool(body["enabled"])):
                            heal.mark_try(db, name)
                    selfreview.record_off(db, name, bool(body["enabled"]), "the web app", True)
                if "budget_usd_day" in body:
                    v = body["budget_usd_day"]
                    db.x("UPDATE schedules SET budget_usd_day=? WHERE name=?", (None if v in (None, "") else float(v), name))
                sched.write_file(own, f"schedule {name}: changed in the web app")
                return self._send(200, {"ok": True})
            if url.path.startswith("/api/task/"):
                tid = int(url.path.rsplit("/", 1)[-1])
                t = db.task(tid)
                if not t:
                    return self._send(404, {"error": "no task"})
                if body.get("status") == "queued":
                    why = db.requeue(tid, force=True, by="web")   # a click is a deliberate decision
                    if why:
                        return self._send(409, {"error": why})
                elif body.get("status") == "cancelled":
                    why = db.cancel(tid)
                    if why:
                        return self._send(409, {"error": why})
                    stop_runs(db, p.runs, tid)
                if body.get("priority"):
                    db.update_task(tid, priority=int(body["priority"]))
                return self._send(200, {"ok": True})
            if url.path == "/api/pause":
                if body.get("resource"):
                    from .coordinator import pause_resource
                    from .pauseends import from_action
                    try:
                        pause_resource(p, str(body["resource"]), bool(body.get("paused")),
                                       reason=str(body.get("reason") or ""), by="user", db=db, via="web app",
                                       end=from_action(body, where=p) if body.get("paused") else None)
                    except ValueError as e:
                        return self._send(400, {"error": str(e)})
                    return self._send(200, {"ok": True})
                db.set_paused(bool(body.get("paused")), by="user", via="web app", reason=str(body.get("reason") or ""))
                return self._send(200, {"ok": True})
            if url.path == "/api/notify/test":
                return self._send(200, notify_test(p, body))
            if url.path == "/api/config":
                from .coordinator import ALIASES, USER_SETTABLE
                key = body.get("key")
                if key not in USER_SETTABLE and key not in ALIASES:
                    return self._send(400, {"error": f"{key} not settable here"})
                from .project import key_type_problem
                key = ALIASES.get(key, key)
                try:
                    if body.get("value") == "":   # removes the key, so its default applies, as `ttp config NAME KEY ''`
                        return self._send(200, {"ok": True, "removed": p.unset_config(key, by={"by": "user", "via": "web"})})
                    value = USER_SETTABLE[key](body.get("value"))
                    if why := key_type_problem(key, value):   # a list or object key given another type
                        raise ValueError(why)
                    p.set_config(key, value, by={"by": "user", "via": "web"})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                except RuntimeError as e:   # project.json unreadable with no last good copy
                    return self._send(409, {"error": str(e)})
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "unknown endpoint"})
        except BAD_REQUEST as e:   # a bad id, number or body shape: the caller's mistake, never a dropped connection
            return self._send(400, {"error": f"bad request: {type(e).__name__}: {str(e)[:200]}"})
        finally:
            db.close()


def bind(daemon, port: int | None = None) -> ThreadingHTTPServer:
    """Bind the web app's server: on the project's port (picked and saved if unset), or on `port`
    as given (0: one the OS picks, held from now on, so nothing else can take it before serve)."""
    p = daemon.p
    cfg = p.config()
    if port is None:
        port = int(cfg.get("web", {}).get("port") or 0) or free_port()
        if not cfg.get("web", {}).get("port"):
            try:
                p.set_config("web.port", port, by={"by": "default", "via": "web"})
            except (RuntimeError, configwho.Protected):
                pass   # project.json unreadable with no last good copy, or an owner set a falsy web.port: serve on this port without saving it
    token(p)
    handler = type("Handler", (Handler,), {"daemon_ref": daemon})   # this server's own project, not the last one bound
    httpd = ThreadingHTTPServer((cfg.get("web", {}).get("bind", "127.0.0.1"), port), handler)
    httpd.daemon_threads = True
    return httpd


def serve(daemon, httpd: ThreadingHTTPServer | None = None) -> None:
    p = daemon.p
    httpd = httpd or bind(daemon)
    port = httpd.server_address[1]
    db = p.open_db()          # this thread's own connection; SQLite objects are per-thread
    db.set_kv("web", {"port": port, "bind": p.config().get("web", {}).get("bind", "127.0.0.1")})
    db.close()
    httpd.serve_forever()
