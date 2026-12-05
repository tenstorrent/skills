# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A detached chat-provider job's own loopback bridge.

The worker's bridge is a thread of its runner and dies with it. A detached job instead runs under
this supervisor, in the job's process group: its bridge has the same model settings and in-flight
accounting as the worker's, and ends when the job ends or its group is stopped.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

USAGE_RC = 2   # a malformed supervisor call, as argparse exits
SIGNALLED_RC = 128   # a shell reports a child killed by signal N as 128 + N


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


def main(args: list[str]) -> int:
    """Serve the job's bridge until its command exits."""
    if len(args) < 3 or args[1] != "--":
        return USAGE_RC
    run_dir = Path(args[0])
    spec = _chat_spec(run_dir)
    if spec is None:
        return USAGE_RC
    from .chatbridge import Bridge, BridgeError
    bridge, env = None, dict(os.environ)
    try:
        try:
            bridge = Bridge.from_settings(spec["bridge"]).start()
            env.update(agent_env(bridge, spec, run_dir))
        except (BridgeError, ValueError, OSError) as e:   # a job that never calls the model still runs
            print(f"detached chat job: no model bridge: {e}", file=sys.stderr)
        rc = subprocess.call(args[2:], env=env)
        return SIGNALLED_RC - rc if rc < 0 else rc
    finally:
        if bridge is not None:
            bridge.stop()
