"""Reference links on what reaches the user from the daemon and from a worker's `ttp notify`.

Every message the daemon posts goes through DB.post, which runs `Hook.repair`: each PR, issue, ticket,
commit and task reference that can be linked is linked (links.link_repair), and the message is posted
whatever is left. What stays unlinked is logged (state/link-unresolved.jsonl) and counted in one line of
`ttp status` and `ttp doctor`, one entry per cause. A worker's notify is stricter: it is repaired, and
text with a reference that cannot be linked is refused with part of the coordinator's wording
(links.link_checked), so the worker fixes it and sends again."""
from __future__ import annotations

import json
import time
from pathlib import Path

LOG = "link-unresolved.jsonl"
WINDOW_S = 24 * 3600
LOG_MAX = 256 * 1024
# The fix for each cause, keyed by a phrase of the line links.problems() writes for it.
CAUSES = (("links.jira_base", "tickets", "set links.jira_base to the ticket tracker's address"),
          ("names no configured repo", "repos", "name the repo in links.repos"),
          ("name its repo", "repos", "write the repo with the number ('owner/repo PR N') or set links.repo"),
          ("repo is unknown", "repos", "set links.repo"),
          ("no task, run or message", "ids", "write a task as 'task #N' or name the repo of a PR or issue"))


def cause(problem: str) -> tuple[str, str]:
    for needle, name, fix in CAUSES:
        if needle in problem:
            return name, fix
    return "other", "name the repo or drop the reference"


class Hook:
    """What DB.post runs on a message to the user: repair it, then record what stayed unlinked."""

    def __init__(self, p):
        self.p = p

    def repair(self, text: str) -> tuple[str, list[str]]:
        from . import links
        try:
            return links.link_repair(self.p, text)
        except Exception:   # a linker fault must never lose a message
            return text, []

    def record(self, mid: int, kind: str, unresolved: list[str]) -> None:
        if not unresolved:
            return
        path = self.p.state / LOG
        try:
            now = time.time()
            if path.exists() and path.stat().st_size > LOG_MAX:
                keep = [x for x in _read(path) if x.get("ts", 0) > now - WINDOW_S]
                path.write_text("".join(json.dumps(x) + "\n" for x in keep))
            with path.open("a") as f:
                for line in unresolved:
                    f.write(json.dumps({"ts": now, "msg": mid, "kind": kind, "ref": line}) + "\n")
        except OSError:
            pass   # the count is a hint; the message is already posted


def _read(path: Path) -> list[dict]:
    out = []
    try:
        for raw in path.read_text().splitlines():
            try:
                out.append(json.loads(raw))
            except ValueError:
                continue
    except OSError:
        pass
    return [x for x in out if isinstance(x, dict)]


def line(p, now: float | None = None) -> str:
    """One status line: the references posted without a link in the last 24 h, per cause with its fix
    ('' when there are none)."""
    now = now if now is not None else time.time()
    rows = [x for x in _read(p.state / LOG) if x.get("ts", 0) > now - WINDOW_S]
    if not rows:
        return ""
    causes: dict[str, list] = {}
    for x in rows:
        name, fix = cause(str(x.get("ref") or ""))
        causes.setdefault(name, [fix, set(), 0])
        causes[name][1].add(x.get("msg"))
        causes[name][2] += 1
    parts = [f"{n} {name} in {len(msgs)} message{'s' if len(msgs) != 1 else ''}: {fix}"
             for name, (fix, msgs, n) in sorted(causes.items())]
    return ("reference links: posted as written with no link in the last 24 h (the message was sent anyway): "
            + "; ".join(parts))
