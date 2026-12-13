"""A compacted copy of the coordinator's session, which fork workers start from.

A worker forked from the coordinator's session holds the whole history, and with the worker's own prompt that
is usually past the agent's compaction threshold: every fork then summarized its copy before its first tool
call (22-130 s, and a compaction call each). The harness instead compacts one copy in the background, once per
coordinator session, and forks workers from it: they start with the summary and compact nothing.

The copy is kept while the coordinator's session has grown less than worker_fork_copy_bytes since it was made
and it is under worker_fork_copy_age_s old; the coordinator's records as they stand go into the worker's lead
(ctxfork.disk_block), so an older copy loses nothing that matters. Past half the age the next start also
rebuilds it, so a build, which is a paid compaction, runs at most once per half age however fast the session
grows. A start that finds no usable copy starts from the disk block and starts a build: a build never holds the
daemon's tick, and two never run at once, and no worker waits on a compaction. Only providers with
`fork_compact` (Claude Code) have one; the rest copy the whole session as before. A start that finds a build
under way does not wait for it: it starts from disk too. Its state is one file; the build books its cost to the
ledger through a connection of its own.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import coordsession, db as dbm
from .project import write_json
from .providers.base import new_session_id
from .util import as_float, read_dict

FILE = ("forkcopy.json",)
SOURCE = "fork-copy"      # the ledger source of a build's cost
BUILD_STALE_S = 900     # a build marker older than this died with its process
INSTRUCTIONS = ("Summarize this session for workers that continue from it: keep the user's orders and exact "
                "words, every open order and promise, the decisions and why, the restrictions, the findings and "
                "the failed attempts, and the state of each open task. Drop tool output and resolved chatter.")
ERROR_CHARS = 300       # the longest failure text kept in the state file
RETRY_S = 600           # after a failed build, the next one starts no sooner


def _in_thread(fn) -> None:
    threading.Thread(target=fn, name="forkcopy", daemon=True).start()


def copy_limits(cfg: dict) -> dict:
    s, d = coordsession.settings(cfg), coordsession.DEFAULTS
    return {"on": s.get("worker_fork_copy") is not False,
            "bytes": max(int(as_float(s["worker_fork_copy_bytes"], d["worker_fork_copy_bytes"])), 1),
            "age_s": max(as_float(s["worker_fork_copy_age_s"], d["worker_fork_copy_age_s"]), 1.0)}


def _forkcopy_file(p) -> Path:
    return p.state.joinpath(*FILE)


def read_copy_state(p) -> dict:
    return read_dict(_forkcopy_file(p))


def _write_copy_state(p, st: dict) -> None:
    path = _forkcopy_file(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, st)


def _session_bytes(prov, sid: str, env: dict | None, p) -> int:
    return prov.session_size(sid, str(p.base), env)


def usable(p, cfg: dict, prov, env: dict | None, src_id: str, now: float) -> tuple[dict | None, bool]:
    """(the copy a fork may start from, whether to rebuild it now): None when there is none, it was made
    from another session, its file is gone or the session has outgrown it. A copy that exists is rebuilt
    only once it is past half its age, so builds are spaced by it."""
    st = read_copy_state(p)
    lim = copy_limits(cfg)
    copy = st.get("copy")
    if not copy or st.get("src") != src_id or not st.get("tokens") or not _session_bytes(prov, str(copy), env, p):
        return None, True
    grown = _session_bytes(prov, src_id, env, p) - int(st.get("src_size") or 0)
    age = now - as_float(st.get("built"), 0)
    rebuild = age > lim["age_s"] / 2
    if grown < 0 or grown > lim["bytes"] or age > lim["age_s"]:
        return None, rebuild
    return st, rebuild


def building(p, now: float) -> bool:
    started = as_float(read_copy_state(p).get("building"), 0)
    return bool(started) and now - started < BUILD_STALE_S


def start_build(p, prov, env: dict | None, src_id: str, now: float, model: str = "", spawn=None) -> bool:
    """Start a background build of the copy unless one runs; whether one was started. `spawn(fn)` runs the
    build (default _in_thread: a daemon thread)."""
    st = read_copy_state(p)
    if building(p, now) or now - as_float(st.get("error_at"), 0) < RETRY_S:
        return False
    _write_copy_state(p, {**st, "building": now})

    def run() -> None:
        try:
            build_copy(p, prov, env, src_id, model)
        finally:
            done = read_copy_state(p)
            done.pop("building", None)
            _write_copy_state(p, done)

    (spawn or _in_thread)(run)
    return True


def build_copy(p, prov, env: dict | None, src_id: str, model: str = "") -> dict:
    """Make the copy now (the build thread's work): fork `src_id`, compact the fork, keep it and drop the
    one it replaces, and book what the run cost. Records the result in the state file; {"error": why} when
    it failed."""
    t0 = time.time()
    size = _session_bytes(prov, src_id, env, p)
    new = new_session_id()
    try:
        got = prov.compact_copy(src_id, str(p.base), env, new, INSTRUCTIONS, src_cwd=str(p.base), model=model)
    except Exception as e:   # a thread's failure is recorded, never lost: the next build waits RETRY_S
        got = {"error": f"{type(e).__name__}: {e}"}
    try:
        _book_ledger(p, prov, model, got.get("usage"))
    except Exception:   # a cost that cannot be booked never loses the copy
        pass
    st = read_copy_state(p)
    if got.get("error"):
        _write_copy_state(p, {**st, "error": str(got["error"])[:ERROR_CHARS], "error_at": time.time()})
        prov.drop_session(new, str(p.base), env)
        return got
    old = st.get("copy")
    entry = {"src": src_id, "src_size": size, "copy": new, "tokens": got["tokens"], "built": time.time(),
             "took_s": round(time.time() - t0, 1),
             **({"building": st["building"]} if st.get("building") else {})}   # the caller clears its own marker
    _write_copy_state(p, entry)
    if old and old != new:
        prov.drop_session(str(old), str(p.base), env)
    return entry


def _book_ledger(p, prov, model: str, usage) -> None:
    """The compaction run's own tokens at list price, in the ledger so the project's caps count them
    (through a connection of its own: this runs in the build thread)."""
    if usage is None:
        return
    from .daemon import _list_cost
    usd = _list_cost({"provider": prov.name, "model": model}, usage)
    if usd <= 0:
        return
    d = dbm.DB(p.db.path)
    try:
        d.spend(prov.name, usd, SOURCE, account=prov.name, estimated=bool(usage.estimated),
                tokens_in=usage.input_tokens, tokens_out=usage.output_tokens)
    finally:
        d.close()
