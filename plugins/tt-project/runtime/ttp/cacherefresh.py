# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A cheap refresh that keeps the coordinator session's prompt cache warm across an idle gap.

The daemon's cache wake used to be a full coordinator turn (a measured ~$1.20) just to re-send
the session's prefix, and a wake whose gap outlived the cache still paid a full re-read of its
context (a 1-hour cache write at 8x input). The refresh replays the last ok session wake's
recorded request instead: the same argv and cwd its run.json holds, a one-line answer prompt on
stdin, and the 1-hour cache lifetime, so the request's prefix is byte-identical, reads the
cached entry at the read price and refreshes its window. A replay of three days of this
project's wakes priced the 2 that followed a gap over an hour at $2.49 cold and $0.31 kept
warm (scripts/cache_gap_replay.py). The refresh replaces the turn-based cache wake;
coordinator.cache_wake_s (0: off) still gates it, coordinator.cache_wake_max bounds refreshes
in a row, and its spend is booked in the ledger under the "cache-refresh" source."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

from . import cachettl, coordsession, db as dbm, localspend
from .coordroute import OWN_SQL   # a lane or shadow turn resumes no session

KEY = "cache_refresh"     # kv: {"at": the last refresh that kept the cache warm, "fail": the last that did not, "n": in a row}
RETRY_S = 120.0           # a failed refresh is retried this much later, inside the same cache window
PROMPT = "Answer with the single word ok.\n"
TIMEOUT_S = 90.0
SOURCE = "cache-refresh"

_lock = threading.Lock()
_inflight: set[str] = set()   # run dirs whose refresh is under way


def last_run(db) -> tuple[list[str], dict, Path, str] | None:
    """(recorded argv, recorded env, run dir, cwd) of the last ok coordinator wake that left a 1h
    cache to refresh; None when the session's last wake went at 5m (its 1h-lifetime refresh would
    re-write the tail), the newest ok wake recorded no resumable session, or its argv names private
    files (an MCP config) the run deleted when it ended."""
    if (db.kv(coordsession.KEY) or {}).get(cachettl.SESSION, {}).get("ttl") != "1h":
        return None
    row = db.one("SELECT dir FROM runs WHERE role='coordinator' AND status='ok' AND dir IS NOT NULL AND "
                 + OWN_SQL + " ORDER BY COALESCE(ended, started) DESC, id DESC LIMIT 1")
    if not row or not row["dir"]:
        return None
    try:
        spec = json.loads((Path(row["dir"]) / "run.json").read_text())
        if not {"--resume", "--session-id"} & set(spec["argv"]) or spec.get("private_files"):   # a one-shot run refreshes a prefix no wake reads
            return None
        return spec["argv"], spec.get("env") or {}, Path(row["dir"]), spec["cwd"]
    except (OSError, ValueError, KeyError):
        return None


def refresh(p, cfg, log, background: bool = True):
    """Start the refresh in the background. False when nothing can be replayed, None while one
    for the same wake is already under way. `background=False` runs it in the caller's thread
    (tests)."""
    got = last_run(p.db)
    if not got:
        return False
    argv, recorded_env, run_dir, cwd = got
    argv = _argv_for(argv, p.db)   # kv read here: the thread must not touch the daemon's db
    with _lock:
        if str(run_dir) in _inflight:
            return None
        _inflight.add(str(run_dir))

    def work():
        try:
            proc = subprocess.run(argv, input=PROMPT.encode(), capture_output=True,
                                  timeout=TIMEOUT_S, cwd=cwd, env=_refresh_env(cfg, recorded_env))
            _book_run(p, proc, cfg, log)
        except (OSError, subprocess.SubprocessError) as e:
            log(f"cache refresh failed: {type(e).__name__}: {e}"[:400])
            _book_attempt(p, False)
        finally:
            with _lock:
                _inflight.discard(str(run_dir))

    if background:
        threading.Thread(target=work, name="cache-refresh", daemon=True).start()
    else:
        work()
    return True


def _parse_line(line: str):
    try:
        return json.loads(line)
    except ValueError:
        return None


