# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A cheap refresh that keeps the coordinator session's prompt cache warm across an idle gap.

The daemon's cache wake used to be a full coordinator turn (a measured ~$1.20) just to re-send
the session's prefix, and a wake whose gap outlived the cache still paid a full re-read of its
context (a 1-hour cache write at 8x input). The refresh replays the last ok session wake's
recorded request instead: the same argv and cwd its run.json holds, a one-line answer prompt on
stdin, and the 1-hour cache lifetime, so the request's prefix is byte-identical, reads the
cached entry at the read price and refreshes its window. A replay of three days of this
project's wakes priced the 2 that followed a gap over an hour at $4.97 cold and $0.55 kept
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

from . import coordsession, db as dbm, localspend

KEY = "cache_refresh"     # kv: {"at": when the last refresh ran, "n": refreshes in a row}
PROMPT = "Answer with the single word ok.\n"
TIMEOUT_S = 300.0
SOURCE = "cache-refresh"

_lock = threading.Lock()
_inflight: set[str] = set()   # run dirs whose refresh is under way


def last_run(db) -> tuple[list[str], Path, str] | None:
    """(recorded argv, run dir, cwd) of the last ok coordinator wake that left an argv, else None."""
    row = db.one("SELECT dir FROM runs WHERE role='coordinator' AND status='ok' AND dir IS NOT NULL "
                 "ORDER BY COALESCE(ended, started) DESC, id DESC LIMIT 1")
    if not row or not row["dir"]:
        return None
    try:
        spec = json.loads((Path(row["dir"]) / "run.json").read_text())
        return spec["argv"], Path(row["dir"]), spec["cwd"]
    except (OSError, ValueError, KeyError):
        return None


def stdin_bytes(run_dir: Path) -> bytes:
    """What the refresh feeds on stdin: the run's cached input blocks with its trailing wake
    message replaced by the one-line answer prompt. A session run has no input.jsonl: its
    cache-bearing prefix is the transcript the argv resumes, so it sends just the prompt."""
    try:
        lines = (run_dir / "input.jsonl").read_text().splitlines()
    except OSError:
        return PROMPT.encode()
    for line in lines:
        msg = _json(line) or {}
        content = msg.get("message", {}).get("content") if isinstance(msg.get("message"), dict) else None
        if not isinstance(content, list):
            continue
        blocks = [b for b in content if isinstance(b, dict) and "cache_control" in b]
        if blocks:
            blocks.append({"type": "text", "text": PROMPT})
            line = json.dumps({"type": "user", "message": {"role": "user", "content": blocks}})
            return (line + "\n").encode()
    return PROMPT.encode()


def fire(p, cfg, log, background: bool = True) -> bool:
    """Start the refresh in the background; False when nothing can be replayed, or a refresh for
    the same wake is already under way. `background=False` runs it in the caller's thread (tests)."""
    got = last_run(p.db)
    if not got:
        return False
    argv, run_dir, cwd = got
    with _lock:
        if str(run_dir) in _inflight:
            return False
        _inflight.add(str(run_dir))

    def work():
        try:
            out = subprocess.run(_argv_for(argv, p.db), input=stdin_bytes(run_dir), capture_output=True,
                                 timeout=TIMEOUT_S, cwd=cwd, env=ttl_env(cfg))
            _book(p, out.stdout, log)
        except (OSError, subprocess.SubprocessError) as e:
            log(f"cache refresh failed: {type(e).__name__}: {e}"[:400])
        finally:
            with _lock:
                _inflight.discard(str(run_dir))

    if background:
        threading.Thread(target=work, name="cache-refresh", daemon=True).start()
    else:
        work()
    return True


def _json(line: str):
    try:
        return json.loads(line)
    except ValueError:
        return None


def _argv_for(argv: list[str], db) -> list[str]:
    """The recorded argv, its --resume session id replaced by the session the kv knows."""
    out = list(argv)
    sid = str((db.kv(coordsession.KEY) or {}).get("id") or "")
    for i, a in enumerate(out[:-1]):
        if a == "--resume" and sid and out[i + 1] != sid:
            out[i + 1] = sid
    return out


def ttl_env(cfg: dict) -> dict:
    from .providers import get_provider
    return {**os.environ, **get_provider(cfg.get("core_provider") or "claude").cache_env("1h")}


def _book(p, out: bytes, log) -> None:
    """Book the refresh's spend through a connection of its own and remember when it ran (the
    next refresh and the next wake wait from it)."""
    usage, model = {}, ""
    for line in out.decode(errors="replace").splitlines():
        j = _json(line) or {}
        msg = j.get("message") if isinstance(j.get("message"), dict) else {}
        for at in (j, msg):   # the call's usage: nested in a message, or on the result event
            if isinstance(at.get("usage"), dict):
                usage = at["usage"]
                model = str(msg.get("model") or model)
    usd, _ = localspend.price(model or "opus", usage)
    d = dbm.DB(p.db.path)
    try:
        d.spend("claude", usd, SOURCE, account=model or "opus",
                tokens_in=int(usage.get("input_tokens") or 0), tokens_out=int(usage.get("output_tokens") or 0))
        prev = d.kv(KEY) or {}
        d.set_kv(KEY, {"at": time.time(), "n": int(prev.get("n") or 0) + 1})
        log(f"cache refresh kept the session's prompt cache warm (${usd:.2f})")
    finally:
        d.close()
