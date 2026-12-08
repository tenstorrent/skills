# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ssh connection reuse (config ssh.reuse, default on).

The harness's bin/ssh (template/bin/ssh) runs the real ssh with OpenSSH multiplexing, so every ssh a
project starts to one host shares one connection for ControlPersist (10 min): an ssh agent signs once,
not per probe. It is first on PATH for workers, reviewers and the daemon's shell commands (probes, heal
checks, checks-host runs, git over ssh); the daemon's own `subprocess` ssh calls reach it through
stepclock (argv()), by the TTP_SSH_REUSE the daemon sets in its own environment on each config load.
The wrapper reads TTP_SSH_REUSE too (env()), so ssh.reuse off leaves every ssh as it was, and
TTP_SSH_SLOW_MUX_S (ssh.slow_mux_s): a reused master whose session setup takes that long is stopped.
Sockets live in a folder of tt-project's (~/.tt-project/cm, mode 700), never in the user's ssh folder;
the wrapper documents its opt-outs. It execs the real ssh, so a kill of the caller stops ssh itself.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from . import project, util

ENV = "TTP_SSH_REUSE"
SLOW_ENV = "TTP_SSH_SLOW_MUX_S"
MARK = "# tt-project ssh wrapper"
SLOW_MUX_S = 20      # ssh.slow_mux_s default: a reused master's session setup this slow stops it
SLOW_MUX_MAX = 86400  # a larger ssh.slow_mux_s is no real threshold: off


def enabled(cfg: dict | None) -> bool:
    """ssh.reuse as a bool: on unless set to a false value."""
    ssh = (cfg or {}).get("ssh")
    v = ssh.get("reuse", True) if isinstance(ssh, dict) else True
    return str(v).strip().lower() not in ("0", "false", "off", "no")


def slow_mux_s(cfg: dict | None) -> int:
    """ssh.slow_mux_s as whole seconds (default SLOW_MUX_S; 0, or a value that is no number of 0 to SLOW_MUX_MAX: off)."""
    ssh = (cfg or {}).get("ssh")
    v = ssh.get("slow_mux_s", SLOW_MUX_S) if isinstance(ssh, dict) else SLOW_MUX_S
    return int(util.num_in(v, 0, SLOW_MUX_MAX, 0))


def env(cfg: dict | None) -> dict[str, str]:
    """The variables a run's or command's environment carries for the wrapper: the reuse switch, and the
    seconds past which a reused master's session setup counts as slow (TTP_SSH_SLOW_MUX_S)."""
    return {ENV: "1" if enabled(cfg) else "0", SLOW_ENV: str(slow_mux_s(cfg))}


def wrapper() -> str | None:
    """This runtime's ssh wrapper: the harness's bin/ssh beside a project's runtime copy, else the
    plugin's template/bin/ssh; None when neither is one (an older harness, or a project's own guard in bin/ssh:
    a bare ssh then reaches that guard through PATH, which chains to bin/lib/ttp-ssh)."""
    root = Path(__file__).resolve().parents[2]
    for c in (root / "bin" / "ssh", root / "template" / "bin" / "ssh"):
        try:
            if os.access(c, os.X_OK) and MARK in c.read_text(errors="replace")[:600]:
                return str(c)
        except OSError:
            continue
    return None


_cached: list = []


def argv(args, environ=None):
    """`args` with a bare `ssh` replaced by the wrapper while reuse is on (TTP_SSH_REUSE in `environ`,
    else this process's, not "0"). A path to ssh, or anything else, is left as it is."""
    if not isinstance(args, (list, tuple)) or not args or args[0] != "ssh":
        return args
    if (os.environ if environ is None else environ).get(ENV, "1") == "0":
        return args
    if not _cached:
        _cached.append(wrapper())
    return type(args)([_cached[0], *args[1:]]) if _cached[0] else args


def backoff_until(alias: str, now: float | None = None) -> float:
    """The epoch until which the wrapper refuses new connections to `alias` after a refused start (the record
    <home>/ssh-backoff/<alias with chars outside A-Za-z0-9._@- as _>: "<until> <step_s>"), else 0."""
    try:
        until = float((project.HOME_DIR / "ssh-backoff" / re.sub(r"[^A-Za-z0-9._@-]", "_", alias)).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0
    return until if until > (time.time() if now is None else now) else 0.0
