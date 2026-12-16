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
The turn is retried once; a failure leaves the session as it was (coordsession.compacted_after). An
urgent message does not wait behind it: the daemon starts none while one waits (the next answer starts it),
and msgurgent.reach cancels one under way (cancel): the session stays as it was and the next answer's
due check tries again.
The next wake leads with the restore from disk (coordsession.restore), as after any compaction.
Its spend is booked in the ledger under the "compaction" source, netted against the session's total."""
from __future__ import annotations
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from . import cacherefresh, coordsession, db as dbm

SOURCE = "compaction"
CANCEL_WAIT_S = 5.0   # cancel_running() waits this long for the stopped compaction to release the session
CLOCK_SLACK_S = 1.0   # a record stamped just before the turn's own start still counts as its
USD_PLACES = 6   # a booked cost keeps micro-dollars
TIMEOUT_S = 600.0   # a compaction summarizes the whole history: far longer than a one-word cache refresh
_live: dict[str, dict] = {}   # run dir -> {"proc", "cancelled", "done"} of each compaction under way (cacherefresh._lock)


class _Cancelled(Exception):
    pass


def _session_snapshot(prov, sid: str, cwd: str, env: dict) -> list[tuple[Path, int | None, bytes | None]]:
    """(path, size, content) of each file holding the session's saved state, as a cancelled compaction must
    restore it: an append-only transcript keeps only its size, a file rewritten in place (size None: it
    did not exist) its content too."""
    out = []
    for path in prov.session_state_files(sid, cwd, env):
        try:
            data = None if prov.session_append_only else path.read_bytes()
            out.append((path, path.stat().st_size, data))
        except FileNotFoundError:
            if not prov.session_append_only:
                out.append((path, None, None))
    return out


def _restore_session(snapshot: list[tuple[Path, int | None, bytes | None]]) -> None:
    """Return the saved state to what it was before the compaction: drop the bytes it appended to a
    transcript, put back a rewritten file's content, remove a file it created."""
    for path, size, data in snapshot:
        if size is None:
            path.unlink(missing_ok=True)
        elif data is not None:
            path.write_bytes(data)
        elif path.stat().st_size > size:
            with path.open("r+b") as f:
                f.truncate(size)



def after_answer(cfg: dict) -> bool:
    """Whether the core provider's sessions are compacted after the answer (due)."""
    from .providers import get_provider
    return bool(getattr(get_provider(cfg.get("core_provider") or "claude"), "after_answer", False))


def due(cfg: dict, state, model: str, provider) -> bool:
    """Whether the session just recorded is to be compacted before the next wake."""
    return bool(getattr(provider, "after_answer", False)) and coordsession.compact_due(cfg, state, model, True)


def compaction_running() -> bool:
    """Whether an after-answer compaction, rather than only a cache refresh, is in flight."""
    with cacherefresh._lock:
        return bool(_live)


def cancel_running() -> bool:
    """Stop the compaction under way, so a coordinator turn can resume the session now. It counts as a
    try that changed nothing: no failure is recorded and the next answer's due check compacts again.
    Waits up to CANCEL_WAIT_S for its thread to let go of the session. True only once one has released it."""
    stopped = []
    with cacherefresh._lock:
        for h in _live.values():
            proc = h["proc"]   # none yet, running, or the first try's, over: the second try then starts none
            h["cancelled"] = True
            if proc is not None and proc.poll() is None:
                proc.kill()
            stopped.append(h)
    return bool(stopped) and all(h["done"].wait(CANCEL_WAIT_S) for h in stopped)


