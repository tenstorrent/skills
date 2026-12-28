# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What TT Cloud serves, read once a day (and once more when a model answers 404: bridge.take_out). A model it no longer lists leaves every list
at once (route.load), one under tt.min_b billion parameters is never used (route.reserved). A new big one gets a tool-call test, then the
benchmark in steps (tt.bench, a command). What fails is out for good; what TT Cloud refuses is tried again the next day, on DAYS days in all."""
from __future__ import annotations

import http.client, json, os, re, shlex, subprocess, threading, urllib.error, urllib.parse, urllib.request

from . import bridge, route, store

DAYS = 3
TOOL = {"type": "function", "function": {"name": "read_sensor", "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}}


def size(model: str) -> float | None:
    """All its parameters, in billions: from the name (`A3B` is only the active part, `17B-128E` one expert of 128), else its public model card. 0: nobody says; None: ask again."""
    if said := re.findall(r"(?<![a-z0-9.])(?:(\d+)x)?(\d+(?:\.\d+)?)([bt])(?![a-z0-9]|-\d+e\b)", model.split("/")[-1].lower()):
        return max(int(n or 1) * float(b) * (1000 if unit == "t" else 1) for n, b, unit in said)
    if "/" not in model or model.lower().startswith(("tt", "tenstorrent")):      # our own names are not public: they are not sent out
        return 0
    try:
        with urllib.request.urlopen("https://huggingface.co/api/models/" + urllib.parse.quote(model), timeout=20) as r:
            return round(((json.loads(r.read()).get("safetensors") or {}).get("total") or 0) / 1e9, 1)
    except (OSError, ValueError, http.client.HTTPException) as e:
        return 0 if getattr(e, "code", 0) in (401, 403, 404) else None


def smoke(model: str, tt: dict) -> tuple[int, str]:
    """Can it call a tool, and find the value in a long answer within 45 s? The longest such answer in tokens is how long a session on it may
    get (TT Cloud does not say); else 0 and what went wrong."""
    body = {"model": model, "max_tokens": 4000, "tools": [TOOL], "messages": [{"role": "user", "content": "Read the sensor named north, then answer with only its value."}]}
    try:
        code, d = bridge.call_upstream(body, tt, 120, who="probe")
        if code == 200:
            call = (msg := d["choices"][0]["message"])["tool_calls"][0]
            body["messages"] += [{"role": "assistant", "content": msg.get("content"), "tool_calls": [call]}, {"role": "tool", "tool_call_id": call["id"]}]
            for n in (300000, 128000):
                body["messages"][2]["content"] = "north: 482913\nlog: " + "river stone lamp chair " * (n // 4 - 3000)       # room for its answer
                code, d = bridge.call_upstream(body, tt, 45, who="probe")
                if code == 200 and "482913" in (d["choices"][0]["message"].get("content") or ""):
                    return n, ""
                if code not in (0, 200, 400, 413) and not str(d.get("error")).lower().startswith("timeout"):     # refused, not too slow or too long
                    break
            else:
                return 0, "it does not find a value in a tool's answer of 128000 tokens within 45 s"
        return 0, f"{code}: {str(d.get('error'))[:200]}"
    except (KeyError, IndexError, TypeError, ValueError) as e:
        return 0, f"no tool call ({type(e).__name__})"


def note(**kw) -> None:
    with store.edited(store.home() / "hosted.json", {}) as s:
        s.update(kw)


def daily() -> None:
    if store.now() - bridge.state().get("read", 0) > 86400 and "look" not in {t.name for t in threading.enumerate()} and bridge.upstream_key(route.load()["tt"]):
        note(read=store.now())
        threading.Thread(target=look, name="look", daemon=True).start()


def look() -> None:
    cfg, was, todo = route.load(gone=False), bridge.state(), []
    code, d = (0, {}) if route.path().exists() and store.read_json(route.path()) is None else bridge.call_upstream(None, tt := cfg["tt"], 20, "/models")
    if not (listed := {m["id"] for m in d.get("data") or []} if code == 200 and isinstance(d, dict) else set()):
        return note(read=store.now() - 82800)        # no list, or a slip in a hand edit of models.json: nothing is known now, again in an hour
    rows = {r["model"] for v in cfg["bench"].values() for r in v if r["engine"] == "tt"}       # measured: all 12 cases, or as far as it got
    sizes, windows, tests, failed = (was.get(k) or {} for k in ("sizes", "windows", "tests", "failed"))
    owner = next((n for n in store.local() if store.project(n).get("self")), None)
    tell = lambda text: owner and store.event(owner, "models", text)  # noqa: E731
    gone = sorted({tt["default"], *tt["models"], *rows, *windows} - listed)
    for m in sorted({*gone} - {*was.get("gone", [])}):
        tell(f"{m} is no longer on TT Cloud's list: nothing uses it any more.")
    for m in sorted(listed - {*sizes, *(tt.get("sizes") or {}), *route.reserved(cfg)}):
        if (n := size(m)) is not None:
            sizes[m] = n
            if not n:
                tell(f"How big is {m}? It is new on TT Cloud, and neither its name nor a public model card says. It gets no test and no work until its billions "
                     f"of parameters are in models.json under tt.sizes, as {{\"{m}\": 235}}. This is asked once.")
    note(gone=gone, sizes=sizes)
    known = {*sizes, *(tt.get("sizes") or {})} - {*route.reserved(cfg)}
    for m in sorted(listed & known - rows - {*failed}) if owner and tt.get("bench") else ():
        why, tests[m] = "", sorted({*tests.get(m, []), int(store.now() // 86400)})
        if len(tests[m]) > DAYS:
            why = f"no result on {DAYS} days, TT Cloud refused or broke off"
        elif m not in windows:
            n, why = smoke(m, tt)
            if why.startswith(("401", "403", "404", "429", "5")):         # no way in, full or down now: not its fault
                continue
            if n:
                windows[m] = n
                tell(f"{m} is new on TT Cloud and can call tools, sessions of up to {n} tokens; its benchmark runs by itself, in steps.")
        if why:
            failed[m] = why
            tell(f"{m} is out for good: {why}.")
        else:
            todo.append(m)
    note(windows=windows, tests=tests, failed=failed)
    if todo:                              # the command keeps what is done and ends at once when it runs already
        subprocess.run([str(store.lib() / "bin" / "ttp2"), "keep", f"{tt['bench']} {shlex.join(todo)}", "--log", str(store.home() / "bench-hosted.log")],
                       env={**os.environ, "TTP2_PROJECT": owner}, capture_output=True, timeout=60)
