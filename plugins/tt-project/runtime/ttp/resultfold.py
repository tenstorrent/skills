"""A waiting task's own detached jobs hand in result rows without a worker run per row.

A `retry_when` probe of `ttp detach --check <job> --rows <file> --after <n>` passes on every new row in the
file. While every job it checks still runs, the daemon folds those rows instead: the new lines become one
`result` progress report for the task (they show in the progress file, count as the task's progress for the
no-progress and probe-stall checks, and a growing rows file keeps the wait's own-job progress, detach.last_progress),
the probe's answer is read as "not yet" and no worker is woken. The task wakes when a job ends or is gone, a
step failed, the jobs stall past the wait's limit, or a probe of another kind passes. A rows file already
folded (or at or below `--after`) is never folded again, and a changed probe starts counting again from its own
`--after`. Folding is model-free and starts no run, so the run cap and the no-progress spend stop are unchanged."""
from __future__ import annotations

from pathlib import Path

from . import detach, progress
from .db import deferral, load_result

KEY = "result_fold"   # kv: {task id: {"probe", "n"}} the rows already folded for a task's current probe
KEEP_LINES = 3
LINE_CHARS = 120


def _jobs_live(probe: str, root: Path) -> bool:
    """Whether the probe names at least one detached job and every one it names is recorded and still runs."""
    names = detach.check_args(probe).paths
    if not names:
        return False
    for name in names:
        rc = detach.resolve_check(name)
        rc = rc if rc.is_absolute() else root / rc
        if not detach.recorded(rc) or detach.state(rc)[0] not in ("running", "queued"):
            return False
    return True


def _still_waits_on(task: dict | None, probe) -> bool:
    """True when `task` still waits on `probe`: queued, with it as its start_when or its hand-off's retry_when."""
    return bool(task) and task["status"] == "queued" and probe == (
        deferral(task).get("when") or load_result(task["result"]).get("retry_when"))


def fold_own_rows(p, task: dict, probe: str, now: float) -> bool:
    """True when `probe`, which just passed, passed only on result rows of jobs that all still run: the rows
    past what was folded before are recorded as a progress report and the task is not woken."""
    c = detach.check_args(probe)
    if not c.rows or c.host or not _jobs_live(probe, p.root):
        return False
    rows, after = c.rows, c.after
    path = Path(rows) if Path(rows).is_absolute() else p.root / rows
    n = detach.count_rows(path) or 0
    seen = (p.db.kv(KEY) or {}).get(str(task["id"]))
    done = int(seen["n"]) if isinstance(seen, dict) and seen.get("probe") == probe else after
    if n <= after:
        return False   # not the rows that passed it: wake as any pass does
    if n > done:
        try:
            lines = path.read_text(errors="replace").splitlines()[done:n]
        except OSError:
            return False
        tail = " | ".join(ln.strip()[:LINE_CHARS] for ln in lines[-KEEP_LINES:])
        text = f"{n - done} new row{'s' if n - done != 1 else ''} in {rows} ({n} in all): {tail}"
        progress.append(p.state, progress.record("result", f"rows:{rows}", text,
                                                 env={"TTP_TASK": str(task["id"])}, now=now))
        state = {tid: v for tid, v in (p.db.kv(KEY) or {}).items()   # nor a task no longer waiting on that probe
                 if isinstance(v, dict) and _still_waits_on(p.db.task(int(tid)) if tid.isdigit() else None, v.get("probe"))}
        state[str(task["id"])] = {"probe": probe, "n": n}
        p.db.set_kv(KEY, state)
    return True
