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


def _chat_spec(run_dir: Path) -> dict | None:
    try:
        spec = json.loads((Path(run_dir) / "run.json").read_text())
    except (OSError, ValueError):
        return None
    bridge = spec.get("bridge") if isinstance(spec, dict) else None
    if not isinstance(bridge, dict) or bridge.get("kind") == "claude-cli":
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
    """Serve the job's bridge until its command exits; never copy the upstream key into its environment."""
    if len(args) < 3 or args[1] != "--":
        return 2
    run_dir = Path(args[0])
    spec = _chat_spec(run_dir)
    if spec is None:
        return 2
    from .chatbridge import Bridge, BridgeError, Spill
    bridge, cproc, netfwd = None, None, None
    try:
        bridge = Bridge.from_settings(spec["bridge"])
        bridge.spill = Spill.for_run(spec["bridge"], run_dir)
        bridge.start()
        env = {**os.environ, **bridge.env(), "TTP_RUN_PROXY_PORT": bridge.url.rsplit(":", 1)[-1]}
        if spec.get("openai_env"):
            env.update(bridge.openai_env())
        if spec.get("codex_proxy"):
            from . import codexproxy
            cproc, cport = codexproxy.start(run_dir, spec["codex_proxy"], spec["model"], bridge.url + "/v1",
                                            bridge.token)
            env["OPENAI_BASE_URL"] = env["OPENAI_API_BASE"] = f"http://127.0.0.1:{cport}/v1"
            env["TTP_RUN_PROXY_PORT"] = str(cport)
        if spec.get("cell_net"):
            from .cellnet import forward
            netfwd = forward(spec["cell_net"]["bridge_sock"], "127.0.0.1", int(env["TTP_RUN_PROXY_PORT"]))
        rc = subprocess.call(args[2:], env=env)
        return 128 - rc if rc < 0 else rc   # the shell wrapper's usual status for a signalled child
    except (BridgeError, ValueError, OSError) as e:
        print(f"detached chat job: {e}", file=sys.stderr)
        return 1
    finally:
        if cproc is not None:
            codexproxy.stop(cproc)
        if bridge is not None:
            bridge.stop()
        if netfwd is not None:
            netfwd.stop()
