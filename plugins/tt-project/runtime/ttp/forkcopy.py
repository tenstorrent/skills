"""A compacted copy of the coordinator's session, which fork workers start from.

A worker forked from the coordinator's session holds the whole history, and with the worker's own prompt that
is usually past the agent's compaction threshold: every fork then summarized its copy before its first tool
call (22-130 s, and a compaction call each). The harness instead compacts one copy in the background, once per
coordinator session, and forks workers from it: they start with the summary and compact nothing.

The copy is kept while the coordinator's session has grown less than worker_fork_copy_bytes since it was made
and it is under worker_fork_copy_age_s old; the orders and chat newer than it go into the worker's lead
(ctxfork.disk_block). Past half of either limit the next start also rebuilds it. A start that finds no usable
copy takes the path it took before this module and starts a build: a build never holds the daemon's tick, and
two never run at once. Only providers with `fork_compact` (Claude Code) have one; the rest copy the whole
session as before. Its state is one file, written by the build thread, so the thread never touches the database.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import coordsession
from .project import durable_write
from .providers.base import new_session_id
from .util import as_float

FILE = ("forkcopy.json",)
BUILD_STALE_S = 900     # a build marker older than this died with its process
INSTRUCTIONS = ("Summarize this session for workers that continue from it: keep the user's orders and exact "
                "words, every open order and promise, the decisions and why, the restrictions, the findings and "
                "the failed attempts, and the state of each open task. Drop tool output and resolved chatter.")
RETRY_S = 600           # after a failed build, the next one starts no sooner


def _spawn(fn) -> None:
    threading.Thread(target=fn, name="forkcopy", daemon=True).start()


def settings(cfg: dict) -> dict:
    s = coordsession.settings(cfg)
    return {"on": s.get("worker_fork_copy") is not False,
            "bytes": max(int(as_float(s.get("worker_fork_copy_bytes"), 200_000)), 1),
            "age_s": max(as_float(s.get("worker_fork_copy_age_s"), 3600), 1.0)}


def _path(p) -> Path:
    return p.state.joinpath(*FILE)


def load(p) -> dict:
    try:
        got = json.loads(_path(p).read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(p, st: dict) -> None:
    path = _path(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    durable_write(path, json.dumps(st))


def _size(prov, sid: str, env: dict | None, p) -> int:
    return prov.session_size(sid, str(p.base), env)


def usable(p, cfg: dict, prov, env: dict | None, src_id: str, now: float) -> tuple[dict | None, bool]:
    """(the copy a fork may start from, whether to rebuild it now): None when there is none, it was made
    from another session, its file is gone or the session has outgrown it."""
    st = load(p)
    lim = settings(cfg)
    copy = st.get("copy")
    if not copy or st.get("src") != src_id or not st.get("tokens") or not _size(prov, str(copy), env, p):
        return None, True
    grown = _size(prov, src_id, env, p) - int(st.get("src_size") or 0)
    age = now - as_float(st.get("built"), 0)
    if grown < 0 or grown > lim["bytes"] or age > lim["age_s"]:
        return None, True
    return st, grown > lim["bytes"] / 2 or age > lim["age_s"] / 2


def building(p, now: float) -> bool:
    started = as_float(load(p).get("building"), 0)
    return bool(started) and now - started < BUILD_STALE_S


def start_build(p, prov, env: dict | None, src_id: str, now: float,
                spawn=None) -> bool:
    """Start a background build of the copy unless one runs; whether one was started. `spawn(fn)` runs the
    build (default _spawn: a daemon thread)."""
    st = load(p)
    if building(p, now) or now - as_float(st.get("error_at"), 0) < RETRY_S:
        return False
    _save(p, {**st, "building": now})

    def run() -> None:
        try:
            build(p, prov, env, src_id)
        finally:
            done = load(p)
            done.pop("building", None)
            _save(p, done)

    (spawn or _spawn)(run)
    return True


def build(p, prov, env: dict | None, src_id: str) -> dict:
    """Make the copy now (the build thread's work): fork `src_id`, compact the fork, keep it and drop the
    one it replaces. Records the result in the state file; {"error": why} when it failed."""
    t0 = time.time()
    size = _size(prov, src_id, env, p)
    new = new_session_id()
    try:
        got = prov.compact_copy(src_id, str(p.base), env, new, INSTRUCTIONS, src_cwd=str(p.base))
    except Exception as e:   # a thread's failure is recorded, never lost: the next build waits RETRY_S
        got = {"error": f"{type(e).__name__}: {e}"}
    st = load(p)
    if got.get("error"):
        _save(p, {**st, "error": str(got["error"])[:300], "error_at": time.time(),
                  "unbooked": round(float(got.get("usd") or 0) + float(st.get("unbooked") or 0), 6)})
        prov.drop_session(new, str(p.base), env)
        return got
    old = st.get("copy")
    entry = {"src": src_id, "src_size": size, "copy": new, "tokens": got["tokens"], "pre": got.get("pre", 0),
             "usd": got.get("usd", 0.0), "built": time.time(), "took_s": round(time.time() - t0, 1),
             "unbooked": round(float(got.get("usd") or 0) + float(st.get("unbooked") or 0), 6)}
    _save(p, entry)
    if old and old != new:
        prov.drop_session(str(old), str(p.base), env)
    return entry


def book(p, provider: str, now: float) -> None:
    """Book what the builds spent as one finished run row, so the project's spend counts it (main thread:
    the build thread never writes the database)."""
    st = load(p)
    usd = float(st.get("unbooked") or 0)
    if usd <= 0:
        return
    st["unbooked"] = 0
    _save(p, st)
    p.db.x("INSERT INTO runs(task,role,provider,started,ended,status,exit_code,cost_usd,cost_basis,note) "
           "VALUES(?,?,?,?,?,?,?,?,?,?)",
           (None, "forkcopy", provider, now - float(st.get("took_s") or 0), now, "done", 0, usd, "reported",
            json.dumps({"copy": str(st.get("copy") or "")[:8], "tokens": st.get("tokens"), "pre": st.get("pre")})))
