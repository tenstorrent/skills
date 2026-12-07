# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ttp config` commands a coordinator message quotes for the user to run.

A reply, notify or ask that hands the user a backticked `ttp config ...` setting command is refused when
`ttp config` itself would refuse it: an unknown key, `--account` on a key that is not account-level, or a
project key with no project named. Model-free: the command is parsed, never run, and no config changes.
Reads (no value), `--why` and `--chat-settable` set nothing and pass, as do placeholder keys (`<key>`, KEY)."""
from __future__ import annotations

import re
import shlex

QUOTED = re.compile(r"`(ttp config [^`\n]+)`")
KEY = re.compile(r"[a-z][\w.-]*")   # a real dotted key, not a placeholder such as <key> or KEY
VALUED = ("--add", "--user-msg", "--why")


def problem(cmd: str) -> str | None:
    """Why `ttp config` would refuse the setting command `cmd` ("ttp config ..."), else None."""
    from .project import account_key_problem, unknown_key_hint
    try:
        words = shlex.split(cmd)[2:]
    except ValueError:
        return None
    pos, flags, add, it = [], set(), None, iter(words)
    for w in it:
        if not w.startswith("--"):
            pos.append(w)
            continue
        name, eq, val = w.partition("=")
        flags.add(name)
        if name in VALUED and not eq:
            val = next(it, None)
        if name == "--add":
            add = val
    if flags & {"--why", "--chat-settable"}:
        return None
    if "--account" in flags:
        if len(pos) > 2 or add is not None:
            return "usage: ttp config --account KEY [VALUE]"
        return account_key_problem(pos[0]) if len(pos) == 2 and KEY.fullmatch(pos[0]) else None
    if pos and "." in pos[0] and KEY.fullmatch(pos[0]) and unknown_key_hint(pos[0]) is None \
            and (len(pos) == 2 or add is not None and len(pos) == 1):
        return f"it names no project: ttp config <project> {shlex.join(words)}"
    if len(pos) > 3:
        return f"unrecognized arguments: {' '.join(pos[3:])}"
    val = add if add is not None else pos[2] if len(pos) == 3 else None
    if val in (None, "") or len(pos) < 2 or not KEY.fullmatch(pos[1]):
        return None   # a read sets nothing; '' removes, which also clears a retired key
    return unknown_key_hint(pos[1])


def refused(text: str, what: str = "reply") -> str:
    """Why the coordinator message `text` (a `what`) is refused for a quoted `ttp config` command the CLI
    would refuse, naming the command and the CLI's own error; '' when every quoted command would run."""
    for m in QUOTED.finditer(text or ""):
        if why := problem(m.group(1)):
            return (f"{what} rejected: `{m.group(1).strip()}` would be refused by ttp config: {why}. Quote the "
                    f"command the user can run, or leave it out")
    return ""
