# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The persistent coordinator session's compaction between wakes.

An agent that compacts when its context crosses a size does it on the first request that crosses it,
and the wake that carries a new digest is that request: the compaction runs before the answer, on the
digest's own turn. For a provider whose CLI runs a compaction prompt on a resumed session
(Provider.compact_prompt) the harness compacts after the answer instead: once the answer is recorded
and the session is over coordsession.limit(), this replays the answer's own recorded request (the
cache refresh's mechanism, cacherefresh.py) with that prompt, on the same session, before the next
wake. The agent's own switch then sits at coordsession.ceiling(), near the window, as a safety net.
The turn is retried once; a failure leaves the session as it was (coordsession.compacted_after).
The next wake leads with the restore from disk (coordsession.restore), as after any compaction.
Its spend is booked in the ledger under the "compaction" source, netted against the session's total."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

from . import cacherefresh, coordsession, db as dbm

SOURCE = "compaction"
TIMEOUT_S = 600.0   # a compaction summarizes the whole history: far longer than a one-word cache refresh


def due(cfg: dict, state, model: str, provider) -> bool:
    """Whether the session just recorded is to be compacted before the next wake."""
    return bool(getattr(provider, "compact_prompt", "")) and coordsession.compact_due(cfg, state, model)


def start(p, cfg, log, run_dir, background: bool = True) -> bool:
    """Compact the session after the wake whose run dir this is, in the background (the next wake
    waits for it: cacherefresh.in_flight). False when the wake's request cannot be replayed."""
    from .providers import get_provider
    got = cacherefresh.replay_spec(run_dir)
    if not got:
        return False
    argv, recorded_env, run_dir, cwd = got
    argv = cacherefresh._argv_for(argv, p.db)   # read here: the thread must not touch the daemon's db
    base = cacherefresh._session_base(p.db, argv, run_dir)
    prov = get_provider(cfg.get("core_provider") or "claude")
    prompt = prov.compact_prompt
    with cacherefresh._lock:
        if str(run_dir) in cacherefresh._inflight:
            return False
        cacherefresh._inflight.add(str(run_dir))

    def work():
        try:
            for attempt in (1, 2):
                try:
                    proc = subprocess.run(argv, input=(prompt + "\n").encode(), capture_output=True, timeout=TIMEOUT_S,
                                          cwd=cwd, env=cacherefresh._refresh_env(cfg, recorded_env))
                except (OSError, subprocess.SubprocessError) as e:
                    log(f"session compaction try {attempt} failed: {type(e).__name__}: {e}"[:400])
                    continue
                post = _post_tokens(proc.stdout) if proc.returncode == 0 else None
                _book(p, proc, cfg, base)
                if post is not None:
                    _record(p, True, post, prov, proc, log)
                    return
                log(f"session compaction try {attempt} failed (exit {proc.returncode}): "
                    f"{(proc.stderr or b'no compact boundary in its output').decode(errors='replace').strip()[:200]}")
            _record(p, False, 0, prov, None, log)
        finally:
            with cacherefresh._lock:
                cacherefresh._inflight.discard(str(run_dir))

    if background:
        threading.Thread(target=work, name="coord-compaction", daemon=True).start()
    else:
        work()
    return True


def _post_tokens(out: bytes) -> int | None:
    """The history's size right after, from the compact_boundary event in the run's output (0: it gave
    none); None when the run compacted nothing."""
    for line in out.splitlines():
        if b'"compact_boundary"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        meta = ev.get("compact_metadata") or {}
        return int(meta.get("post_tokens") or meta.get("postTokens") or 0)
    return None


def _record(p, ok: bool, post: int, prov, proc, log) -> None:
    sid = ""
    if proc is not None:
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as f:
            f.write(proc.stdout)
            f.flush()
            sid = str(prov.parse(Path(f.name)).session_id or "")
    d = dbm.DB(p.db.path)
    try:
        state = coordsession.compacted_after(d.kv(coordsession.KEY), ok, time.time(), post, sid)
        d.set_kv(coordsession.KEY, state)
    finally:
        d.close()
    if ok:
        c = state["compactions"][-1]
        log(f"coordinator session {c['session'][:8]} compacted in place after its answer: "
            f"{c['before']} -> {c['after']} tokens")
    else:
        log("coordinator session compaction failed twice: the session is kept; the agent's own ceiling guards it")


def _book(p, proc, cfg, base: float | None) -> None:
    """Book the turn's spend: the session's running total the provider reports, less `base` (the
    total before it), never below zero."""
    from .providers import get_provider
    import tempfile
    core = cfg.get("core_provider") or "claude"
    with tempfile.NamedTemporaryFile(suffix=".jsonl") as f:
        f.write(proc.stdout)
        f.flush()
        u = get_provider(core).parse(Path(f.name))
    reported = float(u.cost_usd or 0)
    usd = reported - base if base is not None and not u.estimated and reported >= base else reported
    d = dbm.DB(p.db.path)
    try:
        if not u.estimated and reported > 0:   # the next refresh or compaction of this session nets against it
            d.set_kv(cacherefresh.KEY, {**(d.kv(cacherefresh.KEY) or {}), "total": reported,
                                        "session": cacherefresh._flag(proc.args, "--resume")})
        if usd > 0:
            d.spend(core, round(usd, 6), SOURCE, account=core, estimated=u.estimated,
                    tokens_in=u.input_tokens, tokens_out=u.output_tokens)
    finally:
        d.close()
