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
in a row, and its spend is booked in the ledger under the "cache-refresh" source. The replay resumes the session, so Claude Code reports
the session's running total: a refresh books only what that total rose by (_book_run)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import cachettl, coordsession, db as dbm
from .coordroute import OWN_SQL   # a lane or shadow turn resumes no session

KEY = "cache_refresh"     # kv: {"at": the last refresh that kept the cache warm, "fail": the last that did not, "n": in a row}
RETRY_S = 120.0           # a failed refresh is retried this much later, inside the same cache window
PROMPT = "Answer with the single word ok.\n"
TIMEOUT_S = 90.0
SOURCE = "cache-refresh"
RENET_KEY = "renet_cache_refresh"   # kv: renet() ran once
RENET_SINCE = 1795478400.0          # 2026-11-24 00:00 UTC: refreshes booked at the session's total since then

_lock = threading.Lock()
_inflight: dict[str, float] = {}   # run dirs whose refresh or compaction is under way -> when it began


def last_run(db) -> tuple[list[str], dict, Path, str] | None:
    """(recorded argv, recorded env, run dir, cwd) of the last ok coordinator wake that left a 1h
    cache to refresh; None when the session's last wake went at 5m (its 1h-lifetime refresh would
    re-write the tail), the newest ok wake recorded no resumable session, or its argv names private
    files (an MCP config) the run deleted when it ended."""
    if (db.kv(coordsession.KEY) or {}).get(cachettl.SESSION, {}).get("ttl") != "1h":
        return None
    row = db.one("SELECT dir FROM runs WHERE role='coordinator' AND status='ok' AND dir IS NOT NULL AND "
                 + OWN_SQL + " ORDER BY COALESCE(ended, started) DESC, id DESC LIMIT 1")
    return replay_spec(row["dir"]) if row and row["dir"] else None


def replay_spec(run_dir, resumes: bool = True) -> tuple[list[str], dict, Path, str] | None:
    """last_run()'s tuple for the wake whose run dir this is: None for a one-shot run or private files
    (`resumes` False: the caller adds the resume itself, so the recorded argv needs none)."""
    try:
        spec = json.loads((Path(run_dir) / "run.json").read_text())
        if resumes and not {"--resume", "--session-id"} & set(spec["argv"]) or spec.get("private_files"):   # a one-shot run refreshes a prefix no wake reads
            return None
        return spec["argv"], spec.get("env") or {}, Path(run_dir), spec["cwd"]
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
    base = _session_base(p.db, argv, run_dir)
    with _lock:
        if str(run_dir) in _inflight:
            return None
        _inflight[str(run_dir)] = time.time()
    log(f"coordinator session turn: start role=coordinator kind=cache-refresh run_dir={run_dir}")

    def work():
        try:
            proc = subprocess.run(argv, input=PROMPT.encode(), capture_output=True,
                                  timeout=TIMEOUT_S, cwd=cwd, env=_refresh_env(cfg, recorded_env))
            _book_run(p, proc, cfg, log, base)
        except (OSError, subprocess.SubprocessError) as e:
            log(f"cache refresh failed: {type(e).__name__}: {e}"[:400])
            _book_attempt(p, False)
        finally:
            with _lock:
                _inflight.pop(str(run_dir), None)

    if background:
        threading.Thread(target=work, name="cache-refresh", daemon=True).start()
    else:
        work()
    return True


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
            if k.startswith("CLAUDE_") or k in ("PATH", "CODEX_HOME") or k.startswith("GIT_CONFIG_")}
    keep.pop("CLAUDE_CODE_PROMPT_CACHE_TTL", None)   # this request goes at 1h
    return {**os.environ, **keep, **ttl_env(cfg)}


def last_own_turn(db) -> float:
    """When the session's last own turn ended (a lane turn resumes no session): the cache's last use
    but for a refresh."""
    row = db.one("SELECT COALESCE(ended, started) t FROM runs WHERE role='coordinator' AND " + OWN_SQL
                 + " ORDER BY COALESCE(ended, started) DESC LIMIT 1")   # newest first off the runs_role_last index
    return float(row["t"] or 0) if row else 0.0


def in_a_row(ref: dict, turn: float) -> int:
    """Refreshes in a row in kv record `ref`: a coordinator turn (at `turn`) since the last attempt
    starts the count over."""
    return 0 if turn > max(float(ref.get("at") or 0), float(ref.get("fail") or 0)) else int(ref.get("n") or 0)


def in_flight() -> bool:
    """Whether a refresh is under way: a coordinator turn waits for it, so the two never resume
    the session's transcript at once."""
    return in_flight_since() is not None


