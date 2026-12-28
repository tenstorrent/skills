# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What TT Cloud serves now, read every hour. A model it no longer lists leaves every list at once (route.load drops it). A new one gets a
tool-call test the same hour, then the benchmark (tt.bench, a command) by itself; its row decides what it is used for."""
from __future__ import annotations

import json, os, shlex, subprocess, threading

from . import bridge, route, store

TOOL = {"type": "function", "function": {"name": "read_sensor", "description": "Read a sensor's value.", "parameters": {
    "type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}}


def smoke(model: str, tt: dict) -> str:
    """Can it call a tool and use what comes back? '' if so, else what went wrong."""
    body = {"model": model, "max_tokens": 4000, "tools": [TOOL], "messages": [{"role": "user", "content": "Read the sensor named north, then answer with only its value."}]}
    try:
        for _ in range(2):
            code, d = bridge.call_upstream(body, tt, 120, who="probe")
            if code != 200:
                return f"{code}: {str(d.get('error'))[:200]}"
            msg = d["choices"][0]["message"]
            if len(body["messages"]) == 3:
                return "" if "417" in (msg.get("content") or "") else f"it did not use the tool's answer: {str(msg.get('content'))[:200]}"
            call = msg["tool_calls"][0]
            if (call["function"]["name"], json.loads(call["function"]["arguments"])) != ("read_sensor", {"name": "north"}):
                return f"wrong tool call: {str(call)[:200]}"
            body["messages"] += [{"role": "assistant", "content": msg.get("content"), "tool_calls": [call]}, {"role": "tool", "tool_call_id": call["id"], "content": "417"}]
    except (KeyError, IndexError, TypeError, ValueError) as e:
        return f"no tool call ({type(e).__name__})"


def window(model: str, tt: dict) -> int:
    """How long a session on it may get, in tokens (TT Cloud does not say): the most it reads within 45 s and still knows the first line of."""
    for size in (300000, 128000):
        text = "The code of box A is 482913.\n" + "river stone lamp chair " * (size // 4) + "\nWhat is the code of box A? Answer with only the number."
        code, d = bridge.call_upstream({"model": model, "max_tokens": 4000, "messages": [{"role": "user", "content": text}]}, tt, 45, who="probe")
        if code == 200 and "482913" in (d["choices"][0]["message"].get("content") or ""):
            return size
    return 0


def note(**kw) -> None:
    with store.edited(store.home() / "hosted.json", {}) as s:
        s.update(kw)


def hourly() -> None:
    if store.now() - bridge.state().get("looked", 0) > 3600 and bridge.upstream_key(route.load()["tt"]):
        note(looked=store.now())
        threading.Thread(target=look, daemon=True).start()


def look() -> None:
    if route.path().exists() and store.read_json(route.path()) is None:
        return note(looked=store.now() - 3000)       # a slip in a hand edit: the reserved models are not known now
    cfg, was, told = route.load(gone=False), bridge.state(), []
    tt, out = cfg["tt"], route.reserved(cfg)
    code, d = bridge.call_upstream(None, tt, 20, "/models")
    if not (listed := {m["id"] for m in d.get("data") or []} if code == 200 and isinstance(d, dict) else set()):
        return note(looked=store.now() - 3000)       # a list we could not read says nothing about a model: again in 10 minutes
    measured = {r["model"] for rows in cfg["bench"].values() for r in rows if r["engine"] == "tt"}
    named, tried, passed = {tt["default"], *tt["models"], *measured}, was.get("tried") or {}, was.get("passed") or {}      # tried: when last tested
    note(gone=(gone := sorted({*named, *passed} - listed)))
    for m in sorted({*gone} - {*was.get("gone", [])}):
        bridge.event("gone", m)
        told.append(f"{m} is no longer on TT Cloud's list: nothing uses it any more.")
    for m in sorted(listed - named - {*out, *passed}):
        if store.now() - tried.get(m, 0) < 86000:            # it failed: tried again a day later
            continue
        size = 0 if (why := smoke(m, tt)) else window(m, tt)
        why = why or ("" if size else "it does not read 128000 tokens within 45 s")
        bridge.event("smoke", m, ok=not why, why=why, window=size)
        if not why:                       # it runs on the server's defaults, and gets work once it has a row
            passed[m] = size
        if not why.startswith(("429", "5")):         # full or down now: asked again in an hour
            if not (why and m in tried):
                told.append(f"{m} is new on TT Cloud. Test: {why or f'passed, sessions of up to {size} tokens; the benchmark follows by itself'}.")
            tried[m] = store.now()
    todo = [m for m in dict.fromkeys([*tt["models"], *passed]) if m in listed - measured - {*out}]
    note(tried=tried, passed=passed, bench=todo)
    if not (owner := next((n for n in store.local() if store.project(n).get("self")), None)):
        return
    if told:
        store.event(owner, "models", "\n".join(told))
    if todo and tt.get("bench"):          # every hour until all have a row: the command keeps what is done, and ends at once when it runs already
        for m in todo:
            if m not in (was.get("bench") or []):
                bridge.event("bench", m)
        subprocess.run([str(store.lib() / "bin" / "ttp2"), "keep", f"{tt['bench']} {shlex.join(todo)}", "--log", str(store.home() / "bench-hosted.log")],
                       env={**os.environ, "TTP2_PROJECT": owner}, capture_output=True, timeout=60)
