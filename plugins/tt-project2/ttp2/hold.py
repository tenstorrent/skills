# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Machines on hold: lent out, reserved or someone else's. No agent logs in, copies or runs there.

`ttp2 hold add <name>... --why <reason>` holds names for every project on this machine. Who placed
a hold lifts it; one lent `--for` a project, that project too. The `ssh`, `scp` and `rsync` in the plugin's bin come first on an agent's PATH
and refuse a held name, with no model involved. It is a guard rail, not a wall: hold every name a
machine goes by, because an address or a name that is not listed passes.
"""
from __future__ import annotations

import os, re, subprocess, sys

from . import store

SSH_VALUE = set("BbcDEeFIiJLlmOopQRSWw")         # ssh options that take a value


def path():
    return store.home() / "holds.json"


def holds() -> dict:
    return {k.lower(): v for k, v in (store.read_json(path(), {}) or {}).items()}


def real(tool: str) -> str | None:
    """The first tool on PATH after the last ttp2 shim: one before it (a project's wrapper, another install's shim) calls ours back, without end."""
    found = None
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d and os.access(exe := os.path.join(d, tool), os.X_OK):
            found = None if os.path.exists(os.path.dirname(os.path.realpath(exe)) + "/../ttp2/hold.py") else found or exe
    return found


def _host(word: str) -> str:
    return re.sub(r"^ssh://", "", word).rsplit("@", 1)[-1].split(":")[0].strip("[]").lower()


def targets(tool: str, argv: list[str]) -> list[str]:
    """The machines a command line reaches: the destination and every jump host."""
    out, i = [], 0
    if tool != "ssh":                             # scp, rsync: [user@]host:path
        return [m.group(1).lower() for a in argv for m in [re.match(r"(?:[^@/:\s]+@)?([^/:\s]+):", a)] if m and not a.startswith("-")]
    while i < len(argv):
        a = argv[i]
        if not a.startswith("-") or len(a) == 1:
            out.append(_host(a))                  # the destination; what follows is the remote command
            cfg = subprocess.run([ssh, "-G", *argv[:i + 1]], capture_output=True, text=True).stdout if (ssh := real("ssh")) else ""
            for line in cfg.splitlines():         # what the user's ssh config turns the name into
                key, _, val = line.partition(" ")
                if key in ("hostname", "proxyjump") and val != "none":
                    out += [_host(h) for h in val.split(",")]
            break
        if a[1] in SSH_VALUE:
            val, i = a[2:] or (argv[i + 1] if i + 1 < len(argv) else ""), i + (0 if a[2:] else 1)
            jump = re.match(r"(?i)proxyjump[=\s]+(.*)", val) if a[1] == "o" else None
            if a[1] == "J" or jump:
                out += [_host(h) for h in (jump.group(1) if jump else val).split(",")]
        i += 1
    return out


def refusal(tool: str, argv: list[str], project: str = os.environ.get("TTP2_PROJECT", "")) -> str:   # a shim is one call
    for h in targets(tool, argv) if (held := holds()) else []:
        for name in (h, h.split(".")[0]):
            if name in held and not (project and held[name].get("for") == project):     # the borrower uses what it was lent
                by = held[name].get("by", "user")
                return (f"ttp2: {name} is on hold: {held[name].get('why', '')}. No login, copy, job, reset or check there. Only "
                        f"{'the user' if by == 'user' else by} lifts it; if the work cannot go on without it, say so in chat and work on something else.")
    return ""


def exe(tool: str) -> str | None:
    """The tool the shim runs: when a wrapper brings it back here, the system's own by absolute path; a third time it stops."""
    depth = int(os.environ.get("TTP2_SHIM_DEPTH") or 0) + 1
    os.environ["TTP2_SHIM_DEPTH"] = str(depth)
    if depth > 2:
        sys.exit(f"ttp2: {tool} came back through a wrapper {depth - 1} times, even the system's own; stopped")
    found = real(tool) if depth == 1 else next((x for d in ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin")
                                                if os.access(x := f"{d}/{tool}", os.X_OK)), None)
    if os.path.dirname(found or "") in ("/usr/bin", "/bin"):       # the system's own cannot loop: an ssh it starts (rsync's, a jump's) is new
        os.environ.pop("TTP2_SHIM_DEPTH")
    return found


def main(tool: str) -> None:
    found, argv = exe(tool), sys.argv[1:]
    if no := refusal(tool, argv):
        sys.exit(no)
    if not found:
        sys.exit(f"ttp2: {tool} is not installed on this machine")
    os.execv(found, [tool, *argv])