def in_flight_since() -> float | None:
    """When the oldest refresh or session compaction under way began: a coordinator-session turn with no run row."""
    with _lock:
        return min(_inflight.values(), default=None)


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


def _session_base(db, argv: list[str], run_dir: Path) -> float | None:
    """The resumed session's running total before this refresh: the replayed wake's last reported
    total, or the last refresh's of the same session when higher. None when neither shows one."""
    from .providers import claude
    sid = _flag(argv, "--resume")
    ref = db.kv(KEY) or {}
    totals = [claude.result_total(run_dir / "output.jsonl"),
              ref.get("total") if sid and ref.get("session") == sid else None]
    return max((float(t) for t in totals if t is not None), default=None)


def _book_run(p, proc, cfg, log, base: float | None = None) -> None:
    """Book the refresh's spend (the provider's own reading of its output) through a connection of
    its own and record the attempt. A run that failed or booked no usage books nothing. The report
    is the resumed session's running total: it books what that rose by since `base`
    (_session_base), never below its own tokens at list price; a report below `base` (a restarted
    count) books as it stands."""
    from .providers import get_provider
    core = cfg.get("core_provider") or "claude"
    with tempfile.NamedTemporaryFile(suffix=".jsonl") as f:
        f.write(proc.stdout)
        f.flush()
        u = get_provider(core).parse(Path(f.name))
    if proc.returncode != 0 or not (u.input_tokens or u.cache_read_tokens or u.cache_write_tokens):
        why = (proc.stderr or b"no usage in its output").decode(errors="replace").strip()[:200]
        log(f"cache refresh failed (exit {proc.returncode}): {why}")
        _book_attempt(p, False)
        return
    _book_attempt(p, True)
    usd = reported = float(u.cost_usd or 0)
    if base is not None and not u.estimated and reported - base >= -1e-6:
        from .daemon import _list_cost
        own = _list_cost({"provider": core, "model": _flag(proc.args, "--model")}, u)
        usd = round(max(reported - base, own, 0.0), 6)
    d = dbm.DB(p.db.path)
    try:
        if not u.estimated and reported > 0:   # the next refresh of this session nets against it
            d.set_kv(KEY, {**(d.kv(KEY) or {}), "total": reported, "session": _flag(proc.args, "--resume")})
        d.spend(core, usd, SOURCE, account=core, estimated=u.estimated,
                tokens_in=u.input_tokens, tokens_out=u.output_tokens)
    finally:
        d.close()
    log(f"cache refresh kept the session's prompt cache warm (${usd:.2f})")


def _flag(argv, flag: str) -> str:
    argv = list(argv or [])
    return str(argv[argv.index(flag) + 1]) if flag in argv[:-1] else ""


def renet(db) -> list[tuple[float, float, float]]:
    """Once per project (kv RENET_KEY): refreshes since RENET_SINCE booked before _book_run netted
    them carry the session's running total. Each gets a negative ledger row at its own time down to
    what the total rose by since the wake it replayed (the last ok own coordinator wake before it)
    or an earlier refresh after that wake. Only lowers; a report below that base stays. Returns
    (ts, booked before, booked after) of each row changed."""
    from .providers import claude
    with db.tx():   # the rows and the marker commit together: a failed pass never subtracts twice
        if db.kv(RENET_KEY):
            return []
        changed, seen = [], []
        for row in db.q("SELECT * FROM ledger WHERE source=? AND ts>=? AND usd>0 ORDER BY ts, id", (SOURCE, RENET_SINCE)):
            wake = db.one("SELECT dir, COALESCE(ended, started) t FROM runs WHERE role='coordinator' AND status='ok' "
                          "AND dir IS NOT NULL AND COALESCE(ended, started)<=? AND " + OWN_SQL +
                          " ORDER BY COALESCE(ended, started) DESC, id DESC LIMIT 1", (row["ts"],))
            totals = ([claude.result_total(Path(wake["dir"]) / "output.jsonl")] +
                      [usd for ts, usd in seen if ts > float(wake["t"] or 0)]) if wake else []
            seen.append((float(row["ts"]), float(row["usd"])))
            base = max((t for t in totals if t is not None), default=None)
            if base is None or not 1e-6 < base <= row["usd"] + 1e-6:
                continue
            after = round(row["usd"] - base, 6)
            db.spend(row["provider"], after - row["usd"], SOURCE, account=row["account"] or "",
                     estimated=bool(row["estimated"]), ts=float(row["ts"]))
            changed.append((float(row["ts"]), float(row["usd"]), after))
        db.set_kv(RENET_KEY, {"at": time.time(), "rows": len(changed),
                              "usd_before": round(sum(c[1] for c in changed), 6),
                              "usd_after": round(sum(c[2] for c in changed), 6)})
    return changed
