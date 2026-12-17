"""A `blocked` hand-off that asks nothing is not a decision for the coordinator.

`blocked` is for a question the user must answer. Two blocked hand-offs carry none, and would wake
the coordinator at high severity for nothing:
- no `question` and a `retry_when`: the run waits on a probe, so it is filed `waiting`;
- no `question` and a settled `outcome` (landed, kept, shelved, rejected) and no probe: there is
  nothing left to wait on, so it is filed `done`.
Either way the summary is never dropped: a queued ride-along `blocked_status` event of normal
severity carries it into the coordinator's next digest, which no turn starts for.
A hand-off with a question, or with neither a probe nor a settled outcome, stays `blocked`."""
from __future__ import annotations

import json
import time

from . import alerts

KIND = "blocked_status"
SETTLED = ("landed", "kept", "shelved", "rejected")


def refile(result: dict, review: bool = False) -> dict | None:
    """The `waiting` or `done` hand-off a question-less blocked one is filed as, else None. A blocked_reason
    counts as a question, and a review's settled outcome is never filed `done` (that reads as approval)."""
    if result.get("status") != "blocked" or str(result.get("question") or result.get("blocked_reason") or "").strip():
        return None
    if str(result.get("retry_when") or "").strip():
        return {**result, "status": "waiting"}
    if not review and str(result.get("outcome") or "").strip().lower() in SETTLED:
        return {**result, "status": "done"}
    return None


def note(db, task: dict, result: dict, now: float | None = None) -> None:
    """Queue the filed hand-off's summary for the coordinator's next digest (inside the caller's transaction)."""
    text = (f"#{task['id']} {task['title']}: handed off blocked with no question; filed {result['status']}. "
            f"Its summary: {str(result.get('summary') or '')[:1200]}")
    db.x("INSERT INTO events(ts,source,kind,severity,text,data,status,task) VALUES(?,?,?,?,?,?,?,?)",
         (time.time() if now is None else now, f"task:{task['id']}", KIND, "normal", text,
          json.dumps({alerts.RIDE_ALONG: True}), "queued", task["id"]))
