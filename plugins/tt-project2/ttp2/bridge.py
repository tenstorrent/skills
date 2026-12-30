# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A small local bridge so Claude Code (Anthropic Messages API) can drive a model on TT Cloud (OpenAI chat completions), on 127.0.0.1. The
upstream key stays in this process: an agent only gets a local token. The model's reasoning is passed back on later turns: GLM and Kimi get
worse without it. The upstream call is not streamed: the client gets keep-alive pings, then the whole answer as one burst of stream events,
so a turn's tokens are counted exactly."""
from __future__ import annotations

import collections, contextlib, http.client, http.server, itertools, json, os, random, secrets, threading, time, urllib.error, urllib.request, uuid
from pathlib import Path

from . import route, store

WAITS, PATIENCE, LONGEST = [1, 2, 3, 4, 5, 5], 300, 600     # a 429 says "the server is full now", for seconds: 12-28, one call every 1.5 s: 30 of 50 refused, never longer than 12 s
_full: dict = {}       # model -> until when a call asks it once only: one has just waited for it in vain
_slots, _busy, _last, _lock = {}, {}, {}, threading.Lock()       # per model: its slots (tests have 2 of their own), calls in flight, and which of its last 10 calls failed; `turns`: hosted turns at once since tune()
_recent: collections.deque = collections.deque(maxlen=5000)       # (time, status, seconds lost before the answering call began, who) of the agents' calls, for tune()


def state() -> dict:
    """What we know of TT Cloud: `out` (model -> until when it gets no calls, and why), `turns` (how many hosted turns may run at
    once) and what discover.py found (`gone`, `sizes`, `windows`, ...)."""
    return store.read_json(store.home() / "hosted.json", {}) or {}


def event(ev: str, model: str = "", **more) -> None:
    """One row of hosted.jsonl: call, failover, out, back, paid, turns. The daily numbers are counted from it."""
    store.append(store.home() / "hosted.jsonl", {"ts": round(store.now(), 1), "ev": ev, "model": model, **more})


def take_out(model: str, why: str, until: float) -> None:
    with store.edited(store.home() / "hosted.json", {}) as s:
        s.setdefault("out", {})[model] = {"until": until, "why": why}
        if why.startswith("404") and store.now() - s.setdefault("lost", {}).get(model, 0) > 86400:
            s["lost"][model], s["read"] = store.now(), 0       # is it gone? One extra read of TT Cloud's list (discover.daily)
    event("out", model, why=why, until=until)


def usable(model: str) -> bool:
    """May this model take a call now? One that was taken out is asked one word when its time is over: an answer brings it back."""
    if model in (s := state()).get("gone", []):
        return False
    if not (out := s.get("out", {}).get(model)):
        return True
    with store.edited(store.home() / "hosted.json", {}) as s:
        if store.now() < s["out"].get(model, out)["until"]:
            return False
        s["out"][model] = out | {"until": store.now() + 600}       # nobody else asks meanwhile
    ask = {"model": model, "messages": [{"role": "user", "content": "Answer with one word: ok"}], "max_tokens": 16}
    if call_upstream(ask, route.load()["tt"], 10, who="probe")[0] != 200:
        return False
    with store.edited(store.home() / "hosted.json", {}) as s:
        s["out"].pop(model, None)
    event("back", model)
    return True


def line(model: str | None, size: float = float("inf")):
    """The models that may take a call for `model` now, one by one: itself, then the backups (route.backups). A backup whose window is smaller
    than the asked one's must still hold the conversation (size, in tokens)."""
    tt = (cfg := route.load())["tt"]
    window = lambda m: route.hosted(cfg, m).get("context", 128000)  # noqa: E731
    for m in dict.fromkeys([model := model or tt["default"], *route.backups(cfg)]):
        if m not in route.reserved(cfg) and (m == model or window(m) >= min(window(model), size)) and usable(m):
            yield m


def turns_max() -> int:
    return max(state().get("turns") or 0, route.load()["tt"]["turns"])


def tune(running: int) -> None:
    """How many hosted turns at once: every 10 minutes one more while calls are answered, waiting took at most 5% of the turns' time and the turns
    allowed were in use; one less when it took over 25%, never under tt.turns. Refusals alone do not count: they come from everybody's load."""
    now, _ = store.now(), _busy.setdefault("turns", []).append(running)
    if now - state().get("tuned", 0) < 600:
        return
    calls, used = [c for c in list(_recent) if c[0] > now - 600 and not c[3].startswith("bench-")], _busy.pop("turns")
    n, lost, spent, old = sum(c[1] == 200 for c in calls), round(sum(c[2] for c in calls)), 600 * sum(used) / len(used), turns_max()
    new = max(route.load()["tt"]["turns"], old - 1) if lost > max(60, spent / 4) else old + (n >= 20 and lost <= spent / 20 and max(used) >= old)
    with store.edited(store.home() / "hosted.json", {}) as s:
        s.update(tuned=now, turns=new)
    if new != old:
        event("turns", old=old, new=new, calls=n, waited=lost, spent=round(spent))


