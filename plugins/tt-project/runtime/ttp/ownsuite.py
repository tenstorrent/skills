"""A code task's own long pytest run: one must-act item once its detached job passes OWN_SUITE_S.

Model-free, from the tasks' detached-job registries (jobstop.task_jobs) only. A code task checks its
change through the pooled `ttp checks`, which queues, shares the host's cores and is judged by the
project; a suite it detaches itself holds the task's slot and its host for as long as it runs. The
item names the task, the job and its command, and asks the coordinator to steer the task to
`ttp checks` (task_update naming the key, or a noop saying why the run stays). Raised once per job.

Only a pytest command counts. A bench, a device or a profiling command (DEVICE) stays as it is, and so
does a command that already runs through `ttp checks`. Other task kinds are left alone."""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import jobstop, mustact, obligations

KIND = mustact.OWN_SUITE_KIND
OWN_SUITE_S = 1800.0
EVERY_S = 300.0
SUITE = re.compile(r"\bpytest\b|\bunittest\b")
DEVICE = re.compile(r"bench|tt-smi|devq|ttnn|tt[-_]metal|device|galaxy|\bvllm\b|\bserve\b|\bdemo\b|profil|tracy", re.I)
TEST_PATH = re.compile(r"\S*\btests?/\S*")
SELECTOR = re.compile(r"(?:\s-[km]\s*|\s--(?:keyword|markers)[\s=])(?:\"[^\"]*\"|'[^']*'|\S+)")
DEVICE_DIR = re.compile(r"(?:^|/)(?:ttnn|tt[-_]metal|devices?|galaxy|bench\w*|profil\w*)/", re.I)
POOLED = re.compile(r"\bttp\s+checks\b")
ACTIVE = ("running", "waiting", "blocked")


def command_of(job: dict) -> str:
    return str(job.get("command") or " ".join(map(str, job.get("argv") or [])))


def is_suite(command: str) -> bool:
    """Whether `command` is a pytest (or unittest) run a code task could send through `ttp checks`. A test file's
    name is no sign of a bench or device run, nor is a `-k` or `-m` expression (SELECTOR) that picks tests; a folder
    of a test path (DEVICE_DIR, e.g. tests/ttnn/) is."""
    run = SUITE.search(command)   # a selector counts only behind the test runner's name: `python -m tracy -m pytest` is no pick
    words = TEST_PATH.sub("", command[:run.end()] + SELECTOR.sub("", command[run.end():])) if run else command
    paths = TEST_PATH.findall(command)
    return bool(run) and not DEVICE.search(words) and not POOLED.search(command) \
        and not any(DEVICE_DIR.search(x) for x in paths)


def sweep(p, now: float | None = None) -> list[str]:
    """Raise one must-act item per live own-suite job of a code task older than OWN_SUITE_S. Returns the keys
    raised."""
    now = time.time() if now is None else now
    db = p.db
    out: list[str] = []
    for t in db.q(f"SELECT id, title FROM tasks WHERE kind='code' AND status IN ({','.join('?' * len(ACTIVE))}) "
                  "ORDER BY id", ACTIVE):
        for run_id, j in jobstop.task_jobs(p, t["id"], now):
            if (db.one("SELECT task FROM runs WHERE id=?", (run_id,)) or {"task": None})["task"] != t["id"]:
                continue   # a job a coordinator run launched for the task is not the task's own
            started = float(j.get("started") or 0)
            if (str(j.get("task")) != str(t["id"]) or j.get("status") != "running" or not started
                    or now - started < OWN_SUITE_S or not is_suite(command_of(j)) or not live(j)):
                continue
            name = str(j.get("name") or Path(j["rc"]).stem)
            key = f"own-suite-{t['id']}-{name}"
            text = (f"Code task #{t['id']} has run its own pytest job {name!r} for {int((now - started) // 60)} min: "
                    f"{command_of(j)[:200]}. Steer it to the pooled `ttp checks` (task_update naming {key}: run the "
                    "suite through `ttp checks`, stop this job by its own handle), or a noop whose `why` names "
                    f"{key} and why this run must stay.")
            data = {"must_act": {"key": key, "chat": "all", "tasks": [int(t["id"])], "kind": KIND,
                                 "rc": str(j["rc"])}}
            if obligations._raise(db, now, f"{KIND}:{t['id']}:{name}:{int(started)}", KIND, text, int(t["id"]), data):
                out.append(key)
    return out


def live(job: dict) -> bool:
    return bool(job.get("rc")) and jobstop.running(Path(job["rc"]))


def check_own_suites(daemon) -> None:
    """The daemon's periodic step, every EVERY_S, not while it settles after a sleep."""
    now = time.time()
    if now - getattr(daemon, "_own_suite_checked", 0.0) < EVERY_S or daemon.settling():
        return
    daemon._own_suite_checked = now
    from .daemon import log
    for key in sweep(daemon.p, now):
        log(daemon.p, f"{key}: a code task's own pytest run passed {int(OWN_SUITE_S // 60)} min; raised")
