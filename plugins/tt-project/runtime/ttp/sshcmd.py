# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The ssh host and remote command for a project on another machine, safe to hand to ssh.

A registry entry's host and folder may come from a chat log (`resolve`), so neither is trusted:
every word of the remote command is shell-quoted (the remote shell parses it once), and a host
starting with '-' is refused (ssh would read it as an option). Callers also put '--' before the host.
"""
from __future__ import annotations

import shlex

from .project import FOLDER


class BadHost(ValueError):
    pass


def check_host(host: str) -> str:
    """host, or BadHost when ssh could read it as an option (or it is empty)."""
    if not host or host.startswith("-"):
        raise BadHost(f"refusing ssh host {host!r}: a host may not be empty or start with '-'")
    return host


def host(entry: dict) -> str:
    return check_host(entry.get("ssh") or entry["host"])


def remote_cmd(entry: dict, argv: list) -> str:
    """The project's own ttp there, or entry["launcher"] (a release's ttp under ~/, ship_runtime), run with argv;
    every word quoted, only the launcher's ~/ left for the remote shell to expand."""
    launcher = entry.get("launcher")
    head = remote_words([launcher]) if launcher else shlex.quote(f"{entry['dir']}/{FOLDER}/harness/bin/ttp")
    return " ".join([head, *(shlex.quote(str(a)) for a in argv)])


def remote_words(args: list) -> str:
    """args as one remote shell command: every word quoted, so empty or spaced words survive the
    remote shell; a leading `~/` becomes "$HOME"/ so the remote shell still expands it to that home."""
    return " ".join('"$HOME"/' + shlex.quote(x[2:]) if x.startswith("~/") else shlex.quote(x) for x in args)
