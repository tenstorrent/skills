"""The runnable CPU demand of a remote checks host, so a check run there waits on that host's load.

A check that runs on another machine (its own "host", delivery.checks_host, a spill host: push.remote_host)
uses none of this machine's CPU, so it neither waits for this machine's load guard (testslots.load_guard)
nor takes its host-wide checks slot or test slots (push.run_slot). It waits instead while that host's
runnable demand is near its cores (at or above checks.spill_load_near x them, or checks.load_guard x them
where lower), and never starts there while it is: checks.push_load_wait_s only says how often it tells the
wait again. Runs from this machine that started there in the last checks.spill_hold_s count in its demand, one run's
cores each (checklane.run_cores), since the host's reading may not show them yet: many runs waiting for
one host start a few at a time as its demand allows, never all at once.

reading(host) is one ssh read of the host's /proc/stat twice, SAMPLE_S apart: the busy cores over that
window, or the runnable tasks (procs_running, less the reader) where more, and the host's core count
(its cpuN lines). Readings are cached CACHE_S per host in this process; an unreadable host (ssh fails,
no /proc/stat) gives None, cached too, so it never holds a run.
"""
from __future__ import annotations

import fcntl
import json
import subprocess
import time
from typing import Callable

from . import hostcpu

CACHE_S = 30.0
SAMPLE_S = 1
WATCH_TIMEOUT_S = 15   # the daemon's once-a-minute watch (hostload.remote) gives up sooner: it reads host after host
TIMEOUT_S = 75     # a slow host's login alone takes 30-40 s (key exchange, auth: ConnectTimeout does not cover them)
POLL_S = 15.0
TELL_MIN_S = 60.0   # the wait is told again at most this often
SEP = "--ttp-sample--"
SCRIPT = f"cat /proc/stat && sleep {SAMPLE_S} && echo {SEP} && cat /proc/stat"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ForwardAgent=no"]   # no agent use there

_CACHE: dict = {}   # host: (monotonic time, (demand, cores) or None)


def parse(text: str) -> tuple[float, int] | None:
    """(runnable demand in cores, cores) from SCRIPT's output, or None."""
    if SEP not in text:
        return None
    a, b = text.split(SEP, 1)
    ja, jb = hostcpu.jiffies(a), hostcpu.jiffies(b)
    cores = sum(1 for line in b.splitlines() if line.startswith("cpu") and line[3:4].isdigit())
    if not ja or not jb or cores < 1 or (dt := jb[1] - ja[1]) <= 0:
        return None
    busy = max(0.0, min(1.0, (jb[0] - ja[0]) / dt)) * cores
    ra, rb = hostcpu.running(a), hostcpu.running(b)
    runnable = None if ra is None or rb is None else max(0.0, (ra + rb) / 2 - 1)
    return (busy if runnable is None else max(busy, runnable)), cores


def reading(host: str, run=subprocess.run, clock=time.monotonic, fresh: bool = False,
            timeout: float = TIMEOUT_S) -> tuple[float, int] | None:
    """(demand, cores) of `host` (above), cached CACHE_S unless `fresh`; None when it cannot be read."""
    now = clock()
    if not fresh and (hit := _CACHE.get(host)) and 0 <= now - hit[0] < CACHE_S:
        return hit[1]
    got = None
    if host and not host.startswith("-"):
        from .remotecheck import _config_args
        try:
            r = run([*SSH, *_config_args(host), "--", host, SCRIPT], capture_output=True, text=True, timeout=timeout,
                    stdin=subprocess.DEVNULL)
            got = parse(r.stdout or "") if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            got = None
    _CACHE[host] = (now, got)
    return got


def factor() -> float:
    """The share of a check host's cores its demand may reach before no new run starts there: the lower of
    checks.spill_load_near (checkspill.load_near) and checks.load_guard (testslots.load_guard_factor); 0 (the guard
    off) holds none."""
    from . import checkspill, testslots
    return min(f, checkspill.load_near() or f) if (f := testslots.load_guard_factor()) else 0.0


def _starts_file(host: str):
    from . import checkcap
    return checkcap.slot_dir() / "remote" / f"{host}.starts"