def upstream_key(tt: dict) -> str:
    node = (store.read_json(Path(tt["key_file"]).expanduser(), {}) if tt.get("key_file") else {}) or {}
    for k in tt.get("key_path", []):
        node = node.get(k, {}) if isinstance(node, dict) else {}
    return (os.environ.get("TTP2_TT_KEY") or (store.read_json(store.home() / "secrets.json", {}) or {}).get(tt.get("secret") or "") or (node if isinstance(node, str) else ""))


def _text(content) -> str:
    return content if isinstance(content, str) else "\n".join(b.get("text", "") if b["type"] == "text" else
        "[image left out: this model reads text only]" for b in content or [] if b.get("type") in ("text", "image"))


def to_openai(req: dict, tt: dict, model: str = "") -> dict:
    aux = "/" not in (req.get("model") or "")     # Claude Code's own small-model calls (titles)
    model = model or (tt["default"] if aux else req["model"])
    msgs = [{"role": "system", "content": _text(req["system"])}] if req.get("system") else []
    for m in req.get("messages", []):
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        if m["role"] == "assistant":
            msg = {"role": "assistant", "content": _text([b for b in blocks if b.get("type") == "text"]) or None}
            if think := "\n".join(b.get("thinking", "") for b in blocks if b.get("type") == "thinking"):
                msg["reasoning_content"] = think      # this field only: TT Cloud answers 400 to `reasoning` beside it
            if calls := [{"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
                         for b in blocks if b.get("type") == "tool_use"]:
                msg["tool_calls"] = calls
            msgs.append(msg)
        else:
            for b in blocks:
                if b.get("type") == "tool_result":
                    body = _text(b.get("content")) or ("(error)" if b.get("is_error") else "(no output)")
                    msgs.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": body})
            if rest := _text([b for b in blocks if b.get("type") in ("text", "image")]):
                msgs.append({"role": "user", "content": rest})
    body = {"model": model, "messages": msgs, "max_tokens": req.get("max_tokens", 8192), "stream": False}
    tools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t["input_schema"] or {"type": "object"}}}
             for t in req.get("tools", []) if "input_schema" in t]
    if tools:
        body["tools"] = tools
        choice = req.get("tool_choice") or {}
        if want := {"any": "required", "tool": {"type": "function", "function": {"name": choice.get("name")}}}.get(choice.get("type")):
            body["tool_choice"] = want
    body.update(tt["models"].get(model, {}).get("extra", {}))
    if aux and "reasoning_effort" in body:
        body["reasoning_effort"] = "low"        # a side call must not think for a minute
    return body


