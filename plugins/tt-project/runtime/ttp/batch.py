# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The push queue's batch process, `ttp push --batch <marker>`. It calls no model.

The daemon writes a marker naming the reviewed changes to push (entries: a branch and its reviewed
head), takes the batch's run lock and starts this process, which inherits the lock. The process
replays the entries in order onto the target's tip in a worktree of its own (`worktrees/push`) and
settles the conflicts that need no judgment: version lines, both sides adding different lines at
one spot, and both sides changing different lines that git calls a conflict only because they are
adjacent. The marker counts the entries that conflicted, were settled and were sent back. It bumps the version once for all entries, runs the push checks once on the result and
pushes it without force. It always runs them itself; it skips only a check a batch recorded passing on the
same tree, command and environment (pushpass), one carried from another tip, or a task's own full `ttp checks`
pass of the push checks on the same change (pushpass.task_carriable) where the patch is unchanged and nothing the
check covers moved besides the batch's version bump (_task_carried). When the checks fail, a binary search over prefixes finds the first failing
entry, and the passing prefix is pushed. A failed check is judged as `ttp checks` judges one
(gatejudge): its failing pytest ids not yet judged at that head are rerun once there, those failing
again on the tip alone (the base, this host) up to TIP_RERUNS times; a base result saved for the tip
counts without a rerun, and a quarantined test the batch does not touch is excused at once. A check
none of whose failing tests is new (flaky: passed on the rerun, then quarantined; pre-existing: failed
on the tip too; quarantined) passes, recorded and reported once, and the batch goes on. The search
probes each prefix with only the new failing tests, then checks the prefix those passed in full once
before it is pushed. The outcome goes into the marker per entry; the daemon applies it to the reviews.

After the push it moves `delivery.fast_forward_also` and pushes the same commit to
`delivery.mirror_remotes`, fast-forward only; neither undoes the push. Then the process lets go of the push lock and of its `push:run-<id>` lock (automatic
upgrades wait only for that one). It then runs `delivery.after_push` (a deploy) at the pushed commit,
under a lock of its own, `after_push:run-<id>`. A marker that has an outcome but whose after_push did
not finish is resumed: only the after_push step runs. Before `git push` the marker records what the push
lands (`pushing`), so a process that dies between the push and its outcome (a reboot) is settled as
pushed once its head is found on the branch, never pushed twice (pushq.finalize).

