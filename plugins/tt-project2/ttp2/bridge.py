# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A small local bridge so Claude Code can drive a Tenstorrent-hosted model.

Claude Code speaks the Anthropic Messages API; TT Cloud speaks OpenAI chat completions. This
translates one into the other on 127.0.0.1. The upstream key stays in this process: an agent only
gets a local token. The model's reasoning is passed back on later turns, because GLM and Kimi get
worse when their earlier thinking is dropped.

The upstream call is not streamed. While it runs, the client gets keep-alive pings; then the whole
answer is sent as one burst of stream events. Simple, and a turn's tokens are counted exactly.
"""
from __future__ import annotations

import contextlib, http.server, json, os, secrets, threading, time, urllib.error, urllib.request, uuid
from pathlib import Path

from . import route, store

_slots: dict = {}
limited: dict = {}      # model -> end of the hour in which TT Cloud answered 429 TRIES times: no calls, no new turns till then
TRIES, WAIT = 3, 20     # one 429 is often a busy moment, not a full model (12-21: DeepSeek refused 3 of 8 calls, each time answering 12 s later)


def held_until(model: str | None) -> float:
    return limited.get(model or route.load()["tt"]["default"], 0)


def upstream_key(tt: dict) -> str:
    node = (store.read_json(Path(tt["key_file"]).expanduser(), {}) if tt.get("key_file") else {}) or {}
    for k in tt.get("key_path", []):
        node = node.get(k, {}) if isinstance(node, dict) else {}
    return (os.environ.get("TTP2_TT_KEY") or (store.read_json(store.home() / "secrets.json", {}) or {}).get(tt.get("secret") or "")
            or (node if isinstance(node, str) else ""))


def _text(content) -> str:
    return content if isinstance(content, str) else "\n".join(b.get("text", "") if b["type"] == "text" else
        "[image left out: this model reads text only]" for b in content or [] if b.get("type") in ("text", "image"))


def to_openai(req: dict, tt: dict) -> dict:
    model = req.get("model") or ""
    if aux := "/" not in model:         # Claude Code's own small-model calls (titles, summaries)
        model = tt["default"]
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
    tools = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                               "parameters": t.get("input_schema") or {"type": "object"}}}
             for t in req.get("tools", []) if "input_schema" in t]
    if tools:
        body["tools"] = tools
        choice = (req.get("tool_choice") or {}).get("type")
        if choice == "any":
            body["tool_choice"] = "required"
        elif choice == "tool":
            body["tool_choice"] = {"type": "function", "function": {"name": req["tool_choice"]["name"]}}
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
        try:
            args = json.loads(fn.get("arguments") or "{}")
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            args = {"_unparsed_arguments": fn.get("arguments")}
        content.append({"type": "tool_use", "id": c.get("id") or f"toolu_{uuid.uuid4().hex[:20]}", "name": fn.get("name", ""), "input": args})
    content = content or [{"type": "text", "text": ""}]
    u = resp.get("usage") or {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else \
        {"tool_calls": "tool_use", "length": "max_tokens"}.get(choice.get("finish_reason"), "end_turn")
    return {"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "role": "assistant", "model": model,
            "content": content, "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": max(0, (u.get("prompt_tokens") or 0) - cached),
                      "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0, "output_tokens": u.get("completion_tokens") or 0}}


def sse_events(message: dict):
    """The finished message as the event sequence a streaming client expects."""
    start = {**message, "content": [], "stop_reason": None, "usage": {**message["usage"], "output_tokens": 0}}
    yield "message_start", {"type": "message_start", "message": start}
    for i, b in enumerate(message["content"]):
        if b["type"] == "thinking":
            first, deltas = {**b, "thinking": "", "signature": ""}, [{"type": "thinking_delta", "thinking": b["thinking"]},
                                                                      {"type": "signature_delta", "signature": b["signature"]}]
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


def room(model: str) -> bool:
    """Can TT Cloud take a call for this model now? No once TRIES one-word calls, WAIT s apart, were all answered 429, or one 404 (the model
    is no longer served; 12-22 Kimi-K3.1-Pro), kept 10 minutes, or once the bridge saw either on a turn's call. Other failures: the turn finds out."""
    if store.now() < limited.get(model, 0):
        return False
    p = store.home() / "room.json"
    seen = (store.read_json(p, {}) or {}).get(model) or {}
    n = seen.get("refused", 0 if seen.get("ok", True) else TRIES)
    if store.now() - seen.get("ts", 0) > (WAIT if 0 < n < TRIES else 600):
        ask = {"model": model, "messages": [{"role": "user", "content": "Answer with one word: ok"}], "max_tokens": 16}
        n = TRIES if (code := call_upstream(ask, route.load()["tt"], 10)[0]) == 404 else min(n + 1, TRIES) if code == 429 else 0
        seen = {"ts": store.now(), "ok": n < TRIES, "refused": n}
        with store.locked(p):
            store.write_json(p, {**(store.read_json(p, {}) or {}), model: seen})
    return seen["ok"]


def call_upstream(body: dict, tt: dict, timeout: float = 1800) -> tuple[int, dict]:
    req = urllib.request.Request(tt["base_url"].rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "authorization": f"Bearer {upstream_key(tt)}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode(errors="replace")[:800]}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return 599, {"error": f"{type(e).__name__}: {e}"}


class Handler(http.server.BaseHTTPRequestHandler):
    token = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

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
        got = self.headers.get("x-api-key") or (self.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        if not secrets.compare_digest(got, self.token):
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
        body = to_openai(req, tt)
        if store.now() < limited.get(body["model"], 0):     # not retryable: the turn ends and waits for the hour
            return self._error(400, "invalid_request_error", f"{body['model']} is full or not served on TT Cloud; no calls until "
                               f"{store.clock(limited[body['model']])}; ttp2 starts the turn again then")
        slot = _slots.setdefault(body["model"], threading.BoundedSemaphore(int(tt.get("max_inflight", 7))))
        box: dict = {}

        def work():
            with slot:
                for n in range(1, TRIES + 1):          # a refusal is tried again before the model counts as full
                    box["status"], box["resp"] = call_upstream(body, tt)
                    if box["status"] != 429 or n == TRIES:
                        break
                    time.sleep(WAIT * n)
        (t := threading.Thread(target=work, daemon=True)).start()
        if stream := bool(req.get("stream")):
            self.send_response(200)
            for k, v in {"content-type": "text/event-stream", "cache-control": "no-cache", "connection": "close"}.items():
                self.send_header(k, v)
            self.end_headers()
        try:
            while t.is_alive():
                t.join(10)
                if stream and t.is_alive():
                    self._send("ping", {"type": "ping"})
            status, resp = box.get("status", 599), box.get("resp", {"error": "no answer"})
            if status in (404, 429):           # full for the hour, or not served: streams move on to the next model
                limited[body["model"]] = (store.now() // 3600 + 1) * 3600
            if status != 200:
                kind = "rate_limit_error" if status == 429 else "overloaded_error" if status >= 500 else "api_error"
                text = f"TT Cloud answered {status}: {resp.get('error')}"
                if stream:
                    self._send("error", {"type": "error", "error": {"type": kind, "message": text}})
                else:
                    self._error(429 if status == 429 else 529 if status >= 500 else status, kind, text, {"retry-after": "30"})
                return
            message = to_anthropic(resp, body["model"])
            if stream:
                for name, data in sse_events(message):
                    self._send(name, data)
            else:
                self._json(200, message)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True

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