def _argv_for(argv: list[str], db) -> list[str]:
    """The recorded argv resuming the session the kv knows: a --resume id is replaced, and the
    --session-id of the wake that started the session becomes --resume."""
    out = list(argv)
    sid = str((db.kv(coordsession.KEY) or {}).get("id") or "")
    for i, a in enumerate(out[:-1]):
        if a in ("--resume", "--session-id") and sid:
            out[i:i + 2] = ["--resume", sid]
            break
    return out


def ttl_env(cfg: dict) -> dict:
    from .providers import get_provider
    return get_provider(cfg.get("core_provider") or "claude").cache_env("1h")


def _refresh_env(cfg: dict, recorded: dict) -> dict:
    """The daemon's environment with the recorded run's request-shaping entries (the CLI's own
    flags and PATH; the run's identity variables stay the daemon's) and the 1-hour lifetime."""
    keep = {k: v for k, v in (recorded or {}).items()
            if k.startswith("CLAUDE_") or k == "PATH" or k.startswith("GIT_CONFIG_")}
    keep.pop("CLAUDE_CODE_PROMPT_CACHE_TTL", None)   # this request goes at 1h
    return {**os.environ, **keep, **ttl_env(cfg)}


def last_own_turn(db) -> float:
    """When the session's last own turn ended (a lane turn resumes no session): the cache's last use
    but for a refresh."""
    row = db.one("SELECT MAX(COALESCE(ended, started)) t FROM runs WHERE role='coordinator' AND " + OWN_SQL)
    return float(row["t"] or 0) if row else 0.0


def in_a_row(ref: dict, turn: float) -> int:
    """Refreshes in a row in kv record `ref`: a coordinator turn (at `turn`) since the last attempt
    starts the count over."""
    return 0 if turn > max(float(ref.get("at") or 0), float(ref.get("fail") or 0)) else int(ref.get("n") or 0)


def in_flight() -> bool:
    """Whether a refresh is under way: a coordinator turn waits for it, so the two never resume
    the session's transcript at once."""
    with _lock:
        return bool(_inflight)


def _book_attempt(p, ok: bool) -> None:
    """Remember a refresh attempt: a success is the cache's last use (the next refresh and the next
    wake wait from it); a failure leaves that time alone, so its retry stays inside the same cache
    window, and counts toward coordinator.cache_wake_max like a success."""
    now = time.time()
    d = dbm.DB(p.db.path)
    try:
        prev = d.kv(KEY) or {}
        n = in_a_row(prev, last_own_turn(d)) + 1
        d.set_kv(KEY, {**prev, "at" if ok else "fail": now, "n": n})
        if ok:   # the next wake judges its lifetime on this 1h write (cachettl.choose_session)
            d.set_kv(coordsession.KEY, cachettl.session_record(d.kv(coordsession.KEY), "resume", "1h", now))
    finally:
        d.close()


def _book_run(p, proc, cfg, log) -> None:
    """Book the refresh's spend through a connection of its own and record the attempt. A run
    that failed or booked no usage books nothing."""
    usage, model = {}, ""
    for line in proc.stdout.decode(errors="replace").splitlines():
        j = _parse_line(line) or {}
        msg = j.get("message") if isinstance(j.get("message"), dict) else {}
        for at in (j, msg):   # the call's usage: nested in a message, or on the result event
            if isinstance(at.get("usage"), dict):
                usage = at["usage"]
                model = str(msg.get("model") or model)
    if proc.returncode != 0 or not usage:
        why = (proc.stderr or b"no usage in its output").decode(errors="replace").strip()[:200]
        log(f"cache refresh failed (exit {proc.returncode}): {why}")
        _book_attempt(p, False)
        return
    _book_attempt(p, True)
    usd, _ = localspend.price(model or "opus", usage)
    d = dbm.DB(p.db.path)
    try:
        d.spend(cfg.get("core_provider") or "claude", usd, SOURCE, account=model or "opus",
                tokens_in=int(usage.get("input_tokens") or 0), tokens_out=int(usage.get("output_tokens") or 0))
    finally:
        d.close()
    log(f"cache refresh kept the session's prompt cache warm (${usd:.2f})")