def _run_compaction(h: dict, argv, prompt: str, cwd, env) -> subprocess.CompletedProcess:
    """The compaction turn as a process cancel_running() can kill; `h` its _live entry."""
    if h["cancelled"]:
        raise _Cancelled()
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, env=env)
    with cacherefresh._lock:   # a cancel_running() before this point finds no process: it is killed here
        h["proc"] = proc
        if h["cancelled"]:
            proc.kill()
    try:
        out, err = proc.communicate((prompt + "\n").encode(), timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def start(p, cfg, log, run_dir, background: bool = True, context_tokens: int = 0, wake=None) -> bool:
    """Compact the session after the wake whose run dir this is, in the background (the next wake
    waits for it: cacherefresh.in_flight). `context_tokens` is the size the wake recorded: the floor
    of a provider whose turn reports none. `wake()` is called when the compaction ends, so the daemon
    loop acts on the freed session at once. False when the wake's request cannot be replayed."""
    from .providers import get_provider
    prov = get_provider(cfg.get("core_provider") or "claude")
    got = cacherefresh.replay_spec(run_dir, resumes=bool(prov.compact_prompt))
    if not got:
        return False
    argv, recorded_env, run_dir, cwd = got
    sid = str((p.db.kv(coordsession.KEY) or {}).get("id") or "")   # read here: the thread must not touch the daemon's db
    if prov.compact_prompt:
        argv = cacherefresh._argv_for(argv, p.db)
    base = cacherefresh._session_base(p.db, argv, run_dir)
    if not (turn := prov.compact_turn(argv, sid)):
        return False
    argv, prompt = turn
    if prov.compact_prompt:   # an agent's own /compact takes instructions; the others' turns fix their own prompt
        prompt = f"{prompt} {coordsession.summary_instructions(cfg)}".strip()
    with cacherefresh._lock:
        if str(run_dir) in cacherefresh._inflight:
            return False
        cacherefresh._inflight[str(run_dir)] = time.time()
        _live[str(run_dir)] = h = {"proc": None, "cancelled": False, "done": threading.Event()}
    log(f"coordinator session turn: start role=coordinator kind=compaction run_dir={run_dir}")

    def work():
        def rollback_cancelled() -> None:
            try:
                _restore_session(snapshot)
            except Exception as e:   # the thread's end is otherwise silent: a half-compacted session must leave a line
                log(f"session compaction cancelled, its rollback failed, the session may be half-compacted: {type(e).__name__}: {e}"[:400])
                raise
            log("session compaction cancelled for an urgent message: the session is kept; the next answer compacts again")

        try:
            try:   # taken here, so a state that cannot be read leaves nothing registered; a cancel before it starts nothing
                snapshot = _session_snapshot(prov, sid, str(cwd), recorded_env)
            except OSError as e:   # no rollback for a cancel: leave the session alone, the next answer tries again
                log(f"session compaction skipped, the session's saved state cannot be read: {type(e).__name__}: {e}"[:400])
                return
            cancelled = False
            for attempt in (1, 2):
                began = time.time() - CLOCK_SLACK_S
                try:
                    proc = _run_compaction(h, argv, prompt, cwd, cacherefresh._refresh_env(cfg, recorded_env))
                    post = (prov.compact_result(proc.stdout, sid, began, recorded_env)
                            if proc.returncode == 0 or h["cancelled"] else None)
                    if h["cancelled"] and post is None:
                        # a cancel: book what the turn spent (an estimate when a killed one reports
                        # nothing), then return the session to what it was before the compaction
                        _book(p, proc, cfg, base, context_tokens if proc.returncode != 0 else 0)
                        cancelled = True
                        break
                except _Cancelled:
                    cancelled = True
                    break
                except (OSError, subprocess.SubprocessError) as e:
                    if h["cancelled"]:
                        cancelled = True
                        break
                    log(f"session compaction try {attempt} failed: {type(e).__name__}: {e}"[:400])
                    continue
                _book(p, proc, cfg, base)
                if post is not None:
                    _record(p, cfg, True, post, prov, proc, log, context_tokens)
                    return
                log(f"session compaction try {attempt} failed (exit {proc.returncode}): "
                    f"{(proc.stderr or b'no compact boundary in its output').decode(errors='replace').strip()[:200]}")
            if cancelled:   # outside the try above: a failing restore must not run again as a process error
                rollback_cancelled()
                return
            _record(p, cfg, False, 0, prov, None, log)
        finally:
            with cacherefresh._lock:
                cacherefresh._inflight.pop(str(run_dir), None)
                _live.pop(str(run_dir), None)
            h["done"].set()
            if wake:
                wake()

    if background:
        threading.Thread(target=work, name="coord-compaction", daemon=True).start()
    else:
        work()
    return True


def _record(p, cfg, ok: bool, post: int, prov, proc, log, wake_tokens: int = 0) -> None:
    sid = ""
    if proc is not None:
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".jsonl") as f:
            f.write(proc.stdout)
            f.flush()
            sid = str(prov.parse(Path(f.name)).session_id or "")
    d = dbm.DB(p.db.path)
    try:
        note = prov.compact_note(proc.stdout) if ok and proc is not None else ""
        if note and not post:   # the chat is not shrunk: the wake's size stays the floor, or the next wake compacts again
            post = wake_tokens
        with d.tx():   # waits for the daemon's own write of the wake: only the compaction's fields go over a fresh read
            now = time.time()
            state = coordsession.compacted_after(d.kv(coordsession.KEY), ok, now, post, sid)
            coordsession.save_state(d, state, now)
        if note:   # no switch: the answer is the summary
            from .relay import agent_orders
            if path := coordsession.save_note(SimpleNamespace(db=d, state=p.state), sid or state["id"], note, agent_orders(cfg)):
                log(f"coordinator session note saved to {path}")
    finally:
        d.close()
    if ok:
        c = state["compactions"][-1]
        log(f"coordinator session {c['session'][:8]} compacted in place after its answer: "
            f"{c['before']} -> {c['after']} tokens")
    else:
        log("coordinator session compaction failed twice: the session is kept; the agent's own ceiling guards it")


def _book(p, proc, cfg, base: float | None, context_tokens: int = 0) -> None:
    """Book the turn's spend: the session's running total the provider reports, less `base` (the
    total before it), never below zero. A cancelled turn with no reported cost is estimated from
    `context_tokens`, the input size its wake recorded; 0 books only what its output reports."""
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
        estimated = u.estimated
        tokens_in = u.input_tokens
        if not usd and context_tokens > 0:
            from .budget import estimate_cost
            model = cacherefresh._flag(proc.args, "--model")
            usd = estimate_cost(d, cfg, core, model, {"input": context_tokens})
            estimated, tokens_in = True, tokens_in or context_tokens
        if not u.estimated and reported > 0:   # the next refresh or compaction of this session nets against it
            d.set_kv(cacherefresh.KEY, {**(d.kv(cacherefresh.KEY) or {}), "total": reported,
                                        "session": cacherefresh._flag(proc.args, "--resume")})
        if usd > 0 or tokens_in or u.output_tokens:
            d.spend(core, round(usd, USD_PLACES), SOURCE, account=core, estimated=estimated,
                    tokens_in=tokens_in, tokens_out=u.output_tokens)
    finally:
        d.close()
