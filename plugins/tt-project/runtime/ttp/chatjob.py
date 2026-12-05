# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A detached chat-provider job's own loopback bridge.

The worker's bridge is a thread of its runner and dies with it. A detached job instead runs under
this supervisor, in the job's process group: its bridge has the same model settings and in-flight
accounting as the worker's, and ends when the job ends or its group is stopped.
"""
from __future__ import annotations

import copy
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

USAGE_RC = 2   # a malformed supervisor call, as argparse exits
SIGNALLED_RC = 128   # a shell reports a child killed by signal N as 128 + N
_STATS_PREFIX = "chatjob-"
_METADATA = {"server", "last_fault", "upstream", "quota_until", "quota", "mid_run", "model",
             "effort", "fields", "rejected", "vendor"}


def _sum_counts(dst: dict, src: dict) -> None:
    """Add one bridge's counters; names, arm labels and other metadata stay from the run's bridge."""
    for key, value in src.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            dst[key] = dst.get(key, 0) + value
        elif isinstance(value, dict):
            _sum_counts(dst.setdefault(key, {}), value)
        else:
            dst.setdefault(key, copy.deepcopy(value))


def stats_files(run_dir: Path) -> list[Path]:
    return sorted(Path(run_dir).glob(f"{_STATS_PREFIX}*.json"))


def run_stats(run_dir: Path) -> dict | None:
    """A run's latest bridge stats, or None when its exit record cannot be read."""
    try:
        got = json.loads((Path(run_dir) / "exit.json").read_text())
    except (OSError, ValueError):
        return None
    own = got.get("bridge") if isinstance(got, dict) else None
    return merged_stats(run_dir, own if isinstance(own, dict) else {})


def merged_stats(run_dir: Path, own: dict | None) -> dict:
    """The run bridge's raw stats plus each detached job's latest stats, freshly merged on every read."""
    out = copy.deepcopy(own) if isinstance(own, dict) else {"last_fault": "", "faults": {}}
    jobs = []
    for path in stats_files(run_dir):
        try:
            got = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            print(f"detached chat job: stats not read: {path.name}: {e}", file=sys.stderr)
            continue
        if isinstance(got, dict):
            jobs.append(got)
    if not jobs:
        return out
    for job in jobs:
        _sum_counts(out, {key: value for key, value in job.items() if key not in _METADATA})
        if job.get("last_fault"):
            for key in ("last_fault", "upstream"):
                if key in job:
                    out[key] = copy.deepcopy(job[key])
        if isinstance(job.get("mid_run"), list):
            out["mid_run"] = [*(out.get("mid_run") or []), *copy.deepcopy(job["mid_run"])]
        if job.get("model"):
            out["model"] = job["model"]
        if float(job.get("quota_until") or 0) >= float(out.get("quota_until") or 0):
            out["quota_until"] = float(job.get("quota_until") or 0)
            if isinstance(job.get("quota"), dict):
                out["quota"] = copy.deepcopy(job["quota"])
    sources = [{"server": own.get("server"), "inflight": own.get("inflight")} if isinstance(own, dict)
               else {}, *jobs]
    if sum(isinstance(s.get("inflight"), dict) for s in sources) > 1:
        out.get("inflight", {}).pop("p90_s", None)   # the combined waits' samples were not retained
    servers = [s["server"] for s in sources if isinstance(s.get("server"), dict)]
    if servers:
        from .serverhealth import summarize
        rows = [row for s in servers for row in s.get("per_call") or [] if isinstance(row, dict)]
        out["server"] = {**summarize(rows, sum(float(s.get("wait_s") or 0) for s in servers),
                                     sum(int(s.get("calls") or 0) - len(s.get("per_call") or []) for s in servers)),
                         "per_call": rows}
    if not out["quota_until"]:
        out.pop("quota_until")
    return out


def _save_stats(path: Path, stats: dict) -> None:
    try:
        from .project import durable_write
        durable_write(path, json.dumps(stats))
    except OSError as e:
        print(f"detached chat job: bridge stats not saved: {e}", file=sys.stderr)


def agent_env(bridge, spec: dict, run_dir: Path) -> dict[str, str]:
    """Ready a started run bridge for its agent: the environment that reaches it, never the endpoint key."""
    from . import serverhealth
    if spec["bridge"].get("kind") != "claude-cli":   # only the chat bridge's models spill long tool results
        from .chatbridge import Spill
        bridge.spill = Spill.for_run(spec["bridge"], run_dir)
    srv = spec.get("server") or {}   # the model's normal speed (serverhealth.History), when known
    bridge.calls.configure(srv.get("normal_tps") or 0, srv.get("factor") or serverhealth.FACTOR)
    env = {**bridge.env(), **(bridge.openai_env() if spec.get("openai_env") else {})}
    env["TTP_RUN_PROXY_PORT"] = bridge.url.rsplit(":", 1)[-1]   # runguard.py: the run's own proxy
    return env


def _chat_spec(run_dir: Path) -> dict | None:
    """The run.json of a run whose agent talks to a chat bridge a job can own; None for any other.
    Bench harness arms (a Codex proxy, a cell's own network) keep theirs: a second proxy or socket
    forward would take over the live run's own."""
    try:
        spec = json.loads((Path(run_dir) / "run.json").read_text())
    except (OSError, ValueError):
        return None
    bridge = spec.get("bridge") if isinstance(spec, dict) else None
    if (not isinstance(bridge, dict) or bridge.get("kind") == "claude-cli"
            or spec.get("codex_proxy") or spec.get("cell_net")):
        return None
    return spec


def detached_argv(run_dir: Path, command: list) -> list:
    """Run `command` under a job bridge when its run has a chat bridge; leave every other job alone."""
    if _chat_spec(run_dir) is None:
        return command
    runtime = str(Path(__file__).resolve().parent.parent)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from ttp.chatjob import main; "
            "sys.exit(main(sys.argv[2:]))")
    return [sys.executable, "-I", "-c", code, runtime, str(run_dir), "--", *command]


def _terminated(signum, _frame) -> None:
    raise SystemExit(SIGNALLED_RC + signum)


def main(args: list[str]) -> int:
    """Serve the job's bridge until its command exits."""
    if len(args) < 3 or args[1] != "--":
        return USAGE_RC
    run_dir = Path(args[0])
    spec = _chat_spec(run_dir)
    bridge, env = None, dict(os.environ)
    stats_path = run_dir / f"{_STATS_PREFIX}{os.getpid()}-{time.time_ns()}.json"
    stats_lock = threading.Lock()
    record_stats = None
    previous = signal.signal(signal.SIGTERM, _terminated)
    try:
        if spec is None:
            print("detached chat job: no model bridge: its run spec cannot be used", file=sys.stderr)
        else:
            from .chatbridge import Bridge, BridgeError
            try:
                bridge = Bridge.from_settings(spec["bridge"]).start()
                bridge.server.daemon_threads = False   # stop() joins active handlers before the final snapshot
                def record_stats():
                    with stats_lock:
                        _save_stats(stats_path, bridge.stats())
                bridge.on_stats = record_stats
                record_stats()
                env.update(agent_env(bridge, spec, run_dir))
            except (BridgeError, ValueError, OSError) as e:   # a job that never calls the model still runs
                print(f"detached chat job: no model bridge: {e}", file=sys.stderr)
        rc = subprocess.call(args[2:], env=env)
        return SIGNALLED_RC - rc if rc < 0 else rc
    finally:
        if bridge is not None:
            bridge.stop()
            record_stats()
        signal.signal(signal.SIGTERM, previous)
