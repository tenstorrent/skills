#!/usr/bin/env python3
"""Replay a project's coordinator wakes and measure the two cells this change reports.

`wakes_8plus_calls`: each wake's tool calls from its run folder; the calls the new digest lines
answer (a GLM share lookup, a result.json key read) are removed, and the wakes at or past BIG
calls are counted before and after.
`detached_job_misses`: every wake-gate skip on a detached job, replayed against the job's log
progress: a skip whose job had stopped writing before it (past checks_stall_s) was a miss. The
skips split at the log-progress rule's landing: the misses after it are the after cell, measured.
Only Bash commands are read, so a lookup a wake made through another tool is not credited.
"""
from __future__ import annotations

import argparse
import calendar
import glob
import json
import os
import re
import time

SHARE_LOOKUP = "--glm-share"    # a stats lookup, answered by the rollout section's share line
RESULT_READ = "result.json"     # a result.json read, answered by the digest's result lists
SHARE_WINDOW_D = 1.0           # the share line's window (coordinator.share_window_d default)
# The log-progress rule's landing (commit e2dcd73320), in UTC: skips after it ran under the rule.
RULE_LANDED = calendar.timegm(time.strptime("2026-12-01T09:27:56", "%Y-%m-%dT%H:%M:%S"))
BIG = 8            # a wake with this many calls or more is the class the digest answers
DAY_S = 86400.0
RULE_LOG_COPIES = ("daemon.log.1", "daemon.log")   # the daemon keeps one rotated copy beside the live log
DEFAULT_DAYS = 3.0    # the measurement window, in days
STALL_S = 1800.0   # waitgate.settings()['checks_stall_s'] default: the window a detached job may go quiet
WAKE_COST_USD = 0.05   # jevuse.WAKE_COST_FALLBACK_USD: what the gate books a skipped wake at
USD_PLACES = 2          # cents precision for the saved_usd figures


def wake_calls(runs_dir: str, run: str) -> tuple[int, list[str]]:
    """(tool calls, bash commands) of one wake, from its run folder."""
    n, commands = 0, []
    try:
        with open(os.path.join(runs_dir, run, "output.jsonl"), errors="replace") as f:
            for line in f:
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                m = j.get("message") or {}
                if j.get("type") == "assistant" and isinstance(m, dict):
                    for c in m.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "tool_use":
                            n += 1   # every tool call counts, not only the Bash ones
                            if c.get("name") == "Bash":
                                commands.append(str((c.get("input") or {}).get("command") or ""))
    except OSError:
        return 0, []
    return n, commands


def wake_table(runs_dir: str, days: float) -> list[dict]:
    """One row per coordinator wake in the window: its calls and bash commands."""
    now, out = time.time(), []
    for run in sorted(os.listdir(runs_dir)):
        p = os.path.join(runs_dir, run)
        try:
            if "task_add" not in open(os.path.join(p, "run.json"), errors="replace").read():
                continue   # only a coordinator turn's run.json records task_add
            if os.path.getmtime(os.path.join(p, "output.jsonl")) < now - days * DAY_S:
                continue
            ncalls, commands = wake_calls(runs_dir, run)
        except OSError:
            continue
        out.append({"run": run, "calls": ncalls, "commands": commands})
    return out


def share_covered(command: str) -> bool:
    """A --glm-share lookup the digest's share line answers: every local project's share over the
    line's own window. A --projects lookup asks for named projects' own shares, which the line
    does not carry."""
    if SHARE_LOOKUP not in command or "--projects" in command:
        return False
    m = re.search(r"--days[= ](\d+(?:\.\d+)?)", command)
    return bool(m) and float(m.group(1)) == SHARE_WINDOW_D


def wake_replay(runs_dir: str, days: float) -> dict:
    rows = wake_table(runs_dir, days)
    big = [r for r in rows if r["calls"] >= BIG]
    after = []
    for r in big:   # the digest answers the calls the new lines cover
        r["covered"] = sum(1 for c in r["commands"]
                           if share_covered(c) or (RESULT_READ in c and "rollout_fixed" in c))
        if r["calls"] - r["covered"] >= BIG:
            after.append(r)
    return {"window_days": days, "wakes": len(rows), "wakes_8plus_calls": [len(big), len(after)],
            "wakes_8plus_after_runs": [r["run"] for r in after]}


