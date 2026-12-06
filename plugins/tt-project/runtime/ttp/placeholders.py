# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Placeholders in a coordinator message (reply, notify or ask_user).

`#ACTION<n>` (also `task #ACTION<n>`) names the task the batch's action n (a task_add) created: it is
replaced by that task's id once the task_add was applied. A message that cannot be filled, or that keeps
another unfilled template token (`<id>`, `%s`, `{task}`), is refused, so the coordinator fixes it in the same
turn instead of the user reading it. Text inside code spans or fences is quoted as written, never filled."""
from __future__ import annotations

import re

from . import links

CODE = links.CODE
ACTION = re.compile(r"(?:(?<![A-Za-z0-9])task\s+)?#ACTION(\d+)", re.I)   # `_task #ACTION0_` (italics) too
TOKEN = re.compile(r"<id>|%s\b|\{task\}")
MESSAGES = {"reply": ("text",), "notify": ("text",), "ask_user": ("text", "least_disruptive", "recommendation")}


def _outside_code(text: str, fn) -> str:
    parts, last = [], 0
    for m in CODE.finditer(text):
        parts += [fn(text[last:m.start()]), m.group(0)]
        last = m.end()
    return "".join(parts) + fn(text[last:])


def has_action(text) -> bool:
    """Whether text outside code spans names a batch task action."""
    return bool(ACTION.search(CODE.sub("", str(text))))


def names_action(a) -> bool:
    """Whether a message action's user-facing fields (MESSAGES) name a batch task action."""
    return isinstance(a, dict) and any(has_action(a.get(f) or "") for f in MESSAGES.get(str(a.get("type")), ()))


def filled(text: str, actions: list, new_tasks: dict[int, int], what: str = "reply") -> str:
    """`text` with each `#ACTION<n>` replaced by the id of the task action n created; ValueError (naming the
    placeholder and the fix) when one cannot be filled or another template token is left."""
    bad: list[str] = []

    def fill(chunk: str) -> str:
        def one(m):
            n = int(m.group(1))
            if n in new_tasks:
                prefix = m.group(0)[:m.group(0).rfind("#")]
                return f"{prefix or 'task '}#{new_tasks[n]}"
            action = actions[n] if 0 <= n < len(actions) else None
            task_add = isinstance(action, dict) and action.get("type") == "task_add"
            bad.append(f"{m.group(0)}: " + ("its task_add was not applied this turn (its own note says why)"
                                            if task_add else "action %d is no task_add" % n))
            return m.group(0)
        return TOKEN.sub(lambda m: bad.append(f"{m.group(0)}: an unfilled template token") or m.group(0),
                         ACTION.sub(one, chunk))

    out = _outside_code(str(text), fill)
    if bad:
        raise ValueError(f"{what} rejected: it holds a placeholder that never became text:\n- " + "\n- ".join(bad)
                         + f"\nName the real id or link (a task_add that was applied has one), or drop it, and send the {what} again.")
    return out