def _starts(text: str, now: float) -> list[float]:
    """The start times in a starts file's `text` from the last checks.spill_hold_s (checkspill.hold_s): a run
    started this recently may not show in its host's demand yet."""
    from . import checkspill
    hold = checkspill.hold_s()
    try:
        got = json.loads(text or "[]")
    except ValueError:
        return []
    return [float(t) for t in got if isinstance(t, (int, float)) and 0 <= now - float(t) < hold] \
        if isinstance(got, list) else []


def held(host: str, start: bool = False, fresh: bool = False, now: Callable[[], float] = time.time,
         timeout: float = TIMEOUT_S) -> str:
    """Why no new check run may start on `host` now, or "": its demand, with one run's cores for each run
    this machine started there in the last checks.spill_hold_s, is at or above factor() x its cores. With `start` the
    answer "" also records this run's start (under the host's starts file lock, so runs waiting together
    each see the others). An unreadable host never holds a run, nor one that does not answer within `timeout`."""
    from . import checklane
    if not (f := factor()) or (r := reading(host, fresh=fresh, timeout=timeout)) is None:
        return ""
    path = _starts_file(host)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
    except OSError:
        fh = None
    try:
        if fh is not None:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.seek(0)
        t = now()
        recent = _starts(fh.read() if fh is not None else "", t)
        demand = r[0] + len(recent) * checklane.run_cores(None, r[1])
        if demand < f * r[1]:
            if start and fh is not None:
                fh.seek(0)
                fh.truncate(0)
                fh.write(json.dumps([*recent, t]))
                fh.flush()
            return ""
    finally:
        if fh is not None:
            fh.close()
    return (f"the check host {host}'s CPU is overloaded: its runnable demand of {r[0]:.1f} cores"
            + (f" (and {len(recent)} run(s) just started there from this machine)" if recent else "")
            + f" is near its {r[1]} cores (no check starts at {f:g} x or above: checks.spill_load_near, "
              "CPU limit checks.load_guard)")


def guard_line(why: str, bound: float | None) -> str:
    """The limit line naming the remote load guard, its threshold setting and what ends the wait."""
    return (f"held by the remote load guard (threshold checks.load_guard x the host's cores; 0 turns it off): "
            f"{why}; waiting until it drops, never starting there while it is")


def wait(hosts: list[str], say: Callable[[str], None], bound: float | None,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
         note: Callable[[str], None] | None = None,
         move: Callable[[str], list[str] | None] | None = None) -> str:
    """Wait while one of `hosts` is overloaded (held): never start on one that is. `bound` (seconds; None:
    once) is how often the wait is told again. "" once all may start, each start recorded (held's `start`).
    `note` (a limit line for status, e.g. checkspill.note_limit) names the guard and its settings while it
    waits, and gets "" once the wait ends.
    `move(host)`, tried each `bound` the wait lasts, may route the checks waiting on held `host` elsewhere (a
    spill host with free cores): it returns the hosts still to wait for (None: nothing moved, keep waiting);
    "moved" once none are left."""
    start, said, told_at, noted, tried_at = clock(), "", clock(), "", clock()
    try:
        while True:
            host, why = next(((h, w) for h in hosts if (w := held(h))), ("", ""))
            if not why:   # each host again, fresh and under its lock, recording this start
                host, why = next(((h, w) for h in hosts if (w := held(h, start=True, fresh=True))), ("", ""))
                if not why:
                    return ""
            if move is not None and bound is not None and clock() - tried_at >= bound:
                tried_at = clock()
                if (left := move(host)) is not None:
                    hosts, said = list(left), ""
                    if not hosts:
                        return "moved"
                    continue
            if note and host != noted:
                note(guard_line(why, bound))
                noted = host
            if host != said:   # once per host it waits for, not at each new reading
                say(f"{why}; waiting for it to drop, never starting there while it is"
                    + (f" (told again every {bound:.0f}s, checks.push_load_wait_s)" if bound is not None else ""))
                said, told_at = host, clock()
            elif bound is not None and clock() - told_at >= max(bound, TELL_MIN_S):
                say(f"{why}; still waiting after {clock() - start:.0f}s, never starting there while it is")
                told_at = clock()
            sleep(POLL_S)
    finally:
        if noted:
            note("")