def job_status(runs_dir: str, task: str, ts: float) -> str:
    """"miss" when the task's waited-on job had stopped writing before the skip, past the stall
    window; "hold" when it still advanced; "unknown" when no record is left. The wait holds only
    while every job advances, so the freshest log is the one the wait names. Progress is read as the
    log's last write: a skip whose job wrote again after it is a "hold", since progress at the skip
    itself is not recoverable from records (the gate read the live mtime; only today's mtime is left)."""
    best = None
    for rcs in glob.glob(os.path.join(runs_dir, "*", "detached.json")):
        try:
            jobs = json.load(open(rcs))
        except (OSError, ValueError):
            continue
        for j in jobs:
            if isinstance(j, dict) and j.get("task") == int(task) and j.get("log") \
                    and os.path.exists(j["log"]) \
                    and (best is None or os.path.getmtime(j["log"]) > os.path.getmtime(best)):
                best = j["log"]
    if best is None:   # the skip's job record is gone: no judgment either way
        return "unknown"
    try:
        return "miss" if ts - os.path.getmtime(best) >= STALL_S else "hold"
    except OSError:
        return "unknown"


def detach_replay(runs_dir: str, daemon_log: str, days: float) -> dict:
    """Every wake-gate skip on a detached job, judged by the log-progress rule at its own time.
    The skips split at the rule's landing: the misses after it are the after cell, both measured."""
    cutoff, miss_n, held = time.time() - days * DAY_S, [0, 0], {}
    pat = re.compile(r"^(?P<stamped>\S+) task (?P<task>\d+) wake gate: skip \(rule: its detached job")
    total, rows = 0, []
    for name in RULE_LOG_COPIES:   # the rotated copy first: older skips fold before the live log's
        log = f"{os.path.dirname(daemon_log)}/{name}" if os.path.dirname(daemon_log) else name
        if not os.path.isfile(log):
            continue
        try:
            with open(log, errors="replace") as f:
                for line in f:
                    m = pat.match(line)
                    if not m:
                        continue
                    try:   # a malformed stamp skips its line, not the rest of the log
                        ts = time.mktime(time.strptime(m.group("stamped"), "%Y-%m-%dT%H:%M:%S"))   # daemon stamps are local time
                    except ValueError:
                        continue
                    if ts < cutoff:
                        continue
                    total += 1
                    task = m.group("task")
                    rows.append((ts, m.group("stamped"), task, ts >= RULE_LANDED,
                                 job_status(runs_dir, task, ts)))
        except OSError:
            pass
    rows.sort()   # a task's newest skip decides: a miss is not a saved wake
    misses, unknown = [], 0
    for _ts, stamped, task, era, status in rows:
        if status == "miss":
            miss_n[era] += 1
            misses.append((stamped, task))
            held.pop(task, None)
        elif status == "unknown":   # the job record is gone: judged neither way
            unknown += 1
            held.pop(task, None)
        else:   # a skip that held saved one wake; one per task
            held[task] = (era, WAKE_COST_USD)
    saved = [0.0, 0.0]
    for era, usd in held.values():
        saved[era] += usd
    return {"detached_job_skips": total,
            "detached_job_unknown_skips": unknown,
            "detached_job_misses": {"measured_before": miss_n[0], "after_under_rule": miss_n[1]},
            "saved_usd": {"measured_before": round(saved[0], USD_PLACES),
                          "after_under_rule": round(saved[1], USD_PLACES)},
            "misses": misses}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("runs_dir", help="the project's state/runs folder")
    ap.add_argument("--days", type=float, default=DEFAULT_DAYS)
    ap.add_argument("--daemon-log", default=None, help="state/logs/daemon.log for the detached-job replay")
    a = ap.parse_args()
    out = wake_replay(a.runs_dir, a.days)
    if a.daemon_log:
        out.update(detach_replay(a.runs_dir, a.daemon_log, a.days))
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