def to_anthropic(resp: dict, model: str) -> dict:
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = []
    if think := msg.get("reasoning_content") or msg.get("reasoning"):
        content.append({"type": "thinking", "thinking": think, "signature": "ttp2"})
    if msg.get("content"):
        content.append({"type": "text", "text": msg["content"]})
    for c in msg.get("tool_calls") or []:
        fn = c.get("function") or {}
        args = {"_unparsed_arguments": fn.get("arguments")}
        with contextlib.suppress(ValueError):
            if isinstance(got := json.loads(fn.get("arguments") or "{}"), dict):
                args = got
        content.append({"type": "tool_use", "id": c.get("id") or f"toolu_{uuid.uuid4().hex[:20]}", "name": fn.get("name", ""), "input": args})
    content = content or [{"type": "text", "text": ""}]
    u = resp.get("usage") or {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else {"tool_calls": "tool_use", "length": "max_tokens"}.get(choice.get("finish_reason"), "end_turn")
    return {"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": "assistant", "model": model,
            "content": content, "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": max(0, (u.get("prompt_tokens") or 0) - cached),
                      "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0, "output_tokens": u.get("completion_tokens") or 0}}


def sse_events(message: dict):
    """The finished message as the event sequence a streaming client expects."""
    yield "message_start", {"type": "message_start", "message": {**message, "content": [], "stop_reason": None, "usage": {**message["usage"], "output_tokens": 0}}}
    for i, b in enumerate(message["content"]):
        if b["type"] == "thinking":
            first, deltas = {**b, "thinking": "", "signature": ""}, [{"type": "thinking_delta", "thinking": b["thinking"]}, {"type": "signature_delta", "signature": b["signature"]}]
        elif b["type"] == "text":
            first, deltas = {**b, "text": ""}, [{"type": "text_delta", "text": b["text"]}]
        else:
            first, deltas = {**b, "input": {}}, [{"type": "input_json_delta", "partial_json": json.dumps(b["input"])}]
        yield "content_block_start", {"type": "content_block_start", "index": i, "content_block": first}
        for delta in deltas:
            yield "content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta}
        yield "content_block_stop", {"type": "content_block_stop", "index": i}
    yield "message_delta", {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                            "usage": {"output_tokens": message["usage"]["output_tokens"]}}
    yield "message_stop", {"type": "message_stop"}


def broken(resp) -> str:
    """Why a 200 is no answer: empty, or a tool call that is not JSON ('' if it is one, or was cut at max_tokens)."""
    try:
        if (choice := resp["choices"][0]).get("finish_reason") == "length":
            return ""
        calls = [json.loads(c["function"].get("arguments") or "{}") for c in choice["message"].get("tool_calls") or []]
        return "" if calls or (choice["message"].get("content") or "").strip() else "empty answer"
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as e:
        return f"broken answer ({type(e).__name__})"


def call_upstream(body: dict | None, tt: dict, timeout: float = LONGEST, path: str = "/chat/completions", who: str = "", **note) -> tuple[int, dict]:
    """(status, answer) of one call. 599: no connection or too slow; 0: a 200 with an empty or broken answer."""
    t0, model = time.time(), (body or {}).get("model", "")
    req = urllib.request.Request(tt["base_url"].rstrip("/") + path, data=json.dumps(body).encode() if body else None,
                                 headers={"content-type": "application/json", "authorization": f"Bearer {upstream_key(tt)}"})
    with _lock:
        _busy[model] = busy = _busy.get(model, 0) + 1
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, resp = r.status, json.loads(r.read())
        if body and (bad := broken(resp)):
            status, resp = 0, {"error": bad}
    except urllib.error.HTTPError as e:
        status, resp = e.code, {"error": e.reason}
        with contextlib.suppress(OSError, http.client.HTTPException):        # its text can be cut off
            resp = {"error": e.read().decode(errors="replace")[:800]}
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as e:
        status, resp = 599, {"error": f"{type(e).__name__}: {e}"}
    with _lock:
        _busy[model] -= 1
    if body:
        u = (resp.get("usage") if status == 200 else None) or {}
        event("call", model, who=who, status=status, secs=round(time.time() - t0, 1), busy=busy, **{"in": u.get("prompt_tokens") or 0, "out": u.get("completion_tokens") or 0}, **note)
    return status, resp


def score(model: str, bad: bool, why: str = "") -> None:
    with _lock:
        (last := _last.setdefault(model, collections.deque(maxlen=10))).append(bad)
        if out := sum(last) >= 3:
            last.clear()
    if out:
        take_out(model, f"3 of its last 10 calls failed, last {why}", store.now() + 600)


def answer(req: dict, tt: dict, who: str, models) -> tuple[int, dict, str]:
    """One call of an agent: (status, answer, the model that gave it). A model that fails is followed at once by the next one of `models`. A full
    one (429) is asked again for about 20 s first, or only once while another call has just found it full; when all are full, the round starts
    again, for 5 minutes. A failure counts against a model only when another one answered the same call: else TT Cloud itself is in trouble, or
    the call is, and Claude Code tries again."""
    was, why, failed, first, t0, models, bench = "", "", {}, None, time.time(), iter(models), who.startswith("bench-")
    while True:
        full = []
        for model in models:
            body, got = to_openai(req, tt, model), None
            with _slots.setdefault((model, bench), threading.BoundedSemaphore(2 if bench else int(tt.get("max_inflight", 7)))):     # 12-29: a test with 7 calls at once was refused 2,418 of 3,756 times
                for wait in ([] if _full.get(model, 0) > time.time() else WAITS) + [None]:
                    if state().get("out", {}).get(model, {}).get("until", 0) > store.now():      # another call took it out while this one waited
                        break
                    if was not in ("", model):
                        event("failover", was, to=model, who=who, why=why)
                    was = ""
                    lost = round(time.time() - t0, 1)
                    got, resp = call_upstream(body, tt, who=who, backup=model != req["model"], waited=lost)
                    if got != 429 or wait is None:
                        break
                    time.sleep(wait * random.uniform(0.8, 1.2))          # not all calls at the same moment
            if got == 200:
                _full.pop(model, None)
                _recent.append((store.now(), got, lost, who))
                score(model, False)
                for m, w in failed.items():
                    score(m, True, w)
                return got, resp, model
            if got is None:
                continue
            was, why, first = model, f"{got}: {str(resp.get('error'))[:200]}", first or (got, resp, model)
            if got == 429 and "quota" not in why:
                _full[model] = time.time() + 30
                full.append(model)
            elif got in (404, 429):         # a used-up quota comes back with the hour
                take_out(model, why, (store.now() // 3600 + 1) * 3600 if got == 429 else store.now() + 600)
            elif got >= 500 or not got:
                failed[model] = why
        if not full or time.time() - t0 > PATIENCE:
            _recent.append((store.now(), 0, time.time() - t0, who))
            return first or (599, {"error": "no answer"}, "")
        time.sleep(WAITS[-1])
        models = iter(full)


class Handler(http.server.BaseHTTPRequestHandler):
    token = ""
    protocol_version = "HTTP/1.1"

    log_message = lambda *a: None  # noqa: E731

    def _json(self, code: int, obj: dict, extra: dict | None = None):
        data = json.dumps(obj).encode()
        self.send_response(code)
        for k, v in {"content-type": "application/json", "content-length": str(len(data)), **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code: int, kind: str, message: str, extra: dict | None = None):
        self._json(code, {"type": "error", "error": {"type": kind, "message": message}}, extra)

    def do_POST(self):
        if not secrets.compare_digest(self.headers.get("x-api-key") or (self.headers.get("authorization") or "").removeprefix("Bearer ").strip(), self.token):
            return self._error(401, "authentication_error", "wrong token for the ttp2 bridge")
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
        except ValueError:
            return self._error(400, "invalid_request_error", "body is not JSON")
        if self.path.split("?")[0].endswith("/count_tokens"):
            return self._json(200, {"input_tokens": len(json.dumps(req)) // 3})
        if not self.path.split("?")[0].endswith("/messages"):
            return self._error(404, "not_found_error", self.path)
        tt = route.load()["tt"]
        who, box, req["model"] = self.headers.get("x-ttp2-who") or "", {}, m if "/" in (m := req.get("model") or "") else tt["default"]
        models = filter(usable, [req["model"]]) if who.startswith("bench-sandbox/") else line(req["model"], len(json.dumps(req)) / 3 + (req.get("max_tokens") or 0))      # a benchmark measures one model
        if not (first := next(models, None)):           # not retryable: the turn ends, and the daemon finds it another model
            return self._error(400, "invalid_request_error", f"{req['model']} is full or not served on TT Cloud now, and no other hosted model can take this call")

        def work():
            box["got"] = answer(req, tt, who, itertools.chain([first], models))
        (t := threading.Thread(target=work, daemon=True)).start()
        if stream := bool(req.get("stream")):
            self.send_response(200)
            for k, v in {"content-type": "text/event-stream", "cache-control": "no-cache", "connection": "close"}.items():
                self.send_header(k, v)
            self.end_headers()
        self.close_connection = True
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            while t.is_alive():
                t.join(10)
                if stream and t.is_alive():
                    self._send("ping", {"type": "ping"})
            status, resp, model = box.get("got") or (599, {"error": "no answer"}, "")
            if status != 200:
                kind = "rate_limit_error" if status == 429 else "overloaded_error" if status >= 500 or not status else "api_error"
                text = f"TT Cloud answered {status}: {resp.get('error')}"
                if stream:
                    self._send("error", {"type": "error", "error": {"type": kind, "message": text}})
                else:
                    self._error(529 if status >= 500 or not status else status, kind, text, {"retry-after": "30"})
                return
            message = to_anthropic(resp, model)
            if stream:
                for name, data in sse_events(message):
                    self._send(name, data)
            else:
                self._json(200, message)

    def _send(self, event: str, data: dict):
        self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()


def start(saved: dict) -> dict:
    """Start the bridge in this process. The same port and token come back after a restart, so a running turn finds the new daemon."""
    Handler.token = saved.get("bridge_token") or secrets.token_urlsafe(24)
    for port in (saved.get("bridge_port") or 0, 0):
        with contextlib.suppress(OSError):
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", int(port)), Handler)
            break
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return {"bridge_port": srv.server_address[1], "bridge_token": Handler.token}