While a device broker announces a power cycle of this host (cyclenotice.py), after_push does not start:
the marker (or an ordinary push's receipt) records `after_held`, and the daemon runs it once the notice
is gone, spending no resume. An ordinary push's after_push that a reboot cut short is run once more after
the boot, like a batch's (pushq.tend_receipts)."""
from __future__ import annotations

import ast
import difflib
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
import traceback
from collections import Counter, deque
from pathlib import Path

from . import (checkcap, checkdirs, checklane, checkspill, cleantree, conflictfix, cyclenotice, envfault, gatejudge, landmark, leakfile, locks, push, pushpass, runner, scopehold,
               setupfault, syntaxfault, testslots, workerloss, urgent,
               sharedchecks, slowtests, suitecost, testcover, testpick, verdictcarry, worktree)
from .project import Project, command_env, durable_write, write_json
from . import ghroute, gatetime, gitmemo, hoststate, outscan
from .util import read_dict
from .liveness import pid_alive

WORKTREE = "push"             # the batch's own checkout under the project's worktrees (never t<id>)
AFTER_PUSH = "after_push-"    # + batch id: the temporary checkout after_push runs in
OWN_TREE = "--"               # <tree>--<batch id>: a batch's own checkout while another batch holds <tree>
DEFAULT_AFTER_PUSH_TIMEOUT_S = 1800
STALE = "(stale plugin version)"   # the `cmd` of a check failure that is push.stale_versions
SETTLED_WORDS = {"version": "version lines", "added": "lines both sides added",
                 "hunks": "changes of different lines", "taken_in": "a change the other side holds",
                 "imports": "names both sides import", "release": "release notes both sides wrote",
                 "cells": "different cells of a table row",
                 "counters": "a test's size cap both sides raised",
                 "union": "lines both sides added to a shared doc (delivery.mechanical_merge_paths)"}
RELEASE_KINDS = {"version", "release"}   # settlements in the shared release files only (release_kind)
MERGED_KINDS = {"added", "hunks", "imports", "cells", "counters", "union"}   # settlements that keep both sides' changes: kept only when the checks pass
# delivery.mechanical_merge_paths default: shared docs and changesets, whose conflicts settle_union
# settles by keeping the lines both sides added (fnmatch on the repo path, so `*` also crosses `/`).
MECHANICAL_PATHS = ("docs/*.md", "*/docs/*.md", "*README.md", "*CHANGELOG.md", "*.changeset/*.md")
REPLAYED = "Ttp-Replayed-From"     # trailer of a commit the batch settled: the entry commit it replays
# sequence.editor of a rebase that leaves out an entry's commits already on the target (Batch._landed):
# drops each todo `pick` whose commit one of the shas before the todo file's path starts with
DROP_TODO = ("import sys\nf, drop = sys.argv[-1], sys.argv[1:-1]\nkeep = [ln for ln in open(f).readlines() "
             "if not (ln.split()[:1] in (['pick'], ['p']) and len(ln.split()) > 1 and len(ln.split()[1]) >= 7 "
             "and any(d.startswith(ln.split()[1]) for d in drop))]\nopen(f, 'w').writelines(keep)\n")
# that rebase's own settings, whatever the user's: no todo reordering, no check of the dropped lines,
# and no other branch moved along (rebase.updateRefs would move a task branch the replay passes)
DROP_CONFIG = ("-c", "rebase.autoSquash=false", "-c", "rebase.missingCommitsCheck=ignore", "-c", "rebase.updateRefs=false")
RESCUES = 6                        # checks per batch of the entries after a blamed one, replayed without it (one per blamed entry)
SUSPECTS = 8                       # entries a failed full head's new failing tests point at, each probed alone (_culprits)
NO_TESTS = 5                       # pytest's exit status when nothing was selected: a cap probe of a check without cap tests
RERUN_S = 600.0                    # delivery.push_rerun_s: the time limit of one rerun of a failed check's failing tests
YIELD_GRACE_S = 300.0              # delivery.push_yield_grace_s: an urgent approval stops a batch only if approved this soon after its checks began
YIELD_WAIT_S = 900.0               # delivery.push_yield_wait_s: an urgent approval waits for a search whose verdict is expected this soon
YIELD_RESTARTS = 0                 # delivery.push_yield_restarts: searches one set of approvals may stop for urgent ones (0: none, they join the next check)
RERUN_IDS = 10                     # a check failing more tests than this is not rerun: that is no flake
TIP_IDS = 100                      # ...but up to this many still rerun on the tip alone: those it fails are its own (_tip_ids)
TIP_RERUNS = 3                     # reruns on the tip alone of a blamed failure's failing tests: one failing clears the entry
TIP_RESEARCH = 3                   # searches run again in one round once the tip alone fails more tests (_research)
GIT_ERROR_TAIL = 3                 # lines of git stderr quoted in a batch error
PUSH_ERROR_TAIL = 5                # lines of push stderr quoted in a refusal or detail
ENTRY_CHECK_S = 300.0              # the time limit of one delivery.push_entry_checks command on one entry (_entry_check)
HARD_TESTS = r"leak"               # delivery.push_hard_tests: failing test ids never excused as the tip's own (the leak scan)
HOST_FAULTS = (envfault.Fault, workerloss.Infra, syntaxfault.Infra, setupfault.Infra)   # the host's, never an entry's
CARRY_TRIES = 5                    # recorded passes of one check on other tips tried for a carry (verdictcarry)
OVER = re.compile(r"^E\s+assert (\d[\d_]*) <= (\d[\d_]*)\s*$")   # pytest's size-over-cap line
SECTION = re.compile(r"^_{3,} (\S.*?) _{3,}$")                     # pytest's per-test failure header
OVER_KEPT = 10                     # overshoot lines a check's tail keeps from its whole output
TOP_DEF = re.compile(r"^(?:async[ \t]+def|def|class)[ \t]+([A-Za-z_]\w*)", re.M)
LEAD_KEY = re.compile(r"""["']?([A-Za-z_][\w.-]*)["']?[ \t]*[:=](?![=/])""")   # `"key":`, `key =`, `key:`
TOP_START = re.compile(r"(?:@|(?:async[ \t]+)?def[ \t]|class[ \t])")
EXIT = {"pushed": 0, "landed": 0, "nothing": 0, "busy": push.BUSY, "env_fault": push.BUSY, "no_login": push.BUSY,
        "moved": push.KEPT_MOVING,
        "worker_loss": push.BUSY, "script_torn": push.BUSY, "setup_fault": push.BUSY, "rejected": push.REJECTED, "refused": push.REFUSED, "tip_failed": push.CHECKS_FAILED,
        "yielded": 0, "stopped": push.BUSY}
STOP_SUFFIX = ".stop"              # beside a batch's marker: a stop request (`ttp push --stop-batch`, push.stop_batch)
STOP_SIGNAL = signal.SIGUSR1       # what push.stop_batch sends a batch whose marker names it (stop_signal)
_STOP = {"file": None, "wait": 0, "pushing": False}   # this process's batch: its request file, inside a stoppable wait, in its git push


class Stopped(BaseException):
    """A stop request (`ttp push --stop-batch`) reached a safe point of this batch. A BaseException, so no
    step's `except Exception` takes it for its own failure."""


def stop_request(marker: Path) -> dict | None:
    """The stop request beside `marker` ({why, by, at}), or None."""
    try:
        r = read_dict(Path(marker).with_suffix(STOP_SUFFIX))
    except Exception:
        return None
    return r if isinstance(r, dict) and r else None


def _honour_stop() -> None:
    """A safe point: raise Stopped when this batch has a stop request, unless its git push began."""
    if _STOP["file"] is not None and not _STOP["pushing"] and (r := stop_request(_STOP["file"])):
        raise Stopped(str(r.get("why") or "stopped by request"))


def _on_stop(_sig, _frame) -> None:
    """STOP_SIGNAL: inside a stoppable wait (a check's run), stop now; anywhere else the next safe point
    does, so no marker write or git step is cut in half."""
    if _STOP["wait"]:
        _honour_stop()


def say(msg: str) -> None:
    try:
        print(f"ttp push: {msg}", flush=True)
    except (OSError, ValueError):   # the log went away; the marker still gets the outcome
        pass


def tip_fix_check(m: dict, checks: list) -> list:
    """`checks` plus, for the lone tip fix (pushq.start's marker "tip_fix"), one check running the
    failing tip's test ids by name: the smoke suite may leave them out, so the fix is checked against
    the tests it fixes. It runs like the failing check (its pytest command, host and env), unscoped."""
    tf = m.get("tip_fix") if isinstance(m.get("tip_fix"), dict) else {}
    ids = [str(i) for i in tf.get("ids") or [] if str(i).strip()] if isinstance(tf.get("ids"), list) else []
    if not ids:
        return list(checks)
    like = next((c for c in checks if str(c) == str(tf.get("cmd") or "")), None) or \
        next((c for c in checks if re.search(r"\bpytest\b", str(c))), None)
    words = shlex.split(str(like)) if like is not None else []
    at = next((n for n, w in enumerate(words) if w == "pytest" or w.endswith("/pytest")), None)
    lead = words[:at + 1] if at is not None else ["python3", "-m", "pytest"]
    c = push.Check(shlex.join([*lead, "-q", *ids]))
    if isinstance(like, push.Check):
        c.__dict__.update({k: v for k, v in like.__dict__.items() if k not in ("if_exists", "if_changed")})
    return [*checks, c]


def _git(cwd: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """git with its output captured. No editor opens (a rebase continues with the message it has),
    and no recorded resolution (rerere) settles a conflict behind the resolver's back."""
    return gitmemo.run(["git", "-C", str(cwd), "-c", "rerere.enabled=false", *args], text=True,
                       capture_output=True, env={**os.environ, "GIT_EDITOR": "true", **(env or {})},
                       timeout=None)


def _setting(d: dict, key: str, default: float) -> float:
    """A non-negative number from the delivery settings `d`; `default` when unset or unreadable."""
    try:
        return max(0.0, float(d.get(key, default)))
    except (TypeError, ValueError):
        return default


def _last(text: str, n: int = push.LOG_TAIL) -> str:
    return "\n".join((text or "").strip().splitlines()[-n:])


def _safe(bid: str) -> str:
    return bid if re.fullmatch(r"[A-Za-z0-9._-]{1,120}", bid) else push._slug(bid)


# Locks ----------------------------------------------------------------------------------------------

class _Fd:
    """A lock inherited from the launcher as a bare descriptor; closing it lets go."""

    def __init__(self, fd: int):
        self.fd = fd

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


LOCK_FD_ENV = "TTP_BATCH_LOCK_FD"


def _inherited(path: Path) -> int | None:
    """The descriptor the launcher passed down on `path` (named in TTP_BATCH_LOCK_FD), or None. Only
    that descriptor counts: another one open on the same file (e.g. a caller's own lock when this runs
    in-process) is never taken or closed."""
    try:
        fd = int(os.environ.get(LOCK_FD_ENV, ""))
        st, fst = path.stat(), os.fstat(fd)
    except (OSError, ValueError):
        return None
    return fd if (fst.st_dev, fst.st_ino) == (st.st_dev, st.st_ino) else None


def _hold(path: Path, holder: str):
    """`path`'s lock, held: the one the launcher passed down, else taken now. None when another
    process holds it."""
    fd = _inherited(path)
    if fd is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)   # a no-op when the launcher locked it already
            return _Fd(fd)
        except OSError:
            return None
    return locks.try_take([path], holder, "ttp push --batch")


def _forget(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _after_lock(p: Project, bid: str) -> Path:
    """The lock of a batch's after_push. Its name does not start with `push:`, so automatic upgrades
    (release.live_pushes) and `ttp push --free` do not wait for a deploy."""
    return p.state / "locks" / f"after_push:run-{_safe(bid)}.0.lock"


DEPLOY_POLL_S = 2.0   # how often a batch's after_push waiting for an earlier deploy looks again


def _deploy_lock(p: Project) -> Path:
    """The lock every batch's after_push takes while it deploys: deploys run one at a time, while the
    next batch already merges and checks (pushq.due waits only for the last batch's push phase)."""
    return p.state / "locks" / "after_push:deploy.0.lock"


def _deploy(p: Project, marker: Path, m: dict, poll_s: float | None = None) -> dict:
    """after_push (step 12) once no other batch deploys. A batch waiting for that names itself in the
    deploy lock's `.next` file; an older waiter that finds a newer batch named there skips its own
    deploy, as the newer one's pushed commit (a fast-forward of it) deploys its push too."""
    if m.get("outcome") != "pushed" or not m.get("pushed_sha"):
        return after_push(p, marker, m)
    bid = str(m.get("id") or marker.stem)
    path = _deploy_lock(p)
    nxt = path.with_suffix(".next")
    me = {"id": bid, "started": float(m.get("started") or 0), "sha": str(m["pushed_sha"])}
    waited, t0 = False, time.monotonic()

    def newer() -> dict | None:
        cur = read_dict(nxt)
        if cur.get("id") and cur["id"] != bid and float(cur.get("started") or 0) > me["started"]:
            return cur
        if cur.get("id") != bid and waited:   # absent or older: name this batch (a race converges here)
            write_json(nxt, me)
        return None

    while (lock := locks.try_take([path], f"after_push of push batch {bid}", "ttp push --batch")) is None:
        if cur := newer():
            say(f"after_push skipped: batch {cur['id']}'s deploy of {str(cur.get('sha'))[:10]} includes this push")
            return {"status": "skipped", "reason": f"superseded by batch {cur['id']}'s deploy", "ended": time.time()}
        if not waited:
            waited = True
            newer()
            say("after_push waits for an earlier batch's deploy (one deploy at a time)")
        time.sleep(DEPLOY_POLL_S if poll_s is None else poll_s)
    try:
        if waited:
            say(f"after_push waited {time.monotonic() - t0:.0f} s for an earlier deploy")
            if cur := newer():
                say(f"after_push skipped: batch {cur['id']}'s deploy of {str(cur.get('sha'))[:10]} includes this push")
                return {"status": "skipped", "reason": f"superseded by batch {cur['id']}'s deploy", "ended": time.time()}
            if read_dict(nxt).get("id") == bid:
                _forget(nxt)
        return after_push(p, marker, m)
    finally:
        lock.close()


# Commands and worktrees ------------------------------------------------------------------------------

KILL_GRACE_S = 5.0                 # how long an ended command gets after TERM, and again after KILL
REAP_S = 10.0                      # how long a stopped command, and its output reader, are waited for
PS_S = 10.0                        # the time limit of the `ps` that lists a check's processes (_kill_check_tree)
GONE_POLL_S = 0.1                  # how often _kill_check_tree looks whether TERM ended a check's processes


def _kill(proc: subprocess.Popen) -> None:
    """End `proc`'s process group: TERM, a short grace, then KILL whatever is left."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass


def _kill_check_tree(proc: subprocess.Popen) -> None:
    """End `proc` and every process below it (a check run in this process's group: its pytest and
    workers; its children, theirs and so on, from `ps`: none more where it cannot run), by pid: TERM,
    a short grace, then KILL whatever is left."""
    kids: dict[int, list[int]] = {}
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=PS_S).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        try:
            c, parent = map(int, line.split())
        except ValueError:
            continue
        kids.setdefault(parent, []).append(c)
    pids, todo = [proc.pid], [proc.pid]
    while todo:
        for c in kids.get(todo.pop(), []):
            if c not in pids[1:]:
                pids.append(c)
                todo.append(c)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        try:
            proc.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            pass
        deadline = time.monotonic() + KILL_GRACE_S
        while sig == signal.SIGTERM and time.monotonic() < deadline and any(pid_alive(x) for x in pids[1:]):
            time.sleep(GONE_POLL_S)


def _here(cmd):
    """The check `cmd` stands for here: a spilled one's local original (checkspill: `was`), judged and
    rerun as that original is; any other check itself (one with its own host keeps it)."""
    return getattr(cmd, "was", cmd) if getattr(cmd, "spilled", False) else cmd


def rerun_ids(cmd, rc: int | None, tail: str, cap: int = RERUN_IDS) -> tuple[list[str], str]:
    """The failing pytest ids of a failed check to rerun, and when there are none, why (a batch log
    reason): the check is not one plain local pytest run whose reruns load the select plugin
    (pushpass.rerunnable; a spilled check: its local original, _here), it did not exit 1 (tests failed;
    `rc` None: not known) or pytest stopped early (-x, --maxfail, an interrupt: sharedchecks.stopped_early,
    so later tests never ran), its list of failing ids is incomplete (sharedchecks.failing_ids) or it
    names more than `cap`."""
    cmd = _here(cmd)
    if cmd == STALE:
        return [], "the plugin version is stale"
    if push.remote_host(cmd):
        return [], "it runs on a remote check host"
    if not push.one_pytest_run(cmd):
        return [], "it is not one pytest run"
    word = pushpass.own_env(cmd, pushpass.RERUN_OWN_ENV)
    if word:
        return [], f"it sets {word} itself, which drops the select plugin a rerun loads"
    if rc not in (1, None):
        return [], f"it exited {rc}, not 1 (tests failed)"
    if sharedchecks.stopped_early(tail, True):
        return [], "pytest stopped early (-x, --maxfail or an interrupt), so later tests never ran"
    ids, complete = sharedchecks.failing_ids(tail, True)
    if not ids:
        return [], "its output names no failing test"
    if not complete:
        return [], "its output does not list every failing test"
    if len(ids) > cap:
        return [], f"it names {len(ids)} failing tests, over the cap of {cap}"
    return ids, ""


def _check_argv(cmd, wt: Path, env: dict) -> list[str]:
    """How a batch check runs with `env`, the environment it is given: push.check_argv on that env at a
    low CPU and IO priority (testslots.low_priority), as `ttp push` (push._run_one) and `ttp checks` run theirs."""
    return testslots.low_priority(push.check_argv(cmd, wt, env))


def _stream(cmd: str | list[str], cwd: Path, env: dict | None = None, timeout: float | None = None,
            group: bool = False, pass_fds: tuple = (), collect: workerloss.Collector | None = None,
            urgent_mark: bool = False) -> tuple[int | None, str, bool]:
    """Run `cmd` (a shell string, or an argv run without a shell), copying its output into this
    process's output (the batch log): (exit code, the last lines of its output, whether it ran out of time and was killed). `group` starts it in a
    process group of its own, which a timeout kills whole. The tail starts with up to OVER_KEPT
    pytest `assert <size> <= <cap>` lines where the size is over, each naming its test, from
    anywhere in the output: a prompt size cap's measured overshoot (conflictfix.cap_failure). `collect`
    gets every line (workerloss.Collector). A check gating the push branch (env TTP_PUSH_MODE `target`)
    runs under a landing mark this process holds until it ends, as push._run_one's do (landmark.py); no
    other command inherits one. `urgent_mark` labels it urgent (Batch._urgent_mark): its `ttp lock`
    waiters then keep the urgent rank a batch's checks have no TTP_TASK to give them."""
    sys.stdout.flush()
    sys.stderr.flush()
    mark = landmark.hold(urgent=urgent_mark) if env and env.get("TTP_PUSH_MODE") == "target" else None
    if env is not None or landmark.ENV in os.environ:
        env = {**{k: v for k, v in (os.environ if env is None else env).items() if k != landmark.ENV},
               **({landmark.ENV: str(mark.path)} if mark else {})}
    try:
        return _streamed(cmd, cwd, env, timeout, group, pass_fds, collect)
    finally:
        if mark:
            mark.close()


def _streamed(cmd, cwd: Path, env: dict | None, timeout: float | None, group: bool, pass_fds: tuple,
              collect: workerloss.Collector | None) -> tuple[int | None, str, bool]:
    guard = hoststate.Guard(env, tokens=[cwd], argv=cmd) if env and env.get(hoststate.MARKER) else None   # a check: compare the host after
    proc = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=group, pass_fds=pass_fds)
    tail: deque[str] = deque(maxlen=push.LOG_TAIL)
    over: list[str] = []
    section = [""]

    def pump() -> None:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode(errors="replace")
            tail.append(line.rstrip("\n"))
            if collect is not None:
                collect.feed(line)
            if (sm := SECTION.match(line.strip())):
                section[0] = sm.group(1).split()[0]
            elif (om := OVER.match(line.rstrip())) and len(over) < OVER_KEPT \
                    and int(om.group(1).replace("_", "")) > int(om.group(2).replace("_", "")):
                over.append(f"E       assert {om.group(1)} <= {om.group(2)}" + (f"  (in {section[0]})" if section[0] else ""))
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except (OSError, ValueError):
                pass

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        _STOP["wait"] += 1   # a stop request (_on_stop) ends the run from here on
        try:
            _honour_stop()
            proc.wait(timeout=timeout)
        finally:
            _STOP["wait"] -= 1
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill(proc)
    except BaseException as e:   # stopped: the command ends with it, and a change it made is still put back
        _kill(proc) if group else _kill_check_tree(proc) if isinstance(e, Stopped) else proc.kill()
        try:
            proc.wait(timeout=REAP_S)
        except BaseException:
            pass
        if guard is not None:
            guard.stopped(lambda line: print(line, flush=True))
        raise
    reader.join(timeout=REAP_S)  # a child that left the group may keep the pipe open; do not wait on it
    rc = proc.returncode
    if guard is not None:
        changed, said = guard.end()
        for line in said:
            tail.append(line)
            print(line, flush=True)
        rc = 1 if changed and rc == 0 else rc
    return rc, "\n".join([*over, *tail]), timed_out


def _remove_worktree(repo: Path, wt: Path) -> None:
    if wt.exists() and _git(repo, "worktree", "remove", "--force", "--force", str(wt)).returncode != 0:
        shutil.rmtree(wt, ignore_errors=True)
    _git(repo, "worktree", "prune")


def _remove_scratch(repo: Path, wt: Path) -> None:
    """Remove an after_push checkout: a scratch clone (cleantree.clone), or a worktree an older version
    registered in `repo`."""
    if (wt / ".git").is_file():
        _remove_worktree(repo, wt)
    else:
        shutil.rmtree(wt, ignore_errors=True)


def _rebasing(wt: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD"):
        path = _git(wt, "rev-parse", "--git-path", name).stdout.strip()
        if path and (Path(path) if os.path.isabs(path) else wt / path).exists():
            return True
    return False


def _tree_lock(p: Project, wt: Path) -> Path:
    """The lock a batch holds on the worktree `wt` while it checks out, cleans and checks there."""
    return p.state / "locks" / f"worktree:{wt.name}.0.lock"


def _sweep_own_trees(p: Project, repo: Path) -> None:
    """Remove the own trees (OWN_TREE) that a killed batch left behind (their lock is free)."""
    try:
        dirs = sorted(p.worktrees.glob(f"{WORKTREE}*{OWN_TREE}*"))
    except OSError:
        return
    for wt in dirs:
        path = _tree_lock(p, wt)
        if (f := locks.try_take([path], "push batch sweep", "ttp push --batch")) is None:
            continue
        try:
            _remove_worktree(repo, wt)
            _forget(path)
        finally:
            f.close()


def _sweep_after_push(p: Project, repo: Path) -> None:
    """Remove the after_push checkouts that a killed deploy left behind (their lock is free)."""
    try:
        dirs = sorted(p.worktrees.glob(f"{AFTER_PUSH}*"))
    except OSError:
        return
    for wt in dirs:
        if locks.any_free([_after_lock(p, wt.name[len(AFTER_PUSH):])]):
            _remove_scratch(repo, wt)


# Conflicts that need no judgment ---------------------------------------------------------------------

STAGE_BASE, STAGE_OURS, STAGE_THEIRS = 1, 2, 3   # a conflicted path's index stages (`git show :<stage>:<path>`)
MERGE_FILE_MAX = 127               # git merge-file's exit status: its conflict count up to this; above it, an error
GIT_MARKER = 7                     # git's own conflict marker size (merge3)
TAG_BYTES = 8                      # random bytes in merge3's conflict marker tag

def merge3(ours: str, base: str, theirs: str, py: bool = False, taken_in: bool = False,
           hunks: bool = False, kinds: set | None = None, superseded: bool = False,
           near: bool = False, imports: bool = False, cells: bool = False,
           counters: bool = False) -> str | None:
    """git's three-way merge of the texts, where each conflict in which both sides only added lines
    at one spot (an empty base section) keeps both: ours first, then theirs (in Python, see _seam).
    With `taken_in`, a conflict whose change on our side theirs already holds (_taken_in) takes
    theirs. With `hunks`, a conflict where the two sides changed different lines of the base section
    (git calls adjacent changes a conflict) takes both changes (_hunks). With `superseded`, a conflict
    whose change on our side theirs already makes, comments and spacing aside, takes theirs
    (_superseded). With `near`, both sides' added lines are not kept (by the added or hunks rule)
    when one nearly repeats the other (_near). With `imports`, a Python conflict made only of import
    statements keeps every name each side imports (_imports). With `cells`, a conflict of Markdown
    table rows where the two sides changed different cells takes both (_merge_cells). With `counters`, a
    conflict of lines where both sides only raised numbers and added comment parts adds both raises
    (_merge_counters). None when any other conflict
    remains, or when keeping both could be wrong (_clash). `kinds` collects how each conflict was
    settled ("added", "taken_in", "hunks", "cells"). The conflict markers carry a random tag, so file content
    never passes for one; a hunk whose base-to-end part holds more than one separator line is not read.
    git ends every side of a conflict at the end of the file with a newline; the result ends as the
    sides had it (the side that changed it from the base wins)."""
    tag = secrets.token_hex(TAG_BYTES)
    # built, not spelled out: a literal marker line would make this file read as a conflicted one
    start, mid, end = (f"{c * GIT_MARKER} {side}-{tag}" for c, side in (("<", "ours"), ("|", "base"), (">", "theirs")))
    sep = "=" * GIT_MARKER
    with tempfile.TemporaryDirectory() as d:
        paths = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = Path(d) / name
            path.write_bytes(text.encode())
            paths.append(str(path))
        r = subprocess.run(["git", "merge-file", "-p", "--diff3", "-L", f"ours-{tag}", "-L", f"base-{tag}",
                            "-L", f"theirs-{tag}", *paths], capture_output=True)
    if not 0 <= r.returncode < MERGE_FILE_MAX:     # an error, or too many conflicts to count
        return None
    out = r.stdout.decode(errors="replace")
    if r.returncode == 0:
        return out
    lines, res, i, at_end = out.splitlines(keepends=True), [], 0, False
    no_comments: dict | None = None     # built on the first conflict that needs it (_py_code)
    while i < len(lines):
        if lines[i].rstrip("\r\n") != start:
            res.append(lines[i])
            i += 1
            continue
        j, mine = i + 1, []
        while j < len(lines) and lines[j].rstrip("\r\n") != mid:
            mine.append(lines[j])
            j += 1
        j, old = j + 1, []
        while j < len(lines) and lines[j].rstrip("\r\n") != sep:
            old.append(lines[j])
            j += 1
        if old and not (taken_in or hunks or superseded or imports or cells or counters):
            return None                 # the base section is not empty: a real conflict
        j, theirs_lines = j + 1, []
        while j < len(lines) and lines[j].rstrip("\r\n") != end:
            if lines[j].rstrip("\r\n") == sep:
                return None             # ambiguous: content that looks like the separator
            theirs_lines.append(lines[j])
            j += 1
        if j >= len(lines):
            return None
        if superseded and py and no_comments is None:
            no_comments = _py_code((ours, base, theirs))
        if taken_in and _taken_in(mine, old, theirs_lines):
            res += theirs_lines
            how = "taken_in"
        elif superseded and _superseded(mine, old, theirs_lines, py, no_comments):
            res += theirs_lines
            how = "superseded"
        elif not old and not _clash(mine, theirs_lines, py) and not (near and _near(mine, theirs_lines, py)):
            res += _seam(mine, theirs_lines) if py else mine + theirs_lines
            how = "added"
        elif old and hunks and (both := _hunks(mine, old, theirs_lines, py, near)) is not None:
            res += both
            how = "hunks"
        elif old and imports and py and (both := _imports(mine, old, theirs_lines)) is not None:
            res += both
            how = "imports"
        elif old and cells and (both := _merge_cells(mine, old, theirs_lines)) is not None:
            res += both
            how = "cells"
        elif old and counters and (both := _merge_counters(mine, old, theirs_lines)) is not None:
            res += both
            how = "counters"
        else:                           # a real conflict
            return None
        if kinds is not None:
            kinds.add(how)
        at_end, i = j == len(lines) - 1, j + 1
    merged = "".join(res)
    nl = [t.endswith("\n") for t in (ours, base, theirs)]
    eol = lines[-1][len(lines[-1].rstrip("\r\n")):]     # the newline git ends its lines with
    if at_end and not (nl[2] if nl[0] == nl[1] else nl[0]) and eol and merged.endswith(eol):
        merged = merged[:-len(eol)]
    return merged


def _hunks(mine: list[str], old: list[str], theirs: list[str], py: bool, near: bool = False) -> list[str] | None:
    """Both sides' changes of the `old` lines of one conflict, when they touch different lines: each
    side's edits (line diff against old) share no old line, and neither inserts lines inside an edit
    of the other or where the other inserts too (the order would be a guess). An insertion at the
    edge of the other's edit goes before or after it (_edge_ok), every line of both sides as written:
    a block added next to a line the other side changed no longer sends an approval back. None on an
    overlap, or when the lines the two sides added share one (_meaningful_lines: the result would hold it twice),
    or with `near`, when one nearly repeats the other (_near)."""
    def edits(side: list[str]) -> list[tuple[int, int, list[str]]]:
        sm = difflib.SequenceMatcher(None, old, side, autojunk=False)
        return [(i1, i2, side[j1:j2]) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]
    a, b = edits(mine), edits(theirs)
    if not a or not b:
        return None
    for i1, i2, x in a:
        for j1, j2, y in b:
            if i1 < j2 and j1 < i2:                     # both changed an old line
                return None
            if (i1 == i2 and not _edge_ok(i1, x, j1, j2, y, old)) or (j1 == j2 and not _edge_ok(j1, y, i1, i2, x, old)):
                return None                             # an insertion where the other edits
    new_a, new_b = [x for *_, new in a for x in new], [x for *_, new in b for x in new]
    if _meaningful_lines(new_a, py) & _meaningful_lines(new_b, py) or near and _near(new_a, new_b, py):
        return None
    out, pos = [], 0
    for i1, i2, new in sorted(a + b, key=lambda e: e[:2]):
        out += old[pos:i1] + new
        pos = i2
    return out + old[pos:]


_CELL_SEP = re.compile(r"(?<!\\)\|")   # a Markdown table's cell separator: a `|` not escaped as `\|`


def _merge_cells(mine: list[str], old: list[str], theirs: list[str]) -> list[str] | None:
    """Both sides' changes of one conflict's Markdown table rows, when they changed different cells:
    the same rows on each side (same count, each a `|`-delimited row with as many cells as its old
    row), and no cell both sides changed to different text. A row only one side changed is taken
    from it. None otherwise: an added or removed row, a cell edited on both sides, or no table."""
    if not (len(mine) == len(old) == len(theirs)):
        return None
    out = []
    for o, b, t in zip(mine, old, theirs):
        if o == t or t == b:
            out.append(o)
            continue
        if o == b:
            out.append(t)
            continue
        rows = [x.rstrip("\r\n") for x in (o, b, t)]
        if not all(r.lstrip().startswith("|") and r.rstrip().endswith("|") for r in rows):
            return None
        co, cb, ct = (_CELL_SEP.split(r) for r in rows)
        if not len(co) == len(cb) == len(ct):
            return None
        row = []
        for x, y, z in zip(co, cb, ct):
            if x != y and z != y and x != z:
                return None
            row.append(z if x == y else x)
        out.append("|".join(row) + o[len(rows[0]):])
    return out


_NUM = re.compile(r"(?<![\w.])\d[\d_]*(?![\w.])")   # an integer literal (not part of a name or a float)


def _merge_counters(mine: list[str], old: list[str], theirs: list[str]) -> list[str] | None:
    """Both sides' raises of the numbers on one conflict's lines, as when two changes each raise a
    test's prompt size cap by what their own text needs: per line, each side kept the code around
    the numbers and only raised numbers, so each number becomes old + both raises, and each side
    only added `; `-separated parts to the line's trailing comment (the reasons), kept with ours
    first. A line only one side changed is taken from it. None otherwise: a lowered number, any
    other code edit, a reworded comment part, or no line where both raised a number."""
    if not (len(mine) == len(old) == len(theirs)):
        return None
    out, raised = [], False
    for o, b, t in zip(mine, old, theirs):
        if o == t or t == b:
            out.append(o)
            continue
        if o == b:
            out.append(t)
            continue
        eol = o[len(o.rstrip("\r\n")):]
        (co, mo), (cb, mb), (ct, mt) = (_code_comment(x.rstrip("\r\n")) for x in (o, b, t))
        spans = [_integer_spans(x) for x in (co, cb, ct)]
        if not _skeleton(co, spans[0]) == _skeleton(cb, spans[1]) == _skeleton(ct, spans[2]):
            return None
        code, at = [], 0
        for (i, j), (x, y, z) in zip(spans[1], zip(*([c[i:j] for i, j in sp] for c, sp in zip((co, cb, ct), spans)))):
            vx, vy, vz = (int(v.replace("_", "")) for v in (x, y, z))
            if vx < vy or vz < vy or any(v.startswith("0") and v != "0" for v in (x, y, z)):
                return None
            raised |= vx > vy and vz > vy
            v = vx + vz - vy
            code += [cb[at:i], f"{v:_}" if "_" in x + y + z else str(v)]
            at = j
        note = _comment_parts(mo, mb, mt)
        if note is None:
            return None
        out.append("".join(code) + cb[at:] + note + eol)
    return out if raised else None


def _integer_spans(code: str) -> list[tuple[int, int]]:
    """The spans of the integer literals (_NUM) in `code` outside quoted strings."""
    out, quote, i = [], "", 0
    while i < len(code):
        c = code[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif (m := _NUM.match(code, i)) and not (i and (code[i - 1].isalnum() or code[i - 1] in "_.")):
            out.append(m.span())
            i = m.end()
            continue
        i += 1
    return out


def _skeleton(code: str, spans: list[tuple[int, int]]) -> str:
    """`code` with each number span (_integer_spans) replaced by a 0."""
    out, at = [], 0
    for i, j in spans:
        out += [code[at:i], "0"]
        at = j
    return "".join(out) + code[at:]


def _code_comment(line: str) -> tuple[str, str]:
    """A line split before its trailing ` # ` comment: the first `#` outside a quoted string, after
    a space. The whole line and no comment when there is none, or a string is still open."""
    quote, i = "", 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "#" and i and line[i - 1] == " ":
            k = len(line[:i].rstrip(" "))
            return line[:k], line[k:]
        i += 1
    return line, ""


def _comment_parts(mine: str, old: str, theirs: str) -> str | None:
    """Three trailing comments merged when each side only added `; `-separated parts to the old one
    (conflictfix.additive, ours first); None for any other change."""
    if mine == theirs or theirs == old:
        return mine
    if mine == old:
        return theirs
    head = re.compile(r"^\s*#\s*")
    if not all(head.match(x) for x in (mine, old, theirs)):
        return None
    lead = head.match(old).group()
    parts = [x[head.match(x).end():].split("; ") for x in (mine, old, theirs)]
    both = conflictfix.additive(parts[0], parts[1], parts[2])
    return None if both is None else lead + "; ".join(both)


def _edge_ok(k: int, new: list[str], e1: int, e2: int, edit: list[str], old: list[str]) -> bool:
    """Whether lines `new` inserted before old[k] have one place beside the other side's edit of
    old[e1:e2] into `edit`: not inside it, not where the other inserts too, and at its edge only when
    the edit rewords or deletes lines without adding any (a longer edit may hold an insertion at that
    same spot) and the block cannot as well be read one line into it (its first line repeats the
    edit's first old line, or its last the edit's last: the line diff's placement is a guess)."""
    if not e1 <= k <= e2:
        return True
    if e1 == e2 or e1 < k < e2 or len(edit) not in (0, e2 - e1):
        return False
    return new[0] != old[e1] if k == e1 else new[-1] != old[e2 - 1]


def _import_stmts(lines: list[str]) -> list[tuple[tuple, list[str], int, int]] | None:
    """The import statements that make up `lines`, each as (key, names as written, first line, last
    line): key ("from", level, module) or ("import",), a name `a` or `a as b`. None when the lines
    hold anything else (other code, `;`, a line continuation, a star import, a name twice), hold
    no import statement at all (only comments) or do not parse on their own. Comments may sit among them: names are placed only where the name
    before them reads once in the statement."""
    text = "".join(lines)
    if not text.strip() or any(c in text for c in ";\\"):
        return None
    try:
        body = ast.parse(text).body
    except (SyntaxError, ValueError):
        return None
    out = []
    for node in body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)) or node.end_lineno is None:
            return None
        names = [a.name + (f" as {a.asname}" if a.asname else "") for a in node.names]
        if "*" in names or len(set(names)) != len(names):
            return None
        key = ("from", node.level, node.module or "") if isinstance(node, ast.ImportFrom) else ("import",)
        out.append((key, names, node.lineno - 1, node.end_lineno - 1))
    return out or None


def _imports(mine: list[str], old: list[str], theirs: list[str]) -> list[str] | None:
    """One Python conflict made only of import statements, settled by name: the result imports what
    ours does, less the names theirs removed, plus the names theirs added (each statement keyed by
    its module), written in our layout (a name per line where ours lists them so, else inline after
    the name theirs puts before it). Every name each side added stays as it wrote it. None when a
    side holds anything but import statements, a statement theirs extends is gone from ours, or a
    name cannot be placed in one way only."""
    o, b, t = (_import_stmts(x) for x in (mine, old, theirs))
    if o is None or b is None or t is None:
        return None
    on, bn, tn = (_import_names(x) for x in (o, b, t))
    segs = [["".join(mine[i:j + 1]), key] for key, _, i, j in o]   # each statement of ours, edited in place
    before = mine[:o[0][2]]
    between = [mine[o[k][3] + 1:o[k + 1][2]] for k in range(len(o) - 1)] + [mine[o[-1][3] + 1:]]
    tail: list[str] = []

    def token(name: str) -> str:
        parts = name.split(" as ")
        return r"(?<![\w.])" + r"\s+as\s+".join(re.escape(x) for x in parts) + r"(?![\w.])"

    def inline(seg: str) -> tuple[str, str]:
        cut = re.search(r"\bimport\b", seg)
        return (seg[:cut.end()], seg[cut.end():]) if cut else ("", seg)

    def per_line(seg: str, ns: list[str]) -> list[str] | None:
        rows = seg.splitlines(keepends=True)
        return rows if len(rows) > 1 and all(sum(r.strip() == f"{n}," for r in rows) == 1 for n in ns) else None

    def stmt_names(seg: str) -> list[str]:
        got = _import_stmts([seg])
        return got[0][1] if got and len(got) == 1 else []

    for key in tn.keys() | bn.keys():
        T, B, O = tn.get(key, []), bn.get(key, []), on.get(key, [])
        for r in [n for n in B if n not in T and n in O]:          # theirs removed it
            k = next(k for k, (seg, sk) in enumerate(segs) if sk == key and r in stmt_names(seg))
            seg = segs[k][0]
            if len(stmt_names(seg)) == 1:
                return None
            if rows := per_line(seg, stmt_names(seg)):
                segs[k][0] = "".join(x for x in rows if x.strip() != f"{r},")
                continue
            head, rest = inline(seg)
            hits = list(re.finditer(token(r) + r"\s*,[ \t]*", rest)) or list(re.finditer(r",\s*" + token(r), rest))
            if len(hits) != 1:
                return None
            segs[k][0] = head + rest[:hits[0].start()] + rest[hits[0].end():]
        added = [n for n in T if n not in B and n not in O]
        if added and not O:
            if B or any(n not in added for n in T):
                return None                 # a statement theirs extends is gone from ours
            for tk, _, i, j in t:
                if tk == key:
                    tail += theirs[i:j + 1]
            continue
        for n in added:
            pos = T.index(n)
            prev = next((T[x] for x in range(pos - 1, -1, -1)
                         if any(sk == key and T[x] in stmt_names(seg) for seg, sk in segs)), None)
            k = next(k for k, (seg, sk) in enumerate(segs) if sk == key and (prev is None or prev in stmt_names(seg)))
            seg = segs[k][0]
            anchor = prev or stmt_names(seg)[0]
            if rows := per_line(seg, stmt_names(seg)):
                at = next(x for x, row in enumerate(rows) if row.strip() == f"{anchor},")
                row = rows[at]
                line = row[:len(row) - len(row.lstrip())] + f"{n}," + row[len(row.rstrip("\r\n")):]
                rows.insert(at + 1 if prev else at, line)
                segs[k][0] = "".join(rows)
                continue
            head, rest = inline(seg)
            hits = list(re.finditer(token(anchor), rest))
            if len(hits) != 1:
                return None
            at = hits[0].end() if prev else hits[0].start()
            segs[k][0] = head + rest[:at] + (f", {n}" if prev else f"{n}, ") + rest[at:]
    out = list(before)
    for (seg, _), gap in zip(segs, between):
        out += seg.splitlines(keepends=True) + gap
    out += tail
    return _valid_import_resolution(out, on, bn, tn)


def _import_names(stmts: list) -> dict[tuple, list[str]]:
    """Each imported name, grouped by its statement's module key."""
    out: dict[tuple, list[str]] = {}
    for key, ns, _, _ in stmts:
        out.setdefault(key, []).extend(ns)
    return out


def _valid_import_resolution(out: list[str], on: dict, bn: dict, tn: dict) -> list[str] | None:
    """The rebuilt import statements, when they bind each intended name once and have no other edits."""
    got = _import_stmts(out)
    if got is None:
        return None
    want = {key: {n for n in on.get(key, []) if not (n in bn.get(key, []) and n not in tn.get(key, []))}
            | {n for n in tn.get(key, []) if n not in bn.get(key, [])} for key in on.keys() | tn.keys()}
    have = {key: set(ns) for key, ns in _import_names(got).items()}
    # a name bound twice (both sides re-aliased one import, or imported it from two places) is an edit
    bound = [n.split(" as ")[-1].split(".")[0] for _, ns, _, _ in got for n in ns]
    source = [(key, n.split(" as ")[0]) for key, ns, _, _ in got for n in ns]
    if len(set(bound)) != len(bound) or len(set(source)) != len(source):
        return None
    return out if have == {k: v for k, v in want.items() if v} else None


def _taken_in(mine: list[str], old: list[str], theirs: list[str]) -> bool:
    """Whether theirs already holds our side's change of the `old` lines (a local fix the other side
    shipped too): ours added a line, every line ours added is in theirs, and no line ours removed
    is. A change of ours that only removes lines is left for judgment: theirs may have edited them.
    Lines compare stripped; lines without a letter or digit are left out."""
    def said(lines: list[str]) -> set[str]:
        return {s for s in (line.strip() for line in lines) if any(c.isalnum() for c in s)}
    m, o, t = said(mine), said(old), said(theirs)
    return bool(m - o) and (m - o) <= t and not (o - m) & t


def _py_code(texts: tuple[str, ...]) -> dict[str, str]:
    """Each physical line of the Python `texts` mapped to itself without its comment, as tokenize reads
    it: a `#` inside a string, such as a heading in prompt text kept in a triple-quoted string, stays.
    A line that reads differently in two places (a comment here, string content there) maps to
    itself. Empty, so that nothing is set aside, when a text does not tokenize."""
    out: dict[str, str] = {}
    for text in texts:
        rows = text.splitlines(keepends=True)
        cut: dict[int, int] = {}
        try:
            for tok in tokenize.generate_tokens(iter(rows).__next__):
                if tok.type == tokenize.COMMENT:
                    cut[tok.start[0]] = tok.start[1]
        except (tokenize.TokenError, SyntaxError, ValueError):
            return {}
        for n, row in enumerate(rows, 1):
            key = row.rstrip()
            code = row[:cut[n]].rstrip() if n in cut else key
            out[key] = code if out.get(key, code) == code else key
    return out


def _indel(a: list[str], b: list[str]) -> int:
    """Lines to delete and insert to turn `a` into `b` (via their longest common subsequence)."""
    row = [0] * (len(b) + 1)
    for x in a:
        prev, row = row, [0]
        for j, y in enumerate(b):
            row.append(prev[j] + 1 if x == y else max(prev[j + 1], row[j]))
    return len(a) + len(b) - 2 * row[-1]


SUPERSEDED_MAX = 250_000           # line pairs _superseded compares at most; bigger sections are left for judgment
REWORDED = 0.6                     # difflib ratio above which a line reads as another reworded (_reworded)
NEAR = 0.8                         # difflib ratio above which an added line nearly repeats another (_near)


def _superseded(mine: list[str], old: list[str], theirs: list[str], py: bool,
                no_comments: dict[str, str] | None = None) -> bool:
    """Whether theirs already makes our side's change of the `old` lines, comments and spacing aside
    (blank lines left out; in Python comments cut by `no_comments` from _py_code and the indent kept;
    elsewhere runs of spaces count as one): ours lies on a shortest way from old to theirs, so
    every line ours removed theirs removed too and every line ours added theirs holds, in order. A
    local fix that upstream shipped in its own words, or a local edit of comments alone. A line ours
    removed must be gone from theirs, not reworded: not when it is close to a line theirs added that
    ours did not (_reworded; in Python the body of a def or class theirs opens is new as a whole,
    _meaningful_lines), and, when ours only removed lines, each must sit in a stretch theirs only deleted. Big
    sections are left for judgment."""
    cut = (lambda s: (no_comments or {}).get(s, s)) if py else (lambda s: " ".join(s.split()))
    m, o, t = ([s for line in x if (s := cut(line.rstrip())).strip()] for x in (mine, old, theirs))
    if (len(m) + len(o)) * (len(t) + len(o)) > SUPERSEDED_MAX:
        return False
    if _indel(o, m) + _indel(m, t) != _indel(o, t):
        return False
    removed = {i for tag, i1, i2, _, _ in _opcodes(o, m) if tag != "equal" for i in range(i1, i2)}
    added = [x for tag, _, _, j1, j2 in _opcodes(o, m) if tag != "equal" for x in m[j1:j2]]
    if not added and any(tag != "delete" and i1 <= i < i2 for i in removed
                         for tag, i1, i2, _, _ in _opcodes(o, t) if tag != "equal"):
        return False
    new = [x for tag, _, _, j1, j2 in _opcodes(o, t) if tag != "equal" for x in t[j1:j2]]
    for x in added:
        if x in new:
            new.remove(x)
    return not any(_reworded(o[i].strip(), x) for i in removed for x in _meaningful_lines(new, py))


def _opcodes(a: list[str], b: list[str]) -> list[tuple[str, int, int, int, int]]:
    return difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()


def _reworded(a: str, b: str) -> bool:
    """Whether line `b` reads as a rewording of line `a` (most of their text in common)."""
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() > REWORDED


def _clash(mine: list[str], theirs: list[str], py: bool) -> bool:
    """Whether keeping both added sections, ours first, could be wrong without anyone seeing it: they
    share a line (_meaningful_lines), so the result would hold it twice (two changes adding one import, or one
    change replayed onto a tip that holds it already); or theirs opens indented, inside the block it
    was written for, while ours holds a line indented less, which ends that block before theirs."""
    if _meaningful_lines(mine, py) & _meaningful_lines(theirs, py):
        return True
    def indent(line: str) -> int:
        return len(line) - len(line.lstrip(" \t"))
    first = next((line for line in theirs if line.strip()), None)
    depth = indent(first) if first else 0
    return depth > 0 and any(indent(line) < depth for line in mine if line.strip())


def _near(mine: list[str], theirs: list[str], py: bool) -> bool:
    """Whether a line one side added nearly repeats one the other added (lines as _meaningful_lines reads them):
    the same leading key (`"key":`, `key =`, `key:`) or most of the text alike (difflib ratio above
    0.8). Keeping both would then likely hold two versions of one line, such as a key given twice.
    In Python a def or class line is not compared by its text: settle refuses a repeated name."""
    a, b = _meaningful_lines(mine, py), _meaningful_lines(theirs, py)
    keys = {m.group(1) for y in b if (m := LEAD_KEY.match(y))}
    for x in a:
        if (m := LEAD_KEY.match(x)) and m.group(1) in keys:
            return True
        if py and TOP_DEF.match(x):
            continue
        for y in b:
            if py and TOP_DEF.match(y):
                continue
            sm = difflib.SequenceMatcher(None, x, y, autojunk=False)
            if sm.real_quick_ratio() > NEAR and sm.quick_ratio() > NEAR and sm.ratio() > NEAR:
                return True
    return False


def _meaningful_lines(lines: list[str], py: bool) -> set[str]:
    """The lines of one side's addition that the other's must not repeat, stripped: those holding a
    letter or digit (brackets, punctuation or quotes alone repeat nothing). In Python, the decorators
    and body of a top-level def or class that the addition opens are left out: the block is new as a
    whole and settle refuses a repeated name, so `p = make(env)` in two new tests repeats nothing.
    The def or class line itself counts."""
    out: set[str] = set()
    decorators: list[str] = []          # at the margin, until a def or class claims them
    inside = False                      # in the body of a def or class opened here
    for line in lines:
        s = line.strip()
        if not any(c.isalnum() for c in s):
            continue
        if not py:
            out.add(s)
        elif line[0] in " \t":
            if decorators:
                decorators.append(s)
            elif not inside:
                out.add(s)
        elif s.startswith("@"):
            decorators.append(s)
            inside = False
        else:
            inside = bool(TOP_DEF.match(line))
            if not inside:
                out.update(decorators)
            decorators = []
            out.add(s)
    out.update(decorators)
    return out


def _seam(mine: list[str], theirs: list[str]) -> list[str]:
    """Both sides' added Python lines, ours first. Where theirs opens a top-level def, class or
    decorator after code of ours, the two meet with PEP 8's two blank lines: each side spaced its
    block only against the old text (past conflicts left none and three there)."""
    m = list(mine)
    while m and not m[-1].strip():
        m.pop()
    k = next((k for k, line in enumerate(theirs) if line.strip()), None)
    if not m or k is None or not TOP_START.match(theirs[k]):
        return mine + theirs
    nl = "\r\n" if m[-1].endswith("\r\n") else "\n"
    return m + [nl, nl] + theirs[k:]


def _duplicates(text: str) -> set[str]:
    seen, dup = set(), set()
    for name in TOP_DEF.findall(text):
        (dup if name in seen else seen).add(name)
    return dup


def _show(wt: Path, stage: int, path: str) -> bytes | None:
    r = subprocess.run(["git", "-C", str(wt), "show", f":{stage}:{path}"], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def _sides(wt: Path, path: str) -> tuple[str, str | None, str] | None:
    """The conflicted `path`'s three sides in `wt` as text: (ours, base, theirs), base None where both
    sides created the file. None when a side deleted it, or a side is not text (not UTF-8, or a NUL)."""
    ours, base, theirs = _show(wt, STAGE_OURS, path), _show(wt, STAGE_BASE, path), _show(wt, STAGE_THEIRS, path)
    if ours is None or theirs is None:
        return None
    try:
        o, b, t = ours.decode(), (base or b"").decode(), theirs.decode()
    except UnicodeDecodeError:
        return None
    return None if "\0" in o + b + t else (o, None if base is None else b, t)


def settle(wt: Path, path: str, version_files: list[str], taken_in: bool = False, hunks: bool = False,
           kinds: set | None = None, superseded: bool = False, near: bool = False, imports: bool = False) -> bool:
    """Settle the conflicted `path` of a stopped rebase in `wt`, if it needs no judgment, and write
    the result: True when settled. Ours (stage 2) is the batch head, theirs (stage 3) the entry.
    In a version file every stage first takes the batch head's version, so a version line alone
    never conflicts. A pure addition keeps both sides (merge3), unless in a .py file that leaves a
    top-level def or class name twice where neither side had it twice (it would silently shadow a
    test). `taken_in`, `hunks`, `superseded`, `near`, `imports` and `kinds` are merge3's; a version line taken adds "version" to
    `kinds`. With `hunks`, a Markdown file also settles table rows by cell (merge3's `cells`), and
    a test file (under a tests or test folder, or named test_*) numbers both sides raised, where a raised
    number is an allowance (a size cap) both raises add to (merge3's `counters`). A file both sides
    created is never settled."""
    sides = _sides(wt, path)
    if sides is None or sides[1] is None:
        return False                    # deleted on one side, created on both, or not text
    o, b, t = sides
    how: set = set()
    if path in version_files and (v := push.version_of(o)):
        vb, vt = (push.VERSION_RE.sub(lambda m: f"{m.group(1)}{v}{m.group(5)}", x, count=1) for x in (b, t))
        if (vb, vt) != (b, t):
            how.add("version")
        b, t = vb, vt
    parts = path.replace("\\", "/").split("/")
    test = any(d in ("tests", "test") for d in parts[:-1]) or parts[-1].startswith("test_")
    merged = merge3(o, b, t, py=path.endswith(".py"), taken_in=taken_in, hunks=hunks, kinds=how,
                    superseded=superseded, near=near, imports=imports,
                    cells=hunks and path.lower().endswith(".md"), counters=hunks and test)
    if merged is None:
        return False
    if path.endswith(".py") and _duplicates(merged) - _duplicates(o) - _duplicates(t):
        return False
    durable_write(wt / path, merged)
    if kinds is not None:
        kinds |= how
    return True


def release_kind(path: str, cfg: dict | None) -> str | None:
    """Which shared release file `path` is under the delivery.version_bump `cfg` (push.bump_of):
    "version" (a file holding the version), "changeset" (a changeset, or the release changeset) or
    "changelog" (a CHANGELOG.md where a change needs a bump); None for the change's own files. Every
    change of a batch writes these, so their conflicts are the batch's own, never the change's."""
    if not cfg:
        return None
    if path in cfg["files"]:
        return "version"
    cs = cfg.get("changeset_dir") or ""
    if path == cfg.get("changeset_file") or (cs and path.startswith(cs + "/") and path.endswith(".md")):
        return "changeset"
    if os.path.basename(path) == "CHANGELOG.md" and push._in_dirs(path, cfg.get("paths") or []):
        return "changelog"
    return None


def release_excludes(cfg: dict | None) -> list[str]:
    """git pathspecs that leave out every release file of `cfg` (release_kind)."""
    if not cfg:
        return []
    out = [f":(exclude){f}" for f in cfg["files"]]
    out += [f":(exclude){x}" for x in (cfg.get("changeset_dir"), cfg.get("changeset_file")) if x]
    return out + [f":(exclude,glob){d + '/' if d else ''}**/CHANGELOG.md" for d in (cfg.get("paths") or [""])]


def settle_release(wt: Path, path: str, cfg: dict | None, kinds: set | None = None) -> bool:
    """Settle a stopped rebase's conflict in a changeset or CHANGELOG (release_kind) of `wt`
    mechanically: True when settled. Both sides' notes are kept: a changeset both sides created
    keeps ours at `path` and theirs as a file of its own beside it (changesets stay separate files);
    an edit on both sides merges, or takes ours plus each line theirs added to the base that ours lacks
    (release notes are a list). A side that deleted the file is a real conflict. Adds "release" to `kinds`."""
    if release_kind(path, cfg) not in ("changeset", "changelog") or (sides := _sides(wt, path)) is None:
        return False
    o, base, t = sides
    b = base or ""
    if o == t:
        text = o
    elif base is None and path != cfg.get("changeset_file") and release_kind(path, cfg) == "changeset":
        stem, n = path[:-len(".md")], 2
        while (wt / f"{stem}-{n}.md").exists() or _show(wt, 0, f"{stem}-{n}.md") is not None:
            n += 1
        durable_write(wt / f"{stem}-{n}.md", t)
        _git(wt, "add", "--", f"{stem}-{n}.md")
        text = o
    else:
        text = merge3(o, b, t, hunks=True) if base is not None else None
        if text is None:
            have, was = set(o.splitlines()), set(b.splitlines())
            more = [ln for ln in t.splitlines() if ln not in was and ln not in have and ln.strip()]
            text = o + ("" if not o or o.endswith("\n") else "\n") + "\n".join(more) + "\n" if more else o
    durable_write(wt / path, text)
    if kinds is not None:
        kinds.add("release")
    return True


def mechanical_paths(delivery: dict) -> list[str]:
    """`delivery.mechanical_merge_paths` as repo-path globs; unset: MECHANICAL_PATHS; empty: none,
    which turns settle_union off."""
    v = delivery.get("mechanical_merge_paths")
    return list(MECHANICAL_PATHS) if v is None else push.exclude_list(v)


def _union3(ours: str, base: str, theirs: str) -> str | None:
    """`git merge-file --union` of the three texts: each conflicting region keeps ours' lines, then
    theirs', in order. None when git fails."""
    with tempfile.TemporaryDirectory(prefix="ttp-union-") as d:
        names = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            (Path(d) / name).write_bytes(text.encode())
            names.append(str(Path(d) / name))
        r = subprocess.run(["git", "merge-file", "-p", "--union", *names], capture_output=True)
    if r.returncode < 0 or r.returncode > MERGE_FILE_MAX:
        return None
    try:
        return r.stdout.decode()
    except UnicodeDecodeError:
        return None


def settle_union(wt: Path, path: str, globs: list[str], kinds: set | None = None) -> bool:
    """Settle a stopped rebase's conflict in a shared doc of `wt` (`path` matches one of `globs`,
    delivery.mechanical_merge_paths) when settle could not: both sides' lines are kept, ours then
    theirs in each conflicting region (_union3). True when settled; adds "union" to `kinds`. Only
    lines both sides added are kept so: a region where either side edits or deletes base lines
    (_doc_hunks: a non-empty base section) is a real conflict, as are a side that deleted the file,
    a binary file, and a result that holds a conflict marker (conflictfix._MARKER, a doc's `=`
    heading underline aside)."""
    import fnmatch
    if not any(fnmatch.fnmatchcase(path, g) for g in globs):
        return False
    if (sides := _sides(wt, path)) is None:
        return False
    o, b, t = sides[0], sides[1] or "", sides[2]
    if (hunks := _doc_hunks(o.encode(), b.encode(), t.encode())) is None:
        return False
    if edit := next((h for h in hunks if h["base"]), None):
        say(f"{path}: both sides change line {edit['line']} (not only add lines there); not settled")
        return False
    if (merged := _union3(o, b, t)) is None:
        return False
    if any(conflictfix._MARKER.match(ln) and not conflictfix._marker_ok(path, ln) for ln in merged.splitlines()):
        say(f"{path}: keeping both sides would leave a conflict marker; not settled")
        return False
    durable_write(wt / path, merged)
    if kinds is not None:
        kinds.add("union")
    return True


def own_diff(repo: Path, a: str, b: str, cfg: dict | None, also: list[str] | tuple = ()) -> str:
    """The change a..b makes outside the release files (release_excludes) and the globs `also`,
    without context, blob ids or line numbers: two replays of one change onto different bases give
    the same text."""
    out = _git(repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", "-U0", a, b, "--", ".",
               *release_excludes(cfg), *(f":(exclude){g}" for g in also)).stdout
    return "\n".join("@@" if ln.startswith("@@") else ln for ln in out.splitlines() if not ln.startswith("index "))


def _patch_ids(repo: Path, revs: list[str]) -> dict[str, str]:
    """{commit: its `git patch-id --stable`} for the non-merge commits `revs` names, in their order."""
    try:
        patches = _git(repo, "log", "-p", "--no-merges", "--no-color", "--no-ext-diff", "--format=commit %H",
                       *revs, "--").stdout
        out = gitmemo.run(["git", "-C", str(repo), "patch-id", "--stable"], input=patches, text=True,
                          capture_output=True, timeout=None).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return {c: pid for pid, c in (ln.split() for ln in out.splitlines() if len(ln.split()) == 2)}


def _idents(repo: Path, *revs: str) -> dict[str, tuple[str, str, frozenset, int]]:
    """{commit: (author and author date, subject, files, committer date)} for the non-merge commits
    `revs` names, in their order."""
    out = _git(repo, "log", "--no-merges", "--name-only", "--date=raw",
               "--format=%x00%H%x00%an <%ae> %ad%x00%ct %s", *revs, "--").stdout
    res, parts = {}, out.split("\0")[1:]
    for k in range(0, len(parts) - 2, 3):
        head, _, files = parts[k + 2].partition("\n")
        when, _, subject = head.partition(" ")
        if when.isdigit():
            res[parts[k]] = (parts[k + 1], subject, frozenset(f for f in files.split("\n") if f), int(when))
    return res


def _rewritten(repo: Path, onto: str, base: str, rest: list[str],
               resolved: dict[str, list[str]] | None = None) -> dict[str, str]:
    """{commit: its landed version} for the commits of `rest` that landed rewritten: a commit of
    base..onto with the same author and author date (a rebase or amend keeps both), the same subject and
    the same files, and a committer date no older than the commit's own. Such a commit landed with a
    conflict resolved in its own review, so neither a trailer nor its patch names it; the landed version
    is the newer one. Every task may commit as one author within one second, so a subject or the files
    alone never match. A commit rewritten after its landing (an amend that adds work) is newer than the
    landed version, so it is replayed, never dropped; one amended before it must still be carried whole by
    the landed version (_carries). `resolved` gets {commit: files} for each one found whose drop relies
    on the landing's resolution of a conflict region, so the batch records it."""
    mine = _idents(repo, "--no-walk=unsorted", *rest)
    theirs: dict[str, list[tuple[str, str, frozenset, int]]] = {}
    for c, (who, subject, files, when) in _idents(repo, "--reverse", f"{base}..{onto}").items():
        theirs.setdefault(who, []).append((c, subject, files, when))   # oldest first wins
    found = {}
    for c in rest:
        if not (m := mine.get(c)):
            continue
        for landed, subject, files, when in theirs.get(m[0], []):
            took: list[str] = []
            if subject == m[1] and files == m[2] and when >= m[3] and _carries(repo, c, landed, m[2], took):
                found[c] = landed
                if took and resolved is not None:
                    resolved[c] = sorted(took)
                break
    return found


def _cdate(repo: Path, rev: str) -> int:
    """The committer date of `rev` (0 when unknown)."""
    out = _git(repo, "log", "-1", "--format=%ct", rev, "--").stdout.strip()
    return int(out) if out.isdigit() else 0


def _held(repo: Path, c: str, onto: str, files: frozenset) -> bool:
    """Whether `onto` already holds all of commit `c`'s work, so replaying it there could only conflict
    with its own landing: `c` merged (three-way, base c^) onto `onto` changes no line of its files outside
    the conflicting regions, and in each such region onto's own lines hold every line `c` adds there,
    verbatim. A file `c` deletes or adds must be gone or there as well."""
    try:
        for path in files:
            mine, got = _blob(repo, c, path), _blob(repo, onto, path)
            if mine == got:
                continue
            if mine is None or got is None:
                return False
            with tempfile.TemporaryDirectory() as d:
                sides = []
                for name, text in (("ours", got), ("base", _blob(repo, f"{c}^", path) or b""), ("theirs", mine)):
                    (Path(d) / name).write_bytes(text)
                    sides.append(str(Path(d) / name))
                r = gitmemo.run(["git", "merge-file", "-p", "--diff3", f"--marker-size={_MARK}", *sides],
                                capture_output=True, timeout=None)
            if r.returncode < 0 or r.returncode > MERGE_FILE_MAX:   # 255: an error (binary)
                return False
            regions, gaps = _regions(r.stdout), _gaps(r.stdout, got)
            if gaps is None or len(gaps) != len(regions) or any(
                    Counter(theirs) - Counter(base) - Counter(ours) for ours, base, theirs in regions):
                return False
    except (OSError, subprocess.SubprocessError):
        return False
    return True


_MARK = 40          # conflict marker size: no line of a file is taken for one


def _blob(repo: Path, rev: str, path: str) -> bytes | None:
    """The file `path` at `rev`, or None where it has none."""
    r = gitmemo.run(["git", "-C", str(repo), "cat-file", "blob", f"{rev}:{path}"], capture_output=True,
                    timeout=None)
    return r.stdout if r.returncode == 0 else None


def _carries(repo: Path, c: str, landed: str, files: frozenset, resolved: list[str] | None = None) -> bool:
    """Whether `landed` holds all of commit `c`'s work: `c` merged (three-way, base c^) onto landed^
    gives landed's version of each of its files, outside the regions that conflict there (the
    landing resolved those), and inside each such region the landing's lines account for every line
    `c` adds there (_explained). An amend made before the landing adds work its landed copy lacks, also
    inside a region the landing resolved: that commit is replayed, so the work lands or comes back as a
    conflict, never dropped. The files whose answer relied on a resolved region's looser rewrites go to
    `resolved`; not a file whose every added line is in the landing verbatim or inside a rewritten line
    holding all its words (a rewrite that only adds; a blank line is like none): nothing can be lost
    there, so nobody is asked to check it."""
    def holds(a: bytes, b: bytes) -> bool:
        wa = _line_tokens(a)
        return bool(wa) and wa <= _line_tokens(b)
    try:
        for path in files:
            mine, got = _blob(repo, c, path), _blob(repo, landed, path)
            if mine == got:
                continue
            if mine is None or got is None:
                return False
            with tempfile.TemporaryDirectory() as d:
                sides = []
                for name, rev in (("ours", f"{landed}^"), ("base", f"{c}^"), ("theirs", c)):
                    (Path(d) / name).write_bytes(_blob(repo, rev, path) or b"")
                    sides.append(str(Path(d) / name))
                cmd = ["git", "merge-file", "-p", f"--marker-size={_MARK}"]
                r = gitmemo.run([*cmd, *sides], capture_output=True, timeout=None)
                if r.returncode < 0 or r.returncode > MERGE_FILE_MAX or not _fits(r.stdout, got):   # 255: an error (binary)
                    return False
                if r.returncode:    # conflicts: their base side tells what c added in each region
                    r = gitmemo.run([*cmd, "--diff3", *sides], capture_output=True, timeout=None)
                    gaps = _gaps(r.stdout, got) if 0 < r.returncode <= MERGE_FILE_MAX else None
                    regions = _regions(r.stdout)
                    if gaps is None or len(gaps) != len(regions) or not all(
                            _explained(*side, gap) for side, gap in zip(regions, gaps)):
                        return False
                    if resolved is not None and not all(_explained(*side, gap, holds)
                                                        for side, gap in zip(regions, gaps)):
                        resolved.append(path)   # a line survives only as a looser rewrite: worth a check
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _diff3(merged: bytes):
    """Each line of a diff3-style `merged` (marker size _MARK) as (side, line): side -1 outside a conflict
    region, 0, 1 or 2 for an ours, base or theirs line inside one, "<" and ">" for a region's opening and
    closing marker. The base and theirs markers are not yielded."""
    def marked(ln: bytes, ch: bytes) -> bool:
        return ln.startswith(ch * _MARK) and ln[_MARK:_MARK + 1] in (b" ", b"\n", b"\r", b"")
    at = -1
    for ln in merged.splitlines(keepends=True):
        if at < 0:
            at = 0 if marked(ln, b"<") else -1
            yield ("<" if at == 0 else -1), ln
        elif marked(ln, b">"):
            at = -1
            yield ">", ln
        elif at == 0 and marked(ln, b"|"):
            at = 1
        elif at < 2 and marked(ln, b"="):
            at = 2
        else:
            yield at, ln


def _regions(merged: bytes) -> list[tuple[list[bytes], list[bytes], list[bytes]]]:
    """(ours, base, theirs) lines of each conflict region of a diff3-style `merged`."""
    out, sides = [], ([], [], [])
    for at, ln in _diff3(merged):
        if at == "<":
            sides = ([], [], [])
        elif at == ">":
            out.append(sides)
        elif at != -1:
            sides[at].append(ln)
    return out


def _doc_hunks(ours: bytes, base: bytes, theirs: bytes) -> list[dict] | None:
    """Each conflicting region of git's diff3 merge of a file's three sides, as {"line": its first line
    in ours (1-based), "ours", "base", "theirs": each side's line count}: a region with base lines is
    one where a side edits or deletes lines. None when git fails."""
    with tempfile.TemporaryDirectory(prefix="ttp-hunks-") as d:
        sides = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            (Path(d) / name).write_bytes(text)
            sides.append(str(Path(d) / name))
        r = subprocess.run(["git", "merge-file", "-p", "--diff3", f"--marker-size={_MARK}", *sides],
                           capture_output=True)
    if not 0 <= r.returncode <= MERGE_FILE_MAX:
        return None
    out: list[dict] = []
    line = 1
    for at, _ln in _diff3(r.stdout):
        if at == "<":
            out.append({"line": line, "ours": 0, "base": 0, "theirs": 0})
        elif at == -1:
            line += 1
        elif at != ">":
            out[-1][("ours", "base", "theirs")[at]] += 1
            line += at == 0
    return out


def doc_merge_text(recs: list) -> str:
    """One line per shared doc a batch settled (Batch._doc_merge records): file, hunks, both commits."""
    out = []
    for r in recs if isinstance(recs, list) else []:
        if isinstance(r, dict):
            hunks = [h for h in r.get("hunks") or [] if isinstance(h, dict)]
            out.append(f"{r.get('file')}: {len(hunks)} hunk{'' if len(hunks) == 1 else 's'} at line"
                       f"{'' if len(hunks) == 1 else 's'} {', '.join(str(h.get('line')) for h in hunks) or '?'}, "
                       f"{str(r.get('landed') or '?')[:10]}'s lines kept, then {str(r.get('commit') or '?')[:10]}'s")
    return "; ".join(out)


def _explained(ours: list[bytes], base: list[bytes], theirs: list[bytes], got: list[bytes],
               like=None) -> bool:
    """Whether the landing's lines `got` for a conflict region account for every line commit c's side
    (`theirs`) adds over `base` there: each one not in `got` verbatim pairs, one to one, with a similar
    line `got` adds over `ours` that is not c's (a line rewritten while resolving: _paired). A line left
    unpaired is work the landed copy lacks, such as an amend's added line, even when the resolution adds
    as many lines of its own. `like` replaces _similar as the pairing test."""
    new = Counter(theirs) - Counter(base)
    missing = list((new - Counter(got)).elements())
    rewrites = list(((Counter(got) - Counter(ours)) - Counter(theirs)).elements())
    return _paired(missing, rewrites, like or _similar)


_PAIRS_MAX = 40000      # missing x rewritten lines compared at most; more keeps the commit in the replay
_SIMILAR = 0.6          # difflib ratio from which two lines count as one rewritten


def _line_tokens(ln: bytes) -> Counter:
    """The words and punctuation marks of line `ln`."""
    return Counter(re.findall(rb"\w+|[^\w\s]", ln))


def _similar(a: bytes, b: bytes) -> bool:
    """Whether line `b` reads as line `a` rewritten: one holds every word and mark of the other, or
    difflib rates them at least _SIMILAR alike. A blank line is like none."""
    wa, wb = _line_tokens(a), _line_tokens(b)
    if not wa or not wb:
        return False
    return wa <= wb or wb <= wa or difflib.SequenceMatcher(None, a.strip(), b.strip(), autojunk=False).ratio() >= _SIMILAR


def _paired(missing: list[bytes], rewrites: list[bytes], like=None) -> bool:
    """Whether each line of `missing` pairs with its own similar line of `rewrites` (`like`, default
    _similar), one to one (a bipartite matching by augmenting paths). Too many lines to compare is no
    pairing."""
    like = like or _similar
    if not missing:
        return True
    if len(missing) > len(rewrites) or len(missing) * len(rewrites) > _PAIRS_MAX:
        return False
    pairs = [[j for j, r in enumerate(rewrites) if like(m, r)] for m in missing]
    owner: dict[int, int] = {}

    def take(i: int, seen: set) -> bool:
        for j in pairs[i]:
            if j not in seen:
                seen.add(j)
                if j not in owner or take(owner[j], seen):
                    owner[j] = i
                    return True
        return False
    return all(take(i, set()) for i in range(len(missing)))


def _fits(merged: bytes, got: bytes) -> bool:
    """Whether `got` is `merged` with each conflict region replaced by any lines: every hunk outside
    the conflicts is there, in order, with nothing else between."""
    return _gaps(merged, got) is not None


def _gaps(merged: bytes, got: bytes) -> list[list[bytes]] | None:
    """The lines of `got` that stand for each conflict region of `merged`, in order, when `got` is
    `merged` with each region replaced by any lines (_fits), else None."""
    segs, cur, inside = [], [], False
    for ln in merged.splitlines(keepends=True):
        if not inside and ln.startswith(b"<" * _MARK) and ln[_MARK:_MARK + 1] in (b" ", b"\n", b"\r", b""):
            segs.append(cur)
            cur, inside = [], True
        elif inside:
            inside = not (ln.startswith(b">" * _MARK) and ln[_MARK:_MARK + 1] in (b" ", b"\n", b"\r", b""))
        else:
            cur.append(ln)
    if inside:
        return None
    segs.append(cur)
    lines = got.splitlines(keepends=True)
    if len(segs) == 1:
        return [] if segs[0] == lines else None
    first, last = segs[0], segs[-1]
    if len(first) + len(last) > len(lines) or lines[:len(first)] != first or lines[len(lines) - len(last):] != last:
        return None
    at, end, gaps = len(first), len(lines) - len(last), []
    for seg in segs[1:-1]:
        k = next((i for i in range(at, end - len(seg) + 1) if lines[i:i + len(seg)] == seg), None)
        if k is None:
            return None
        gaps.append(lines[at:k])
        at = k + len(seg)
    return [*gaps, lines[at:end]]


def _commit_replayed(wt: Path) -> None:
    """Commit the settled step of a stopped rebase in `wt` as the commit it replays, plus a trailer
    naming that commit. Settling changed its patch, so a later batch that gets the commit again (one
    died between its push and its marker) finds it landed by the trailer where git cherry cannot.
    A step that settled into nothing is left to the rebase, which drops it."""
    orig = _git(wt, "rev-parse", "--verify", "--quiet", "REBASE_HEAD").stdout.strip()
    if not orig or _git(wt, "diff", "--cached", "--quiet", "HEAD").returncode == 0:
        return
    msg = subprocess.run(["git", "-C", str(wt), "interpret-trailers", "--trailer", f"{REPLAYED}: {orig}"],
                         input=_git(wt, "log", "-1", "--format=%B", orig).stdout, text=True,
                         capture_output=True).stdout
    who = _git(wt, "log", "-1", "--format=%an%x00%ae%x00%ad", "--date=raw", orig).stdout.strip().split("\0")
    if not msg.strip() or len(who) != 3:
        return                          # the rebase commits it with the message it has
    subprocess.run(["git", "-C", str(wt), "commit", "-q", "--no-verify", "--cleanup=verbatim", "-F", "-"],
                   input=msg, text=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": who[0], "GIT_AUTHOR_EMAIL": who[1],
                        "GIT_AUTHOR_DATE": who[2]})


# The batch --------------------------------------------------------------------------------------------

class Refused(Exception):
    pass


class Batch:
    def __init__(self, p: Project, marker: Path, m: dict):
        self.p, self.marker, self.m = p, marker, m
        self.id = str(m.get("id") or marker.stem)
        self.repo = Path(m.get("repo") or p.root)
        self.target = str(m.get("target") or "")
        self.remote, _, self.branch = self.target.partition("/")
        self.d = p.config().get("delivery") or {}
        self.mechanical = mechanical_paths(self.d)   # shared docs settle_union may settle
        self.entries = [e for e in m.get("entries") or [] if isinstance(e, dict)]
        self.express = isinstance(m.get("express"), dict)   # pushq.express_start: one urgent head, ahead of the queue
        self.wt = p.worktrees / (f"{WORKTREE}-express" if self.express else WORKTREE)
        self.status: dict[int, str] = {}       # entry index -> status
        self.detail: dict[int, dict] = {}
        self.landed_at: dict[int, str] = {}    # entry index -> its own commit on the branch (pushed or landed)
        self.entry_tip_bad: dict[str, dict[str, bool]] = {}   # tip -> entry check -> fails on it alone (_entry_check)
        self._heads: dict[str, str] | None = None   # push.landed_heads, read once per batch
        self.check_run_dir = m.get("check_run_dir")
        self.isolate = {str(c) for c in m.get("setup_isolate") or []}   # alerted setup_fault checks (pushq)
        self.spill_off = ""   # the spill hosts this batch's checks keep off (checkspill.spill_off_add, _respill)
        self.at = ""                            # the head _check runs on
        self.checks = {"runs": 0, "seconds": 0.0, "cpu_s": 0.0, "flaky": False}
        self.phase_s = {"merge_s": 0.0, "entry_checks_s": 0.0, "push_s": 0.0}   # phases(): the batch's seconds
        self.tip = self.pushed_sha = self.version = None
        self.reach: dict | None = None          # push.reach of what it pushed or found landed
        self.message = ""
        self.rounds = 0
        self.cfg: dict | None = None
        self.target_lock = None
        self.tree_lock = None                   # _claim_tree: this batch alone checks out in self.wt
        self.steps = push.Steps(None)           # its steps marked on target_lock: an upgrade goes between them
        self.detail_tip: dict | None = None     # the tip's own failing check, for tip_failed
        self.tip_passed = False                 # the tip passed its checks alone this round
        self.tip_tried = 0                      # leading entries shown not to fix a failing tip (tip_failed)
        self.tip_runs = 0                       # the rerun on the tip (of TIP_RERUNS) that failed last (_tip_ids)
        self.info: dict[int, dict] = {}
        self.settled: dict[int, dict] = {}     # entry index -> the conflicts its replay settled
        self.dropped: dict[int, list] = {}     # entry index -> its commits left out on a landing's conflict resolution
        self.conflicted: set[int] = set()      # entries whose replay hit a conflict it did not settle
        self._settling: tuple[list[str], set, list] = ([], set(), [])   # files, kinds and doc merges of the replay running
        self.rescued: dict[int, str] = {}      # entry index -> its head, replayed again without a blamed entry
        self.culprits: dict[int, tuple] = {}   # entry index -> (cmd, tail): its own head alone fails new tests (_culprits)
        self.unbumped: dict[str, str] = {}     # a head with this batch's version bump -> the replayed head under it
        self.held: dict[int, dict] = {}        # entry index -> the token scope a refused push needs for it
        self.scopes: list[dict] = []           # those refusals: scope, files, entry ids, check (scopehold)
        self.retried = False                   # this round checked the entries after a blamed one (_rescue)
        self.early = False                     # a prefix passed and pushes; the later entries ride the next train (_lands)
        self.rescues = 0                       # such checks in the batch: at most RESCUES
        self.untested: set[int] = set()        # entries no check reached, requeued with no try counted (_rescue)
        self.reran: dict[str, set[str]] = {"head": set(), "tip": set()}   # failing test ids rerun there (_run_ids)
        self.judged: dict[tuple[str, str], bool] = {}   # (head, failing test id) -> new on that head (_judged)
        self.new_ids: dict[str, list[str]] = {}  # a failed check's output tail -> its test ids new on its head (_judged)
        self.flaky: list[dict] = []            # failures whose tests passed on that rerun: {ids, head, cmd}
        self.pre_existing: list[dict] = []     # failures whose tests failed on the tip alone too: {ids, tip, cmd, entry, runs}
        self.fail_rc: dict[str, int] = {}      # a failed check's output tail -> its exit code (_tip_ids)
        self.tip_bad: dict[str, set[str]] = {}  # tip -> test ids failing on it alone: pre-existing in this batch (_tip_excused)
        self.researched = 0                    # searches run again in this round for those (_research, TIP_RESEARCH)
        self.failed_runs: dict[tuple[str, str], tuple[int | None, str]] = {}   # (tree, check) -> a failed run (_check)
        self.yielded_to: list[int] = []        # queue ids of urgent approvals the search stopped for (_yield_now)
        self.checks_at: float | None = None    # when this batch's first check began (_check): the yield grace counts from it
        self.waited: list[int] = []            # urgent approvals that wait for this search's verdict (_yield_now)
        self.full_fail: tuple[str, str] | None = None  # the full head's failure (_judge): a stop carries it (_known_fail)
        self.unrun: dict[str, list[str]] = {}    # a failed check's output tail -> the checks after it that never ran (_rest_check)

    # results

    def _set(self, i: int, status: str, **detail) -> None:
        if isinstance(detail.get("cmd"), str) and detail["cmd"]:
            detail["one_run"] = push.one_pytest_run(detail["cmd"])     # a Check's "pytest" key, lost in the str
        self.status[i], self.detail[i] = status, detail

    def results(self) -> list[dict]:
        """Each entry's outcome; the detail of one whose replay settled conflicts names them
        ("settled": files, "settled_by": kinds), so a check failure after it can be traced to it, and
        that of one whose commits were left out as landed only by a landing that resolved a conflict in
        their lines names them ("dropped_as_resolved": [{commit, as, files}]: _rewritten). A
        pushed or landed entry names its own commit on the branch ("sha": the replayed head that ends
        with it, or the tip it was found on), which a rebase made different from its reviewed head."""
        out = []
        for i, e in enumerate(self.entries):
            st = "scope_held" if i in self.held else self.status.get(i, "requeued")
            r = {"id": e.get("id"), "task": e.get("task"), "status": st,
                 "detail": {**self.detail.get(i, {}), **self.settled.get(i, {}),
                            **({"dropped_as_resolved": self.dropped[i]} if i in self.dropped else {})}}
            if st in ("pushed", "landed") and i in self.landed_at:
                r["sha"] = self.landed_at[i]
            out.append(r)
        return out

    def conflicts(self) -> dict:
        """The round's conflict counts, for the marker and the log: entries replayed, those that hit a
        conflict (also when requeued after it; a rebase stop that is no conflict is none), those whose
        conflicts all settled without judgment and went on, those of them settled by taking both
        sides' changes of different lines ("hunks"), and those sent back (status conflict)."""
        back = {i for i in self.conflicted | set(self.settled) if self.status.get(i) == "conflict"}
        kept = [d for i, d in self.settled.items() if i not in back]
        return {"entries": len(self.entries), "conflicted": len(self.conflicted) + len(self.settled),
                "auto_resolved": len(kept), "by_hunks": sum(1 for d in kept if "hunks" in d["settled_by"]),
                "sent_back": len(back)}

    def _all(self, status: str, outcome: str, message: str = "", keep: tuple = ()) -> str:
        """Every entry not in a status of `keep` gets `status`; returns `outcome`."""
        for i in range(len(self.entries)):
            if self.status.get(i) not in keep and i not in self.held:
                self._set(i, status, **({"message": message} if message and status == "refused" else {}))
        self.message = message or self.message
        if message:
            say(message)
        return outcome

    def stopped(self, why: str) -> str:
        """`ttp push --stop-batch` stopped the push phase before its git push: every entry not landed or
        refused goes back to approved, with no try counted and no backoff (pushq._apply), and the batch is
        never resumed."""
        if self.pushed_sha:
            return "pushed"
        self.yielded_to = []
        say(f"stopped by request: {why}")
        for i in range(len(self.entries)):
            if self.status.get(i) not in ("landed", "refused") and i not in self.held:
                self._set(i, "requeued", stopped=why)
        self.message = f"stopped by request: {why}"
        return "stopped"

    def error(self, e: BaseException) -> str:
        if self.pushed_sha:             # pushed already: that stays the outcome
            return "pushed"
        return self._all("requeued", "error", f"{type(e).__name__}: {e}", keep=("landed", "refused"))

    # the push phase

    def _retargeted(self, now: str) -> str:
        """delivery.push_branch is `now`, not the target this batch (or the batch a reboot cut short,
        rerun on its marker) began with: it stops before another check or a push, and its rows go back
        approved with no try counted (pushq.finalize). pushq.retarget then moves their approvals to the
        new target and the next batch, started on it, lands them; nothing alarms per row. An entry an
        earlier round landed on the old target stays landed only where the new target's tip has it (its
        head or the commit it landed as); else it goes back too, so its work is not lost to the new one."""
        if landed := [i for i, st in self.status.items() if st == "landed"]:
            remote, _, branch = (now or "").partition("/")
            tip = push._fetch(self.repo, remote, branch) if remote and branch else ""
            for i in landed:
                shas = {str(self.entries[i].get("head") or ""), str(self.landed_at.get(i) or "")} - {""}
                if not (tip and any(push.descends(self.repo, h, tip) for h in shas)):
                    self._set(i, "requeued")
                    self.landed_at.pop(i, None)
        return self._all("requeued", "retargeted", keep=("landed",), message=f"delivery.push_branch is {now or '(none)'}, not "
                                                   f"{self.target or '(none)'}: the batch stops and hands its "
                                                   f"entries back for a batch on {now or 'the new target'}")

    def _target_now(self) -> str:
        """delivery.push_branch as remote/branch now, '' when it cannot be read."""
        try:
            return "/".join(push.target(self.p, self.repo))
        except ValueError:
            return ""

    def push_phase(self) -> str:
        """Steps 1-10; the outcome. Every entry has its result when this returns."""
        allowed = self.d.get("push_allowed")
        if not (allowed is None or allowed is True or str(allowed).strip().lower() in ("1", "true", "yes", "on")):
            return self._all("refused", "refused", "this project does not allow pushing (delivery.push_allowed)")
        try:
            checks = push.with_host(tip_fix_check(self.m, push.check_list(push.repo_checks(self.d, self.repo, self.p)[0])),
                                    self.d.get("checks_host"))
            rounds = push.rounds_of(self.d.get("push_rounds"))
            self.cfg = push.bump_of(self.d.get("version_bump"))
            now = "/".join(push.target(self.p, self.repo))
        except ValueError as e:
            return self._all("refused", "refused", str(e))
        if not (self.remote and self.branch) or now != self.target:
            return self._retargeted(now)
        self.target_lock = push.take(self.p, self.remote, self.branch, 0, say=lambda _m: None,
                                     who=f"push batch {self.id}", yield_turn=False)
        if self.target_lock is None:
            who = ", ".join(locks.holders_now(push.lock_paths(self.p, self.remote, self.branch), self.p)) or "another push"
            if not self.express:
                return self._all("requeued", "busy", f"{push.lock_name(self.remote, self.branch)} is busy (held by {who})")
            # An express landing never waits behind a batch: it checks beside it, and its push (no --force)
            # takes only a fast-forward of the tip it checked; a tip the batch moved is another round.
            say(f"{push.lock_name(self.remote, self.branch)} is held by {who}: the express landing checks beside it")
        self.steps = push.Steps(self.target_lock, say)
        why = push.why_refused(self.repo, self.remote, self.branch, push.allow_protected(self.d))
        if why.startswith("refusing"):
            return self._all("refused", "refused", why)
        if why:
            return self._all("requeued", "error", why)
        if isinstance(r := self.m.get("resumes"), dict):   # pushq.start: a rerun of a batch a reboot cut short
            say(f"resuming {r.get('batch')}, cut short by a reboot: entries {r.get('kept')} in its order"
                + (f", {r.get('left_out')} no longer approved left out" if r.get("left_out") else "")
                + "; a check that passed or a test file that passed on the same tree is not run again")
        rnd = 0
        while rnd < rounds:
            rnd += 1
            self.rounds += 1
            if rnd > 1 and (aim := self._target_now()) and aim != self.target:
                return self._retargeted(aim)    # changed while the last round ran: before its next checks
            self.steps.go("rebase", check=True)   # the round's one upgrade wait: each entry's _rebase only relabels
            tip = push._fetch(self.repo, self.remote, self.branch)
            if not tip:
                return self._all("requeued", "error", f"cannot fetch {self.target}", keep=("refused",))
            self.tip = tip
            self.status, self.detail, self.landed_at = {}, {}, {}
            for i, d in self.held.items():
                self._set(i, "scope_held", **d)
            self._prepare(tip)
            try:
                outcome = self._round(tip, self._express_checks(tip, checks) if self.express
                                      else self._smoke_also(tip, checks))
            except envfault.Fault as e:
                # The host, not an entry: every entry goes back to the queue untouched, which holds
                # until the runner is back (pushq.due); the coordinator hears of it once.
                envfault.record(self.p, e.fault, queue=True)
                return self._all("requeued", "env_fault", f"{e}; the batch is held, not failed",
                                 keep=("landed", "refused"))
            except workerloss.Infra as e:
                # The host again (test workers lost twice, each exiting cleanly): every entry goes back
                # to the queue with its approval, retried after a pause (push.WORKER_LOSS_S).
                self.checks["worker_loss"] = {"check": e.check, "tests": e.loss["tests"],
                                              "workers": {str(k): v for k, v in e.loss["workers"].items()}}
                return self._all("requeued", "worker_loss", f"{e}; the batch is held, not failed, and retried later",
                                 keep=("landed", "refused"))
            except syntaxfault.Infra as e:
                # A script outside the change rewritten in place as the check ran it, again on its rerun: the
                # host, never the entries; every one goes back to the queue, retried after syntaxfault.RETRY_S.
                self.checks["script_torn"] = {"check": e.check, "scripts": e.scripts}
                return self._all("requeued", "script_torn", f"{e}; the batch is held, not failed, and retried later",
                                 keep=("landed", "refused"))
            except setupfault.Infra as e:
                # A check that failed before any test ran, again on its reruns (or no free pool slot): the
                # host or its pool, never the entries; every one goes back, retried after setupfault.RETRY_S.
                # A check the queue alerted on reaches here only from the tip alone or a pool (_run_check).
                self.checks["setup_fault"] = {"check": e.check, **e.fault}
                return self._all("requeued", "setup_fault", f"{e}; the batch is held, not failed, and retried later",
                                 keep=("landed", "refused"))
            if outcome == "held":   # a round of its own: each one holds at least one more entry
                rnd -= 1
                say("the rest of the batch goes again without the held entries")
                continue
            if outcome != "moved":
                return outcome
            say(f"{self.target} moved; round {rnd + 1}")
        return self._all("requeued", "moved", f"{self.target} kept moving for {rounds} rounds",
                         keep=("landed", "refused"))

    def _express_checks(self, tip: str, checks: list) -> list:
        """An express landing's checks: the smoke push checks, each pytest one narrowed to the tests the
        entry's diff reaches (testpick.narrow). The full checks run after it lands (postland)."""
        head = str(self.entries[0].get("head") or "") if self.entries else ""
        if not head:
            return checks
        self._checkout(head)   # the tests are read from the entry's own tree, then the round starts on the tip
        try:
            out, lines = testpick.narrow(self.wt, tip, head, checks, checks, self.p.config())
        finally:
            self._checkout(tip)
        for line in lines:
            say(f"express: {line}")
        self._audit_override(checks, out, lines)
        return out

    def _smoke_also(self, tip: str, checks: list) -> list:
        """The landing's smoke checks with the tests its entries' diffs reach added (testpick.also): a
        change's own new tests and the units its files map to run before it lands, not only after, up to
        delivery.smoke_also_max tests. The select plugin marks them for the smoke run's `-m`."""
        cfg = self.p.config()
        todo = testpick.smoke_checks(self.wt, checks, cfg)
        heads = [str(e.get("head") or "") for e in self.entries if e.get("head")]
        if not todo or not heads:
            return checks
        out, notes, cover = list(checks), [], testcover.load(self.p.state)
        for i, files, mark in todo:
            got: list[str] = []
            try:
                for head in heads:
                    self._checkout(head)   # the tests are read from the entry's own tree
                    got += testpick.also(self.wt, tip, head, files, testpick.also_cap(cfg), cover)[0]
            except Exception as e:   # an optional addition: the plain smoke check still runs
                say(f"smoke: no added tests ({e})")
                got = []
            finally:
                self._checkout(tip)
            got = sorted(dict.fromkeys(got))
            if got:
                out[i] = testpick.widen(checks[i], mark, got, self.wt)
                notes.append(f"{checks[i]}: + {len(got)} test units the change reaches")
        for line in notes:
            say(f"smoke: {line}")
        return out

    def _audit_override(self, configured: list, used: list, lines: list) -> None:
        """Record this push's check override (an express landing's narrowed smoke checks) in the batch
        marker and as a handled `push_check_override` event: delivery.push_checks itself stays as set."""
        rec = {"at": time.time(), "configured": [str(c) for c in configured],
               "used": [{"check": str(c), "targeted": bool(getattr(c, "targeted", False))} for c in used],
               "why": list(lines),
               "head": str(self.entries[0].get("head") or "") if self.entries else ""}
        try:
            m = read_dict(self.marker) or self.m
            m["check_override"] = rec
            write_json(self.marker, m)
            self.p.db.x("INSERT INTO events(ts,source,kind,severity,text,status,data) VALUES(?,?,?,?,?,?,?)",
                        (rec["at"], f"push:{self.marker.stem}", "push_check_override", "low",
                         f"express {self.marker.stem} checks {rec['head'][:10]} with "
                         f"{sum(u['targeted'] for u in rec['used'])} of {len(configured)} push checks narrowed to "
                         "the tests its diff reaches; delivery.push_checks unchanged; full checks after landing",
                         "handled", json.dumps(rec, default=str)))
        except Exception as e:   # the audit record never stops the landing
            say(f"express: could not record the check override: {e}")

    def _prepare(self, tip: str) -> None:
        """A clean checkout of `tip` in the batch's own worktree, made anew when broken or dirty."""
        self._claim_tree()
        _sweep_after_push(self.p, self.repo)
        wt = self.wt
        ok = (wt / ".git").exists() and any(
            line == f"worktree {wt}" or (line.startswith("worktree ") and Path(line[9:]).resolve() == wt.resolve())
            for line in _git(self.repo, "worktree", "list", "--porcelain").stdout.splitlines()) and not _rebasing(wt)
        if ok:
            ok = (_git(wt, "checkout", "-q", "--detach", "--force", tip).returncode == 0
                  and _git(wt, "clean", "-fdq").returncode == 0
                  and not _git(wt, "status", "--porcelain").stdout.strip())
        if not ok:
            say(f"preparing a fresh worktree at {wt}")
            _remove_worktree(self.repo, wt)
            wt.parent.mkdir(parents=True, exist_ok=True)
            r = _git(self.repo, "worktree", "add", "-q", "--detach", str(wt), tip)
            if r.returncode != 0:
                raise RuntimeError(f"cannot make the push worktree {wt}: {_last(r.stderr, GIT_ERROR_TAIL)}")
        worktree.prepare(self.p, wt, self.repo)   # the .venv a check like `.venv/bin/python ...` runs

    def _claim_tree(self) -> None:
        """Hold self.wt's lock before anything checks out or cleans there. A batch that checks beside
        another one (an express batch) and finds the tree held takes its own tree, removed at its end
        (release_tree), so neither one's checkout or clean touches the other's files."""
        if self.tree_lock is not None:
            return
        _sweep_own_trees(self.p, self.repo)
        who, shared = f"push batch {self.id}", _tree_lock(self.p, self.wt)
        self.tree_lock = locks.try_take([shared], who, "ttp push --batch")
        if self.tree_lock is not None:
            return
        held = ", ".join(locks.holders_now([shared], self.p)) or "another batch"
        own = self.wt.with_name(f"{self.wt.name}{OWN_TREE}{_safe(self.id)}")
        self.tree_lock = locks.try_take([_tree_lock(self.p, own)], who, "ttp push --batch")
        if self.tree_lock is None:
            raise RuntimeError(f"another process holds the worktree {own}")
        say(f"{self.wt} is in use by {held}: this batch checks in its own tree {own}")
        self.wt = own

    def release_tree(self) -> None:
        """Let go of the worktree; an own tree (OWN_TREE) is removed first."""
        if self.tree_lock is None:
            return
        try:
            if OWN_TREE in self.wt.name:
                _remove_worktree(self.repo, self.wt)
                _forget(_tree_lock(self.p, self.wt))
        finally:
            self.tree_lock.close()
            self.tree_lock = None

    def _checkout(self, head: str) -> None:
        r = _git(self.wt, "checkout", "-q", "--detach", "--force", head)
        if r.returncode != 0 or _git(self.wt, "clean", "-fdq").returncode != 0:
            raise RuntimeError(f"cannot check out {head[:10]} in {self.wt}: {_last(r.stderr, GIT_ERROR_TAIL)}")

    def _round(self, tip: str, checks: list[str]) -> str:
        """One round on `tip`: replay, bump, check, push. "moved" when the tip moved meanwhile."""
        self.tip_passed = False
        self.tip_tried = 0
        self.researched = 0
        self.rescued, self.retried, self.early, self.culprits, self.untested = {}, False, False, {}, set()
        carried = self._replay(tip, checks)
        if not carried:
            return self._close(0, "nothing")
        try:
            heads = {len(carried): self._head(tip, carried, len(carried))}
        except Refused as e:
            for i, _ in carried:
                self._set(i, "refused", message=str(e))
            self.message = str(e)
            say(str(e))
            return self._close(0, "refused")
        k, head, failed = self._judge(tip, carried, heads, checks)
        if failed is not None and (more := self._rescue(tip, carried, k, checks)):
            head = more
        if head is None:
            return self._close(0, "yielded" if self.yielded_to else "tip_failed" if failed is None else "nothing",
                               carried, failed)
        # An express landing never waits for the push lock: it takes it if free, else pushes without it.
        # The push has no --force, so a tip the lock's holder moved is never overwritten ("moved").
        if self.express and self.target_lock is None:   # the batch it ran beside may be done: hold the lock to push
            self.target_lock = push.take(self.p, self.remote, self.branch, 0, say=lambda _m: None,
                                         who=f"push batch {self.id}")
            self.steps = push.Steps(self.target_lock, say)
        _honour_stop()   # the last safe point: from the git push on, a stop request is refused
        self.steps.go("push", check=True)
        t0 = time.monotonic()
        try:
            r = None if push._fetch(self.repo, self.remote, self.branch) != tip else self._push_head(tip, head, k, carried, failed)
        finally:
            self.phase_s["push_s"] += time.monotonic() - t0
        if r is None:
            return "moved"
        if r.returncode != 0:
            if push._fetch(self.repo, self.remote, self.branch) != tip:
                return "moved"
            if self._hold_scoped(tip, carried, r.stderr):
                return "held"
            if hint := ghroute.push_hint(r.stderr):   # no GitHub login here: the host, not the batch
                # Its own outcome, not env_fault: no fault is recorded for it, so nothing holds the
                # queue and the retry waits push_min_gap_s, never the short env gap.
                return self._all("requeued", "no_login", f"push to {self.target} waits: {hint}",
                                 keep=("landed", "refused"))
            self.message = f"push to {self.target} was rejected: {_last(r.stderr, PUSH_ERROR_TAIL)}"
            say(self.message)
            return self._close(0, "rejected", carried)
        self.pushed_sha = head
        outcome = self._close(k, "pushed", carried, failed)
        say(f"pushed {head[:10]} to {self.target}")
        try:
            self.version = self._version(head)
        except Exception:
            pass
        return outcome

    def _hold_scoped(self, tip: str, carried: list, stderr: str) -> bool:
        """A push the remote refused because the credential lacks a token scope (scopehold): hold the
        carried entries whose changes need it, in batch order, so the rest goes again at once. False
        when the refusal is no such one or no entry's changes match it."""
        found = False
        for need in scopehold.classify(stderr):
            ids = []
            for i, _ in carried:
                if i in self.held:
                    continue
                files = scopehold.needs(scopehold.touched(self.repo, tip, str(self.entries[i].get("head"))), need)
                if files:
                    self.held[i] = {"scope": need["scope"], "files": files[:20],
                                    "check": scopehold.check_cmd(self.d, need["scope"])}
                    ids.append(self.entries[i].get("id"))
                    say(f"entry {self.entries[i].get('id')} ({self.entries[i].get('branch')}): held, its "
                        f"{', '.join(files[:3])} needs the token scope `{need['scope']}`")
            if ids:
                found = True
                self.scopes.append({**need, "entries": ids, "check": scopehold.check_cmd(self.d, need["scope"]),
                                    "stderr": _last(stderr, PUSH_ERROR_TAIL)})
        return found

    def _mark_pushing(self, tip: str, head: str, k: int, carried: list, failed: tuple | None) -> None:
        """Record in the marker, before `git push`, what this push lands and what each entry's result
        is if it does. A process that dies between the push and its outcome (a reboot) leaves this
        behind; the queue finds `head` on the branch and settles the batch as pushed from it
        (pushq.finalize), so the push is neither lost nor made twice and its after_push still runs."""
        saved = (dict(self.status), {i: dict(d) for i, d in self.detail.items()}, dict(self.landed_at))
        try:
            self._close(k, "pushed", carried, failed)
            results = self.results()
        finally:
            self.status, self.detail, self.landed_at = saved
        try:
            version = self._version(head)
        except Exception:
            version = None
        m = read_dict(self.marker) or self.m
        m["pushing"] = {"sha": head, "tip": tip, "version": version, "results": results, "at": time.time(),
                        "checks": self.checks, "rounds": self.rounds}
        write_json(self.marker, m)

    def _push_head(self, tip: str, head: str, k: int, carried: list, failed: tuple | None):
        _honour_stop()
        _STOP["pushing"] = True
        try:
            self.marker.with_suffix(push.GIT_PUSH_SUFFIX).touch()   # push.stop_batch refuses from here on
        except OSError:
            pass
        self._mark_pushing(tip, head, k, carried, failed)
        # Without --force the remote takes only a fast-forward of the tip the checks ran on.
        return _git(self.repo, "push", self.remote, f"{head}:refs/heads/{self.branch}")

    def phases(self) -> dict:
        """The seconds of each phase of the push: merge (the replay of every entry, its entry checks and
        upgrade waits included), the push checks and the push itself; after_push adds deploy_s."""
        return {**{k: round(v, 1) for k, v in self.phase_s.items()}, "checks_s": round(self.checks["seconds"], 1),
                "upgrade_wait_s": round(self.steps.waited_s, 1)}

    def _close(self, k: int, outcome: str, carried: list | None = None, failed: tuple | None = None) -> str:
        """Settle every entry once the first `k` carried entries are pushed: the one after them is
        check_failed when `failed` names its failure, and later ones are pushed when _rescue passed them
        without it, else requeued ("untested" when no check ran without it); one whose replay
        settled a conflict by keeping both sides' changes (MERGED_KINDS) is sent back as a conflict
        instead, as that merge may be what fails: such a settlement is kept only when the checks pass. An entry that added nothing on top of carried entries (a
        rider), or conflicted with them, follows them: if they did not go, it is requeued, as it may
        apply to the tip as it is."""
        for n, (i, h) in enumerate(carried or [], 1):
            if n <= k:
                self._set(i, "pushed")
                self.landed_at[i] = h
            elif n == k + 1 and failed and failed[0] not in (STALE, push.NONE_APPLY) \
                    and MERGED_KINDS & set(self.settled.get(i, {}).get("settled_by", [])):
                say(f"entry {self.entries[i].get('id')}: its checks failed after the batch merged both sides' "
                    "changes; sent back for a rebase")
                self.settled[i].pop("approval_carried", None)
                self._set(i, "conflict", files=self.settled[i]["settled"], cmd=failed[0], tail=failed[1])
            elif n == k + 1 and failed:
                self._set(i, "check_failed", cmd=failed[0], tail=failed[1])
            elif i in self.culprits:
                self._set(i, "check_failed", cmd=self.culprits[i][0], tail=self.culprits[i][1])
            elif i in self.rescued and outcome == "pushed":
                self._set(i, "pushed")
                self.landed_at[i] = self.rescued[i]
            elif self.yielded_to:
                self._set(i, "requeued", yielded=True, restarts=self._restarts() + 1,   # stopped for an urgent approval
                          **self._fail_carried(carried, k, failed))
            elif i in self.untested or ((failed or self.early) and not self.retried):
                # after the blamed entry, never checked without it, or after a prefix that passed (_lands)
                self._set(i, "requeued", untested=True)
            else:
                self._set(i, "requeued")
        for i, st in list(self.status.items()):
            after = self.detail[i].pop("_after", 0)   # carried entries before it
            if st == "rider":
                self._set(i, "pushed" if outcome == "pushed" and after <= k else "requeued")
                if outcome == "pushed" and 0 < after <= k:
                    self.landed_at[i] = carried[after - 1][1]
            elif st == "conflict" and after > k:
                self._set(i, "requeued")
        if outcome == "nothing" and "landed" in self.status.values():
            outcome = "landed"
        return outcome

    def _replay(self, tip: str, checks: list[str]) -> list[tuple[int, str]]:
        """Replay every entry in order onto the batch head, which starts at `tip`. Returns the
        carried entries as (index, batch head after it); the others get their status here."""
        carried: list[tuple[int, str]] = []
        h = tip
        self.info, self.settled, self.conflicted, self.dropped = {}, {}, set(), {}
        csdir = self.cfg["changeset_dir"] if self.cfg else ""
        self._faults: list[str] = []    # where each entry before this one raised, "" for one that did not
        took: list[tuple[float, int]] = []
        started = time.monotonic()
        for i, e in enumerate(self.entries):
            t0 = time.monotonic()
            try:
                h = self._replay_one(i, e, h, carried, tip, checks, csdir)
                self._faults.append("")
            except HOST_FAULTS:
                raise
            except Exception as ex:     # one entry's fault takes only it out, never the whole batch
                self._replay_fault(i, e, h, carried, ex)
            took.append((time.monotonic() - t0, i))
        self.phase_s["merge_s"] += time.monotonic() - started
        if took:   # the merge phase's time in the batch log, next to the checks' ttp-suite wall
            slow = ", ".join(f"entry {self.entries[i].get('id')} {s:.0f} s" for s, i in sorted(took, reverse=True)[:3])
            say(f"replayed {len(took)} entries in {time.monotonic() - started:.0f} s ({len(carried)} carried; "
                f"slowest: {slow})")
        return carried

    def _replay_one(self, i: int, e: dict, h: str, carried: list[tuple[int, str]], tip: str, checks: list[str],
                    csdir: str) -> str:
        """Replay entry `i` onto the batch head `h` and give it its status; the batch head after it
        (`h` unless it is carried, when it is also added to `carried`)."""
        sha = str(e.get("head") or "")
        if not re.fullmatch(r"[0-9a-f]{7,64}", sha) or \
                _git(self.repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
            self._set(i, "refused", message=f"the reviewed head {sha[:10] or '(none)'} is not in {self.repo}")
            return h
        base = _git(self.repo, "merge-base", tip, sha).stdout.strip()
        if not base:
            self._set(i, "refused", message=f"{sha[:10]} shares no history with {self.target}")
            return h
        top = sha
        while top != base and re.search(rf"^{push.BUMP_TRAILER}: ",
                                        _git(self.repo, "log", "-1", "--format=%B", top).stdout, re.M):
            parent = _git(self.repo, "rev-parse", "--verify", "--quiet", f"{top}^").stdout.strip()
            if not parent:
                break
            top = parent
        if i in self.held:   # its push needs a token scope the credential lacks (_hold_scoped)
            return h
        if top == base or (on := self._on_tip(tip, base, top, str(e.get("branch") or ""))):
            say(f"entry {e.get('id')} ({e.get('branch')}): already on {self.target}"
                + (f" (carried by {on[:10]})" if top != base and on != tip else ""))
            self._set(i, "landed")
            self.landed_at[i] = tip if top == base else on
            return h
        subjects = [s for s in _git(self.repo, "log", "--no-merges", "--reverse", "--format=%s",
                                    f"{base}..{top}").stdout.splitlines() if s.strip()]
        brings = bool(csdir) and any(f.endswith(".md") for f in _git(
            self.repo, "diff", "--name-only", "--diff-filter=A", base, top, "--", csdir).stdout.split())
        if csdir and (csfile := self.cfg.get("changeset_file") or "") and not brings:
            # an entry that edits the release changeset itself brings its own changeset
            brings = csfile in _git(self.repo, "diff", "--name-only", base, top, "--", csfile).stdout.split()
        self.info[i] = {"subjects": subjects, "changeset": brings, "top": top, "base": base}
        if not checks and (code := push.code_paths(self.repo, base, top)):
            more = f" and {len(code) - 3} more" if len(code) > 3 else ""
            self._set(i, "refused", message=f"no checks configured, and this change touches more than "
                                            f"docs ({', '.join(code[:3])}{more}): " + push.NO_CHECKS)
            return h
        if why := push.scalar_problem(self.d.get("push_exclude_paths")):   # never push unguarded
            self._set(i, "refused", message=f"delivery.push_exclude_paths: {why}")
            return h
        if bad := push.excluded(self.repo, tip, top, push.exclude_list(self.d.get("push_exclude_paths"))):
            self._set(i, "refused", message=push.excluded_refusal(bad, self.target))
            return h
        try:
            public = outscan.public_problem(self.repo, base, top, self.d, self.p)
        except Exception as e:
            public = f"public scan could not run; not pushing: {e}"
        if public:
            self._set(i, "refused", message=public)
            return h
        self._settling = ([], set(), [])
        resolved: dict[str, list[str]] = {}
        own, gone = self._landed(h, base, top, resolved, str(e.get("branch") or ""))
        if hits := self._markers([c for c in own if c not in gone]):
            # A commit with a conflict marker never lands: sent back as a non-textual conflict, its
            # fix runs at standard (conflictfix.tier_for) and rewrites the commits.
            say(f"entry {e.get('id')} ({e.get('branch')}): {hits[0]}: a commit adds a conflict marker")
            self._set(i, "conflict", files=[f"(the rebase stopped: {conflictfix.marker_refusal(hits)})"],
                      onto=h, _after=len(carried))
            return h
        if gone:
            left = len(own) - len(gone)
            say(f"entry {e.get('id')} ({e.get('branch')}): {len(gone)} of its {len(own)} commits are on "
                f"{h[:10]} already (" + ", ".join(f"{c[:10]} as {v[:10]}" for c, v in list(gone.items())[:5])
                + (f", +{len(gone) - 5} more" if len(gone) > 5 else "")
                + (f"); replaying the other {left}" if left else ")"))
        if resolved := {c: v for c, v in resolved.items() if c in gone}:
            self.dropped[i] = [{"commit": c, "as": gone[c], "files": v} for c, v in resolved.items()]
            for c, v in resolved.items():
                say(f"entry {e.get('id')}: left out {c[:10]} as landed by {gone[c][:10]}, which resolved a "
                    f"conflict in its lines of {', '.join(v)} and accounts for every line it adds there")
        new, files = (h, None) if gone and len(gone) == len(own) else self._rebase(h, top, drop=set(gone))
        if files is None and self._settling[0]:
            self.settled[i] = self._settled_now()
            if not gone and all(release_kind(f, self.cfg) for f in self._settling[0]) \
                    and own_diff(self.repo, h, new, self.cfg) != own_diff(self.repo, base, top, self.cfg):
                # Only release files conflicted, so the approval holds only while the change itself
                # is the one reviewed; a replay that changed it goes back as a conflict.
                new, files = h, ["(the rebase settled only release files, but the change's own diff "
                                 "is no longer the approved one)"]
                self.settled.pop(i)
            elif "union" in self._settling[1]:
                if why := self._union_lost(gone, base, top, h, new):
                    new, files = h, [f"(the rebase kept both sides' lines of {', '.join(self._union_files())}, "
                                     f"but {why})"]
                    self.settled.pop(i)
                else:
                    self.settled[i]["approval_carried"] = (
                        f"its only conflicts were in shared docs ({', '.join(self._union_files())}), settled by "
                        "keeping the lines both sides added; its own diff outside them is the approved one")
                    say(f"entry {e.get('id')} ({e.get('branch')}): approval carried: "
                        + self.settled[i]["approval_carried"])
        if files is not None:
            say(f"entry {e.get('id')} ({e.get('branch')}) conflicts with {h[:10]} in {', '.join(files)}")
            self._set(i, "conflict", files=files, onto=h, _after=len(carried))
            if not files[0].startswith("(the rebase"):
                self.conflicted.add(i)
        elif new == h:
            on_tip = h == tip or not any(line.startswith("+") for line in _git(
                self.repo, "cherry", tip, top, base).stdout.splitlines())
            say(f"entry {e.get('id')} ({e.get('branch')}): adds nothing to "
                + (self.target if on_tip else "the entries before it"))
            if on_tip:
                self._set(i, "landed")
                self.landed_at[i] = tip
            else:
                self._set(i, "rider", _after=len(carried))
        elif failed := self._entry_check(new, tip):
            # A quick check (delivery.push_entry_checks) failing on this entry merged onto the batch head
            # sends it back alone, whatever its own push checks' scope; the others go on (the smoke list).
            say(f"entry {e.get('id')} ({e.get('branch')}): its entry check `{failed[0]}` failed; sent back")
            self._set(i, "check_failed", cmd=failed[0], tail=failed[1])
            self._checkout(h)
        else:
            carried.append((i, new))
            self._set(i, "carried")
            return new
        return h

    def _entry_check(self, head: str, tip: str) -> tuple[str, str] | None:
        """Run each delivery.push_entry_checks command (a few seconds each, never scoped by the
        change's paths) on `head`, an entry just replayed onto the batch head: (command, output tail)
        of the first that fails, else None. A command that fails on `tip` alone, runs out of time or
        cannot get its env decides nothing here: the batch's own checks judge it then."""
        cmds = push.check_list(self.d.get("push_entry_checks"))
        if not cmds:
            return None
        t0 = time.monotonic()
        try:
            return self._entry_checks(cmds, head, tip)
        finally:
            self.phase_s["entry_checks_s"] += time.monotonic() - t0

    def _entry_checks(self, cmds: list, head: str, tip: str) -> tuple[str, str] | None:
        bad = self.entry_tip_bad.setdefault(tip, {})
        try:
            env = self._check_env(head)
        except push.runnerenv.Unavailable:
            return None
        for cmd in cmds:
            key = str(cmd)
            if key not in bad:   # once per tip: a command the tip itself fails blames no entry
                self._checkout(tip)
                rc, _, over = _stream(_check_argv(cmd, self.wt, env), self.wt, env=env, timeout=ENTRY_CHECK_S, group=True)
                bad[key] = rc != 0 or over
                if bad[key]:
                    say(f"entry check `{key}` fails on {tip[:10]} alone; the batch's checks decide instead")
            if bad[key]:
                continue
            self._checkout(head)
            rc, tail, over = _stream(_check_argv(cmd, self.wt, env), self.wt, env=env, timeout=ENTRY_CHECK_S, group=True)
            if rc != 0 and not over:
                return key, tail
        self._checkout(head)
        return None

    def _replay_fault(self, i: int, e: dict, h: str, carried: list[tuple[int, str]], ex: Exception) -> None:
        """Entry `i` raised while it was replayed: abort what it left in the worktree and send it
        back as a conflict that is no textual one (its fix rebases it onto `h` by hand), naming the
        error, so the entries after it still go and the error is never every batch's. The batch's
        own fault is raised instead (an error of the whole batch, every entry requeued): the same
        error in every entry so far (two or more), a runtime upgraded under the batch, or a worktree
        it cannot reset."""
        import traceback
        if checkcap.upgrade_fault():
            raise ex
        where = traceback.extract_tb(ex.__traceback__)[-1:]
        at = f" at {Path(where[0].filename).name}:{where[0].lineno}" if where else ""
        why = f"{type(ex).__name__}: {ex}{at}"
        key = f"{type(ex).__name__}{at}"
        if self._faults and all(k == key for k in self._faults):
            raise ex
        self._faults.append(key)
        say(f"entry {e.get('id')} ({e.get('branch')}): the batch could not replay it ({why}); sent back, "
            "the rest goes on")
        carried[:] = [c for c in carried if c[0] != i]
        self.settled.pop(i, None)
        self.dropped.pop(i, None)
        self.conflicted.discard(i)
        try:
            if _rebasing(self.wt):
                _git(self.wt, "rebase", "--abort")
            self._checkout(h)
        except Exception as e2:     # a broken worktree is the batch's fault, not the entry's
            raise ex from e2
        self._set(i, "conflict", files=[f"(the rebase could not run in the batch: {why[:400]})"], onto=h,
                  error=why[:2000], _after=len(carried))

    def _settled_now(self) -> dict:
        """The settled detail of the replay just run: files, kinds and, for shared docs, each one's
        resolution ("doc_merges": _doc_merge)."""
        files, kinds, docs = self._settling
        return {"settled": sorted(set(files)), "settled_by": sorted(kinds), **({"doc_merges": docs} if docs else {})}

    def _doc_merge(self, wt: Path, path: str, onto: str) -> dict | None:
        """The record of a stopped rebase's conflict in shared doc `path` (delivery.mechanical_merge_paths),
        read before it is settled: its conflicting hunks (_doc_hunks, at most 20), the entry's commit
        being replayed and the last commit of `onto` that changed the doc. None for another file."""
        import fnmatch
        if not any(fnmatch.fnmatchcase(path, g) for g in self.mechanical):
            return None
        ours, theirs = _show(wt, STAGE_OURS, path), _show(wt, STAGE_THEIRS, path)
        hunks = (_doc_hunks(ours, _show(wt, STAGE_BASE, path) or b"", theirs)
                 if ours is not None and theirs is not None else None)
        return {"file": path, "hunks": (hunks or [])[:20],
                "commit": _git(wt, "rev-parse", "--verify", "--quiet", "REBASE_HEAD").stdout.strip(),
                "landed": _git(wt, "rev-list", "-1", onto, "--", path).stdout.strip()}

    def _union_files(self) -> list[str]:
        return sorted(set(self._settling[0])) if self._settling else []

    def _union_lost(self, gone: dict, base: str, top: str, onto: str, new: str) -> str:
        """Why a replay onto `onto` that kept both sides' lines of a shared doc (settle_union) does not
        carry the approval of base..top, or "": commits of it left out as landed, or a change of its own
        diff outside delivery.mechanical_merge_paths and the release files (own_diff), or a line of a
        settled doc the change deletes that the union brought back (_union_revived)."""
        if gone:
            return "some of its commits were left out as landed"
        if own_diff(self.repo, onto, new, self.cfg, self.mechanical) != own_diff(self.repo, base, top, self.cfg,
                                                                                 self.mechanical):
            return "the change's own diff outside them is no longer the approved one"
        import fnmatch
        for f in self._union_files():
            if any(fnmatch.fnmatchcase(f, g) for g in self.mechanical) and (
                    ln := self._union_revived(f, base, top, onto, new)) is not None:
                return f"it brings back a line the change deletes from {f}: {ln[:120]!r}"
        return ""

    def _union_revived(self, path: str, base: str, top: str, onto: str, new: str) -> str | None:
        """A non-blank line base..top deletes from `path` that the replay onto..new holds more often
        than a faithful merge would: the onto side's count, plus the change's own net count of it,
        plus the deletions both sides made (each counted once), or None."""
        out = _git(self.repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", "-U0", base, top,
                   "--", path).stdout.splitlines()
        body = out[next((k for k, ln in enumerate(out) if ln.startswith("@@")), len(out)):]   # past the header
        gone = Counter(ln[1:] for ln in body if ln.startswith("-") and ln[1:].strip())
        if not gone:
            return None
        added = Counter(ln[1:] for ln in body if ln.startswith("+"))

        def lines(rev: str) -> Counter:
            r = _git(self.repo, "show", f"{rev}:{path}")
            return Counter(r.stdout.splitlines() if r.returncode == 0 else [])
        at_base, at_onto, got = lines(base), lines(onto), lines(new)
        for ln, n in gone.items():
            both = min(n, max(0, at_base[ln] - at_onto[ln]))
            if got[ln] > at_onto[ln] + added[ln] - n + both:
                return ln
        return None

    def _markers(self, commits: list[str]) -> list[str]:
        """conflictfix.stray_markers of the entry `commits` this batch would replay."""
        return conflictfix.stray_markers(str(self.repo), "--no-walk=unsorted", *commits, timeout=None) if commits else []

    def _on_tip(self, tip: str, base: str, top: str, branch: str = "") -> str:
        """The commit on `tip` that carries the last of base..top's commits when every one is there
        already (_landed), else ""."""
        own, gone = self._landed(tip, base, top, branch=branch)
        if not own or len(gone) < len(own):
            return ""
        order = _git(self.repo, "rev-list", f"{base}..{tip}").stdout.split()   # newest first
        return min(gone.values(), key=lambda c: order.index(c) if c in order else len(order))

    def _landed(self, onto: str, base: str, top: str, resolved: dict[str, list[str]] | None = None,
                branch: str = "") -> tuple[list[str], dict[str, str]]:
        """The commits of base..top (merges aside), and those of them already on `onto`, each with
        the commit there that carries it: one naming it in a REPLAYED trailer (a batch that settled
        its replay, or a squash that carries several), else the landing of another task's approved
        head the entry was built on (push.landed_deps: --onto <tip> <that head>), else one with the same patch (`git patch-id
        --stable`, as git cherry), else a newer rewrite of it (_rewritten: it landed
        conflict-resolved; `resolved` gets those found only through a conflict the landing resolved), else
        a carried copy of another review's commit that landed reworked and that `onto` holds whole
        (_carried_rewrites; `branch` is the entry's own, whose commits are never another's). Replaying such a commit again could only conflict with its own landing. Oldest first; the first
        carrier found wins."""
        own = _git(self.repo, "rev-list", "--reverse", "--no-merges", f"{base}..{top}").stdout.split()
        if not own or base == onto:
            return own, {}
        gone: dict[str, str] = {}
        log = _git(self.repo, "log", "--reverse", "--no-merges", "--format=%x00%H%n%B", f"{base}..{onto}").stdout
        for chunk in log.split("\0")[1:]:
            sha, _, body = chunk.partition("\n")
            for c in re.findall(rf"^{REPLAYED}: ([0-9a-f]{{40,64}})[ \t]*$", body, re.M):
                gone.setdefault(c, sha)
        named = dict(gone)
        if getattr(self, "_heads", None) is None:
            self._heads = push.landed_heads(self.p.db) if getattr(self, "p", None) else {}
        for c, sha in push.landed_deps(self.repo, base, top, onto, self._heads).items():
            gone.setdefault(c, sha)
        if rest := [c for c in own if c not in gone]:
            mine = _patch_ids(self.repo, ["--no-walk=unsorted", *rest])
            theirs = {pid: c for c, pid in reversed(_patch_ids(self.repo, ["--reverse", f"{base}..{onto}"]).items())}
            for c in rest:
                if mine.get(c) in theirs:
                    gone[c] = theirs[mine[c]]
        if rest := [c for c in own if c not in gone]:
            gone.update(_rewritten(self.repo, onto, base, rest, resolved))
        if rest := [c for c in own if c not in gone]:
            gone.update(self._carried_rewrites(onto, rest, named, branch))
        return own, {c: gone[c] for c in own if c in gone}

    def _carried_rewrites(self, onto: str, rest: list[str], named: dict[str, str], branch: str) -> dict[str, str]:
        """{commit: the landing carrying it} for the commits of `rest` an entry carries from another
        review that landed them rewritten (reworked after a conflict or a finding: a new patch, often a
        new subject, so neither patch id nor _rewritten matches the carried copy). A copy is known by the
        author, author date and subject a rebase keeps: shared with a commit a REPLAYED trailer on `onto`
        names (`named`: {commit: the landing naming it}, a committer date no newer than that landing's),
        or with a commit of another branch's approved head whose landing (landed_heads, the review chain)
        is on `onto`. Dropped only when `onto` holds all of the copy's work (_held); one that only partly
        landed is replayed and conflicts as before."""
        mine = _idents(self.repo, "--no-walk=unsorted", *rest)
        key = {(m[0], m[1]): c for c, m in mine.items()}
        found: dict[str, str] = {}
        if named:
            for x, (who, subject, _, _) in _idents(self.repo, "--ignore-missing", "--no-walk=unsorted",
                                                    *named).items():
                c = key.get((who, subject))
                if c and c not in found and _cdate(self.repo, named[x]) >= mine[c][3]:
                    found[c] = named[x]
        heads = self._heads if branch and getattr(self, "p", None) and len(found) < len(rest) else {}
        if heads:   # the entry's own earlier heads are its own work, never carried
            of = push.head_branches(self.p.db, heads)
            heads = {d: sha for d, sha in heads.items() if of.get(d, branch) != branch}
        if heads:
            for x, (who, subject, _, _) in _idents(self.repo, "--ignore-missing", *heads, f"^{onto}").items():
                if (c := key.get((who, subject))) and c not in found:
                    for d, sha in heads.items():
                        if push.descends(self.repo, x, d) and push.descends(self.repo, sha, onto):
                            found[c] = sha
                            break
        return {c: v for c, v in found.items() if _held(self.repo, c, onto, mine[c][2])}

    def _rebase(self, onto: str, top: str, drop: set | frozenset = frozenset()) -> tuple[str, list[str] | None]:
        """Rebase the entry's commits up to `top` onto `onto` in the worktree, settling conflicts that
        need no judgment (the push checks then run on the result, as on any other): (new head, None),
        or (onto, conflicted files) after aborting a real one. The files and kinds settled go to
        self._settling. An entry already on `onto` goes as it is, and one with merges keeps them
        (--rebase-merges): a plain rebase flattens a merge landing and rewrites its commits, so their
        tags drop out. The commits in `drop` (on `onto` already: _landed) are left out of the replay."""
        self.steps.go("rebase")
        wt = self.wt
        version_files = self.cfg["files"] if self.cfg else []
        if push.descends(wt, onto, top):
            self._checkout(top)
            return top, None
        merges = ["--rebase-merges"] if _git(wt, "rev-list", "--merges", "-1", top, f"^{onto}").stdout.strip() else []
        r = _git(wt, "rebase", "--no-keep-empty", *merges, onto, top) if not drop else _git(
            wt, *DROP_CONFIG, "rebase", "--interactive", "--no-keep-empty", *merges, onto, top,
            env={"GIT_SEQUENCE_EDITOR": f"{shlex.quote(sys.executable)} -c {shlex.quote(DROP_TODO)} "
                                        + " ".join(sorted(drop))})
        for _ in range(10000):
            if r.returncode == 0:
                return _git(wt, "rev-parse", "HEAD").stdout.strip(), None
            stopped = _rebasing(wt)
            files = [f for f in _git(wt, "diff", "--name-only", "-z", "--diff-filter=U").stdout.split("\0")
                     if f] if stopped else []
            kinds: set = set()
            docs = [d for f in files if (d := self._doc_merge(wt, f, onto))]
            real = [f for f in files if not settle_release(wt, f, self.cfg, kinds)
                    and not settle(wt, f, version_files, hunks=True, imports=True, kinds=kinds)
                    and not settle_union(wt, f, self.mechanical, kinds)]
            if real or not files:       # a real conflict, or a stop that is no conflict at all
                if stopped:
                    _git(wt, "rebase", "--abort")
                if real and merges and (new := push.squash_merge(wt, onto, top)):
                    # A commit after a merge edits lines the merge resolved; the merge itself is clean.
                    say(f"rebase of {top[:10]} conflicts in {', '.join(real)}, but its merge with {onto[:10]} "
                        f"is clean: carrying that merge as one commit {new[:10]}")
                    self._checkout(new)
                    return new, None
                return onto, real or [f"(the rebase stopped: {_last(r.stderr or r.stdout, GIT_ERROR_TAIL)})"]
            how = ", ".join(SETTLED_WORDS.get(k, k) for k in sorted(kinds)) or "a clean three-way merge"
            say(f"settled {', '.join(files)} ({how})")
            self._settling[0].extend(files)
            self._settling[1].update(kinds)
            self._settling[2].extend(docs)
            if docs:
                say(f"shared docs merged: {doc_merge_text(docs)}")
            _git(wt, "add", "--", *files)
            _commit_replayed(wt)
            r = _git(wt, "rebase", "--continue")
            if r.returncode != 0 and _rebasing(wt) and _git(wt, "diff", "--cached", "--quiet", "HEAD").returncode == 0 \
                    and not _git(wt, "diff", "--name-only", "--diff-filter=U").stdout.strip():
                r = _git(wt, "rebase", "--skip")     # the settled commit became empty (older gits stop)
        _git(wt, "rebase", "--abort")
        return onto, ["(the rebase did not finish)"]

    def _head(self, tip: str, carried: list[tuple[int, str]], k: int) -> str:
        """The head that pushes the first `k` carried entries: their replayed head plus one version
        bump (push.bump's rules), with a batch changeset for the entries that bring none (added to
        the release changeset instead when `changeset_file` is set)."""
        h = carried[k - 1][1]
        cfg = self.cfg
        if not cfg:
            return h
        self._checkout(h)
        if not push.needs_bump(self.wt, tip, cfg):
            return h
        new = push.next_version(self.wt, tip, cfg["files"])
        if new is None:
            return h
        try:
            package = push.set_version(self.wt, cfg["files"], new, cfg["package"])
        except ValueError as e:
            self._checkout(h)
            raise Refused(f"{e}; not pushing") from None

        def subjects(i: int) -> list[str]:
            out = [leakfile.scrub(re.sub(rf"^{re.escape(package)}: ", "", s) if package else s)
                   for s in self.info.get(i, {}).get("subjects") or []]
            return out or ["update"]
        first = subjects(carried[0][0])[-1]
        more = f"; +{k - 1} more" if k > 1 else ""
        title = f"{package}: {new} ({first}{more})" if package else f"{new} ({first}{more})"
        lines = ["; ".join(subjects(i)) for i, _ in carried[:k] if not self.info.get(i, {}).get("changeset")]
        csdir, wrote = cfg["changeset_dir"], False
        if csdir and package and lines and cfg.get("changeset_file"):
            push.release_changeset(self.wt, cfg["changeset_file"], package, lines)
            wrote = True
        elif csdir and package and lines:
            body = (f"`{package}`: {lines[0]}." if len(lines) == 1
                    else f"`{package}`:\n\n" + "\n".join(f"- {s}" for s in lines))
            cs = self.wt / csdir / f"{push._slug(package)}-{push._slug(self.id)}.md"
            cs.parent.mkdir(parents=True, exist_ok=True)
            durable_write(cs, f'---\n"{package}": patch\n---\n\n{body}\n')
            _git(self.wt, "add", "--", str(cs.relative_to(self.wt)))
            wrote = True
        _git(self.wt, "add", "--", *cfg["files"])
        if _git(self.wt, "diff", "--cached", "--quiet").returncode == 0:
            return h
        r = _git(self.wt, "commit", "-q", "-m", f"{title}\n\n{push.BUMP_TRAILER}: {new}")
        if r.returncode != 0:
            self._checkout(h)
            raise Refused(f"delivery.version_bump: the bump commit failed ({_last(r.stderr, GIT_ERROR_TAIL)}); not pushing")
        say(f"bumped {package or 'the version'} to {new} for {k} entr{'y' if k == 1 else 'ies'}"
            + (" with a batch changeset" if wrote else ""))
        bumped = _git(self.wt, "rev-parse", "HEAD").stdout.strip()
        self.unbumped[bumped] = h
        return bumped

    def _version(self, head: str) -> str | None:
        if not self.cfg:
            return None
        show = _git(self.repo, "show", f"{head}:{self.cfg['files'][0]}")
        return push.version_of(show.stdout) if show.returncode == 0 else None

    def _runners(self, cmds: list, env: dict) -> None:
        """Raise envfault.Fault when a check's runner is missing on this host: the batch is held,
        not failed (push_phase)."""
        if fault := envfault.precheck(cmds, self.wt, env):
            raise envfault.Fault(fault)

    def _slot(self, at: str) -> checkcap.Slot:
        """The host-wide checks slot for commit `at`. Its wait is between steps (push.Steps), so an upgrade
        past upgrade.push_hold_min may go then; once it is held the checks step is marked."""
        self.steps.between()
        _STOP["wait"] += 1   # a stop request ends the slot wait too
        try:
            _honour_stop()
            slot = push.check_slot(at, say, checkcap.label(self.p.name, f"push batch {self.id}"),
                                   priority=push.priority_key(self.repo, self.remote, self.branch)
                                   + (" express" if self.express else ""), proj=self.p,   # its own slot beside a batch's
                                   repo=self.repo)
        finally:
            _STOP["wait"] -= 1
        self.steps.go("checks")
        return slot

    def _check_env(self, head: str = "") -> dict:
        """The env the batch's checks run in (push.check_env), in the project's pinned Python env, with
        the project's venv active as `ttp checks` has it (worktree.project_venv). One
        that cannot be made is the host's fault (envfault.Fault: the batch is held, not failed), unless
        `head` changed checks.python_lock itself (runnerenv.changed_by): runnerenv.Unavailable then."""
        cfg = self.p.config()
        lock = push.runnerenv.lock_of(cfg, self.wt)   # the fault's lock when none could be resolved
        # the project's venv, as `ttp checks` turns it on, behind the pinned env's bin: a task's own pass
        # then ran with this python3 (_task_carried)
        base = None
        if not os.environ.get("VIRTUAL_ENV") and (pv := worktree.project_venv(self.p, self.wt)):
            base = {**os.environ, **worktree.venv_env(pv, os.environ.get("PATH", ""))}
        try:
            # an ignored lock a fresh worktree never has is read live from the project root (worktree_lock)
            lock = push.runnerenv.worktree_lock(cfg, self.wt, self.p.root)
            return push.check_env("target", self.tip, self.check_run_dir, self.branch, lock=lock, cfg=cfg, base=base)
        except push.runnerenv.Unavailable as e:
            if head and push.runnerenv.changed_by(self.wt, cfg, self.tip or "", head):
                raise
            raise envfault.Fault(push.runnerenv.fault(lock, e)) from e

    def _check(self, head: str, checks: list[str]) -> tuple[str, str] | None:
        """Check `head` in the worktree: None when it passes, else (command, output tail). The stale
        version guard (push.stale_versions, with `delivery.plugin_version_guard` on) comes first and
        runs no command. A check none of whose failing tests is new on `head` passes (_judged)."""
        todo, env, verdict = Batch._plan(self, head, checks)   # by the class: _check also runs on stand-ins for a Batch
        if not todo:
            return verdict
        tree = pushpass.tree_of(self.wt, head)
        if not (run := self._unpassed(head, todo, env, tree)):
            return None
        self._runners([c for c, _, _ in run], env)
        suite_out: list[str] = []
        claims: list = []   # spill host claims (_spill), closed with the slot
        run = [(c2, eid, parts) for c2, (_, eid, parts) in zip(self._spill([c for c, _, _ in run], head, claims), run)]
        slot, held, waited = self._no_slot(), [False], [0.0]   # the host-wide slot, taken only for what runs here

        def here(slot):   # `slot`, or the host-wide slot once a check (or a spilled one's reruns) runs here
            if held[0]:
                return slot
            slot.close()
            t0 = time.time()
            try:
                slot = self._slot(head)   # raises when a spill host took the checks instead: none held here
            finally:
                waited[0] += time.time() - t0   # its wait is no check time (gatetime.record)
            held[0] = True
            return slot

        def waits():
            return waited[0] + gatetime.lock_waits(env.get("TTP_RUN_DIR"), started)
        light = checklane.light_patterns(self.p.config())

        def own(cmd, slot):   # a check on its own host or a light one here (`claude plugin validate`) takes no
            if push.remote_host(cmd) or checklane.is_light(str(cmd), light):   # host-wide slot (push.run_slot)
                return slot
            return here(slot)
        started, cpu0 = time.time(), checkcap.child_cpu_s()
        slow = Path(self.check_run_dir) / slowtests.FILE if self.check_run_dir else None
        if slow:
            slow.unlink(missing_ok=True)   # this head's run only
        try:
            for n, (cmd, eid, parts) in enumerate(run):
                if not (held[0] or push.remote_host(cmd) or checklane.is_light(str(cmd), light)
                        or (self.researched and (tree, str(cmd)) in self.failed_runs)):
                    slot, cmd = self._held_here(run, n, head, claims, here, slot)
                resume, extra = self._resume(cmd, tree, eid, env, slow)
                if self.researched and (reuse := self.failed_runs.pop((tree, str(cmd)), None)):
                    rc, tail, reused = *reuse, True   # a search run again (_research) judges this tree's failed run again
                    say(f"{head[:10]} failed {cmd} earlier in this batch (tree {tree[:10]}): judging that run again")
                else:
                    cmd, rc, tail, slot = self._run_own(cmd, head, tree, env, extra, own, slot, claims)
                    reused = False
                suite_out.append(tail)
                if rc != 0:
                    say(f"check failed on {head[:10]}: {cmd}{push.where(cmd)}")
                    self.fail_rc[tail] = rc
                    if self._rerun_ids(cmd, rc, tail):
                        slot = here(slot)   # its failing tests rerun here (_judged), a spilled check's too
                    if self._judged(head, cmd, rc, tail, env, slot.env()):
                        if resume:
                            resume.unlink(missing_ok=True)
                        self._passed(cmd)
                        continue
                    if not reused:   # a failing run held the landing as long as a passing one: gatetime flags both
                        gatetime.record(self.p.state, time.time() - started, wait_s=waits())
                    self.unrun[tail] = [str(_here(c)) for c, _, _ in run[n + 1:]]
                    return cmd, tail
                self._passed(cmd)
                if why := pushpass.record(self.p, tree, str(cmd), eid, self.id, parts, head, self.tip or ""):
                    say(f"could not record the pass of {cmd}: {why}")
                if resume:
                    resume.unlink(missing_ok=True)
        finally:
            slot.close()
            for claim in claims:
                claim.close()
            self._spent(started, cpu0)
        self._checked(head, time.time() - started, waits(), slow, suite_out)
        return None

    def _plan(self, head: str, checks: list[str]) -> tuple[list, dict | None, tuple[str, str] | None]:
        """_check's start: `head` checked out, then (the checks to run there, their env, None), or (no
        checks, None, _check's verdict) when none is to run: the stale version guard, a check scope that
        cannot be read, none in scope, or no checks env."""
        if self.checks_at is None:
            self.checks_at = time.time()
        self._checkout(head)
        self.at = head
        stale = push.stale_versions(self.wt, self.tip) if push.version_guard(self.d) else []
        if stale:
            msg = (f"{', '.join(stale)}: this change edits the plugin but keeps the version already on "
                   f"{self.target}; bump it past that (in every manifest, plus a changeset where the "
                   "repository wants one), commit, then rerun")
            say(f"{head[:10]}: {msg}")
            return [], None, (STALE, msg)
        if not checks:
            return [], None, None
        try:
            todo, skipped = push.applicable(self.wt, head, checks, say, self.tip or "")
        except push.ScopeError as e:
            say(f"{head[:10]}: {e}")
            return [], None, (str(e.check), str(e))
        for line in skipped:
            if line not in self.checks.setdefault("skipped", []):
                self.checks["skipped"].append(str(line))
        if not todo and push.outside_scope(checks, skipped):
            say(f"{head[:10]}: {push.OUT_OF_SCOPE}")
            return [], None, None
        if not todo:
            say(f"{head[:10]}: {push.NONE_APPLY}")
            return [], None, (push.NONE_APPLY, "")
        say(f"checking {head[:10]}")
        self.checks["runs"] += 1
        try:
            return todo, self._check_env(head), None
        except push.runnerenv.Unavailable as e:   # its own checks.python_lock edit
            say(f"{head[:10]}: {e}")
            return [], None, ("python env", str(e))

    def _unpassed(self, head: str, todo: list, env: dict, tree: str) -> list:
        """(check, env id, env parts) of each of `todo` that must run on `head`: a pass on the same tree
        and env (pushpass.passed) or one carried over (_carried, _task_carried) is recorded instead."""
        run = []
        for n, cmd in enumerate(todo):
            parts = pushpass.env_parts(self.wt, cmd, env, self.tip or "")
            eid = pushpass.digest(parts)
            if hit := pushpass.passed(self.p, tree, str(cmd), eid):
                say(f"reused pass from {hit.get('batch') or '?'} (tree {tree[:10]}): {cmd}")
                self.checks["reused"] = self.checks.get("reused", 0) + 1
                self._passed(cmd)
            elif carried := self._carried(head, cmd, parts) or self._task_carried(head, cmd, parts, todo[:n], env):
                say(f"{carried}: {cmd}")
                self.checks.setdefault("carried", []).append(f"{carried}: {cmd}")
                self._passed(cmd)
                if why := pushpass.record(self.p, tree, str(cmd), eid, self.id, parts, head, self.tip or "", carried):
                    say(f"could not record the pass of {cmd}: {why}")
            else:
                if why := pushpass.missed(self.p, tree, str(cmd), parts):
                    say(f"not reusing a pass: {why}: {cmd}")
                if self._declined:
                    say(f"not carrying a pass: {self._declined}: {cmd}")
                run.append((cmd, eid, parts))
        return run

    def _resume(self, cmd, tree: str, eid: str, env: dict, slow: Path | None) -> tuple[Path | None, dict]:
        """(the resume file of `cmd` on `tree`, or None; the env it adds): a resumable local check runs
        only the test files an earlier run on the tree did not pass, and notes its slow tests in `slow`."""
        local = pushpass.resumable(cmd) and not push.remote_host(cmd)
        resume = pushpass.resume_file(self.p, tree, str(cmd), eid) if tree and local else None
        extra = pushpass.resume_env(resume, env) if resume else {}
        if slow and local:
            extra |= slowtests.env(slow, {**env, **extra})
        if done := pushpass.resumed(resume) if resume else []:
            say(f"resuming {cmd}: {len(done)} test file(s) passed in an earlier run on tree {tree[:10]}; running the rest")
        if push.remote_host(cmd):
            say(f"running {cmd}{push.where(cmd)}")
        return resume, extra

    def _run_own(self, cmd, head: str, tree: str, env: dict, extra: dict, own, slot, claims: list):
        """Run `cmd` on its host under the slot `own` gives it; a spilled check whose host fails it is
        moved on (_respill) to the next spill host, else here, where a load guard wait tries the spill hosts
        again (_held_here). Returns (the check as run, rc, tail, slot).
        A fault of the check host, not `head`, raises envfault.Fault: push_phase holds the batch. A
        raise closes the slot it took (the caller's finally closes only the one it handed in)."""
        try:
            slot = own(cmd, slot)
            rc, tail = self._run_check(cmd, {**env, **extra, **slot.env()}, env)
            while getattr(cmd, "spilled", False) and (fault := push.remote_fault(cmd, rc, self.wt)):
                cmd = self._respill(cmd, head, fault, claims,   # the next spill host, else here
                                    push.remotecheck.yielded(str(tail or ""), push.remote_host(cmd)))
                slot, cmd = self._held_here([(cmd, None, None)], 0, head, claims, lambda s, c=cmd: own(c, s), slot,
                                            checkspill.after_s(self.p.config()))
                rc, tail = self._run_check(cmd, {**env, **slot.env()}, env)
            if fault := push.remote_fault(cmd, rc, self.wt, str(tail or "")):
                raise envfault.Fault(fault)
        except BaseException:
            slot.close()
            raise
        if rc != 0 and tree:
            self.failed_runs[(tree, str(cmd))] = (rc, tail)
        return cmd, rc, tail, slot

    def _checked(self, head: str, took_s: float, wait_s: float, slow: Path | None, suite_out: list[str]):
        """_check's record of a head that passed: its check time, its slow tests and its suite cost."""
        push.record_check_s(self.p, took_s, wait_s)
        for line in slowtests.lines(slow) if slow else []:
            say(line)
        try:
            suitecost.record(self.p.db, self.id, head, self._version(head), "\n".join(suite_out))
        except Exception as e:   # a cost note never fails a batch
            say(f"suite cost not recorded: {e}")
        return None

    def _spill(self, cmds: list, head: str, claims: list, held: bool = False) -> list:
        """`cmds` with those that may spill sent to a spill host (checkspill.spill_run, with its worker grant, as
        `ttp checks` spills them), the rest here; its claim joins `claims`. Never fails the batch."""
        try:
            claim, out = checkspill.spill_run(self.p, self.p.config(), cmds, say,
                                              f"push batch {self.id} checks on {head[:10]}", self.spill_off,
                                              held=held)
        except Exception as e:   # the spill hosts are a speed-up: the checks run here instead
            say(f"spill hosts not tried ({e}): the checks run here")
            return cmds
        if claim is not None:
            claims.append(claim)
        return out

    def _held_here(self, run: list, n: int, head: str, claims: list, here, slot, every: float | None = None):
        """_check's (`here(slot)`, run[n]'s check); while the load guard holds it there (testslots.load_spill, a
        try per `every` s), the spill hosts are tried again and run[n:] moves to the first that takes them (its
        claim joins `claims`)."""
        def move():
            k = len(claims)   # a new claim, not a check pinned to its own host, is a move
            got = self._spill([c for c, _, _ in run[n:]], head, claims, held=True)
            return [(c, eid, parts) for c, (_, eid, parts) in zip(got, run[n:])] if len(claims) > k else None
        try:
            with testslots.load_spill(move, every):
                return here(slot), run[n][0]
        except testslots.Spilled as moved:
            run[n:] = moved.got
            say(f"push batch {self.id} checks on {head[:10]}: moved to spill host {claims[-1].host} "
                "while the load guard held them here")
            return slot, run[n][0]

    def _respill(self, cmd, head: str, fault: dict, claims: list, gave_way: bool = False):
        """Check `cmd`, whose spill host failed (`fault`: ssh or the host, never the change), on the next spill
        host free, else here: the host's fault never fails or holds the batch. A host faulting
        checkspill.HOST_FAULT_TRIES times is kept off the rest of the batch (spill_off). `gave_way`: it yielded to
        a device job, so the host is kept off this batch as a busy one, never a faulty one."""
        host, was = push.remote_host(cmd), getattr(cmd, "was", cmd)
        self.spill_off = checkspill.spill_off_add(self.spill_off, host, not gave_way, cfg=self.p.config(), busy=gave_way)
        say(f"spill host {host} could not run {was} ({fault.get('why') or 'ssh or the host failed'}): "
            "trying the next spill host, else here")
        nxt = self._spill([was], head, claims)[0]
        return nxt if push.remote_host(nxt) else was

    def _rest_check(self, head: str, checks: list[str], fail: tuple[str, str]) -> tuple[str, str] | None:
        """`head`, a prefix of a head that failed `fail` in full, whose new failing tests in it passed on
        `head` alone (_ids_check): run only the checks that never ran on that head (self.unrun), as each
        one before it passed there (a test that passed on the longer head counts as passing on its prefix).
        Not known (no full run of that head in this batch): `head` is checked in full. None when they pass."""
        if (unrun := self.unrun.get(fail[1])) is None:
            return self._check(head, checks)
        rest = [c for c in checks if str(c) in unrun]
        say(f"{head[:10]}: {'only ' + ' '.join(map(str, rest)) + ' left' if rest else 'no check left'} after {fail[0]}")
        f = self._check(head, rest)
        return None if f and f[0] == push.NONE_APPLY else f

    def _spent(self, started: float, cpu0: float) -> None:
        """Tally a check run's wall seconds and the CPU seconds of the processes it waited for (a spilled
        run counts only its ssh here, not the host's CPU) into self.checks (push_batches check_s, check_cpu_s)."""
        self.checks["seconds"] = round(self.checks["seconds"] + time.time() - started, 1)
        self.checks["cpu_s"] = round(self.checks.get("cpu_s", 0.0) + checkcap.child_cpu_s() - cpu0, 1)

    def _no_slot(self) -> checkcap.Slot:
        """No slot here: every check spilled. The checks step is marked as _slot marks it."""
        self.steps.between()
        self.steps.go("checks")
        return checkcap.Slot()

    def _passed(self, cmd) -> None:
        """Note a check that passed (ran, reused or carried) in checks.passed: its script_torn count clears (pushq)."""
        if str(cmd) not in self.checks.setdefault("passed", []):
            self.checks["passed"].append(str(cmd))

    def _run_check(self, cmd, run_env: dict, env: dict) -> tuple[int | None, str]:
        """Run one check in the worktree: (exit code, output tail). A failure whose only failures are lost
        test workers runs once more (workerloss); lost again, every worker exiting cleanly, it raises
        workerloss.Infra: the host, never a failure of the batch's entries. A failure on a transient syntax
        error in a script outside the change runs once more too (syntaxfault); so again, it raises
        syntaxfault.Infra. One that failed before any test ran runs again up to setupfault.RERUNS times (a pool
        with no free slot not at all); still so, it raises setupfault.Infra, unless the check is one whose
        setup_fault holds the queue already alerted on (self.isolate) and it ran on a head with entries: then
        its setup fault is that head's failed check, so the entry search isolates the entry it follows (the
        tip alone failing so too, or a pool fault, still raises it: no entry's own)."""
        collect = workerloss.Collector()

        def once():
            collect.reset()
            return _stream(_check_argv(cmd, self.wt, run_env), self.wt, env=run_env, pass_fds=checkdirs.inherited(),
                           collect=collect, urgent_mark=self._urgent_mark())
        reruns = torn = setup = 0
        while True:
            rc, tail, _ = once()
            if rc == 0 or push.remote_host(cmd) and (not getattr(cmd, "spilled", False)
                                                    or rc == push.remotecheck.FAULT_RC):
                return rc, tail   # a spilled check's infra reruns run again on its spill host; its host fault: _check
            if found := syntaxfault.transient(collect.text(), self.wt, self.tip):
                if torn:
                    raise syntaxfault.Infra(found, str(cmd))
                torn = 1
                say(syntaxfault.rerun_line(found, str(cmd)))
                time.sleep(syntaxfault.SETTLE_S)
                continue
            if rc != push.BUSY and (fault := setupfault.found(collect.setup, self.wt)):
                if fault["kind"] == "pool" or setup >= setupfault.RERUNS:
                    if fault["kind"] == "setup" and str(cmd) in self.isolate and self.at != self.tip:
                        say(setupfault.isolate_line(fault, str(cmd)))
                        return rc, f"{setupfault.isolate_line(fault, str(cmd))}\n{tail}"
                    raise setupfault.Infra(fault, str(cmd))
                setup += 1
                say(setupfault.rerun_line(fault, str(cmd), setup))
                continue
            loss = workerloss.lost(collect.text())
            if reruns >= workerloss.RERUNS:
                if workerloss.infra(loss):
                    raise workerloss.Infra(loss, str(cmd))
                return rc, tail
            if not workerloss.only(loss):
                return rc, tail
            reruns += 1
            self.checks["worker_loss_reruns"] = self.checks.get("worker_loss_reruns", 0) + 1
            say(workerloss.rerun_line(loss, str(cmd)))

    def _carried(self, head: str, cmd, parts: dict) -> str:
        """The record line (verdictcarry.line) of a pass of `cmd` a batch recorded on another tip that
        carries to `head` on this one, or "": the same change, and nothing the check covers changed."""
        exclude = push.exclude_list(self.d.get("push_exclude_paths"))
        for e in pushpass.carriable(self.p, str(cmd), parts)[:CARRY_TRIES]:
            if e["tip"] == self.tip:
                continue   # the same tip: only an exact tree match (pushpass.passed) reuses it
            delta = verdictcarry.carry(self.wt, cmd, e["tip"], e["head"], self.tip or "", head, exclude)
            if delta is not None:
                return verdictcarry.line(e["head"], delta)
        return ""

    def _bump_only(self, head: str) -> str | None:
        """The replayed head under `head` when `head` is it plus this batch's own version bump (_head)
        touching only delivery.version_bump's files and changesets, or `head` itself with no such bump;
        None when the bump commit changed anything else or cannot be read."""
        under = self.unbumped.get(head)
        if under is None:
            return head
        names = verdictcarry._names(self.wt, under, head)
        if names is None or not self.cfg:
            return None
        own = {*(self.cfg.get("files") or ()), *([self.cfg["changeset_file"]] if self.cfg.get("changeset_file") else [])}
        csdir = (self.cfg.get("changeset_dir") or "").strip("/")
        return under if all(f in own or (csdir and f.startswith(csdir + "/")) for f in names) else None

    def _task_carried(self, head: str, cmd, parts: dict, before: list, env: dict) -> str:
        """The record line of a full pass of `cmd` a task's own `ttp checks` recorded (pushpass.task_carriable:
        the same push checks in order, never a targeted run or a single command's suite pass) that carries
        to `head` under verdictcarry's rule, or "". It is judged on the replayed head under this batch's
        version bump (_bump_only): the bump is the batch's own mechanical edit of the version files and a
        changeset, so the change's patch must match the one that passed and the upstream delta must miss
        what the check covers; a batch of several entries has another patch than any one task's."""
        self._declined = ""   # why none carried, for the batch's log
        if cmd == STALE:
            return ""
        cmds = [*before, cmd]
        if not (cands := pushpass.task_carriable(self.p, self.wt, cmds, parts, env)):
            self._declined = pushpass.task_miss(self.p, self.wt, cmds, parts, env)
            return ""
        run = cands[0].get("run") or "?"
        if not (under := self._bump_only(head)):
            self._declined = f"the task's own ttp checks run {run}: this batch changes more than one entry and its version bump"
            return ""
        exclude = push.exclude_list(self.d.get("push_exclude_paths"))
        for e in cands[:CARRY_TRIES]:
            delta = verdictcarry.carry(self.wt, cmd, e["tip"], e["head"], self.tip or "", under, exclude)
            if delta is not None:
                return f"{verdictcarry.line(e['head'], delta)} (the task's own ttp checks run {e.get('run') or '?'})"
        self._declined = (f"the task's own ttp checks run {run}: its patch differs from this head's, or the "
                          "upstream delta since its tip touches what the check covers")
        return ""

    def _rerun_ids(self, cmd, rc: int | None, tail: str, cap: int = RERUN_IDS) -> list[str]:
        """The failing pytest ids of a failed check to rerun (rerun_ids)."""
        return rerun_ids(cmd, rc, tail, cap)[0]

    def _run_ids(self, at: str, cmd, ids: list[str], where: str, env: dict, slot_env: dict) -> tuple[int | None, str]:
        """Run only `ids` of check `cmd` once at commit `at`: the check's own command, its other tests
        deselected by full node id (gatejudge.select_env: a same-named test in another file never runs),
        killed after delivery.push_rerun_s. An id the collection there does not have is said in the batch
        log and kept in the marker's checks["not_collected"]. (pytest's exit code, None when it ran out of
        time; the output tail)."""
        cmd = _here(cmd)   # only a check's first full run spills: every rerun runs here
        self.reran.setdefault(where, set()).update(ids)
        self._checkout(at)
        self.checks["reruns"] = self.checks.get("reruns", 0) + 1
        run_env = {**env, **gatejudge.select_env(ids, env, str(self.wt)), **slot_env}
        rc, tail, late = _stream(_check_argv(cmd, self.wt, run_env), self.wt, env=run_env,
                                 timeout=_seconds(self.d.get("push_rerun_s"), RERUN_S), group=True,
                                 pass_fds=checkdirs.inherited(), urgent_mark=self._urgent_mark())
        gone = gatejudge.not_collected(tail)
        if gone:
            say(f"not collected on {at[:10]}, so not rerun there: {' '.join(gone)}")
            self.checks["not_collected"] = sorted(set(self.checks.get("not_collected", [])) | set(gone))
        return (None if late else rc), tail

    def _judged(self, head: str, cmd, rc: int | None, tail: str, env: dict, slot_env: dict) -> bool:
        """A failed check judged as `ttp checks` judges one (gatejudge.judge): its failing tests (_rerun_ids)
        not yet judged at this `head` rerun once there, those failing again on the tip (the base) up to
        TIP_RERUNS times, on this host; a base result saved for the tip on this host counts without a rerun,
        and a quarantined test the batch does not touch is excused at once. True when none is new on
        `head`: each flaky (passed on the rerun: quarantined, the marker's flaky_tests), pre-existing (failed
        on the tip too: the marker's pre_existing) or quarantined. The check then counts as passed in this
        batch only: no pass is recorded for the tree. Else the new ids are kept for the search
        (self.new_ids, _ids_check) and the failure stands; a rerun that cannot tell keeps it too. Tests the
        tip fails on its own (_excused) count toward no cap: more than RERUN_IDS others stand unrerun."""
        ids, why = rerun_ids(cmd, rc, tail, TIP_IDS)
        others = [i for i in ids if i not in self._excused()]
        if len(others) > RERUN_IDS:
            why = f"{len(others)} of its failing tests are not the tip's own, over the cap of {RERUN_IDS}"
        if why:
            say(f"not judging the failing tests of {cmd} on {head[:10]}: {why}")
            return False
        todo = [i for i in ids if (head, i) not in self.judged and i not in self._excused()]
        if todo:
            say(f"judging the {len(todo)} failing test(s) on {head[:10]}: a rerun there, then on the tip "
                f"{(self.tip or '')[:10]} the ones failing again: {' '.join(todo)}")
            try:
                v = self._verdict(head, _here(cmd), todo, env, slot_env)   # reruns here, as its local original
            finally:
                self._checkout(head)
            for line in gatejudge.lines(v):
                say(line)
            for i in todo:
                self.judged[(head, i)] = i in v["new"] or i in v["busy"]
        new = [i for i in ids if i not in self._excused() and self.judged[(head, i)]]
        if new:
            self.new_ids[tail] = new
            say(f"new on {head[:10]}, the failure stands: {' '.join(new)}")
            return False
        say(f"none of the failing tests is new on {head[:10]}: the batch goes on")
        return True

    def _verdict(self, head: str, cmd, ids: list[str], env: dict, slot_env: dict) -> dict:
        """gatejudge.judge of `ids` of check `cmd` at `head`, its base the tip (checks.judge false: no base and
        no quarantine, only the rerun at `head`). Records the flaky ones (quarantine, flaky_tests) and the
        pre-existing ones (pre_existing)."""
        s, now = gatejudge.settings(self.p.config()), time.time()
        base, where = (self.tip or "") if s["on"] else "", gatejudge.host()
        diff = _git(self.wt, "diff", "--name-only", f"{base}..{head}") if base else None
        changed = diff.stdout.split() if diff is not None and diff.returncode == 0 else None

        def touched(i: str) -> bool:   # the batch touches the test's file (unknown, or judging off: it does)
            f = i.partition("::")[0]
            return changed is None or any(x == f or x.endswith("/" + f) for x in changed)

        def run(at: str, sel: list[str]) -> tuple[int | None, str]:
            if at == "head":
                return self._run_ids(head, cmd, sel, "head", env, slot_env)
            got: tuple[int | None, str] = (None, "")
            for n in range(1, TIP_RERUNS + 1):   # one failing run on the tip makes it pre-existing
                got = self._run_ids(base, cmd, sel, "tip", env, slot_env)
                self.checks["tip_reruns"] = self.checks.get("tip_reruns", 0) + 1
                self.tip_runs = n
                if got[0] != 0:
                    break
            return got
        v = gatejudge.judge(ids, run, self.p.state, base, where, now, touched, tries=0, base_first=False)
        if v["flaky"]:
            self.flaky.append({"ids": v["flaky"], "head": head, "cmd": str(cmd)})
            self.checks["flaky"] = True
        if v["flaky"] and s["on"]:
            gatejudge.quarantine(self.p.state, [i for i in v["flaky"] if i not in gatejudge.before_fix(self.p, v["flaky"], head)],
                                 {"head": head, "check": str(cmd), "host": where,
                                 "batch": self.id}, now, s["days"])
        if base and base == self.tip:
            # The leak scan blocks even when the tip fails it too; any other test the tip fails on its own
            # (another way than here, or here being the tip) is the tip's, not the batch's (_tip_excused).
            hard = [i for i in v["pre_existing"] + v["quarantined"] if self._hard(i)]
            v["pre_existing"] = [i for i in v["pre_existing"] if i not in hard]
            v["quarantined"] = [i for i in v["quarantined"] if i not in hard]
            v["new"] = v["new"] + hard
            if hard:
                say(f"the leak scan blocks even when the tip fails it too: {' '.join(hard)}")
            own = v["other_failure"] if head != base else v["new"] + v["pre_existing"]
            gone = set(self._tip_excused(base, [i for i in own if i not in v["busy"]], cmd,
                                         "checked alone" if head == base else "another way than on this head"))
            v["new"] = [i for i in v["new"] if i not in gone]
            v["proven"] = [i for i in v["proven"] if i not in gone]
            v["pre_existing"] = [i for i in v["pre_existing"] if i not in gone]
        if v["pre_existing"]:
            self.pre_existing.append({"ids": v["pre_existing"], "tip": base, "cmd": str(cmd), "entry": None,
                                      "head": head, "runs": self.tip_runs, "of": TIP_RERUNS})
        return v

    def _hard(self, test_id: str) -> bool:
        """A failing test never excused because the tip fails it too: delivery.push_hard_tests (HARD_TESTS, the
        leak scan). plugin validate and every other check that is no plain pytest run have no ids, so they block."""
        rx = self.d.get("push_hard_tests") or HARD_TESTS
        try:
            return bool(re.search(rx, test_id, re.I))
        except (re.error, TypeError):
            return bool(re.search(HARD_TESTS, test_id, re.I))

    def _excused(self) -> set[str]:
        """The test ids the round's tip fails on its own (_tip_excused): failing on a head, they block nothing."""
        return self.tip_bad.get(self.tip or "", set())

    def _tip_excused(self, tip: str, ids, cmd, why: str) -> list[str]:
        """Test ids `ids` of check `cmd` failed on `tip` alone: those not yet known and not hard (_hard) are
        pre-existing for this batch (self.tip_bad, the marker's pre_existing, one log line): no entry is blamed
        for them and they block no push. A test failing on a head and passing on the tip still blocks.
        Returns the ids added."""
        new = [i for i in sorted({str(i) for i in ids or []} - self.tip_bad.get(tip, set())) if not self._hard(i)]
        if not new:
            return []
        self.tip_bad.setdefault(tip, set()).update(new)
        self.pre_existing.append({"ids": new, "tip": tip, "cmd": str(cmd), "entry": None, "tip_alone": why,
                                  "runs": self.tip_runs, "of": TIP_RERUNS})
        say(f"pre-existing in this batch: the tip {tip[:10]} fails these tests on its own ({why}), so no entry "
            f"is blamed for them and they block no push: {' '.join(new)}")
        return new

    def _research(self, tip: str, before: set[str], tf: tuple[str, str] | None = None, why: str = "") -> bool:
        """The search reached the tip failing on its own. Its failing tests in `tf` (cmd, output tail) become
        the tip's (_tip_excused). True when the tip's own tests grew since `before` and fewer than TIP_RESEARCH
        searches ran again this round: _judge then searches again with them excused, each failed run of a
        tree judged again once (_check), not run again. False: the batch ends tip_failed (a hard or non-pytest
        failure, or nothing new)."""
        if tf is not None:
            self._tip_excused(tip, self._rerun_ids(tf[0], self.fail_rc.get(tf[1]), tf[1], TIP_IDS), tf[0], why)
        if not self._excused() - before or self.researched >= TIP_RESEARCH:
            return False
        self.researched += 1
        self.tip_tried = 0
        say(f"searching again with the tip's own failing tests excused ({self.researched} of {TIP_RESEARCH})")
        return True

    def _known_excused(self, tip: str, known: dict) -> bool:
        """A tip the queue knows fails on its own (pushq._known_bad) only in the test ids it recorded, none
        hard: those are the tip's own in this batch (_tip_excused) and the tip is searched as any other."""
        ids = [str(i) for i in known.get("ids") or [] if i]
        if not ids or any(self._hard(i) for i in ids) or not pushpass.rerunnable(str(known.get("cmd") or "")):
            return False
        self._tip_excused(tip, ids, known.get("cmd"), "in earlier batches")
        return True

    def _ids_check(self, head: str, fail: tuple[str, str], ids: list[str]) -> tuple[str, str] | bool | None:
        """A split probe of `head`: only the tests `ids` new in failure `fail` (_judged), not its whole suite.
        None when they pass, are not there, or none failing is new on `head` (_judged); (command, output
        tail) when one is new there; False when the probe cannot tell (out of time, another exit): the
        full checks decide then."""
        cmd = fail[0]
        try:
            env = self._check_env(head)
        except push.runnerenv.Unavailable:   # `head` edited the lock: the full checks decide
            return False
        self._runners([_here(cmd)], env)
        slot = self._slot(head)
        started, cpu0 = time.time(), checkcap.child_cpu_s()
        try:
            say(f"split probe of {head[:10]}: only {' '.join(ids)}")
            self.checks["id_probes"] = self.checks.get("id_probes", 0) + 1
            rc, tail = self._run_ids(head, cmd, ids, "probe", env, slot.env())
            if rc in (0, NO_TESTS):
                return None
            if rc != 1:
                say(f"the split probe of {head[:10]} " + ("ran out of time" if rc is None else f"exited {rc}")
                    + ": the full checks decide")
                return False
            self.fail_rc[tail] = rc
            return None if self._judged(head, cmd, rc, tail, env, slot.env()) else (cmd, tail)
        finally:
            slot.close()
            self._spent(started, cpu0)

    def _tip_ids(self, tip: str, fail: tuple) -> tuple[str, str] | bool | None:
        """The search is about to blame an entry for a failed check: rerun only its failing tests
        (_rerun_ids) on `tip`, without the batch, up to TIP_RERUNS times. (cmd, tail) when one rerun fails
        there (the failure is the tip's own, flaky or already failing, not the entry's), True when every
        rerun passes or the tests are not on the tip (the entry's own failure), None when that cannot tell
        (no such ids, ids rerun on the tip in this batch already, a rerun out of time or one pytest ends
        with neither). Up to TIP_IDS failing tests rerun here, more than a head reruns (RERUN_IDS): the tip
        fails many of them on its own often enough, and those it fails are excused (_research). A failure whose new tests are known (_judged: self.new_ids) is judged on those alone,
        as the others failed on the tip or were excused already. Base results saved for the tip on this
        host (gatejudge) count without a rerun: all passing there, True. The batch log and the marker's
        checks["tip_reruns"] keep the counts."""
        cmd = fail[0]
        ids = self.new_ids.get(fail[1]) or [i for i in self._rerun_ids(cmd, self.fail_rc.get(fail[1]), fail[1], TIP_IDS)
                                            if i not in self._excused()]
        if not ids:
            return None
        saved = gatejudge.saved_base(self.p.state, gatejudge.host(), tip, ids, time.time())
        if len(saved) == len(ids) and not any(saved.values()):
            say(f"they passed on the tip {tip[:10]} when the batch judged them: {' '.join(ids)}")
            return True
        if self.reran["tip"] & set(ids):
            return None
        say(f"rerunning the {len(ids)} failing test(s) on the tip {tip[:10]} alone, up to {TIP_RERUNS} times: "
            f"{' '.join(ids)}")
        env = self._check_env()
        self._runners([_here(cmd)], env)
        slot = self._slot(tip)
        try:
            for n in range(1, TIP_RERUNS + 1):
                rc, tail = self._run_ids(tip, cmd, ids, "tip", env, slot.env())
                self.checks["tip_reruns"] = self.checks.get("tip_reruns", 0) + 1
                if rc == 1:
                    say(f"they failed on the tip {tip[:10]} on rerun {n} of {TIP_RERUNS}")
                    self.tip_runs = n
                    return cmd, tail
                if rc == NO_TESTS:
                    say(f"they are not on the tip {tip[:10]}")
                    return True
                if rc != 0:
                    say(f"rerun {n} on the tip {tip[:10]} " + ("ran out of time" if rc is None else f"exited {rc}"))
                    return None
        finally:
            slot.close()
        say(f"they passed {TIP_RERUNS} of {TIP_RERUNS} reruns on the tip {tip[:10]}")
        return True

    def _caps(self, head: str, checks: list[str], plain: str) -> tuple[str, str] | bool | None:
        """A cap probe of `head`: only the prompt size cap tests (delivery.push_cap_tests) of each check
        that is one plain pytest run (pushpass.resumable), seconds instead of the whole suite. None when
        they pass, (command, output tail) when they fail only on cap tests (conflictfix.cap_failure),
        False when it cannot tell (no such check, a stale version, another failure): the full checks
        decide then. Each probe is recorded on the tree of `plain`, the replayed entries before their
        bump, and one known there is not run again (pushpass.probe_known), also after a reboot."""
        rx = self.d.get("push_cap_tests") or conflictfix.CAP_TESTS
        try:
            re.compile(rx)
        except (re.error, TypeError):
            rx = conflictfix.CAP_TESTS
        if not checks:
            return False
        self._checkout(head)
        if push.version_guard(self.d) and push.stale_versions(self.wt, self.tip):
            return False
        try:
            todo, _ = push.applicable(self.wt, head, checks, lambda _m: None, self.tip or "")
        except push.ScopeError:
            return False
        todo = [c for c in todo if pushpass.resumable(c)]
        if not todo:
            return False
        try:
            env = self._check_env(head)
        except push.runnerenv.Unavailable:
            return False
        self._runners(todo, env)
        tree, slot, started = pushpass.tree_of(self.wt, plain), None, time.time()
        try:
            for cmd in todo:
                label = f"caps {rx}: {cmd}"
                eid = pushpass.env_id(self.wt, cmd, env, self.tip or "")
                if hit := pushpass.probe_known(self.p, tree, label, eid):
                    ok, tail = bool(hit.get("ok")), str(hit.get("tail") or "")
                    say(f"cap probe of {head[:10]} {'passed' if ok else 'failed'} in {hit.get('batch') or '?'} "
                        f"(tree {tree[:10]}); not run again: {cmd}")
                    self.checks["cap_reused"] = self.checks.get("cap_reused", 0) + 1
                else:
                    if slot is None:
                        slot = self._slot(head)
                        started, cpu0 = time.time(), checkcap.child_cpu_s()
                    say(f"cap probe of {head[:10]}: {cmd}")
                    run_env = {**env, **pushpass.select_env(rx, env, root=str(self.wt)), **slot.env()}
                    rc, tail, _ = _stream(_check_argv(cmd, self.wt, run_env), self.wt, env=run_env,
                                          pass_fds=checkdirs.inherited(), urgent_mark=self._urgent_mark())
                    if fault := push.remote_fault(cmd, rc, self.wt, str(tail or "")):
                        raise envfault.Fault(fault)
                    ok = rc in (0, NO_TESTS)
                    self.checks["cap_probes"] = self.checks.get("cap_probes", 0) + 1
                    if why := pushpass.probe_record(self.p, tree, label, eid, ok, tail, self.id):
                        say(f"could not record the cap probe of {cmd}: {why}")
                if not ok:
                    return (cmd, tail) if conflictfix.cap_failure(tail, rx, push.one_pytest_run(cmd)) else False
        finally:
            if slot is not None:
                slot.close()
                self.checks["cap_seconds"] = round(self.checks.get("cap_seconds", 0.0) + time.time() - started, 1)
                self.checks["cpu_s"] = round(self.checks.get("cpu_s", 0.0) + checkcap.child_cpu_s() - cpu0, 1)
        return None

    def _cap_search(self, tip: str, carried: list, heads: dict, checks: list[str], cap: tuple):
        """_judge's search of a combined head whose cap probe (_caps) failed only on prompt size cap
        tests (`cap`): the search runs on cap probes alone, then one full check of the longest prefix
        that passed them: the entry that breaks a cap goes back to be trimmed (pushq's trim requeue)
        without a full check of any head that breaks one. Returns (what _judge returns when that prefix
        passes in full, else None; the prefix the full search goes below; each prefix's failure)."""
        m = len(carried)
        lo, hi = 0, m
        fails = {m: cap}
        say(f"{heads[m][:10]} breaks a prompt size cap; searching on the cap tests alone")
        while hi - lo > 1:
            mid = (lo + hi) // 2
            heads[mid] = self._head(tip, carried, mid)
            f = self._caps(heads[mid], checks, carried[mid - 1][1])
            if f is None:
                lo = mid
            elif isinstance(f, tuple):
                hi, fails[mid] = mid, f
            else:
                break
        # A cap probe that passed is no full pass: below hi the full checks decide.
        if hi - lo == 1 and lo:
            say(f"checking the {lo} entr{'y' if lo == 1 else 'ies'} before the one that breaks the cap in full")
            f = self._check(heads[lo], checks)
            if f is None:
                return (lo, heads[lo], fails[hi]), hi, fails
            hi, fails[lo] = lo, f
        return None, hi, fails

    def _ids_search(self, tip: str, carried: list, heads: dict, checks: list[str], fails: dict, hi: int, m: int):
        """_judge's search of a failure whose new tests are known (_judged): on those tests alone
        (_ids_check), then the longest prefix that passed them runs the checks after the failing one
        (_rest_check) once; failing there, the search goes below in full. Returns (what _judge returns
        when that prefix lands or the search yields, else None; lo; hi) for the full search below."""
        lo = 0
        while hi - lo > 1 and (ids := self.new_ids.get(fails[hi][1])):
            top = hi
            while hi - lo > 1:
                if self._yield_now((hi - lo - 1).bit_length() + 1):
                    return (0, None, None), lo, hi
                mid = (lo + hi) // 2
                heads[mid] = self._head(tip, carried, mid)
                f = self._ids_check(heads[mid], fails[top], ids)
                if f is None:
                    lo = mid
                elif isinstance(f, tuple):
                    hi, fails[mid] = mid, f
                else:
                    break
            if hi - lo > 1 or lo == 0:
                lo = 0                # a probe that cannot tell, or nothing new passed them: the full checks decide
                break
            if self._yield_now():
                return (0, None, None), lo, hi
            say(f"checking the {lo} entr{'y' if lo == 1 else 'ies'} that passed the split probes on the rest of the checks")
            if (f := self._rest_check(heads[lo], checks, fails[top])) is None:
                return self._lands(lo, heads, m), lo, hi
            hi, fails[lo], lo = lo, f, 0
        return None, lo, hi

    def _first_failed(self, tip: str, carried: list, heads: dict, checks: list[str], fails: dict, known: dict,
                      bad: bool, before: set):
        """_judge's end when its search reaches entry 1 failing (`fails[1]`): the version guard blames
        it without running anything; else the tip's own result (its failing ids rerun, then the tip
        checked alone in full) tells whether entry 1 or the tip is to blame."""
        if fails[1][0] == STALE:
            return 0, None, fails[1]        # the version guard blames entry 1 without running anything
        self.tip_tried = carried[0][0] + 1   # entry 1, and those before it that carried nothing
        if bad:
            return self._tip_red(tip, known)
        if conflictfix.cap_failure(fails[1][1], self.d.get("push_cap_tests"), push.one_pytest_run(fails[1][0])) \
                and self._caps(tip, checks, tip) is None:
            say(f"entry 1 breaks a prompt size cap the tip {tip[:10]} keeps (its cap tests alone)")
            return 0, None, fails[1]
        if (tf := self._tip_ids(tip, fails[1])) is not None:
            if tf is True:
                say(f"they pass on the tip {tip[:10]}: the failure is entry 1's own")
                return 0, None, fails[1]
            if self._research(tip, before, tf, "its failing tests rerun on it"):
                return self._judge(tip, carried, heads, checks)
            return self._tip_fails(f"the tip of {self.target} fails its checks on its own: {tf[0]} "
                                   "(its failing tests rerun on it)", tf[0], tf[1])
        if self._yield_now():
            return 0, None, None
        say(f"checking the tip {tip[:10]} alone")
        tf = self._check(tip, checks)
        if self._research(tip, before, tf, "checked alone"):
            return self._judge(tip, carried, heads, checks)
        if tf is not None:
            return self._tip_fails(f"the tip of {self.target} fails its checks on its own: {tf[0]}", tf[0], tf[1])
        self.tip_passed = True
        return 0, None, fails[1]

    def _judge(self, tip: str, carried: list, heads: dict, checks: list[str], failed_full: tuple | None = None):
        """Check the full head; when it fails, find the first failing entry by a binary search over
        prefixes (each prefix: entries 1..k plus a bump), checking the tip alone only when prefix 1
        fails. Returns (entries to push, head to push or None, (cmd, tail) of the blamed entry's
        failure or None). The first prefix that passes every check in full pushes at once (_lands):
        the later entries go untested and unblamed to the next train, and no entry joins or
        rejoins a head that passed, so a search blames only entry 1 of the entries it searches. A failing check none of whose failing pytest ids is new at its head
        (gatejudge: flaky, pre-existing on the tip or quarantined) passes there (_judged). When the full
        head's failure names new ids, every entry they point at that fails them alone on the tip is sent
        back at once and the others land in this round when they pass (_culprits); else the search probes each prefix with only those ids (_ids_check) and
        runs the checks that never ran on the failing head on the highest prefix they pass on, once
        (_rest_check: the others passed there): it pushes when they pass, else the search goes below it
        in full. Before an entry is blamed, its failing ids are rerun on the tip alone up to TIP_RERUNS
        times unless the tip's result is saved already (_tip_ids). For entry 1: failing there once, the tip
        is broken (tip_failed); passing every time, entry 1 is blamed; only when that cannot tell is the
        tip checked alone in full.
        Each test the tip fails on its own (its rerun, its check alone, or a judge's base run that failed
        it another way) is pre-existing in the whole batch (_tip_excused), except the leak scan (_hard):
        when the search reaches the tip failing on its own and such tests were added, it runs again with
        them excused (_research) instead of ending tip_failed.

        A tip the queue knows fails on its own (the marker's "bad_tip", pushq._known_bad) is never
        checked alone again: no prefix passes unless it fixes the tip. The prefix of entries not yet
        tried on that tip ("fresh") is checked first; when it passes, it fixed the tip and pushes, else
        the search runs inside it, as a fix may come before an entry that breaks the checks. A
        search that ends at prefix 1 failing shows only that entry 1 does not fix the tip: the batch
        ends tip_failed and names the entries up to it ("tip_tried"), so the later ones stay untried
        and go first in the next batch. A batch with none untried ends at once and names none.

        A combined head that breaks a prompt size cap is searched on its cap tests first (_cap_search).
        `failed_full`: the failure of the full head, already checked by the caller (_rescue's rounds)"""
        m = len(carried)
        known = self.m.get("bad_tip") if isinstance(self.m.get("bad_tip"), dict) else {}
        bad = known.get("tip") == tip and not self._known_excused(tip, known)
        before = set(self._excused())
        lo, hi = 0, m
        if not bad and m > 1 and isinstance(cap := self._caps(heads[m], checks, carried[m - 1][1]), tuple):
            done, hi, fails = self._cap_search(tip, carried, heads, checks, cap)
            if done:
                return done
        elif not bad and (kf := self._known_fail(carried)):
            say(f"the full head of these {m} entries failed {kf[0]} in a search stopped for an urgent approval: "
                "the search resumes without checking it again")
            self.full_fail, fails = kf, {m: kf}
        else:
            fail = failed_full or self._check(heads[m], checks)
            if fail is None:
                return m, heads[m], None
            self.full_fail, fails = fail, {m: fail}
            if not bad and m > 1 and (ids := self.new_ids.get(fail[1])) and (
                    got := self._culprits(tip, carried, fail, ids, checks)):
                return got
        if not bad:
            done, lo, hi = self._ids_search(tip, carried, heads, checks, fails, hi, m)
            if done:
                return done
        if bad and fails[m][0] != STALE:
            fresh = sum(1 for i, _ in carried if i < int(known.get("fresh") or 0))
            if not fresh:
                return self._tip_red(tip, known)
            if fresh < m:
                say(f"checking the {fresh} entr{'y' if fresh == 1 else 'ies'} not yet tried on the failing tip {tip[:10]}")
                heads[fresh] = self._head(tip, carried, fresh)
                if (f := self._check(heads[fresh], checks)) is None:
                    return self._lands(fresh, heads, m)
                else:
                    hi, fails[fresh] = fresh, f
        while hi - lo > 1:
            if self._yield_now((hi - lo - 1).bit_length() + 1):
                return lo, heads[lo] if lo else None, None
            mid = (lo + hi) // 2
            heads[mid] = self._head(tip, carried, mid)
            f = self._check(heads[mid], checks)
            if f is None:
                return self._lands(mid, heads, m)
            hi, fails[mid] = mid, f
        if hi == 1:
            return self._first_failed(tip, carried, heads, checks, fails, known, bad, before)
        # Unreached: a prefix that passed in full returned above (_lands), so the search ends at hi 1.
        return hi - 1, heads[hi - 1], fails[hi]

    def _lands(self, k: int, heads: dict, m: int):
        """A prefix of `k` of the `m` carried entries passed every push check: it pushes at once. The later entries are requeued untested and unblamed for the next train on the
        new tip; no entry joins this head and it is not checked again."""
        say(f"{heads[k][:10]} passed every push check: pushing its {k} entr{'y' if k == 1 else 'ies'} now; "
            f"the other {m - k} go in the next train")
        self.early = True
        return k, heads[k], None

    def _check_rest(self, head: str, checks: list[str]) -> tuple[str, str] | None:
        """`head` replays the entries of the full head that failed new tests without some of them: check it
        on those tests alone (_ids_check), then on the checks that never ran on the full head (_rest_check);
        a probe that cannot tell checks it in full. None when it passes."""
        full = self.full_fail
        probe = self._ids_check(head, full, ids) if full and (ids := self.new_ids.get(full[1])) else False
        if probe is None:
            return self._rest_check(head, checks, full)
        return self._check(head, checks) if probe is False else probe

    def _own(self, carried: list, k: int) -> set[str]:
        """Carried entry k's own commits: not those of an earlier carried entry it was built on."""
        b = self.info[carried[k][0]]
        return set(_git(self.repo, "rev-list", b["top"], f"^{b['base']}",
                        *(f"^{self.info[j]['top']}" for j, _ in carried[:k])).stdout.split())

    def _replay_without(self, h: str, later: list, own: set[str]) -> tuple[list[tuple[int, str]], list]:
        """Replay the entries `later` in order onto `h`, leaving out the commits `own` (of entries taken
        out): (replayed as (index, head), ids skipped). An entry built on those commits, or whose replay
        conflicts or adds nothing without them, is skipped."""
        replayed: list[tuple[int, str]] = []
        skipped: list = []
        for i, _ in later:
            if own & set(_git(self.repo, "rev-list", self.info[i]["top"], f"^{h}").stdout.split()):
                skipped.append(self.entries[i].get("id"))     # built on an entry taken out: it would replay it too
                continue
            self._settling = ([], set(), [])
            new, files = self._rebase(h, self.info[i]["top"])
            if files is not None or new == h or ("union" in self._settling[1] and self._union_lost(
                    {}, self.info[i]["base"], self.info[i]["top"], h, new)):
                skipped.append(self.entries[i].get("id"))
                continue
            carry = self.settled.pop(i, {}).get("approval_carried")
            if self._settling[0]:
                self.settled[i] = self._settled_now()
                if carry and "union" in self._settling[1]:
                    self.settled[i]["approval_carried"] = carry
            replayed.append((i, new))
            h = new
        return replayed, skipped

    def _suspects(self, head: str, carried: list, ids: list[str]) -> list[int]:
        """The carried entries the failing test ids point at: those changing a failing test's file first,
        then those changing a Python module that file names (its imports), in batch order."""
        tests = {t.partition("::")[0] for t in ids}
        text = "\n".join(_git(self.repo, "show", f"{head}:{t}").stdout for t in sorted(tests))
        direct, named = [], []
        for i, _ in carried:
            files = _git(self.repo, "diff", "--name-only", self.info[i]["base"], self.info[i]["top"]).stdout.split()
            if tests & set(files):
                direct.append(i)
            elif any(f.endswith(".py") and re.search(rf"\b{re.escape(Path(f).stem)}\b", text) for f in files):
                named.append(i)
        return (direct + named)[:SUSPECTS]

    def _culprits(self, tip: str, carried: list, fail: tuple[str, str], ids: list[str], checks: list[str]):
        """The full head failed tests new on it (_judged): take out, in one round, every entry those tests
        point at (_suspects) whose own changes, alone on the tip, fail them too (a split probe, run here:
        reruns never spill), replay the others onto the tip without them and check that head once in
        full. Passing, it pushes those (self.rescued) and every culprit is check_failed: (0, head, None).
        None when no culprit is confirmed, the replay or its check fails, or a search is due anyway: the
        prefix search then runs as before (a failure no entry maps to bisects there). Tests failing on
        the tip too, or flaky, are never new (_judged), so they take no entry out."""
        if self.rescues >= RESCUES:
            return None
        found: dict[int, tuple] = {}
        for i in self._suspects(carried[-1][1], carried, ids):
            if self._yield_now():
                return None
            self._settling = ([], set(), [])
            alone, files = self._rebase(tip, self.info[i]["top"])
            if files is not None or alone == tip:
                continue
            if isinstance(f := self._ids_check(alone, fail, ids), tuple):
                found[i] = f
        if not found:
            return None
        rest = [c for c in carried if c[0] not in found]
        own: set[str] = set()
        for n, (i, _) in enumerate(carried):
            if i in found:
                own |= self._own(carried, n)
        replayed, skipped = self._replay_without(tip, rest, own)
        names = ", ".join(str(self.entries[i].get("id")) for i in found)
        say(f"entr{'y' if len(found) == 1 else 'ies'} {names} fail{'s' if len(found) == 1 else ''} the new tests "
            f"alone on the tip; checking the {len(replayed)} other{'' if len(replayed) == 1 else 's'} without "
            f"{'it' if len(found) == 1 else 'them'}" + (f" ({', '.join(map(str, skipped))} do not replay)" if skipped else ""))
        if not replayed:
            return None
        try:
            head = self._head(tip, replayed, len(replayed))
        except Refused:
            return None
        self.rescues += 1
        if len(replayed) > 1 and isinstance(self._caps(head, checks, replayed[-1][1]), tuple):
            return None
        if self._check_rest(head, checks) is not None:
            say("they fail too: searching the batch")
            return None
        self.culprits, self.rescued, self.retried = found, dict(replayed), True
        return 0, head, None

    def _rescue(self, tip: str, carried: list, k: int, checks: list[str]) -> str | None:
        """After _judge blamed carried entry 1 (k 0): replay the later carried entries in order onto the
        tip and check that head, in this batch. With k entries before the blamed one that passed
        (k > 0), none: their head pushes at once and the later entries go to the next train, as no
        entry joins a head that passed. An entry built on a blamed one (it would
        replay its commits) or whose replay conflicts or adds nothing without it is skipped and requeued;
        the others still go.
        The first round checks the head on the tests the full head's failure named (self.new_ids,
        _ids_check) and then on the checks that never ran on the full head (_rest_check), not in full a
        second time; a probe that cannot tell checks it in full (_check_rest). When that head fails too,
        another entry is to blame: the search runs on the replayed entries (_judge, the known failure
        given), blames the first failing one (self.culprits: check_failed), and the rounds go on with
        the entries after it, each replayed without every blamed entry, until a prefix passes (its head
        pushes, self.rescued) or the entries run out or the batch has made RESCUES such checks. The entries
        no check reached (the ones after a prefix that passed, a search stopped, the rounds spent) are
        requeued untested (self.untested): no try counted, the next batch takes them at once. One failing
        entry never sinks the others. Returns the head that pushes the replayed entries, or None
        (nothing after the blamed entry, none replays, or the tip itself fails)."""
        later = carried[1:]
        if not later or k or self.detail_tip is not None or self.rescues >= RESCUES:
            return None
        blamed = self.entries[carried[0][0]].get("id")
        own = self._own(carried, 0)
        pool, first, found = later, True, {}
        while pool and self.rescues < RESCUES and not self.yielded_to:
            replayed, skipped = self._replay_without(tip, pool, own)
            if skipped:
                say(f"entr{'y' if len(skipped) == 1 else 'ies'} {', '.join(map(str, skipped))} after {blamed} "
                    f"{'does' if len(skipped) == 1 else 'do'} not replay without it; requeued")
            if not replayed:
                return self._rescued_none(found, pool, skipped)
            say(f"checking the {len(replayed)} entr{'y' if len(replayed) == 1 else 'ies'} after "
                f"{blamed} without {'it' if first else 'the blamed ones'}")
            try:
                head = self._head(tip, replayed, len(replayed))
            except Refused:
                return self._rescued_none(found, pool, skipped)
            if self._yield_now():
                return self._rescued_none(found, replayed, skipped)
            self.rescues += 1
            self.retried = True
            if len(replayed) > 1 and isinstance(self._caps(head, checks, replayed[-1][1]), tuple):
                say("they break a prompt size cap too; requeued")
                return self._rescued_none(found, [], skipped)
            fail = self._check_rest(head, checks) if first else self._check(head, checks)
            first = False
            if fail is None:
                self.culprits.update(found)
                self.rescued = dict(replayed)
                return head
            say(f"they fail too: searching those {len(replayed)}")
            heads = {len(replayed): head}
            k2, head2, failed2 = self._judge(tip, replayed, heads, checks, failed_full=fail)
            if failed2 is None and head2 is not None and self.rescued:   # _culprits took the entries its tests point at out
                self.culprits = {**found, **self.culprits}
                return head2
            if failed2 is None and head2 is not None:        # a prefix passed (_lands): the rest wait for the next train
                self.culprits.update(found)
                self.rescued = dict(replayed[:k2])
                self.untested |= {i for i, _ in replayed[k2:]}
                return head2
            if failed2 is None or self.detail_tip is not None:   # tip fails, search stopped: nothing was settled
                self.untested |= {i for i, _ in replayed}
                return None
            n = [i for i, _ in carried].index(replayed[0][0])
            found[replayed[0][0]] = failed2
            say(f"entry {self.entries[replayed[0][0]].get('id')} fails the checks too: taken out; "
                f"{len(replayed) - 1} entr{'y' if len(replayed) == 2 else 'ies'} go on without it")
            own |= self._own(carried, n)
            pool = replayed[1:]
        self.culprits.update(found)
        self.untested |= {i for i, _ in pool}
        return None

    def _rescued_none(self, found: dict, pool: list, skipped: list) -> None:
        """The rounds end with no head to push: the blamed entries found so far are check_failed and
        the entries still untested (`pool`) wait for the next batch, no try counted."""
        self.culprits.update(found)
        skip = set(skipped)
        self.untested |= {i for i, _ in pool if self.entries[i].get("id") not in skip}

    def _yield_now(self, left: int = 1) -> bool:
        """Before each further full check of the search for the entry that broke the checks: whether an
        urgent approval (urgent.approvals_waiting: priority 1 or urgent) now waits for this target outside the
        batch and stops the search. By default none does (delivery.push_yield_restarts 0): the urgent ones
        join the search's next split, which goes on with no check thrown away, and they go first in the
        next batch's check, which starts as soon as this one ends (pushq.due). With
        delivery.push_yield_restarts above 0, a set of approvals may be stopped that many times (_may_yield),
        only for approvals made within delivery.push_yield_grace_s of this batch's first check (_yield_late)
        and only while its verdict is not expected within delivery.push_yield_wait_s (`left` more checks at
        this batch's mean check time: _verdict_s). Then the prefix known to pass goes, a blamed entry stays
        blamed, the rest is requeued "yielded" with what the search learned (_fail_carried), and the
        queue runs the urgent ones alone next."""
        if self.yielded_to:
            return True
        hot: list[int] = []
        try:
            skip = self.m.get("yield_skip") if isinstance(self.m.get("yield_skip"), dict) else {}
            skip = set(skip.get("ids") or []) if self.tip and skip.get("tip") == self.tip else set()
            late = self._yield_late()
            hot = [i for i in urgent.approvals_waiting(self.p.db, self.target) if i not in skip and i not in late]
        except Exception as e:      # a queue it cannot read: the search goes on as before
            say(f"cannot read the push queue for urgent approvals: {type(e).__name__}: {e}")
        if not hot:
            return False
        wait = _setting(self.d, "push_yield_wait_s", YIELD_WAIT_S)
        eta = self._verdict_s(left) if wait > 0 else None
        if not self._may_yield() or (eta is not None and eta <= wait):
            if hot != self.waited:
                n = len(hot)
                when = f"its verdict, expected in about {eta / 60:.0f} min" if eta is not None and eta <= wait \
                    else "its next check once the search ends"
                say(f"urgent approval{'s' if n > 1 else ''} {', '.join(map(str, hot))} join{'s' if n == 1 else ''} "
                    f"this batch's next split: the search goes on, no check is thrown away, and "
                    f"{'they go' if n > 1 else 'it goes'} first in the next batch, after {when}")
            self.waited = hot
            return False
        self.yielded_to = hot
        n = len(hot)
        say(f"urgent approval{'s' if n > 1 else ''} {', '.join(map(str, hot))} "
            f"wait{'s' if n == 1 else ''}: the search stops here and {'they go' if n > 1 else 'it goes'} next")
        return bool(self.yielded_to)

    def _fail_carried(self, carried: list, k: int, failed) -> dict:
        """What a search stopped for an urgent approval learned, for its requeued rows: with no entry
        blamed, the full head's failure and the entries it covered above the k that go (pushq.start puts
        it on the next batch's marker as "known_fail", _known_fail reads it there)."""
        f = self.full_fail
        if failed is not None or f is None or f[0] in (STALE, push.NONE_APPLY) or k >= len(carried):
            return {}
        heads = [[self.entries[i].get("id"), self.entries[i].get("head")] for i, _ in carried[k:]]
        return {"known_fail": {"heads": heads, "cmd": f[0], "tail": f[1], "one_run": push.one_pytest_run(f[0])}}

    def _known_fail(self, carried: list) -> tuple[str, str] | None:
        """The (cmd, tail) a stopped search saw the full head of exactly these entries (same queue ids and
        heads, same order) fail with (the marker's "known_fail"): this batch takes it as its own full head's
        failure, so it never checks that head again (a prefix that passes pushes at once). None for
        one entry (its blame needs a check on this tip) or any other set."""
        kf = self.m.get("known_fail")
        if not isinstance(kf, dict) or len(carried) < 2 or not kf.get("cmd"):
            return None
        mine = [[self.entries[i].get("id"), self.entries[i].get("head")] for i, _ in carried]
        if mine != [list(h) for h in kf.get("heads") or [] if isinstance(h, (list, tuple))]:
            return None
        cmd = push.Check(str(kf["cmd"]))
        if isinstance(kf.get("one_run"), bool):
            cmd.pytest = kf["one_run"]      # a check's "pytest" key does not survive the stored string
        return cmd, str(kf.get("tail") or "")

    def _verdict_s(self, left: int) -> float | None:
        """Seconds until this batch's verdict: `left` more checks at the mean time of its checks so far;
        None before any check ran."""
        runs = int(self.checks.get("runs") or 0)
        if self.checks_at is None or runs < 1:
            return None
        return max(0, left) * max(0.0, time.time() - self.checks_at) / runs

    def _restarts(self) -> int:
        """How often a search already stopped for urgent approvals over this batch's entries (pushq.start
        writes it from the rows; "after_yield" is an older marker's one)."""
        try:
            return max(0, int(self.m.get("restarts") or (1 if self.m.get("after_yield") else 0)))
        except (TypeError, ValueError):
            return 1

    def _yield_late(self) -> set[int]:
        """Queue ids of approved rows for this target approved more than delivery.push_yield_grace_s
        (YIELD_GRACE_S) after this batch's checks began: they never stop it, so a stream of urgent
        approvals cannot restart batch after batch; they go first in the next batch (pushq.due), which
        starts as soon as this one ends."""
        if self.checks_at is None:
            return set()
        try:
            grace = max(0.0, float(self.d.get("push_yield_grace_s", YIELD_GRACE_S)))
        except (TypeError, ValueError):
            grace = YIELD_GRACE_S
        return {r["id"] for r in self.p.db.q("SELECT id FROM push_queue WHERE status='approved' AND target=? "
                                              "AND created>?", (self.target, self.checks_at + grace))}

    def _urgent_mark(self) -> bool:
        """Whether this batch's checks run under an urgent landing mark (_stream): one of its entries is
        an urgent approval (urgent.covers_urgent), as pushq.due starts it at once for."""
        try:
            return any(urgent.covers_urgent(self.p.db, self.p.db.task(e.get("task"))) for e in self.entries)
        except Exception as e:          # a queue it cannot read: a routine mark, the checks run as before
            say(f"cannot read the batch's tasks: {type(e).__name__}: {e}")
            return False

    def _may_yield(self) -> bool:
        """Whether this batch may stop its search for an urgent approval at all: never when every entry
        is urgent itself (the ones waiting would only take its place), nor when its entries were already
        requeued for one delivery.push_yield_restarts times (the marker's "restarts", default 1), so the
        queue cannot loop on yields."""
        if self._restarts() >= int(_setting(self.d, "push_yield_restarts", YIELD_RESTARTS)):
            return False
        try:
            return not all(urgent.covers_urgent(self.p.db, self.p.db.task(e.get("task"))) for e in self.entries)
        except Exception as e:          # a queue it cannot read: no yield, the search goes on as before
            say(f"cannot read the batch's tasks: {type(e).__name__}: {e}")
            return False

    def _tip_red(self, tip: str, known: dict) -> tuple[int, None, None]:
        """tip_failed for a tip known to fail on its own, without checking it alone again."""
        return self._tip_fails(f"the tip of {self.target} fails its checks on its own (known from earlier batches, "
                        f"not checked alone again), and no entry here fixes it", known.get("cmd") or "the push checks",
                        f"{tip[:10]} failed its checks on its own in earlier batches",
                        known.get("one_run") if isinstance(known.get("one_run"), bool) else None)

    def _tip_fails(self, message: str, cmd: str, tail: str, one_run: bool | None = None) -> tuple[int, None, None]:
        """tip_failed: the tip of the target fails its checks on its own (`cmd`, its output `tail`; `one_run`:
        the stored flag of a check known from earlier batches, else push.one_pytest_run(cmd))."""
        self.message = message
        say(message)
        self.detail_tip = {"cmd": cmd, "tail": tail,
                           "one_run": push.one_pytest_run(cmd) if one_run is None else one_run}
        return 0, None, None


# Marker, hand-over, after_push ---------------------------------------------------------------------------

def _wait_for_go() -> None:
    """The launcher closes our stdin once the marker is written."""
    try:
        if not sys.stdin.isatty():
            sys.stdin.read()
    except (OSError, ValueError, AttributeError):
        pass


def _seconds(v, default: float) -> float:
    try:
        s = float(v)
    except (TypeError, ValueError):
        return float(default)
    return s if s > 0 and s == s and s != float("inf") else float(default)


def after_push(p: Project, marker: Path, m: dict) -> dict:
    """Step 12: run `delivery.after_push` at the pushed commit, in a fresh detached scratch clone
    (cleantree.clone: never a worktree in the shared .git, whose churn breaks sandboxes starting
    meanwhile), under `delivery.after_push_timeout_s`. Its output goes to the batch log."""
    d = p.config().get("delivery") or {}
    sha = m.get("pushed_sha")
    if m.get("outcome") != "pushed" or not sha:
        return {"status": "skipped", "reason": "nothing was pushed"}
    if why := push.scalar_problem(d.get("after_push")):   # malformed (true, 5): a failure, never a quiet skip
        say(f"after_push: delivery.after_push: {why}")
        now = time.time()
        return {"status": "failed", "exit": None, "cmd": None, "started": now, "ended": now,
                "tail": f"delivery.after_push: {why}"}
    cmds = push.check_list(d.get("after_push"))
    if not cmds:
        return {"status": "skipped", "reason": "delivery.after_push is not set"}
    timeout = _seconds(d.get("after_push_timeout_s"), DEFAULT_AFTER_PUSH_TIMEOUT_S)
    repo = Path(m.get("repo") or p.root)
    bid = str(m.get("id") or marker.stem)
    wt = p.worktrees / f"{AFTER_PUSH}{_safe(bid)}"
    started = time.time()
    _remove_scratch(repo, wt)
    out = {"status": "ok", "exit": 0, "started": started, "tail": ""}
    try:   # the scratch borrows the repository's objects: it goes as soon as this step ends
        try:
            wt.parent.mkdir(parents=True, exist_ok=True)
            cleantree.clone(repo, wt, sha)
        except (cleantree.Error, OSError, subprocess.SubprocessError) as e:
            say(f"after_push: cannot check out {sha[:10]}: {_last(str(e), GIT_ERROR_TAIL)}")
            return {"status": "failed", "exit": None, "cmd": "git clone --shared", "started": started,
                    "ended": time.time(), "tail": _last(str(e))}
        worktree.prepare(p, wt, repo)
        tasks = []
        for res in m.get("results") or []:
            t = res.get("task")
            if res.get("status") == "pushed" and t is not None and str(t) not in tasks:
                tasks.append(str(t))
        env = {**command_env(p), "TTP_PUSHED_SHA": sha, "TTP_PUSHED_VERSION": str(m.get("version") or ""),
               "TTP_PUSH_TARGET": str(m.get("target") or ""), "TTP_PUSH_TASKS": ",".join(tasks),
               "TTP_PUSH_BATCH" if m.get("kind") == "batch" else "TTP_PUSH_RECEIPT": str(marker)}
        # Deploy commands have no check lifetime guard and use the supervisor's ordinary temp dir.
        for key in ("TTP_CHECKS_TMP_FD", "TTP_CHECK_OUTPUT_DIR"):
            env.pop(key, None)
        for cmd in cmds:
            try:
                why = push.check_skip_reason(wt, sha, cmd, str(m.get("tip") or ""))
            except push.ScopeError as e:
                say(f"after_push: {e}")
                out.update(status="failed", exit=None, cmd=cmd, tail=str(e))
                break
            if why:
                say(f"after_push: {push.skipped_line(cmd, why)}")
                continue
            left = started + timeout - time.time()
            if left <= 0:
                out.update(status="timeout", exit=None, cmd=cmd)
                break
            say(f"after_push: {cmd}")
            rc, tail, timed_out = _stream(cmd, wt, env=env, timeout=left, group=True)
            out["tail"] = tail
            if timed_out:
                say(f"after_push: {cmd} ran past {timeout:.0f} s; killed")
                out.update(status="timeout", exit=None, cmd=cmd)
                break
            if rc == push.DEFERRED_RC:    # it kept the deploy off a busy box: retried later (pushq.tend_deferred)
                out.update(status="deferred", exit=rc, cmd=cmd, reason=deferred_reason(tail))
                say(f"after_push: {cmd} deferred the deploy: {out['reason']}")
                break
            if rc != 0:
                say(f"after_push: {cmd} failed (exit {rc})")
                out.update(status="failed", exit=rc, cmd=cmd)
                break
    finally:
        _remove_scratch(repo, wt)
    out["ended"] = time.time()
    if out["status"] == "ok":
        say("after_push: done")
    return out


DEFERRED_LINE = "after_push: deploy deferred:"   # the line a deferring after_push prints its reason on


def deferred_reason(tail: str) -> str:
    """Why an after_push deferred its deploy (exit 75): its last `after_push: deploy deferred: <why>` line,
    else the last line it printed."""
    lines = [ln.strip() for ln in str(tail or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith(DEFERRED_LINE):
            return "deploy deferred: " + ln[len(DEFERRED_LINE):].strip()
    return f"deploy deferred: {lines[-1][:300]}" if lines else "deploy deferred"


def record_after(m: dict, after: dict) -> None:
    """Write an ordinary push's after_push outcome into its receipt `m`: a deferred one leaves the receipt
    open (status deferred) for the daemon's retry, keeping when the deferral began; any other closes it."""
    if isinstance(after, dict) and after.get("status") == "deferred":
        m.update(after_push=after, status="deferred",
                 deferred_since=m.get("deferred_since") or after.get("ended") or time.time())
    else:
        m.update(after_push=after, status="finished", ended=time.time())


RECEIPTS = "after_push"   # under the project's state: one receipt per after_push of an ordinary push


def after_ordinary_push(p: Project, repo: Path, sha: str, target: str, tip: str = "") -> dict | None:
    """Run `delivery.after_push` after an ordinary or detached `ttp push` that pushed `sha` to
    `target` (a batch runs its own). A receipt under the project's state records it before it starts
    and how it ended; the daemon turns it into an event, and an alert when it failed
    (pushq.tend_receipts). Its failure never changes the push. None when after_push is not set; a
    malformed one is recorded as a failure, so it alerts."""
    if not push.after_set(p):
        return None
    rid = f"p{time.strftime('%Y%m%dT%H%M%S')}-{sha[:10]}-{secrets.token_hex(2)}"
    folder = p.state / RECEIPTS
    folder.mkdir(parents=True, exist_ok=True)
    receipt = folder / f"{rid}.json"
    task = os.environ.get("TTP_TASK") or ""
    m = {"v": 1, "kind": "push", "id": rid, "status": "running", "outcome": "pushed", "pushed_sha": sha,
         "target": target, "tip": tip, "repo": str(repo), "task": task, "pid": os.getpid(), "boot": runner.boot_id(),
         "started": time.time(), "results": [{"task": task, "status": "pushed"}] if task else []}
    try:
        m["version"] = push.pushed_version(p, repo, sha)
    except Exception:      # an unreadable version leaves TTP_PUSHED_VERSION empty; the deploy still runs
        m["version"] = None
    if why := _notice_hold(p):    # the daemon runs it once the notice is gone (pushq.tend_receipts)
        say(f"after_push held: {why}; the daemon runs it once the notice is gone")
        m.update(status="held", after_held={"at": time.time(), "why": why})
        write_json(receipt, m)
        return {"status": "held", "reason": why, "receipt": str(receipt)}
    lock = locks.try_take([_after_lock(p, rid)], f"after_push of {sha[:10]}", "ttp push")
    log = receipt.with_suffix(".log")
    m["log"] = str(log)
    write_json(receipt, m)
    if (out := _run_detached(p, receipt, log, lock)) is not None:
        return {**out, "receipt": str(receipt)}
    try:   # it could not start a process of its own: here, as before
        try:
            after = after_push(p, receipt, m)
        except Exception as e:     # recorded as a failure; the push stands
            say(f"after_push: {type(e).__name__}: {e}")
            after = {"status": "failed", "exit": None, "cmd": None, "tail": f"{type(e).__name__}: {e}",
                     "started": m["started"], "ended": time.time()}
        record_after(m, after)
        write_json(receipt, m)     # before the lock goes: running with a free lock reads as killed
    finally:
        if lock is not None:
            lock.close()
    _forget(_after_lock(p, rid))
    return {**after, "receipt": str(receipt)}


AFTER_POLL_S = 0.2   # how often `ttp push` copies its detached after_push's log while it waits for it


def _run_detached(p: Project, receipt: Path, log: Path, lock) -> dict | None:
    """Run the receipt's after_push in a process of its own session (rerun_receipt), handed the receipt's
    lock, and wait for it, copying its log: a caller killed meanwhile (a `timeout` around `ttp push`, a
    closed terminal) no longer takes the deploy with it, and the receipt still gets its outcome. The
    outcome the receipt records; None when the process cannot start (the caller then runs it)."""
    try:
        with open(log, "ab") as out:
            fds = (lock.fileno(),) if lock is not None else ()
            # own session: the after_push run outlives `ttp push` and a closed terminal
            proc = subprocess.Popen(rerun_argv(p, receipt, first=True), cwd=str(p.root), stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True, pass_fds=fds,
                                    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                                         "TTP_PROJECT": str(p.base),
                                         **({LOCK_FD_ENV: str(fds[0])} if fds else {})})
    except (OSError, ValueError) as e:
        say(f"after_push: cannot start its own process ({type(e).__name__}: {e}); running it here")
        return None
    if lock is not None:
        locks.label_pid(lock, proc.pid, via="push")   # its holder is the deploy process
        lock.close()       # the process keeps the lock
    say(f"after_push runs in its own process {proc.pid}, which outlives this one; log {log}, receipt {receipt}")
    try:
        with open(log, errors="replace") as f:
            while True:
                done = proc.poll() is not None
                if text := f.read():
                    try:
                        sys.stdout.write(text)
                        sys.stdout.flush()
                    except (OSError, ValueError):
                        pass
                if done:
                    break
                time.sleep(AFTER_POLL_S)
    except OSError:
        proc.wait()
    m = read_dict(receipt)
    if m.get("status") in ("finished", "deferred") and isinstance(m.get("after_push"), dict):
        return m["after_push"]
    return {"status": "killed", "exit": proc.returncode, "cmd": None, "started": m.get("started"), "ended": time.time(),
            "tail": f"its after_push process ended (exit {proc.returncode}) before it recorded an outcome"}


def _notice_hold(p: Project) -> str:
    """The line of a power cycle of this host a device broker announced, or "" (cyclenotice.py)."""
    if not push.after_set(p):
        return ""
    h = cyclenotice.project_held(p)
    return cyclenotice.line(h, p) if h else ""


def _deploy_held(p: Project, marker: Path, m: dict, lock_path: Path, lock) -> bool:
    """While a power cycle is announced, after_push waits: the marker records `after_held` and the lock goes,
    so the daemon (pushq.finalize) resumes it once the notice is gone, without spending a resume."""
    why = _notice_hold(p)
    if not why:
        return False
    say(f"after_push held: {why}; the daemon runs it once the notice is gone")
    m.update(after_held={"at": time.time(), "why": why})
    write_json(marker, m)
    _forget(lock_path)
    lock.close()
    return True


def rerun_argv(p: Project, receipt: Path, first: bool = False) -> list[str]:
    """The process that runs an ordinary push's after_push (rerun_receipt): its first run (`first`, handed the
    receipt's lock by after_ordinary_push), or a held, killed or reboot-cut one again; tests stub it."""
    return [sys.executable, "-c", "import sys; from ttp import batch; from ttp.project import Project; "
            "sys.exit(batch.rerun_receipt(Project(sys.argv[1]), sys.argv[2], first=len(sys.argv) > 3))",
            str(p.base), str(receipt)] + (["first"] if first else [])


def rerun_receipt(p: Project, receipt, first: bool = False) -> int:
    """Run the after_push a receipt names: its first run (`first`: the receipt reads running and the lock
    is the one after_ordinary_push passed down), or once more (pushq.tend_receipts started this): held
    again while a power cycle is still announced."""
    receipt = Path(receipt)
    m = read_dict(receipt)
    rid = str(m.get("id") or receipt.stem)
    lock = _hold(_after_lock(p, rid), f"after_push of {str(m.get('pushed_sha') or '')[:10]}"
                 + ("" if first else " (again)"))
    if lock is None:
        return push.BUSY
    try:
        m = read_dict(receipt) or m
        if m.get("status") not in (("running",) if first else ("held", "rerun")):
            return 0      # another process ran it meanwhile
        if not first and (why := _notice_hold(p)):
            m.update(status="held", after_held={"at": time.time(), "why": why})
            write_json(receipt, m)
            return 0
        m.update(status="running", pid=os.getpid(), boot=runner.boot_id(), **({} if first else {"resumed": time.time()}))
        m.pop("after_held", None)
        write_json(receipt, m)
        try:
            after = after_push(p, receipt, m)
        except Exception as e:
            say(f"after_push: {type(e).__name__}: {e}")
            after = {"status": "failed", "exit": None, "cmd": None, "tail": f"{type(e).__name__}: {e}",
                     "started": m.get("resumed") or m.get("started"), "ended": time.time()}
        record_after(m, after)
        write_json(receipt, m)     # before the lock goes: running with a free lock reads as killed
    finally:
        lock.close()
    _forget(_after_lock(p, rid))
    return 0


def _finish(p: Project, marker: Path, m: dict, after: dict, lock) -> None:
    if isinstance(after, dict) and after.get("started") and after.get("ended"):
        m["phases"] = {**(m.get("phases") or {}), "deploy_s": round(float(after["ended"]) - float(after["started"]), 1)}
        say(f"phases: deploy {m['phases']['deploy_s']:.0f} s")
    m.update(after_push=after, phase="finished", status="finished", ended=time.time())
    write_json(marker, m)
    _forget(_after_lock(p, str(m.get("id") or marker.stem)))
    if lock is not None:
        lock.close()
    if m.get("check_run_dir"):
        checkdirs.release(Path(m["check_run_dir"]))


def run_batch(p: Project, marker: Path) -> int:
    """`ttp push --batch <marker>`: push the batch the marker names and record the outcome in it
    (steps 1-11), then run after_push (12). A marker that has an outcome runs only after_push (13)."""
    marker = Path(marker)
    checkcap.pin_runtime()   # an upgrade in place while it waits never mixes two runtimes' modules in it
    _wait_for_go()
    m = read_dict(marker)
    if m.get("kind") != "batch":
        print(f"ttp push: no push batch marker at {marker}", file=sys.stderr)
        return push.REFUSED
    bid = str(m.get("id") or marker.stem)
    print(f"--- {time.strftime('%Y-%m-%dT%H:%M:%S')} push batch {bid}, marker {marker}", flush=True)
    if m.get("phase") == "finished":
        say(f"batch {bid} finished already")
        return 0
    if m.get("outcome"):
        return _resume(p, marker, m, bid)
    run_lock_path = Path(m.get("lock") or push._run_lock(marker))
    run_lock = _hold(run_lock_path, f"push batch {bid}")
    if run_lock is None:
        say(f"another process holds the run lock of batch {bid}; leaving the batch to it")
        return push.BUSY
    b = Batch(p, marker, m)
    stop, asked, upgraded = _arm_stop(marker), None, ""
    try:
        b.check_run_dir = str(checkdirs.reports(checkdirs.restore(p.state, b.check_run_dir)))
        if os.environ.get("TTP_RUN_DIR") != b.check_run_dir:
            raise OSError("TTP_RUN_DIR is missing or differs from the queued check output directory")
        outcome = b.push_phase()
    except Stopped as e:        # `ttp push --stop-batch`: every entry back to approved, no try counted
        asked = stop_request(marker) or {"why": str(e)}
        outcome = b.stopped(str(e))
    except Exception as e:      # recorded, never left without an outcome
        say(traceback.format_exc().rstrip())
        outcome = b.error(e)
        if outcome == "error" and (upgraded := checkcap.upgrade_fault()):
            say(f"the runtime was upgraded to {upgraded} under this batch: a harness fault, not its entries'")
    finally:
        _disarm_stop(marker, stop)
    return _complete_batch(p, marker, m, bid, b, run_lock_path, run_lock, outcome, asked, upgraded)


def _complete_batch(p: Project, marker: Path, m: dict, bid: str, b: Batch, run_lock_path: Path,
                    run_lock, outcome: str, asked: dict | None, upgraded: str) -> int:
    """Record a finished push phase, hand its deploy to the after_push lock, and release its resources."""
    ff = []
    if b.pushed_sha and (also := push.fast_forward_list(b.d.get("fast_forward_also"))):
        try:                    # still under the target's push lock; a failure never undoes the push
            ff = push.fast_forward_also(b.repo, b.remote, b.pushed_sha, also, b.branch, say=say)
        except Exception as e:
            ff = [f"not ff {x}: {type(e).__name__}: {e}" for x in also]
    if b.pushed_sha and (mirrors := push.mirror_list(b.d.get("mirror_remotes"))):
        ff += push.mirror_safely(b.repo, b.pushed_sha, mirrors, f"{b.remote}/{b.branch}", say=say)
    # The reach check comes before the outcome is written: finalize settles a marker as soon as it has
    # one, so a later reach would miss the review's summary. Its fetch is bounded and it never raises.
    if outcome in ("pushed", "landed"):
        try:
            b.reach = push.reach(p, b.repo, b.target, b.pushed_sha or b.tip)
        except Exception as e:      # a fact for the notice; never in the way of the outcome
            say(f"cannot tell whether it is on the branch it is meant to reach: {type(e).__name__}: {e}")
        if b.reach:
            say(push.landing(b.pushed_sha or b.tip, b.target, b.reach)
                if b.pushed_sha else f"already on {b.target}{push.reach_words(b.reach)}")
    m = read_dict(marker) or m
    conflicts = b.conflicts()
    m.update(outcome=outcome, tip=b.tip, pushed_sha=b.pushed_sha, version=b.version, results=b.results(),
             checks=b.checks, rounds=b.rounds, message=b.message or None, conflicts=conflicts,
             reach=b.reach or None, scope_held=b.scopes or None, flaky_tests=b.flaky or None,
             pre_existing=b.pre_existing or None, yielded_to=b.yielded_to or None, phases=b.phases())
    ph = m["phases"]
    say(f"phases: merge {ph['merge_s']:.0f} s (entry checks {ph['entry_checks_s']:.0f} s, upgrade waits "
        f"{ph['upgrade_wait_s']:.0f} s), checks {ph['checks_s']:.0f} s, push {ph['push_s']:.0f} s")
    if ff:
        m["fast_forward"] = ff
    if conflicts["conflicted"]:
        say(f"conflicts: {conflicts['conflicted']} of {conflicts['entries']} entries, {conflicts['auto_resolved']} "
            f"settled without judgment ({conflicts['by_hunks']} by changes of different lines), "
            f"{conflicts['sent_back']} sent back")
    if outcome == "tip_failed":
        m["tip_check"] = b.detail_tip
        m["tip_tried"] = [e.get("id") for e in b.entries[:b.tip_tried]]
    if b.tip_passed:
        m["tip_passed"] = True
    if outcome == "stopped":
        m["stop"] = {**(asked or {}), "honoured": time.time()}
    if upgraded:
        m["upgraded"] = upgraded
    write_json(marker, m)
    say(f"batch {bid}: {outcome}" + (f" ({b.message})" if b.message and outcome != "pushed" else ""))
    # Hand over: the deploy runs under its own lock, so upgrades no longer wait (release.live_pushes).
    ap_path = _after_lock(p, bid)
    ap_lock = _hold(ap_path, f"push batch {bid} (after_push)")
    m.update(lock=str(ap_path), phase="after_push")
    write_json(marker, m)
    _forget(run_lock_path)
    run_lock.close()
    try:
        b.release_tree()
    except Exception as e:   # a tree left behind is swept by the next batch
        say(f"batch {bid}: could not release its worktree: {e}")
    if b.target_lock is not None:
        b.target_lock.close()
    if ap_lock is not None and outcome == "pushed" and _deploy_held(p, marker, m, ap_path, ap_lock):
        return EXIT.get(outcome, 1)
    if ap_lock is None:
        after = {"status": "skipped", "reason": "another process holds this batch's after_push lock"}
    else:
        try:
            after = _deploy(p, marker, m)
        except Exception as e:
            after = {"status": "failed", "exit": None, "tail": f"{type(e).__name__}: {e}", "ended": time.time()}
    _finish(p, marker, m, after, ap_lock)
    return EXIT.get(outcome, 1)


def _arm_stop(marker: Path):
    """Let `ttp push --stop-batch` stop this batch: its marker names STOP_SIGNAL (push.stop_batch sends it
    only then) and the handler (_on_stop) is installed. The handler it replaces, to put back. Only the
    main thread can install one; elsewhere the safe points alone honour a request."""
    _STOP.update(file=Path(marker), wait=0, pushing=False)
    try:
        old = signal.signal(STOP_SIGNAL, _on_stop)
    except ValueError:
        return None
    m = read_dict(marker) or {}
    m["stop_signal"] = STOP_SIGNAL.name
    write_json(marker, m)
    return old


def _disarm_stop(marker: Path, old) -> None:
    """The push phase ended: no stop from here on (its outcome is written next, and after_push is short)."""
    _STOP.update(file=None, wait=0, pushing=False)
    if old is not None:
        signal.signal(STOP_SIGNAL, old)
    for f in (Path(marker).with_suffix(STOP_SUFFIX), Path(marker).with_suffix(push.GIT_PUSH_SUFFIX)):
        try:
            f.unlink()
        except OSError:
            pass


def _resume(p: Project, marker: Path, m: dict, bid: str) -> int:
    """Step 13: the push phase ended (its outcome is in the marker) but after_push did not finish."""
    ap_path = _after_lock(p, bid)
    lock = _hold(ap_path, f"push batch {bid} (after_push)")
    if lock is None:
        say(f"another process runs the after_push of batch {bid}")
        return push.BUSY
    for old in {Path(m.get("lock") or ap_path), push._run_lock(marker)} - {ap_path}:
        if old.name.startswith("push:run-"):     # the push phase is over; upgrades need not wait
            fd = _inherited(old)
            _forget(old)
            if fd is not None:
                _Fd(fd).close()
    m.update(lock=str(ap_path), phase="after_push")
    write_json(marker, m)
    done = m.get("after_push") if isinstance(m.get("after_push"), dict) and m["after_push"].get("ended") else None
    if not done and m.get("outcome") == "pushed" and _deploy_held(p, marker, m, ap_path, lock):
        return 0
    say(f"resuming the after_push of batch {bid} ({m.get('outcome')})")
    try:
        after = done or _deploy(p, marker, m)
    except Exception as e:
        after = {"status": "failed", "exit": None, "tail": f"{type(e).__name__}: {e}", "ended": time.time()}
    _finish(p, marker, m, after, lock)
    return 0


def alive(marker: Path) -> bool:
    """Whether the batch process of `marker` still runs: the lock the marker names is held. The
    marker is read again after the test, as the process moves to another lock after the push."""
    m = read_dict(marker)
    if m.get("phase") == "finished":
        return False
    seen = set()
    while m.get("lock") and m["lock"] not in seen:
        seen.add(m["lock"])
        if not locks.any_free([Path(m["lock"])]):
            return True
        m = read_dict(marker)
        if m.get("phase") == "finished":
            return False
    return False


def summary(marker: Path, pushed_only: bool = False) -> int:
    """`ttp push --result <marker>` for a batch marker: 0 once it finished (or died), 1 while it runs.
    With `pushed_only`: 0 only when it pushed or landed, `push.NOT_PUSHED` when it finished without."""
    m = read_dict(marker)
    bid = m.get("id") or Path(marker).stem
    live = alive(Path(marker))
    m = read_dict(marker) or m
    if live:
        took = time.time() - float(m.get("started") or time.time())
        print(f"ttp push: batch {bid} still running ({m.get('phase')}, pid {m.get('pid')}, {took:.0f} s); "
              f"log: {m.get('log')}")
        return 1
    outcome = m.get("outcome")
    if not outcome:
        print(f"ttp push: batch {bid} ended without an outcome (killed, crashed or rebooted); log: {m.get('log')}")
        return push.NOT_PUSHED if pushed_only else 0
    sha = m.get("pushed_sha")
    head = f"batch {bid}: {outcome}" + (f", {str(sha)[:10]}" if sha else "") \
        + (f" as {m['version']}" if sha and m.get("version") else "") + f" to {m.get('target')}" \
        + (push.reach_words(m.get("reach")) if outcome in ("pushed", "landed") else "")
    print(f"ttp push: {head}" + (f" ({m['message']})" if m.get("message") and outcome != "pushed" else ""))
    for line in m.get("fast_forward") or []:
        print(f"  {'warning: ' if push.ff_warnings([line]) else ''}{line}")
    entries = {e.get("id"): e for e in m.get("entries") or [] if isinstance(e, dict)}
    for r in m.get("results") or []:
        e = entries.get(r.get("id")) or {}
        d = r.get("detail") or {}
        why = (f" in {', '.join(d['files'])}" if d.get("files") else "") + (f": {d['cmd']}" if d.get("cmd") else "") \
            + (f": {d['message']}" if d.get("message") else "")
        print(f"  #{r.get('id')} task {e.get('task')} {e.get('branch')}: {r.get('status')}{why}")
        for x in d.get("dropped_as_resolved") or []:
            if isinstance(x, dict):
                print(f"    left out {str(x.get('commit'))[:10]} as landed by {str(x.get('as'))[:10]}, which resolved "
                      f"a conflict in its lines of {', '.join(map(str, x.get('files') or []))}")
    a = m.get("after_push") or {}
    if m.get("phase") != "finished":
        print(f"  after_push: did not finish (the process ended in {m.get('phase')})")
    elif a.get("status") and a.get("status") != "skipped":
        print(f"  after_push: {a.get('status')}" + (f" ({a.get('cmd')}, exit {a.get('exit')})"
                                                     if a.get("status") != "ok" else ""))
    print(f"  log: {m.get('log')}")
    if outcome not in ("pushed", "landed", "nothing") or a.get("status") in ("failed", "timeout"):
        tail = push._detach_log_tail(m.get("log"))
        if tail:
            print(tail)
    return push.NOT_PUSHED if pushed_only and outcome not in ("pushed", "landed") else 0
