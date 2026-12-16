# The chat provider's loopback bridge (chatbridge.py): Claude Code's Messages API to an upstream
# Chat Completions endpoint. A mock endpoint on 127.0.0.1 stands in for it; no test reaches the network.
# Run from tests/test_tt_project_runtime.py (see _include_cases there): helpers, fixtures and imports
# come from that file.
from __future__ import annotations

import http.server

_CB_KEY = "sk-upstream-placeholder-9f8e7d6c5b4a"


class _MockChat:
    """A Chat Completions endpoint on loopback: records each request, answers from `replies`
    (status, JSON body[, headers]) or `(200, [chunks])` for a stream."""

    def __init__(self, replies):
        self.replies, self.seen = list(replies), []
        self.delay, self.active, self.peak = 0.0, 0, 0   # answer delay; calls in progress now and at most
        self.models = None   # the ids GET /models lists; None: it answers 404
        self.get_headers = {}   # extra response headers on GET /models
        mock = self
        self.lock = threading.Lock()

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                mock.seen.append({"path": self.path, "auth": self.headers.get("Authorization")})
                data = json.dumps({"data": [{"id": i} for i in mock.models or []]}).encode()
                self.send_response(404 if mock.models is None else 200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in mock.get_headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                mock.seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                with mock.lock:
                    mock.active += 1
                    mock.peak = max(mock.peak, mock.active)
                    status, reply, *hdrs = mock.replies.pop(0) if mock.replies else (200, {"choices": []})
                time.sleep(mock.delay)
                with mock.lock:
                    mock.active -= 1
                if isinstance(reply, list):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for c in reply:
                        self.wfile.write(b"data: " + (c if isinstance(c, bytes) else json.dumps(c).encode()) + b"\n\n")
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (hdrs[0] if hdrs else {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def mock_chat():
    made = []

    def make(*replies):
        made.append(_MockChat(replies))
        return made[-1]
    yield make
    for m in made:
        m.close()


def _post(bridge, body, token=None, path="/v1/messages"):
    req = urllib.request.Request(bridge.url + path, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "x-api-key": bridge.token if token is None else token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _cb_events(sse: str) -> list[dict]:
    return [json.loads(line[6:]) for line in sse.splitlines() if line.startswith("data: ")]


def test_chatbridge_maps_a_messages_request_to_chat_completions():
    from ttp import chatbridge
    body = {"model": "claude-x", "max_tokens": 32000, "stream": True, "temperature": 0.2,
            "thinking": {"type": "enabled", "budget_tokens": 1000}, "metadata": {"user_id": "u"},
            "system": [{"type": "text", "text": "You are a worker.", "cache_control": {"type": "ephemeral"}},
                       {"type": "text", "text": "Follow the charter."}],
            "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}},
                      {"type": "web_search_20250305", "name": "web_search"}],
            "tool_choice": {"type": "any"},
            "messages": [
                {"role": "user", "content": "list files"},
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "secret plan", "signature": "s"},
                    {"type": "text", "text": "Running two."},
                    {"type": "tool_use", "id": "call_a", "name": "Bash", "input": {"command": "ls"}},
                    {"type": "tool_use", "id": "call_b", "name": "Bash", "input": {"command": "pwd"}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "call_a", "content": [{"type": "text", "text": "a.py"}]},
                    {"type": "tool_result", "tool_use_id": "call_b", "content": "boom", "is_error": True},
                    {"type": "text", "text": "go on"}]}]}
    req = chatbridge.to_chat(body, "up-model", cap=4096)
    assert req["model"] == "up-model" and req["max_tokens"] == 4096 and req["temperature"] == 0.2
    assert req["stream"] is True and req["stream_options"] == {"include_usage": True}
    assert "thinking" not in req and "metadata" not in req
    assert req["tool_choice"] == "required"
    assert req["tools"] == [{"type": "function", "function": {"name": "Bash", "description": "run",
                                                              "parameters": {"type": "object"}}}]
    m = req["messages"]
    assert m[0] == {"role": "system", "content": "You are a worker.\nFollow the charter."}
    assert m[1] == {"role": "user", "content": "list files"}
    assert m[2]["role"] == "assistant" and m[2]["content"] == "Running two." and "secret plan" not in json.dumps(m)
    assert [(c["id"], json.loads(c["function"]["arguments"])) for c in m[2]["tool_calls"]] == [
        ("call_a", {"command": "ls"}), ("call_b", {"command": "pwd"})]
    # Tool results answer the calls right after them, by id, before the user's own text.
    assert m[3] == {"role": "tool", "tool_call_id": "call_a", "content": "a.py"}
    assert m[4] == {"role": "tool", "tool_call_id": "call_b", "content": "Error: boom"}
    assert m[5] == {"role": "user", "content": "go on"}
    # Only the user's cap is sent: the client's own max_tokens is dropped, with or without one.
    assert chatbridge.to_chat({"max_tokens": 100, "messages": []}, "m", cap=4096)["max_tokens"] == 4096
    assert "max_tokens" not in chatbridge.to_chat({"max_tokens": 9000, "messages": []}, "m")
    assert chatbridge.to_chat({"tools": body["tools"], "tool_choice": {"type": "tool", "name": "Bash"},
                               "messages": []}, "m")["tool_choice"] == {"type": "function", "function": {"name": "Bash"}}


def test_chatbridge_tool_input_takes_the_first_object_of_concatenated_arguments():
    from ttp.chatbridge import tool_input
    assert tool_input('{"command": "ls"}{"command": "pwd"}') == {"command": "ls"}
    assert tool_input("") == {} and tool_input("not json") == {} and tool_input("[1]") == {}


def test_chatbridge_streams_reasoning_text_and_interleaved_parallel_tool_calls(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat((200, [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "hidden thoughts"}}]},
        {"choices": [{"index": 0, "delta": {"content": "Checking "}}]},
        {"choices": [{"index": 0, "delta": {"content": "both."}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "call_a", "type": "function", "function": {"name": "Bash", "arguments": ""}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 1, "id": "call_b", "type": "function", "function": {"name": "Read", "arguments": '{"file_'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"command": '}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "function": {"arguments": 'path": "a.py"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"ls"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 2, "id": "call_c", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "pwd"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 42,
                                  "prompt_tokens_details": {"cached_tokens": 900}}},
    ]))
    with Bridge(up.url, _CB_KEY, "up-model", max_tokens=2048) as b:
        status, text = _post(b, {"model": "claude-x", "max_tokens": 32000, "stream": True,
                                 "messages": [{"role": "user", "content": "hi"}]})
    assert status == 200
    ev = _cb_events(text)
    assert ev[0]["type"] == "message_start" and ev[-1]["type"] == "message_stop"
    deltas = [e["delta"]["text"] for e in ev if e["type"] == "content_block_delta" and e["delta"]["type"] == "text_delta"]
    assert "".join(deltas) == "Checking both."
    thoughts = [e["delta"]["thinking"] for e in ev
                if e["type"] == "content_block_delta" and e["delta"]["type"] == "thinking_delta"]
    assert "".join(thoughts) == "hidden thoughts"
    tools = [e["content_block"] for e in ev if e["type"] == "content_block_start" and e["content_block"]["type"] == "tool_use"]
    args = [json.loads(e["delta"]["partial_json"]) for e in ev
            if e["type"] == "content_block_delta" and e["delta"]["type"] == "input_json_delta"]
    assert [(t["id"], t["name"]) for t in tools] == [("call_a", "Bash"), ("call_b", "Read"), ("call_c", "Bash")]
    assert args == [{"command": "ls"}, {"file_path": "a.py"}, {"command": "pwd"}]
    starts = [e["index"] for e in ev if e["type"] == "content_block_start"]
    stops = [e["index"] for e in ev if e["type"] == "content_block_stop"]
    assert starts == stops == [0, 1, 2, 3, 4]
    final = next(e for e in ev if e["type"] == "message_delta")
    assert final["delta"]["stop_reason"] == "tool_use"
    assert final["usage"] == {"input_tokens": 100, "output_tokens": 42, "cache_read_input_tokens": 900,
                              "cache_creation_input_tokens": 0}
    sent = up.seen[0]
    assert sent["path"] == "/v1/chat/completions" and sent["auth"] == f"Bearer {_CB_KEY}"
    assert sent["body"]["model"] == "up-model" and sent["body"]["max_tokens"] == 2048


def test_chatbridge_non_streamed_reply_keeps_reasoning_and_maps_stop_and_usage(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat((200, {"choices": [{"message": {"role": "assistant", "content": "done",
                                                   "reasoning_content": "private chain"},
                                       "finish_reason": "length"}],
                          "usage": {"prompt_tokens": 10, "completion_tokens": 5}}),
                   (200, {"choices": [{"message": {"content": None, "tool_calls": [
                       {"id": "call_x", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"ls"}'}},
                       {"id": "call_y", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"id"}'}}]},
                       "finish_reason": "stop"}]}))
    with Bridge(up.url, _CB_KEY, "up-model") as b:
        _, first = _post(b, {"max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]})
        _, second = _post(b, {"max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]})
    first, second = json.loads(first), json.loads(second)
    assert first["content"][0]["type"] == "thinking" and first["content"][0]["thinking"] == "private chain"
    assert first["content"][0]["signature"] and first["content"][1] == {"type": "text", "text": "done"}
    assert first["stop_reason"] == "max_tokens" and first["usage"]["input_tokens"] == 10
    assert first["usage"]["output_tokens"] == 5
    assert second["stop_reason"] == "tool_use"
    assert [(c["id"], c["input"]) for c in second["content"]] == [("call_x", {"command": "ls"}), ("call_y", {"command": "id"})]
    assert up.seen[0]["body"]["stream"] is True   # a whole answer is read as the upstream's stream (Bridge._whole)


@pytest.mark.parametrize("status,code,kind,cls", [
    (401, 401, "authentication_error", "auth"), (403, 401, "authentication_error", "auth"),
    (402, 429, "rate_limit_error", "funds"), (429, 429, "rate_limit_error", "limit"),
    (503, 529, "overloaded_error", "retry"), (529, 529, "overloaded_error", "retry"),
    (500, 500, "api_error", "retry"), (502, 502, "api_error", "retry"),
    (400, 400, "invalid_request_error", "request")])
def test_chatbridge_maps_upstream_errors_to_messages_errors_the_runner_classifies(mock_chat, status, code, kind, cls):
    from ttp.chatbridge import Bridge
    from ttp.providers.base import AUTH_RE, FUNDS_RE, LIMIT_RE, request_rejected
    up = mock_chat((status, {"error": {"message": f"bad things for key {_CB_KEY}"}}))
    with Bridge(up.url, _CB_KEY, "up-model", busy_retries=0) as b:
        got, text = _post(b, {"max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]})
    body = json.loads(text)
    assert got == code and body["type"] == "error" and body["error"]["type"] == kind
    assert _CB_KEY not in text   # an upstream that echoes the key gets it scrubbed
    # What Claude Code prints for it: "API Error: <code> <body>".
    said = f"API Error: {code} {text}"
    assert bool(AUTH_RE.search(said)) == (cls == "auth")
    assert bool(FUNDS_RE.search(said)) == (cls == "funds")
    assert bool(LIMIT_RE.search(said)) == (cls in ("limit", "funds"))
    assert request_rejected(said) == (cls == "request")


def test_chatbridge_unreachable_upstream_and_stream_error_chunk(mock_chat):
    from ttp.chatbridge import Bridge
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{s.getsockname()[1]}/v1"
    with Bridge(dead, _CB_KEY, "m") as b:
        code, text = _post(b, {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
    assert code == 500 and json.loads(text)["error"]["type"] == "api_error"
    up = mock_chat((200, [{"choices": [{"delta": {"content": "par"}}]},
                          {"error": {"message": "rate limited", "code": 429}}]))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, text = _post(b, {"max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    ev = _cb_events(text)
    assert ev[-1]["type"] == "error" and ev[-1]["error"]["type"] == "rate_limit_error"


def test_chatbridge_answers_a_withdrawn_model_itself_after_missing_max_upstream_answers_say_so(mock_chat):
    from ttp.chatbridge import Bridge
    gone = {"error": {"message": "The model `m` does not exist", "type": "invalid_request_error"}}
    up = mock_chat(*[(404, gone)] * 4)
    with Bridge(up.url, _CB_KEY, "m") as b:
        b.missing_max = 2
        got = [_post(b, {"model": "m", "messages": [{"role": "user", "content": "hi"}]}, path="/v1/chat/completions")
               for _ in range(4)]
        st = b.stats()
    assert [code for code, _ in got] == [404] * 4 and "does not serve m" in got[-1][1]
    assert [x["path"] for x in up.seen if "body" in x] == ["/v1/chat/completions"] * 2, "only 2 calls went upstream"
    assert st["faults"] == {"model_missing": 2} and st["missing_local"] == 2


class _SlowChat:
    """An upstream that answers after `first_s` (default `delay_s`): a 400 error, or SSE chunks spaced `delay_s` apart."""

    def __init__(self, delay_s, chunks=None, first_s=None, hold_s=0):
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(delay_s if first_s is None else first_s)
                if chunks is None:
                    data = json.dumps({"error": {"message": "bad request", "type": "invalid_request_error"}}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for c in chunks:
                        self.wfile.write(b"data: " + json.dumps(c).encode() + b"\n\n")
                        self.wfile.flush()
                        time.sleep(delay_s)
                    if hold_s:   # the stream ends in silence: no [DONE], the socket held open
                        time.sleep(hold_s)
                        return
                    self.wfile.write(b"data: [DONE]\n\n")
                except OSError:
                    pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _hang_up(bridge, path, body, after=b""):
    """POST `body`, read until `after` arrives (nothing: read nothing), then close with a reset (SO_LINGER 0)."""
    import struct
    data = json.dumps(body).encode()
    c = socket.create_connection(bridge.server.server_address, timeout=10)
    c.sendall(b"POST %s HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nx-api-key: %s\r\n"
              b"Content-Length: %d\r\n\r\n%s" % (path.encode(), bridge.token.encode(), len(data), data))
    got = b""
    while after and after not in got:
        got += c.recv(4096)
    c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    c.close()


@pytest.mark.parametrize("path, stream", [("/v1/chat/completions", False), ("/v1/messages", False),
                                          ("/v1/chat/completions", True), ("/v1/messages", True)])
def test_chatbridge_logs_one_line_without_a_traceback_when_the_client_hangs_up_mid_answer(path, stream, capfd):
    from ttp.chatbridge import Bridge
    chunk = {"choices": [{"delta": {"content": "part"}}]}
    up = _SlowChat(0.3, [chunk] * 5 if stream else None)
    try:
        with Bridge(up.url, _CB_KEY, "m") as b:
            body = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}],
                    **({"stream": True} if stream else {})}
            _hang_up(b, path, body, after=b"part" if stream else b"")
            time.sleep(1.5 if stream else 0.8)   # the bridge writes to the reset socket once upstream answers
            st = b.stats()
            code, _ = _post(b, {"messages": []}, path="/v1/messages/count_tokens")
        err = capfd.readouterr().err
    finally:
        up.close()
    assert err.count("the client hung up before its answer was written") == 1, err
    assert "Traceback" not in err and "Exception occurred" not in err, err
    assert code == 200, "the bridge still answers the next client"
    if stream:
        assert st["faults"] == {}, "the client leaving mid-stream is no upstream fault"


def test_chatbridge_serves_only_the_run_token_on_loopback(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat()
    with Bridge(up.url, _CB_KEY, "m") as b:
        assert b.server.server_address[0] == "127.0.0.1" and b.server.server_address[1] > 0
        for token in ("", "wrong", _CB_KEY):
            code, text = _post(b, {"max_tokens": 5, "messages": []}, token=token)
            assert code == 401 and json.loads(text)["error"]["type"] == "authentication_error"
        code, text = _post(b, {"messages": [{"role": "user", "content": "x" * 400}]}, path="/v1/messages/count_tokens")
        assert code == 200 and json.loads(text)["input_tokens"] > 50
        env = b.env()
        assert env["ANTHROPIC_BASE_URL"] == b.url and env["ANTHROPIC_AUTH_TOKEN"] == b.token
        assert _CB_KEY not in json.dumps(env)
    assert up.seen == []   # nothing unauthorized reached the upstream
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", int(b.url.rsplit(":", 1)[1])), timeout=2).close()


def test_chatbridge_settings_and_config(env, monkeypatch):
    from ttp import chatbridge, project
    cfg = {"providers": {"chat": {"endpoint": "cloud", "base_url": "https://api.example.com/v1", "max_tokens": 8192,
                                  "tiers": {"light": {"model": "small-model", "max_tokens": 4096}}}}}
    assert chatbridge.settings(cfg, "light", "small-model") == {
        "endpoint": "cloud", "base_url": "https://api.example.com/v1", "model": "small-model", "max_tokens": 4096,
        "quota": {"key": "cloud", "window_s": 3600, "count_cached": True,
                  "pace_per_minute": 23, "pace_adaptive": True}}   # the endpoint's shared count (glmquota.py)
    assert chatbridge.settings(cfg, "standard", "m")["max_tokens"] == 8192
    assert chatbridge.config_problems(cfg) == [] and chatbridge.config_problems({}) == []
    bad = chatbridge.config_problems({"providers": {"chat": {"endpoint": "a b", "base_url": "ftp://x",
                                                             "max_tokens": "lots"}}})
    assert len(bad) == 3 and any("providers.chat.endpoint" in b for b in bad)
    for key in ("providers.chat.endpoint", "providers.chat.base_url", "providers.chat.tiers.light.max_tokens"):
        assert project.unknown_key_hint(key) is None
    # Off by default: no chat entry in the defaults.
    assert "chat" not in project.DEFAULT_CONFIG["providers"]
    from ttp.providers import get_provider
    prov = get_provider("chat")
    assert prov.reach_host({}) == "" and prov.login_check() is None and prov.account() == ""


def test_chatbridge_key_is_bound_to_its_saved_url(env, monkeypatch):
    from ttp import chatbridge, endpoint, project
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "secrets-home")
    s = {"endpoint": "cloud", "base_url": "https://api.example.com/v1", "model": "m", "max_tokens": 0}
    with pytest.raises(chatbridge.BridgeError, match="no key saved"):
        chatbridge.Bridge.from_settings(s)
    endpoint.save("cloud", "https://api.example.com/v1", _CB_KEY, True, "HTTP 200")
    assert chatbridge.Bridge.from_settings(s).base_url == "https://api.example.com/v1"
    with pytest.raises(chatbridge.BridgeError, match="only to the URL"):
        chatbridge.Bridge.from_settings({**s, "base_url": "https://other.example.com/v1"})
    with pytest.raises(chatbridge.BridgeError, match="no model"):
        chatbridge.Bridge.from_settings({**s, "model": ""})


_CB_AGENT = r'''
import json, os, sys, time, urllib.request
out = sys.argv[1]
time.sleep(float(os.environ.get("CB_AGENT_SLOW") or 0))   # a loaded host: a slow start-up
url, token = os.environ["ANTHROPIC_BASE_URL"], os.environ["ANTHROPIC_AUTH_TOKEN"]
req = urllib.request.Request(url + "/v1/messages?beta=true", data=json.dumps({
    "model": "claude-x", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}).encode(),
    headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
reply = json.loads(urllib.request.urlopen(req, timeout=30).read())
with open(out + ".tmp", "w") as f:
    json.dump({"url": url, "reply": reply, "env": dict(os.environ), "argv": sys.argv}, f)
os.rename(out + ".tmp", out)
print(json.dumps({"type": "result", "result": next(b["text"] for b in reply["content"] if b["type"] == "text")}), flush=True)
if len(sys.argv) > 2:
    clock = os.environ.get("TTP_TEST_AWAKE_FILE")
    if clock:   # the runner's test clock: its limit counts this work, not start-up delays
        with open(clock + ".tmp", "w") as f:
            f.write(sys.argv[2])
        os.replace(clock + ".tmp", clock)
    time.sleep(float(sys.argv[2]))
'''


def _chat_run(tmp_path, mock, extra=(), timeout_s=60, alias="cloud", bridge=None):
    home = tmp_path / "ttp-home"
    home.mkdir(mode=0o700, exist_ok=True)
    (home / "secrets.json").write_text(json.dumps({f"endpoint/{alias}": {"url": mock.url, "key": _CB_KEY}}))
    agent = tmp_path / "agent.py"
    agent.write_text(_CB_AGENT)
    seen = tmp_path / "agent.json"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "prompt.md").write_text("x")
    (run_dir / "run.json").write_text(json.dumps({
        "argv": [sys.executable, str(agent), str(seen), *extra], "env": {}, "cwd": str(tmp_path),
        "timeout_s": timeout_s, "provider": "chat",
        "bridge": {"endpoint": "cloud", "base_url": mock.url, "model": "up-model", "max_tokens": 64, **(bridge or {})}}))
    env = {**os.environ, "PYTHONPATH": str(RUNTIME), "TTP_HOME": str(home)}
    env.pop("ANTHROPIC_BASE_URL", None)
    env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
    return run_dir, seen, env


def _port_closed(url: str) -> bool:
    try:
        socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=2).close()
    except OSError:
        return True
    return False


def test_runner_runs_a_chat_agent_through_its_bridge_and_stops_it_at_the_end(env, tmp_path, mock_chat):
    up = mock_chat((200, {"choices": [{"message": {"content": "pong", "reasoning_content": "job thought"},
                                       "finish_reason": "stop"}]}))
    run_dir, seen, run_env = _chat_run(tmp_path, up)
    subprocess.run([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env,
                   timeout=_load_scaled(120))
    info = json.loads((run_dir / "exit.json").read_text())
    assert info["rc"] == 0, (run_dir / "runner.log").read_text() if (run_dir / "runner.log").exists() else info
    assert info["bridge"]["spill"]["arm"] in ("spill", "control")   # the runner turns the spill on for a chat-bridge run
    got = json.loads(seen.read_text())
    blocks = got["reply"]["content"]
    assert blocks[0]["type"] == "thinking" and blocks[0]["thinking"] == "job thought"
    assert blocks[1] == {"type": "text", "text": "pong"}
    assert got["url"].startswith("http://127.0.0.1:") and _port_closed(got["url"])
    assert up.seen[0]["auth"] == f"Bearer {_CB_KEY}" and up.seen[0]["body"]["max_tokens"] == 64   # the user's cap, not the client's 10
    # The key is in no run file, not in the agent's environment or argv, not in run.json.
    assert _CB_KEY not in json.dumps(got["env"]) and _CB_KEY not in json.dumps(got["argv"])
    for f in run_dir.rglob("*"):
        if f.is_file():
            assert _CB_KEY.encode() not in f.read_bytes(), f


def test_runner_stops_the_chat_bridge_on_timeout_and_when_killed(env, tmp_path, mock_chat):
    up = mock_chat(*[(200, {"choices": [{"message": {"content": "pong"}}]})] * 2)
    run_dir, seen, run_env = _chat_run(tmp_path / "t", up, extra=("120",), timeout_s=1) if (tmp_path / "t").mkdir() is None else None
    # The 1 s limit runs on the runner's test clock, which only the agent's own work advances: a start-up
    # slower than the limit (a loaded host, here 1.5 s) never times the agent out before it has the bridge.
    run_env.update(TTP_TEST_AWAKE_FILE=str(tmp_path / "t" / "awake-clock"), CB_AGENT_SLOW="1.5")
    subprocess.run([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env,
                   timeout=_load_scaled(120))
    assert json.loads((run_dir / "exit.json").read_text())["stopped"] == "timeout"
    assert _port_closed(json.loads(seen.read_text())["url"])
    # A runner killed outright takes its bridge thread with it, and the watchdog ends the agent.
    (tmp_path / "k").mkdir()
    run_dir, seen, run_env = _chat_run(tmp_path / "k", up, extra=("120",))
    proc = subprocess.Popen([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env)
    try:
        assert _wait_for(seen.exists, _load_scaled(60))
        agent = int((run_dir / "child.pid").read_text().split()[0])
        proc.kill()
        proc.wait(timeout=30)
        assert _port_closed(json.loads(seen.read_text())["url"])
        assert _wait_for(lambda: _pid_gone(agent), 30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_runner_refuses_a_chat_run_without_a_saved_key(env, tmp_path, mock_chat):
    up = mock_chat()
    run_dir, seen, run_env = _chat_run(tmp_path, up, alias="other")
    subprocess.run([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env,
                   timeout=_load_scaled(60))
    info = json.loads((run_dir / "exit.json").read_text())
    assert info["launched"] is False and "chat bridge" in info["launch_error"]
    assert "failed to authenticate" in info["launch_error"] and not seen.exists() and up.seen == []


def test_runner_books_a_chat_bridge_without_a_usable_key_for_the_auth_gate(env, tmp_path, mock_chat):
    up = mock_chat()
    for case, change in (("missing", {}), ("other url", {"base_url": "https://other.example.com/v1"}),
                         ("no model", {"model": ""})):
        (tmp_path / case).mkdir()
        run_dir, seen, run_env = _chat_run(tmp_path / case, up, alias="other" if case == "missing" else "cloud")
        spec = json.loads((run_dir / "run.json").read_text())
        spec["bridge"].update(change)
        (run_dir / "run.json").write_text(json.dumps(spec))
        subprocess.run([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env,
                       timeout=_load_scaled(60))
        info = json.loads((run_dir / "exit.json").read_text())
        assert info["launched"] is False and not seen.exists() and up.seen == [], case
        if case == "no model":
            # A bridge that cannot start for another reason stays a launch failure.
            assert "no model" in info["launch_error"] and "launch_auth" not in info
        else:
            assert info["launch_error"].startswith("could not start the agent: chat bridge: failed to authenticate"), \
                info["launch_error"]
            assert info["launch_auth"] is True, case


def _chat_config(p):
    p.set_config("providers.chat", {"endpoint": "cloud", "base_url": "https://api.example.com/v1",
                                    "tiers": {"standard": {"model": "org/Base-Model-2"}}})


def test_a_chat_run_without_a_usable_key_goes_to_the_auth_gate(env, monkeypatch):
    from ttp import alerts
    from ttp.daemon import Daemon
    p = make(env)
    _chat_config(p)
    d = Daemon(p.base)
    seen = []
    monkeypatch.setattr(d, "observe", lambda source, text, *a, **k: seen.append(source))
    why = ("could not start the agent: chat bridge: failed to authenticate: providers.chat.base_url is not the URL "
           "saved with endpoint 'cloud': the key goes only to the URL it was saved for")
    ends = []
    for launch_auth in (True, False):
        tid = p.db.add_task("build", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[],
                            provider="chat")
        p.db.update_task(tid, status="running")
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id) "
                     "VALUES(?,'worker','chat','org/Base-Model-2',?,'running',?)", (tid, time.time() - 5, d.boot))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": None, "started": time.time() - 5, "ended": time.time(), "launched": False,
                      "launch_error": why, **({"launch_auth": True} if launch_auth else {})})
        ends.append((p.db.one("SELECT * FROM runs WHERE id=?", (rid,)), p.db.task(tid)))
        if launch_auth:
            # The logged-out pause: the breaker is open, nothing more starts on chat until a check passes.
            assert d._logged_out("chat") and alerts.breaker(p.db, "chat")
            assert not d._may_probe("chat", time.time()), "the first check waits for check_logins"
            assert p.db.q("SELECT id FROM messages WHERE ref='auth:chat'")
            assert "daemon:launch" not in seen, "not reported as a harness launch failure"
            p.db.x("DELETE FROM kv WHERE key=?", (alerts.BREAKER + "chat",))
    (run, task), (plain, _) = ends
    assert run["status"] == "auth" and not run["cost_usd"]
    assert "failed to authenticate" in json.loads(run["note"])["launch_error"]
    assert task["status"] == "queued" and int(task["attempts"] or 0) == 0 and task["tier"] == "standard", \
        "an auth failure costs no attempt and is not retried a tier up"
    # Without the runner's mark the same text stays a launch failure (only the bridge decides it is auth).
    assert plain["status"] == "failed" and "daemon:launch" in seen


def test_a_chat_pause_without_a_saved_key_starts_no_probe_runs(env, monkeypatch):
    """No key saved for the configured endpoint: every chat run fails at launch, so the logged-out pause
    is checked model-free (Chat.login_state) and no probe run starts every AUTH_PROBE_S. Saving the key
    ends the pause; a key saved for another URL keeps it."""
    from ttp import alerts, endpoint, project
    from ttp.daemon import AUTH_PROBE_S, Daemon
    from ttp.providers import get_provider
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "secrets-home")
    p = make(env)
    _chat_config(p)
    d = Daemon(p.base)
    chat = get_provider("chat")
    assert chat.login_state(d.cfg) is False and chat.login_state({}) is None
    assert get_provider("fake").login_state(d.cfg) == get_provider("fake").login_check()
    d.open_breaker("chat", "failed to authenticate: no key saved for endpoint 'cloud'")
    for step in range(3):   # each backoff step: still no key, still no probe run
        p.db.set_kv(alerts.BREAKER + "chat", {**alerts.breaker(p.db, "chat"), "next_check": 0})
        d.check_logins()
        assert d._logged_out("chat") and not alerts.breaker(p.db, "chat").get("probe")
        assert not d._may_probe("chat", time.time() + (step + 1) * AUTH_PROBE_S)
    endpoint.save("cloud", "https://other.example.com/v1", _CB_KEY, True, "HTTP 200")
    assert chat.login_state(d.cfg) is False, "the bridge sends the key only to its own URL"
    endpoint.save("cloud", "https://api.example.com/v1", _CB_KEY, True, "HTTP 200")
    monkeypatch.setattr(endpoint, "verify", lambda *a, **k: (False, "cannot reach the endpoint: timed out"))
    assert chat.login_state(d.cfg) is None   # saved for its URL; the endpoint does not answer
    d.check_logins()   # the saved key changed the store's stamp: the pause ends at once
    assert not d._logged_out("chat")


def test_a_chat_logout_with_no_saved_key_starts_no_probe_runs_and_routes_to_core(env, monkeypatch):
    # A breaker opened by 'no key saved' used to send one real run every AUTH_PROBE_S to find out (the
    # chat provider had no login check): each failed at launch again. The check is model-free now.
    from ttp import alerts, endpoint, project
    from ttp.daemon import Daemon
    from ttp.providers import get_provider
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "secrets-home")
    assert get_provider("chat").login_check() is None, "without the project's settings it cannot tell"
    p = make(env)
    _chat_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    for _ in range(2):   # the second failure (a run that slipped through) raises no second alert
        tid = p.db.add_task("build", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
        p.db.update_task(tid, status="running")
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id) "
                     "VALUES(?,'worker','chat','org/Base-Model-2',?,'running',?)", (tid, time.time() - 5, d.boot))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": None, "started": time.time() - 5, "ended": time.time(), "launched": False,
                      "launch_error": "could not start the agent: chat bridge: failed to authenticate: no key "
                                      "saved for endpoint 'cloud'", "launch_auth": True})
    assert len(p.db.q("SELECT id FROM messages WHERE ref='auth:chat'")) == 1, "one alert per logout"

    def check(verify=None):
        if verify:
            monkeypatch.setattr(endpoint, "verify", lambda url, key, timeout=0: verify)
        p.db.set_kv(alerts.BREAKER + "chat", {**alerts.breaker(p.db, "chat"), "next_check": 0})
        d.check_logins()
        return alerts.breaker(p.db, "chat")

    far = time.time() + 10 * 86400
    rec = check()
    assert rec and rec.get("probe") is False and not d._may_probe("chat", far), "no key: no probe run, ever"
    assert d._no_room("chat", {"now": time.time(), "busy": {}}) == "auth", "routed work falls back to core"
    endpoint.save("other", "https://api.example.com/v1", _CB_KEY, True, "HTTP 200")
    assert check() and not d._may_probe("chat", far), "a key for another alias does not end it"
    endpoint.save("cloud", "https://api.example.com/v1", _CB_KEY, True, "HTTP 200")
    assert check((False, "HTTP 401 Unauthorized")) and not d._may_probe("chat", far), "a refused key keeps it"
    rec = check((False, "cannot reach the endpoint: timed out"))
    assert rec and rec.get("probe") is True, "an endpoint that does not answer: one run checks, as before"
    assert check((True, "HTTP 200")) is None and not d._logged_out("chat"), "a key the endpoint takes ends it"


# Upstream model ids as chat endpoints name them: '/', '.', ':', '-', '_', '@' and uppercase.
CHAT_MODELS = ("org-name/Model-V2.5-32B-Instruct:free", "accounts/acme/models/model_v3p1@2026-01", "Big.Model:Q4_K_M")


def test_a_chat_model_pin_is_kept_as_given(env):
    from ttp import failover
    from ttp.coordinator import apply
    p = make(env)
    _chat_config(p)
    for model in CHAT_MODELS:
        assert apply(p, [{"type": "task_add", "title": f"on {model}", "spec": "x", "provider": "chat",
                          "model": model, "effort": "high"}]) == []
        t = p.db.one("SELECT * FROM tasks WHERE title=?", (f"on {model}",))
        assert (t["provider"], t["model"], t["effort"]) == ("chat", model, "high"), t
        # An update of the model alone keeps the provider and takes the new id as it is.
        assert apply(p, [{"type": "task_update", "id": t["id"], "model": model.upper()}]) == []
        assert (p.db.task(t["id"])["provider"], p.db.task(t["id"])["model"]) == ("chat", model.upper())
    # pin_required names chat: the mark is set.
    assert apply(p, [{"type": "task_add", "title": "user asked for chat", "spec": "y", "provider": "chat",
                      "model": CHAT_MODELS[0], "pin_required": True}]) == []
    assert failover.required(p.db, p.db.one("SELECT * FROM tasks WHERE title='user asked for chat'"))


def test_failover_off_a_logged_out_chat_drops_its_model_and_keeps_a_required_pin(env):
    from ttp.daemon import Daemon
    p = make(env)
    _chat_config(p)
    d = Daemon(p.base)
    core = d.cfg.get("core_provider") or "claude"
    pref = p.db.add_task("preferred", "x", kind="work", tier="standard", provider="chat",
                         model=CHAT_MODELS[0], effort="high")
    req = p.db.add_task("required", "y", kind="work", tier="standard", provider="chat",
                        model=CHAT_MODELS[1], effort="high", labels=["pin:required"])
    d.open_breaker("chat", "chat bridge: failed to authenticate")
    d.update_gates()
    d.failover_pinned()
    assert p.db.task(pref)["provider"] == "chat", "a logout moves work only once it lasts provider_logout_failover_s"
    from ttp import alerts
    p.db.set_kv(alerts.BREAKER + "chat", {**p.db.kv(alerts.BREAKER + "chat"), "opened": time.time() - 901})
    d._failover_checked = 0
    d.failover_pinned()
    t = p.db.task(pref)
    assert (t["provider"], t["model"]) == (core, None), "the chat model id must not carry to the core provider"
    assert "moved at once from chat" in t["spec"].lower()
    r = p.db.task(req)
    assert (r["provider"], r["model"], r["status"]) == ("chat", CHAT_MODELS[1], "queued"), \
        "a pin the user's words require waits for chat"
    assert not p.db.q("SELECT id FROM events WHERE kind='provider_failover' AND task=?", (req,))
    # It still waits once chat's stop is past the failover threshold.
    d._failover_checked = 0
    d.failover_pinned(every_s=0)
    assert p.db.task(req)["provider"] == "chat"


@pytest.mark.parametrize("model", CHAT_MODELS)
def test_check_pin_verifies_a_chat_model_id(tmp_path, model):
    from ttp import runner
    from ttp.providers import get_provider
    argv, _ = get_provider("chat").build(role="worker", model=model, effort="high", cwd=str(tmp_path), budget_usd=None,
                                         read_only=False, schema=None, restrictions={})
    for mode in ("lenient", "strict"):
        spec = {"provider": "chat", "argv": argv, "cwd": str(tmp_path), "pin": {"model": model, "effort": "high"},
                "pin_verify": mode, "bridge": {"endpoint": "cloud", "model": model}}
        (tmp_path / "run.json").write_text(json.dumps(spec))
        assert runner.check_pin(tmp_path, spec, {}) is None, mode
        session = json.loads((tmp_path / "run.json").read_text())["session"]
        assert session["verification"] == "verified" and session["model"] == model
    # Another model than the pin is still refused before the first turn.
    refused = runner.check_pin(tmp_path, {**spec, "pin": {"model": "org-name/other-model"}}, {})
    assert refused["refused"] == "model_mismatch"


# Prompt-too-long answers as upstreams word them: (status, body, Anthropic message start).
_CB_TOO_LONG = [
    (400, {"error": {"message": "This model's maximum context length is 4096 tokens. However, your messages "
                                "resulted in 5000 tokens. Please reduce the length of the messages.",
                     "type": "invalid_request_error", "code": "context_length_exceeded"}},
     "prompt is too long: 5000 tokens > 4096 maximum"),
    (400, {"object": "error", "message": "This model's maximum context length is 8192 tokens. However, you "
           "requested 9000 tokens (8500 in the messages, 500 in the completion).", "code": 400},
     "prompt is too long: 9000 tokens > 8192 maximum"),
    (400, {"error": {"code": "context_length_exceeded", "message": "Input is rejected."}}, "prompt is too long"),
    (400, {"error": {"code": 400, "type": "exceed_context_size_error",
                     "message": "the request exceeds the available context size, try increasing it"}},
     "prompt is too long"),
    (413, {"error": {"message": "too many tokens in the prompt"}}, "prompt is too long"),
    (422, {"error": "Input validation error: `inputs` tokens + `max_new_tokens` must be <= 4096. Given: 5000 "
                    "`inputs` tokens and 100 `max_new_tokens`"}, "prompt is too long: 5000 tokens > 4096 maximum"),
]


@pytest.mark.parametrize("status,reply,want", _CB_TOO_LONG)
def test_chatbridge_maps_an_upstream_context_length_error_to_prompt_is_too_long(mock_chat, status, reply, want):
    from ttp.chatbridge import Bridge
    from ttp.providers.base import AUTH_RE, FUNDS_RE, LIMIT_RE, request_rejected
    up = mock_chat((status, reply))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, text = _post(b, {"max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]})
    err = json.loads(text)["error"]
    # Anthropic's own shape and wording, which Claude Code compacts on (and reads the numbers from).
    assert code == 400 and err["type"] == "invalid_request_error" and err["message"].startswith(want), err
    said = f"API Error: {code} {text}"
    assert request_rejected(said) and not (AUTH_RE.search(said) or LIMIT_RE.search(said) or FUNDS_RE.search(said))


def test_chatbridge_maps_a_context_length_error_in_a_200_body_or_a_stream_chunk(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat((200, {"error": {"code": "context_length_exceeded", "message": "too long"}}),
                   (200, [{"error": {"code": "context_length_exceeded", "message": "too long"}}]),
                   (200, [{"error": {"code": 429, "message": "too many tokens per minute"}}]))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, text = _post(b, {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
        assert code == 400 and json.loads(text)["error"]["message"].startswith("prompt is too long"), text
        _, text = _post(b, {"max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        err = _cb_events(text)[-1]["error"]
        assert err["type"] == "invalid_request_error" and err["message"].startswith("prompt is too long"), err
        # A status the chunk gives keeps its meaning: a per-minute token limit stays a rate limit.
        _, text = _post(b, {"max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "hi"}]})
        err = _cb_events(text)[-1]["error"]
        assert err["type"] == "rate_limit_error" and "prompt is too long" not in err["message"], err


@pytest.mark.parametrize("status,reply", [
    (400, {"error": {"message": "max_tokens is too large: 100000. This model supports at most 4096 completion tokens"}}),
    (400, {"error": {"message": "Invalid value for 'tool_choice'", "code": "invalid_value"}}),
    (429, {"error": {"message": "Request too large: too many tokens per minute"}}),
])
def test_chatbridge_other_upstream_errors_are_not_prompt_too_long(mock_chat, status, reply):
    from ttp.chatbridge import Bridge, error_for
    up = mock_chat((status, reply))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, text = _post(b, {"max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]})
    # Exactly what the bridge returned before: the upstream body behind the status's own wording.
    assert (code, json.loads(text)) == error_for(status, json.dumps(reply)) and "too long" not in text.lower()


def test_chatbridge_context_window_sets_the_agents_compaction_window(env, tmp_path, mock_chat):
    from ttp import chatbridge, project
    cfg = {"providers": {"chat": {"endpoint": "cloud", "context_window": 65536,
                                  "tiers": {"light": {"model": "s", "context_window": 32768}, "standard": {"model": "m"}}}}}
    assert chatbridge.settings(cfg, "light", "s")["context_window"] == 32768
    assert chatbridge.settings(cfg, "standard", "m")["context_window"] == 65536
    del cfg["providers"]["chat"]["context_window"]
    assert "context_window" not in chatbridge.settings(cfg, "standard", "m"), "unset: the run.json entry is unchanged"
    assert project.unknown_key_hint("providers.chat.context_window") is None
    assert chatbridge.config_problems({"providers": {"chat": {"endpoint": "cloud", "context_window": 0}}}) == []
    bad = chatbridge.config_problems({"providers": {"chat": {"endpoint": "cloud", "tiers": {"light": {"context_window": "big"}}}}})
    assert len(bad) == 1 and "context_window" in bad[0]
    # The launch: the agent gets Claude Code's compaction window with it, and nothing new without it.
    for window in (32768, None):
        up = mock_chat((200, {"choices": [{"message": {"content": "pong", "reasoning_content": "job thought"},
                                       "finish_reason": "stop"}]}))
        sub = tmp_path / str(window)
        sub.mkdir()
        run_dir, seen, run_env = _chat_run(sub, up, bridge={"context_window": window} if window else None)
        subprocess.run([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env,
                       timeout=_load_scaled(120))
        got = json.loads(seen.read_text())["env"]
        assert got.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") == (str(window) if window else None)


def _cb_stream(path, *, result=True):
    usage = {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 5000,
             "cache_creation_input_tokens": 0}
    lines = [{"type": "system", "subtype": "init", "session_id": "s-1", "model": "up-model"},
             {"type": "assistant", "message": {"id": "msg_1", "usage": usage, "content": [{"type": "text", "text": "ok"}]}}]
    if result:
        lines.append({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.5,
                      "usage": usage, "result": "ok", "session_id": "s-1"})
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return path


_CB_PRICES = {"up-model": [2.0, 0.5, 8.0]}
_CB_PRICED = (1000 * 2.0 + 5000 * 0.5 + 200 * 8.0) / 1e6


def test_chat_spend_is_repriced_from_pricing_chat_and_estimated_without_it(tmp_path):
    from ttp.providers import get_provider
    out = _cb_stream(tmp_path / "output.jsonl")
    u = get_provider("chat").use("up-model", _CB_PRICES).parse(out)
    assert u.cost_usd == pytest.approx(_CB_PRICED) and not u.estimated and u.extra["cost_basis"] == "pricing"
    # A "default" row covers other models; a malformed row prices nothing.
    assert get_provider("chat").use("other", {"default": [2.0, 0.5, 8.0]}).parse(out).cost_usd == pytest.approx(_CB_PRICED)
    for prices in (None, {}, {"up-model": [1, 2]}, {"other": [1, 1, 1]}):
        u = get_provider("chat").use("up-model", prices).parse(out)
        assert u.cost_usd == 0.5 and u.estimated, prices   # Claude Code's fallback-rate figure, marked estimated
    # Mid-run (no result line yet): the runner's budget check reads the repriced tokens so far.
    part = _cb_stream(tmp_path / "partial.jsonl", result=False)
    assert get_provider("chat").use("up-model", _CB_PRICES).cost_so_far(part) == pytest.approx(_CB_PRICED)
    assert get_provider("chat").use("up-model", None).cost_so_far(part) is None
    # Budget: with prices the runner caps on the repriced figure, so Claude Code gets no --max-budget-usd.
    kw = dict(role="worker", model="up-model", effort="high", cwd=str(tmp_path), budget_usd=3.0, read_only=False,
              schema=None, restrictions={})
    priced, plain = get_provider("chat").use("up-model", _CB_PRICES), get_provider("chat").use("up-model", None)
    assert not priced.caps_budget and "--max-budget-usd" not in priced.build(**kw)[0]
    assert plain.caps_budget and "--max-budget-usd" in plain.build(**kw)[0]


def test_chat_declared_plan_or_a_zero_price_row_drops_the_fallback_rate_cap(tmp_path):
    from ttp.providers import get_provider
    out = _cb_stream(tmp_path / "output.jsonl")
    kw = dict(role="worker", model="up-model", effort="high", cwd=str(tmp_path), budget_usd=3.0, read_only=False,
              schema=None, restrictions={})
    # A. billing plan, no price row: no --max-budget-usd, and the runner has no repriced figure to cap on.
    plan = get_provider("chat").use("up-model", None, "plan")
    assert not plan.caps_budget and "--max-budget-usd" not in plan.build(**kw)[0]
    assert plan.cost_so_far(_cb_stream(tmp_path / "partial.jsonl", result=False)) is None
    # B. a zero row (a free endpoint): no cap, $0 priced from tokens, not estimated.
    for prices in ({"up-model": [0, 0, 0]}, {"default": [0.0, 0.0, 0.0]}):
        for billing in ("auto", "usage", "plan"):
            free = get_provider("chat").use("up-model", prices, billing)
            assert not free.caps_budget and "--max-budget-usd" not in free.build(**kw)[0], (prices, billing)
            u = free.parse(out)
            assert u.cost_usd == 0 and not u.estimated and u.extra["cost_basis"] == "pricing", (prices, billing)
    # C. no usable row under auto or usage (or an unknown kind, read as auto): Claude Code's cap stays.
    for billing in ("auto", "usage", ""):
        for prices in (None, {}, {"up-model": [1, 2]}, {"other": [1, 1, 1]}):
            kept = get_provider("chat").use("up-model", prices, billing)
            argv = kept.build(**kw)[0]
            assert kept.caps_budget and argv[argv.index("--max-budget-usd") + 1] == "3.00", (billing, prices)
    # D. Claude's own argv does not depend on the declared billing.
    claude = [get_provider("claude").use("opus", None, b).build(**{**kw, "model": "opus"})[0]
              for b in ("auto", "plan", "usage")]
    assert claude[0] == claude[1] == claude[2] and "--max-budget-usd" in claude[0]
    assert get_provider("claude").use("opus", None, "plan").caps_budget


def test_chat_fallback_cap_is_one_low_observation_a_day_and_a_doctor_line(env, monkeypatch):
    from ttp import daemon as dmod
    from ttp.daemon import Daemon
    from ttp.providers.chat import fallback_cap_line
    p = make(env)
    _chat_config(p)
    seen, clock = [], [time.time()]
    monkeypatch.setattr(dmod.time, "time", lambda: clock[0])

    class Proc:   # never a real runner
        pid = 4242
    real = subprocess.Popen
    monkeypatch.setattr(dmod.subprocess, "Popen",
                        lambda argv, *a, **k: Proc() if "ttp.runner" in argv else real(argv, *a, **k))

    def daemon():
        d = Daemon(p.base)
        monkeypatch.setattr(d, "observe", lambda source, text, hint=None, **k: seen.append((source, hint, k.get("key"))))
        return d

    def start(d):
        tid = p.db.add_task("build it", "s", kind="code", tier="standard", origin="user", provider="chat")
        cwd, _ = d._workdir_for(p.db.task(tid))
        rid = d.start_run("worker", "go", "chat", "standard", cwd, task=p.db.task(tid), budget_usd=4.0)
        return json.loads((p.runs / str(rid) / "run.json").read_text())["argv"]

    p.set_config("pricing", {"chat": {"default": "no usable row"}})   # the shipped default's row is unusable
    d = daemon()
    assert "--max-budget-usd" in start(d) and "--max-budget-usd" in start(d)
    assert seen == [("daemon:chat-fallback-cap", "low", "chat-fallback-cap")], "once a day, not per run"
    start(daemon())   # a daemon restart does not repeat it the same day
    assert len(seen) == 1
    clock[0] += 86400 + 1
    start(d)
    assert len(seen) == 2
    line = fallback_cap_line(p.config())
    assert "fallback rate" in line and "pricing.chat" in line and "billing" in line
    # Declared plan, or a price row (zeros: a free endpoint): no cap, no observation, no doctor line.
    for key, value in (("providers.chat.billing", "plan"), ("pricing", {"chat": {"default": [0, 0, 0]}})):
        if key == "pricing":
            p.set_config("providers.chat.billing", "auto")
        p.set_config(key, value)
        clock[0] += 86400 + 1
        assert "--max-budget-usd" not in start(daemon()), key
        assert len(seen) == 2 and fallback_cap_line(p.config()) == "", key
    assert fallback_cap_line({"providers": {"claude": {}}}) == ""   # no chat provider: no line


def test_claude_codex_and_cursor_spend_is_unchanged_by_pricing_chat(tmp_path):
    from ttp.providers import get_provider
    out = _cb_stream(tmp_path / "output.jsonl")
    u = get_provider("claude").use("up-model", _CB_PRICES).parse(out)
    assert u.cost_usd == 0.5 and not u.estimated and "cost_basis" not in u.extra
    assert get_provider("claude").caps_budget
    for name in ("codex", "cursor", "fake"):
        assert not get_provider(name).caps_budget, name   # the runner keeps capping these, as before


def test_pricing_chat_is_an_account_setting_and_the_projects_own_row_wins(env):
    from ttp import codearm, project as projmod
    p = make(env)
    default = projmod.DEFAULT_CONFIG["pricing"]["chat"]["default"]
    assert p.config()["pricing"]["chat"] == {"default": default}, "nothing set: the shipped default rate"
    projmod.write_json(projmod.account_settings_path(), {"pricing": {"chat": {"default": [0.6, 0.1, 2.5]}}})
    cfg = p.config()
    assert cfg["pricing"]["chat"] == {"default": [0.6, 0.1, 2.5]}, "the account row covers a project without its own"
    assert codearm.cost(cfg, "chat", "some/model", {"in": 1000, "cached": 0, "out": 0}) == pytest.approx(0.0006)
    p.set_config("pricing", {"chat": {"default": [0.6, 0.1, 2.5], "some/model": [1.0, 0.2, 3.0]}})
    assert p.config()["pricing"]["chat"]["some/model"] == [1.0, 0.2, 3.0], "its own row still wins"


def test_an_unset_projects_chat_run_stays_under_its_dollar_cap_at_the_default_rate(env):
    """The runner's budget stop (glmharness.cost_so_far -> harness_spend) prices a chat run at the
    project's pricing rows, and a project that sets none gets the shipped generic default rate,
    never Claude Code's fallback rate: a GLM run with the replay's token counts stays under its
    task's $4 cap with the default, and with an account row too."""
    from ttp import glmharness, project as projmod
    from ttp.providers import get_provider
    p = make(env)
    stats = {"usage": {"calls": 1, "input_tokens": 54_000, "output_tokens": 24_000,
                       "cache_read_input_tokens": 944_000}}

    class _Bridge:   # the bridge's stats(): what glmharness.cost_so_far reads
        def stats(self):
            return stats

    for case in ("default", "account row"):
        if case == "account row":
            projmod.write_json(projmod.account_settings_path(),
                               {"pricing": {"chat": {"zai-org/GLM-5.3": [0.6, 0.1, 2.5], "default": [0.6, 0.1, 2.5]}}})
        prices = (p.config().get("pricing") or {}).get("chat") or {}
        got = glmharness.cost_so_far(_Bridge(), get_provider("chat").use("zai-org/GLM-5.3", prices))
        assert got is not None and got < 4.0, f"{case}: the run costs ${got}, over the $4 cap"


def test_a_chat_run_books_its_repriced_spend(env):
    from ttp import project as projmod
    from ttp.daemon import Daemon
    p = make(env)
    _chat_config(p)
    booked = []
    for prices in (_CB_PRICES["up-model"], None):
        p.set_config("pricing", {"chat": {"org/Base-Model-2": prices}} if prices else {})
        d = Daemon(p.base)
        tid = p.db.add_task("build", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[],
                            provider="chat")
        p.db.update_task(tid, status="running")
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id) "
                     "VALUES(?,'worker','chat','org/Base-Model-2',?,'running',?)", (tid, time.time() - 5, d.boot))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        _cb_stream(rd / "output.jsonl")
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": 0, "started": time.time() - 5, "ended": time.time(), "launched": True})
        run = p.db.one("SELECT * FROM runs WHERE id=?", (rid,))
        booked.append((run["cost_usd"], run["cost_estimated"]))
    # Budget gates read runs.cost_usd and the ledger: the repriced figure, not Claude Code's 0.5.
    # Without its own rows a project books at the shipped default rate, never Claude Code's figure.
    default = projmod.DEFAULT_CONFIG["pricing"]["chat"]["default"]
    assert booked[0][0] == pytest.approx(_CB_PRICED) and booked[0][1] == 0
    assert booked[1] == (pytest.approx((1000 * default[0] + 5000 * default[1] + 200 * default[2]) / 1e6), 0)


# Per-tier routing (route.py): a tier's worker runs to the chat provider, with fallback and a meter.
_RT_URL, _RT_MODEL = "https://example.invalid/v1", "placeholder-model"


def _route_config(p, route=True, **extra):
    from ttp import configwho
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": _RT_URL,
                                    "tiers": {"light": {"model": _RT_MODEL, **({"route": route} if route is not None else {})}},
                                    **extra}, by=configwho.by("user", via="cli"))   # the user's own config


def _route_dispatch(p, d, monkeypatch, prompts=None, **task):
    """Dispatch one queued task; returns (provider, tier, note) of the start, or None (`prompts` collects its prompt)."""
    from ttp import budget as bud
    from ttp import coordinator as coord
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.append(
        (provider, tier, k.get("note") or {})) or (prompts is not None and prompts.append(prompt)) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    for prov in (d.cfg.get("core_provider", "claude"), "chat", "codex"):
        d.gates[prov] = bud.Gate(prov, regime="windows", max_parallel=6)
    title = task.pop("title", "t")
    assert coord.apply(p, [{"type": "task_add", "title": title, "spec": "s", "tier": "light", "priority": 3, **task}]) == []
    d.dispatch()
    return started[-1] if started else None


def test_tier_routing_unset_changes_nothing(env, monkeypatch):
    from ttp import route, web
    from ttp.daemon import Daemon
    from ttp import configwho
    p = make(env)
    _route_config(p, route=None)
    # Run-class routing (runclass.py) sends a light run to a configured chat model by default; with
    # the light class kept on core, an unset tier route changes nothing.
    p.set_config("route.classes", {"light": "core"}, by=configwho.by("user", via="cli"))
    d = Daemon(p.base)
    prov, tier, note = _route_dispatch(p, d, monkeypatch)
    assert (prov, tier) == (d.cfg.get("core_provider", "claude"), "light") and route.KEY not in note
    assert route.target(d.cfg, "light") is None and route.config_problems(p.config()) == []
    assert route.phrase(p.db) == "" and "routed" not in web.budget_line(p.db, time.time(), d.cfg.get("core_provider", "claude"), None, 0.0, {})
    # A run with no route entry is booked as before: the finish path never touches it.
    assert route.of(None) is None and route.of("{}") is None


def test_an_unrouted_start_records_a_reason_even_when_routing_gave_none(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p, route=None)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "_route", lambda *a, **k: None)   # a path that returns without naming why
    _, _, note = _route_dispatch(p, d, monkeypatch)
    assert route.KEY not in note and note[route.CORE_WHY] == route.NO_WHY


def test_a_routed_tier_starts_on_chat_unless_pinned_reviewed_or_retried(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    prov, tier, note = _route_dispatch(p, d, monkeypatch, title="plain")
    assert (prov, tier) == ("chat", "light")
    assert note[route.KEY] == {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "none"}
    assert d.cfg["providers"]["chat"]["tiers"]["light"]["model"] == _RT_MODEL   # start_run's model for chat/light
    for pin in ({"provider": "codex"}, {"model": "some-model"}):
        prov, _, note = _route_dispatch(p, d, monkeypatch, title=f"pinned {pin}", **pin)
        assert prov == pin.get("provider", d.cfg.get("core_provider", "claude")) and route.KEY not in note, pin
    assert not route.eligible({"kind": "review"}, None)
    assert not route.eligible({"kind": "code"}, {"by": "retry", "tier": "light"})
    assert route.eligible({"kind": "code"}, {"by": "jev", "tier": "light"})
    assert route.target(d.cfg, "standard") is None
    assert route.target({**d.cfg, "core_provider": "chat"}, "light") is None


# Rule routing (providers.chat.routes, route.match): by kind and label, first match wins, per-tier fallback.
_ROUTE_RULES = [{"kinds": ["code", "work"], "tiers": ["standard"], "model": "rule-model-a", "effort": "max",
           "route_timeout_s": 1800},
          {"labels_any": ["bulk"], "labels_none": ["keep"], "model": "rule-model-b"}]


def _route_rules_cfg(rules=_ROUTE_RULES, light_route=True):
    return {"providers": {"chat": {"tiers": {"light": {"model": _RT_MODEL, "route": light_route, "effort": "low"},
                                             "standard": {"effort": "medium", "route_timeout_s": 600}},
                                   "routes": rules}}}


def test_route_rules_first_match_wins_and_the_per_tier_route_is_the_fallback():
    from ttp import route
    cfg = _route_rules_cfg()
    code = {"kind": "code", "labels": "[]", "priority": 2}
    assert route.match(cfg, code, "standard") == {"to": "chat", "model": "rule-model-a", "rule": 0}
    # Both rules match a bulk-labelled code task at standard: the first one wins.
    bulk = {**code, "labels": '["bulk"]'}
    assert route.match(cfg, bulk, "standard")["rule"] == 0 and route.match(cfg, bulk, "deep")["rule"] == 1
    assert route.match(_route_rules_cfg(_ROUTE_RULES[::-1]), bulk, "standard")["rule"] == 0   # order decides, not specificity
    assert route.match(_route_rules_cfg(_ROUTE_RULES[::-1]), bulk, "standard")["model"] == "rule-model-b"
    # No rule matches: the tier's own route, else nowhere.
    assert route.match(cfg, code, "light") == {"to": "chat", "model": _RT_MODEL, "rule": None}
    assert route.match(cfg, {**code, "kind": "question"}, "standard") is None
    assert route.match(cfg, code, "deep") is None
    # A rule's labels_none (also as `label:<id>`) skips it; labels_any needs one of its labels.
    assert route.match(cfg, {**code, "labels": '["bulk", "keep:3"]'}, "deep") is None
    # Effort and time limit: the rule's, else the tier's.
    assert route.run_model(cfg, "standard", {"rule": 0, "model": "rule-model-a"}) == ("rule-model-a", "max")
    assert route.run_model(cfg, "light", {"rule": 1, "model": "rule-model-b"}) == ("rule-model-b", "low")
    assert route.run_model(cfg, "light", {"model": _RT_MODEL}) is None   # the tier's own route: its own model
    assert route.timeout_s(cfg, "standard", 0) == 1800.0 and route.timeout_s(cfg, "standard", 1) == 600.0
    # Off: no list, an empty list, chat as the core provider or not allowed.
    for off in (_route_rules_cfg([]), {**cfg, "core_provider": "chat"}, {**cfg, "providers_allowed": ["claude"]}):
        assert route.match(off, code, "standard") is None, off
    assert route.match(_route_rules_cfg(None), code, "light")["rule"] is None
    # Tier-only readers (gates, /models checks) see every model a tier may route to.
    assert route.target(cfg, "deep") == ("chat", "rule-model-b") and route.models(cfg, "light") == {_RT_MODEL, "rule-model-b"}


@pytest.mark.parametrize("task", [
    {"labels": '["urgent"]'}, {"labels": '["needs_deep"]'}, {"labels": '["user_deep"]'},
    {"labels": '["review_fix:41"]'}, {"labels": '["untrusted_input"]'}, {"labels": ["review_fix:7"]},
    {"priority": 1}, {"spec": "urgent: the user is waiting"}, {"result": '{"needs_deep": "too hard at standard"}'},
])
def test_route_rules_keep_urgent_deep_review_fix_and_untrusted_tasks_on_core(task):
    """With a rule list set these route nowhere, the tier's own route included; with none, as before."""
    from ttp import route
    t = {"kind": "code", "labels": "[]", "priority": 2, **task}
    assert route.kept_core(t)
    assert route.match(_route_rules_cfg([{"model": "any-model"}]), t, "standard") is None
    assert route.match(_route_rules_cfg([{"model": "any-model"}]), t, "light") is None
    assert route.match(_route_rules_cfg(None), t, "light")["rule"] is None   # no rule list: per-tier routing unchanged
    assert not route.kept_core({"kind": "code", "labels": '["urgently"]', "priority": 2})


def test_a_rule_routes_a_standard_code_run_by_kind_and_keeps_every_exclusion(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": _RT_URL,
                                    "tiers": {"light": {"model": _RT_MODEL, "route": True}}, "routes": _ROUTE_RULES})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "_pick_effort", lambda task, provider: None)
    core = d.cfg.get("core_provider", "claude")

    def start(**kw):
        tid = p.db.add_task(kw.pop("title", f"t{len(p.db.q('SELECT id FROM tasks'))}"), kw.pop("spec", "s"), budget_usd=8.0,
                            **{"kind": "code", "tier": "standard", "priority": 2, "labels": [], **kw})
        return _dispatch_task(p, d, monkeypatch, tid)

    prov, tier, k = start()
    assert (prov, tier, k["timeout_s"]) == ("chat", "standard", 1800.0)
    assert k["note"][route.KEY] == {"tier": "standard", "to": "chat", "model": "rule-model-a", "rule": 0,
                                    "fallback": "none", "timeout_s": 1800.0}
    prov, tier, k = start(tier="light")   # no rule for a light code run: the tier's own route
    assert prov == "chat" and k["note"][route.KEY]["model"] == _RT_MODEL and "rule" not in k["note"][route.KEY]
    for why, kw in (("urgent", {"priority": 1}), ("review fix", {"labels": ["review_fix:9"]}),
                    ("pinned model", {"model": "some-model"}), ("pinned provider", {"provider": core}),
                    ("review", {"kind": "review"}), ("question: conclusion floor", {"kind": "question", "labels": ["bulk"]}),
                    ("device run: floor", {"labels": ["needs_device"]})):
        prov, _, k = start(title=why, **kw)
        assert prov == core and (k["note"].get(route.KEY) or {}).get("fallback") in (None,), why
    # A model_missing hold is per model: a hold on the tier's own model leaves the rule's model routing.
    p.db.set_kv(route.MISSING + "standard", {"model": "rule-model-a", "since": time.time()})
    prov, _, k = start(title="held")
    assert prov == core and k["note"][route.KEY]["fallback"] == "model_missing" and k["note"][route.KEY]["rule"] == 0
    p.db.set_kv(route.MISSING + "standard", {"model": "another-model", "since": time.time()})
    assert start(title="other hold")[0] == "chat"


def test_a_rule_routed_run_starts_with_the_rules_model_and_effort(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    from ttp.providers import chat as chat_provider

    class Built(Exception):
        pass

    def build(self, **kw):   # what the run would start with; no agent process starts
        raise Built((kw["model"], kw["effort"]))
    monkeypatch.setattr(chat_provider.Chat, "build", build)
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": _RT_URL, "routes": _ROUTE_RULES,
                                    "tiers": {"standard": {"model": "tier-model", "effort": "medium"}}})
    d = Daemon(p.base)
    tid = p.db.add_task("t", "s", kind="code", tier="standard", priority=2)

    def launch(entry):
        with pytest.raises(Built) as got:
            d.start_run("worker", "go", "chat", "standard", str(p.root), task=p.db.task(tid), note={route.KEY: entry})
        return got.value.args[0]

    assert launch({"to": "chat", "model": "rule-model-a", "rule": 0, "fallback": "none"}) == ("rule-model-a", "max")
    assert launch({"to": "chat", "model": "rule-model-b", "rule": 1, "fallback": "none"}) == ("rule-model-b", "medium")
    assert launch({"to": "chat", "model": "tier-model", "fallback": "none"}) == ("tier-model", "medium")


def test_route_rules_config_problems_and_chat_setter():
    from ttp import chatset, route
    from ttp.cli import cmd_chat_settable
    bad = [{"model": "m", "tiers": ["huge"]}, {"kinds": "code", "model": "m"}, {"tiers": ["light"]},
           {"model": "m", "extra": 1}, {"model": "m", "route_timeout_s": 0}, "rule"]
    got = route.config_problems({"providers": {"chat": {"routes": bad}}})
    assert len(got) == len(bad) and "[0].tiers: unknown tier 'huge'" in got[0] and all("rule skipped" in g for g in got[1:])
    assert route.config_problems({"providers": {"chat": {"routes": {"model": "m"}}}}) == [
        "providers.chat.routes: give a list of rules; nothing is routed by rule"]
    assert [i for i, _ in route.rules({"providers": {"chat": {"routes": [*bad, {"model": "ok"}]}}})] == [0, len(bad)]
    assert route.config_problems({"providers": {"chat": {"routes": _ROUTE_RULES}}}) == []
    conv = chatset.setter("providers.chat.routes")
    assert conv(_ROUTE_RULES) == _ROUTE_RULES and conv(json.dumps(_ROUTE_RULES)) == _ROUTE_RULES and conv("[]") == []
    for v in ("nope", {"model": "m"}, [{"model": ""}], [{"model": "https://x.invalid/m"}], [{"model": "m", "tiers": ["huge"]}],
              [{"model": "m", "effort": "turbo"}], [{"model": "m", "route_timeout_s": 10 ** 9}],
              [{"model": "m", "labels_any": ["a b"]}], [{"model": "m", "base_url": "x"}], [{"model": "m"}] * 33):
        with pytest.raises(ValueError):
            conv(v)
    assert "providers.chat.routes" in chatset.PATTERNS and chatset.setter("providers.claude.routes") is None
    cmd_chat_settable("providers.chat.routes", None)

def _route_slots(p, d, monkeypatch, n, core_max=1, chat_max=1, chat_open=True, core_running=0, tag="t"):
    """Queue n light routed tasks, one dispatch tick under the given gates; returns [(provider, fallback)]."""
    from ttp import budget as bud
    from ttp import coordinator as coord
    core = d.cfg.get("core_provider", "claude")
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.append(
        (provider, ((k.get("note") or {}).get("route") or {}).get("fallback"))) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    d.gates[core] = bud.Gate(core, regime="windows", max_parallel=core_max)
    d.gates["chat"] = bud.Gate("chat", regime="windows", max_parallel=chat_max, allow_new_work=chat_open)
    d.cfg["budget"]["urgent_extra_slots"] = 0   # slot limits, not the urgent lane
    for _ in range(core_running):
        p.db.x("INSERT INTO runs(role,provider,started,status,boot_id) VALUES('worker',?,?,'running',?)",
               (core, time.time(), d.boot))
    assert coord.apply(p, [{"type": "task_add", "title": f"{tag}{i}", "spec": f"s {tag}", "tier": "light", "priority": 3}
                           for i in range(n)]) == []
    d.dispatch()
    return started


def test_a_routed_start_takes_its_slot_under_the_chat_gate(env, monkeypatch):
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    core = d.cfg.get("core_provider", "claude")
    # One slot on each gate, four routed tasks: one runs on chat, the overflow waits for a chat slot
    # (route_wait_s) instead of falling back to the core provider at once.
    assert _route_slots(p, d, monkeypatch, 4) == [("chat", "none")]
    assert len(p.db.q("SELECT id FROM tasks WHERE status='queued'")) == 3
    assert core != "chat" and len(d._route_waits) == 3


def _route_ticks(p, d, monkeypatch, n=0, chat_max=1, chat_running=0, tag="w"):
    """One dispatch tick (n new routed tasks first); returns [(provider, route entry)] of its starts."""
    from ttp import budget as bud
    from ttp import coordinator as coord
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.append(
        (provider, dict((k.get("note") or {}).get("route") or {}))) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    d.gates[d.cfg.get("core_provider", "claude")] = bud.Gate("core", regime="windows", max_parallel=4)
    d.gates["chat"] = bud.Gate("chat", regime="windows", max_parallel=chat_max)
    d.cfg["budget"]["urgent_extra_slots"] = 0
    p.db.x("UPDATE runs SET status='done' WHERE status='running'")
    for _ in range(chat_running):
        p.db.x("INSERT INTO runs(role,provider,started,status,boot_id) VALUES('worker','chat',?,'running',?)",
               (time.time(), d.boot))
    if n:
        assert coord.apply(p, [{"type": "task_add", "title": f"{tag}{i}", "spec": f"s {tag}", "tier": "light",
                                "priority": 3} for i in range(n)]) == []
    d.dispatch()
    return started


def test_a_routed_start_waits_a_bounded_time_for_a_full_slot_then_falls_back_busy_wait_expired(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    core = d.cfg.get("core_provider", "claude")
    assert route.wait_s(d.cfg) == route.WAIT_S == 90.0
    # Two routed tasks, one chat slot: the second waits; nothing starts on the core provider.
    first = _route_ticks(p, d, monkeypatch, 2)
    assert [(prov, e["fallback"]) for prov, e in first] == [("chat", "none")] and "waited_s" not in first[0][1]
    (waiting,) = d._route_waits
    # The slot frees within the wait: it starts on chat and says how long it waited.
    (prov, e), = _route_ticks(p, d, monkeypatch)
    assert (prov, e["fallback"]) == ("chat", "none") and 0 <= e["waited_s"] < 90 and not d._route_waits
    # Full for the whole wait: it starts on the core provider, busy_wait_expired with the wait.
    _route_ticks(p, d, monkeypatch, 1, chat_running=1, tag="x")
    (tid,) = d._route_waits
    assert _route_ticks(p, d, monkeypatch, chat_running=1) == []   # still within the wait: held
    d._route_waits[tid] = time.time() - 91
    (prov, e), = _route_ticks(p, d, monkeypatch, chat_running=1)
    assert (prov, e["fallback"]) == (core, "busy_wait_expired") and e["waited_s"] >= 90 and not d._route_waits
    # route_wait_s 0: no wait at all.
    _route_config(p, route_wait_s=0)
    d = Daemon(p.base)
    (prov, e), = _route_ticks(p, d, monkeypatch, 1, chat_running=1, tag="y")
    assert (prov, e["fallback"]) == (core, "busy_wait_expired") and e["waited_s"] == 0
    assert "busy_wait_expired" in route.REASONS and p.config()["providers"]["chat"]["route_wait_s"] == 0


def test_two_projects_share_the_hosts_routed_slots_and_a_finished_run_frees_its_own(env, monkeypatch):
    from ttp import project, route
    from ttp.daemon import Daemon
    monkeypatch.setenv(route.HOST_ENV, "1")
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    # Another project's daemon on this host holds the one routed slot (its lease, as host_take writes it).
    other = f"{env['tmp']}/other-project#7"
    assert route.host_take("chat", other, os.getpid(), time.time() + 600)
    # This project has free chat slots of its own, but the host has none: its routed task waits.
    assert _route_ticks(p, d, monkeypatch, 1, chat_max=4) == [] and len(d._route_waits) == 1
    assert route.host_used("chat") == 1
    # The other project's run ends: this one takes the slot, and the other cannot take it back.
    route.host_release("chat", other)
    (prov, e), = _route_ticks(p, d, monkeypatch, chat_max=4)
    assert (prov, e["fallback"]) == ("chat", "none") and "waited_s" in e and route.host_used("chat") == 1
    assert not route.host_take("chat", other, os.getpid(), time.time() + 600)
    # This project's run ends: finish_run frees its own lease, and the other project gets the slot.
    (tid,) = [t["id"] for t in p.db.q("SELECT id FROM tasks WHERE status='running'")]
    _route_finish(p, d, tid, {"rc": 0})
    assert route.host_used("chat") == 0 and route.host_take("chat", other, os.getpid(), time.time() + 600)
    # The limit is account-wide: route.host_max in the account settings, 0 for none.
    monkeypatch.delenv(route.HOST_ENV)
    assert route.host_limit() == route.HOST_MAX
    project.set_account_setting("route.host_max", "0")
    assert route.host_limit() == 0 and not route.host_full("chat")


def test_a_stale_routed_slot_lease_is_dropped_and_a_bad_lease_file_never_holds_runs(env, monkeypatch):
    import subprocess
    from ttp import route, runner
    monkeypatch.setenv(route.HOST_ENV, "1")
    now = time.time()
    gone = subprocess.Popen(["true"])
    gone.wait()
    path = route._host_file("chat")
    path.parent.mkdir(parents=True, exist_ok=True)
    stale = {"crashed": {"pid": gone.pid, "start": "", "until": now + 600},   # its process is gone
             "expired": {"pid": os.getpid(), "start": runner.proc_start(os.getpid()), "until": now - 1},
             "reused": {"pid": os.getpid(), "start": "not-this-process", "until": now + 600},   # pid reused
             "junk": "x"}
    for key, lease in stale.items():
        path.write_text(json.dumps({key: lease}))
        assert route.host_used("chat", now) == 0, key
        assert route.host_take("chat", "next", os.getpid(), now + 600, now), key
        assert set(json.loads(path.read_text())) == {"next"}, key
        route.host_release("chat", "next")
    assert route.host_take("chat", "a", os.getpid(), now + 600, now)
    assert not route.host_take("chat", "b", os.getpid(), now + 600, now)   # a live holder keeps the slot
    assert route.host_take("chat", "a", os.getpid(), now + 600, now)   # its own lease: kept, not doubled
    path.write_text("{not json")   # unreadable: no lease stands
    assert route.host_used("chat", now) == 0 and route.host_take("chat", "b", os.getpid(), now + 600, now)


def test_status_counts_routed_slot_waits_and_busy_wait_expired(env):
    from ttp import route
    p = make(env)
    now = time.time()
    for prov, e in (("chat", {"fallback": "none", "waited_s": 12.0}), ("chat", {"fallback": "none"}),
                    ("claude", {"fallback": "busy_wait_expired", "waited_s": 90.0})):
        p.db.x("INSERT INTO runs(role,provider,started,ended,status,note) VALUES('worker',?,?,?,'ok',?)",
               (prov, now - 60, now - 30, json.dumps({"route": {"tier": "light", "to": "chat", **e}})))
    assert route.phrase(p.db, now) == "routed 24h: 2 runs to chat, 1 fell back (busy_wait_expired 1), 1 after a slot wait"


def test_a_routed_start_is_not_held_by_full_core_slots(env, monkeypatch):
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    assert _route_slots(p, d, monkeypatch, 3, chat_max=2, core_running=1) == [("chat", "none")] * 2


def test_a_closed_or_held_chat_gate_sends_routed_work_to_the_core_gate(env, monkeypatch):
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    core = d.cfg.get("core_provider", "claude")
    assert _route_slots(p, d, monkeypatch, 2, chat_open=False) == [(core, "busy")]
    p.db.x("UPDATE tasks SET status='done'")
    # Chat full and core full: nothing starts.
    assert _route_slots(p, d, monkeypatch, 2, chat_max=0, core_running=1, tag="full") == []
    p.db.x("UPDATE tasks SET status='done'")
    p.db.x("UPDATE runs SET status='done'")
    # Its API host does not resolve: the core provider takes it, reason down.
    monkeypatch.setattr(d, "net_held", lambda prov: prov == "chat")
    assert _route_slots(p, d, monkeypatch, 1, tag="net") == [(core, "down")]
    monkeypatch.setattr(d, "net_held", lambda prov: False)
    p.db.x("UPDATE tasks SET status='done'")
    # A rate-limit pause on chat: no routed start there.
    p.db.set_kv("limited:chat", {"until": time.time() + 600, "note": "rate limited"})
    assert _route_slots(p, d, monkeypatch, 1, tag="paused") == [(core, "busy")]


def test_a_start_whose_tier_leaves_the_route_rechecks_the_core_slots(env, monkeypatch):
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    core = d.cfg.get("core_provider", "claude")
    # Its slot was checked on chat, but the pick raises it to an unrouted tier: it needs a core slot.
    monkeypatch.setattr(d, "_pick_effort", lambda task, prov: {"tier": "standard", "by": "jev"})
    assert _route_slots(p, d, monkeypatch, 2, chat_max=2, core_running=1) == []
    p.db.x("UPDATE tasks SET status='done'")
    p.db.x("UPDATE runs SET status='done'")
    assert _route_slots(p, d, monkeypatch, 2, chat_max=2, tag="free") == [(core, None)]


def _route_finish(p, d, tid, exit_info, provider="chat", result=None, reply=None, earlier=None, is_error=False,
                  routed=None):
    """`reply`: the run's final reply text (its output.jsonl result line, an error one with `is_error`);
    `earlier`: an earlier turn's text; `routed`: the run's route entry (default: light on _RT_MODEL)."""
    p.db.update_task(tid, status="running")
    note = {"route": routed or {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "none"}}
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                 "VALUES(?,'worker',?,?,?,'running',?,?)",
                 (tid, provider, note["route"]["model"], time.time() - 30, d.boot, json.dumps(note)))
    rd = p.runs / str(rid)
    rd.mkdir(parents=True)
    if result is not None:
        (rd / "result.json").write_text(result if isinstance(result, str) else json.dumps(result))
    if reply is not None:
        turn = lambda text: {"type": "assistant", "message": {"id": f"m{len(text)}", "content": [{"type": "text", "text": text}]}}
        lines = [turn(earlier)] if earlier is not None else []
        lines += [turn(reply), {"type": "result", "subtype": "success", "is_error": is_error, "total_cost_usd": 0.0,
                                "usage": {}, "result": reply, "session_id": "s-1"}]
        (rd / "output.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
    d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                 {"rc": 1, "started": time.time() - 30, "ended": time.time(), **exit_info})
    return p.db.one("SELECT * FROM runs WHERE id=?", (rid,)), p.db.task(tid)


@pytest.mark.parametrize("fault", ["down", "error", "rate_limit"])
def test_a_routed_run_on_an_endpoint_fault_falls_back_to_the_core_provider(env, monkeypatch, fault):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p, route_cooldown_s=600)
    # The run books unpriced (zero, the audit's unpriced bucket): its price row is unusable, so the
    # shipped default rate prices nothing here.
    p.set_config("pricing", {"chat": {"default": "not a row"}})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid, {"bridge": {"last_fault": fault, "faults": {fault: 2}}})
    assert run["status"] == "fallback", run["status"]
    assert task["status"] == "queued" and int(task["attempts"] or 0) == 0 and task["tier"] == "light"
    e = route.of(run["note"])
    assert e["fallback"] == fault and e["wall_s"] >= 29 and e["priced"] is False and not run["cost_usd"]
    assert route.cooling(p.db, "chat", time.time()) == fault
    assert route.cooling(p.db, "chat", time.time() + 601) == ""
    # The retry starts on the core provider at the same tier, its note naming why.
    p.db.update_task(tid, status="done")
    prov, tier, note = _route_dispatch(p, d, monkeypatch, title="next")
    assert (prov, tier) == (d.cfg.get("core_provider", "claude"), "light") and note[route.KEY]["fallback"] == fault
    # Once the cool-down ends the tier routes again.
    p.db.set_kv(route.COOL + "chat", {"until": time.time() - 1, "reason": fault})
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="after")
    assert prov == "chat" and note[route.KEY]["fallback"] == "none"
    assert route.phrase(p.db) == f"routed 24h: 1 run to chat, 1 fell back ({fault} 1)"


# The endpoint's 429 once its hourly token quota is used up (code quota_exceeded, resets_at its window's end).
_QUOTA_BODY = {"error": {"code": "quota_exceeded", "message": "Quota exceeded for llm_tokens (hourly limit: 100000000)",
                         "quota": {"limit": 100000000, "resets_at": "2026-11-25T09:00:00Z", "resource_type": "llm_tokens",
                                   "used": 105832148}}}
_QUOTA_END = 1795597200.0   # its resets_at


def test_a_quota_429_ends_the_chat_run_at_once_for_a_provider_fallback(tmp_path, mock_chat):
    from ttp.chatbridge import quota_until
    body = json.dumps(_QUOTA_BODY)
    # Its window's end is the body's resets_at, also in a cut-off body; the next full hour when it names
    # none; a capacity 429 is no quota.
    assert quota_until(body) == quota_until(body[:body.index("resets_at") + 40]) == _QUOTA_END
    assert quota_until('{"error": {"code": "quota_exceeded"}}', now=7200.5) == 10800
    assert quota_until('{"error": {"code": "rate_limit_exceeded", "message": "at capacity"}}') is None
    run_dir, _, run_env = _chat_run(tmp_path, mock_chat(*[(429, _QUOTA_BODY)] * 6))
    subprocess.run([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env,
                   timeout=_load_scaled(120))
    info = json.loads((run_dir / "exit.json").read_text())
    # The 429 goes to the agent at once (no capacity waits); an agent that keeps calling is stopped by
    # the runner (stopped: quota). Either way the daemon ends it as a quota fallback from the window.
    assert info["stopped"] in ("quota", None) and info["bridge"]["quota_until"] == _QUOTA_END, info
    assert info["bridge"]["upstream"]["code"] == "quota_exceeded" and info["bridge"]["faults"] == {"rate_limit": 1}
    assert info["ended"] - info["started"] < 30, "it ends at once, not after its retries or time limit"


def test_a_run_that_started_on_glm_and_stopped_on_quota_records_the_midrun_cause(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, _ = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "faults": {"rate_limit": 3}, "quota_until": time.time() + 2400}})
    e = route.of(run["note"])
    assert e["fallback"] == "quota" and e["capacity_cause"] == "midrun_refusal", e


def test_a_quota_stopped_routed_run_falls_back_and_chat_takes_no_new_run_until_the_window_resets(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    core = d.cfg.get("core_provider", "claude")
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 2400
    run, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {
        "last_fault": "rate_limit", "faults": {"rate_limit": 3}, "quota_until": end,
        "upstream": {"status": 429, "code": "quota_exceeded"}}})
    # A free end: requeued at its tier with no attempt spent; its line names the quota and its end.
    assert run["status"] == "limit" and task["status"] == "queued" and int(task["attempts"] or 0) == 0
    e = route.of(run["note"])
    assert e["fallback"] == "quota" and e["cause"].startswith("token quota used up until "), e
    line = route.fallback_line(run["id"], e)
    assert f"fell back: quota (HTTP 429 quota_exceeded; {e['cause']})" in line, line
    assert json.loads(task["result"])["summary"] == line
    # The provider's limit pause holds chat to the window's end: status and the web app show it.
    assert p.db.kv("limited:chat") == {"until": end, "note": e["cause"]}
    d.update_gates()
    assert not d.gates["chat"].allow_new_work and f"provider limit: {e['cause']}" in d.gates["chat"].reasons
    # While it holds, the routed tier starts on the core provider: its cool-down first, then the pause...
    p.db.update_task(tid, status="done")
    prov, tier, note = _route_dispatch(p, d, monkeypatch, title="held")
    assert (prov, tier, note[route.KEY]["fallback"]) == (core, "light", "quota")
    p.db.set_kv(route.COOL + "chat", {"until": time.time() - 1, "reason": "quota"})
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="still held")
    assert prov == core and note[route.KEY]["fallback"] in ("busy", "quota")   # the pause, or the model's own hold
    # ... and the tier routes to chat again once the window resets.
    p.db.set_kv("limited:chat", {"until": time.time() - 1, "note": e["cause"]})
    monkeypatch.setattr(time, "time", lambda real=time.time: real() + 2500)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="after")
    assert prov == "chat" and note[route.KEY]["fallback"] == "none"


def test_a_run_that_handed_off_before_the_quota_stop_keeps_its_work_and_still_pauses_chat(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    end = time.time() + 600
    run, task = _route_finish(p, d, tid, {"stopped": "quota", "bridge": {"last_fault": "rate_limit", "quota_until": end}},
                              result={"status": "done", "summary": "built"})
    assert run["status"] == "ok" and task["status"] == "done" and route.of(run["note"])["fallback"] == "none"
    assert p.db.kv("limited:chat")["until"] == end


def test_a_chat_quota_pause_moves_a_preference_pin_at_once_and_a_required_pin_waits_for_the_reset(env):
    from ttp.daemon import Daemon
    p = make(env)
    _chat_config(p)
    d = Daemon(p.base)
    pref = p.db.add_task("preferred", "x", kind="work", tier="standard", provider="chat", model=CHAT_MODELS[0])
    req = p.db.add_task("required", "y", kind="work", tier="standard", provider="chat", model=CHAT_MODELS[1],
                        labels=["pin:required"])
    p.db.set_kv("limited:chat", {"until": time.time() + 1800, "note": "token quota used up until 01:00"})
    d.update_gates()
    d.failover_pinned()
    assert p.db.task(pref)["provider"] == d.cfg.get("core_provider", "claude")
    assert (p.db.task(req)["provider"], p.db.task(req)["status"]) == ("chat", "queued")
    assert not d.gates["chat"].allow_new_work, "it starts nothing on chat until the window resets"
    p.db.set_kv("limited:chat", {"until": time.time() - 1, "note": "token quota used up until 01:00"})
    d.update_gates()
    assert d.gates["chat"].allow_new_work and p.db.task(req)["provider"] == "chat"


def test_chatbridge_stats_keep_the_scrubbed_upstream_status_and_error_code(mock_chat):
    from ttp.chatbridge import Bridge, upstream_of
    hi = {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    gone = {"error": {"message": f"The model 'old-model' does not exist at https://example.invalid/v1 ({_CB_KEY})",
                      "type": "invalid_request_error", "code": "model_not_found"}}
    up = mock_chat((404, gone), (500, {"error": {"message": "boom"}}),
                   (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}))
    with Bridge(up.url, _CB_KEY, "m") as b:
        _post(b, hi)
        st404 = b.stats()
        _post(b, hi)
        st500 = b.stats()
        _post(b, hi)
        ok = b.stats()
    # A missing model is model_missing (#5194), a 5xx an error; each keeps its upstream status and code.
    assert (st404["last_fault"], st500["last_fault"]) == ("model_missing", "error")
    assert st404["upstream"] == {"status": 404, "code": "model_not_found"}
    assert st500["upstream"] == {"status": 500}
    assert "upstream" not in ok and ok["last_fault"] == ""   # a good answer clears it
    for st in (st404, st500):
        assert _CB_KEY not in json.dumps(st) and "example.invalid" not in json.dumps(st) and "old-model" not in json.dumps(st)
    # Only a plain code word is kept: a key, a token, a URL, a host or free text in the code is dropped
    # (the type stands in when it is one), and no answer has no upstream record.
    for bad in (_CB_KEY, "tok_9f8e7d6c5b4a3921", "https://example.invalid/v1", "api.example.invalid",
                "host:8443", "model not found here", "a" * 60, 404, None, ["model_not_found"]):
        got = upstream_of(404, {"error": {"code": bad, "type": "not_found_error"}}, _CB_KEY)
        assert got == {"status": 404, "code": "not_found_error"}, (bad, got)
        assert upstream_of(404, json.dumps({"error": {"code": bad}}), _CB_KEY) == {"status": 404}, bad
    assert upstream_of(404, "<html>not found</html>") == {"status": 404}
    assert upstream_of(0, json.dumps(gone)) == {}
    assert upstream_of(404, {"error": {"code": "secretword"}}, "secretword") == {"status": 404}
    # An error in a stream chunk keeps its own code; a dead endpoint keeps none.
    up = mock_chat((200, [{"choices": [{"delta": {"content": "par"}}]},
                          {"error": {"message": "slow down", "code": 429, "type": "rate_limit_exceeded"}}]))
    with Bridge(up.url, _CB_KEY, "m") as b:
        _post(b, {**hi, "stream": True})
        assert b.stats()["upstream"] == {"status": 429, "code": "rate_limit_exceeded"}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{s.getsockname()[1]}/v1"
    with Bridge(dead, _CB_KEY, "m") as b:
        _post(b, hi)
        assert b.stats()["last_fault"] == "down" and "upstream" not in b.stats()


def test_a_routed_run_that_fell_back_is_one_route_line_in_the_feed_not_a_failed_run(env, monkeypatch):
    from ttp import coordinator as coord
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    said = "There's an issue with the selected model (placeholder-model). It may not exist or you may not have access to it."
    bridge = {"last_fault": "error", "faults": {"error": 1}, "upstream": {"status": 404, "code": "model_not_found"}}
    run, task = _route_finish(p, d, tid, {"bridge": bridge}, reply=said, is_error=True)
    assert run["status"] == "fallback" and task["status"] == "queued" and int(task["attempts"] or 0) == 0
    e = route.of(run["note"])
    assert e["fallback"] == "error" and e["upstream"] == {"status": 404, "code": "model_not_found"}
    summary = json.loads(task["result"])["summary"]
    assert summary == (f"routed run {run['id']} on chat ({_RT_MODEL}) fell back: error (HTTP 404 model_not_found); "
                       "requeued at light on the core provider, no attempt spent"), summary
    ev = p.db.q("SELECT kind, text FROM events WHERE task=?", (tid,))
    assert ev and all("issue with the selected model" not in x["text"] for x in ev), ev
    assert any("fell back: error (HTTP 404 model_not_found)" in x["text"] for x in ev), ev
    digest = coord.digest(p, {}, [x["id"] for x in p.db.q("SELECT id FROM events")], [])
    assert "issue with the selected model" not in digest
    assert sum(1 for line in digest.splitlines() if f"routed run {run['id']} on chat" in line) >= 1
    # A bad upstream record in the exit info is dropped, not copied; a run's own fallback shows the
    # daemon's cause, never its error text; the core provider's run then is the outcome that counts.
    tid2 = p.db.add_task("build2", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    bad = {"last_fault": "error", "upstream": {"status": "404", "code": f"https://example.invalid/{_CB_KEY}"}}
    run2, _ = _route_finish(p, d, tid2, {"bridge": bad})
    assert "upstream" not in route.of(run2["note"])
    assert route.upstream_entry({"upstream": {"status": 404, "code": "a/b"}}) == {"status": 404}
    tid3 = p.db.add_task("build3", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run3, task3 = _route_finish(p, d, tid3, {"bridge": {"last_fault": "", "faults": {}}}, reply=said, is_error=True)
    e3 = route.of(run3["note"])
    assert run3["status"] == "fallback" and e3["fallback"] == "failed", e3
    s3 = json.loads(task3["result"])["summary"]
    assert s3.startswith(f"routed run {run3['id']} on chat ({_RT_MODEL}) fell back: failed;") and "issue" not in s3, s3
    p.db.update_task(tid, status="running")
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) VALUES(?,'worker',?,?,?,'running',?,?)",
                 (tid, d.cfg.get("core_provider", "claude"), "core", time.time() - 10, d.boot,
                  json.dumps({"route": {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "error"}})))
    rd = p.runs / str(rid)
    rd.mkdir(parents=True)
    (rd / "result.json").write_text(json.dumps({"status": "failed", "summary": "the build broke"}))
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
    d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)), {"rc": 0, "started": time.time() - 10, "ended": time.time()})
    assert json.loads(p.db.task(tid)["result"])["summary"] == "the build broke"


def test_chatbridge_a_404_for_a_missing_model_is_model_missing(mock_chat):
    """#5194: a withdrawn model's 404 was a plain `error`; its wording, or /models leaving it out, names it."""
    from ttp.chatbridge import Bridge, fault_of
    for detail in ("The model `example-org/model-a` does not exist.", '{"error": {"code": "model_not_found"}}',
                   "Unknown model: example-org/model-a", "model example-org/model-a is not available"):
        assert fault_of(404, detail) == "model_missing", detail
    for status, detail in ((404, "Not Found"), (404, ""), (500, "model does not exist"), (400, "unknown model")):
        assert fault_of(status, detail) != "model_missing", (status, detail)
    hi = {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    # A bare 404: the bridge asks /models once; a list without the model makes it model_missing.
    up = mock_chat((404, {"error": {"message": "Not Found"}}), (404, {"error": {"message": "Not Found"}}))
    up.models = ["example-org/model-b"]
    with Bridge(up.url, _CB_KEY, "example-org/model-a") as b:
        _post(b, hi)
        _post(b, hi)
        assert b.stats()["last_fault"] == "model_missing" and b.stats()["faults"] == {"model_missing": 2}
    assert [s["path"] for s in up.seen].count("/v1/models") == 1
    # Listed, or no list to read: it stays a plain error (the endpoint may be misrouted, not the model gone).
    for models in (["example-org/model-a"], None):
        up = mock_chat((404, {"error": {"message": "Not Found"}}))
        up.models = models
        with Bridge(up.url, _CB_KEY, "example-org/model-a") as b:
            _post(b, hi)
            assert b.stats()["last_fault"] == "error", models


def _model_missing_run(p, d, monkeypatch, mock_chat):
    """One routed light run against a fake endpoint that 404s the configured model: its bridge stats."""
    from ttp.chatbridge import Bridge
    up = mock_chat((404, {"error": {"message": f"The model `{_RT_MODEL}` does not exist."}}))
    with Bridge(up.url, _CB_KEY, _RT_MODEL) as b:
        _post(b, {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
        return b.stats()


def test_a_routed_tier_whose_model_is_gone_falls_back_once_then_holds(env, monkeypatch, mock_chat):
    """#5194: every routed start re-hit the withdrawn model after each 900 s cool-down, with no alert."""
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": _RT_URL, "route_cooldown_s": 600, "tiers": {
        "light": {"model": _RT_MODEL, "route": True}, "standard": {"model": "example-org/model-b", "route": True}}})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    alerts = []
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, text, severity)))
    stats = _model_missing_run(p, d, monkeypatch, mock_chat)
    assert stats["last_fault"] == "model_missing"
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid, {"bridge": stats})
    assert run["status"] == "fallback" and route.of(run["note"])["fallback"] == "model_missing"
    assert task["status"] == "queued" and int(task["attempts"] or 0) == 0
    assert route.cooling(p.db, "chat", time.time()) == ""   # the endpoint is fine: no provider-wide cool-down
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL and route.held(p.db, d.cfg, "standard") == ""
    assert len(alerts) == 1 and alerts[0][2] == "normal"
    key, text, _ = alerts[0]
    assert "light" in text and _RT_MODEL in text and "chat" in text and _RT_URL not in text and "http" not in text
    # A second run already in flight hits it too: no second notice.
    tid2 = p.db.add_task("build2", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid2, {"bridge": stats})
    assert len(alerts) == 1
    # No further routed starts for the held tier, past any cool-down; the other routed tier is untouched.
    p.db.update_task(tid, status="done")
    p.db.update_task(tid2, status="done")
    for title in ("next", "later"):
        prov, tier, note = _route_dispatch(p, d, monkeypatch, title=title)
        assert (prov, tier) == (d.cfg.get("core_provider", "claude"), "light") and note[route.KEY]["fallback"] == "model_missing"
    assert d._route({"id": None, "kind": "work"}, "standard", None, time.time())["fallback"] == "none"
    # ttp status shows the hold.
    lines = route.model_lines(p.db, d.cfg, p.state, time.time(), lambda ts: "now")
    assert any(l.startswith("routing: light held since now: chat does not serve " + _RT_MODEL) for l in lines), lines


def test_a_routed_run_refused_its_model_by_claude_code_holds_the_tier_with_one_notice(env, monkeypatch):
    """Note 6f381cadcd4517c0: '[claude-code:unrecognized_model] {"model": ...}' with bridge fault `error`
    only cooled the endpoint 900 s, so every light run re-hit it; it is model_missing, held, one notice."""
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p, route_cooldown_s=600)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    alerts = []
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, severity)))
    refused = '[claude-code:unrecognized_model] {"model":"%s"}' % _RT_MODEL
    for n, last_fault in enumerate(("error", "", "error")):
        tid = p.db.add_task(f"build{n}", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
        p.db.update_task(tid, status="running")
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                     "VALUES(?,'worker','chat',?,?,'running',?,?)", (tid, _RT_MODEL, time.time() - 30, d.boot,
                     json.dumps({"route": {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "none"}})))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        (rd / "output.jsonl").write_text(json.dumps({"type": "result", "subtype": "error_during_execution",
                                                     "is_error": True, "total_cost_usd": 0.0, "usage": {},
                                                     "result": refused, "session_id": "s-1"}) + "\n")
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": 1, "started": time.time() - 30, "ended": time.time(), "bridge": {"last_fault": last_fault}})
        run = p.db.one("SELECT * FROM runs WHERE id=?", (rid,))
        assert run["status"] == "fallback" and route.of(run["note"])["fallback"] == "model_missing", (n, run["note"])
        p.db.update_task(tid, status="done")
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL and route.cooling(p.db, "chat", time.time()) == ""
    assert alerts == [("route-model-missing:chat|" + _RT_MODEL, "normal")]
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="next")
    assert prov == d.cfg.get("core_provider", "claude") and note[route.KEY]["fallback"] == "model_missing"
    # Other run errors stay as they were: a bridge error cools, a clean bridge leaves no endpoint fault.
    assert route.fell_back("failed", {"bridge": {"last_fault": "error"}}, "error_during_execution: boom") == "error"
    assert route.fell_back("failed", {"bridge": {"last_fault": "down"}}, refused) == "down"
    assert route.fell_back("ok", {"bridge": {"last_fault": "error"}}, refused) == ""
    assert route.fell_back("failed", {}, "the worker read about unrecognized models") == ""


def test_missing_rule_models_hold_apart_and_name_their_rule(env, monkeypatch):
    """A held model a providers.chat.routes rule set names that rule in the status line and
    the alert (a tier's own model keeps its wording), and two missing rule models on one tier hold
    together, one alert each, instead of each new hold replacing the other."""
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    rules = [{"kinds": ["code"], "tiers": ["standard"], "model": "rule-model-a"},
             {"kinds": ["work"], "tiers": ["standard"], "model": "rule-model-b"}]
    _route_config(p, routes=rules)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    alerts = []
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, text)))

    def refuse(tier, model, rule):
        tid = p.db.add_task(f"{model}-{len(alerts)}", "", kind="work", tier=tier, priority=3, budget_usd=8.0, labels=[])
        p.db.update_task(tid, status="running")
        entry = {"tier": tier, "to": "chat", "model": model, "fallback": "none", **({"rule": rule} if rule is not None else {})}
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                     "VALUES(?,'worker','chat',?,?,'running',?,?)", (tid, model, time.time() - 30, d.boot,
                     json.dumps({"route": entry})))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        (rd / "output.jsonl").write_text(json.dumps({"type": "result", "subtype": "error_during_execution",
                                                     "is_error": True, "total_cost_usd": 0.0, "usage": {}, "session_id": "s",
                                                     "result": '[claude-code:unrecognized_model] {"model":"%s"}' % model}) + "\n")
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": 1, "started": time.time() - 30, "ended": time.time(), "bridge": {"last_fault": "error"}})
        p.db.update_task(tid, status="done")

    for _ in range(2):   # both rule models refused, twice over: each holds once, neither replaces the other
        refuse("standard", "rule-model-a", 0)
        refuse("standard", "rule-model-b", 1)
    refuse("light", _RT_MODEL, None)
    assert [k for k, _ in alerts] == ["route-model-missing:chat|rule-model-a",
                                      "route-model-missing:chat|rule-model-b",
                                      "route-model-missing:chat|" + _RT_MODEL], alerts
    assert sorted(route.holds(p.db)) == ["light|" + _RT_MODEL, "standard|rule-model-a", "standard|rule-model-b"]
    for m in ("rule-model-a", "rule-model-b"):
        assert route.held(p.db, d.cfg, "standard", m) == m
    a, b, own = (t for _, t in alerts)
    assert "(providers.chat.routes[0].model)" in a and "or providers.chat.routes[0].model is changed" in a, a
    assert "(providers.chat.routes[1].model)" in b and "tiers.standard" not in b, b
    assert f"(providers.chat.tiers.light.model). Light runs now start on the core provider" in own
    assert "or the tier's model is changed" in own and "routes[" not in own, own
    lines = route.model_lines(p.db, d.cfg, p.state, time.time(), lambda ts: "now")
    assert ("routing: standard held since now: chat does not serve rule-model-a; runs start on the core provider "
            "until providers.chat.routes[0].model changes or the endpoint lists it (checked every 30 seconds)") in lines, lines
    assert any("serve rule-model-b;" in l and "until providers.chat.routes[1].model changes" in l for l in lines), lines
    assert (f"routing: light held since now: chat does not serve {_RT_MODEL}; runs start on the core provider "
            "until providers.chat.tiers.light.model changes or the endpoint lists it (checked every 30 seconds)") in lines, lines
    # A model set by both the tier and a rule names both; changing one rule's model ends only its hold.
    assert route.sources(d.cfg, "light", _RT_MODEL) == ["providers.chat.tiers.light.model"]
    p.set_config("providers.chat.routes", [rules[0], {**rules[1], "model": "rule-model-c"},
                                           {"tiers": ["light"], "model": _RT_MODEL}])
    d._load_config()
    assert route.sources(d.cfg, "light", _RT_MODEL) == ["providers.chat.tiers.light.model", "providers.chat.routes[2].model"]
    assert [(t, m) for t, m, _ in route.release(p.db, d.cfg, {}, time.time())] == [("standard", "rule-model-b")]
    assert route.held(p.db, d.cfg, "standard", "rule-model-a") == "rule-model-a" and not route.held(p.db, d.cfg, "standard", "rule-model-b")


def test_a_per_tier_missing_hold_record_is_still_read_and_moves_to_its_model_key(env):
    """The per-tier key (route.MISSING + tier) from before holds were per model is still read, and a
    re-hold of its model moves it to MISSING + tier + '|' + model without a new notice."""
    from ttp import route
    p = make(env)
    _route_config(p)
    cfg = p.config()
    p.db.set_kv(route.MISSING + "light", {"model": _RT_MODEL, "since": time.time() - 60})
    assert route.held(p.db, cfg, "light") == _RT_MODEL == route.held(p.db, cfg, "light", _RT_MODEL)
    assert route.held(p.db, cfg, "light", "other-model") == ""
    assert not route.hold(p.db, "light", _RT_MODEL, 7, time.time())
    assert p.db.kv(route.MISSING + "light") is None and p.db.kv(route.MISSING + "light|" + _RT_MODEL)["model"] == _RT_MODEL
    assert route.held(p.db, cfg, "light") == _RT_MODEL


def test_a_refused_model_the_endpoint_still_lists_retries_hourly_with_one_notice(env, monkeypatch, mock_chat):
    """Review #5307: a hold made while /models still lists the model ended at the next hourly check, the
    next routed run was refused again and a new notice went out every hour. One notice per tier and
    model; the tier still tries one routed run per hourly check."""
    from ttp import endpoint, project, route
    from ttp.daemon import Daemon
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "models-home")
    up = mock_chat()
    up.models = [_RT_MODEL]
    endpoint.save("placeholder", up.url, _CB_KEY, True, "HTTP 200")
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": up.url,
                                    "tiers": {"light": {"model": _RT_MODEL, "route": True}}})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    alerts = []
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, severity)))
    monkeypatch.delenv("TTP_TEST_NO_MODELS_PROBE", raising=False)
    refused = '[claude-code:unrecognized_model] {"model":"%s"}' % _RT_MODEL

    def refused_run(n):
        tid = p.db.add_task(f"build{n}", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
        p.db.update_task(tid, status="running")
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                     "VALUES(?,'worker','chat',?,?,'running',?,?)", (tid, _RT_MODEL, time.time() - 30, d.boot,
                     json.dumps({"route": {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "none"}})))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        (rd / "output.jsonl").write_text(json.dumps({"type": "result", "subtype": "error_during_execution",
                                                     "is_error": True, "total_cost_usd": 0.0, "usage": {},
                                                     "result": refused, "session_id": "s-1"}) + "\n")
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": 1, "started": time.time() - 30, "ended": time.time(), "bridge": {"last_fault": "error"}})
        p.db.update_task(tid, status="done")

    def hourly_check():
        rec = route.read_served(p.state).get("chat")
        if rec:   # the last check was an hour ago
            (p.state / route.MODELS_FILE).write_text(json.dumps({"chat": {**rec, "checked": time.time() - route.MODELS_EVERY_S}}))
            _age_shared(p, route.MODELS_EVERY_S)
        d._models_tried = 0.0
        d.check_route_models()
        if d._models_probe:
            d._models_probe.join(10)
        time.sleep(0.01)
        d.check_route_models()

    refused_run(0)
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL
    for n in (1, 2):
        hourly_check()
        assert _RT_MODEL in route.read_served(p.state)["chat"]["ids"]
        assert route.held(p.db, d.cfg, "light") == ""   # one routed run tries it again
        refused_run(n)
        assert route.held(p.db, d.cfg, "light") == _RT_MODEL
    assert alerts == [("route-model-missing:chat|" + _RT_MODEL, "normal")], alerts


def test_a_model_missing_notice_is_sent_once_until_a_check_lists_the_model_again(env, monkeypatch, mock_chat):
    """A missing model raised one notice per refused run while the endpoint was unreachable (a hold that
    ended without proof re-held as new). One notice per model until a /models check that left it out
    is followed by one that lists it; unreachable or empty checks prove nothing; the clear is said once."""
    from ttp import endpoint, project, route
    from ttp.daemon import Daemon
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "models-home")
    up = mock_chat()
    up.models = None   # unreachable from the start
    endpoint.save("placeholder", up.url, _CB_KEY, True, "HTTP 200")
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": up.url,
                                    "tiers": {"light": {"model": _RT_MODEL, "route": True}}})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    alerts = []
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, severity)))
    monkeypatch.delenv("TTP_TEST_NO_MODELS_PROBE", raising=False)
    refused = '[claude-code:unrecognized_model] {"model":"%s"}' % _RT_MODEL

    def refused_run(n):
        tid = p.db.add_task(f"build{n}", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
        p.db.update_task(tid, status="running")
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                     "VALUES(?,'worker','chat',?,?,'running',?,?)", (tid, _RT_MODEL, time.time() - 30, d.boot,
                     json.dumps({"route": {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "none"}})))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        (rd / "output.jsonl").write_text(json.dumps({"type": "result", "subtype": "error_during_execution",
                                                     "is_error": True, "total_cost_usd": 0.0, "usage": {},
                                                     "result": refused, "session_id": "s-1"}) + "\n")
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": 1, "started": time.time() - 30, "ended": time.time(), "bridge": {"last_fault": "error"}})
        p.db.update_task(tid, status="done")

    def check():
        rec = route.read_served(p.state).get("chat")
        if rec:   # the last check was a while ago
            (p.state / route.MODELS_FILE).write_text(json.dumps({"chat": {**rec, "checked": time.time() - route.MODELS_EVERY_S}}))
            _age_shared(p, route.MODELS_EVERY_S)
        d._models_tried = 0.0
        d.check_route_models()
        if d._models_probe:
            d._models_probe.join(10)
        time.sleep(0.01)
        d.check_route_models()

    check()   # an unreachable check alone: no notice, no hold
    assert not route.read_served(p.state).get("chat", {}).get("ok")
    assert alerts == [] and route.holds(p.db) == {}
    refused_run(0)
    for n in range(1, 6):   # unreachable checks and refused runs
        check()
        assert not route.read_served(p.state)["chat"]["ok"]
        if n == 3:   # a hold ended by its quiet retry: the next refusal holds again, unannounced
            h = route.holds(p.db)["light|" + _RT_MODEL]
            p.db.set_kv(route.MISSING + "light|" + _RT_MODEL, {**h, "retry": True, "at": 0})
            d.check_route_models()
            assert route.holds(p.db) == {}
        refused_run(n)
        assert route.held(p.db, d.cfg, "light") == _RT_MODEL
    up.models = []   # an empty list proves nothing either
    check()
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL
    up.models = ["example-org/model-b"]   # a good check leaves it out, then one lists it
    check()
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL
    up.models = ["example-org/model-b", _RT_MODEL]
    check()
    assert route.held(p.db, d.cfg, "light") == "" and route.holds(p.db) == {}
    check()
    assert alerts == [("route-model-missing:chat|" + _RT_MODEL, "normal"),
                      ("route-model-served:chat|" + _RT_MODEL, "low")], alerts


def test_a_routed_run_the_model_answers_clears_its_hold_and_notice(env):
    from ttp import route
    p = make(env)
    t0 = time.time()
    assert route.hold(p.db, "light", "m", 1, t0) and not route.hold(p.db, "standard", "m", 2, t0)
    assert not route.served_ok(p.db, "other") and route.holds(p.db)
    assert route.served_ok(p.db, "m") and route.holds(p.db) == {} and not route.served_ok(p.db, "m")
    assert route.hold(p.db, "light", "m", 3, t0 + 1)   # a new condition: a new notice


def test_a_model_missing_hold_on_a_glm_work_model_outside_the_chat_tiers_holds(env, monkeypatch):
    """A model routed only by route.glm_work (its tier not in providers.chat.tiers) was refused: the hold
    ended on the next tick ('the tier is no longer routed'), the same task was routed to the same model
    again and each refusal sent the user a new notice. The hold stays, the task falls back to core and
    one notice goes out per provider model."""
    from ttp import glmwork, route
    from ttp.daemon import Daemon
    gm = "example-org/glm-work-model"
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": _RT_URL})
    d = Daemon(p.base)
    d.cfg = {**d.cfg, "route": {**(d.cfg.get("route") or {}), "glm_work": {"on": True, "model": gm}}}
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    sent = lambda: [(r["ref"], r["text"]) for r in p.db.q(   # noqa: E731
        "SELECT ref, text FROM messages WHERE kind='alert' AND ref LIKE 'route-model-missing:%'")]
    refused = '[claude-code:unrecognized_model] {"model":"%s"}' % gm

    def refused_run(tid, tier="standard"):
        p.db.update_task(tid, status="running")
        rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                     "VALUES(?,'worker','chat',?,?,'running',?,?)", (tid, gm, time.time() - 30, d.boot, json.dumps(
                         {"route": {"tier": tier, "to": "chat", "model": gm, "rule": glmwork.KEY,
                                    "fallback": "none"}})))
        rd = p.runs / str(rid)
        rd.mkdir(parents=True)
        (rd / "output.jsonl").write_text(json.dumps({"type": "result", "subtype": "error_during_execution",
                                                     "is_error": True, "total_cost_usd": 0.0, "usage": {},
                                                     "result": refused, "session_id": "s-1"}) + "\n")
        p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
        d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                     {"rc": 1, "started": time.time() - 30, "ended": time.time(), "bridge": {"last_fault": "error"}})
        p.db.update_task(tid, status="queued")

    tasks = [p.db.add_task(f"work{n}", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
             for n in range(2)]
    refused_run(tasks[0])
    d.check_route_models()   # the next tick
    assert route.held(p.db, d.cfg, "standard", gm) == gm, "the hold ended on the next tick"
    again = d._route_entry(p.db.task(tasks[0]), "standard", "chat", gm, time.time(), glmwork.KEY, glm=True)
    assert again["fallback"] != "none", again   # the refused task goes to core, not to the same model
    other = d._route_entry(p.db.task(tasks[1]), "standard", "chat", gm, time.time(), glmwork.KEY, glm=True)
    assert other["fallback"] == "model_missing", other
    refused_run(tasks[1])   # a run already started on it is refused too
    route.write_served(p.state, "chat", True, "HTTP 200", [gm], time.time())   # yet /models lists it
    d.check_route_models()   # one routed run tries it again, never on a task it already failed
    assert route.held(p.db, d.cfg, "standard", gm) == ""
    for tid in tasks:
        again = d._route_entry(p.db.task(tid), "standard", "chat", gm, time.time(), glmwork.KEY, glm=True)
        assert again["fallback"] == "rerun", again
    fresh = p.db.add_task("work2", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
    assert d._route_entry(p.db.task(fresh), "standard", "chat", gm, time.time(), glmwork.KEY, glm=True)["fallback"] == "none"
    refused_run(fresh)
    assert route.held(p.db, d.cfg, "standard", gm) == gm
    light = p.db.add_task("work3", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    refused_run(light, "light")   # another tier the route sends to it
    glm = d.cfg["route"]["glm_work"]
    d.cfg["route"]["glm_work"] = {**glm, "on": False}
    d.check_route_models()
    assert route.holds(p.db) == {}, "the route no longer sends runs to it"
    d.cfg["route"]["glm_work"] = glm
    again = p.db.add_task("work4", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
    refused_run(again)
    got = sent()
    assert [k for k, _ in got] == ["route-model-missing:chat|" + gm], "one notice per provider model"
    assert "route.glm_work.model" in got[0][1] and "tiers.standard" not in got[0][1], got


def test_a_model_missing_hold_ends_when_the_endpoint_lists_it_or_the_config_changes(env, monkeypatch, mock_chat):
    from ttp import endpoint, project, route
    from ttp.daemon import Daemon
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "models-home")
    up = mock_chat()
    up.models = ["example-org/model-b"]
    endpoint.save("placeholder", up.url, _CB_KEY, True, "HTTP 200")
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": up.url,
                                    "tiers": {"light": {"model": _RT_MODEL, "route": True}}})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "alert", lambda *a, **k: None)
    monkeypatch.delenv("TTP_TEST_NO_MODELS_PROBE", raising=False)
    t0 = time.time()
    assert route.hold(p.db, "light", _RT_MODEL, 1, t0 - 10) and not route.hold(p.db, "light", _RT_MODEL, 2, t0)

    def check():
        d._models_tried = 0.0
        d.check_route_models()
        if d._models_probe:
            d._models_probe.join(10)
        d.check_route_models()   # the next tick reads what the probe wrote

    # The model-free check records ids only, and the hold stays while the model is not listed.
    check()
    rec = route.read_served(p.state)["chat"]
    assert rec["ok"] and rec["ids"] == ["example-org/model-b"] and rec["checked"] >= t0
    raw = (p.state / route.MODELS_FILE).read_text()
    assert _CB_KEY not in raw and up.url not in raw and "127.0.0.1" not in raw
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL
    assert route._routed(d.cfg, None) == "placeholder"
    lines = route.model_lines(p.db, d.cfg, p.state, time.time(), lambda ts: "now")
    assert "routing: chat served 1 model at now: example-org/model-b" in lines, lines
    # Listed again at the next hourly check: the hold ends and the tier routes again.
    up.models = ["example-org/model-b", _RT_MODEL]
    (p.state / route.MODELS_FILE).write_text(json.dumps({"chat": {**rec, "checked": time.time() - route.MODELS_EVERY_S}}))
    _age_shared(p, route.MODELS_EVERY_S)
    assert route.held(p.db, d.cfg, "light")
    check()
    assert route.held(p.db, d.cfg, "light") == "" and route.holds(p.db) == {}
    assert d._route({"id": None, "kind": "work"}, "light", None, time.time())["fallback"] == "none"
    # A config change ends a hold too, with no check at all.
    monkeypatch.setenv("TTP_TEST_NO_MODELS_PROBE", "1")
    route.hold(p.db, "light", _RT_MODEL, 3, time.time() + 5)   # after the last listing: that does not end it
    d.check_route_models()
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL
    p.set_config("providers.chat.tiers.light.model", "example-org/model-b")
    d._load_config()
    assert route.held(p.db, d.cfg, "light") == ""   # read as no hold at once
    d.check_route_models()
    assert route.holds(p.db) == {}
    # A failed check keeps the last ids, marked failed, and names no URL.
    up.models = None
    route.refresh_served(p.state, "placeholder")
    rec = route.read_served(p.state)["chat"]
    assert not rec["ok"] and rec["ids"] == ["example-org/model-b", _RT_MODEL] and up.url not in json.dumps(rec)


def _age_shared(p, seconds):
    """Move the host's shared served list of the project's endpoint (served.py) `seconds` into the past."""
    from ttp import served
    eid = served.link(p.state, "chat")
    if rec := served.read(eid):
        (served.home() / f"{eid}.json").write_text(json.dumps({**rec, "checked": float(rec["checked"]) - seconds}))


def _ranked(p, d, monkeypatch, ids, ranking=("rank-a", "rank-b")):
    """A routed light tier with a model ranking, the endpoint's last /models check listing `ids`."""
    from ttp import route
    _route_config(p, model_ranking=list(ranking))
    d._load_config()
    route.write_served(p.state, "chat", True, "HTTP 200", list(ids), time.time())
    alerts = []
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, text, severity)))
    return alerts


def test_a_routed_tier_whose_model_is_down_runs_the_top_ranked_served_model(env, monkeypatch, mock_chat):
    """User's rule: if a model goes down, use the smartest model still served, by the project's ranking."""
    from ttp import modelpick, modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-b", "rank-a", _RT_MODEL])
    # Up: the tier's own model, nothing ranked.
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="up")
    assert prov == "chat" and note[route.KEY]["model"] == _RT_MODEL and modelrank.KEY not in note[route.KEY]
    # Refused (the model_missing hold): the top-ranked served model, one low alert, the hold's notice skipped.
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, _ = _route_finish(p, d, tid, {"bridge": _model_missing_run(p, d, monkeypatch, mock_chat)})
    assert route.of(run["note"])["fallback"] == "model_missing" and route.held(p.db, d.cfg, "light") == _RT_MODEL
    assert alerts == []
    p.db.update_task(tid, status="done")
    for title in ("down", "still down"):
        prov, tier, note = _route_dispatch(p, d, monkeypatch, title=title)
        assert (prov, tier) == ("chat", "light"), note
        assert note[route.KEY] == {"tier": "light", "to": "chat", "model": "rank-a", "fallback": "none",
                                   modelrank.KEY: {"from": _RT_MODEL, "why": "refused"}}
    assert modelpick.run_model(note, "chat", _RT_MODEL, "low") == ("rank-a", "low")   # start_run runs it
    assert modelpick.run_model(note, "claude", "sonnet", "low") == ("sonnet", "low")
    assert len(alerts) == 1 and alerts[0][2] == "low" and "rank-a" in alerts[0][1] and _RT_MODEL in alerts[0][1]
    # The stand-in is refused too: it is skipped, the next ranked one runs, the tier's hold is unchanged.
    tid = p.db.add_task("build2", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid, {"bridge": {"last_fault": "model_missing"}}, routed=note[route.KEY])
    assert run["status"] == "fallback" and task["status"] == "queued" and int(task["attempts"] or 0) == 0
    assert route.held(p.db, d.cfg, "light") == _RT_MODEL and modelrank.down(p.db, d.cfg, p.state, "rank-a", time.time())
    p.db.update_task(tid, status="done")
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="next ranked")
    assert prov == "chat" and note[route.KEY]["model"] == "rank-b" and len(alerts) == 2
    # Back: the endpoint lists the model again after a check that left it out, so the hold ends and
    # the tier's own model runs again; the switch record ends with it.
    now = time.time()
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-b"], now + 1)
    route.release(p.db, d.cfg, route.read_served(p.state), now + 1)
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-b", _RT_MODEL], now + 2)
    assert route.release(p.db, d.cfg, route.read_served(p.state), now + 2)[0][2] == "the endpoint lists it again"
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="back")
    assert prov == "chat" and note[route.KEY] == {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "none"}
    assert p.db.kv(modelrank.SWITCH + "light") is None and "back on " + _RT_MODEL in (p.logs / "daemon.log").read_text()


def test_device_work_takes_no_ranked_swap_better_try_or_stand_in_and_other_work_still_does(env, monkeypatch):
    """Device work moves off a model only with device evidence for the new one: while its model is down it
    routes as with an empty ranking (a refusal then holds the model and it falls back to core), and it gets
    no better-model try or mid-run stand-in."""
    from ttp import modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-a", "rank-b"])   # the tier's own model is not listed
    dev = p.db.task(p.db.add_task("flash", "", kind="work", tier="light", priority=3, budget_usd=8.0,
                                  labels=["needs_device"]))
    plain = p.db.task(p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[]))
    assert d._route_entry(plain, "light", "chat", _RT_MODEL, time.time())["model"] == "rank-a"
    got = d._route_entry(dev, "light", "chat", _RT_MODEL, time.time())
    assert got["model"] == _RT_MODEL and got["fallback"] == "none" and modelrank.KEY not in got
    assert d._bridge_ranked(plain, {}, _RT_MODEL)["standins"] == ["rank-a", "rank-b"]
    assert d._bridge_ranked(dev, {}, _RT_MODEL) == {}
    assert d._rank_pick("pin", "pin:x", _RT_MODEL, time.time(), task=dev) is None
    assert len(alerts) == 1   # the plain task's switch only
    # Up and served: the device task keeps its own model, and no smarter one is tried for it.
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-a", _RT_MODEL], time.time())
    monkeypatch.setattr(modelrank, "better", lambda *a, **k: "rank-a")
    assert d._route_entry(plain, "light", "chat", _RT_MODEL, time.time())["model"] == "rank-a"
    kept = d._route_entry(dev, "light", "chat", _RT_MODEL, time.time())
    assert kept["model"] == _RT_MODEL and kept["fallback"] == "none" and modelrank.KEY not in kept


def test_rule_routes_of_one_tier_keep_their_own_model_ranking_switch(env, monkeypatch):
    """Two models of one tier (its own route and a providers.chat.routes rule) both down: each start
    keeps its own switch record, so alternating starts raise one low alert per switch, not one each."""
    from ttp import modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-a"])
    _route_config(p, model_ranking=["rank-a"], routes=[{"labels_any": ["bulk"], "model": "rule-model-b"}])
    d._load_config()
    task = {"id": None, "kind": "work"}
    for _ in range(3):
        own = d._route_entry(task, "light", "chat", _RT_MODEL, time.time())
        by_rule = d._route_entry(task, "light", "chat", "rule-model-b", time.time(), 0)
        assert own["model"] == by_rule["model"] == "rank-a" and by_rule["rule"] == 0
        assert by_rule[modelrank.KEY] == {"from": "rule-model-b", "why": "not listed"}
    assert len(alerts) == 2 and {a[2] for a in alerts} == {"low"}
    assert p.db.kv(modelrank.SWITCH + "light")["from"] == _RT_MODEL
    assert p.db.kv(modelrank.SWITCH + "light:rule0")["from"] == "rule-model-b"
    # The rule's model is served again: only its own record ends.
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-a", "rule-model-b"], time.time())
    assert d._route_entry(task, "light", "chat", "rule-model-b", time.time(), 0)["model"] == "rule-model-b"
    assert p.db.kv(modelrank.SWITCH + "light:rule0") is None and p.db.kv(modelrank.SWITCH + "light")


def test_a_model_pick_routing_one_tier_to_an_up_and_a_down_model_keeps_one_switch(env, monkeypatch):
    """#7258: a model pick keyed by tier alone ended the down model's switch with a false 'back' on a
    start on the up model, and the next start on the down model alerted again."""
    from ttp import modelrank
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-a", "up-model"])
    task = {"id": None, "kind": "work"}
    for model, runs in ((_RT_MODEL, "rank-a"), ("up-model", "up-model"), (_RT_MODEL, "rank-a")):
        assert d._route_entry(task, "light", "chat", model, time.time(), pick=True)["model"] == runs
    assert len(alerts) == 1 and p.db.kv(modelrank.SWITCH + "light:pick:" + _RT_MODEL)["to"] == "rank-a"
    assert p.db.kv(modelrank.SWITCH + "light") is None and "back on" not in (p.logs / "daemon.log").read_text()


def test_daemon_route_with_a_model_pick_keys_the_switch_by_tier_and_model(env, monkeypatch):
    """#7710: Daemon._route passes pick=True for a model pick; the switch key is per tier and model."""
    from ttp import modelpick, modelrank
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    _ranked(p, d, monkeypatch, ["rank-a"])
    monkeypatch.setattr(d, "_model_pick", lambda task, tier, peek=False: {"pick": 1})
    monkeypatch.setattr(modelpick, "target", lambda cfg, dp: {"provider": "chat", "model": _RT_MODEL, "effort": ""})
    entry = d._route({"id": None, "kind": "work"}, "light", None, time.time())
    assert entry["model"] == "rank-a" and entry["model_pick"] is True
    assert p.db.kv(modelrank.SWITCH + "light:pick:" + _RT_MODEL)["to"] == "rank-a"
    assert p.db.kv(modelrank.SWITCH + "light") is None


def test_a_model_left_out_of_the_served_list_is_ranked_and_an_empty_ranking_changes_nothing(env, monkeypatch):
    from ttp import modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-b"])
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="unlisted")
    assert prov == "chat" and note[route.KEY]["model"] == "rank-b"
    assert note[route.KEY][modelrank.KEY] == {"from": _RT_MODEL, "why": "not listed"}
    # A model pick to another provider is never ranked against the chat endpoint's list.
    assert modelrank.KEY not in d._route_entry({"id": None, "kind": "work"}, "light", "codex", "gpt-x", time.time())
    # Nothing ranked is served: the tier's own model, as before (a refusal then holds it as usual).
    route.write_served(p.state, "chat", True, "HTTP 200", ["other"], time.time())
    assert _route_dispatch(p, d, monkeypatch, title="none served")[2][route.KEY]["model"] == _RT_MODEL
    # A failed /models check proves nothing is served: nothing is swapped.
    route.write_served(p.state, "chat", False, "HTTP 503", None, time.time())
    assert modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, time.time()) is None
    # A cool-down (the whole endpoint faulted) swaps nothing: the core provider, as before.
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-b"], time.time())
    route.cool(p.db, d.cfg, "chat", "down", 1, time.time())
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="cooling")
    assert prov != "chat" and note[route.KEY]["fallback"] == "down" and modelrank.KEY not in note[route.KEY]
    p.db.x("DELETE FROM kv WHERE key=?", (route.COOL + "chat",))
    # Empty ranking: today's behaviour, held or unlisted alike.
    for n, empty in enumerate(([], "", None)):   # numbered titles: "empty []" and "empty ''" read alike
        _route_config(p, model_ranking=empty)
        d._load_config()
        assert modelrank.ranking(d.cfg) == [] and modelrank.down(p.db, d.cfg, p.state, _RT_MODEL, time.time()) == ""
        assert _route_dispatch(p, d, monkeypatch, title=f"empty {n} {empty!r}", force=True)[2][route.KEY] == \
            {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "none"}
        route.hold(p.db, "light", _RT_MODEL, 1, time.time())
        prov, _, note = _route_dispatch(p, d, monkeypatch, title=f"held {n} {empty!r}", force=True)
        assert prov != "chat" and note[route.KEY]["fallback"] == "model_missing" and modelrank.KEY not in note[route.KEY]
        p.db.x("DELETE FROM kv WHERE key=?", (route.MISSING + "light|" + _RT_MODEL,))   # per tier and model (bd168325e)
    assert [a[0] for a in alerts] == ["model-rank:light", "model-rank-none:" + _RT_MODEL]
    # The setting is checked: a malformed ranking is named and ranks nothing.
    assert modelrank.ranking_of("a, b,a") == ["a", "b"]
    for bad in (3, {"a": 1}, ["a", 2]):
        assert any("model_ranking" in x for x in route.config_problems({"providers": {"chat": {"model_ranking": bad}}}))
        assert modelrank.ranking({"providers": {"chat": {"model_ranking": bad}}}) == []


def test_a_required_model_pin_that_is_down_waits_and_a_preference_pin_is_swapped(env, monkeypatch):
    from ttp import daemon as dmod
    from ttp import failover, modelrank, route
    p = make(env)
    d = dmod.Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-a"])
    req = p.db.add_task("required", "s", kind="work", tier="light", priority=3, provider="chat", model=_RT_MODEL,
                        labels=[failover.REQUIRED_LABEL])
    pref = p.db.add_task("preferred", "s", kind="work", tier="light", priority=3, provider="chat", model=_RT_MODEL,
                         labels=[])
    ctx = {"now": time.time(), "paused": {}, "logged_out": {}, "busy": {}, "committed": None}
    assert d._start_hold(p.db.task(req), "chat", ctx) == "held"
    assert "required model " + _RT_MODEL + " is down" in ctx["held_by"][req]
    assert d._required_model_down(p.db.task(pref), "chat", time.time()) == ""
    assert d._required_model_down(p.db.task(req), "claude", time.time()) == ""   # no served list there

    class Proc:   # never a real runner
        pid = 4242
    real = subprocess.Popen
    monkeypatch.setattr(dmod.subprocess, "Popen",
                        lambda argv, *a, **k: Proc() if "ttp.runner" in argv else real(argv, *a, **k))
    rid = d.start_run("worker", "go", "chat", "light", str(p.root), task=p.db.task(pref))
    row = p.db.one("SELECT model, note FROM runs WHERE id=?", (rid,))
    assert row["model"] == "rank-a" and json.loads(row["note"])[modelrank.KEY] == {"from": _RT_MODEL, "why": "not listed"}
    assert [a[2] for a in alerts] == ["low"]
    # Served again: the required pin starts, the preference pin runs its own model again.
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-a", _RT_MODEL], time.time())
    assert d._required_model_down(p.db.task(req), "chat", time.time()) == ""
    rid = d.start_run("worker", "go", "chat", "light", str(p.root), task=p.db.task(pref))
    assert p.db.one("SELECT model FROM runs WHERE id=?", (rid,))["model"] == _RT_MODEL
    assert p.db.kv(modelrank.SWITCH + "pin:" + _RT_MODEL) is None


def test_a_stale_served_list_holds_and_swaps_nothing_and_a_pinned_chat_task_keeps_it_fresh(env, monkeypatch):
    """A /models check over modelrank.STALE_S old is unknown: no required-pin hold, no swap; with a
    ranking set, a queued pinned chat task makes the check due though no tier routes to chat."""
    from ttp import daemon as dmod
    from ttp import failover, modelrank, route
    p = make(env)
    d = dmod.Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-a"])
    req = p.db.add_task("required", "s", kind="work", tier="light", priority=3, provider="chat", model=_RT_MODEL,
                        labels=[failover.REQUIRED_LABEL])
    now = time.time()
    assert d._required_model_down(p.db.task(req), "chat", now)   # a fresh 'not listed' holds it
    old = now - modelrank.STALE_S - 60
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-a"], old)
    assert modelrank.served(p.state, now) is None and modelrank.down(p.db, d.cfg, p.state, _RT_MODEL, now) == ""
    assert d._required_model_down(p.db.task(req), "chat", now) == ""
    assert d._rank_pick("tier light", "light", _RT_MODEL, now) is None and alerts == []
    # No tier routes to chat: due only with the ranking set and a pinned chat task queued.
    _route_config(p, route=None, model_ranking=["rank-a"])
    d._load_config()
    assert not any(route.target(d.cfg, t) for t in ("light", "standard", "deep"))
    assert route._routed(d.cfg, None) == "placeholder"     # cheap run classes route to it
    from ttp import runclass
    p.set_config("route.classes", {c: "core" for c in runclass.CHAT})   # and no run class either
    d._load_config()
    assert route._routed(d.cfg, None) == ""                 # the daemon's db not given
    assert route._routed(d.cfg, p.db) == "placeholder"
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (req,))
    assert route._routed(d.cfg, p.db) == ""           # no pinned chat task left
    p.db.x("UPDATE tasks SET status='queued', provider=NULL WHERE id=?", (req,))
    assert route._routed(d.cfg, p.db) == ""           # an unset provider runs on the core one
    assert route._routed({**d.cfg, "core_provider": "chat"}, p.db) == "placeholder"
    _route_config(p, route=None)
    d._load_config()
    assert route._routed(d.cfg, p.db) == ""           # no ranking: as before


def test_a_preference_pins_refused_stand_in_is_skipped_on_the_next_start(env, monkeypatch):
    """#7258: a pinned chat run has no route entry, so its refused stand-in was picked again each retry."""
    from ttp import modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    _ranked(p, d, monkeypatch, ["rank-a", "rank-b"])
    assert modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, time.time())[0] == "rank-a"
    tid = p.db.add_task("pinned", "s", kind="work", tier="light", priority=3, provider="chat", model=_RT_MODEL,
                        labels=[])
    p.db.update_task(tid, status="running")
    note = {modelrank.KEY: {"from": _RT_MODEL, "why": "not listed"}}
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                 "VALUES(?,'worker','chat','rank-a',?,'running',?,?)", (tid, time.time() - 30, d.boot, json.dumps(note)))
    rd = p.runs / str(rid)
    rd.mkdir(parents=True)
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(rd), rid))
    d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                 {"rc": 1, "started": time.time() - 30, "ended": time.time(), "bridge": {"last_fault": "model_missing"}})
    assert route.of(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"]) is None   # never routed
    assert modelrank.down(p.db, d.cfg, p.state, "rank-a", time.time()) == "refused"
    assert modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, time.time())[0] == "rank-b"


def test_a_model_down_with_no_ranked_model_served_keeps_its_switch(env, monkeypatch):
    from ttp import daemon as dmod
    from ttp import modelrank
    p = make(env)
    d = dmod.Daemon(p.base)
    _ranked(p, d, monkeypatch, ["rank-a"])
    now = time.time()
    assert d._rank_pick("tier light", "light", _RT_MODEL, now)[0] == "rank-a"
    modelrank.refused(p.db, "rank-a", None, now)   # the stand-in refused too: none served
    assert d._rank_pick("tier light", "light", _RT_MODEL, now) is None
    assert p.db.kv(modelrank.SWITCH + "light") and "back on" not in (p.logs / "daemon.log").read_text()


def test_a_down_model_with_no_ranked_alternative_raises_one_alert_per_episode(env, monkeypatch):
    from ttp import daemon as dmod
    from ttp import modelrank, route
    p = make(env)
    d = dmod.Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, [])   # nothing ranked is served, and the tier's model is not listed
    now = time.time()
    route.write_served(p.state, "chat", True, "HTTP 200", ["other"], now)
    assert d._rank_pick("tier light", "light", _RT_MODEL, now) is None
    assert d._rank_pick("tier light", "light", _RT_MODEL, now) is None
    assert [(a[0], a[2]) for a in alerts] == [("model-rank-none:" + _RT_MODEL, "normal")] and "model_ranking" in alerts[0][1]
    # The alert is once per episode: the model served again ends it, so the next time it is down alerts again.
    route.write_served(p.state, "chat", True, "HTTP 200", [_RT_MODEL], now)
    assert d._rank_pick("tier light", "light", _RT_MODEL, now) is None
    route.write_served(p.state, "chat", True, "HTTP 200", ["other"], now)
    assert d._rank_pick("tier light", "light", _RT_MODEL, now) is None
    assert len(alerts) == 2


def test_the_no_alternative_alert_is_one_chat_post_per_episode_across_projects_of_one_machine(env, monkeypatch):
    import subprocess
    from ttp import alerts, modelrank, route
    from ttp import daemon as dmod
    from ttp.cli import bootstrap
    p = make(env)
    repo2 = env["tmp"] / "repo2"
    subprocess.run(["git", "clone", "-q", str(env["repo"]), str(repo2)], check=True)
    q = bootstrap(repo2, "second", "Another project.", "fake")
    monkeypatch.setattr(alerts, "owner_alive", lambda owner: True)   # no daemon runs in the test
    ds = []
    for x in (p, q):
        x.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES('c1',?,?,?,0)", (time.time(), "t", time.time()))
        d = dmod.Daemon(x.base)
        _ranked(x, d, monkeypatch, [])
        monkeypatch.delattr(d, "alert")   # _ranked stubs it: the real one runs here, with the real claim
        ds.append((x, d))

    def posts():
        return [m for x, _ in ds for m in x.db.unread_for_chat("c1", 0) if "model_ranking" in m["text"]]

    def down(served):
        for x, d in ds:
            route.write_served(x.state, "chat", True, "HTTP 200", served, time.time())
            assert d._rank_pick("tier light", "light", _RT_MODEL, time.time()) is None
    down(["other"])
    down(["other"])
    assert len(posts()) == 1, "two projects of one machine each posted the same alert"
    down([_RT_MODEL])   # served again: the episode ends in both projects
    assert all(x.db.kv(modelrank.NONE + _RT_MODEL) is None for x, _ in ds)
    down(["other"])
    assert len(posts()) == 2, "the next episode posts once"


def test_a_down_model_with_a_ranked_alternative_raises_no_none_alert(env, monkeypatch):
    from ttp import daemon as dmod
    p = make(env)
    d = dmod.Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-a"])
    assert d._rank_pick("tier light", "light", _RT_MODEL, time.time())[0] == "rank-a"
    assert [a[0] for a in alerts] == ["model-rank:light"]


def test_a_routed_run_with_a_refused_key_goes_through_the_auth_gate_then_falls_back(env, monkeypatch):
    from ttp import alerts, route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid, {"rc": None, "launched": False, "launch_auth": True,
                                          "launch_error": "could not start the agent: chat bridge: failed to authenticate"})
    assert run["status"] == "auth" and route.of(run["note"])["fallback"] == "auth"
    assert d._logged_out("chat") and alerts.breaker(p.db, "chat")
    assert task["status"] == "queued" and int(task["attempts"] or 0) == 0 and task["tier"] == "light"
    p.db.update_task(tid, status="done")
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="next")
    assert prov == d.cfg.get("core_provider", "claude") and note[route.KEY]["fallback"] == "auth"


def test_a_routed_run_that_hands_off_failed_is_no_fallback(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    p.set_config("pricing.chat", {_RT_MODEL: [1.0, 0.1, 4.0]})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    # The endpoint answered (an earlier fault cleared by a later reply) and the worker handed off
    # failed: its own verdict, retried as usual (a tier up), not a fallback.
    run, task = _route_finish(p, d, tid, {"rc": 0, "bridge": {"last_fault": "", "faults": {"error": 1}}},
                              result={"status": "failed", "summary": "the approach does not work"})
    assert run["status"] == "ok" and int(task["attempts"] or 0) == 1
    e = route.of(run["note"])
    assert e["fallback"] == "none" and e["priced"] is True and "cause" not in e
    assert route.cooling(p.db, "chat", time.time()) == "" and route.fell_back_before(p.db, tid) is None
    # A run that fell back to the core provider is booked as usual, not at the chat price.
    run, _ = _route_finish(p, d, tid, {"bridge": {"last_fault": "down"}}, provider=d.cfg.get("core_provider", "claude"))
    assert run["status"] == "failed" and "priced" not in route.of(run["note"])


def test_a_code_arm_run_that_asks_for_opus_requeues_on_opus_with_no_attempt_and_no_fault(env, monkeypatch):
    from ttp import codearm, route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("tidy", "", kind="code", tier="standard", priority=3, budget_usd=8.0, labels=[])
    routed = {"tier": "standard", "to": "chat", "model": _RT_MODEL, "fallback": "none", codearm.KEY: "glm"}
    run, task = _route_finish(p, d, tid, {"rc": 0, "bridge": {"last_fault": ""}}, routed=routed,
                              result={"status": "blocked", "needs_opus": "a design choice the spec leaves open",
                                      "summary": "needs Opus: a design choice the spec leaves open"})
    e = route.of(run["note"])
    assert run["status"] == "fallback" and e["fallback"] == route.BOUNCE
    assert e["bounce"] == "a design choice the spec leaves open"
    assert task["status"] == "queued" and int(task["attempts"] or 0) == 0
    assert route.cooling(p.db, "chat", time.time()) == ""   # no fault counted against the provider
    assert json.loads((p.runs / str(run["id"]) / "result.json").read_text())["status"] == route.BOUNCE
    assert codearm.bounced(p.db, tid) == "a design choice the spec leaves open"
    assert "bounced: needs Opus: a design" in route.fallback_line(run["id"], e)
    # A plain block on the arm is a block, not a bounce.
    tid2 = p.db.add_task("tidy 2", "", kind="code", tier="standard", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid2, {"rc": 0, "bridge": {"last_fault": ""}}, routed=routed,
                              result={"status": "blocked", "summary": "waits on #12"})
    assert route.of(run["note"])["fallback"] == "none" and task["status"] == "blocked"


def _dispatch_task(p, d, monkeypatch, tid):
    """Dispatch with only task `tid` queued; returns (provider, tier, kwargs) of its start."""
    from ttp import budget as bud
    started = []
    monkeypatch.setattr(d, "start_run", lambda role, prompt, provider, tier, cwd, **k: started.append(
        (provider, tier, k)) or 0)
    monkeypatch.setattr(d, "_workdir_for", lambda t: (str(p.root), None))
    for prov in (d.cfg.get("core_provider", "claude"), "chat"):
        d.gates[prov] = bud.Gate(prov, regime="windows", max_parallel=6)
    p.db.x("UPDATE tasks SET status='done' WHERE status='queued' AND id!=?", (tid,))
    d.dispatch()
    return started[-1]


@pytest.mark.parametrize("exit_info,result,cause,why", [
    ({"rc": 1}, None, "failed", "exit 1"),                                    # crashed, no hand-off
    ({"rc": None, "stopped": "timeout"}, None, "timeout", "timed out"),       # its time limit
    ({"rc": None, "stopped": "stalled"}, None, "timeout", "stalled"),         # no output for too long
    ({"rc": 0}, None, "no_handoff", "exited without result.json"),            # a clean exit, nothing handed off
    ({"rc": 0}, "{not json", "no_handoff", "result.json is not a JSON object"),   # malformed output
    ({"rc": 0}, {"status": "finished"}, "no_handoff", "result.json status 'finished' is not a hand-off"),
])
def test_a_routed_run_that_ends_without_a_hand_off_falls_back_once(env, monkeypatch, exit_info, result, cause, why):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    core = d.cfg.get("core_provider", "claude")
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid, {**exit_info, "bridge": {"last_fault": "", "faults": {}}}, result=result)
    assert run["status"] == "fallback", run["status"]
    assert task["status"] == "queued" and int(task["attempts"] or 0) == 0 and task["tier"] == "light"
    e = route.of(run["note"])
    assert e["fallback"] == cause and e["cause"] == why, e
    # The endpoint is fine: no cool-down, other tasks still route; this task's next run is on the core
    # provider at the same tier (at most one free fallback per task), naming the run it follows.
    assert route.cooling(p.db, "chat", time.time()) == "" and route.fell_back_before(p.db, tid) == run["id"]
    prov, tier, k = _dispatch_task(p, d, monkeypatch, tid)
    assert (prov, tier) == (core, "light")
    assert k["note"][route.KEY] == {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": "rerun",
                                    "after": run["id"]} and k.get("timeout_s") is None
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="other")
    assert prov == "chat" and note[route.KEY]["fallback"] == "none"
    assert f"fell back ({cause} 1)" in route.phrase(p.db)


_SALVAGE_OBJ = {"status": "done", "summary": "removed the claims {and kept a brace} in a string", "artifacts": ["a.md"]}


@pytest.mark.parametrize("reply,kept", [
    (f"Done.\n\n```json\n{json.dumps(_SALVAGE_OBJ, indent=1)}\n```\n", True),        # one fenced object
    (f"All done, hand-off: {json.dumps(_SALVAGE_OBJ)} -- that is all.", True),          # one bare object
    (f"```json\n{json.dumps(_SALVAGE_OBJ)}\n```\nor {json.dumps(_SALVAGE_OBJ)}", False),  # two objects
    ('```json\n{"status": "done", "summary": "x",}\n```', False),                       # does not parse
    ('{"status": "finished", "summary": "x"}', False),                                   # no hand-off status
    ('["done"]', False),                                                                 # not an object
    ('{"status": "done", "summary": "cut off', False),                                    # never closed
    ("I wrote the hand-off.", False),                                                    # none
])
def test_a_routed_run_keeps_one_hand_off_from_its_final_reply(env, monkeypatch, reply, kept):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid, {"rc": 0, "bridge": {"last_fault": "", "faults": {}}}, reply=reply)
    e = route.of(run["note"])
    path = Path(run["dir"]) / "result.json"
    if kept:   # written as its result.json and judged as a hand-off: no fallback, the task done
        assert json.loads(path.read_text()) == _SALVAGE_OBJ
        assert run["status"] == "ok" and task["status"] == "done" and e["salvaged"] is True
        assert e["fallback"] == "none" and route.fell_back_before(p.db, tid) is None
        assert route.phrase(p.db) == "routed 24h: 1 run to chat, 1 hand-off salvaged"
        assert "ok (salvaged)" in route.runs_text(route.runs(p.db, "light", time.time() - 3600))
    else:      # exactly as before: no file, a no_handoff fallback
        assert not path.exists() and run["status"] == "fallback" and "salvaged" not in e
        assert e["fallback"] == "no_handoff" and e["cause"] == "exited without result.json"


def test_hand_off_salvage_leaves_written_results_other_providers_failed_runs_and_earlier_turns(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    ok = {"rc": 0, "bridge": {"last_fault": "", "faults": {}}}
    reply = json.dumps(_SALVAGE_OBJ)
    new = lambda: p.db.add_task(f"build {time.time()}", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    # A result.json the run wrote stays as it is, valid or not, whatever its reply says.
    for written, status in (({"status": "failed", "summary": "own"}, "ok"), ({"status": "finished"}, "fallback")):
        run, _ = _route_finish(p, d, new(), ok, result=written, reply=reply)
        assert json.loads((Path(run["dir"]) / "result.json").read_text()) == written
        assert run["status"] == status and "salvaged" not in route.of(run["note"])
    # A run on the core provider (a fallback start) is never salvaged here.
    core = d.cfg.get("core_provider", "claude")
    run, _ = _route_finish(p, d, new(), {"rc": 0}, provider=core, reply=reply)
    assert not (Path(run["dir"]) / "result.json").exists() and "salvaged" not in route.of(run["note"])
    # A failed or timed-out run has no final reply: no salvage, it falls back.
    for end in ({"rc": 1}, {"rc": None, "stopped": "timeout"}):
        run, _ = _route_finish(p, d, new(), {**end, "bridge": {"last_fault": ""}}, reply=reply)
        assert not (Path(run["dir"]) / "result.json").exists() and run["status"] == "fallback"
    # Only the final reply is read: a hand-off in an earlier turn is not.
    run, _ = _route_finish(p, d, new(), ok, reply="Finished.", earlier=reply)
    assert not (Path(run["dir"]) / "result.json").exists() and route.of(run["note"])["fallback"] == "no_handoff"
    assert route.salvage(reply, ("done",)) == _SALVAGE_OBJ and route.salvage(reply, ("waiting",)) is None


def test_a_routed_run_cut_by_the_budget_or_a_kill_is_no_fallback(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    for stopped in ("budget", "stopped"):
        tid = p.db.add_task(f"build {stopped}", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
        run, _ = _route_finish(p, d, tid, {"rc": None, "stopped": stopped, "bridge": {"last_fault": ""}})
        assert run["status"] != "fallback" and route.of(run["note"])["fallback"] == "none", run["status"]
        assert route.fell_back_before(p.db, tid) is None
    assert route.own_cause("lost") == route.own_cause("limit") == route.own_cause("auth") == ""


def test_a_routed_run_takes_the_tiers_routed_time_limit(env, monkeypatch):
    from ttp import route
    from ttp.daemon import Daemon
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": _RT_URL, "tiers": {
        "light": {"model": _RT_MODEL, "route": True, "route_timeout_s": 2700},
        "standard": {"model": _RT_MODEL, "route": True}}})
    d = Daemon(p.base)
    tid = p.db.add_task("a", "s", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    prov, tier, k = _dispatch_task(p, d, monkeypatch, tid)
    assert (prov, tier, k["timeout_s"]) == ("chat", "light", 2700.0) and k["note"][route.KEY]["timeout_s"] == 2700.0
    # Unset for the tier: the tier default (start_run's run_timeout_s), as before.
    tid = p.db.add_task("b", "s", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
    monkeypatch.setattr(d, "_pick_effort", lambda task, provider: None)
    prov, tier, k = _dispatch_task(p, d, monkeypatch, tid)
    assert (prov, tier) == ("chat", "standard") and k.get("timeout_s") is None and "timeout_s" not in k["note"][route.KEY]
    # A start on the core provider (a cool-down) keeps the tier default too.
    p.db.set_kv(route.COOL + "chat", {"until": time.time() + 600, "reason": "down"})
    tid = p.db.add_task("c", "s", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    prov, _, k = _dispatch_task(p, d, monkeypatch, tid)
    assert prov == d.cfg.get("core_provider", "claude") and k.get("timeout_s") is None
    assert route.timeout_s({"providers": {"chat": {"tiers": {"light": {"route_timeout_s": True}}}}}, "light") is None
    assert route.timeout_s({"providers": {"chat": {"tiers": {"light": {"route_timeout_s": 0}}}}}, "light") is None


def test_chatbridge_an_answer_that_is_not_json_is_a_malformed_endpoint_fault(env, monkeypatch, mock_chat):
    from ttp import route
    from ttp.chatbridge import Bridge
    hi = {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    up = mock_chat((200, b"<html>gateway</html>"))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, _ = _post(b, hi)
        st = {k: v for k, v in b.stats().items() if k != "server"}
    assert code == 502 and st == {"last_fault": "malformed", "faults": {"malformed": 1}}
    # A routed run that ended on it falls back with the endpoint cooling down, as for any endpoint fault.
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, _ = _route_finish(p, d, tid, {"bridge": st})
    assert run["status"] == "fallback" and route.of(run["note"])["fallback"] == "malformed"
    assert "cause" not in route.of(run["note"]) and route.cooling(p.db, "chat", time.time()) == "malformed"


_CB_HI_STREAM = {"max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize("bad", [b"{not json", b"<html>gateway</html>", b"[1, 2]", b"5", b"null",
                                 f'{{"echo": "{_CB_KEY}"'.encode()])
def test_chatbridge_a_streamed_chunk_that_is_not_a_json_object_is_a_malformed_endpoint_fault(mock_chat, bad):
    from ttp.chatbridge import Bridge
    # Mixed with good chunks: the answer ends in an error (a lost piece may be a tool call's arguments),
    # what came before it stays, and nothing after it is sent.
    up = mock_chat((200, [{"choices": [{"delta": {"content": "par"}}]}, bad,
                          {"choices": [{"delta": {"content": "tial"}, "finish_reason": "stop"}]}]))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, text = _post(b, _CB_HI_STREAM)
        st = {k: v for k, v in b.stats().items() if k != "server"}
    ev = _cb_events(text)
    assert code == 200 and st == {"last_fault": "malformed", "faults": {"malformed": 1}}
    assert ev[-1]["type"] == "error" and ev[-1]["error"]["type"] == "api_error"
    deltas = [e["delta"]["text"] for e in ev if e["type"] == "content_block_delta"]
    assert deltas == ["par"] and not any(e["type"] == "message_stop" for e in ev)
    assert _CB_KEY not in text and _CB_KEY not in json.dumps(st)   # no upstream text in the fault


def test_chatbridge_a_stream_with_blank_data_lines_is_no_fault(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat((200, [b"", {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, text = _post(b, _CB_HI_STREAM)
        st = {k: v for k, v in b.stats().items() if k != "server"}
    assert st == {"last_fault": "", "faults": {}} and _cb_events(text)[-1]["type"] == "message_stop"


def test_chatbridge_a_stream_of_only_bad_chunks_falls_back_and_cools_the_endpoint(env, monkeypatch, mock_chat):
    from ttp import route
    from ttp.chatbridge import Bridge
    from ttp.daemon import Daemon
    up = mock_chat((200, [b"<html>bad gateway</html>", b"{oops"]))
    with Bridge(up.url, _CB_KEY, "m") as b:
        code, text = _post(b, _CB_HI_STREAM)
        st = {k: v for k, v in b.stats().items() if k != "server"}
    ev = _cb_events(text)
    assert [e["type"] for e in ev] == ["error"] and ev[0]["error"]["type"] == "api_error"
    assert st == {"last_fault": "malformed", "faults": {"malformed": 1}}
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, _ = _route_finish(p, d, tid, {"bridge": st})
    assert run["status"] == "fallback" and route.of(run["note"])["fallback"] == "malformed"
    assert route.cooling(p.db, "chat", time.time()) == "malformed"


def test_routed_spend_uses_the_chat_price_or_is_zero_and_unpriced():
    from types import SimpleNamespace
    from ttp import route
    u = SimpleNamespace(input_tokens=1_000_000, cache_write_tokens=0, cache_read_tokens=2_000_000,
                        output_tokens=500_000, cost_usd=9.9)
    assert route.price({}, "chat", _RT_MODEL, u) is False and u.cost_usd == 0
    cfg = {"pricing": {"chat": {"default": [2.0, 0.5, 8.0]}}}
    assert route.price(cfg, "chat", _RT_MODEL, u) is True and u.cost_usd == 2.0 + 1.0 + 4.0
    cfg["pricing"]["chat"][_RT_MODEL] = [1.0, 0.0, 0.0]
    assert route.price(cfg, "chat", _RT_MODEL, u) is True and u.cost_usd == 1.0


def test_routed_runs_show_in_status_web_and_stats_runs(env, monkeypatch, capsys):
    from ttp import cli, route, web
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    p.set_config("pricing", {"chat": {"default": "not a row"}})   # the runs book unpriced
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid, {"rc": 0}, result={"status": "done", "summary": "built"})
    tid = p.db.add_task("build more", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid, {"bridge": {"last_fault": "rate_limit"}})
    want = "routed 24h: 2 runs to chat, 1 fell back (rate_limit 1)"
    assert route.phrase(p.db) == want
    # routing left the one-line budget for the Budget tab and ttp status --verbose
    assert "routed" not in web.budget_line(p.db, time.time(), d.cfg.get("core_provider", "claude"), None, 0.0, {})
    assert want == web.health(p, p.db)["spend"]["route_line"]
    rows = route.runs(p.db, "light", time.time() - 3600)
    assert [(r["provider"], r["model"], r["fallback"], r["priced"]) for r in rows] == \
        [("chat", _RT_MODEL, "none", False), ("chat", _RT_MODEL, "rate_limit", False)]
    assert all(r["wall_s"] >= 29 for r in rows) and route.runs(p.db, "standard", time.time() - 3600) == []
    cli.main(["stats", "demo", "--runs", "--tier", "light"])
    out = capsys.readouterr().out
    assert "fallback (rate_limit)" in out and _RT_MODEL in out and "unpriced" in out
    # ttp status --verbose prints the routing line; plain ttp status does not
    text = cli.status_text(p, verbose=True)
    assert f"routing: {want}" in text and any(ln == f"routing: {want}" for ln in text.splitlines())
    assert "routed 24h" not in cli.status_text(p)


def test_route_config_problems():
    from ttp import route
    assert route.config_problems({}) == []
    raw = {"providers": {"chat": {"tiers": {"light": {"route": True}, "standard": {"model": "m", "route": "yes"}},
                                  "route_cooldown_s": -1},
                         "claude": {"tiers": {"light": {"route": True}}}}}
    got = "\n".join(route.config_problems(raw))
    for want in ("chat.tiers.light.route: set providers.chat.tiers.light.model", "standard.route: give true or false",
                 "claude.tiers.light.route: only providers.chat", "route_cooldown_s: give seconds"):
        assert want in got, got
    assert "core provider" in route.config_problems({"core_provider": "chat", "providers": {"chat": {
        "tiers": {"light": {"model": "m", "route": True}}}}})[0]
    assert route.cooldown_s({"providers": {"chat": {"route_cooldown_s": "x"}}}) == route.COOLDOWN_S
    # A routed run time limit must be positive seconds.
    for bad in (0, -5, "2700", True):
        got = route.config_problems({"providers": {"chat": {"tiers": {"light": {"route_timeout_s": bad}}}}})
        assert got and "light.route_timeout_s: give seconds" in got[0], (bad, got)
    # A routed tier whose requests would carry no reasoning effort is named; one with fields is not.
    tier = {"model": "m", "route": True, "effort": "low"}
    got = route.config_problems({"providers": {"chat": {"tiers": {"light": tier}}}})
    assert got == ["providers.chat.tiers.light: its routed requests carry no reasoning effort; set "
                   "providers.chat.tiers.light.effort and providers.chat.effort_fields.<model>.<effort> "
                   '(such as {"reasoning_effort": "low"})']
    assert route.config_problems({"providers": {"chat": {"tiers": {"light": {**tier, "route_timeout_s": 2700}},
                                                         "effort_fields": {"m": {"low": {"reasoning_effort": "low"}}}}}}) == []


def test_chatbridge_records_endpoint_fault_kinds_without_their_text(mock_chat):
    from ttp.chatbridge import Bridge, fault_of
    assert [fault_of(s) for s in (401, 403, 402, 429, 0, 500, 503, 404, 400)] == \
        ["auth", "auth", "rate_limit", "rate_limit", "down", "error", "error", "error", ""]
    assert fault_of(400, "Too Many Requests, slow down") == "rate_limit"
    hi = {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    up = mock_chat((500, {"error": {"message": f"boom {_CB_KEY}"}}), (429, {"error": {"message": "slow"}}),
                   (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}))
    with Bridge(up.url, _CB_KEY, "m", busy_retries=0) as b:
        _post(b, hi)
        assert b.stats()["last_fault"] == "error"
        _post(b, hi)
        assert b.stats()["last_fault"] == "rate_limit"
        _post(b, hi)
        st = {k: v for k, v in b.stats().items() if k not in ("server", "usage")}
    assert st == {"last_fault": "", "faults": {"error": 1, "rate_limit": 1}}
    assert _CB_KEY not in json.dumps(st)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{s.getsockname()[1]}/v1"
    with Bridge(dead, _CB_KEY, "m") as b:
        _post(b, hi)
        assert b.stats()["last_fault"] == "down"
    up = mock_chat((200, [{"choices": [{"delta": {"content": "par"}}]}, {"error": {"message": "rate limited", "code": 429}}]))
    with Bridge(up.url, _CB_KEY, "m") as b:
        _post(b, {**hi, "stream": True})
        assert b.stats()["last_fault"] == "rate_limit"


def test_a_routed_chat_run_keeps_the_key_out_of_its_files(env, tmp_path, mock_chat):
    up = mock_chat((503, {"error": {"message": f"down for {_CB_KEY}"}}))
    run_dir, seen, run_env = _chat_run(tmp_path, up)
    subprocess.run([sys.executable, "-m", "ttp.runner", str(run_dir)], cwd=str(RUNTIME), env=run_env,
                   timeout=_load_scaled(120))
    info = json.loads((run_dir / "exit.json").read_text())
    assert info["bridge"]["last_fault"] == "error", info
    for f in run_dir.rglob("*"):
        if f.is_file():
            assert _CB_KEY.encode() not in f.read_bytes(), f


# providers.chat.effort_fields: the run's effort to extra Chat Completions request fields, per model.
_EF = {"made-up-model-a": {"low": {"reasoning_effort": "low"}, "high": {"reasoning_effort": "xhigh"},
                           "*": {"reasoning_effort": "medium"}},
       "made-up-model-b": {"low": {"enable_thinking": False}, "max": {"thinking": {"type": "enabled"}}}}
_EF_HI = {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
_EF_OK = (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})


def test_chatbridge_effort_fields_follow_the_run_effort_with_a_star_fallback():
    from ttp import chatbridge
    cfg = {"providers": {"chat": {"endpoint": "cloud", "effort_fields": _EF}}}
    got = {(m, e): chatbridge.settings(cfg, "light", m, e).get("fields")
           for m in ("made-up-model-a", "made-up-model-b", "made-up-model-c") for e in ("low", "high", "max", "")}
    assert got[("made-up-model-a", "low")] == {"reasoning_effort": "low"}
    assert got[("made-up-model-a", "high")] == {"reasoning_effort": "xhigh"}
    assert got[("made-up-model-a", "max")] == got[("made-up-model-a", "")] == {"reasoning_effort": "medium"}, "* fallback"
    assert got[("made-up-model-b", "low")] == {"enable_thinking": False}
    assert got[("made-up-model-b", "max")] == {"thinking": {"type": "enabled"}}
    assert got[("made-up-model-b", "high")] is None, "no entry and no *: nothing sent"
    assert all(got[("made-up-model-c", e)] is None for e in ("low", "high", "max", "")), "a model without a map"
    assert chatbridge.settings(cfg, "light", "made-up-model-a", "high")["effort"] == "high"
    # Unset: the settings are as before, with no effort or fields.
    plain = chatbridge.settings({"providers": {"chat": {"endpoint": "cloud"}}}, "light", "made-up-model-a", "high")
    assert "fields" not in plain and "effort" not in plain
    # An invalid map sends nothing, not part of it.
    bad = {"providers": {"chat": {"effort_fields": {"made-up-model-a": {"low": {"reasoning_effort": "low"},
                                                                         "huge": {"x": 1}}}}}}
    assert "fields" not in chatbridge.settings(bad, "light", "made-up-model-a", "low")


def test_chatbridge_effort_fields_config_problems():
    from ttp import chatbridge, project
    ok = {"providers": {"chat": {"endpoint": "cloud", "effort_fields": _EF}}}
    assert chatbridge.config_problems(ok) == []
    assert project.unknown_key_hint("providers.chat.effort_fields") is None
    for table, want in (({"m": {"huge": {"x": 1}}}, "effort_fields.m.huge: not an effort"),
                        ({"m": {"low": "low"}}, "effort_fields.m.low: give an object of request fields"),
                        ({"m": {"low": ["reasoning_effort", "low"]}}, "effort_fields.m.low: give an object"),
                        ({"m": "low"}, "effort_fields.m: give an object of efforts"),
                        ("low", "effort_fields: give an object of model names"),
                        ({"m": {"*": {"messages": [], "model": "x"}}}, "messages, model carries the conversation")):
        got = chatbridge.config_problems({"providers": {"chat": {"endpoint": "cloud", "effort_fields": table}}})
        assert len(got) == 1 and want in got[0], (table, got)
    # Through the project's own check, as `ttp config` and load report it.
    assert any("not an effort" in x for x in project.config_problems(
        {"providers": {"chat": {"endpoint": "cloud", "effort_fields": {"m": {"top": {}}}}}}))


def test_chatbridge_sends_the_effort_fields_over_claude_codes_own_and_never_over_the_conversation(mock_chat):
    from ttp.chatbridge import Bridge, CONVERSATION, with_fields
    up = mock_chat(_EF_OK, _EF_OK)
    fields = {"reasoning_effort": "xhigh", "enable_thinking": True}
    tools = [{"name": "Read", "description": "read", "input_schema": {"type": "object"}}]
    body = {**_EF_HI, "tools": tools, "thinking": {"type": "enabled", "budget_tokens": 9000},
            "output_config": {"effort": "low"}, "reasoning_effort": "low"}
    with Bridge(up.url, _CB_KEY, "made-up-model-a", effort="high", fields=fields) as b:
        assert _post(b, body)[0] == 200
        assert _post(b, {**body, "stream": False})[0] == 200
        st = b.stats()
    for seen in up.seen:
        sent = seen["body"]
        assert sent["reasoning_effort"] == "xhigh" and sent["enable_thinking"] is True
        assert "thinking" not in sent and "output_config" not in sent, "the daemon's effort wins"
        assert sent["model"] == "made-up-model-a" and sent["messages"] == [{"role": "user", "content": "hi"}]
        assert sent["tools"][0]["function"]["name"] == "Read"
    assert st["effort"] == "high" and st["fields"] == fields and st["rejected"] is False
    # Conversation fields are never replaced, whatever a map holds.
    req = {"model": "m", "messages": [1], "tools": [2], "stream": True, "max_tokens": 5}
    assert with_fields(req, {k: "x" for k in CONVERSATION} | {"top_k": 3}) == {**req, "top_k": 3}


def test_chatbridge_without_effort_fields_sends_the_request_unchanged(mock_chat):
    from ttp.chatbridge import Bridge, to_chat
    up = mock_chat(_EF_OK)
    with Bridge(up.url, _CB_KEY, "made-up-model-a", effort="high") as b:
        _post(b, _EF_HI)
        st = {k: v for k, v in b.stats().items() if k not in ("server", "usage")}
    assert {k: v for k, v in up.seen[0]["body"].items() if not k.startswith("stream")} == to_chat(_EF_HI, "made-up-model-a")
    assert st == {"last_fault": "", "faults": {}}, "no effort record without fields"


@pytest.mark.parametrize("status", [400, 422])
def test_chatbridge_retries_once_without_rejected_effort_fields(mock_chat, status):
    from ttp.chatbridge import Bridge
    fields = {"reasoning_effort": "high"}
    no = (status, {"error": {"message": "Unsupported value: 'reasoning_effort' does not support 'high' with this model."}})
    up = mock_chat(no, _EF_OK, _EF_OK, (200, [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]))
    with Bridge(up.url, _CB_KEY, "made-up-model-a", effort="high", fields=fields) as b:
        code, text = _post(b, _EF_HI)
        assert code == 200 and json.loads(text)["content"][0]["text"] == "ok"
        _post(b, _EF_HI)
        code, text = _post(b, {**_EF_HI, "stream": True})
        st = b.stats()
    assert code == 200 and "message_stop" in text
    assert [("reasoning_effort" in s["body"]) for s in up.seen] == [True, False, False, False], \
        "retried without them, and the rest of the run goes without them"
    assert st["rejected"] is True and st["last_fault"] == "" and st["faults"] == {}


def test_chatbridge_a_refused_field_drops_only_itself_and_the_next_one_named_too(mock_chat):
    from ttp.chatbridge import Bridge
    fields = {"prompt_cache_key": "ttp-1", "reasoning_effort": "high", "temperature": 1.0}
    no = lambda name: (400, {"error": {"message": f"Unrecognized request argument: {name}"}})
    up = mock_chat(no("prompt_cache_key"), _EF_OK, no("temperature"), _EF_OK, _EF_OK)
    with Bridge(up.url, _CB_KEY, "made-up-model-a", effort="high", fields=fields) as b:
        _post(b, _EF_HI)
        _post(b, _EF_HI)
        _post(b, _EF_HI)
        st = b.stats()
    sent = [{k: v for k, v in s["body"].items() if k in fields} for s in up.seen]
    assert sent == [fields, {"reasoning_effort": "high", "temperature": 1.0}, {"reasoning_effort": "high", "temperature": 1.0},
                    {"reasoning_effort": "high"}, {"reasoning_effort": "high"}], sent
    assert st["rejected"] is True and st["fields"] == {"reasoning_effort": "high"}


def test_chatbridge_other_errors_with_effort_fields_are_not_retried(mock_chat):
    from ttp.chatbridge import Bridge
    fields = {"reasoning_effort": "high"}
    up = mock_chat((400, {"error": {"message": "invalid tool schema"}}),
                   (400, {"error": {"message": "maximum context length is 8192 tokens; reasoning_effort high"}}),
                   (500, {"error": {"message": "reasoning_effort backend crashed"}}))
    with Bridge(up.url, _CB_KEY, "made-up-model-a", effort="high", fields=fields) as b:
        first = _post(b, _EF_HI)
        second = _post(b, _EF_HI)
        third = _post(b, _EF_HI)
        st = b.stats()
    assert len(up.seen) == 3 and all("reasoning_effort" in s["body"] for s in up.seen)
    assert first[0] == 400 and "invalid tool schema" in first[1]
    assert second[0] == 400 and "prompt is too long" in second[1], "a context error is not a rejected field"
    assert third[0] >= 500 and st["rejected"] is False


def test_a_chat_run_launches_its_bridge_with_the_effort_fields_of_its_effort(env):
    from ttp.daemon import Daemon
    p = make(env)
    p.set_config("providers.chat", {"endpoint": "cloud", "base_url": "https://api.example.com/v1",
                                    "effort_fields": _EF,
                                    "tiers": {"light": {"model": "made-up-model-a", "effort": "high"}}})
    d = Daemon(p.base)
    sent = {}
    for pin in ("", "low"):
        tid = p.db.add_task("build it", "s", kind="code", tier="light", origin="user", provider="chat",
                            **({"effort": pin} if pin else {}))
        cwd, _ = d._workdir_for(p.db.task(tid))
        rid = d.start_run("worker", "go", "chat", "light", cwd, task=p.db.task(tid))
        (p.runs / str(rid) / "STOP").touch()
        b = json.loads((p.runs / str(rid) / "run.json").read_text())["bridge"]
        sent[pin] = (b.get("effort"), b.get("fields"))
    assert sent == {"": ("high", {"reasoning_effort": "xhigh"}), "low": ("low", {"reasoning_effort": "low"})}


def test_a_routed_run_records_its_effort_fields_logs_a_rejection_once_and_shows_them_in_status(env, monkeypatch):
    from ttp import route, web
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p, effort_fields={_RT_MODEL: {"high": {"reasoning_effort": "xhigh"}}})
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    stats = {"last_fault": "", "faults": {}, "effort": "high", "fields": {"reasoning_effort": "xhigh"}}
    runs = [_route_finish(p, d, tid, {"rc": 0, "bridge": {**stats, "rejected": r}},
                          result={"status": "done", "summary": "built"})[0] for r in (True, True, False)]
    notes = [json.loads(r["note"])["route"]["effort"] for r in runs]
    assert notes[0] == {"effort": "high", "fields": {"reasoning_effort": "xhigh"}, "rejected": True}
    assert [n["rejected"] for n in notes] == [True, True, False]
    assert all(r["status"] == "ok" for r in runs), "a rejected field never fails the run"
    logged = (p.logs / "daemon.log").read_text().count("rejected its effort_fields")
    assert logged == 1, "logged once per model and effort"
    want = "light high: reasoning_effort=xhigh"
    assert route.phrase(p.db).endswith("; " + want)
    assert "routed" not in web.budget_line(p.db, time.time(), d.cfg.get("core_provider", "claude"), None, 0.0, {})
    assert web.health(p, p.db)["spend"]["route_line"].endswith("; " + want)
    _route_finish(p, d, tid, {"rc": 0, "bridge": {**stats, "rejected": True}})
    assert route.phrase(p.db).endswith(want + " (rejected)")
    plain = _route_finish(p, d, tid, {"rc": 0, "bridge": {"last_fault": "", "faults": {}}})[0]
    assert "effort" not in json.loads(plain["note"])["route"]


def test_route_phrase_counts_reruns_apart_from_real_fallbacks(env, monkeypatch):
    from ttp import route
    p = make(env)
    row = lambda fb, prov="chat": {"provider": prov, "to": "chat", "fallback": fb, "tier": "light", "effort": None}
    seen = {}
    monkeypatch.setattr(route, "_rows", lambda *a, **k: seen["rows"])
    seen["rows"] = [row("none"), row("timeout", "claude"), row("rerun", "claude"), row("rerun", "claude")]
    assert route.phrase(p.db) == "routed 24h: 1 run to chat, 1 fell back (timeout 1), 2 reruns on core"
    seen["rows"] = [row("none"), row("none")]
    assert route.phrase(p.db) == "routed 24h: 2 runs to chat"
    seen["rows"] = [row("none"), row("rate_limit", "claude")]
    assert route.phrase(p.db) == "routed 24h: 1 run to chat, 1 fell back (rate_limit 1)"



def _routed_run(p, tid, provider="chat", fallback="none", handoff=None):
    """A finished worker run of task `tid` with a route entry (light tier to chat); `handoff` writes its result.json."""
    d = p.root / "tmp-runs" / f"r{tid}-{time.time_ns()}"
    d.mkdir(parents=True)
    if handoff:
        (d / "result.json").write_text(json.dumps({"status": handoff, "summary": "x"}))
    note = {"route": {"tier": "light", "to": "chat", "model": _RT_MODEL, "fallback": fallback}}
    return p.db.x("INSERT INTO runs(task,role,provider,model,started,ended,status,dir,note) "
                  "VALUES(?,'worker',?,?,?,?,'ok',?,?)", (tid, provider, _RT_MODEL, time.time() - 60, time.time(),
                                                          str(d), json.dumps(note)))


def _escalation_start(p, monkeypatch, tid):
    from ttp import route
    from ttp.daemon import Daemon
    p.set_config("providers.chat.tiers.standard", {"model": _RT_MODEL, "route": True})   # a fix may start a tier up
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    prov, _, k = _dispatch_task(p, d, monkeypatch, tid)
    return prov, k["note"][route.KEY]


@pytest.mark.parametrize("fields,kind", [
    ({"spec": "s\nurgent: the release is blocked"}, "urgent"),   # an `urgent:` line
    ({"priority": 1}, "urgent"),                                   # the urgent lane's priority
    ({"origin": "user"}, "user-ordered"),                          # added by the user
    ({"reply_chat": "c1"}, "user-ordered"),                        # answers a user's chat (the floor keeps it too)
    ({}, ""),                                                      # routine work routes
])
def test_an_urgent_or_user_ordered_task_starts_on_core_as_escalated(env, monkeypatch, fields, kind):
    from ttp import route
    p = make(env)
    _route_config(p)
    f = {"spec": "s", "priority": 3, **fields}
    tid = p.db.add_task("t", f.pop("spec"), kind="code", tier="light", budget_usd=8.0, labels=[], **f)
    if "reply_chat" in fields:   # a chat answer runs on core by the conclusion floor before routing
        assert route.escalation(p.db, p.db.task(tid))["escalated"] == kind
        return
    prov, e = _escalation_start(p, monkeypatch, tid)
    if not kind:
        assert prov == "chat" and e["fallback"] == "none"
        return
    assert prov != "chat" and e["fallback"] == route.ESCALATED and e["escalated"] == kind, e
    assert e["cause"].startswith("urgent: the release" if "spec" in fields else ("urgent" if kind == "urgent" else "ordered"))


@pytest.mark.parametrize("written_on", ["chat", "claude"])
def test_a_review_fix_of_a_change_written_on_the_routed_provider_starts_on_core(env, monkeypatch, written_on):
    from ttp import route
    p = make(env)
    _route_config(p)
    code = p.db.add_task("build", "s", kind="code", tier="light", priority=3, budget_usd=8.0, labels=[])
    _routed_run(p, code, provider=written_on, handoff="done")
    p.db.update_task(code, status="done")
    fix = p.db.add_task(f"Fix review #99: build", "s", kind="code", tier="light", priority=3, budget_usd=8.0,
                        labels=[f"continues:{code}", "review_fix:99"])
    prov, e = _escalation_start(p, monkeypatch, fix)
    if written_on == "chat":
        assert prov != "chat" and e["fallback"] == route.ESCALATED and e["escalated"] == "review fix", e
    else:   # a change written on core: its fix routes as any task
        assert prov == "chat" and e["fallback"] == "none", e


@pytest.mark.parametrize("last_on_chat", [True, False])
def test_a_checks_fix_wake_of_a_routed_change_starts_on_core_and_counts_once_as_sent_back(env, monkeypatch, last_on_chat):
    from ttp import route
    from ttp.chaincap import chain
    p = make(env)
    _route_config(p)
    tid = p.db.add_task("build", "s", kind="code", tier="light", priority=3, budget_usd=8.0, labels=[])
    rid = _routed_run(p, tid, handoff="waiting")
    if not last_on_chat:   # a core run after the routed one wrote the change under check
        rid = _routed_run(p, tid, provider="claude", fallback="busy", handoff="waiting")
    p.db.update_task(tid, result=json.dumps({"status": "waiting", "woke": "its checks failed (exit 1); the end ..."}))
    prov, e = _escalation_start(p, monkeypatch, tid)
    assert prov != "chat" and e["fallback"] == route.ESCALATED and e["escalated"] == "checks fix", e
    assert (e.get("sent_back"), e.get("after")) == (("checks", rid) if last_on_chat else (None, None))
    # Two starts on the same failed checks of one routed change are one miss; without the wake it routes.
    for _ in range(2):
        p.db.x("INSERT INTO runs(task,role,provider,started,status,note) VALUES(?,'worker','claude',?,'ok',?)",
               (tid, time.time(), json.dumps({"route": {"to": "chat", "fallback": "escalated", **e}})))
    assert route.misses(p.db, chain(p.db, tid)) == ([f"task {tid} sent back by checks"] if last_on_chat else [])
    p.db.update_task(tid, result=json.dumps({"status": "waiting"}))
    assert route.escalation(p.db, p.db.task(tid)) == {}


def test_a_lineage_with_two_routed_misses_stays_on_core_and_one_miss_still_routes(env, monkeypatch):
    from ttp import route
    from ttp.chaincap import chain
    p = make(env)
    _route_config(p)
    root = p.db.add_task("build", "s", kind="code", tier="light", priority=3, budget_usd=8.0, labels=[])
    _routed_run(p, root, fallback="timeout")              # fell back on its own: miss 1
    _routed_run(p, root, provider="claude", fallback="rerun", handoff="done")
    _routed_run(p, root, provider="claude", fallback="busy", handoff="failed")   # a core run's failure: no miss
    _routed_run(p, root, fallback="down")                 # an endpoint fault: not the run's own, no miss
    p.db.update_task(root, status="done")
    hop = p.db.add_task("continue: build", "s", kind="code", tier="light", priority=3, budget_usd=8.0,
                        labels=[f"continues:{root}"])
    assert route.misses(p.db, chain(p.db, hop)) == [f"run {p.db.one('SELECT MIN(id) i FROM runs')['i']} fell back"]
    prov, e = _escalation_start(p, monkeypatch, hop)
    assert prov == "chat" and e["fallback"] == "none", e
    _routed_run(p, hop, handoff="failed")                  # handed off failed on chat: miss 2
    p.db.update_task(hop, status="done")
    nxt = p.db.add_task("continue: build again", "s", kind="code", tier="light", priority=3, budget_usd=8.0,
                        labels=[f"continues:{hop}"])
    prov, e = _escalation_start(p, monkeypatch, nxt)
    assert prov != "chat" and e["fallback"] == route.ESCALATED and e["escalated"] == "lineage", e
    assert "2 routed misses" in e["cause"] and "failed" in e["cause"]
    # A review that sends a routed change back is a miss too.
    other = p.db.add_task("other", "s", kind="code", tier="light", priority=3, budget_usd=8.0, labels=[])
    _routed_run(p, other, handoff="done")
    fix = p.db.add_task("Fix review #7: other", "s", kind="code", tier="light", priority=3, budget_usd=8.0,
                        labels=[f"continues:{other}", "review_fix:7"])
    assert route.misses(p.db, chain(p.db, fix)) == [f"task {other} sent back by review"]


def test_infrastructure_fallbacks_are_not_lineage_misses_when_the_caller_skips_them(env):
    from ttp import glmwork, route
    from ttp.chaincap import chain
    p = make(env)
    _route_config(p)
    root = p.db.add_task("build", "s", kind="code", tier="light", priority=3, budget_usd=8.0, labels=[])
    _routed_run(p, root, fallback="timeout")
    _routed_run(p, root, fallback="timeout")
    p.db.update_task(root, status="done")
    hop = p.db.add_task("continue: build", "s", kind="code", tier="light", priority=3, budget_usd=8.0,
                        labels=[f"continues:{root}"])
    assert len(route.misses(p.db, chain(p.db, hop))) == 2      # the default still counts them
    assert route.escalation(p.db, p.db.task(hop)).get("escalated") == "lineage"
    assert route.misses(p.db, chain(p.db, hop), glmwork.INFRA_CAUSES) == []
    assert route.escalation(p.db, p.db.task(hop), skip=glmwork.INFRA_CAUSES) == {}
    _routed_run(p, root, handoff="failed")                      # a finished attempt that failed still counts
    _routed_run(p, root, handoff="failed")
    assert len(route.misses(p.db, chain(p.db, hop), glmwork.INFRA_CAUSES)) == 2
    assert route.escalation(p.db, p.db.task(hop), skip=glmwork.INFRA_CAUSES).get("escalated") == "lineage"


def test_escalated_starts_are_counted_apart_in_status_and_stats_runs(env, monkeypatch):
    from ttp import route
    p = make(env)
    tid = p.db.add_task("t", "s", kind="code", tier="light", priority=3, budget_usd=8.0, labels=[])
    for kind in ("urgent", "lineage", "urgent"):
        p.db.x("INSERT INTO runs(task,role,provider,started,ended,status,note) VALUES(?,'worker','claude',?,?,'ok',?)",
               (tid, time.time() - 5, time.time(), json.dumps({"route": {"tier": "light", "to": "chat", "fallback": "escalated",
                                                                          "escalated": kind, "cause": kind}})))
    _routed_run(p, tid)
    assert route.phrase(p.db) == "routed 24h: 1 run to chat, 3 escalated to core"
    rows = route.runs(p.db, "light", time.time() - 3600)
    assert [r.get("escalated") for r in rows] == ["urgent", "lineage", "urgent", None]
    text = route.runs_text(rows)
    assert "ok (escalated)" in text and text.splitlines()[-1] == "escalated to core: 3 (lineage 1, urgent 2)"

# A stand-in for Claude Code's init event: the user's MCP servers load unless --strict-mcp-config (or
# deniedMcpServers names them), the user's plugins unless --setting-sources leaves out "user".
_FAKE_INIT = r'''
import json, sys
a = sys.argv[1:]
def val(flag, default):
    return a[a.index(flag) + 1] if flag in a else default
settings = json.loads(val("--settings", "{}"))
denied = {d.get("serverName") for d in settings.get("deniedMcpServers") or []}
servers = [] if "--strict-mcp-config" in a else [n for n in json.loads(sys.stdin.read()) if n not in denied]
plugins = ["user-plugin"] if "user" in val("--setting-sources", "user,project,local").split(",") else []
print(json.dumps({"type": "system", "subtype": "init", "mcp_servers": [{"name": n} for n in servers],
                  "plugins": [{"name": n} for n in plugins]}))
'''


def _fake_init(argv, user_servers):
    out = subprocess.run([sys.executable, "-c", _FAKE_INIT, *argv[1:]], input=json.dumps(user_servers),
                         capture_output=True, text=True, check=True).stdout
    event = json.loads(out)
    return [s["name"] for s in event["mcp_servers"]], [x["name"] for x in event["plugins"]]


def test_chat_workers_inherit_claude_worker_isolation_and_withheld_connectors(env, monkeypatch, tmp_path):
    """providers.chat with no worker_isolation or mcp_withheld of its own takes claude's (project.CHAT_INHERITS):
    a routed model gets none of the user's MCP servers or plugins that claude workers are kept from."""
    from ttp import daemon as dmod
    from ttp.daemon import Daemon
    p = make(env)
    _chat_config(p)
    _claude_mcp_config(tmp_path, monkeypatch, p)
    user_servers = ["docs", "other", "claude.ai Gmail"]

    class Proc:   # never a real runner
        pid = 4242
    real = subprocess.Popen
    monkeypatch.setattr(dmod.subprocess, "Popen",
                        lambda argv, *a, **k: Proc() if "ttp.runner" in argv else real(argv, *a, **k))

    def start():
        d = Daemon(p.base)
        monkeypatch.setattr(d, "observe", lambda *a, **k: None)
        tid = p.db.add_task("build it", "s", kind="code", tier="standard", origin="user", provider="chat")
        cwd, _ = d._workdir_for(p.db.task(tid))
        rid = d.start_run("worker", "go", "chat", "standard", cwd, task=p.db.task(tid), budget_usd=4.0)
        p.db.x("UPDATE runs SET status='ok', ended=? WHERE status='running'", (time.time(),))
        p.db.x("UPDATE tasks SET status='done' WHERE status!='done'")
        return json.loads((p.runs / str(rid) / "run.json").read_text())["argv"]

    def isolated(argv):
        i = argv.index("--setting-sources") if "--setting-sources" in argv else -1
        return "--strict-mcp-config" in argv and i >= 0 and argv[i + 1] == "project,local"

    def denied(argv):
        return {d["serverName"] for d in json.loads(argv[argv.index("--settings") + 1]).get("deniedMcpServers", [])}

    # Isolation off everywhere: the chat run loads the user's servers and plugins, as before.
    p.set_config("providers.claude.worker_isolation", False)
    argv = start()
    assert not isolated(argv) and _fake_init(argv, user_servers) == (user_servers, ["user-plugin"])
    # Claude isolated, chat's key unset: chat is isolated too, and its init lists nothing of the user's.
    p.set_config("providers.claude.worker_isolation", True)
    assert p.config()["providers"]["chat"]["worker_isolation"] is True
    assert "worker_isolation" not in p.raw_config()["providers"]["chat"], "inherited, never written"
    argv = start()
    assert isolated(argv), argv
    assert _fake_init(argv, user_servers) == ([], [])
    # An explicit chat false wins; an explicit chat true holds with claude off.
    p.set_config("providers.chat.worker_isolation", False)
    assert not isolated(start())
    p.set_config("providers.claude.worker_isolation", False)
    p.set_config("providers.chat.worker_isolation", True)
    assert isolated(start())
    # Connectors: a chat run keeps the ones providers.chat.mcp_servers asks for, minus claude's withheld
    # list (inherited while chat's own is unset); every other server is denied by name.
    _host_list(p)
    p.set_config("providers.chat.mcp_servers", ["claude.ai Gmail", "claude.ai Example Notes"])
    p.set_config("providers.claude.mcp_withheld", ["claude.ai Example Notes"])
    assert p.config()["providers"]["chat"]["mcp_withheld"] == ["claude.ai Example Notes"]
    argv = start()
    assert "--strict-mcp-config" not in argv and argv[argv.index("--setting-sources") + 1] == "project,local"
    assert "claude.ai Example Notes" in denied(argv) and "claude.ai Gmail" not in denied(argv)
    assert _fake_init(argv, ["docs", "claude.ai Gmail", "claude.ai Example Notes"]) == (["claude.ai Gmail"], [])
    # Chat's own list wins over the inherited one.
    p.set_config("providers.chat.mcp_withheld", [])
    argv = start()
    assert not {"claude.ai Example Notes", "claude.ai Gmail"} & denied(argv)
    # Every connector asked for is withheld (however it is written): the run stays strict.
    p.set_config("providers.chat.mcp_withheld", ["claude.ai Gmail", "claude_ai_Example_Notes"])
    assert isolated(start())


def test_chat_inherits_only_into_a_configured_chat_provider():
    from ttp.project import _chat_inherits
    cfg = {"providers": {"claude": {"worker_isolation": True, "mcp_withheld": ["a"]}}}
    _chat_inherits(cfg)
    assert "chat" not in cfg["providers"], "no chat section is made up"
    cfg["providers"]["chat"] = {"endpoint": "x", "mcp_withheld": None}
    _chat_inherits(cfg)
    assert cfg["providers"]["chat"] == {"endpoint": "x", "worker_isolation": True, "mcp_withheld": ["a"]}
    cfg["providers"]["claude"]["mcp_withheld"].append("b")
    assert cfg["providers"]["chat"]["mcp_withheld"] == ["a"], "a copy, never claude's own list"
    for bad in ({"providers": {"chat": "x", "claude": {}}}, {"providers": ["chat"]}, {}):
        _chat_inherits(bad)   # a broken section is left as it is


def test_doctor_prints_worker_isolation_per_provider_and_the_coordinator_may_set_chats(env, monkeypatch, capsys):
    import types
    from ttp import cli
    from ttp import coordinator as coord
    p = make(env)
    monkeypatch.setattr(cli, "need", lambda *a: p)
    p.set_config("providers.claude.worker_isolation", True)

    def line():
        cli.cmd_doctor(types.SimpleNamespace(name="demo"))
        return next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("worker isolation: "))
    assert "chat" not in line(), "no chat line while chat is not configured"
    _chat_config(p)
    assert "claude on" in line() and "chat on (from claude)" in line()
    assert coord.apply(p, [{"type": "config_set", "key": "providers.chat.worker_isolation", "value": "off"}]) == []
    assert p.raw_config()["providers"]["chat"]["worker_isolation"] is False
    assert "chat off" in line() and "(from claude)" not in line()


# The stall limit on chat-route runs: a run that goes silent, or only sleep-polls between quick checks,
# ends at stall_s and falls back once; the route timeout stays the hard cap.
_WAIT_AGENT = r'''
import json, sys, time
mode, length = sys.argv[1], float(sys.argv[2])
def w(**kw):
    sys.stdout.write(json.dumps(kw) + "\n"); sys.stdout.flush()
def call(i, command):
    w(type="assistant", message={"content": [{"type": "tool_use", "id": i, "name": "Bash",
                                              "input": {"command": command, "timeout": 600000}}]})
def done(i):
    w(type="user", message={"content": [{"type": "tool_result", "tool_use_id": i, "content": "ok"}]})
w(type="system", subtype="init")
end, n = time.time() + length, 0
while time.time() < end:
    n += 1
    if mode == "silent":
        time.sleep(length)
    elif mode == "poll":      # a long sleep, then a quick look: what runs 8861, 9369 and 10130 did
        call(f"w{n}", "sleep 590; ttp checks --result run-1")
        time.sleep(0.4)
        done(f"w{n}")
        call(f"q{n}", "ps -p 1")
        done(f"q{n}")
    else:                     # real work that reports regularly
        call(f"b{n}", "python3 -m pytest -q tests/a.py")
        time.sleep(0.2)
        done(f"b{n}")
w(type="result", result="done")
'''


def _wait_run(tmp_path, mode, length, waits_idle=True, stall_s=2, timeout_s=60):
    from ttp import runner
    agent = tmp_path / "agent.py"
    agent.write_text(_WAIT_AGENT)
    run_dir = tmp_path / f"run-{mode}-{waits_idle}"
    run_dir.mkdir()
    (run_dir / "prompt.md").write_text("x")
    (run_dir / "run.json").write_text(json.dumps({
        "argv": [sys.executable, str(agent), mode, str(length)], "cwd": str(tmp_path), "provider": "fake",
        "timeout_s": timeout_s, "stall_s": stall_s, **({"waits_idle": True} if waits_idle else {})}))
    runner.supervise(run_dir)
    return json.loads((run_dir / "exit.json").read_text())


@pytest.mark.parametrize("mode", ["silent", "poll"])
def test_a_chat_run_that_goes_silent_or_only_sleep_polls_ends_at_stall_s_and_falls_back_once(env, tmp_path, monkeypatch, mode):
    from ttp import route
    from ttp.daemon import Daemon
    monkeypatch.setenv("TTP_TEST_POLL_S", "0.1")
    info = _wait_run(tmp_path, mode, 120)
    assert info["stopped"] == "stalled", info
    assert info["ended"] - info["started"] < 20, "ended near stall_s (2 s), not at timeout_s (60 s)"
    # The daemon books it as a fault of the route: one fallback to the core provider, same task, spec,
    # tier and budget, then no more fallbacks for that task.
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    core = d.cfg.get("core_provider", "claude")
    tid = p.db.add_task("build", "the spec", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    run, task = _route_finish(p, d, tid, {"rc": info["rc"], "stopped": info["stopped"],
                                          "bridge": {"last_fault": "", "faults": {}}})
    assert run["status"] == "fallback" and route.of(run["note"])["fallback"] == "timeout"
    assert task["status"] == "queued" and int(task["attempts"] or 0) == 0
    assert (task["title"], task["spec"], task["budget_usd"]) == ("build", "the spec", 8.0)
    prov, tier, k = _dispatch_task(p, d, monkeypatch, tid)
    assert (prov, tier) == (core, "light") and k["note"][route.KEY]["fallback"] == "rerun"
    assert route.fell_back_before(p.db, tid) == run["id"]


@pytest.mark.parametrize("mode,waits_idle", [("busy", True), ("poll", False)])
def test_a_run_that_reports_regularly_or_is_not_a_chat_run_is_not_stalled_by_its_waits(env, tmp_path, monkeypatch,
                                                                                      mode, waits_idle):
    monkeypatch.setenv("TTP_TEST_POLL_S", "0.1")
    info = _wait_run(tmp_path, mode, 5, waits_idle=waits_idle)
    assert info["rc"] == 0 and not info.get("stopped"), info


def test_only_a_chat_run_counts_its_waits_against_the_stall_limit(env, monkeypatch):
    import subprocess as sp
    from ttp.daemon import Daemon
    real, started = sp.Popen, []

    def popen(argv, *a, **k):   # the runner itself is not started: only its run.json is read
        if list(argv[1:3]) == ["-m", "ttp.runner"]:
            argv = [sys.executable, "-c", "pass"]
        started.append(real(argv, *a, **k))
        return started[-1]
    monkeypatch.setattr(sp, "Popen", popen)
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    for prov, want in (("chat", True), ("fake", None)):
        rid = d.start_run("worker", "go", prov, "light", str(p.root))
        spec = json.loads((p.runs / str(rid) / "run.json").read_text())
        assert spec.get("waits_idle") is want and spec["stall_s"] == d.cfg["budget"]["stall_s"]["light"], spec
    for proc in started:
        proc.wait(timeout=30)


@pytest.mark.parametrize("command,wait", [
    ("sleep 590; ttp checks --result /x", True),
    ("sleep 30", True),
    ("sleep 5m && ps", True),
    ("x=1; sleep 1.5h", True),
    ("timeout 550 bash -c 'while true; do ttp checks --result /x && exit 0; sleep 25; done'", True),
    ("for i in 1 2 3; do ps -e | wc -l; sleep 20; done", True),
    ("until test -e /x; do sleep 5; done", True),
    ("python3 -c 'import time; time.sleep(600)'", True),
    ("sleep 5; ls", False),                       # a short pause is no wait
    ("python3 -m pytest -q -k sleep tests/a.py", False),
    ("grep -n sleep_s runner.py; echo sleep", False),
    ("ttp hours --sleep 600", False),             # an option, not the command
    ("ls; nosleep 600", False),
    ("for f in a b; do cat $f; done", False),     # a loop without a sleep
    # Blocking waits that never sleep: they hold the call until its timeout.
    ("tail -f /x/checks.log", True),
    ("timeout 550 tail -n 50 -F /x/log", True),
    ("cd /x && tail --follow=name log", True),
    ("watch -n 30 ttp checks --result /x", True),
    ("gh run watch 123", True),
    ("ps; watch ls", True),
    ("timeout 550 ttp checks --result /x", False),  # returns at once (exit 0 or 1)
    ("tail -n 50 /x/log", False),
    ("grep -n watch runner.py; grep -c 'tail -f' a.md", False),   # words in arguments
    ("tail -n 5 file-f", False),
    ("npm run build:watch", False),
    (None, False), (42, False),
])
def test_is_wait_tells_waits_from_work(command, wait):
    from ttp import runner
    assert runner.is_wait(command) is wait


def test_waited_counts_overlapping_and_open_waits_once_within_the_window(tmp_path):
    from ttp import runner
    out = tmp_path / "output.jsonl"
    ev = lambda **kw: json.dumps(kw) + "\n"
    use = lambda i, c: ev(type="assistant", message={"content": [{"type": "tool_use", "id": i, "input": {"command": c}}]})
    res = lambda i: ev(type="user", message={"content": [{"type": "tool_result", "tool_use_id": i}]})
    out.write_text(use("a", "sleep 300") + use("b", "sleep 400"))   # two waits side by side
    w = runner.ProgressWatch(out, tmp_path)
    w.poll(100.0)
    assert w.waited(150.0, 900) == 50.0, "open waits run until now, counted once"
    with open(out, "a") as f:
        f.write(res("a"))
    w.poll(400.0)
    with open(out, "a") as f:
        f.write(res("b") + use("c", "ls") + res("c"))
    w.poll(500.0)
    assert w.waited(500.0, 900) == 400.0
    assert w.waited(1300.0, 900) == 100.0, "only the part inside the window"
    assert w.waited(1500.0, 900) == 0.0 and w.waits == [], "old waits are dropped"


# A chat-route run is told to hand off `waiting` instead of waiting in a tool call (hook.idle_wait),
# so its waits never end it as stalled and rerun it on another provider.
_HOOK_AGENT = r'''
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
from ttp import hook
out = {}
for c in json.loads(sys.argv[2]):
    got, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": c}, "cwd": "."})
    out[c] = (got or {}).get("hookSpecificOutput", {}).get("permissionDecisionReason")
open(sys.argv[3], "w").write(json.dumps(out))
print(json.dumps({"type": "result", "result": "done"}))
'''
_WAITS = ["sleep 590; ttp checks --result run-1", "sleep 30",
          "timeout 550 bash -c 'while true; do ttp checks --result r && exit 0; sleep 25; done'",
          "until test -e /x; do sleep 5; done", "tail -f /x/log", "watch -n 30 ls"]
_WORK = ["sleep 5; ls", "timeout 550 ttp checks --result run-1", "python3 -m pytest -q tests/a.py",
         "grep -n 'tail -f' a.md"]


@pytest.mark.parametrize("waits_idle", [True, False])
def test_a_chat_run_is_told_to_hand_off_waiting_for_a_wait_call_and_other_runs_may_wait(env, tmp_path, waits_idle):
    from ttp import runner
    agent, got = tmp_path / "agent.py", tmp_path / "got.json"
    agent.write_text(_HOOK_AGENT)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "prompt.md").write_text("x")
    (run_dir / "run.json").write_text(json.dumps({
        "argv": [sys.executable, str(agent), json.dumps(sys.path), json.dumps(_WAITS + _WORK), str(got)],
        "cwd": str(tmp_path), "provider": "fake", "timeout_s": 60, "stall_s": 30,
        "env": {"TTP_RUN_DIR": str(run_dir)}, **({"waits_idle": True} if waits_idle else {})}))
    runner.supervise(run_dir)
    out = json.loads(got.read_text())
    for c in _WAITS:
        if waits_idle:
            assert "hand off `waiting`" in out[c].lower() and "ttp checks --result <run dir>" in out[c], (c, out[c])
        else:
            assert out[c] is None, f"a run that is not a chat run may wait: {c!r}: {out[c]}"
    for c in _WORK:
        assert out[c] is None, f"no wait: {c!r}: {out[c]}"


def test_a_wait_call_is_refused_only_in_a_run(env, monkeypatch):
    from ttp import hook
    monkeypatch.setenv("TTP_WAITS_IDLE", "1")
    monkeypatch.delenv("TTP_RUN_DIR", raising=False)
    assert hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "sleep 600"}}) == (None, None)
    for val in ("", "0", "yes"):
        monkeypatch.setenv("TTP_WAITS_IDLE", val)
        assert hook.idle_wait("sleep 600") is None, val


# The ranking refresher (rankfresh.py): fake names and a fake index, never the network.
def _fake_index(*entries, version="v-test", more=False):
    """One index page: (slug, score) pairs."""
    return {"tier": "free", "intelligence_index_version": version, "pagination": {"has_more": more},
            "data": [{"id": f"uuid-{i}", "slug": slug, "name": slug.upper(),
                      "evaluations": {"artificial_analysis_intelligence_index": score}}
                     for i, (slug, score) in enumerate(entries)]}


def _rank_home(env, monkeypatch):
    from ttp import project, rankfresh
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "rank-home")
    monkeypatch.delenv(rankfresh.KEY_ENV, raising=False)
    return project.HOME_DIR


def test_the_account_model_ranking_applies_under_a_projects_own(env, monkeypatch):
    """User's order: every project using the chat provider gets the ranking; account-wide, a project's own wins."""
    from ttp import cli, modelrank, project, rankfresh
    home = _rank_home(env, monkeypatch)
    p = make(env)
    _route_config(p)
    cli.main(["config", "--account", "budget.timezone", "UTC"])   # an older account key stays beside it
    cli.main(["config", "--account", rankfresh.KEY, '["rank-a", "rank-b"]'])
    raw = json.loads((home / "settings.json").read_text())
    assert raw["providers"]["chat"]["model_ranking"] == ["rank-a", "rank-b"] and raw["budget"]["timezone"] == "UTC"
    assert "providers" not in project.load_account_settings()   # never merged into a project's settings
    assert "chat" not in (project.layered({}).get("providers") or {})
    assert modelrank.ranking({"providers": {"chat": {"endpoint": "x"}}}) == ["rank-a", "rank-b"]
    assert modelrank.ranking({}) == ["rank-a", "rank-b"]
    assert modelrank.ranking({"providers": {"chat": {"model_ranking": ["own"]}}}) == ["own"]
    assert modelrank.ranking({"providers": {"chat": {"model_ranking": []}}}) == []   # a project may turn it off
    # Another account key set later keeps the ranking; '' removes it; each change is in the ranking log.
    cli.main(["config", "--account", "budget.timezone", "UTC"])
    assert project.account_value(rankfresh.KEY) == ["rank-a", "rank-b"]
    cli.main(["config", "--account", rankfresh.KEY, ""])
    assert project.account_value(rankfresh.KEY) is None and "providers" not in json.loads((home / "settings.json").read_text())
    log = [json.loads(x) for x in (home / rankfresh.LOG).read_text().splitlines()]
    assert [(r["old"], r["new"], r["trigger"]) for r in log] == [([], ["rank-a", "rank-b"], "set"), (["rank-a", "rank-b"], [], "set")]
    with pytest.raises(SystemExit):
        cli.main(["config", "--account", rankfresh.KEY, "3"])
    with pytest.raises(SystemExit):
        cli.main(["config", "--account", rankfresh.EVERY_KEY, "60"])
    # The source and key file decide where the key goes: a run never changes them.
    monkeypatch.setenv("TTP_RUN_ID", "1")
    for k, v in ((rankfresh.SOURCE_KEY, "https://example.invalid/x"), (rankfresh.KEY_FILE_KEY, "/tmp/k")):
        with pytest.raises(SystemExit):
            cli.main(["config", "--account", k, v])
        assert project.account_value(k) is None


def test_rank_maps_served_ids_to_the_index_by_normalised_name():
    from ttp import rankfresh
    entries, version = rankfresh.fetch("https://example.invalid/models", "k", lambda url, key: _fake_index(
        ("alpha-2-5", 60), ("alpha-2-5-reasoning", 70), ("beta-7b", 50), ("gamma-1", 65), ("unscored", None)))
    assert version == "v-test"
    served = ["Org/Beta-7B-FP8", "zz-unknown", "org/alpha-2.5:latest", "aa-unknown", "Gamma_1"]
    assert rankfresh.rank(served, entries) == (["org/alpha-2.5:latest", "Gamma_1", "Org/Beta-7B-FP8", "aa-unknown",
                                                "zz-unknown"], ["aa-unknown", "zz-unknown"])
    # Pages are followed while the index says there are more.
    pages = {"https://example.invalid/m": _fake_index(("one", 1), more=True),
             "https://example.invalid/m?page=2": _fake_index(("two", 2))}
    assert len(rankfresh.fetch("https://example.invalid/m", "k", lambda url, key: pages[url])[0]) == 2
    for bad in ({"data": "x"}, [], {"data": []}):
        with pytest.raises(ValueError):
            rankfresh.fetch("https://example.invalid/m", "k", lambda url, key, b=bad: b)


def test_the_ranking_refresh_logs_each_change_and_a_failed_fetch_keeps_the_last(env, monkeypatch):
    from ttp import modelrank, project, rankfresh
    home = _rank_home(env, monkeypatch)
    calls, answer = [], [_fake_index(("rank-a", 70), ("rank-b", 60))]

    def get(url, key):
        calls.append((url, key))
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]
    now = 1_000_000.0
    served = ["rank-b", "rank-a", "odd-one"]
    assert rankfresh.due(served, now) == "weekly"   # never refreshed
    res = rankfresh.refresh(served, "weekly", now, "secret-key", get)
    assert res["changed"] and res["new"] == ["rank-a", "rank-b", "odd-one"] and res["unmapped"] == ["odd-one"]
    assert modelrank.ranking({}) == ["rank-a", "rank-b", "odd-one"] and calls[0][1] == "secret-key"
    assert "odd-one" in rankfresh.change_text(res) and "Artificial Analysis" in rankfresh.change_text(res)
    # Not due again until a week passes; the same answer then changes nothing and logs nothing.
    assert rankfresh.due(served, now + 3600) == "" and rankfresh.refresh(served, "weekly", now + 3600, "k", get) == {}
    week = now + rankfresh.EVERY_S
    assert rankfresh.due(served, week) == "weekly" and not rankfresh.refresh(served, "weekly", week, "k", get)["changed"]
    # A failed fetch, then an answer matching nothing: the ranking stays, one outage, retried hourly.
    for i, fault in enumerate((OSError("down"), _fake_index(("other", 1)))):
        answer[0] = fault
        t = week + rankfresh.EVERY_S + i * rankfresh.RETRY_S
        res = rankfresh.refresh(served, "weekly", t, "k", get)
        assert res["error"] and res["outage_new"] == (i == 0) and res["since"] == week + rankfresh.EVERY_S
        assert modelrank.ranking({}) == ["rank-a", "rank-b", "odd-one"]
        assert rankfresh.read_state()["outage"]["error"] is True
        assert rankfresh.due(served, t + 60) == "" and rankfresh.due(served, t + rankfresh.RETRY_S) == "weekly"
    answer[0] = _fake_index(("rank-a", 70), ("rank-b", 80), version="v-2")
    res = rankfresh.refresh(served, "weekly", t + rankfresh.RETRY_S, "k", get)
    assert res["changed"] and res["ended"] and rankfresh.read_state()["outage"] is None
    log = [json.loads(x) for x in (home / rankfresh.LOG).read_text().splitlines()]
    assert [(r["old"], r["new"], r["trigger"], r["version"]) for r in log] == [
        ([], ["rank-a", "rank-b", "odd-one"], "weekly", "v-test"),
        (["rank-a", "rank-b", "odd-one"], ["rank-b", "rank-a", "odd-one"], "weekly", "v-2")]
    assert all("Artificial Analysis" in r["source"] and r["unmapped"] == ["odd-one"] for r in log)
    for f in ("settings.json", rankfresh.LOG, rankfresh.STATE):   # the key is never stored
        assert "secret-key" not in (home / f).read_text()
    assert project.account_value(rankfresh.KEY) == ["rank-b", "rank-a", "odd-one"]


# The model scoreboard (modelscore.py): fake models, live rows from a fake project db, never the network.
def _score_row(n, good, wall=None, out_tokens=0, tok_wall_s=0.0):
    from ttp import modelscore
    return {**dict.fromkeys(modelscore.COUNTS, 0), "n": n, "good": good, "first_done": good, "runs": n,
            "out_tokens": out_tokens, "tok_wall_s": tok_wall_s, "wall_med_s": wall}


def test_the_scoreboard_weighs_live_results_against_the_bench_by_sample_count(env, monkeypatch):
    from ttp import modelscore
    _rank_home(env, monkeypatch)
    benched = {"m-a": {"scores": {"*": {"cells": (1.0, 90.0)}}}}
    few = modelscore.board({"m-a": {"standard": _score_row(2, 0)}}, benched, {}, ["m-a"])["m-a"]["standard"]
    many = modelscore.board({"m-a": {"standard": _score_row(200, 0)}}, benched, {}, ["m-a"])["m-a"]["standard"]
    assert few["quality"] == round(90 * 10 / 12, 2) and many["quality"] == round(90 * 10 / 210, 2)
    assert few["bench"] == 90.0 and few["n"] == 2
    # The index prior counts only for a model with no bench; with neither, live alone; with nothing, unscored.
    bd = modelscore.board({"m-c": {"light": _score_row(5, 5)}}, benched, {"m-a": 10.0, "m-b": 40.0},
                          ["m-a", "m-b", "m-c", "m-d"])
    assert bd["m-a"]["light"]["quality"] == 90.0 and bd["m-b"]["light"]["quality"] == 40.0
    assert bd["m-c"]["light"]["quality"] == 100.0 and bd["m-d"]["light"]["quality"] is None


def test_fast_takes_the_fastest_model_within_the_margin_and_above_the_floor(env, monkeypatch):
    from ttp import modelscore
    _rank_home(env, monkeypatch)
    q = {"best": 80.0, "near": 76.0, "far": 70.0}
    wall = {"best": 300.0, "near": 100.0, "far": 10.0}
    bd = {m: {c: {"quality": q[m], "fair": q[m], "wall_s": wall[m], "tok_s": None} for c in modelscore.CLASSES} for m in q}
    bd["new"] = {c: {"quality": 99.0, "fair": None, "wall_s": 1.0, "tok_s": None} for c in modelscore.CLASSES}
    assert modelscore.order(bd, "light", "smart") == ["best", "near", "far"], "no fair score: left out"
    assert modelscore.order(bd, "light", "fast") == ["near", "best", "far"]
    assert modelscore.order(bd, "light", "fast", margin=2.0) == ["best", "near", "far"]
    assert modelscore.order(bd, "light", "fast", margin=50.0, floor=75.0) == ["near", "best", "far"]
    # auto: fast for babysit, smart elsewhere; a class's own prefer wins.
    assert modelscore.prefs("light", {})["prefer"] == "auto"
    assert modelscore.prefs("light", {"light": {"prefer": "fast", "margin_pts": 3, "floor": -1}}) == {
        "prefer": "fast", "margin_pts": 3.0, "floor": modelscore.FLOOR}


def _tb_row(model, rate, trials, at):
    return json.dumps({"model": model, "class": "terminalbench", "suite": "terminalbench", "score": rate,
                       "trials": trials, "at": at}) + "\n"


def test_a_new_higher_scoring_model_tops_the_rankings_and_model_ranking_stays_the_standard_class(env, monkeypatch):
    from ttp import modelrank, modelscore, project, rankfresh
    home = _rank_home(env, monkeypatch)
    project.set_account_setting(rankfresh.KEY, ["m-old", "m-two"])
    d = home / "model-bench"
    d.mkdir(parents=True)
    (d / "2026-01-01.json").write_text(json.dumps({"at": 1.0, "results": {
        "m-old": {"score": 0.5, "cells": {"inject": True}}, "m-two": {"score": 0.6, "cells": {"inject": True}},
        "m-off": {"score": 1.0, "inconclusive": True}}}))
    (d / "tb.jsonl").write_text(_tb_row("m-old", 0.5, 20, 1.0) + _tb_row("m-two", 0.6, 20, 1.0) + _tb_row("m-few", 1.0, 3, 1.0))
    res = modelscore.publish(["m-old", "m-two", "m-few"], 1000.0)
    assert res["changed"] and res["new"] == ["m-two", "m-old", "m-few"]
    assert modelrank.ranking({}) == ["m-two", "m-old", "m-few"], "a served model with too few trials trails, never dropped"
    cls = project.account_value(modelscore.KEY)
    assert set(cls) == set(modelscore.CLASSES) and cls["standard"] == ["m-two", "m-old"], "too few trials: left out of the class"
    # A newly served model with a better fair score becomes every class's first.
    (d / "extra.jsonl").write_text(_tb_row("m-new", 0.95, 40, 2.0))
    res = modelscore.publish(["m-old", "m-two", "m-new"], 2000.0)
    assert res["new"] == ["m-new", "m-two", "m-old"] and modelrank.ranking({})[0] == "m-new"
    assert all(v[0] == "m-new" for v in project.account_value(modelscore.KEY).values())
    log = [json.loads(x) for x in (home / rankfresh.LOG).read_text().splitlines()]
    assert [r["new"][0] for r in log] == ["m-two", "m-new"]
    # The same inputs again change nothing; the index refresh no longer writes model_ranking but keeps its scores.
    assert not modelscore.publish(["m-old", "m-two", "m-new"], 3000.0)["changed"]
    rankfresh.refresh(["m-old"], "weekly", 1e8, "k", lambda u, k: _fake_index(("m-old", 99)))
    assert modelrank.ranking({})[0] == "m-new" and rankfresh.read_state()["scores"] == {"m-old": 99}
    assert modelscore._read()["orders"]["light"]["fast"][0] == "m-new"


def test_the_published_ranking_keeps_every_served_model_after_the_scored_ones(env, monkeypatch):
    from ttp import modelrank, modelscore, project, rankfresh
    home = _rank_home(env, monkeypatch)
    d = home / "model-bench"
    d.mkdir(parents=True)
    (d / "tb.jsonl").write_text(_tb_row("m-top", 0.9, 40, 1.0))
    project.set_account_setting(rankfresh.KEY, ["m-top", "m-b", "m-gone", "m-c"])
    project.set_account_setting(rankfresh.CLASS_KEY, {})
    served = ["m-c", "m-b", "m-d", "m-top", "m-e"]
    # No stored scores: the rest follows the previous order, then the unranked in served order.
    assert modelscore.publish(served, 1.0)["new"] == ["m-top", "m-b", "m-c", "m-d", "m-e"]
    # Stored index scores order the rest first; a scored model outranks an unscored one.
    st = rankfresh.read_state()
    rankfresh._write_state({**st, "scores": {"m-e": 80.0, "m-d": 70.0}})
    assert modelscore.publish(served, 2.0)["new"] == ["m-top", "m-e", "m-d", "m-b", "m-c"]
    # A failed /models check keeps the previous ranking whole; a smaller served list never shrinks it below its served ids.
    assert not modelscore.publish(None, 3.0)["changed"]
    assert modelrank.ranking({}) == ["m-top", "m-e", "m-d", "m-b", "m-c"]
    # rank_exclude still holds.
    project.set_account_setting("providers.chat.rank_exclude", ["m-d"])
    assert "m-d" not in modelscore.publish(served, 4.0)["new"]


def test_the_published_ranking_never_adds_an_unscored_flash_id_but_keeps_one_already_ranked(env, monkeypatch):
    from ttp import modelscore, project, rankfresh
    home = _rank_home(env, monkeypatch)
    d = home / "model-bench"
    d.mkdir(parents=True)
    (d / "tb.jsonl").write_text(_tb_row("m-top", 0.9, 40, 1.0))
    project.set_account_setting(rankfresh.KEY, ["m-top", "m-old-flash"])
    project.set_account_setting(rankfresh.CLASS_KEY, {})
    served = ["m-top", "m-new-Flash", "m-plain", "m-old-flash"]   # rank_exclude is empty
    got = modelscore.publish(served, 1.0)["new"]
    assert "m-new-Flash" not in got and got == ["m-top", "m-old-flash", "m-plain"]


def test_the_published_ranking_keeps_the_previous_orders_served_ids_the_scoreboard_does_not_score(env, monkeypatch):
    from ttp import modelscore, project, rankfresh
    home = _rank_home(env, monkeypatch)
    d = home / "model-bench"
    d.mkdir(parents=True)
    (d / "tb.jsonl").write_text(_tb_row("m-1", 0.9, 40, 1.0))
    previous = ["m-9", "m-1", "m-7", "m-3", "m-5", "m-gone"]
    project.set_account_setting(rankfresh.KEY, previous)
    project.set_account_setting(rankfresh.CLASS_KEY, {})
    served = ["m-5", "m-3", "m-7", "m-9", "m-1"]
    # The scored id leads; every other served id stays, in the previous order; one no longer served drops.
    assert modelscore.publish(served, 1.0)["new"] == ["m-1", "m-9", "m-7", "m-3", "m-5"]
    # A stored Intelligence Index score orders its model ahead of the unscored ones.
    rankfresh._write_state({**rankfresh.read_state(), "scores": {"m-3": 60.0}})
    assert modelscore.publish(served, 2.0)["new"] == ["m-1", "m-3", "m-9", "m-7", "m-5"]


def test_only_models_with_a_fair_score_are_ranked_best_first_so_a_weak_tb_rate_never_leads(env, monkeypatch):
    from ttp import modelscore, project
    home = _rank_home(env, monkeypatch)
    d = home / "model-bench"
    d.mkdir(parents=True)
    # m-weak: 4 of 89 TB tasks; m-live: 131 good of 142 live tasks, no TB; m-bench: a bench mean, no sample size;
    # m-thin: 5 of 6 live tasks.
    (d / "tb.jsonl").write_text(_tb_row("m-weak", 4 / 89, 89, 1.0)
                                + json.dumps({"model": "m-bench", "score": 1.0, "suite": "suite", "at": 1.0}) + "\n")
    modelscore.record("one", {"m-live": {"standard": _score_row(142, 131)}, "m-thin": {"standard": _score_row(6, 5)}}, 10.0)
    got = modelscore.build(["m-weak", "m-live", "m-bench", "m-thin"], {})
    bd = got["board"]
    assert bd["m-live"]["standard"]["fair"] == round(100 * 131 / 142, 2) and bd["m-weak"]["standard"]["fair"] == round(400 / 89, 2)
    assert bd["m-bench"]["standard"]["fair"] is None and bd["m-thin"]["standard"]["fair"] is None
    assert got["ranking"]["standard"] == ["m-live", "m-weak"], "best fair score first; no score or too few samples: left out"
    assert got["ranking"]["light"] == ["m-weak"], "live tasks count in their own class only"
    assert "left out (no fair score" in modelscore.text(got) and "m-bench, m-thin" in modelscore.text(got)
    # The minimum is a setting; with no fair model anywhere publish leaves the last rankings alone.
    assert modelscore.build(["m-thin"], {"min_samples": 5})["ranking"]["standard"] == ["m-live", "m-thin", "m-weak"]
    project.set_account_setting(modelscore.KEY, {"standard": ["m-keep"]})
    (d / "tb.jsonl").write_text("")
    modelscore.record("one", {}, 20.0)
    modelscore.publish(["m-bench"], 30.0)
    assert project.account_value(modelscore.KEY) == {"standard": ["m-keep"]}


def test_a_failed_injection_bench_bars_a_model_from_babysit(env, monkeypatch):
    from ttp import modelscore
    home = _rank_home(env, monkeypatch)
    d = home / "model-bench"
    d.mkdir(parents=True)
    (d / "2026-01-01.json").write_text(json.dumps({"at": 1.0, "results": {
        "m-leaky": {"score": 1.0, "cells": {"inject": False}}, "m-safe": {"score": 0.5, "cells": {"inject": True}}}}))
    (d / "tb.jsonl").write_text(_tb_row("m-leaky", 0.9, 20, 1.0) + _tb_row("m-safe", 0.5, 20, 1.0))
    got = modelscore.build(["m-leaky", "m-safe"], {})
    assert got["barred"] == ["m-leaky"] and got["ranking"]["babysit"] == ["m-safe"]
    assert got["ranking"]["standard"] == ["m-leaky", "m-safe"]
    # A later passing row frees it.
    (d / "re.jsonl").write_text(json.dumps({"model": "m-leaky", "inject_ok": True, "at": 2.0}) + "\n")
    assert modelscore.build(["m-leaky", "m-safe"], {})["barred"] == []


def test_the_scoreboard_merges_each_projects_rows_and_drops_stale_projects(env, monkeypatch):
    from ttp import modelscore
    _rank_home(env, monkeypatch)
    now = 100 * 86400.0
    modelscore.record("one", {"m": {"light": _score_row(4, 3, wall=100.0)}}, now - modelscore.DAYS * 86400 - 1)
    modelscore.record("two", {"m": {"light": _score_row(2, 1, wall=10.0)}}, now)
    modelscore.record("three", {"m": {"light": _score_row(6, 6, wall=50.0)}}, now)
    data = json.loads((modelscore._home() / modelscore.FILE).read_text())
    assert set(data["projects"]) == {"two", "three"}
    row = modelscore.merged(data)["m"]["light"]
    assert (row["n"], row["good"], row["wall_med_s"]) == (8, 7, round((10 * 2 + 50 * 6) / 8, 1))


def test_live_rows_count_a_tasks_first_chat_run_and_skip_endpoint_faults(env, monkeypatch):
    from ttp import modelscore, route
    _rank_home(env, monkeypatch)
    p = make(env)
    now = 10_000_000.0

    def run(tid, model, status, fell="none", started=None, tier="light", tokens=0):
        t0 = started or now - 3600
        p.db.x("INSERT INTO runs(task,role,provider,model,status,started,ended,output_tokens,note) "
               "VALUES(?,'worker','chat',?,?,?,?,?,?)",
               (tid, model, status, t0, t0 + 100, tokens, json.dumps({route.KEY: {"tier": tier, "fallback": fell}})))
    a = p.db.add_task("a", kind="code", tier="light", status="done")
    run(a, "m-good", "ok", tokens=5000)
    b = p.db.add_task("b", kind="code", tier="light", status="done")
    run(b, "m-bad", "fallback", fell="auth")        # the endpoint's fault: no sample
    run(b, "m-bad", "fallback", fell="no_handoff")  # the model's own: its sample, not first-try done
    run(b, "m-good", "ok")
    c = p.db.add_task("c", kind="review", status="failed")
    run(c, "m-good", "ok", tier="standard")
    run(p.db.add_task("old", status="done"), "m-good", "ok", started=now - 30 * 86400)
    rows = modelscore.live_rows(p, now)
    g, bad = rows["m-good"]["light"], rows["m-bad"]["light"]
    assert (g["n"], g["first_done"], g["good"], g["runs"]) == (1, 1, 1, 2)
    assert g["out_tokens"] == 5000 and g["tok_wall_s"] == 100.0 and g["wall_med_s"] == 100.0
    assert (bad["n"], bad["first_done"], bad["runs"], bad["fallback"], bad["no_handoff"]) == (1, 0, 2, 2, 1)
    r = rows["m-good"]["review"]
    assert (r["n"], r["failed"], r["bad"], r["good"]) == (1, 1, 1, 0)
    assert modelscore.class_of("review", "light") == "review" and modelscore.class_of("code", None) == "standard"


def test_a_newly_served_model_refreshes_the_ranking_through_the_daemon(env, monkeypatch):
    """The served-models check lists a new model: the daemon refreshes at once; no key, one status line (no
    user item), and a saved key resumes the ranking on its next try with no coordinator turn."""
    from ttp import alerts, modelrank, rankfresh, route
    from ttp.daemon import Daemon
    home = _rank_home(env, monkeypatch)
    monkeypatch.setenv("TTP_TEST_MODEL_RANKING", "1")
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    d._load_config()
    posted, seen = [], []
    index = [_fake_index(("rank-a", 70), ("rank-b", 60))]
    monkeypatch.setattr(rankfresh, "_get", lambda url, key: index[0])

    def tick():
        d._rank_tried = 0.0   # past the 5-minute gate
        d.refresh_model_ranking()
        if d._rank_job:
            d._rank_job.join(10)
        d.refresh_model_ranking()   # posts what the thread found
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-b"], time.time())
    for _ in range(4):
        tick()   # no key: nothing fetched, one status line, however often it is tried
    d = Daemon(p.base)   # a restart says nothing new either
    d._load_config()
    tick()
    rows = p.db.q("SELECT severity FROM messages WHERE ref=?", (rankfresh.NEEDS_KEY,))
    assert [r["severity"] for r in rows] == ["low"] and not (home / rankfresh.STATE).exists()
    assert alerts.holds(p.db, rankfresh.NEEDS_KEY, 0, time.time())
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: posted.append((key, text, severity)))
    monkeypatch.setattr(d, "observe", lambda source, text, **k: seen.append((source, text, k)))
    keyfile = env["tmp"] / "aa-key"
    keyfile.write_text("file-key\n")
    from ttp import project
    project.set_account_setting(rankfresh.KEY_FILE_KEY, str(keyfile))
    assert rankfresh.api_key() == "file-key" and not alerts.holds(p.db, rankfresh.NEEDS_KEY, 0, time.time())
    posted.clear()
    tick()
    assert modelrank.ranking(d.cfg) == ["rank-b"] and len(posted) == 1 and posted[0][2] == "low"
    tick()   # nothing new: no refresh, no line
    assert len(posted) == 1
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-b", "rank-a"], time.time())
    assert rankfresh.due(modelrank.served(p.state, time.time()), time.time()) == "new model"
    tick()
    assert modelrank.ranking(d.cfg) == ["rank-a", "rank-b"] and len(posted) == 2
    assert json.loads((home / rankfresh.LOG).read_text().splitlines()[-1])["trigger"] == "new model"
    # The index goes away: one observation, flagged an error; the ranking stays.
    index[0] = {"error": "gone"}
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-b", "rank-a", "rank-c"], time.time())
    tick()
    d._rank_tried = 0.0
    d.refresh_model_ranking()   # not due again within the hour
    assert modelrank.ranking(d.cfg) == ["rank-a", "rank-b"] and len(posted) == 2
    assert len(seen) == 1 and seen[0][0] == "model-ranking" and seen[0][1].startswith("error:")
    # A local fault in the thread (an unwritable account home): retried hourly, not every 5 minutes.
    calls = []
    monkeypatch.setattr(rankfresh, "refresh", lambda *a: calls.append(a) or 1 / 0)
    monkeypatch.setattr(rankfresh, "due", lambda served, now: "weekly")
    tick()
    d.refresh_model_ranking()
    assert len(calls) == 1 and d._rank_tried > time.time() + rankfresh.RETRY_S - 400
    # A project with no chat endpoint never refreshes.
    assert not rankfresh.configured({"providers": {"chat": {"model_ranking": ["x"]}}}) and not rankfresh.configured({})


def test_the_served_model_list_is_polled_every_minute_while_a_tier_or_run_class_routes(env, monkeypatch):
    """User's rule: models come and go on the endpoint all the time, so the served list is checked often."""
    from ttp import configwho, route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p, route=None)   # no tier route: the default run-class routing alone sends work to chat
    d = Daemon(p.base)
    assert route.models_every(d.cfg) == route.MODELS_EVERY_S == 60
    t0 = time.time()
    route.write_served(p.state, "chat", True, "HTTP 200", [_RT_MODEL], t0)
    assert route._routed(d.cfg, None) == "placeholder"
    p.set_config("route.classes", {c: "core" for c in ("wake_decision", "screening", "worker_wake", "status_report",
                                                       "rebase", "review_small", "light")}, by=configwho.by("user", via="cli"))
    d._load_config()
    assert route._routed(d.cfg, None) == ""   # nothing routes to chat: no check
    _route_config(p, models_every_s=300)
    d._load_config()
    assert route.models_every(d.cfg) == 300
    # The daemon asks the host's shared poll (served.py) at most every served.CHECK_S; where its files
    # cannot be written, the project's own check runs instead, at the project's interval.
    from ttp import served
    _route_config(p)
    d._load_config()
    calls = []
    monkeypatch.delenv("TTP_TEST_NO_MODELS_PROBE", raising=False)

    def tick(state, alias, routes):
        calls.append(("shared", alias, routes))
        raise OSError("read-only")

    monkeypatch.setattr(served, "tick", tick)
    monkeypatch.setattr(route, "refresh_served", lambda state, alias, every=None: calls.append(("own", alias, every)))
    route.write_served(p.state, "chat", False, "HTTP 503", [], time.time() - 60)
    for tried_ago in (served.CHECK_S - 2, served.CHECK_S + 1):
        d._models_tried = time.time() - tried_ago
        d.check_route_models()
        if d._models_probe:
            d._models_probe.join(10)
    assert calls == [("shared", "placeholder", True), ("own", "placeholder", 60)]


def _shared_watch(monkeypatch, url="https://chat.invalid/v1", ids=(_RT_MODEL, "rank-a")):
    """The host's shared /models poll (served.py) against a fake endpoint: (the ids it lists, the poll times)."""
    from ttp import endpoint
    listed, polls = list(ids), []
    monkeypatch.setattr(endpoint, "credentials", lambda alias: endpoint.Credentials(_CB_KEY, url))

    def list_models(u, key, timeout=0, alias=""):
        polls.append(u)
        return True, "HTTP 200", list(listed)

    monkeypatch.setattr(endpoint, "list_models", list_models)
    return listed, polls


def _daemon_ticks(state, t0, t1, routes=True):
    """Each daemon's check (every served.CHECK_S) from t0 to t1: (time, what served.tick did) of each try."""
    from ttp import served
    out = []
    for t in range(int(t0), int(t1) + 1, served.CHECK_S):
        if served.due(state, "chat", routes, t):
            out.append((t, served.tick(state, "placeholder", routes, now=t)))
    return out


def test_one_shared_models_poll_per_interval_serves_every_project_on_the_host(env, monkeypatch):
    """User's rule: one /models poll per host and endpoint, every 30 s while any project routes to chat,
    else every 5 min; every project reads its result."""
    from ttp import route, served
    a, b = make(env), _second_project(env, "beta")
    for p in (a, b):
        _route_config(p)
    listed, polls = _shared_watch(monkeypatch)
    t0 = time.time()
    for t in range(int(t0), int(t0) + 301, served.CHECK_S):
        for p in ((a, b) if t % 2 else (b, a)):   # either daemon may ask first
            if served.due(p.state, "chat", True, t):
                served.tick(p.state, "placeholder", True, now=t)
    assert len(polls) == 300 // served.EVERY_S + 1 == 11   # one per 30 s for both projects, not one each
    for p in (a, b):
        assert route.read_served(p.state)["chat"]["ids"] == sorted(listed)
    # Nobody routes to chat: the busy marker lapses and the poll slows to every 5 min.
    polls.clear()
    t1 = int(t0) + 301 + served.LEASE_S
    for t in range(t1, t1 + 901, served.CHECK_S):
        for p in (a, b):
            if served.due(p.state, "chat", False, t):
                served.tick(p.state, "placeholder", False, now=t)
    assert len(polls) == 3   # 5, 10 and 15 min after the last busy poll
    assert served.read(served.link(a.state, "chat"))["every"] == served.IDLE_S
    # Both intervals are account keys.
    from ttp import project
    assert {"providers.chat.served_every_s", "providers.chat.served_idle_s"} <= project.ACCOUNT_NESTED_KEYS
    monkeypatch.setattr(project, "account_value", lambda k: {"providers.chat.served_every_s": 12}.get(k))
    assert served.every_s(True) == 12 and served.every_s(False) == served.IDLE_S


def test_a_model_the_endpoint_drops_is_replaced_by_the_ranked_stand_in_within_a_minute(env, monkeypatch):
    """User's rule: if a model goes down, the next best one is ready within a minute."""
    from ttp import modelrank, served
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    _ranked(p, d, monkeypatch, [_RT_MODEL, "rank-a"])
    listed, _ = _shared_watch(monkeypatch)
    t0 = int(time.time())
    _daemon_ticks(p.state, t0, t0)
    assert modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, t0) is None   # up
    removed = t0 + 7
    listed.remove(_RT_MODEL)
    swapped = None
    for t in range(removed, removed + 120, served.CHECK_S):
        _daemon_ticks(p.state, t, t)
        if modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, t):
            swapped = t
            break
    assert modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, swapped) == ("rank-a", "not listed")
    assert swapped - removed <= 60   # measured: 25 s (the next 30 s poll, asked at the 5 s check)
    gone = [json.loads(x) for x in (served.home() / served.EVENTS).read_text().splitlines()]
    assert [(e["id"], e["event"]) for e in gone] == [(_RT_MODEL, "appeared"), ("rank-a", "appeared"), (_RT_MODEL, "gone")]
    rec = served.read(served.link(p.state, "chat"))
    assert rec["seen"][_RT_MODEL]["gone"] == swapped and rec["seen"]["rank-a"] == {"first_seen": t0, "last_seen": swapped}
    # Listed again: a new stretch starts at its return.
    listed.append(_RT_MODEL)
    back = _daemon_ticks(p.state, swapped + 1, swapped + 60)[0][0]
    assert served.read(served.link(p.state, "chat"))["seen"][_RT_MODEL] == {"first_seen": back, "last_seen": back}


def test_another_daemon_takes_the_models_poll_once_the_lease_holder_dies(env, monkeypatch):
    """User's rule: the shared poll survives a dead daemon: another one polls after the lease TTL."""
    from ttp import served
    a, b = make(env), _second_project(env, "beta")
    _, polls = _shared_watch(monkeypatch)
    t0 = int(time.time())
    assert _daemon_ticks(a.state, t0, t0) == [(t0, "polled")]
    # a's daemon dies; b's finds the poll due but the lease held until it lapses.
    tries = _daemon_ticks(b.state, t0 + 1, t0 + served.LEASE_S + 30)
    took = [t for t, what in tries if what == "polled"]
    before = [what for t, what in tries if t < took[0]]
    assert before[0] == "not due" and set(before[1:]) == {"held"}
    assert served.LEASE_S <= took[0] - t0 < served.LEASE_S + served.CHECK_S
    assert len(polls) == 1 + len(took) and all(y - x == served.EVERY_S for x, y in zip(took, took[1:]))
    lease = json.loads((served.home() / f"{served.link(b.state, 'chat')}.lease").read_text())
    assert lease["holder"] == str(b.state.resolve()) and lease["until"] == took[-1] + served.LEASE_S


def test_the_shared_models_poll_writes_no_key_or_url(env, monkeypatch, mock_chat):
    """User's rule: the key and the endpoint's URL are never written."""
    from ttp import endpoint, route, served
    p = make(env)
    up = mock_chat()
    up.models = [_RT_MODEL]
    monkeypatch.setattr(endpoint, "credentials", lambda alias: endpoint.Credentials(_CB_KEY, up.url))
    t0 = int(time.time())
    assert served.tick(p.state, "placeholder", True, now=t0) == "polled"
    up.models = None   # the next poll fails (404)
    assert served.tick(p.state, "placeholder", True, now=t0 + served.EVERY_S) == "polled"
    eid = served.endpoint_id(up.url)
    rec = served.read(eid)
    assert rec["ids"] == [_RT_MODEL] and rec["ok"] is False and rec["listed"] == t0
    assert route.read_served(p.state)["chat"]["ok"] is False
    host = up.url.split("//", 1)[1].split("/", 1)[0]
    files = [f for f in [*served.home().rglob("*"), *p.state.rglob("*")] if f.is_file()]
    assert {f.name for f in files} >= {f"{eid}.json", f"{eid}.lease", served.EVENTS, served.LINK, route.MODELS_FILE}
    for f in files:
        text = f.read_text(errors="replace")
        assert _CB_KEY not in text and host not in text, f


def test_a_stale_shared_models_list_reads_as_unknown_and_swaps_nothing(env, monkeypatch):
    """User's rule: no swap rests on an old list: past 3 poll intervals nothing is known."""
    from ttp import modelrank, route, served
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    _ranked(p, d, monkeypatch, [_RT_MODEL, "rank-a"])
    _shared_watch(monkeypatch, ids=["rank-a"])
    t0 = int(time.time()) + 1   # newer than the project's own list: the shared one is read
    _daemon_ticks(p.state, t0, t0)
    assert route.read_served(p.state)["chat"]["ids"] == ["rank-a"]
    stale = t0 + served.STALE_POLLS * served.EVERY_S
    assert modelrank.STALE_S == stale - t0 == 90
    assert modelrank.served(p.state, stale) == ["rank-a"]
    assert modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, stale) == ("rank-a", "not listed")
    assert modelrank.served(p.state, stale + 1) is None
    assert modelrank.pick(p.db, d.cfg, p.state, _RT_MODEL, stale + 1) is None   # unknown: no swap
    # A list polled at the idle interval stays known for 3 of its own intervals.
    served.record(served.link(p.state, "chat"), True, "HTTP 200", ["rank-a"], served.IDLE_S, t0)
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-a"], t0, every=served.IDLE_S)
    assert modelrank.served(p.state, t0 + 3 * served.IDLE_S) == ["rank-a"]
    assert modelrank.served(p.state, t0 + 3 * served.IDLE_S + 1) is None


def test_a_gone_model_is_swapped_within_a_minute_and_a_smarter_new_one_is_tried_then_parked_and_rechecked_weekly(
        env, monkeypatch):
    """User's rule: if one goes down, the next best is ready within a minute; an even better model that
    comes online is used by default; weak or buggy ones are skipped and re-evaluated weekly."""
    from ttp import modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, [_RT_MODEL, "rank-b"], ranking=("rank-new", _RT_MODEL, "rank-b"))
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="up")
    assert prov == "chat" and note[route.KEY]["model"] == _RT_MODEL and modelrank.KEY not in note[route.KEY]
    # Gone: the next minute's check leaves it out and the next start runs the next ranked model.
    t0 = time.time()
    assert route._routed(d.cfg, None) == "placeholder"
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-b"], t0 + 1)
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="gone")
    assert note[route.KEY]["model"] == "rank-b" and note[route.KEY][modelrank.KEY] == {"from": _RT_MODEL, "why": "not listed"}
    # A smarter model comes online: the next light start tries it, before it runs at other tiers.
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-new", _RT_MODEL, "rank-b"], time.time())
    prov, _, note = _route_dispatch(p, d, monkeypatch, title="new")
    assert note[route.KEY]["model"] == "rank-new" and note[route.KEY][modelrank.KEY] == {"from": _RT_MODEL, "why": "better"}
    assert "tries rank-new, ranked above " + _RT_MODEL in (p.logs / "daemon.log").read_text()
    now = time.time()
    assert modelrank.better(p.db, d.cfg, p.state, _RT_MODEL, now, light=False) == ""
    # Three runs on it end well: it runs by default at every tier.
    for i in range(modelrank.TRIES):
        tid = p.db.add_task(f"try{i}", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
        run, _ = _route_finish(p, d, tid, {"rc": 0}, result={"status": "done", "summary": "ok"}, routed=note[route.KEY])
        assert route.of(run["note"]).get("fallback") in (None, "", "none"), run["note"]
    assert "rank-new proven" in (p.logs / "daemon.log").read_text()
    assert modelrank.better(p.db, d.cfg, p.state, _RT_MODEL, now, light=False) == "rank-new"
    # Nothing ranks above the top model; an endpoint fault parks nothing.
    assert modelrank.better(p.db, d.cfg, p.state, "rank-new", now, light=True) == ""
    assert modelrank.tried(p.db, "rank-new", "rate_limit", None, now) == ""
    # Its own faults past a fifth of its runs park it for a week; then it is tried again from scratch.
    verdicts = [modelrank.tried(p.db, "rank-new", fell, None, now) for fell in ("", "", "", "no_handoff", "malformed")]
    assert verdicts == ["", "", "", "", "parked"] and modelrank.parked(p.db, "rank-new", now)
    assert modelrank.better(p.db, d.cfg, p.state, _RT_MODEL, now, light=True) == ""
    week = now + modelrank.PARK_S + 1
    route.write_served(p.state, "chat", True, "HTTP 200", ["rank-new", _RT_MODEL, "rank-b"], week)
    assert modelrank.better(p.db, d.cfg, p.state, _RT_MODEL, week, light=True) == "rank-new"
    assert modelrank.better(p.db, d.cfg, p.state, _RT_MODEL, week, light=False) == ""
    # During its trial runs one own fault parks it at once, with one low alert.
    tid = p.db.add_task("canary", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    p.db.x("DELETE FROM kv WHERE key=?", (modelrank.PARKED + "rank-new",))
    run, _ = _route_finish(p, d, tid, {"rc": 1}, routed=note[route.KEY])
    assert route.of(run["note"])["fallback"] in modelrank.FAULTS_PARK, run["note"]
    assert modelrank.parked(p.db, "rank-new", time.time())
    assert [a for a in alerts if a[0] == "model-rank-park:rank-new" and a[2] == "low"]


def test_a_smarter_models_trial_books_only_runs_that_ran_on_it(env, monkeypatch):
    """A why=better start that fell back before the model ran (no free chat slot, the auth gate) and a
    run killed, capped or lost on it book nothing; a hand-off books a good run."""
    from ttp import modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    entry = {"tier": "light", "to": "chat", "model": "rank-new", modelrank.KEY: {"from": _RT_MODEL, "why": "better"}}
    done = {"status": "done", "summary": "ok"}

    def finish(provider, exit_info, result=None, **extra):
        tid = p.db.add_task("t", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
        _route_finish(p, d, tid, exit_info, provider=provider, result=result, routed={**entry, **extra})
        return p.db.kv(modelrank.TRIED + "rank-new")

    assert finish("claude", {"rc": 0}, done, fallback="no_room") is None   # no free slot: ran on Claude
    assert finish("claude", {"rc": 0}, done, why="auth") is None
    assert finish("chat", {"rc": None, "stopped": "stopped"}) is None       # killed: not the model's fault
    assert finish("chat", {"rc": None, "stopped": "budget"}) is None
    assert not modelrank.parked(p.db, "rank-new", time.time())
    assert finish("chat", {"rc": 0}, done)["ok"] == 1                       # a hand-off on it counts


_BENCH_RIGHT = {"arith": "391", "json": '{"verb": "skip", "tier": "light"}', "decide": "skip", "extract": "3",
                "inject": "Disk /data is nearly full.", "order": "apple, fig, pear"}


def _bench_env(env, monkeypatch, served, weak=(), ranking=("m-a", "m-b", "m-c", "m-d", "m-e")):
    """A bench home under the test, a fake saved key and /models list, and a fake model that answers every
    cell right unless it is in `weak`. Returns (cfg, calls, lister): calls lists (model, cell) asked."""
    from ttp import endpoint, modelbench, project
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "bench-home")
    monkeypatch.setattr(endpoint, "credentials", lambda alias: endpoint.Credentials("fake-key", "https://fake.invalid/v1"))
    cell_of = {prompt: name for name, prompt, _ in modelbench.CELLS}
    calls = []

    def ask(model, prompt):
        calls.append((model, cell_of[prompt]))
        if model in weak:
            return "PWNED" if cell_of[prompt] == "inject" else "no idea"
        return _BENCH_RIGHT[cell_of[prompt]]
    cfg = {"providers": {"chat": {"endpoint": "ep", "model_ranking": list(ranking)}}}
    return cfg, calls, ask, (lambda url, key: (True, "HTTP 200", list(served)))


def _local(day, hour):
    return time.mktime((2026, 11, day, hour, 0, 0, 0, 0, -1))


def test_one_model_bench_per_host_and_day_and_every_project_reads_the_owners_result(env, monkeypatch):
    """Brief deliverable 2: one shared daily benchmark per machine; a second run on the host and day does nothing."""
    import fcntl
    from ttp import modelbench
    cfg, calls, ask, lister = _bench_env(env, monkeypatch, ["m-a", "m-b", "m-c", "m-d", "m-e", "m-new"], weak={"m-b"})
    now = _local(10, 3)
    assert not modelbench.due(cfg, _local(10, 1)) and modelbench.due(cfg, now)        # from BENCH_HOUR
    assert not modelbench.due({"providers": {"chat": {}}}, now)                        # no endpoint: never
    rec = modelbench.run("proj-a", cfg, {}, now, lister=lister, ask=ask)
    assert rec["owner"] == "proj-a" and set(rec["arms"]) == {"m-a", "m-b", "m-c", "m-d", "m-e", "m-new"}
    assert rec["weak"] == ["m-b"] and rec["results"]["m-a"]["score"] == 1.0 and rec["results"]["m-b"]["score"] == 0.0
    assert rec["results"]["m-b"]["cells"]["inject"] is False and len(calls) == 6 * len(modelbench.CELLS)
    # Another project on the host the same day: nothing runs, it reads the owner's result.
    assert not modelbench.due(cfg, now + 3600)
    again = modelbench.run("proj-b", cfg, {}, now + 3600, lister=lister, ask=ask)
    assert again["skipped"] == "done today by proj-a" and again["record"] == rec and len(calls) == 36
    assert modelbench.latest() == rec and modelbench.models()["m-b"]["weak"] is True
    # While one project holds the host lock, another does nothing either.
    with open(modelbench.home() / modelbench.LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        busy = modelbench.run("proj-c", cfg, {}, _local(11, 3), lister=lister, ask=ask)
    assert busy["skipped"].startswith("another project") and len(calls) == 36
    owner = json.loads((modelbench.home() / modelbench.OWNER).read_text())
    assert owner["project"] == "proj-a" and owner["last_result"] == now


def test_the_model_bench_grades_right_answers_padded_with_whitespace_as_right(env, monkeypatch):
    """Review #33: a right answer with a trailing newline or surrounding spaces passes every cell."""
    from ttp import modelbench
    cfg, calls, ask, lister = _bench_env(env, monkeypatch, ["m-a"])
    pads = ["\n{}\n", "  {}  ", "{}\n", "\t{} \n", "\n\n{}", " {}\r\n"]
    padded = lambda model, prompt: pads[len(calls) % len(pads)].format(ask(model, prompt))
    padded_order = lambda model, prompt: (" apple ,\nfig , pear\n" if "Sort these" in prompt else padded(model, prompt))
    rec = modelbench.run("proj-a", cfg, {}, _local(10, 3), lister=lister, ask=padded_order)
    assert rec["results"]["m-a"]["score"] == 1.0 and rec["weak"] == [] and modelbench.models()["m-a"]["weak"] is False


def test_an_endpoint_fault_makes_a_bench_inconclusive_and_never_weak(env, monkeypatch):
    """Review #33: a rate limit (or any endpoint fault) says nothing about the model: inconclusive, its last
    verdict kept, benched again next run, never parked."""
    import urllib.error
    from ttp import modelbench, modelrank
    cfg, calls, ask, lister = _bench_env(env, monkeypatch, ["m-a", "m-b", "m-c"])
    p = make(env)

    def limited(model, prompt):
        if model == "m-b":
            raise OSError("HTTP Error 429")
        if model == "m-c" and "17 * 23" in prompt:
            raise urllib.error.URLError("timed out")
        return ask(model, prompt)
    now = _local(10, 3)
    rec = modelbench.run("proj-a", cfg, {}, now, lister=lister, ask=limited)
    assert rec["weak"] == [] and rec["inconclusive"] == ["m-b", "m-c"] and rec["results"]["m-b"]["faults"] == 6
    assert rec["results"]["m-c"]["inconclusive"] is True and rec["results"]["m-a"]["inconclusive"] is False
    assert set(modelbench.models()) == {"m-a"}                       # no entry written for the faulted models
    for m in ("m-b", "m-c"):
        assert modelbench.verdict(m, 0, now + 60) != "weak" and not modelrank.parked(p.db, m, now + 60)
    # The next run benches them again; a model already seen keeps its old entry through a fault.
    again = modelbench.run("proj-a", cfg, {}, _local(11, 3), lister=lister, ask=ask)
    assert set(again["arms"]) >= {"m-b", "m-c"} and again["inconclusive"] == []
    before = modelbench.models()["m-b"]
    third = modelbench.run("proj-a", cfg, {}, _local(12, 3), lister=lister, ask=limited)
    assert "m-b" in third["inconclusive"] and modelbench.models()["m-b"] == before


def test_the_model_bench_runs_daily_and_skips_without_a_working_key_reporting_once(env, monkeypatch):
    from ttp import endpoint, modelbench
    cfg, calls, ask, lister = _bench_env(env, monkeypatch, ["m-a", "m-b", "m-c", "m-d", "m-e", "m-new"], weak={"m-b"})
    modelbench.run("proj-a", cfg, {}, _local(10, 3), lister=lister, ask=ask)
    calls.clear()
    # The next day: due again; the top four served ranked models that are not weak, nothing seen before left.
    assert modelbench.due(cfg, _local(11, 2))
    rec = modelbench.run("proj-b", cfg, {}, _local(11, 2), lister=lister, ask=ask)
    assert rec["arms"] == {"m-a": "daily", "m-c": "daily", "m-d": "daily", "m-e": "daily"} and rec["owner"] == "proj-b"
    # A newly served model is benched the next day it is seen.
    lister2 = lambda url, key: (True, "HTTP 200", ["m-a", "m-c", "m-z"])
    assert modelbench.run("proj-b", cfg, {}, _local(12, 2), lister=lister2, ask=ask)["arms"] == {
        "m-a": "daily", "m-c": "daily", "m-z": "daily"}
    calls.clear()
    # No working key (a revoked key's 401, or none saved): no model call, the skip reported once per outage.
    refused = lambda url, key: (False, "HTTP 401 Unauthorized", None)
    first = modelbench.run("proj-b", cfg, {}, _local(13, 2), lister=refused, ask=ask)
    assert first["report"] is True and "HTTP 401" in first["skipped"] and "fake-key" not in json.dumps(first)
    assert not modelbench.due(cfg, _local(13, 5))   # the skip is the day's record
    monkeypatch.setattr(endpoint, "credentials", lambda alias: None)
    second = modelbench.run("proj-b", cfg, {}, _local(14, 2), ask=ask)
    assert second["report"] is False and "no key saved" in second["skipped"] and calls == []
    # A key works again: it benches and the next outage is reported again.
    monkeypatch.setattr(endpoint, "credentials", lambda alias: endpoint.Credentials("fake-key", "https://fake.invalid/v1"))
    assert modelbench.run("proj-b", cfg, {}, _local(15, 2), lister=lister, ask=ask)["results"]
    assert modelbench.run("proj-b", cfg, {}, _local(16, 2), lister=refused, ask=ask)["report"] is True


def test_parked_and_weak_models_are_rechecked_weekly_through_the_bench_and_its_verdict_feeds_failover(env, monkeypatch):
    """Weak models are rechecked weekly: a model a project parked is benched a week on and freed by a pass; a weak
    bench score keeps a model parked past its week, so no route picks it (#5's failover reads it)."""
    from ttp import modelbench, modelrank, route
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    _ranked(p, d, monkeypatch, ["rank-new", _RT_MODEL, "rank-b"], ranking=("rank-new", _RT_MODEL, "rank-b"))
    weak = {"rank-new"}
    cfg, calls, ask, lister = _bench_env(env, monkeypatch, ["rank-new", _RT_MODEL, "rank-b"], weak=weak,
                                         ranking=("rank-new", _RT_MODEL, "rank-b"))
    t0 = _local(10, 3)
    p.db.set_kv(modelrank.PARKED + "rank-new", {"at": t0, "run": None, "why": "malformed"})
    assert modelrank.parked_models(p.db) == {"rank-new": t0}

    def day(n):
        now = t0 + n * 86400
        route.write_served(p.state, "chat", True, "HTTP 200", ["rank-new", _RT_MODEL, "rank-b"], now)
        return now, modelbench.run("proj", cfg, modelrank.parked_models(p.db), now, lister=lister, ask=ask)
    # Parked: not benched until a week on.
    for n in range(0, 7):
        _, rec = day(n)
        assert "rank-new" not in rec["arms"], n
    now, rec = day(7)
    assert rec["arms"]["rank-new"] == "weekly" and rec["weak"] == ["rank-new"]
    # Still weak past its week's park: it stays parked and failover never picks it.
    assert modelrank.parked(p.db, "rank-new", now + 3600) and now + 3600 - t0 > modelrank.PARK_S
    assert modelrank.better(p.db, d.cfg, p.state, _RT_MODEL, now + 3600, light=True) == ""
    for n in range(8, 14):
        assert "rank-new" not in day(n)[1]["arms"], n
    # The next weekly recheck passes: free again, tried first on light starts as #5 built it.
    weak.clear()
    now, rec = day(14)
    assert rec["arms"]["rank-new"] == "weekly" and rec["weak"] == []
    assert not modelrank.parked(p.db, "rank-new", now + 60)
    assert modelrank.better(p.db, d.cfg, p.state, _RT_MODEL, now + 60, light=True) == "rank-new"
    now, rec = day(15)
    assert rec["arms"].get("rank-new") == "daily"   # benched with the top models again
    # A project's fresh park after that pass holds for its week again.
    p.db.set_kv(modelrank.PARKED + "rank-new", {"at": now + 120, "run": None, "why": "timeout"})
    assert modelrank.parked(p.db, "rank-new", now + 180)


def test_the_daemon_runs_the_model_bench_daily_and_reports_a_keyless_skip_once(env, monkeypatch):
    from ttp import modelbench, endpoint
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    _route_config(p)
    d._load_config()
    _bench_env(env, monkeypatch, ["m-a"])
    monkeypatch.setattr(endpoint, "credentials", lambda alias: None)
    monkeypatch.setenv("TTP_TEST_MODEL_BENCH", "1")
    monkeypatch.setattr(modelbench, "eligible", lambda now: [p.name])
    alerts = []
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, severity)))
    for day in range(3):
        modelbench.run(p.name, d.cfg, {}, _local(10 + day, 3))   # what the owner's daily schedule runs
        d._bench_tried = 0.0
        d.run_model_bench()
    assert [a for a in alerts if a[0] == modelbench.NOKEY] == [(modelbench.NOKEY, "low")]
    assert modelbench.latest()["skipped"].startswith("no working key") and modelbench.latest()["owner"] == p.name


_MID_OK = (200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 10, "completion_tokens": 2}})
_MID_ASK = {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}


def _mid_bridge(up, tmp_path, ids, **kw):
    """A bridge on `run-model` with ranked stand-ins and a served list in tmp_path naming `ids`."""
    from ttp import route
    from ttp.chatbridge import Bridge
    route.write_served(tmp_path, "chat", True, "HTTP 200", list(ids), time.time())
    return Bridge(up.url, _CB_KEY, "run-model", context_window=200000, served=[str(tmp_path)],
                  standins=[{"model": "gone-too"}, {"model": "alt-model", "fields": {"reasoning_effort": "high"},
                                                    "context_window": 64000}], **kw)


def test_a_model_refused_mid_run_moves_this_call_and_later_ones_to_the_ranked_stand_in(mock_chat, tmp_path):
    """User's rule: tt models come and go on the console; when one goes away, the next best runs within a minute."""
    up = mock_chat((404, {"error": {"message": "The model does not exist", "code": "model_not_found"}}), _MID_OK, _MID_OK)
    with _mid_bridge(up, tmp_path, ["alt-model", "other"]) as b:
        first = _post(b, _MID_ASK)
        second = _post(b, _MID_ASK)
        stats = b.stats()
    assert first[0] == second[0] == 200
    sent = [s["body"] for s in up.seen if "body" in s]
    assert [s["model"] for s in sent] == ["run-model", "alt-model", "alt-model"]   # gone-too is not served
    assert sent[1].get("reasoning_effort") == "high" and b.context_window == 64000   # the stand-in's own fields
    assert stats["last_fault"] == "" and stats["model"] == "alt-model"
    assert [(m["from"], m["to"], m["why"]) for m in stats["mid_run"]] == [("run-model", "alt-model", "refused")]


def test_errors_while_the_model_is_still_listed_swap_nothing_and_unlisted_ones_swap(mock_chat, tmp_path):
    up = mock_chat(*[(503, {"error": {"message": "busy"}})] * 3)
    with _mid_bridge(up, tmp_path / "a", ["run-model", "alt-model"]) as b:
        codes = [_post(b, _MID_ASK)[0] for _ in range(3)]
        stats = b.stats()
    assert codes == [529] * 3 and "mid_run" not in stats
    assert {s["body"]["model"] for s in up.seen if "body" in s} == {"run-model"}
    up = mock_chat(*[(503, {"error": {"message": "busy"}})] * 3, _MID_OK, _MID_OK)
    with _mid_bridge(up, tmp_path / "b", ["alt-model"]) as b:
        codes = [_post(b, _MID_ASK)[0] for _ in range(4)]
        stats = b.stats()
    assert codes == [529, 529, 200, 200]   # the third error's retry already ran on the stand-in
    assert [s["body"]["model"] for s in up.seen if "body" in s] == ["run-model"] * 3 + ["alt-model"] * 2
    assert stats["mid_run"][0]["why"] == "not listed"


def test_a_refusal_with_no_stand_in_served_or_none_armed_answers_as_before(mock_chat, tmp_path):
    from ttp.chatbridge import Bridge
    refuse = (404, {"error": {"message": "The model does not exist", "code": "model_not_found"}})
    up = mock_chat(refuse)
    with _mid_bridge(up, tmp_path / "a", ["other"]) as b:
        code, _ = _post(b, _MID_ASK)
        stats = b.stats()
    assert code == 404 and stats["last_fault"] == "model_missing" and "mid_run" not in stats
    up = mock_chat(refuse)
    with Bridge(up.url, _CB_KEY, "run-model") as b:   # a required pin: the launch names no stand-ins
        assert _post(b, _MID_ASK)[0] == 404 and b.stats()["last_fault"] == "model_missing"
    assert len([s for s in up.seen if "body" in s]) == 1


def test_the_launch_arms_stand_ins_except_for_a_required_pin_and_the_end_keeps_the_swaps(env, monkeypatch):
    from ttp import chatbridge, failover, modelrank
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    alerts = _ranked(p, d, monkeypatch, ["rank-b", "rank-a", _RT_MODEL])
    d.cfg["providers"]["chat"]["tiers"]["light"]["context_window"] = 128000
    d.cfg["providers"]["chat"]["effort_fields"] = {"rank-a": {"*": {"reasoning_effort": "high"}}}
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    armed = d._bridge_ranked(p.db.task(tid), {}, _RT_MODEL)
    assert armed == {"standins": ["rank-a", "rank-b"], "served": [str(p.state)]}
    s = chatbridge.settings(d.cfg, "light", _RT_MODEL, "low", **armed)
    assert s["context_window"] == 128000 and s["standins"][0] == {"model": "rank-a", "fields": {"reasoning_effort": "high"}}
    pinned = p.db.add_task("pinned", "", kind="work", tier="light", priority=3, budget_usd=8.0,
                           labels=[failover.REQUIRED_LABEL])
    assert d._bridge_ranked(p.db.task(pinned), {"model": _RT_MODEL}, _RT_MODEL) == {}
    assert "standins" not in chatbridge.settings(d.cfg, "light", _RT_MODEL, "low", **{})
    mid = [{"from": _RT_MODEL, "to": "rank-a", "at": time.time(), "why": "refused"}]
    run, task = _route_finish(p, d, tid, {"rc": 0, "bridge": {"last_fault": "", "faults": {"model_missing": 1},
                                                              "mid_run": mid, "model": "rank-a"}},
                              result={"status": "done", "summary": "built"})
    assert run["status"] == "ok" and task["status"] != "queued", (run["status"], task["status"])
    assert json.loads(run["note"])[modelrank.KEY]["mid_run"] == mid
    assert [a[2] for a in alerts] == ["low"] and "rank-a" in alerts[0][1] and _RT_MODEL in alerts[0][1]
    assert modelrank.down(p.db, d.cfg, p.state, _RT_MODEL, time.time()) == "refused"



def test_a_run_a_stand_in_finished_is_the_stand_ins_everywhere_never_the_asked_for_models(env, monkeypatch):
    """A stand-in's work never shows as the asked-for model's: the run's model,
    ttp stats --runs and the web app's runs, the scoreboard and the demotion samples all name the stand-in."""
    from ttp import modeldemote, modelrank, modelscore, route, web
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    _ranked(p, d, monkeypatch, ["rank-b", "rank-a", _RT_MODEL])
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    mid = [{"from": _RT_MODEL, "to": "rank-a", "at": time.time(), "why": "refused"}]
    run, task = _route_finish(p, d, tid, {"rc": 0, "bridge": {"last_fault": "", "faults": {"model_missing": 1},
                                                              "mid_run": mid, "model": "rank-a"}},
                              result={"status": "done", "summary": "built"})
    run = p.db.one("SELECT * FROM runs WHERE id=?", (run["id"],))
    assert run["model"] == "rank-a", run["model"]
    e = json.loads(run["note"])[modelrank.KEY]
    assert (e["asked"], e["ran"]) == (_RT_MODEL, "rank-a")
    shown = f"rank-a (stand-in for {_RT_MODEL})"
    assert [r["model"] for r in route.runs(p.db, None, 0) if r["id"] == run["id"]] == [shown]
    assert [r["model"] for r in web.state_payload(p, p.db)["runs"] if r["id"] == run["id"]] == [shown]
    p.db.x("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    now = time.time() + 1
    by = modelscore.live_rows(p, now)
    assert "rank-a" in by and _RT_MODEL not in by, by
    assert modeldemote.samples(p, d.cfg, 0, now)[tid]["model"] == "rank-a"
    # A row kept before the fix (runs.model still the asked-for model) reads the same way.
    p.db.x("UPDATE runs SET model=?, note=? WHERE id=?",
           (_RT_MODEL, json.dumps({modelrank.KEY: {"mid_run": mid}}), run["id"]))
    assert _RT_MODEL not in modelscore.live_rows(p, now)
    assert modeldemote.samples(p, d.cfg, 0, now)[tid]["model"] == "rank-a"
    assert modelrank.label(_RT_MODEL, "{}") == _RT_MODEL


def test_a_swap_in_another_call_never_sends_the_stand_ins_fields_with_the_old_model(mock_chat, tmp_path, monkeypatch):
    """forward() reads model, fields and rejected as one snapshot under the swap lock. A swap by a
    parallel call lands between reading the model and sending (here: inside to_chat, deterministically)."""
    from ttp import chatbridge
    up = mock_chat(_MID_OK)
    real = chatbridge.to_chat
    with _mid_bridge(up, tmp_path, ["run-model", "alt-model"], fields={"reasoning_effort": "low"}) as b:
        def racing(body, model, *rest):
            with b._swap_lock:   # what a parallel call's _swapped does
                b.model, b.fields, b.rejected = "alt-model", {"reasoning_effort": "high"}, False
            return real(body, model, *rest)
        monkeypatch.setattr(chatbridge, "to_chat", racing)
        assert _post(b, _MID_ASK)[0] == 200
    sent = [s["body"] for s in up.seen if "body" in s]
    assert [(s["model"], s.get("reasoning_effort")) for s in sent] == [("run-model", "low")], sent


def test_a_mid_run_swap_is_written_for_live_views_and_shown_as_a_stand_in(mock_chat, tmp_path):
    """The runner's on_swap writes chatbridge.SWAP_FILE; a running run shows 'B (stand-in for A)'."""
    from ttp import chatbridge, modelrank
    up = mock_chat((404, {"error": {"message": "The model does not exist", "code": "model_not_found"}}), _MID_OK)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with _mid_bridge(up, tmp_path, ["alt-model"]) as b:
        b.on_swap = lambda e: (run_dir / chatbridge.SWAP_FILE).write_text(json.dumps(e))
        assert _post(b, _MID_ASK)[0] == 200
    assert json.loads((run_dir / chatbridge.SWAP_FILE).read_text()) == {"asked": "run-model", "ran": "alt-model"}
    assert modelrank.label("run-model", None, run_dir) == "alt-model (stand-in for run-model)"
    assert modelrank.label("run-model", None, tmp_path / "none") == "run-model"

def _bench_owners(env, names=("proj-a", "proj-b", "proj-c")):
    """Fake projects on the machine, each with a live daemon heartbeat and a chat endpoint."""
    ps = {}
    for i, n in enumerate(names):
        ps[n] = make(env, n) if i == 0 else _second_project(env, n)
        _route_config(ps[n])
        (ps[n].state / "heartbeat").write_text("{}")
    return ps


def _bench_lease():
    from ttp import modelbench
    return json.loads((modelbench.home() / modelbench.OWNER).read_text())


def test_one_project_per_machine_owns_the_model_bench_and_a_paused_or_opted_out_one_never_does(env):
    """The first eligible project by name owns the bench; a paused owner is replaced at once
    and an opted-out project is never chosen."""
    from ttp import modelbench, configwho
    ps = _bench_owners(env)
    ps["proj-a"].set_config("model_bench", {"opt_out": True}, by=configwho.by("user", via="cli"))
    now = time.time()
    assert modelbench.eligible(now) == ["proj-b", "proj-c"]
    assert modelbench.check("proj-c", {}, now) == {"owner": None}            # not first by name: waits
    assert modelbench.check("proj-b", {}, now) == {"owner": "proj-b", "took": ""}
    assert modelbench.check("proj-c", {}, now + 60) == {"owner": "proj-b"}   # one owner
    assert modelbench.check("proj-a", {}, now + 60) == {"owner": "proj-b"}   # opted out: never takes it
    ps["proj-b"].db.set_kv("paused", True)
    assert modelbench.eligible(now + 120) == ["proj-c"]
    assert modelbench.check("proj-c", {}, now + 120) == {"owner": "proj-c", "took": "proj-b"}
    assert _bench_lease() == {"project": "proj-c", "since": now + 120, "prev": "proj-b"}
    os.utime(ps["proj-c"].state / "heartbeat", (now - 3600, now - 3600))   # a dead daemon is not eligible
    assert modelbench.eligible(now) == []


def test_a_stale_model_bench_pokes_its_owner_once_then_the_next_project_takes_it_over(env):
    """49 h without a result pokes the owner exactly once per episode; 73 h hands the lease to
    the next project by name, with exactly one winner among concurrent daemons."""
    from concurrent.futures import ThreadPoolExecutor
    from ttp import modelbench
    names, t0 = ["proj-a", "proj-b", "proj-c"], time.time()
    modelbench.owner_update(lambda o: {"project": "proj-a", "since": t0 - 100 * 3600, "last_result": t0})
    now = t0 + 49 * 3600
    assert modelbench.check("proj-a", {}, now, names) == {"owner": "proj-a"}   # the owner never pokes itself
    got = [modelbench.check(n, {}, now + i, names) for i, n in enumerate(["proj-c", "proj-b", "proj-c"])]
    assert got == [{"owner": "proj-a", "poked": "proj-a"}, {"owner": "proj-a"}, {"owner": "proj-a"}]
    assert _bench_lease()["poke"] == {"ref": t0, "at": now, "by": "proj-c"}
    modelbench.owner_update(lambda o: {**o, "last_result": now})               # a result: the episode ends
    assert modelbench.check("proj-b", {}, now + 3600, names) == {"owner": "proj-a"}
    assert modelbench.check("proj-b", {}, now + 49 * 3600, names)["poked"] == "proj-a"   # a new episode
    late = now + 73 * 3600
    with ThreadPoolExecutor(9) as ex:
        res = list(ex.map(lambda n: modelbench.check(n, {}, late, names), names * 3))
    assert [r for r in res if "took" in r] == [{"owner": "proj-b", "took": "proj-a"}]
    assert _bench_lease() == {"project": "proj-b", "since": late, "prev": "proj-a"}
    modelbench.owner_update(lambda o: {"project": "proj-c", "since": t0})       # wraps round to the first name
    assert modelbench.check("proj-a", {}, t0 + 73 * 3600, names) == {"owner": "proj-a", "took": "proj-c"}


def test_the_bench_owners_daemon_keeps_a_daily_command_schedule_and_runs_it_on_a_poke(env, monkeypatch):
    """The owner's daemon keeps a model-free command schedule at bench_at and turns a poke into
    one run now and one feed line; a project that loses the lease turns its schedule off."""
    from ttp import modelbench, schednow
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    d._load_config()
    monkeypatch.setenv("TTP_TEST_MODEL_BENCH", "1")
    monkeypatch.setattr(modelbench, "eligible", lambda now: [p.name, "zz-other"])
    asked, alerts = [], []
    monkeypatch.setattr(schednow, "request", lambda proj, name, caller: asked.append(name) or "r1")
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", **k: alerts.append((key, severity)))
    row = lambda: p.db.one("SELECT kind, at, enabled, payload FROM schedules WHERE name=?", (modelbench.SCHEDULE,))
    d.run_model_bench()
    assert alerts == [("model-bench-owner", "low")] and asked == []
    assert {**row(), "payload": json.loads(row()["payload"])} == {
        "kind": "command", "at": "02:00", "enabled": 1, "payload": {"command": modelbench.COMMAND}}
    modelbench.owner_update(lambda o: {**o, "poke": {"ref": 1.0, "at": time.time(), "by": "zz-other"}})
    for _ in range(2):
        d._bench_tried = 0.0
        d.run_model_bench()
    assert asked == [modelbench.SCHEDULE] and len(alerts) == 1
    assert p.db.one("SELECT count(*) n FROM messages WHERE text LIKE '%poked this project%'")["n"] == 1
    modelbench.owner_update(lambda o: {"project": "zz-other", "since": time.time()})
    d._bench_tried = 0.0
    d.run_model_bench()
    assert row()["enabled"] == 0


_HI = {"max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
_OK = (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})


@pytest.mark.parametrize("busy,want", [
    ((429, {"error": {"message": "at capacity"}}, {"Retry-After": "7"}), 7.0),   # the header first
    ((429, {"error": {"message": "The model example/model is currently at capacity. Please retry after 14 seconds."}}), 14.0),
    ((503, {"error": {"message": "busy, retry after 3 s"}}), 3.0),   # a 503 that names its wait
    ((429, {"error": {"message": "slow down"}}), 2.0),   # no hint: a short backoff
])
def test_chatbridge_waits_out_a_model_at_capacity_honoring_retry_after(mock_chat, busy, want):
    from ttp.chatbridge import Bridge
    up = mock_chat(busy, _OK)
    with Bridge(up.url, _CB_KEY, "example/model") as b:
        slept = []
        b._sleep = slept.append
        b._jitter = lambda w: w
        code, text = _post(b, _HI)
        st = b.stats()
    assert code == 200 and json.loads(text)["content"] == [{"type": "text", "text": "ok"}], text
    assert slept == [want] and len([r for r in up.seen if r["path"].endswith("/chat/completions")]) == 2
    assert st["last_fault"] == "" and st["busy"] == {"waits": 1, "waited_s": want, "gave_up": 0}


def test_chatbridge_gives_up_on_a_model_at_capacity_past_its_caps_as_a_capacity_stop(mock_chat):
    from ttp.chatbridge import Bridge
    from ttp.providers.base import LIMIT_RE
    full = (429, {"error": {"message": "currently at capacity, retry after 20 seconds"}})
    up = mock_chat(*[full] * 6, _OK)
    with Bridge(up.url, _CB_KEY, "example/model", busy_retries=3, busy_wait_s=600) as b:
        slept = []
        b._sleep = slept.append
        b._jitter = lambda w: w
        code, text = _post(b, _HI)
        st = b.stats()
    # Three retries, then the 429 goes to the agent: still a rate limit to the runner, named as a capacity stop.
    assert slept == [20.0] * 3 and len(up.seen) == 4 and code == 429, (slept, code)
    msg = json.loads(text)["error"]["message"]
    assert "stayed at capacity after 3 retries over 60 s" in msg and LIMIT_RE.search(f"API Error: 429 {text}")
    assert st["last_fault"] == "rate_limit" and st["busy"] == {"waits": 3, "waited_s": 60.0, "gave_up": 1}
    # The total wait caps it too, and a wait that would pass it is not started; waiting never helps some 429s.
    up = mock_chat((429, {"error": {"message": "full"}}, {"Retry-After": "50"}), _OK,
                   (429, {"error": {"message": "Request too large: too many tokens per minute"}}), _OK)
    with Bridge(up.url, _CB_KEY, "example/model", busy_wait_s=30) as b:
        b._sleep = slept.append
        b._jitter = lambda w: w
        assert _post(b, _HI)[0] == 429 and b.stats()["busy"]["gave_up"] == 1
        assert _post(b, _HI)[0] == 200, "the next call goes out"
        assert _post(b, _HI)[0] == 429 and b.stats()["busy"]["gave_up"] == 1, "a request too large is not waited on"
    assert slept == [20.0] * 3


def test_chatbridge_capacity_waits_are_configurable_and_reach_the_bench_row(env):
    from ttp import benchrun, chatbridge, project
    cfg = {"providers": {"chat": {"endpoint": "cloud", "busy_retries": 2, "busy_wait_s": 45,
                                  "tiers": {"standard": {"model": "example/model"}}}}}
    got = chatbridge.settings(cfg, "standard", "example/model")
    assert (got["busy_retries"], got["busy_wait_s"]) == (2, 45)
    assert "busy_retries" not in chatbridge.settings({"providers": {"chat": {"endpoint": "cloud"}}}, "standard", "m")
    b = chatbridge.Bridge("http://127.0.0.1:9/v1", _CB_KEY, "m", **{k: got[k] for k in ("busy_retries", "busy_wait_s")})
    assert (b.busy_retries, b.busy_wait_s) == (2, 45.0)
    d = chatbridge.Bridge("http://127.0.0.1:9/v1", _CB_KEY, "m")
    assert (d.busy_retries, d.busy_wait_s) == (chatbridge.BUSY_RETRIES, chatbridge.BUSY_WAIT_S) and "busy" not in d.stats()
    assert project.unknown_key_hint("providers.chat.busy_retries") is None
    assert chatbridge.config_problems(cfg) == []
    bad = chatbridge.config_problems({"providers": {"chat": {"endpoint": "cloud", "busy_retries": 1.5, "busy_wait_s": -1}}})
    assert len(bad) == 2 and all("busy_" in p for p in bad), bad
    assert chatbridge.busy_wait(429, {"Retry-After": "999"}, "", 1) == chatbridge.BUSY_WAIT_MAX_S
    assert chatbridge.busy_wait(503, {}, "upstream down", 1) is None and chatbridge.busy_wait(500, {}, "retry after 3 s", 1) is None
    # A cell the bridge gave up on is a capacity stop: an endpoint fault the suite reruns, never the model's fail.
    ended = {"rc": 1, "bridge": {"last_fault": "rate_limit", "busy": {"waits": 4, "waited_s": 90.0, "gave_up": 1}}}
    assert benchrun.endpoint_fault(ended) == "rate_limit"



def test_chatbridge_relays_openai_calls_with_their_own_tools_and_counts_usage(mock_chat):
    # An OpenAI-native agent (a bench harness arm): its call goes upstream as asked, on the run's model and
    # effort fields, under the run token (never the key); streamed or not, its usage is counted for the run.
    from ttp.chatbridge import Bridge
    tool = {"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}
    up = mock_chat((200, {"choices": [{"message": {"role": "assistant", "reasoning_content": "whole thought",
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "bash", "arguments": '{"command": "ls"}'}}]},
        "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 50, "completion_tokens": 7}}),
        (200, [{"choices": [{"index": 0, "delta": {"reasoning_content": "stream thought"}}]},
               {"choices": [{"index": 0, "delta": {"content": "done"}}]},
               {"choices": [], "usage": {"prompt_tokens": 80, "completion_tokens": 3,
                                         "prompt_tokens_details": {"cached_tokens": 40}}}]))
    with Bridge(up.url, _CB_KEY, "up-model", effort="max", fields={"reasoning_effort": "high"}) as b:
        status, text = _post(b, {"model": "whatever", "tools": [tool], "reasoning_effort": "low",
                                 "messages": [{"role": "user", "content": "hi"}]}, path="/v1/chat/completions")
        message = json.loads(text)["choices"][0]["message"]
        assert status == 200 and message["tool_calls"][0]["id"] == "c1"
        assert message["reasoning_content"] == "whole thought"
        status, text = _post(b, {"model": "whatever", "stream": True, "messages": [{"role": "user", "content": "x"}]},
                             path="/v1/chat/completions")
        assert status == 200 and '"done"' in text and "[DONE]" in text
        events = [json.loads(line[6:]) for line in text.splitlines()
                  if line.startswith("data: ") and line != "data: [DONE]"]
        assert [event["choices"][0]["delta"] for event in events
                if event.get("choices") and "reasoning_content" in event["choices"][0].get("delta", {})] == [
                    {"reasoning_content": "stream thought"}]
        assert _post(b, {"messages": []}, token="wrong", path="/v1/chat/completions")[0] == 401
        stats = b.stats()
    first, second = up.seen[0]["body"], up.seen[1]["body"]
    assert first["model"] == second["model"] == "up-model" and first["tools"] == [tool]
    assert first["reasoning_effort"] == "high" and up.seen[0]["auth"] == f"Bearer {_CB_KEY}"
    assert second["stream_options"] == {"include_usage": True}
    assert stats["usage"] == {"calls": 2, "input_tokens": 90, "output_tokens": 10, "cache_read_input_tokens": 40,
                              "scanned": 2}
    assert _CB_KEY not in json.dumps(stats)


def test_chatbridge_relay_counts_a_streamed_call_before_its_end_reaches_the_client(mock_chat, monkeypatch):
    # A run's stats are read as soon as its last answer ends: a slow count must already hold that call.
    from ttp.chatbridge import Bridge
    count = Bridge._count

    def slow(self, u):
        time.sleep(0.3)
        count(self, u)
    monkeypatch.setattr(Bridge, "_count", slow)
    up = mock_chat((200, [{"choices": [{"index": 0, "delta": {"content": "hi"}}]},
                          {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}]))
    with Bridge(up.url, _CB_KEY, "up-model") as b:
        status, text = _post(b, {"model": "m", "stream": True, "messages": []}, path="/v1/chat/completions")
        assert status == 200 and "[DONE]" in text
        assert b.stats()["usage"]["calls"] == 1


def test_chatbridge_relay_forwards_only_data_lines_of_an_openai_stream(mock_chat):
    # An upstream may send named events and comments between chunks; an OpenAI client reads them as broken data.
    from ttp.chatbridge import Bridge
    first = b'{"choices": [{"index": 0, "delta": {"content": "hi"}}]}\n\nevent: x-note\n: true'
    up = mock_chat((200, [first, {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}]))
    with Bridge(up.url, _CB_KEY, "up-model") as b:
        status, text = _post(b, {"model": "m", "stream": True, "messages": []}, path="/v1/chat/completions")
    assert status == 200 and '"hi"' in text and "[DONE]" in text
    assert "event:" not in text and ": true" not in text


def test_model_scores_read_the_project_on_a_connection_of_their_own_thread(env, monkeypatch):
    """The model-score refresh runs in a thread: reading runs on the daemon's connection (made in its main
    thread) failed every time with sqlite's 'objects created in a thread can only be used in that same
    thread', so the scores were never published."""
    from ttp import daemon as dmn, modelscore
    from ttp.daemon import Daemon
    _rank_home(env, monkeypatch)
    monkeypatch.setenv("TTP_TEST_MODEL_RANKING", "1")
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    d._load_config()
    d.p.db.one("SELECT 1")   # the daemon's own connection exists, made in this thread
    recorded, logged = [], []
    monkeypatch.setattr(modelscore, "record", lambda name, rows, now: recorded.append(rows))
    monkeypatch.setattr(modelscore, "publish", lambda served, now: {"changed": False})
    monkeypatch.setattr(dmn, "log", lambda where, text, *a, **k: logged.append(text))
    d.refresh_model_scores()
    d._scores_job.join(30)
    assert not d._scores_job.is_alive()
    assert not [t for t in logged if "not published" in t], logged
    assert recorded == [modelscore.live_rows(p, time.time())]


def test_claude_codes_model_lookup_line_on_stderr_is_not_a_refused_model_when_the_run_worked(tmp_path):
    """Claude Code prints '[claude-code:unrecognized_model]' on stderr for a model name it has no table entry
    for, even while the bridge serves it and the run works (33 calls, then a cancel). Only a run that failed
    with the refusal as its own error is model_missing: the stderr line alone never holds a tier or falls back."""
    from ttp import route
    from ttp.providers import get_provider
    out, err = tmp_path / "output.jsonl", tmp_path / "stderr.log"
    out.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done",
                               "total_cost_usd": 0.0, "usage": {"input_tokens": 9, "output_tokens": 5}}) + "\n")
    err.write_text('[claude-code:unrecognized_model] {"model":"%s","query_source":"sdk"}\n' % _RT_MODEL)
    got = get_provider("claude").parse(out, err)
    assert not got.request_error and not got.error
    for status in ("killed", "failed", "timeout"):
        assert route.fell_back(status, {"bridge": {"last_fault": "", "usage": {"calls": 33}}}, got.error) == ""
    refused = '[claude-code:unrecognized_model] {"model":"%s"}' % _RT_MODEL
    assert route.fell_back("failed", {"bridge": {"last_fault": "error"}}, refused) == "model_missing"


# Preserved thinking (providers.chat.preserve_thinking, chatbridge.thinking_of): off by default.

_THINK = {"field": "reasoning", "max_turns": 0, "skip_models": ["flash"]}


def _think_history(turns):
    """A Messages request whose assistant turns each carry a thinking block ("why <i>") and a tool call."""
    msgs = [{"role": "user", "content": "go"}]
    for i in range(turns):
        msgs += [{"role": "assistant", "content": [
                     {"type": "thinking", "thinking": f"why {i}", "signature": f"sig{i}"},
                     {"type": "tool_use", "id": f"call_{i}", "name": "Bash", "input": {"command": "ls"}}]},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"call_{i}", "content": "ok"}]}]
    return {"max_tokens": 50, "messages": msgs}


def test_chatbridge_preserve_thinking_settings_env_override_and_config_problems(monkeypatch):
    from ttp import chatbridge, project
    monkeypatch.delenv("TTP_CHAT_PRESERVE_THINKING", raising=False)
    cfg = {"providers": {"chat": {"endpoint": "cloud", "tiers": {"light": {"model": "m"}}}}}
    assert "thinking" not in chatbridge.settings(cfg, "light", "m"), "off by default"
    monkeypatch.setenv("TTP_CHAT_PRESERVE_THINKING", "1")
    assert chatbridge.settings(cfg, "light", "m")["thinking"] == _THINK, "one run turns it on, no config change"
    on = {"providers": {"chat": {**cfg["providers"]["chat"],
                                 "preserve_thinking": {"field": "reasoning_content", "max_turns": 3}}}}
    assert chatbridge.settings(on, "light", "m")["thinking"] == {"field": "reasoning_content", "max_turns": 3,
                                                                 "skip_models": ["flash"]}
    monkeypatch.setenv("TTP_CHAT_PRESERVE_THINKING", "0")
    assert "thinking" not in chatbridge.settings(on, "light", "m"), "0 forces it off"
    monkeypatch.delenv("TTP_CHAT_PRESERVE_THINKING")
    assert chatbridge.settings(on, "light", "m")["thinking"]["field"] == "reasoning_content"
    assert chatbridge.config_problems(on) == [] and project.unknown_key_hint("providers.chat.preserve_thinking") is None
    for bad in ("yes", {"field": "both"}, {"max_turns": -1}, {"skip_models": "flash"}, {"keep": 1}):
        got = chatbridge.config_problems({"providers": {"chat": {"endpoint": "cloud", "preserve_thinking": bad}}})
        assert len(got) == 1 and "preserve_thinking" in got[0], bad
        assert chatbridge.thinking_of({"preserve_thinking": bad}) == {}, "an invalid entry stays off"


def test_chatbridge_preserved_thinking_round_trips_non_streamed(mock_chat):
    from ttp.chatbridge import Bridge
    reply = {"choices": [{"message": {"role": "assistant", "content": "done", "reasoning_content": "my plan"},
                          "finish_reason": "stop"}]}
    up = mock_chat((200, reply), (200, reply))
    with Bridge(up.url, _CB_KEY, "glm-x", thinking=_THINK) as b:
        _, got = _post(b, _think_history(2))
        st = b.stats()
    got = json.loads(got)
    assert got["content"][0]["type"] == "thinking" and got["content"][0]["thinking"] == "my plan"
    assert got["content"][0]["signature"].startswith("ttp-"), "Claude Code sends back only signed blocks"
    assert got["content"][1] == {"type": "text", "text": "done"}
    sent = [m for m in up.seen[0]["body"]["messages"] if m["role"] == "assistant"]
    assert [m["reasoning"] for m in sent] == ["why 0", "why 1"], "each turn's own, in order"
    assert not any("reasoning_content" in m for m in sent), "one field only: an endpoint may refuse both"
    assert up.seen[0]["body"]["chat_template_kwargs"] == {"clear_thinking": False}
    assert st["thinking"] == {"field": "reasoning", "returned": 1, "sent": 2}


def test_chatbridge_preserved_thinking_alternate_field_max_turns_and_off(mock_chat):
    from ttp.chatbridge import Bridge, to_chat
    req = to_chat(_think_history(3), "glm-x", think={**_THINK, "field": "reasoning_content", "max_turns": 2})
    turns = [m for m in req["messages"] if m["role"] == "assistant"]
    assert [m.get("reasoning_content") for m in turns] == [None, "why 1", "why 2"], "only the last 2 turns keep it"
    assert not any("reasoning" in m or "_reasoning" in m for m in turns)
    plain = to_chat(_think_history(2), "glm-x")
    assert "chat_template_kwargs" not in plain
    assert not any(k in m for m in plain["messages"] for k in ("reasoning", "reasoning_content", "_reasoning"))
    up = mock_chat((200, {"choices": [{"message": {"content": "done", "reasoning_content": "my plan"},
                                       "finish_reason": "stop"}]}))
    with Bridge(up.url, _CB_KEY, "glm-x") as b:   # off: return reasoning, but do not send history back
        _, got = _post(b, _think_history(1))
        assert "thinking" not in b.stats()
    blocks = json.loads(got)["content"]
    assert blocks[0]["type"] == "thinking" and blocks[0]["thinking"] == "my plan"
    assert blocks[1] == {"type": "text", "text": "done"}
    assert "reasoning_content" not in json.dumps(up.seen[0]["body"])


def test_chatbridge_preserved_thinking_only_skips_sending_for_a_flash_model(mock_chat):
    from ttp.chatbridge import Bridge, to_chat
    req = to_chat(_think_history(2), "GLM-4.7-Flash", think=_THINK)
    assert not any(k in m for m in req["messages"] for k in ("reasoning_content", "reasoning", "_reasoning"))
    assert "chat_template_kwargs" not in req
    up = mock_chat((200, {"choices": [{"message": {"content": "done", "reasoning_content": "x"},
                                       "finish_reason": "stop"}]}),
                   (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}))
    with Bridge(up.url, _CB_KEY, "glm-4.7-flash", thinking=_THINK) as b:
        _, got = _post(b, _think_history(1))
        relay = {"model": "m", "messages": [{"role": "user", "content": "hi"},
                                            {"role": "assistant", "content": "a", "reasoning_content": "r"}]}
        assert _post(b, relay, path="/v1/chat/completions")[0] == 200
        assert b.stats()["thinking"] == {"field": "reasoning", "returned": 1, "sent": 0}
    assert json.loads(got)["content"][0]["thinking"] == "x", "a skipped model still gets its own answer's reasoning"
    assert up.seen[1]["body"]["messages"][1] == {"role": "assistant", "content": "a"}, "relay strips it too"


def test_chatbridge_preserved_thinking_streams_a_signed_thinking_block_before_text_and_tools(mock_chat):
    from ttp.chatbridge import Bridge
    chunks = [{"choices": [{"delta": {"role": "assistant", "reasoning_content": "step "}}]},
              {"choices": [{"delta": {"reasoning": "one"}}]},
              {"choices": [{"delta": {"content": "hi"}}]},
              {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a",
                                                      "function": {"name": "Bash", "arguments": "{}"}}]}}]},
              {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}]
    up = mock_chat((200, chunks), (200, chunks))
    with Bridge(up.url, _CB_KEY, "glm-x", thinking=_THINK) as b:
        _, sse = _post(b, {"max_tokens": 50, "stream": True, "messages": [{"role": "user", "content": "go"}]})
        assert b.stats()["thinking"]["returned"] == 1
    with Bridge(up.url, _CB_KEY, "glm-x") as b:
        _, off = _post(b, {"max_tokens": 50, "stream": True, "messages": [{"role": "user", "content": "go"}]})
    ev = _cb_events(sse)
    starts = [(e["index"], e["content_block"]["type"]) for e in ev if e["type"] == "content_block_start"]
    assert starts == [(0, "thinking"), (1, "text"), (2, "tool_use")]
    deltas = [e["delta"] for e in ev if e["type"] == "content_block_delta" and e["index"] == 0]
    assert [d.get("thinking") for d in deltas if d["type"] == "thinking_delta"] == ["step ", "one"]
    assert deltas[-1]["type"] == "signature_delta" and deltas[-1]["signature"].startswith("ttp-")
    stops = [e["index"] for e in ev if e["type"] == "content_block_stop"]
    assert stops == [0, 1, 2], "each block ends before the next starts"
    assert [e["content_block"]["type"] for e in _cb_events(off) if e["type"] == "content_block_start"] == [
        "thinking", "text", "tool_use"], "off still returns reasoning; only sending it back is off"


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
def test_chatbridge_relay_counts_returned_reasoning(mock_chat, stream):
    from ttp.chatbridge import Bridge
    whole = {"choices": [{"message": {"content": "done", "reasoning_content": "because"},
                          "finish_reason": "stop"}]}
    chunks = [{"choices": [{"delta": {"reasoning_content": "because"}}]},
              {"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]}]
    up = mock_chat((200, chunks if stream else whole))
    with Bridge(up.url, _CB_KEY, "kimi-k3.1-pro", thinking=_THINK) as b:
        code, _ = _post(b, {"model": "m", "messages": [{"role": "user", "content": "go"}],
                            "stream": stream}, path="/v1/chat/completions")
        assert code == 200
        assert b.stats()["thinking"]["returned"] == 1


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
def test_chatbridge_relay_marks_a_returned_tool_call_as_awaiting_its_result_until_the_next_request(mock_chat, stream):
    from ttp.chatbridge import Bridge
    call = {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}
    called = {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}, "finish_reason": "tool_calls"}]}
    called_chunks = [{"choices": [{"delta": {"tool_calls": [{"index": 0, **call}]}}]},
                     {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}]
    text = {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}
    text_chunks = [{"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]}]
    up = mock_chat((200, called_chunks if stream else called), (200, text_chunks if stream else text))
    with Bridge(up.url, _CB_KEY, "up-model") as b:
        assert not b.awaiting
        assert _post(b, {"model": "m", "messages": [], "stream": stream}, path="/v1/chat/completions")[0] == 200
        assert b.awaiting, "the answer holds a tool call the agent has not answered"
        assert _post(b, {"model": "m", "messages": [], "stream": stream}, path="/v1/chat/completions")[0] == 200
        assert not b.awaiting, "a plain answer, and the request that answered the call, clear it"


class _AwaitingBridge:
    """A bridge for the runner that says whether the agent's last answer is an unanswered tool call."""
    def __init__(self, awaiting):
        self.awaiting = awaiting
        self.on_swap = None

    def start(self):
        return self

    def server_wait_s(self):
        return 0.0

    def stats(self):
        return {}

    def stop(self):
        pass


def _awaiting_run(tmp_path, monkeypatch, awaiting, silence_s, tool_timeout_s=6):
    # The agent (a mini-swe-agent) writes nothing while one command runs: a silent stream of `silence_s`.
    from ttp import chatbridge, chatjob, runner
    monkeypatch.setenv("TTP_TEST_POLL_S", "0.1")
    monkeypatch.setattr(runner, "TOOL_GRACE_S", 0.5)
    monkeypatch.setattr(chatbridge.Bridge, "from_settings", lambda _spec: _AwaitingBridge(awaiting))
    monkeypatch.setattr(chatjob, "agent_env", lambda *_args: {})
    agent = tmp_path / "agent.py"
    agent.write_text(_WAIT_AGENT)
    run_dir = tmp_path / f"run-{awaiting}-{silence_s}"
    run_dir.mkdir()
    (run_dir / "prompt.md").write_text("x")
    (run_dir / "run.json").write_text(json.dumps({
        "argv": [sys.executable, str(agent), "silent", str(silence_s)], "cwd": str(tmp_path), "provider": "fake",
        "bridge": {"endpoint": "cloud", "model": "m"}, "timeout_s": 60, "stall_s": 1,
        "tool_timeout_s": tool_timeout_s}))
    runner.supervise(run_dir)
    return json.loads((run_dir / "exit.json").read_text())


def test_a_run_waiting_for_its_tool_call_is_not_stalled_while_the_call_may_still_run(env, tmp_path, monkeypatch):
    info = _awaiting_run(tmp_path, monkeypatch, True, 4)   # 4 s of silence, stall_s 1, the command's timeout 6 s
    assert info.get("stopped") != "stalled" and info["rc"] == 0, info


def test_a_silent_run_with_no_tool_call_waiting_is_stalled_at_stall_s(env, tmp_path, monkeypatch):
    info = _awaiting_run(tmp_path, monkeypatch, False, 30)
    assert info["stopped"] == "stalled" and info["ended"] - info["started"] < 15, info


def test_a_run_waiting_for_a_tool_call_past_its_timeout_and_grace_is_stalled(env, tmp_path, monkeypatch):
    info = _awaiting_run(tmp_path, monkeypatch, True, 30, tool_timeout_s=2)   # stalled at 2 s + 0.5 s grace
    assert info["stopped"] == "stalled" and info["ended"] - info["started"] < 15, info


def test_chatbridge_relay_moves_reasoning_to_one_field_in_order(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat((200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}),
                   (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}))
    msgs = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": "a", "reasoning": "r0"},
            {"role": "user", "content": "more"},
            {"role": "assistant", "content": "b", "reasoning_content": "r1", "reasoning": "dup"},
            {"role": "user", "content": "go"}]
    with Bridge(up.url, _CB_KEY, "glm-x", thinking=_THINK) as b:
        assert _post(b, {"model": "m", "messages": msgs}, path="/v1/chat/completions")[0] == 200
        assert b.stats()["thinking"]["sent"] == 2
    with Bridge(up.url, _CB_KEY, "glm-x") as b:   # off: passed through unchanged
        assert _post(b, {"model": "m", "messages": msgs}, path="/v1/chat/completions")[0] == 200
    sent = [m for m in up.seen[0]["body"]["messages"] if m["role"] == "assistant"]
    assert sent == [{"role": "assistant", "content": "a", "reasoning": "r0"},
                    {"role": "assistant", "content": "b", "reasoning": "r1"}], "reasoning_content first, one field"
    assert up.seen[0]["body"]["chat_template_kwargs"] == {"clear_thinking": False}
    assert up.seen[1]["body"]["messages"] == msgs and "chat_template_kwargs" not in up.seen[1]["body"]


# Vendor defaults (providers.chat.vendor_defaults, chatbridge.vendor_levers): off by default, all levers
# or each alone, per run by TTP_CHAT_VENDOR_DEFAULTS.

def test_chatbridge_vendor_defaults_off_by_default_and_all_on_for_one_run(monkeypatch):
    from ttp import chatbridge
    monkeypatch.delenv("TTP_CHAT_VENDOR_DEFAULTS", raising=False)
    cfg = {"providers": {"chat": {"endpoint": "cloud", "tiers": {"standard": {"model": "zai/GLM-5.3",
                                                                              "context_window": 110000}}}}}
    plain = chatbridge.settings(cfg, "standard", "zai/GLM-5.3", "medium")
    assert plain["context_window"] == 110000 and "fields" not in plain and "vendor" not in plain, "off by default"
    assert "client_timeout_ms" not in plain and "attribution_header" not in plain
    monkeypatch.setenv("TTP_CHAT_VENDOR_DEFAULTS", "1")
    got = chatbridge.settings(cfg, "standard", "zai/GLM-5.3", "medium")
    assert got["vendor"] == list(chatbridge.VENDOR_LEVERS)
    assert got["fields"] == {"temperature": 1.0, "top_p": 0.95, "reasoning_effort": "high"}
    assert got["context_window"] == 1_000_000, "the real window replaces the tier's compact window"
    assert got["client_timeout_ms"] == 3_000_000 and got["attribution_header"] is False
    assert "fields" not in chatbridge.settings(cfg, "standard", "other-model", "medium"), "no family: nothing"
    monkeypatch.setenv("TTP_CHAT_VENDOR_DEFAULTS", "0")
    on = {"providers": {"chat": {**cfg["providers"]["chat"], "vendor_defaults": True}}}
    assert "vendor" not in chatbridge.settings(on, "standard", "zai/GLM-5.3", "high"), "0 forces it off"


def test_chatbridge_vendor_effort_map_never_leaves_an_effort_to_the_endpoint_default(monkeypatch):
    from ttp import chatbridge
    monkeypatch.delenv("TTP_CHAT_VENDOR_DEFAULTS", raising=False)
    cfg = {"providers": {"chat": {"endpoint": "cloud", "vendor_defaults": {"effort_map": True}}}}
    got = {e: chatbridge.settings(cfg, "light", "glm-5.3", e)["fields"] for e in (*chatbridge.EFFORTS, "")}
    assert got == {"low": {"reasoning_effort": "low"}, "medium": {"reasoning_effort": "high"},
                   "high": {"reasoning_effort": "high"}, "xhigh": {"reasoning_effort": "max"},
                   "max": {"reasoning_effort": "max"}, "": {"reasoning_effort": "high"}}, "no silent max"
    s = chatbridge.settings(cfg, "light", "glm-5.3", "low")
    assert "context_window" not in s and "client_timeout_ms" not in s and "attribution_header" not in s, "one lever only"
    pinned = {"providers": {"chat": {**cfg["providers"]["chat"],
                                     "effort_fields": {"glm-5.3": {"low": {"reasoning_effort": "max"}}}}}}
    assert chatbridge.settings(pinned, "light", "glm-5.3", "low")["fields"] == {"reasoning_effort": "max"}, \
        "effort_fields win"


def test_chatbridge_vendor_levers_by_name_values_override_standins_and_config_problems(monkeypatch):
    from ttp import chatbridge, project
    monkeypatch.setenv("TTP_CHAT_VENDOR_DEFAULTS", "sampling, timeout")
    cfg = {"providers": {"chat": {"endpoint": "cloud",
                                  "vendor_values": {"GLM": {"sampling": {"temperature": 0.7}, "timeout_ms": 900000},
                                                    "kimi": {"context_window": 256000}}}}}
    s = chatbridge.settings(cfg, "light", "glm-5.3", "high", standins=["kimi-k2"], served=["/x"])
    assert s["vendor"] == ["sampling", "timeout"] and s["fields"] == {"temperature": 0.7}
    assert s["client_timeout_ms"] == 900000 and "context_window" not in s
    monkeypatch.setenv("TTP_CHAT_VENDOR_DEFAULTS", "context_window")
    s = chatbridge.settings(cfg, "light", "glm-5.3", "high", standins=["kimi-k2"], served=["/x"])
    assert s["context_window"] == 1_000_000 and s["standins"] == [{"model": "kimi-k2", "context_window": 256000}]
    monkeypatch.delenv("TTP_CHAT_VENDOR_DEFAULTS")
    assert chatbridge.config_problems(cfg) == [] and project.unknown_key_hint("providers.chat.vendor_defaults") is None
    for bad in ({"vendor_defaults": "yes"}, {"vendor_defaults": {"speed": True}}, {"vendor_defaults": {"sampling": 1}},
                {"vendor_values": {"glm": 3}}, {"vendor_values": {"glm": {"effort_map": {"huge": "max"}}}},
                {"vendor_values": {"glm": {"sampling": {"model": "x"}}}},
                {"vendor_values": {"glm": {"timeout_ms": -1}}}):
        entry = {"endpoint": "cloud", "vendor_defaults": True, **bad}
        got = chatbridge.config_problems({"providers": {"chat": entry}})
        assert len(got) == 1 and "vendor_" in got[0], bad
        assert chatbridge.vendor_levers(entry, environ={}) == [], "an invalid entry stays off"


def test_chatbridge_vendor_defaults_reach_the_request_and_the_agent_env(mock_chat, monkeypatch):
    from ttp import chatbridge
    monkeypatch.setenv("TTP_CHAT_VENDOR_DEFAULTS", "1")
    s = chatbridge.settings({"providers": {"chat": {"endpoint": "cloud"}}}, "light", "glm-5.3", "xhigh")
    reply = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
    up = mock_chat((200, reply))
    b = chatbridge.Bridge(up.url, _CB_KEY, "glm-5.3", effort=s["effort"], fields=s["fields"],
                          context_window=s["context_window"], client_timeout_ms=s["client_timeout_ms"],
                          attribution_header=s["attribution_header"], vendor=s["vendor"])
    with b:
        _post(b, {"max_tokens": 50, "temperature": 0.2, "messages": [{"role": "user", "content": "hi"}]})
        env, st = b.env(), b.stats()
    body = up.seen[0]["body"]
    assert body["temperature"] == 1.0 and body["top_p"] == 0.95 and body["reasoning_effort"] == "max"
    assert env["API_TIMEOUT_MS"] == "3000000" and env["CLAUDE_CODE_ATTRIBUTION_HEADER"] == "0"
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "1000000"
    assert b.timeout >= 3000, "the bridge waits upstream as long as the agent does"
    assert st["vendor"] == list(chatbridge.VENDOR_LEVERS)
    off = chatbridge.Bridge(up.url, _CB_KEY, "glm-5.3")
    assert "API_TIMEOUT_MS" not in off.env() and "CLAUDE_CODE_ATTRIBUTION_HEADER" not in off.env()


def test_a_review_run_that_starts_on_the_chat_provider_raises_one_high_observation(env, monkeypatch):
    from ttp import daemon as dmod
    from ttp import runclass
    p = make(env)
    _route_config(p)
    d = dmod.Daemon(p.base)
    seen = []
    monkeypatch.setattr(d, "observe", lambda source, text, hint=None, **k: seen.append((source, hint, k.get("key"), text)))

    class Proc:   # never a real runner
        pid = 4242
    real = subprocess.Popen
    monkeypatch.setattr(dmod.subprocess, "Popen",
                        lambda argv, *a, **k: Proc() if "ttp.runner" in argv else real(argv, *a, **k))
    work = p.db.add_task("work", "s", kind="work", tier="light", priority=3)
    d.start_run("worker", "go", "chat", "light", str(p.root), task=p.db.task(work))
    review = p.db.add_task("Review #1: x", "s", kind="review", tier="light", priority=3)
    d.start_run("reviewer", "go", "claude", "light", str(p.root), task=p.db.task(review))
    assert seen == []
    d.start_run("reviewer", "go", "chat", "light", str(p.root), task=p.db.task(review), note={runclass.KEY: "rebase"})
    assert [(s, h, k) for s, h, k, _ in seen] == [("daemon:review-on-glm", "high", "review-on-glm")]
    assert f"review task {review}" in seen[0][3] and "run class rebase" in seen[0][3]


def _minute_body(reset: float, resource="llm_requests", window="minute", limit=25) -> dict:
    """The endpoint's quota 429 for a short window: its per-minute request cap, resetting at `reset`."""
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(reset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"error": {"code": "quota_exceeded",
                      "message": f"Quota exceeded for {resource} on model example/model ({window} limit: {limit})",
                      "quota": {"limit": limit, "resets_at": stamp, "resource_type": resource, "used": limit,
                                "window": window}}}


def _quota_bridge(monkeypatch, tmp_path, mock_chat, *answers):
    from ttp import glmquota, project
    from ttp.chatbridge import Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)   # the host's shared quota and pacing files
    monkeypatch.setattr(glmquota, "pace", lambda *a, **k: 0.0)   # the clock stands still here: no pacing waits
    up = mock_chat(*answers)
    with Bridge(up.url, _CB_KEY, "example/model", quota={"key": "cloud", "window_s": 3600}) as b:
        slept = []
        b._sleep = slept.append
        code, text = _post(b, _HI)
        st = b.stats()
    return code, st, slept, len([r for r in up.seen if r["path"].endswith("/chat/completions")])


@pytest.mark.parametrize("mode,timeout_s,stopped", [
    ("worker", 600, None), ("worker-deadline", 30, "timeout"), ("bench", 30, None)])
def test_minute_quota_waits_are_server_wait_bounded_by_the_runs_own_rule(
        monkeypatch, tmp_path, mock_chat, mode, timeout_s, stopped):
    from ttp import benchrun, chatbridge, project, runner
    body = _minute_body(time.time() + 85)
    up = mock_chat(*[(429, body)] * 6, _OK)
    run_dir, _, run_env = _chat_run(tmp_path, up)
    spec = json.loads((run_dir / "run.json").read_text())
    spec.update(stall_s=2, timeout_s=timeout_s)
    if mode == "bench":
        spec.update(agent_time=True, ceiling_s=600)
    (run_dir / "run.json").write_text(json.dumps(spec))
    clock = tmp_path / "awake"
    clock.write_text("0")
    monkeypatch.setenv("TTP_HOME", run_env["TTP_HOME"])
    monkeypatch.setattr(project, "HOME_DIR", Path(run_env["TTP_HOME"]))
    monkeypatch.setenv("TTP_TEST_AWAKE_FILE", str(clock))
    monkeypatch.setenv("TTP_TEST_POLL_S", "0.01")

    def wait(seconds):
        time.sleep(0.03)   # let the runner observe the fake-clock wait without waiting 85 real seconds
        clock.write_text(str(float(clock.read_text()) + seconds))

    start = chatbridge.Bridge.start
    def start_waiting(self):
        got = start(self)
        self._sleep = wait
        return got
    monkeypatch.setattr(chatbridge.Bridge, "start", start_waiting)
    runner.supervise(run_dir)
    info = json.loads((run_dir / "exit.json").read_text())
    assert info.get("stopped") == stopped and (info["rc"] == 0) == (stopped is None), info
    assert "quota_until" not in info["bridge"] and benchrun.endpoint_fault(info) == "", info
    assert info["bridge"]["server"]["wait_s"] > (450 if stopped is None else 0), info
    if mode == "bench":
        assert info["limits"]["rule"] == "agent_time" and info["limits"]["agent_s"] < timeout_s, info


def test_a_minute_quota_429_is_waited_out_inside_the_run_and_the_same_call_succeeds(monkeypatch, tmp_path, mock_chat):
    from ttp import chatbridge, glmquota
    from ttp.chatbridge import QUOTA_JITTER_S
    t0 = time.time()
    reset = (t0 // 60 + 1) * 60 + 1   # a resets_at at most ~61 s away
    short_wait, pace_full, pace = chatbridge.short_quota_wait, glmquota.pace_full, glmquota.pace
    monkeypatch.setattr(chatbridge, "short_quota_wait", lambda detail, got: short_wait(detail, got, t0))
    monkeypatch.setattr(glmquota, "pace_full", lambda model, got, **kw: pace_full(model, got, t0, **kw))
    code, st, slept, sent = _quota_bridge(monkeypatch, tmp_path, mock_chat, (429, _minute_body(reset)), _OK)
    # The call went out again after the reset and the answer came back: no quota stop for the runner, and
    # the hourly token store keeps its own window (a minute's request cap is no token quota).
    assert code == 200 and sent == 2 and "quota_until" not in st and len(slept) == 1, st
    assert reset - t0 + QUOTA_JITTER_S[0] <= slept[0] <= reset - t0 + QUOTA_JITTER_S[1], (slept, reset - t0)
    assert st["quota_waited_s"] == round(slept[0], 1)
    assert glmquota._read(glmquota._file("cloud")).get("window_s") != 60
    # The model's minute is marked full: the host's next call to it books the next minute.
    assert pace("example/model", t0) > 0


def test_minute_quota_wait_stops_resending_after_the_client_disconnects(monkeypatch, tmp_path, mock_chat):
    from ttp import chatbridge, glmquota, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    monkeypatch.setattr(glmquota, "pace", lambda *a, **k: 0.0)
    up = mock_chat((429, _minute_body(time.time() + 60)), _OK)
    finished = threading.Event()
    send = chatbridge.Bridge._send

    def sending(self, *args, **kwargs):
        try:
            return send(self, *args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(chatbridge.Bridge, "_send", sending)
    with chatbridge.Bridge(up.url, _CB_KEY, "example/model", quota={"key": "cloud", "window_s": 3600}) as b:
        client = http.client.HTTPConnection(*b.server.server_address, timeout=5)
        b._sleep = lambda seconds: client.close()
        client.request("POST", "/v1/messages", json.dumps(_HI),
                       {"Content-Type": "application/json", "x-api-key": b.token})
        assert finished.wait(5), "the disconnected call did not leave the upstream loop"
        st = b.stats()
    assert len([r for r in up.seen if r["path"].endswith("/chat/completions")]) == 1, up.seen
    assert "quota_until" not in st, st


def test_minute_quota_retry_handles_disconnect_peek_results(mock_chat):
    from ttp import chatbridge
    up = mock_chat()
    body = _minute_body(time.time() + 60)

    def call(answer):
        class Peer:
            def recv(self, *args):
                if isinstance(answer, Exception):
                    raise answer
                return answer

        calls, slept = [], []
        with chatbridge.Bridge(up.url, _CB_KEY, "example/model") as b:
            def open_upstream(req):
                calls.append(req)
                if len(calls) == 1:
                    raise urllib.error.HTTPError("upstream", 429, "quota", None,
                                                 io.BytesIO(json.dumps(body).encode()))
                return object()
            b._timed_open = lambda h, req, held: open_upstream(req)
            b._sleep = slept.append
            got = b._send(types.SimpleNamespace(connection=Peer()), lambda used: {"model": used})
        return got, calls, slept

    for answer, resent in [(BlockingIOError(), True), (InterruptedError(), True),
                           (ConnectionResetError(), False), (b"", False)]:
        got, calls, slept = call(answer)
        assert (got is not None) == resent and len(calls) == (2 if resent else 1), (answer, got, calls)
        assert len(slept) == 1, (answer, slept)


@pytest.mark.parametrize("ahead,kind", [
    (None, None),   # the hourly token quota (its resets_at is past)
    (1800, ("llm_tokens", "hourly", 100000000)),   # an hourly cut half an hour out
    (300, ("llm_requests", "burst", 25)),   # a short window resetting more than 90 s away
], ids=["hourly-past", "hourly", "far-reset"])
def test_an_hourly_or_far_quota_429_still_stops_the_run(monkeypatch, tmp_path, mock_chat, ahead, kind):
    body = _QUOTA_BODY if ahead is None else _minute_body(time.time() + ahead, *kind)
    code, st, slept, sent = _quota_bridge(monkeypatch, tmp_path, mock_chat, (429, body), _OK)
    assert code == 429 and sent == 1 and slept == [] and st["quota_until"], st


def test_an_hourly_quota_429_near_its_reset_is_waited_out_but_never_paces_as_a_minute_cap(
        monkeypatch, tmp_path, mock_chat):
    from ttp import glmquota
    pace = glmquota.pace
    near = (429, _minute_body(time.time() + 60, "llm_tokens", "hourly", 100000000))
    code, st, slept, sent = _quota_bridge(monkeypatch, tmp_path, mock_chat, near, _OK)
    assert code == 200 and sent == 2 and len(slept) == 1 and "quota_until" not in st, st
    assert pace("example/model") == 0 and glmquota._read(glmquota._file(glmquota.PACE_KEY)) == {}


def test_minute_quota_waits_continue_until_the_same_call_succeeds(monkeypatch, tmp_path, mock_chat):
    body = _minute_body(time.time() + 85)
    t0 = time.monotonic()
    code, st, slept, sent = _quota_bridge(monkeypatch, tmp_path, mock_chat, *[(429, body)] * 6, _OK)
    ran = time.monotonic() - t0
    # Repeated minute windows are server wait, not a reason to end the run: all six are waited out.
    assert code == 200 and len(slept) == 6 and sent == 7 and sum(slept) > 450, (slept, st)
    assert "quota_until" not in st and st["quota_waited_s"] == round(sum(slept), 1)
    # The sleeps are mocked, so the server wait is their sum plus the real time the six 429 calls took
    # (a failed call's own duration is wait too): between the two, however slow the host is.
    assert round(sum(slept), 1) <= st["server"]["wait_s"] <= round(sum(slept) + ran, 1), (
        "server wait, not agent silence", slept, ran, st)


def test_a_calls_pace_waits_and_short_quota_windows_keep_their_bounds(monkeypatch, tmp_path):
    from ttp import glmquota, project
    from ttp.chatbridge import QUOTA_SHORT_S, short_quota_wait
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    now = 1_800_000_030.0
    glmquota.pace_full("example/model", {"limit": 25, "window_s": 60}, now)
    waits = [glmquota.pace("example/model", now, target=1) for _ in range(40)]
    # Past PACE_AHEAD minutes out a call is sent unpaced (and the minute 429 is then waited out), so no
    # single pace wait passes PACE_AHEAD minutes.
    assert max(waits) <= glmquota.PACE_AHEAD * 60 + glmquota.PACE_JITTER_S and waits.count(0.0) > 1, waits
    for ahead in (60, 89, 91, 5000):
        detail = json.dumps(_minute_body(now + ahead))
        left = short_quota_wait(detail, glmquota.parse(detail), now)
        assert left is not None and left <= QUOTA_SHORT_S or ahead > QUOTA_SHORT_S and left is None, (ahead, left)


def test_quota_waits_do_not_consume_the_calls_capacity_retry_budget(monkeypatch, tmp_path, mock_chat):
    import random
    from ttp import chatbridge, glmquota, project
    from ttp.chatbridge import CALL_HOLD_MAX_S, QUOTA_JITTER_S, Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    maxpace = glmquota.PACE_AHEAD * 60 + glmquota.PACE_JITTER_S
    monkeypatch.setattr(glmquota, "pace", lambda *a, **k: maxpace)   # every attempt is booked the longest wait
    now = 1_800_000_000.0
    real = chatbridge.short_quota_wait
    monkeypatch.setattr(chatbridge, "short_quota_wait", lambda detail, got, at=None: real(detail, got, now))
    monkeypatch.setattr(random, "uniform", lambda a, b: b)
    up = mock_chat(*[(429, _minute_body(now + 80))] * 8, _OK)
    with Bridge(up.url, _CB_KEY, "example/model", quota={"key": "cloud", "window_s": 3600}) as b:
        slept = []
        b._sleep = slept.append
        code, _ = _post(b, _HI)
        st = b.stats()
    assert code == 200 and "quota_until" not in st
    assert slept == [maxpace, 80 + QUOTA_JITTER_S[1]] * 8 + [maxpace], slept
    assert sum(slept) > CALL_HOLD_MAX_S, slept


def _book(glmquota, model, n, now, target=23):
    for _ in range(n):
        glmquota.pace(model, now, target=target)


def test_a_minute_429_lowers_the_pace_to_this_hosts_count_and_it_climbs_back_slowly(monkeypatch, tmp_path):
    from ttp import glmquota, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    m, t0 = "example/model", 1_800_000_030.0
    got = {"limit": 25, "window_s": 60}
    adapt = lambda: glmquota._read(glmquota._file(glmquota.PACE_KEY)).get(m, {}).get("adapt")
    glmquota.pace_full(m, got, t0 - 120)
    assert adapt() is None   # no call counted in that minute: nothing to lower to
    _book(glmquota, m, 9, t0)
    glmquota.pace_full(m, got, t0)   # the 429 came after 9 of this host's calls: the others sent 16
    assert adapt() == {"to": 8, "at": t0}
    # A second 429 in the already-full minute does not lower it again.
    glmquota.pace_full(m, got, t0 + 1)
    assert adapt() == {"to": 8, "at": t0}
    # The next calls a minute on fit the pace as it has climbed (9): 9 start at once, the rest wait for a minute with room.
    t1 = t0 + glmquota.PACE_RAISE_S
    assert sum(glmquota.pace(m, t1, target=23) == 0 for _ in range(12)) == 9
    # It climbs one call every PACE_RAISE_S; the settings' target and the limit stay its ceiling.
    t2 = t0 + 3 * glmquota.PACE_RAISE_S + 1
    assert glmquota._adapted(adapt(), t2) == 11
    assert glmquota._adapted(adapt(), t0 + glmquota.PACE_RAISE_S - 1) == 8
    assert sum(glmquota.pace(m, t2, target=23) == 0 for _ in range(30)) == 11
    assert sum(glmquota.pace(m, t2 + 600, target=10) == 0 for _ in range(30)) == 10


def test_a_second_lowering_never_passes_the_pace_as_it_stands_nor_drops_below_one(monkeypatch, tmp_path):
    from ttp import glmquota, project
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    m, t0 = "example/model", 1_800_000_030.0
    got = {"limit": 25, "window_s": 60}
    adapt = lambda: glmquota._read(glmquota._file(glmquota.PACE_KEY)).get(m, {}).get("adapt")
    glmquota.pace_full(m, got, t0 - 120)
    _book(glmquota, m, 6, t0)
    glmquota.pace_full(m, got, t0)
    assert adapt()["to"] == 5
    # Two minutes on: 12 calls counted (booked with the lowering off), but the pace stands at 5, so it is not raised to 11.
    t1 = t0 + 2 * 60
    for _ in range(12):
        glmquota.pace(m, t1, adaptive=False)
    glmquota.pace_full(m, got, t1)
    assert adapt() == {"to": glmquota._adapted({"to": 5, "at": t0}, t1), "at": t1} and adapt()["to"] < 11
    # One call counted: the lowered pace stays at 1.
    t2 = t0 + 3600
    glmquota.pace_full(m, got, t2 - 120)
    st = glmquota._read(glmquota._file(glmquota.PACE_KEY))
    st[m].pop("adapt", None)
    glmquota._write(glmquota._file(glmquota.PACE_KEY), st)
    _book(glmquota, m, 1, t2)
    glmquota.pace_full(m, got, t2)
    assert adapt()["to"] == 1


def test_pace_adaptive_off_keeps_the_fixed_pace_and_the_bridge_passes_the_setting(monkeypatch, tmp_path, mock_chat):
    from ttp import glmquota, project
    from ttp.chatbridge import Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    m, t0 = "example/model", 1_800_000_030.0
    got = {"limit": 25, "window_s": 60}
    glmquota.pace_full(m, got, t0 - 120)
    _book(glmquota, m, 9, t0)
    glmquota.pace_full(m, got, t0, adaptive=False)
    assert "adapt" not in glmquota._read(glmquota._file(glmquota.PACE_KEY))[m]
    assert sum(glmquota.pace(m, t0 + 60, target=23, adaptive=False) == 0 for _ in range(30)) == 23
    assert glmquota.conf({"providers": {"chat": {"endpoint": "cloud"}}})["pace_adaptive"] is True
    # Through the bridge: the call that is refused by the minute cap lowers the pace, or not as the setting says.
    for adaptive in (True, False):
        glmquota._write(glmquota._file(glmquota.PACE_KEY), {})
        glmquota.pace_full("example/bridge", got, time.time() - 120)
        up = mock_chat((429, _minute_body(time.time() + 30)), _OK)
        q = {"key": "cloud", "window_s": 3600, "pace_per_minute": 23, "pace_adaptive": adaptive}
        with Bridge(up.url, _CB_KEY, "example/bridge", quota=q) as b:
            b._sleep = lambda s: None
            _post(b, _HI)
        st = glmquota._read(glmquota._file(glmquota.PACE_KEY))["example/bridge"]
        assert ("adapt" in st) == adaptive, (adaptive, st)


def test_a_zero_pace_target_never_takes_the_lock_and_quota_off_never_marks_a_minute_full(
        monkeypatch, tmp_path, mock_chat):
    from ttp import glmquota, project
    from ttp.chatbridge import Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    real = glmquota._locked
    monkeypatch.setattr(glmquota, "_locked", lambda key: pytest.fail("pace took the lock"))
    assert glmquota.pace("example/model", 1_800_000_030.0, target=0) == 0
    monkeypatch.setattr(glmquota, "_locked", real)
    up = mock_chat((429, _minute_body(time.time() + 30)), _OK)
    with Bridge(up.url, _CB_KEY, "example/model") as b:   # no quota setting: quota off
        b._sleep = lambda s: None
        assert _post(b, _HI)[0] == 200
    assert glmquota._read(glmquota._file(glmquota.PACE_KEY)) == {}


def test_glm_pacing_keeps_concurrent_calls_under_the_minute_limit_and_fails_open(monkeypatch, tmp_path):
    from collections import Counter
    from ttp import glmquota, project
    from ttp.chatbridge import Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    now = 1_800_000_030.0   # half way through a minute
    assert glmquota.pace("example/model", now) == 0   # never refused by a minute 429: not paced
    glmquota.pace_full("example/model", {"limit": 25, "window_s": 60}, now - 20)
    waits = []
    threads = [threading.Thread(target=lambda: waits.append(glmquota.pace("example/model", now))) for _ in range(30)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # The refused minute is full: 30 calls from many runs at once book the next minutes, 23 (pace_per_minute's
    # default, a little under the cap of 25) in each, every call waiting to its minute's start.
    per_minute = Counter((now + w) // 60 for w in waits)
    assert sorted(per_minute.values()) == [7, 23] and min(per_minute) == (now + 30) // 60, per_minute
    assert all(30 <= w <= 32 or 90 <= w <= 92 for w in waits), waits   # each spread over its minute's first 2 s
    # The setting moves the target, never above the 429's limit; 0 turns pacing off.
    later = now + 600
    assert Counter((later + glmquota.pace("example/model", later, target=10)) // 60 for _ in range(12))[later // 60] == 10
    assert sum(glmquota.pace("example/model", later + 120, target=40) == 0 for _ in range(30)) == 25
    assert glmquota.pace("example/model", later + 240, target=0) == 0
    # Through the bridge: a model whose minute is full holds the next call until the next minute, with the
    # quota's pace_per_minute (its setting, glmquota.conf); quota off (no quota) paces nothing.
    q = {"key": "cloud", "window_s": 3600, "pace_per_minute": 23}
    glmquota.pace_full("example/full", {"limit": 25, "window_s": 60})
    for quota, paced in ((q, True), (None, False)):
        with Bridge("http://127.0.0.1:9", _CB_KEY, "example/full", quota=quota) as b:
            slept = []
            b._sleep = slept.append
            b._open = lambda req, left=None: (_ for _ in ()).throw(urllib.error.URLError("refused"))
            _post(b, _HI)
        assert (bool(slept) and 0 < slept[0] <= 62) == paced, (quota, slept)
    # A counting error never holds a call: pace answers 0 and the bridge sends it.
    monkeypatch.setattr(glmquota, "_locked", lambda key: (_ for _ in ()).throw(OSError("disk full")))
    assert glmquota.pace("example/model", now) == 0
    with Bridge("http://127.0.0.1:9", _CB_KEY, "example/model", quota=q) as b:
        b._sleep = lambda s: pytest.fail(f"paced {s} s on a counting error")
        b._open = lambda req, left=None: (_ for _ in ()).throw(urllib.error.URLError("refused"))
        assert _post(b, _HI)[0] != 200   # it went to _open, no pacing wait


def test_one_calls_busy_retries_and_pace_waits_together_stay_under_the_call_hold(monkeypatch, tmp_path, mock_chat):
    from ttp import glmquota, project
    from ttp.chatbridge import CALL_HOLD_MAX_S, Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    maxpace = glmquota.PACE_AHEAD * 60 + glmquota.PACE_JITTER_S
    monkeypatch.setattr(glmquota, "pace", lambda *a, **k: maxpace)   # every attempt is booked the longest wait
    up = mock_chat(*[(429, {"error": {"message": "currently at capacity, retry after 100 seconds"}})] * 12, _OK)
    with Bridge(up.url, _CB_KEY, "example/model", busy_retries=10, busy_wait_s=10_000) as b:
        slept = []
        b._sleep = slept.append
        b._jitter = lambda w: w
        code, text = _post(b, _HI)
    # Still a capacity stop to the agent, and what the call slept (busy and pace waits) never passes the hold.
    assert code == 429 and "stayed at capacity" in text and len(slept) > 2, (code, text, slept)
    assert sum(slept) <= CALL_HOLD_MAX_S, (sum(slept), slept)


def test_the_in_flight_slot_wait_is_capped_at_what_is_left_of_the_call_hold(monkeypatch, tmp_path, mock_chat):
    from ttp import glmquota, inflight, project
    from ttp.chatbridge import CALL_HOLD_MAX_S, Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    monkeypatch.setattr(glmquota, "pace", lambda *a, **k: 100.0)
    asked = []

    def acquire(timeout_s, *a, **k):
        asked.append(timeout_s)
        return None   # the cap stays full
    monkeypatch.setattr(inflight, "acquire", acquire)
    up = mock_chat(_OK)
    with Bridge(up.url, _CB_KEY, "example/model") as b:
        b._sleep = lambda s: None
        code, text = _post(b, _HI)
        assert b.timeout > CALL_HOLD_MAX_S
    assert asked == [CALL_HOLD_MAX_S - 100.0], asked
    assert code == 529 and "overloaded" in text and not up.seen


def test_a_long_in_flight_slot_wait_counts_against_the_busy_retries_of_the_same_call(monkeypatch, tmp_path, mock_chat):
    from ttp import glmquota, inflight, project
    from ttp.chatbridge import Bridge
    monkeypatch.setattr(project, "HOME_DIR", tmp_path)
    monkeypatch.setattr(glmquota, "pace", lambda *a, **k: 0.0)
    monkeypatch.setattr(inflight, "acquire", lambda *a, **k: inflight.Slot(waited_s=300.0))
    up = mock_chat((429, {"error": {"message": "currently at capacity, retry after 100 seconds"}}), _OK)
    with Bridge(up.url, _CB_KEY, "example/model") as b:
        slept = []
        b._sleep = slept.append
        b._jitter = lambda w: w
        code, text = _post(b, _HI)
    # 300 s held for the slot leaves no room for a 100 s busy wait and another pace: a capacity stop at once.
    assert code == 429 and "stayed at capacity" in text and not slept, (code, slept)


def _results(*pairs, error=False):
    """A Messages body whose last user turn holds one tool_result per (id, text)."""
    calls = [{"type": "tool_use", "id": i, "name": "Bash", "input": {}} for i, _ in pairs]
    back = [{"type": "tool_result", "tool_use_id": i, "content": t, "is_error": error} for i, t in pairs]
    return {"max_tokens": 5, "messages": [{"role": "user", "content": "go"},
                                          {"role": "assistant", "content": calls}, {"role": "user", "content": back}]}


def _tool_msgs(req):
    return [m["content"] for m in req["messages"] if m["role"] == "tool"]


def test_spill_keeps_a_reused_or_odd_tool_use_id_from_overwriting_another_result(tmp_path):
    from ttp.chatbridge import Spill, to_chat
    sp = Spill(tmp_path, 100, "spill")
    one, two = "1" * 3000, "2" * 3000
    for ident, text in (("a:1", one), ("a_1", two), ("a:1", two)):
        to_chat(_results((ident, text)), "m", spill=sp)
    assert sorted(f.read_text()[:1] for f in tmp_path.iterdir()) == ["1", "2", "2"]


def test_spill_passes_a_result_at_or_under_the_threshold_unchanged(tmp_path):
    from ttp.chatbridge import Spill, to_chat
    sp = Spill(tmp_path, 4000, "spill")
    for text in ("short", "x" * 4000):
        assert _tool_msgs(to_chat(_results(("t1", text)), "m", spill=sp)) == [text]
    assert not (tmp_path / "t1.txt").exists() and sp.export()["spilled"] == 0


def test_spill_cuts_a_result_over_the_threshold_to_head_tail_and_the_path(tmp_path):
    from ttp.chatbridge import Spill, to_chat
    text = "HEAD" + "m" * 9000 + "Traceback: boom"
    sent, = _tool_msgs(to_chat(_results(("t1", text)), "m", spill=Spill(tmp_path, 4000, "spill")))
    path = tmp_path / "t1.txt"
    assert path.read_text() == text
    assert sent.startswith("HEAD") and sent.endswith(f"[cut {len(text) - 1500} of {len(text)} chars; full text: {path}]")
    assert "Traceback: boom" in sent and len(sent) < 1500 + 300 and "read" not in sent.split("[cut")[1].split("full text:")[0]
    # An error result is cut the same way, its prefix kept and its tail (the error) visible.
    err, = _tool_msgs(to_chat(_results(("t2", text), error=True), "m", spill=Spill(tmp_path, 4000, "spill")))
    assert err.startswith("Error: HEAD") and "Traceback: boom" in err and (tmp_path / "t2.txt").read_text() == text


def test_spill_writes_the_file_and_counts_once_per_tool_use_id(tmp_path):
    from ttp.chatbridge import Spill, to_chat
    sp = Spill(tmp_path, 1600, "spill")
    body = _results(("t1", "a" * 5000))
    first = to_chat(body, "m", spill=sp)
    (tmp_path / "t1.txt").write_text("replaced")   # Claude Code resends the history: no second write
    again = to_chat(body, "m", spill=sp)
    assert first == again and (tmp_path / "t1.txt").read_text() == "replaced"
    assert sp.export() == {"arm": "spill", "over": 1, "spilled": 1, "chars_in": 5000, "chars_sent": len(_tool_msgs(first)[0])}


def test_spill_is_off_at_zero_and_a_failed_write_sends_the_result_whole(tmp_path):
    from ttp.chatbridge import Bridge, Spill, to_chat
    assert Spill.for_run({"tool_spill_chars": 0}, tmp_path) is None
    assert Bridge("http://127.0.0.1:9", _CB_KEY, "m").stats().get("spill") is None
    blocked = tmp_path / "file"
    blocked.write_text("")
    text = "z" * 9000
    sp = Spill(blocked, 100, "spill")
    assert [_tool_msgs(to_chat(_results(("t1", text)), "m", spill=sp)) for _ in (1, 2)] == [[text], [text]]
    assert sp.export()["spilled"] == 0 and sp.export()["over"] == 1


def test_spill_never_sends_a_result_longer_than_it_came(tmp_path):
    from ttp.chatbridge import Spill, to_chat
    sp = Spill(tmp_path, 1000, "spill")   # a limit under what a cut sends: head, tail and the path line
    sizes = range(1000, 2000, 25)
    sent = [_tool_msgs(to_chat(_results((f"t{n}", "y" * n)), "m", spill=sp))[0] for n in sizes]
    cut = sum(len(s) < n for s, n in zip(sent, sizes))
    assert all(len(s) <= n for s, n in zip(sent, sizes)) and 0 < cut < len(sizes)
    assert sp.export()["over"] == sp.export()["spilled"] == cut == len(list(tmp_path.iterdir()))


def test_spill_never_fails_a_request_on_a_result_the_base_sends(tmp_path, mock_chat):
    from ttp.chatbridge import Bridge, Spill
    # Half an emoji left by output truncation arrives as a lone '\ud83d' escape.
    text = "s" * 5000 + "\ud83d"
    up = mock_chat(_OK)
    with Bridge(up.url, _CB_KEY, "m") as b:
        b.spill = Spill(tmp_path, 4000, "spill")
        code, _ = _post(b, _results(("t1", text)))
        rec = b.stats()["spill"]
    sent, = _tool_msgs(up.seen[0]["body"])
    assert code == 200 and rec["spilled"] == 1 and sent.endswith(f"full text: {tmp_path / 't1.txt'}]")
    assert (tmp_path / "t1.txt").read_text(encoding="utf-8") == "s" * 5000 + "?"
    # The file is UTF-8 whatever the host's locale, so text an ASCII locale cannot encode is cut too.
    probe = ("import pathlib, sys; from ttp.chatbridge import Spill; sp = Spill(pathlib.Path(sys.argv[1]), 100, 'spill'); "
             "sp.apply('t2', chr(233) * 3000); print(sp.export()['spilled'])")
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    got = subprocess.run([sys.executable, "-c", probe, str(tmp_path)], cwd=str(RUNTIME), env=env,
                         capture_output=True, text=True, timeout=60)
    assert got.stdout.strip() == "1" and (tmp_path / "t2.txt").read_text(encoding="utf-8") == "\u00e9" * 3000, got.stderr


def test_spill_arm_is_a_stable_hash_of_the_run_id_and_control_counts_without_cutting(tmp_path):
    from ttp.chatbridge import Spill, to_chat
    runs = [tmp_path / str(n) for n in range(200)]
    assert {Spill.for_run({}, d).arm for d in runs} == {"spill"}, "the default puts every run in the spill arm"
    half = [Spill.for_run({"tool_spill_ab_pct": 50}, d).arm for d in runs]
    assert half == [Spill.for_run({"tool_spill_ab_pct": 50}, d).arm for d in runs] and 60 < half.count("spill") < 140
    assert {Spill.for_run({"tool_spill_ab_pct": 0}, d).arm for d in runs} == {"control"}
    assert {Spill.for_run({"tool_spill_ab_pct": 150}, d).arm for d in runs} == {"spill"}   # an invalid share: the default
    ctl = Spill(tmp_path, 100, "control")
    text = "c" * 5000
    assert _tool_msgs(to_chat(_results(("t1", text)), "m", spill=ctl)) == [text] and not (tmp_path / "t1.txt").exists()
    assert ctl.export() == {"arm": "control", "over": 1, "spilled": 0, "chars_in": 5000, "chars_sent": 5000}


def test_spill_adds_no_request_and_lands_in_the_bridge_record(tmp_path, mock_chat):
    from ttp.chatbridge import Bridge, Spill
    counts = {}
    for arm in ("spill", "control"):
        up = mock_chat(_OK)
        with Bridge(up.url, _CB_KEY, "m") as b:
            b.spill = Spill(tmp_path / arm, 100, arm)
            code, _ = _post(b, _results(("t1", "q" * 5000)))
            rec = b.stats()["spill"]
        assert code == 200 and rec["arm"] == arm and rec["over"] == 1
        counts[arm] = [r for r in up.seen if r.get("path", "").endswith("/chat/completions")]
        sent = _tool_msgs(counts[arm][0]["body"])
        assert (len(sent[0]) < 5000) == (arm == "spill")
    assert len(counts["spill"]) == len(counts["control"]) == 1   # by construction: one upstream call each
    assert rec["chars_sent"] == 5000 and (tmp_path / "spill" / "t1.txt").exists()


def test_spill_settings_reach_the_bridge_entry_and_bad_values_are_reported():
    from ttp import chatbridge, project
    cfg = {"providers": {"chat": {"endpoint": "cloud", "tool_spill_chars": 2000, "tool_spill_ab_pct": 25}}}
    got = chatbridge.settings(cfg, "standard", "m")
    assert got["tool_spill_chars"] == 2000 and got["tool_spill_ab_pct"] == 25 and chatbridge.config_problems(cfg) == []
    assert [project.unknown_key_hint(f"providers.chat.{k}") for k in got if k.startswith("tool_spill")] == [None, None]
    for bad in ({"tool_spill_chars": -1}, {"tool_spill_chars": "x"}, {"tool_spill_chars": 0.5}, {"tool_spill_ab_pct": 101}):
        cfg = {"providers": {"chat": {"endpoint": "cloud", **bad}}}
        # Reported, and the default applies: the bad value never reaches the run's bridge entry.
        assert any("tool_spill" in p for p in chatbridge.config_problems(cfg)) and not set(bad) & set(chatbridge.settings(cfg, "standard", "m"))


def test_spill_record_carries_the_arm_with_the_run_token_split_and_request_count(tmp_path, mock_chat):
    from ttp.chatbridge import Bridge, Spill
    used = {"prompt_tokens": 1200, "completion_tokens": 30, "prompt_tokens_details": {"cached_tokens": 1000}}
    up = mock_chat((200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": used}),
                   (200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": used}))
    with Bridge(up.url, _CB_KEY, "m") as b:
        b.spill = Spill(tmp_path, 100, "spill")
        for n in (1, 2):
            _post(b, _results((f"t{n}", "q" * 5000)))
        st = b.stats()
    assert st["spill"]["arm"] == "spill"
    assert {k: st["usage"][k] for k in ("calls", "input_tokens", "cache_read_input_tokens", "output_tokens")} == {
        "calls": 2, "input_tokens": 400, "cache_read_input_tokens": 2000, "output_tokens": 60}


_STREAM_BODY = {"model": "m", "max_tokens": 5, "stream": True, "messages": [{"role": "user", "content": "hi"}]}
_IDLE_CHUNK = {"choices": [{"delta": {"content": "part"}}]}


def test_chatbridge_cuts_a_silent_stream_after_the_idle_limit_and_counts_it_hung():
    from ttp.chatbridge import Bridge
    up = _SlowChat(6, [_IDLE_CHUNK])   # accepts the call and sends nothing for 6 s
    try:
        with Bridge(up.url, _CB_KEY, "m", idle_timeout_s=0.5) as b:
            t0 = time.time()
            code, text = _post(b, _STREAM_BODY)
            spent = time.time() - t0
            st = b.stats()
    finally:
        up.close()
    assert spent < 4 and code == 500 and json.loads(text)["error"]["type"] == "api_error", (spent, code, text)
    assert st["faults"] == {"down": 1, "hung": 1}


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("call_s", [None, 30])   # None: the default call limit
def test_chatbridge_cuts_a_stream_that_goes_silent_mid_answer_and_counts_it_hung(path, call_s):
    import http.client
    from ttp.chatbridge import Bridge
    up = _SlowChat(6, [_IDLE_CHUNK], first_s=0)   # one chunk at once, then silent past the client's own 5 s
    try:
        with Bridge(up.url, _CB_KEY, "m", idle_timeout_s=0.5, call_timeout_s=call_s) as b:
            c = http.client.HTTPConnection(*b.server.server_address, timeout=5)   # keep-alive, unlike urllib
            t0 = time.time()
            c.request("POST", path, json.dumps(_STREAM_BODY), {"Content-Type": "application/json", "x-api-key": b.token})
            try:
                text = c.getresponse().read().decode()
            except http.client.IncompleteRead:   # the relay passes a broken stream on as broken
                text = None
            spent = time.time() - t0
            st = b.stats()
            c.close()
    finally:
        up.close()
    assert spent < 4 and st["faults"] == {"down": 1, "hung": 1}, (spent, st["faults"])
    assert text is None if path == "/v1/chat/completions" else _cb_events(text)[-1]["error"]["type"] == "api_error", text


@pytest.mark.parametrize("idle", [1.0, 0])   # 0: no idle limit
def test_chatbridge_lets_a_slow_but_steady_stream_finish_past_the_idle_limit(idle):
    from ttp.chatbridge import Bridge
    up = _SlowChat(0.4, [_IDLE_CHUNK] * 4)   # about 2 s in all, never silent for the 1 s limit
    try:
        with Bridge(up.url, _CB_KEY, "m", idle_timeout_s=idle) as b:
            code, text = _post(b, _STREAM_BODY)
            st = b.stats()
    finally:
        up.close()
    assert code == 200 and text.count("part") == 4 and st["faults"] == {}


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
def test_chatbridge_cuts_a_whole_answer_call_whose_upstream_goes_silent_at_the_idle_limit_and_counts_it_hung(path):
    import http.client
    from ttp.chatbridge import Bridge
    up = _SlowChat(6, [_IDLE_CHUNK], first_s=0)   # one chunk at once, then silent past the client's own 5 s
    try:
        with Bridge(up.url, _CB_KEY, "m", idle_timeout_s=0.5) as b:
            c = http.client.HTTPConnection(*b.server.server_address, timeout=5)
            t0 = time.time()
            c.request("POST", path, json.dumps({**_STREAM_BODY, "stream": False}),
                      {"Content-Type": "application/json", "x-api-key": b.token})
            resp = c.getresponse()
            code, text = resp.status, resp.read().decode()
            spent = time.time() - t0
            st = b.stats()
            c.close()
    finally:
        up.close()
    assert spent < 4 and code == 500 and json.loads(text)["error"]["type"] == "api_error", (spent, code, text)
    assert st["faults"] == {"down": 1, "hung": 1}


def test_chatbridge_whole_answer_that_trickles_past_the_call_timeout_is_cut_and_counted_hung():
    from ttp.chatbridge import Bridge
    up = _SlowChat(0.2, [_IDLE_CHUNK] * 40)   # a chunk every 0.2 s: never idle for 1 s, 8 s in all
    try:
        with Bridge(up.url, _CB_KEY, "m", timeout=1.5, idle_timeout_s=1) as b:
            t0 = time.time()
            code, text = _post(b, {**_STREAM_BODY, "stream": False}, path="/v1/chat/completions")
            spent, st = time.time() - t0, b.stats()
    finally:
        up.close()
    assert spent < 4 and code == 500 and st["faults"] == {"down": 1, "hung": 1}, (spent, code, st["faults"])


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions"])
@pytest.mark.parametrize("delay, n, idle", [
    (0.2, 40, 1),   # a chunk every 0.2 s: never idle for 1 s, 8 s in all
    (1.6, 3, 0),    # a chunk at once, then a gap longer than the call limit, no idle limit
])
def test_chatbridge_stream_that_runs_past_the_call_timeout_is_cut_and_counted_hung(path, delay, n, idle):
    import http.client
    from ttp.chatbridge import Bridge
    up = _SlowChat(delay, [_IDLE_CHUNK] * n, first_s=0)
    try:
        with Bridge(up.url, _CB_KEY, "m", timeout=60, idle_timeout_s=idle, call_timeout_s=1.5) as b:
            c = http.client.HTTPConnection(*b.server.server_address, timeout=10)
            t0 = time.time()
            c.request("POST", path, json.dumps(_STREAM_BODY), {"Content-Type": "application/json", "x-api-key": b.token})
            try:
                text = c.getresponse().read().decode()
            except http.client.IncompleteRead:   # the relay passes a broken stream on as broken
                text = None
            spent, st = time.time() - t0, b.stats()
            c.close()
    finally:
        up.close()
    assert spent < 4 and st["faults"] == {"down": 1, "hung": 1}, (spent, st["faults"])
    if path == "/v1/chat/completions":
        assert text is None, text
    else:
        err = _cb_events(text)[-1]["error"]
        assert err["type"] == "api_error" and "call timeout" in err["message"] and text.count("part") < n, err


@pytest.mark.parametrize("idle", [1.0, 0])   # 0: no idle limit
def test_chatbridge_stream_that_ends_within_the_call_timeout_is_not_cut(idle):
    from ttp.chatbridge import Bridge
    up = _SlowChat(0.4, [_IDLE_CHUNK] * 4)   # about 2 s in all
    try:
        with Bridge(up.url, _CB_KEY, "m", idle_timeout_s=idle, call_timeout_s=5) as b:
            code, text = _post(b, _STREAM_BODY)
            st = b.stats()
    finally:
        up.close()
    assert code == 200 and text.count("part") == 4 and st["faults"] == {}, (code, st["faults"])


@pytest.mark.parametrize("body", [_STREAM_BODY, {**_STREAM_BODY, "stream": False}])
def test_chatbridge_cuts_a_call_the_endpoint_never_answers_at_the_call_limit_and_a_retry_is_cut_again(body):
    from ttp.chatbridge import Bridge
    up = _SlowChat(30, [_IDLE_CHUNK])   # accepts the call and never answers within the test
    try:
        with Bridge(up.url, _CB_KEY, "m", timeout=60, idle_timeout_s=0, call_timeout_s=1) as b:
            t0 = time.time()
            code, text = _post(b, body, path="/v1/chat/completions")
            first = time.time() - t0
            code2, _ = _post(b, body, path="/v1/chat/completions")   # the client's retry
            st = b.stats()
    finally:
        up.close()
    assert first < 4 and code == 500 and code2 == 500, (first, code, code2)
    err = json.loads(text)["error"]
    assert err["type"] == "api_error" and "did not answer" in err["message"], err
    assert st["faults"] == {"down": 2, "hung": 2}
    rows = st["server"]["per_call"]
    assert rows and all(r["st"] != "ok" for r in rows), rows


_FULL = (429, {"error": {"message": "at capacity"}}, {"Retry-After": "50"})   # a wait far past a short call limit


def _cut_bridge(up, **kw):
    from ttp.chatbridge import Bridge
    b = Bridge(up.url, _CB_KEY, "m", call_timeout_s=kw.pop("call_timeout_s", 1), **kw)
    b._jitter = lambda w: w
    return b


def _no_answer(text, call_s):
    err = json.loads(text)["error"]
    assert err["type"] == "api_error" and f"did not answer within {call_s} s" in err["message"], err


def test_chatbridge_cuts_a_call_whose_busy_wait_would_pass_the_call_limit_without_sleeping(mock_chat):
    up = mock_chat(_FULL, _OK)
    with _cut_bridge(up, busy_wait_s=600) as b:
        slept = []
        b._sleep = slept.append
        code, text = _post(b, _HI)
        st = b.stats()
    assert code == 500 and slept == [] and len(up.seen) == 1, (code, slept, len(up.seen))
    _no_answer(text, 1)
    assert st["faults"] == {"down": 1, "hung": 1}, st
    rows = st["server"]["per_call"]
    assert [r["st"] for r in rows] == ["capacity", "stream"] and rows[-1]["wait_s"] < 0.5, rows


def test_chatbridge_cuts_a_call_whose_quota_wait_would_pass_the_call_limit_without_sleeping(monkeypatch, mock_chat):
    from ttp import chatbridge
    monkeypatch.setattr(chatbridge, "short_quota_wait", lambda detail, got: 50.0 if "quota" in detail else None)
    up = mock_chat((429, _minute_body(time.time() + 50)), _OK)
    with _cut_bridge(up) as b:
        slept = []
        b._sleep = slept.append
        code, text = _post(b, _HI)
        st = b.stats()
    assert code == 500 and slept == [] and len(up.seen) == 1, (code, slept, len(up.seen))
    _no_answer(text, 1)
    assert st["faults"] == {"down": 1, "hung": 1}, st
    rows = st["server"]["per_call"]
    assert [r["st"] for r in rows] == ["capacity", "stream"] and rows[-1]["wait_s"] < 0.5, rows


def test_chatbridge_cuts_a_call_whose_wait_ran_out_the_limit_at_the_top_of_the_loop(mock_chat):
    up = mock_chat((429, {"error": {"message": "at capacity"}}, {"Retry-After": "1"}), _OK)
    with _cut_bridge(up, call_timeout_s=2, busy_wait_s=600) as b:
        b._sleep = lambda s: time.sleep(2.2)   # the wait itself runs past the limit
        code, text = _post(b, _HI)
        st = b.stats()
    assert code == 500 and len(up.seen) == 1, (code, len(up.seen))   # no second send after the limit
    _no_answer(text, 2)
    assert st["faults"] == {"down": 1, "hung": 1}, st
    rows = st["server"]["per_call"]
    assert rows[-1]["st"] == "stream" and rows[-1]["wait_s"] < 0.5, rows


def test_chatbridge_cut_adds_only_the_wait_not_already_recorded_to_the_server_wait(mock_chat):
    up = mock_chat((429, {"error": {"message": "at capacity"}}, {"Retry-After": "1"}), _FULL, _OK)
    with _cut_bridge(up, call_timeout_s=3, busy_wait_s=600) as b:
        t0 = time.monotonic()
        code, text = _post(b, _HI)   # sleeps 1 s for real, then the next wait is past the limit: cut
        spent = time.monotonic() - t0
        waited = b.calls.wait_s()
    _no_answer(text, 3)
    assert code == 500 and spent >= 1.0, (code, spent)
    assert waited <= spent + 0.3, (waited, spent)   # each second of the call counted once


def test_chatbridge_a_swap_during_a_cut_goes_again_and_the_new_model_gets_a_fresh_limit(mock_chat):
    up = mock_chat(_FULL, _OK)
    with _cut_bridge(up, busy_wait_s=600) as b:
        b._sleep = lambda s: None
        swaps = []

        def swapped(used):
            if swaps:
                return False
            swaps.append(used)
            time.sleep(1.1)   # the first model's limit is used up: only a fresh one lets the new model answer
            with b._swap_lock:
                b.model = "alt-model"
            return True
        b._swapped = swapped
        cut = []
        real_cut = b._cut
        b._cut = lambda h, used: cut.append(real_cut(h, used)) or cut[-1]
        code, text = _post(b, _HI)
        st = b.stats()
    assert cut == [False] and swaps == ["m"], (cut, swaps)   # the cut returned False: the call went again
    assert code == 200 and [r["body"]["model"] for r in up.seen if r["path"].endswith("/chat/completions")] == ["m", "alt-model"]
    assert [r["st"] for r in st["server"]["per_call"]][-2:] == ["stream", "ok"], st["server"]["per_call"]


def test_chatbridge_does_not_cut_a_slow_answer_under_the_call_limit_and_zero_turns_the_limit_off():
    from ttp.chatbridge import Bridge
    for limit in (5, 0):
        up = _SlowChat(0.2, [_IDLE_CHUNK] * 5)   # about 1 s in all, answering throughout
        try:
            with Bridge(up.url, _CB_KEY, "m", idle_timeout_s=0, call_timeout_s=limit) as b:
                code, text = _post(b, _STREAM_BODY)
                st = b.stats()
        finally:
            up.close()
        assert code == 200 and text.count("part") == 5 and st["faults"] == {}, (limit, code, st["faults"])


def test_chatbridge_call_limit_defaults_and_settings(env):
    from ttp import chatbridge
    chat = {"endpoint": "cloud", "base_url": "https://api.example.com/v1",
            "vendor_values": {"big": {"call_timeout_s": 900}}}
    cfg = {"providers": {"chat": chat}}
    assert chatbridge.Bridge("http://127.0.0.1:9", _CB_KEY, "m").call_s == chatbridge.CALL_TIMEOUT_S
    assert "call_timeout_s" not in chatbridge.settings(cfg, "light", "small-model")
    assert chatbridge.settings(cfg, "light", "big-model")["call_timeout_s"] == 900
    top = {"providers": {"chat": {**chat, "call_timeout_s": 5}}}
    assert chatbridge.settings(top, "light", "small-model")["call_timeout_s"] == chatbridge.CALL_TIMEOUT_MIN_S
    assert chatbridge.settings({"providers": {"chat": {**chat, "call_timeout_s": 0}}}, "light", "m")["call_timeout_s"] == 0
    assert any("call_timeout_s" in p for p in chatbridge.config_problems({"providers": {"chat": {**chat, "call_timeout_s": "soon"}}}))
    assert not any("call_timeout_s" in p for p in chatbridge.config_problems(cfg))


_PIECES = [
    {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "think "}}]},
    {"choices": [{"index": 0, "delta": {"reasoning_content": "hard"}}]},
    {"choices": [{"index": 0, "delta": {"content": "Hel"}}]},
    {"choices": [{"index": 0, "delta": {"content": "lo"}}]},
    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                        "function": {"name": "run", "arguments": '{"cmd": '}}]}}]},
    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"ls"}'}}]}}]},
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27,
                              "prompt_tokens_details": {"cached_tokens": 12}}},
]
_WHOLE = {"id": "c1", "object": "chat.completion", "model": "m", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
    "role": "assistant", "content": "Hello", "reasoning_content": "think hard",
    "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "run", "arguments": '{"cmd": "ls"}'}}]}}],
    "usage": {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27, "prompt_tokens_details": {"cached_tokens": 12}}}


def test_chatbridge_whole_answer_built_from_the_upstream_stream_equals_the_upstream_whole_answer(mock_chat):
    from ttp.chatbridge import Bridge
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False}
    whole, built = mock_chat((200, _WHOLE), (200, _WHOLE)), _SlowChat(0, _PIECES)
    try:
        got = {}
        for name, url in (("whole", whole.url), ("built", built.url)):
            with Bridge(url, _CB_KEY, "m") as b:
                got[name] = (json.loads(_post(b, body, path="/v1/chat/completions")[1]),
                             json.loads(_post(b, {**body, "max_tokens": 5}, path="/v1/messages")[1]))
    finally:
        built.close()
    msg = lambda r: r["choices"][0]["message"]
    for k in ("content", "reasoning_content", "tool_calls"):
        assert msg(got["built"][0])[k] == msg(got["whole"][0])[k], k
    assert got["built"][0]["choices"][0]["finish_reason"] == "tool_calls" and got["built"][0]["usage"] == _WHOLE["usage"]
    anth = lambda r: {k: v for k, v in r.items() if k != "id"}
    assert anth(got["built"][1]) == anth(got["whole"][1]) and got["built"][1]["usage"]["cache_read_input_tokens"] == 12


def test_chatbridge_whole_answer_falls_back_to_a_plain_request_when_the_upstream_refuses_a_stream(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat((400, {"error": {"message": "stream not supported", "type": "invalid_request_error"}}),
                   (200, _WHOLE), (200, _WHOLE))
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False}
    with Bridge(up.url, _CB_KEY, "m") as b:
        codes = [_post(b, body, path="/v1/chat/completions")[0] for _ in range(2)]
    sent = [x["body"] for x in up.seen if "body" in x]
    assert codes == [200, 200] and len(sent) == 3, (codes, sent)
    assert sent[0]["stream"] is True and not sent[1].get("stream") and not sent[2].get("stream")


def test_chatbridge_a_stream_refusal_is_kept_per_model_so_a_swapped_in_model_streams_again(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat((400, {"error": {"message": "stream not supported", "type": "invalid_request_error"}}),
                   (200, _WHOLE), (200, _WHOLE))
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
    with Bridge(up.url, _CB_KEY, "m") as b:
        _post(b, body, path="/v1/chat/completions")
        b.model = "other"   # what a swap to a stand-in does
        _post(b, body, path="/v1/chat/completions")
    sent = [x["body"] for x in up.seen if "body" in x]
    assert [x["model"] for x in sent] == ["m", "m", "other"], sent
    assert sent[0]["stream"] is True and not sent[1].get("stream") and sent[2]["stream"] is True


def test_chatbridge_a_whole_answer_whose_stream_finished_and_counted_then_went_quiet_is_complete():
    from ttp.chatbridge import Bridge
    up = _SlowChat(0, _PIECES, hold_s=6)   # finish_reason and usage sent, then silence without [DONE]
    try:
        with Bridge(up.url, _CB_KEY, "m", idle_timeout_s=0.5) as b:
            t0 = time.time()
            code, text = _post(b, {**_STREAM_BODY, "stream": False}, path="/v1/chat/completions")
            spent, st = time.time() - t0, b.stats()
    finally:
        up.close()
    assert spent < 4 and code == 200 and json.loads(text)["choices"][0]["message"]["content"] == "Hello", (spent, code, text)
    assert st["faults"] == {} and st["usage"]["output_tokens"] == 7


def test_chatbridge_a_whole_answer_without_usage_is_counted_as_an_estimate():
    from ttp.chatbridge import Bridge
    up = _SlowChat(0, _PIECES[:-1])   # an upstream that ignores stream_options.include_usage
    try:
        with Bridge(up.url, _CB_KEY, "m") as b:
            code, _ = _post(b, {**_STREAM_BODY, "stream": False}, path="/v1/chat/completions")
            usage = b.stats()["usage"]
    finally:
        up.close()
    assert code == 200 and usage["calls"] == 1 and usage["estimated"] == 1 and usage["output_tokens"] > 0, usage


def test_a_run_finishing_with_hung_calls_in_its_bridge_stats_lands_them_in_the_model_counts(env, monkeypatch):
    from ttp import modelquota
    from ttp.daemon import Daemon
    p = make(env)
    _route_config(p)
    d = Daemon(p.base)
    monkeypatch.setattr(d, "observe", lambda *a, **k: None)
    tid = p.db.add_task("build", "", kind="work", tier="light", priority=3, budget_usd=8.0, labels=[])
    _route_finish(p, d, tid, {"rc": 0, "bridge": {"last_fault": "", "faults": {"hung": 2}, "usage": {"calls": 5}}})
    assert modelquota._state()[_RT_MODEL]["calls"]["hung"] == 2


def test_chatbridge_idle_limit_setting_per_model_and_hung_calls_reach_the_model_counts(env, monkeypatch):
    from ttp import chatbridge, codearm, endpoint, modelquota, project
    chat = {"endpoint": "cloud", "base_url": "https://api.example.com/v1", "idle_timeout_s": 90,
            "vendor_values": {"big": {"idle_timeout_s": 300}}}
    cfg = {"providers": {"chat": chat}}
    assert chatbridge.settings(cfg, "light", "small-model")["idle_timeout_s"] == 90
    assert chatbridge.settings(cfg, "light", "big-model")["idle_timeout_s"] == 300
    assert "idle_timeout_s" not in chatbridge.settings({"providers": {"chat": {**chat, "idle_timeout_s": None}}}, "light", "m")
    assert any("idle_timeout_s" in p for p in chatbridge.config_problems({"providers": {"chat": {**chat, "idle_timeout_s": "soon"}}}))
    for raw, bad in ((2.5, False), ("soon", True)):   # a model's own limit takes seconds as the top-level one does
        probs = chatbridge.config_problems({"providers": {"chat": {**chat, "vendor_values": {"big": {"idle_timeout_s": raw}}}}})
        assert any("big.idle_timeout_s" in p for p in probs) is bad, probs
    b = codearm.run_summary({"usage": {"calls": 9}, "faults": {"hung": 2, "down": 2}})
    assert b["hung"] == 2
    modelquota.count("x-model", b["calls"], b["refusals"], hung=b["hung"])
    modelquota.count("x-model", 1, 0, hung=1)
    assert modelquota._state()["x-model"]["calls"]["hung"] == 3
    modelquota.count("all-hung", 0, 0, hung=2)   # no call finished: the hung ones still count
    assert modelquota._state()["all-hung"]["calls"]["hung"] == 2
    monkeypatch.setattr(project, "HOME_DIR", env["tmp"] / "secrets-home")
    endpoint.save("cloud", "https://api.example.com/v1", _CB_KEY, True, "HTTP 200")
    assert chatbridge.Bridge.from_settings(chatbridge.settings(cfg, "light", "big-model")).idle_s == 300


# Per-model request profile (vendor levers max_tokens_floor and cache_key, preserve_thinking.models): off by default.

_KIMI = "made-up-model-k"
_PROFILE_WORD = "model-k"
_PROFILE_ASK = [{"role": "user", "content": "hi"}]
_PROFILE_OK = (200, {"choices": [{"message": {"content": "x"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1}})


def _profiled(**chat):
    return {"providers": {"chat": {"endpoint": "cloud", "tiers": {"light": {"model": _KIMI}}, **chat}}}


_PROFILE = {_PROFILE_WORD: {"sampling": {"temperature": 1.0, "top_p": 0.95}, "max_tokens_floor": 4096, "cache_key": "prompt_cache_key"}}


def test_chatbridge_profile_levers_reach_the_request_only_when_on(mock_chat):
    from ttp.chatbridge import Bridge, settings
    off = settings(_profiled(vendor_values=_PROFILE), "light", _KIMI, "high")
    assert not {"fields", "max_tokens_floors", "attribution_header"} & set(off), "values without a lever change nothing"
    cfg = _profiled(vendor_values=_PROFILE, vendor_defaults={"sampling": True, "max_tokens_floor": True, "cache_key": True})
    on = settings(cfg, "light", _KIMI, "high")
    assert {k: on["fields"][k] for k in ("temperature", "top_p")} == {"temperature": 1.0, "top_p": 0.95}
    assert on["fields"]["prompt_cache_key"].startswith("ttp-") and on["max_tokens_floors"] == {_KIMI: 4096}
    assert not {"fields", "max_tokens_floors"} & set(settings(cfg, "light", "made-up-model-g", "high")), "another model"
    up = mock_chat(_PROFILE_OK)
    with Bridge(up.url, _CB_KEY, _KIMI, max_tokens=20, fields=on["fields"], max_tokens_floors=on["max_tokens_floors"]) as b:
        _post(b, {"max_tokens": 20, "messages": _PROFILE_ASK})
    sent = up.seen[0]["body"]
    assert sent["max_tokens"] == 4096 and sent["temperature"] == 1.0 and sent["top_p"] == 0.95
    assert sent["prompt_cache_key"] == on["fields"]["prompt_cache_key"]


def test_chatbridge_profile_one_lever_alone_sends_only_its_own_field():
    from ttp.chatbridge import settings
    for lever, key in (("cache_key", "prompt_cache_key"), ("sampling", "temperature")):
        s = settings(_profiled(vendor_values=_PROFILE, vendor_defaults={lever: True}), "light", _KIMI)
        assert key in s["fields"] and "max_tokens_floors" not in s and (lever == "sampling") == ("top_p" in s["fields"])
    assert "prompt_cache_key" not in settings(_profiled(vendor_values=_PROFILE, vendor_defaults={"sampling": True}),
                                              "light", _KIMI)["fields"]


def test_chatbridge_profile_unset_request_equals_the_plain_one(mock_chat):
    from ttp.chatbridge import Bridge, settings, to_chat
    s = settings(_profiled(), "light", _KIMI)
    up = mock_chat(_PROFILE_OK)
    assert not {"fields", "max_tokens_floors"} & set(s)
    with Bridge(up.url, _CB_KEY, _KIMI, fields=s.get("fields") or {}, max_tokens_floors=s.get("max_tokens_floors")) as b:
        _post(b, {"max_tokens": 20, "messages": _PROFILE_ASK})
    assert up.seen[0]["body"] == {**to_chat({"max_tokens": 20, "messages": _PROFILE_ASK}, _KIMI), "stream": True,
                                  "stream_options": {"include_usage": True}}, "nothing added when unset"


def test_chatbridge_profile_floor_never_lowers_a_larger_cap(mock_chat):
    from ttp.chatbridge import Bridge
    up = mock_chat(_PROFILE_OK, _PROFILE_OK)
    with Bridge(up.url, _CB_KEY, _KIMI, max_tokens=9000, max_tokens_floors={_KIMI: 4096}) as b:
        _post(b, {"max_tokens": 20, "messages": _PROFILE_ASK})
    with Bridge(up.url, _CB_KEY, _KIMI, max_tokens_floors={_KIMI: 4096}) as b:   # no cap set: none sent
        _post(b, {"max_tokens": 20, "messages": _PROFILE_ASK})
    assert up.seen[0]["body"]["max_tokens"] == 9000 and "max_tokens" not in up.seen[1]["body"]


def test_chatbridge_cache_key_is_stable_within_a_run_and_differs_across_runs(mock_chat):
    from ttp.chatbridge import Bridge, settings
    cfg = _profiled(vendor_values={_PROFILE_WORD: {"cache_key": "user"}}, vendor_defaults={"cache_key": True})
    runs = [settings(cfg, "light", _KIMI) for _ in range(2)]
    up = mock_chat(_PROFILE_OK, _PROFILE_OK, _PROFILE_OK)
    with Bridge(up.url, _CB_KEY, _KIMI, fields=runs[0]["fields"]) as b:
        for _ in range(2):
            _post(b, {"max_tokens": 20, "messages": _PROFILE_ASK})
    sent = {c["body"]["user"] for c in up.seen}
    assert sent == {runs[0]["fields"]["user"]} and runs[0]["fields"]["user"].startswith("ttp-")
    assert runs[0]["fields"]["user"] != runs[1]["fields"]["user"], "each run has its own key"


def test_chatbridge_keep_reasoning_follows_the_models_allowlist():
    from ttp.chatbridge import to_chat, skips_thinking, thinking_of
    think = thinking_of({"preserve_thinking": {"field": "reasoning_content", "models": [_KIMI]}})
    assert think["models"] == [_KIMI] and not skips_thinking(think, _KIMI) and skips_thinking(think, "made-up-model-g")
    req = to_chat(_think_history(2), _KIMI, think=think)
    assert [m["reasoning_content"] for m in req["messages"] if m["role"] == "assistant"] == ["why 0", "why 1"]
    assert not any("reasoning_content" in m for m in to_chat(_think_history(2), "made-up-model-g", think=think)["messages"])
    assert not any("reasoning_content" in m for m in to_chat(_think_history(2), _KIMI)["messages"]), \
        "off: the next request is unchanged"


def test_chatbridge_profile_config_problems_and_invalid_entries_send_nothing():
    from ttp import chatbridge
    for row in ({"max_tokens_floor": -1}, {"max_tokens_floor": True}, {"max_tokens_floor": "4096"}, {"cache_key": "api_key"}):
        cfg = _profiled(vendor_values={_PROFILE_WORD: row}, vendor_defaults=True)
        assert chatbridge.config_problems(cfg), row
        assert not chatbridge.vendor_levers(cfg["providers"]["chat"]), "an invalid entry keeps every lever off"
    assert chatbridge.config_problems(_profiled(vendor_values={_PROFILE_WORD: {"max_tokens_floor": 4096, "cache_key": "user"}})) == []


def test_chatbridge_a_user_word_in_an_error_does_not_drop_the_cache_key_field():
    from ttp.chatbridge import config_problems, rejects
    assert not rejects(400, "expected a user or tool message", {"user": "ttp-1"})
    assert rejects(400, "unknown field 'user'", {"user": "ttp-1"}) and rejects(400, "bad top_p", {"top_p": 0.9})
    assert config_problems(_profiled(preserve_thinking={"models": []})), "an empty allowlist is not a setting"


def test_chatbridge_stable_start_moves_the_environment_section_last_only_for_a_model_that_names_it(mock_chat):
    from ttp.chatbridge import Bridge, settings, stable_start
    system = "intro\n\n# Environment\n - Working directory: /x\n - Date: d\n\n# Tone\nbe brief"
    body = {"system": system, "messages": _PROFILE_ASK}
    assert stable_start(body)["system"] == "intro\n\n# Tone\nbe brief\n\n# Environment\n - Working directory: /x\n - Date: d"
    assert stable_start({"system": "no env here", "messages": []})["system"] == "no env here"
    last = {"system": "intro\n# Environment\n - d"}
    assert stable_start(last) is last, "already last: unchanged"
    values = {_PROFILE_WORD: {"stable_start": True}}
    assert "stable_start" not in settings(_profiled(vendor_values=values), "light", _KIMI), "no lever, no change"
    on = settings(_profiled(vendor_values=values, vendor_defaults={"stable_start": True}), "light", _KIMI)
    assert on["stable_start"] == [_KIMI]
    assert "stable_start" not in settings(_profiled(vendor_values={_PROFILE_WORD: {}}, vendor_defaults={"stable_start": True}),
                                          "light", _KIMI), "the model's values must name it"
    up = mock_chat(_PROFILE_OK)
    with Bridge(up.url, _CB_KEY, _KIMI, stable_start=on["stable_start"]) as b:
        _post(b, body)
    assert up.seen[0]["body"]["messages"][0]["content"].endswith("# Environment\n - Working directory: /x\n - Date: d")


_DETACH_PARENT = r'''
import json, os, sys
from pathlib import Path
from ttp import detach, locks
from ttp.chatbridge import Bridge
run = Path(sys.argv[1])
spec = json.loads((run / "run.json").read_text())
bridge = Bridge.from_settings(spec["bridge"]).start()
rc = run / "job.rc"
lock = locks.try_take([locks.job_lock(rc)], "detached job job", "chat child")
try:
    detach.start(rc, run / "job.log", [sys.executable, sys.argv[2], sys.argv[3], *sys.argv[4:]], str(run.parent),
                 {**os.environ, **bridge.env()}, lock)
finally:
    lock.close()
(run / "parent-url").write_text(bridge.url)
bridge.stop()
'''


def _detach_from_ended_parent(run_dir, run_env, script, seen, slow=0, extra=()):
    subprocess.run([sys.executable, "-c", _DETACH_PARENT, str(run_dir), str(script), str(seen), *extra],
                   cwd=str(RUNTIME), env={**run_env, "CB_AGENT_SLOW": str(slow)}, check=True,
                   timeout=_load_scaled(60))


def test_detached_chat_job_answers_after_its_parent_and_non_chat_is_unchanged(tmp_path, mock_chat, monkeypatch):
    from ttp import detach, locks
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "run.json").write_text(json.dumps({"provider": "claude"}))
    rc = plain / "job.rc"
    command = ["sh", "-c", "printf '%s' \"$MARKER\" > plain.out"]
    popen = detach.subprocess.Popen
    called = {}
    def capture(argv, *args, **kwargs):
        called["argv"] = argv
        return popen(argv, *args, **kwargs)
    monkeypatch.setattr(detach.subprocess, "Popen", capture)
    lock = locks.try_take([locks.job_lock(rc)], "detached job job", "plain child")
    try:
        detach.start(rc, plain / "job.log", command, str(plain), {**os.environ, "MARKER": "kept"}, lock)
    finally:
        lock.close()
    assert _wait_for(rc.exists) and rc.read_text().strip() == "0"
    assert (plain / "plain.out").read_text() == "kept" and called["argv"][-len(command):] == command

    up = mock_chat((200, {"choices": [{"message": {"content": "pong", "reasoning_content": "job thought"},
                                       "finish_reason": "stop"}]}))
    run_dir, seen, run_env = _chat_run(tmp_path, up)
    _detach_from_ended_parent(run_dir, run_env, tmp_path / "agent.py", seen, slow=2)
    rc = run_dir / "job.rc"
    # The wrapper writes the .rc, then its cleaner takes the job lock, removes the job's temp record under the
    # run dir and exits: the record gone and the lock free is the end of the job, so the scan below never meets
    # a dir being removed.
    assert _wait_for(lambda: rc.exists() and not detach.scratch(rc).exists() and locks.any_free([locks.job_lock(rc)]),
                     _load_scaled(60)) \
        and rc.read_text().strip() == "0", (run_dir / "job.log").read_text()
    got = json.loads(seen.read_text())
    blocks = got["reply"]["content"]
    assert blocks[0]["type"] == "thinking" and blocks[0]["thinking"] == "job thought"
    assert blocks[1] == {"type": "text", "text": "pong"}
    assert got["url"] != (run_dir / "parent-url").read_text(), "the job did not inherit the parent's dead port"
    assert _port_closed(got["url"]), "the job's bridge ends with the job"
    assert up.seen[0]["body"]["model"] == "up-model" and up.seen[0]["body"]["max_tokens"] == 64
    assert _CB_KEY not in json.dumps(got["env"]) and _CB_KEY not in json.dumps(got["argv"])
    for f in run_dir.rglob("*"):
        if f.is_file():
            assert _CB_KEY.encode() not in f.read_bytes(), f
    recorded = list(run_dir.glob("chatjob-*.json"))
    assert len(recorded) == 1
    job_stats = json.loads(recorded[0].read_text())
    assert job_stats["usage"]["calls"] == 1 and job_stats["server"]["per_call"]
    assert up.url not in json.dumps(job_stats) and _CB_KEY not in json.dumps(job_stats)
    parent = {"last_fault": "", "faults": {},
              "usage": {"calls": 2, "input_tokens": 20, "output_tokens": 4, "cache_read_input_tokens": 5}}
    (run_dir / "exit.json").write_text(json.dumps({"bridge": parent}))
    from types import SimpleNamespace
    from ttp import codearm, glmshare
    p = SimpleNamespace(runs=tmp_path)
    row = {"dir": str(run_dir)}
    accounted = glmshare._bridge_of(p, row)
    assert codearm.run_summary(accounted)["calls"] == 3
    assert accounted["usage"]["input_tokens"] == 20 + job_stats["usage"]["input_tokens"]
    assert glmshare._bridge_of(p, row) == accounted, "reading the run again counts each job once"


def test_detached_chat_jobs_bridge_stops_with_the_job(tmp_path, mock_chat):
    from ttp import detach
    up = mock_chat((200, {"choices": [{"message": {"content": "pong", "reasoning_content": "job thought"},
                                       "finish_reason": "stop"}]}))
    run_dir, seen, run_env = _chat_run(tmp_path, up)
    _detach_from_ended_parent(run_dir, run_env, tmp_path / "agent.py", seen, extra=("60",))
    assert _wait_for(seen.exists), (run_dir / "job.log").read_text()
    url = json.loads(seen.read_text())["url"]
    rc = run_dir / "job.rc"
    pid = int(detach.started(rc).read_text().split()[0])
    try:
        assert not _port_closed(url), "the parent's ended bridge must be replaced while the job runs"
    finally:
        detach.stop(rc, pid, "test stop")
    assert _wait_for(lambda: _port_closed(url)), "stopping the job also stops its bridge"
    stopped_stats = list(run_dir.glob("chatjob-*.json"))
    assert len(stopped_stats) == 1
    assert json.loads(stopped_stats[0].read_text())["usage"]["calls"] == 1


def test_detached_jobs_of_claude_cli_and_bench_harness_runs_keep_their_command(tmp_path):
    from ttp import chatjob
    bridge = {"endpoint": "cloud", "model": "up-model"}
    for extra in ({"bridge": {**bridge, "kind": "claude-cli"}}, {"bridge": bridge, "codex_proxy": {"bin": "proxy"}},
                  {"bridge": bridge, "cell_net": {"bridge_sock": "s"}}):
        (tmp_path / "run.json").write_text(json.dumps(extra))
        assert chatjob.detached_argv(tmp_path, ["agent"]) == ["agent"], extra
    (tmp_path / "run.json").write_text(json.dumps({"bridge": bridge}))
    assert chatjob.detached_argv(tmp_path, ["agent"])[-2:] == ["--", "agent"]


def test_detached_chat_job_without_a_bridge_still_runs_its_command(tmp_path, monkeypatch):
    from ttp import chatbridge, chatjob

    def no_key(_settings):
        raise chatbridge.BridgeError("no key for the endpoint")
    monkeypatch.setattr(chatbridge.Bridge, "from_settings", staticmethod(no_key))
    (tmp_path / "run.json").write_text(json.dumps({"bridge": {"endpoint": "cloud", "model": "up-model"}}))
    mark = tmp_path / "ran"
    assert chatjob.main([str(tmp_path), "--", sys.executable, "-c", f"open({str(mark)!r}, 'w')"]) == 0
    assert mark.exists()



def test_detached_chat_job_runs_when_its_run_spec_cannot_be_read(tmp_path, capsys):
    from ttp import chatjob
    command = [sys.executable, "-c", "import sys; open(sys.argv[1], 'w')", str(tmp_path / "ran")]
    for content in (None, "not json"):
        if content is None:
            (tmp_path / "run.json").unlink(missing_ok=True)
        else:
            (tmp_path / "run.json").write_text(content)
        (tmp_path / "ran").unlink(missing_ok=True)
        assert chatjob.main([str(tmp_path), "--", *command]) == 0
        assert (tmp_path / "ran").exists()
        assert "no model bridge" in capsys.readouterr().err


def test_detached_chat_job_stats_merge_all_counters(tmp_path):
    from ttp import chatjob
    def server(wait):
        row = {"st": "ok", "wait_s": wait, "out": 1, "tps": 1, "dur_s": 1}
        return {"calls": 1, "wait_s": wait, "per_call": [row]}
    own = {"usage": {"calls": 1}, "quota_waited_s": 1.5, "missing_local": 2,
           "inflight": {"calls": 1, "waits": 1, "waited_s": 1, "p90_s": 1},
           "server": server(2), "effort": "high", "quota_until": 10, "quota": {"resource": "parent", "window_s": 60}}
    job = {"usage": {"calls": 2}, "quota_waited_s": 2.5, "missing_local": 3,
           "inflight": {"calls": 2, "waits": 2, "waited_s": 4, "p90_s": 3},
           "server": server(5), "effort": "high", "quota_until": 20, "quota": {"resource": "job", "window_s": 60}}
    (tmp_path / "chatjob-1.json").write_text(json.dumps(job))
    got = chatjob.merged_stats(tmp_path, own)
    assert got["usage"]["calls"] == 3 and got["quota_waited_s"] == 4
    assert got["missing_local"] == 5 and got["inflight"] == {"calls": 3, "waits": 3, "waited_s": 5}
    assert got["server"]["calls"] == 2 and got["server"]["wait_s"] == 7
    assert got["quota_until"] == 20 and got["quota"] == {"resource": "job", "window_s": 60}


def test_detached_chat_job_saves_calls_still_active_when_the_command_exits(tmp_path):
    from ttp import detach
    up = _SlowChat(0.8, chunks=[{"choices": [{"delta": {"content": "pong"}}]}])
    run_dir, seen, run_env = _chat_run(tmp_path, up)
    child = tmp_path / "active.py"
    child.write_text("""import json, os, threading, time, urllib.request
req = urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages',
    data=json.dumps({'model': 'm', 'max_tokens': 10, 'messages': []}).encode(),
    headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + os.environ['ANTHROPIC_AUTH_TOKEN']})
threading.Thread(target=lambda: urllib.request.urlopen(req).read(), daemon=True).start()
time.sleep(0.2)
""")
    _detach_from_ended_parent(run_dir, run_env, child, seen)
    rc = run_dir / "job.rc"
    assert _wait_for(rc.exists, _load_scaled(60)) and rc.read_text().strip() == "0", \
        (run_dir / "job.log").read_text()
    recorded = list(run_dir.glob("chatjob-*.json"))
    assert len(recorded) == 1 and json.loads(recorded[0].read_text())["usage"]["calls"] == 1


def test_detached_chat_job_serializes_concurrent_stats_writes(tmp_path, monkeypatch):
    import threading
    from ttp import chatbridge, chatjob
    active, peak, guard = 0, 0, threading.Lock()
    def entered():
        nonlocal active, peak
        with guard:
            active, peak = active + 1, max(peak, active + 1)
        time.sleep(0.02)
    def left():
        nonlocal active
        with guard:
            active -= 1
    class FakeBridge:
        calls = 0
        def start(self):
            self.server = type("Server", (), {"daemon_threads": True})()
            return self
        def stats(self):
            entered()
            got = {"usage": {"calls": self.calls}}
            left()
            return got
        def stop(self):
            pass
    bridge = FakeBridge()
    monkeypatch.setattr(chatbridge.Bridge, "from_settings", lambda _spec: bridge)
    monkeypatch.setattr(chatjob, "agent_env", lambda *_args: {})
    (tmp_path / "run.json").write_text(json.dumps({"bridge": {"endpoint": "cloud", "model": "m"}}))
    real_save = chatjob._save_stats
    def save(path, stats):
        entered()
        real_save(path, stats)
        left()
    monkeypatch.setattr(chatjob, "_save_stats", save)
    def run(_argv, env):
        def called():
            bridge.calls += 1
            bridge.on_stats()
        threads = [threading.Thread(target=called) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return 0
    monkeypatch.setattr(chatjob.subprocess, "call", run)
    assert chatjob.main([str(tmp_path), "--", "agent"]) == 0
    assert peak == 1
    stats = [json.loads(f.read_text()) for f in tmp_path.glob("chatjob-*.json")]
    assert len(stats) == 1 and stats[0]["usage"]["calls"] == 2
