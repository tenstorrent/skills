# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Placeholders in a coordinator reply or notify.

`#ACTION<n>` (also `task #ACTION<n>`) names the task the batch's action n (a task_add) created: it is
replaced by that task's id once the task_add was applied. A reply that cannot be filled, or that keeps
another unfilled template token (`<id>`, `%s`, `{task}`), is refused, so the coordinator fixes it in the same
turn instead of the user reading it. Text inside code spans or fences is quoted as written, never filled."""
from __future__ import annotations

import re

from . import links

CODE = links.CODE
ACTION = re.compile(r"(?i:\btask\s+)?#ACTION(\d+)\b")
TOKEN = re.compile(r"<id>|%s\b|\{task\}")


def _outside_code(text: str, fn) -> str:
    parts, last = [], 0
    for m in CODE.finditer(text):
        parts += [fn(text[last:m.start()]), m.group(0)]
        last = m.end()
    return "".join(parts) + fn(text[last:])


def filled(text: str, actions: list, new_tasks: dict[int, int | None], what: str = "reply") -> str:
    """`text` with each `#ACTION<n>` replaced by the id of the task action n created; ValueError (naming the
    placeholder and the fix) when one cannot be filled or another template token is left. A None id validates
    an accepted task_add before its id exists; the validation caller discards the returned text."""
    bad: list[str] = []

    def fill(chunk: str) -> str:
        def one(m):
            n = int(m.group(1))
            if n in new_tasks:
                return m.group(0) if new_tasks[n] is None else f"task #{new_tasks[n]}"
            action = actions[n] if 0 <= n < len(actions) else None
            task_add = isinstance(action, dict) and action.get("type") == "task_add"
            bad.append(f"{m.group(0)}: " + ("its task_add was not applied (it was rejected)"
                                            if task_add else "action %d is no task_add" % n))
            return m.group(0)
        return TOKEN.sub(lambda m: bad.append(f"{m.group(0)}: an unfilled template token") or m.group(0),
                         ACTION.sub(one, chunk))

    out = _outside_code(str(text), fill)
    if bad:
        raise ValueError(f"{what} rejected: it holds a placeholder that never became text:\n- " + "\n- ".join(bad)
                         + f"\nName the real id or link (a task_add that was applied has one), or drop it, and send the {what} again.")
    return out
