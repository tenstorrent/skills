# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A host-wide cap on chat-provider calls in flight (account setting chat.max_inflight).

A chat endpoint may be shared with other users, so the calls every project and run on this host
send to it at once (workers' bridges, benches, probes, babysat runs) are counted together: each
call holds one slot while it is in flight, from the request until its answer (a stream's last line)
is read. Unset or 0 (the shipped default): no cap, and acquire() returns at once.

Slots are files `slot.<i>` under the account's locks/chat-inflight folder, each held by an flock on
its own open file, so a process that dies frees its slot with it (the kernel drops the lock); a
call that finds no free slot waits, polling with jitter, and its wait is counted (Waits). A model
also holds a model-<digest>.slot.<i> lease, up to its own current level.

Refusals: a capacity or rate-limit answer (HTTP 429, 503, 529) halves that model's allowed level at
once (floor 1, refused()); it then comes back by one per quiet minute (RESTORE_S), never above the
cap. Each level lives in its own level file beside the slots, written under level.lock. Calls already
in flight when a level drops finish; global slots keep the total across models at or below the cap.

Priority: three classes, normal > mid > low, from the process's TTP_CHAT_PRIORITY (`low` or `mid`;
unset or anything else is normal; `ttp bench`, `ttp model-bench` and the tool probe set low, and
children inherit it). A call takes no free slot while a call of a higher class is waiting for one:
on the global slots (any model) or on its own model's level. A normal or mid call that waits marks
itself with a `wait.*` or `wait-mid.*` file it holds an flock on (gone with the process, like a slot),
keyed by model when only that model's level holds it back; a lower call only orders itself behind
those, never ahead. After its yielding window, a low call's mark reserves the next matching slot;
other callers honor that reservation until it acquires a slot or stops waiting.

Call outcomes: every finished call may be appended to calls.jsonl beside the slots (record(), one
O_APPEND line each: time, outcome ok, refusal (REFUSALS) or error, class, model, and the project
when known), under a shared flock on calls.lock that pruning takes exclusively, so no append is lost
to a prune. Lines older than KEEP_S go at most once per PRUNE_EVERY_S. load() counts the trailing
minutes' calls and refusals in total, by class and by project (`ttp chat-load`).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import random
import time
from pathlib import Path

KEY = "chat.max_inflight"   # account setting: the cap (a whole number; unset or 0: no cap)
DIR = "chat-inflight"   # under the account home's locks/
RESTORE_S = 60.0   # one more call allowed per this many quiet seconds after a refusal
LOW_YIELD_S = 30.0   # the longest a low call yields before reserving its next matching slot
LOW_YIELD_TIMEOUT_FRACTION = 0.5   # shorter timeouts reserve after this fraction has elapsed
POLL_S = (0.2, 1.0)   # a waiting call's next try, a random wait in this range
REFUSALS = (429, 503, 529)   # answers that lower the level
PRIORITY_ENV = "TTP_CHAT_PRIORITY"   # "low" or "mid": wait while a higher class waits (benches, probes, A/B runs)
CLASSES = ("low", "mid", "normal")   # lowest first
MARKS = {"normal": "wait.", "mid": "wait-mid.", "low": "wait-low."}   # low marks only after yielding
CALLS, CALLS_LOCK, PRUNED = "calls.jsonl", "calls.lock", "calls.pruned"
KEEP_S, PRUNE_EVERY_S = 2 * 3600.0, 600.0   # outcomes kept this long; pruned at most this often
OUTCOMES = ("ok", "refusal", "error")


def priority(environ=None) -> str:
    """The call class from TTP_CHAT_PRIORITY: "low", "mid", else "normal"."""
    v = str((os.environ if environ is None else environ).get(PRIORITY_ENV) or "").strip().lower()
    return v if v in ("low", "mid") else "normal"


def low_priority(environ=None) -> bool:
    return priority(environ) == "low"


def cap() -> int:
    """The host's cap from the account settings, read fresh; 0 for none."""
    from .project import load_account_settings
    try:
        v = (load_account_settings().get("chat") or {}).get("max_inflight")
    except (OSError, ValueError):
        return 0
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0


def folder() -> Path:
    from .project import HOME_DIR
    return HOME_DIR / "locks" / DIR


def _model_key(model: str | None) -> str:
    """A stable, path-safe key for one model's leases and level."""
    return hashlib.sha256(str(model).encode()).hexdigest() if model else ""


def _level_path(model: str | None = None) -> Path:
    key = _model_key(model)
    return folder() / (f"level-{key}.json" if key else "level.json")


def _read_level(model: str | None = None) -> dict:
    try:
        got = json.loads(_level_path(model).read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def allowed(now: float | None = None, limit: int | None = None, model: str | None = None) -> int:
    """How many calls of `model` may be in flight now: the cap, or its refusal level plus one per
    quiet RESTORE_S since; 0 when there is no cap."""
    c = cap() if limit is None else limit
    if c <= 0:
        return 0
    lv = _read_level(model)
    try:
        level, at = int(lv["level"]), float(lv["at"])
    except (KeyError, TypeError, ValueError):
        return c
    now = time.time() if now is None else now
    return max(1, min(c, level + int(max(0.0, now - at) // RESTORE_S)))


def refused(now: float | None = None, model: str | None = None) -> int:
    """Record `model`'s refusal: halve its level at once (floor 1). Returns its new level (0: no cap)."""
    c = cap()
    if c <= 0:
        return 0
    d = folder()
    try:
        d.mkdir(parents=True, exist_ok=True)
        fd = os.open(d / "level.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return 0
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        now = time.time() if now is None else now
        level = max(1, allowed(now, c, model) // 2)
        from .project import durable_write
        # A lost level after a power cut only restarts the backoff at the full cap: no sync needed.
        durable_write(_level_path(model), json.dumps({"level": level, "at": round(now, 3)}), sync=False)
        return level
    except OSError:
        return 0
    finally:
        os.close(fd)


class Slot:
    """One held global slot and, for a model, one per-model lease; release() frees both, at most once."""

    def __init__(self, fd: int | None = None, index: int = -1, waited_s: float = 0.0,
                 model_fd: int | None = None, model: str | None = None):
        self.fd, self.index, self.waited_s = fd, index, waited_s
        self.model_fd, self.model = model_fd, model

    def release(self) -> None:
        fd, self.fd = self.fd, None
        model_fd, self.model_fd = self.model_fd, None
        for held_fd in (fd, model_fd):
            if held_fd is not None:
                try:
                    os.close(held_fd)   # closing the file drops its flock
                except OSError:
                    pass

    def __enter__(self) -> "Slot":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _try(d: Path, n: int, prefix: str = "slot.") -> tuple[int, int] | None:
    for i in range(n):
        try:
            fd = os.open(d / f"{prefix}{i}", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, i
        except OSError:
            os.close(fd)
    return None


def _lease(d: Path, model: str | None, n: int, limit: int) -> tuple[int, int, int | None] | str:
    """Take one of the model's own slots and one global slot, or neither: then which was full,
    "own" (the model's level) or "global"."""
    if not model:
        got = _try(d, n)
        return (*got, None) if got else "global"
    own = _try(d, n, f"model-{_model_key(model)}.slot.")
    if own is None:
        return "own"
    got = _try(d, limit)
    if got is None:
        os.close(own[0])
        return "global"
    return got[0], got[1], own[0]


def _live(f: Path, remove: bool = True) -> bool:
    """True while some process holds `f`'s flock; remove a dead caller's file unless it is stable."""
    try:
        fd = os.open(f, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        if remove:
            try:
                f.unlink()
            except OSError:
                pass
        return False
    finally:
        os.close(fd)


def _mark_prefix(cls: str, model: str | None = None) -> str:
    """A model's mark carries its key; a global or model-less mark has no model key."""
    key = _model_key(model)
    return MARKS[cls] + (f"m{key}." if key else "")


def waiting(cls: str, d: Path | None = None, model: str | None = None, ignore: Path | None = None) -> bool:
    """Whether a call of `cls`, apart from the caller's own mark, waits on these slots."""
    d = folder() if d is None else d
    pats = [MARKS[cls] + "[0-9]*"] + ([_mark_prefix(cls, model) + "*"] if model else [])
    return any(f != ignore and _live(f, cls != "low") for pat in pats for f in d.glob(pat)) \
        if d.is_dir() else False


def higher_waiting(cls: str, d: Path | None = None, model: str | None = None) -> bool:
    """Whether a higher class or an aged low call reserved the global slots or this model's level."""
    return waiting("low", d, model) or any(waiting(c, d, model) for c in CLASSES[CLASSES.index(cls) + 1:])


def _mark_waiting(d: Path, cls: str = "normal", model: str | None = None) -> tuple[int, Path] | None:
    prefix = _mark_prefix(cls, model)
    if cls == "low":
        got = _try(d, 1, prefix)   # one reservation per scope: contenders never block one another
        return (got[0], d / f"{prefix}0") if got else None
    f = d / f"{prefix}{os.getpid()}.{random.getrandbits(32):08x}"
    try:
        fd = os.open(f, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return fd, f


def _unmark(mark: tuple[int, Path] | None) -> None:
    if mark:
        if not mark[1].name.startswith(MARKS["low"]):
            try:
                mark[1].unlink()
            except OSError:
                pass
        os.close(mark[0])   # a low reservation keeps one inode, so contenders cannot lock different files


def acquire(timeout_s: float, sleep=time.sleep, clock=time.monotonic, low: bool | None = None,
            cls: str | None = None, model: str | None = None) -> Slot | None:
    """A slot for one call of `model`, waiting up to `timeout_s`; None when none came free in time.
    No cap: a Slot that holds nothing, at once. The cap and the model's level are read again on every
    try. `cls` (default: TTP_CHAT_PRIORITY; `low` True or False is "low" or "normal") takes no slot
    while a call of a higher class waits for the same model."""
    if cls not in CLASSES:
        cls = priority() if low is None else "low" if low else "normal"
    start, mark, marked, promoted = clock(), None, None, False
    try:
        while True:
            limit = cap()
            n = allowed(limit=limit, model=model)
            if n <= 0:
                return Slot(model=model)
            d = folder()
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError:
                return Slot(model=model)   # the account home cannot be written: no cap can hold, never stop the call
            own = mark[1] if mark else None
            blocked = waiting("low", d, model, own) if promoted else higher_waiting(cls, d, model)
            got = ("own" if model else "global") if blocked else _lease(d, model, n, limit)
            if not isinstance(got, str):
                return Slot(got[0], got[1], round(clock() - start, 3), got[2], model)
            waited = clock() - start
            promote = cls == "low" and not promoted and timeout_s > 0 and waited < timeout_s \
                and waited >= min(LOW_YIELD_S, timeout_s * LOW_YIELD_TIMEOUT_FRACTION)
            if promote:
                promoted = True
            elif waited >= timeout_s:
                return None
            marked_cls = cls in MARKS and (cls != "low" or promoted)
            if marked_cls and marked != got:   # a lower class yields to the kind of wait this call is in
                _unmark(mark)
                mark = _mark_waiting(d, cls, model if got == "own" else None)
                marked = got if mark else None
            if promote:
                continue
            sleep(random.uniform(*POLL_S))
    finally:
        _unmark(mark)


def held() -> int:
    """How many slots are held now (a read: each free one is locked and let go at once)."""
    d = folder()
    n = 0
    for f in sorted(d.glob("slot.*")) if d.is_dir() else ():
        try:
            fd = os.open(f, os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            n += 1
        finally:
            os.close(fd)
    return n


class Waits:
    """One run's slot waits, for its exit record: calls, waits (calls that waited), total, p90, and
    calls that found no slot in time (timeouts) and refusals that lowered the level."""

    def __init__(self):
        self.calls, self.timeouts, self.refusals, self._w = 0, 0, 0, []

    def add(self, waited_s: float) -> None:
        self.calls += 1
        self._w.append(float(waited_s))

    def export(self) -> dict:
        w = sorted(self._w)
        waited = [x for x in w if x > 0.0]
        p90 = w[min(len(w) - 1, int(0.9 * len(w)))] if w else 0.0
        return {"calls": self.calls, "waits": len(waited), "waited_s": round(sum(waited), 1),
                "p90_s": round(p90, 2), "timeouts": self.timeouts, "refusals": self.refusals}

    def __bool__(self) -> bool:
        return bool(self.calls or self.timeouts or self.refusals)


def outcome(status: int | None) -> str:
    """A finished call's outcome from its HTTP status: refusal (REFUSALS), error (another 4xx or 5xx,
    or 0 for no answer), else ok."""
    if status in REFUSALS:
        return "refusal"
    return "error" if status is not None and (status == 0 or status >= 400) else "ok"


def record(result: str, cls: str | None = None, project: str | None = None, now: float | None = None,
           model: str | None = None) -> bool:
    """Append one finished call's outcome (ok, refusal or error) to the host's record; False when it
    could not be written (never raises). Callers that reach the endpoint themselves (bench runners)
    record theirs with record_call()."""
    if result not in OUTCOMES:
        return False
    now = time.time() if now is None else now
    row = {"ts": round(now, 3), "outcome": result, "class": cls if cls in CLASSES else priority()}
    project = project if project is not None else os.environ.get("TTP_PROJECT")
    if project:
        row["project"] = str(project)
    if model:
        row["model"] = str(model)
    d = folder()
    try:
        d.mkdir(parents=True, exist_ok=True)
        lk = os.open(d / CALLS_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        fcntl.flock(lk, fcntl.LOCK_SH)
        fd = os.open(d / CALLS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(row, separators=(",", ":")) + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        return False
    finally:
        os.close(lk)
    try:
        due = now - (d / PRUNED).stat().st_mtime >= PRUNE_EVERY_S
    except OSError:
        due = True
    if due:
        prune(now, wait=False)
    return True


def record_call(status: int | None, project: str | None = None, cls: str | None = None,
                now: float | None = None, model: str | None = None) -> bool:
    """record() from a call's HTTP status (None or 2xx: ok)."""
    return record(outcome(status), cls, project, now, model)


def prune(now: float | None = None, wait: bool = True) -> int:
    """Drop outcome lines older than KEEP_S, holding calls.lock exclusively (`wait` False: skip when
    another process holds it). Returns the lines kept, -1 when skipped."""
    now = time.time() if now is None else now
    d = folder()
    try:
        lk = os.open(d / CALLS_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return -1
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        keep = [r for r in _rows(d) if now - r["ts"] <= KEEP_S]
        from .project import durable_write
        # A lost prune only keeps old lines a while longer: no sync needed.
        durable_write(d / CALLS, "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in keep), sync=False)
        (d / PRUNED).touch()
        os.utime(d / PRUNED, (now, now))
        return len(keep)
    except OSError:
        return -1
    finally:
        os.close(lk)


def _rows(d: Path) -> list[dict]:
    try:
        text = (d / CALLS).read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            r = json.loads(line)
            r["ts"] = float(r["ts"])
        except (ValueError, TypeError, KeyError):
            continue   # a torn or foreign line
        if isinstance(r, dict) and r.get("outcome") in OUTCOMES:
            out.append(r)
    return out


def _tally(rows: list[dict]) -> dict:
    calls, refusals = len(rows), sum(r["outcome"] == "refusal" for r in rows)
    return {"calls": calls, "refusals": refusals, "errors": sum(r["outcome"] == "error" for r in rows),
            "refusal_pct": round(100.0 * refusals / calls, 2) if calls else 0.0}


def load(minutes: float = 60.0, now: float | None = None) -> dict:
    """The trailing `minutes`' finished calls on this host: calls, refusals, errors and refusal_pct in
    total, `by_class`, `by_project` (calls with no project under "") and `by_model` (with each model's
    allowed level now; 0 with no cap)."""
    now = time.time() if now is None else now
    rows = [r for r in _rows(folder()) if 0.0 <= now - r["ts"] <= minutes * 60.0]
    by_class = {c: _tally([r for r in rows if r.get("class") == c]) for c in CLASSES}
    projects = sorted({str(r.get("project") or "") for r in rows})
    by_project = {p: _tally([r for r in rows if str(r.get("project") or "") == p]) for p in projects}
    models = sorted({str(r.get("model")) for r in rows if r.get("model")})
    by_model = {m: {**_tally([r for r in rows if r.get("model") == m]), "allowed": allowed(now, model=m)}
                for m in models}
    return {"minutes": minutes, "since": round(now - minutes * 60.0, 3), **_tally(rows),
            "by_class": by_class, "by_project": by_project, "by_model": by_model}
