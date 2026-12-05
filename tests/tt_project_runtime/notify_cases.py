# Notification cases: the web app's browser notifications and the optional Slack channel's state and
# test. Run from tests/test_tt_project_runtime.py (see _include_cases there): helpers, fixtures and
# imports come from that file, and pytest collects these tests under it.
from __future__ import annotations


def _slack_api(fail_method=None, error="invalid_auth"):
    """A stand-in for the Slack Web API at the urlopen level: every call answers ok, except
    `fail_method`, which answers ok=false with `error` ('net': the network is down)."""
    calls = []

    def urlopen(req, timeout=None):
        import io
        import urllib.parse
        method = req.full_url.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in urllib.parse.parse_qs(req.data.decode()).items()}
        calls.append((method, params))
        if method == fail_method:
            if error == "net":
                raise urllib.error.URLError("connection refused")
            return io.BytesIO(json.dumps({"ok": False, "error": error}).encode())
        body = {"auth.test": {"ok": True, "bot_id": "B1"},
                "users.lookupByEmail": {"ok": True, "user": {"id": "U7"}},
                "conversations.open": {"ok": True, "channel": {"id": "D1"}},
                "chat.postMessage": {"ok": True, "ts": "1.0"}}.get(method, {"ok": True})
        return io.BytesIO(json.dumps(body).encode())
    urlopen.calls = calls
    return urlopen


def test_slack_status_names_each_state_and_says_slack_is_optional(env, monkeypatch):
    import ttp.project
    from ttp import slack
    secrets = {}
    monkeypatch.setattr(ttp.project, "load_secrets", lambda: secrets)
    off = {"notify": {"slack": False}}
    on = {"notify": {"slack": True, "slack_min_severity": "normal"}}
    got = slack.status(off)
    assert got["state"] == "not_configured" and "optional" in got["line"] and "ttp secret slack" in got["line"]
    assert slack.status(on)["state"] == "no_token" and "ttp secret slack" in slack.status(on)["line"]
    secrets["slack"] = {"bot_token": "test-bot-token", "user_id": "U1"}
    got = slack.status(off)
    assert got["state"] == "off" and "notify.slack true" in got["line"]
    got = slack.status(on)
    assert got == {"state": "on", "line": got["line"]} and "normal severity" in got["line"]
    got = slack.status(on, {"ts": 5.0, "error": "chat.postMessage: token_revoked"})
    assert got["state"] == "error" and got["since"] == 5.0 and got["line"].endswith("token_revoked")


def test_slack_send_test_reports_success_or_the_exact_error(env, monkeypatch):
    import ttp.project
    import ttp.slack
    from ttp import slack
    secrets = {}
    monkeypatch.setattr(ttp.project, "load_secrets", lambda: secrets)
    monkeypatch.setattr(ttp.slack.time, "sleep", lambda s: None)
    ok, text = slack.send_test("demo")
    assert not ok and "not configured" in text and "ttp secret slack" in text
    secrets["slack"] = {"bot_token": "test-bot-token", "user_email": "user@example.com"}
    api = _slack_api()
    monkeypatch.setattr(ttp.slack.urllib.request, "urlopen", api)
    ok, text = slack.send_test("demo")
    assert ok and "U7" in text, text
    post = [p for m, p in api.calls if m == "chat.postMessage"]
    assert len(post) == 1 and post[0]["channel"] == "D1" and post[0]["text"].startswith("[demo] Test message")
    for method, error, want in [("auth.test", "invalid_auth", "Slack test failed: auth.test: invalid_auth"),
                                ("users.lookupByEmail", "users_not_found", "users.lookupByEmail: users_not_found"),
                                ("chat.postMessage", "not_in_channel", "chat.postMessage: not_in_channel"),
                                ("auth.test", "net", "could not reach Slack")]:
        monkeypatch.setattr(ttp.slack.urllib.request, "urlopen", _slack_api(method, error))
        ok, text = slack.send_test("demo")
        assert not ok and want in text, (method, text)
    # No user to send to: the reason, not a traceback.
    secrets["slack"] = {"bot_token": "test-bot-token"}
    monkeypatch.setattr(ttp.slack.urllib.request, "urlopen", _slack_api())
    ok, text = slack.send_test("demo")
    assert not ok and "no Slack user id or email configured" in text


def test_notifier_test_slack_prints_the_outcome_and_exits_1_on_failure(env, monkeypatch, capsys):
    from ttp import cli, notifier, slack
    shown = []
    monkeypatch.setattr(notifier, "show", lambda *a, **kw: (shown.append(a), {"backend": "notify-send", "ok": True,
                        "confirmed": True, "error": "", "ts": 0.0})[1])   # show() returns its delivery result
    monkeypatch.setattr(notifier, "ensure_app", lambda: (None, ""))
    monkeypatch.setattr(slack, "send_test", lambda project="tt-project": (False, "Slack test failed: auth.test: invalid_auth"))
    with pytest.raises(SystemExit) as e:
        cli.main(["notifier", "test", "--slack"])
    assert e.value.code == 1 and "invalid_auth" in capsys.readouterr().out and shown == []
    monkeypatch.setattr(slack, "send_test", lambda project="tt-project": (True, "sent a test message to your Slack DM (user U1)"))
    cli.main(["notifier", "test", "--slack"])
    assert "sent a test message" in capsys.readouterr().out and shown == []
    cli.main(["notifier", "test"])                        # without --slack: the desktop test, as before
    assert len(shown) == 1


def test_a_failed_slack_send_shows_until_the_next_good_one(env, monkeypatch):
    import ttp.project
    from ttp import web
    failing = {"on": True}
    p, d = slack_daemon(env, monkeypatch, FakeSlackHTTP(lambda text: "token_revoked" if failing["on"] else None))
    monkeypatch.setattr(ttp.project, "load_secrets", lambda: {"slack": {"bot_token": "test-bot-token", "user_id": "U1"}})
    p.set_config("notify.slack", True)
    assert web.state_payload(p, p.db)["notify"]["slack"]["state"] == "on"
    p.db.post("in", "hi", chat="slack", channel="slack", kind="user", ref="9.0")
    p.db.post("out", "reply", chat="slack", ref="9.0")
    d.deliver_outbound()
    got = web.state_payload(p, p.db)["notify"]["slack"]
    assert got["state"] == "error" and "token_revoked" in got["line"] and got["since"], got
    failing["on"] = False
    d.deliver_outbound()
    assert web.state_payload(p, p.db)["notify"]["slack"]["state"] == "on"


class _CrashySlackDM:
    """A Slack DM at the urlopen level that keeps what was posted and returns it from
    conversations.history/replies as Slack does (& < > escaped). `crash_after_post` makes the next
    chat.postMessage post and then raise SystemExit, as a daemon killed right after posting."""

    def __init__(self):
        self.posts: list[dict] = []
        self.crash_after_post = False

    def sent(self, bot="B1"):
        return [m["text"] for m in self.posts if m["bot_id"] == bot]

    def __call__(self, req, timeout=None):
        import io
        import urllib.parse
        method = req.full_url.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in urllib.parse.parse_qs(req.data.decode(), keep_blank_values=True).items()}
        if method == "chat.postMessage":
            ts = f"{time.time() + len(self.posts) * 1e-3:.6f}"
            esc = params["text"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            self.posts.append({"ts": ts, "bot_id": "B1", "text": esc,
                               **({"thread_ts": params["thread_ts"]} if params.get("thread_ts") else {})})
            if self.crash_after_post:
                self.crash_after_post = False
                raise SystemExit("killed after the post")
            body = {"ok": True, "ts": ts}
        elif method in ("conversations.history", "conversations.replies"):
            thread = params.get("ts") if method == "conversations.replies" else None
            body = {"ok": True, "messages": [m for m in self.posts if float(m["ts"]) >= float(params["oldest"])
                                             and m.get("thread_ts") == thread]}
        else:
            body = {"auth.test": {"ok": True, "bot_id": "B1"},
                    "conversations.open": {"ok": True, "channel": {"id": "D1"}}}.get(method, {"ok": True})
        return io.BytesIO(json.dumps(body).encode())


def test_slack_outbound_posts_each_message_once_when_killed_after_the_post(env, monkeypatch):
    """A daemon killed between a Slack post and recording it finds the post in the DM on restart and
    records it instead of posting again; killed right after the record's commit, it skips the row; a
    marker with no post behind it (killed before posting) still posts. Each message reaches Slack once,
    top-level or in a thread, and another bot's post of the same text does not count."""
    from ttp.daemon import SLACK_SENDING_KEY, Daemon
    from ttp.slack import Slack
    dm = _CrashySlackDM()
    p, d = slack_daemon(env, monkeypatch, dm)

    def restarted():
        d = Daemon(p.base)
        d._slack = Slack("test-bot-token", user_id="U1")
        d.slack = lambda: d._slack
        return d

    p.db.post("in", "hi", chat="slack", channel="slack", kind="user", ref="9.0")
    top = p.db.post("out", "PR <ready> & green", severity="high")
    reply = p.db.post("out", "a  reply", chat="slack", ref="9.0")
    dm.posts.append({"ts": f"{time.time() - 1:.6f}", "bot_id": "B2", "text": f"[{p.name}] PR &lt;ready&gt; &amp; green"})
    for mid in (top, reply):                    # killed after the post, before its bookkeeping
        dm.crash_after_post = True
        with pytest.raises(SystemExit):
            d.deliver_outbound()
        assert p.db.kv(SLACK_SENDING_KEY)["id"] == mid
        assert not p.db.one("SELECT ext_id FROM messages WHERE id=?", (mid,))["ext_id"]
        d = restarted()
    d.deliver_outbound()
    assert dm.sent() == [f"[{p.name}] PR &lt;ready&gt; &amp; green", "a  reply"]
    rows = {r["id"]: r["ext_id"] for r in p.db.q("SELECT id, ext_id FROM messages WHERE id IN (?, ?)", (top, reply))}
    assert rows == {top: dm.posts[1]["ts"], reply: dm.posts[2]["ts"]} and dm.posts[2]["thread_ts"] == "9.0"
    assert int(p.db.kv("slack_last_out", 0)) == reply and not p.db.kv(SLACK_SENDING_KEY)
    assert set(rows.values()) <= set(p.db.kv("slack_threads", []))

    # Killed right after the commit that records the post: the restart moves on without posting.
    after = p.db.post("out", "after the commit", chat="slack", ref="9.0")

    class KillOnPop(dict):
        def pop(self, *a):
            raise SystemExit("killed after the commit")
    d._slack_rejects = KillOnPop()
    with pytest.raises(SystemExit):
        d.deliver_outbound()
    assert int(p.db.kv("slack_last_out", 0)) == after
    p.db.set_kv("slack_last_out", reply)       # a cursor left behind a recorded row (an older daemon)
    d = restarted()
    d.deliver_outbound()
    assert dm.sent().count("after the commit") == 1 and int(p.db.kv("slack_last_out", 0)) == after

    # Killed after setting the marker but before posting: the restart finds nothing and posts once, even
    # with the same text posted and recorded just before (another message's post).
    last = p.db.post("out", "never posted", chat="slack", ref="9.0")
    p.db.set_kv(SLACK_SENDING_KEY, {"id": last, "t": time.time()})
    d = restarted()
    d.deliver_outbound()
    d.deliver_outbound()
    assert dm.sent().count("never posted") == 1 and int(p.db.kv("slack_last_out", 0)) == last
    again = p.db.post("out", "never posted", chat="slack", ref="9.0")
    p.db.set_kv(SLACK_SENDING_KEY, {"id": again, "t": time.time()})
    d = restarted()
    d.deliver_outbound()
    assert dm.sent().count("never posted") == 2 and int(p.db.kv("slack_last_out", 0)) == again
    assert p.db.one("SELECT ext_id FROM messages WHERE id=?", (again,))["ext_id"] == dm.posts[-1]["ts"]


@needs_sockets
def test_web_notify_test_endpoint_returns_the_notification_and_the_slack_outcome(env, monkeypatch):
    p = make(env)
    from ttp import slack, web
    sent = []
    monkeypatch.setattr(slack, "send_test", lambda project: sent.append(project) or (False, "Slack test failed: auth.test: invalid_auth"))
    port = _start_web(p)

    def post(body, token=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/notify/test", method="POST", data=json.dumps(body).encode(),
                                     headers={"X-TTP-Token": token or web.token(p), "Content-Type": "application/json"})
        for _ in range(50):
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
            except OSError:
                time.sleep(0.1)
        raise AssertionError("the web app did not start")
    code, r = post({})
    assert code == 200 and r["title"] == f"{p.name}: test" and r["body"] and "slack" not in r and sent == []
    code, r = post({"slack": True})
    assert code == 200 and r["slack"] == {"ok": False, "text": "Slack test failed: auth.test: invalid_auth"} and sent == [p.name]
    assert post({}, token="wrong")[0] == 401


def test_web_app_notification_state_permission_and_announce(env):
    """The browser's state is told apart (on, ask, blocked, insecure address, unsupported), permission
    is asked only from a click, and each new ask, problem or task ready for review notifies once,
    the first one after a quiet page load too, also from a hidden tab, and stays until closed."""
    import shutil
    import subprocess
    web = RUNTIME / "ttp" / "web"
    js, html = (web / "app.js").read_text(), (web / "index.html").read_text()
    for el in ("notifycard", "notifystate", "notifyask", "notifytest", "notifyresult", "slackline", "notify"):
        assert f'id="{el}"' in html, el
    # A permission request no click started is ignored by browsers: only the buttons' handlers ask.
    assert js.count("requestPermission") == 1 and js.count("allowNotify") == 3
    assert "$(\"#notifyask\").onclick = allowNotify" in js and "return allowNotify()" in js
    # A hidden tab keeps looking by elapsed time (30 s), and looks at once when shown.
    assert "Date.now() - lastLook >= 30000" in js and "ticks" not in js
    assert 'addEventListener("visibilitychange"' in js
    node = shutil.which("node")
    if not node:
        return
    block = js[js.index("// Browser notifications while this page"):js.index('document.addEventListener("visibilitychange"')]
    stub = """
const els = {}; const $ = (s) => els[s] || (els[s] = { hidden: false, html: "", onclick: null, scrollIntoView() {} });
const text = (el, s) => { el.html = s; }, put = text, codes = (s) => s, at = (t) => String(t), api = async () => ({});
const store = {}; const sessionStorage = { getItem: (k) => k in store ? store[k] : null, setItem: (k, v) => { store[k] = String(v); } };
const shown = [], sticky = []; class Notification { constructor(t, o) { shown.push(t + " | " + o.body); sticky.push(o.requireInteraction); } }
Notification.permission = "granted";
const document = { hidden: true, querySelector: () => ({ click() {} }) };
const window = { isSecureContext: true, Notification, focus() {} };
"""
    run = """
const out = {};
out.states = [notifyState(window), notifyState({ isSecureContext: true, Notification: { permission: "denied" } }),
  notifyState({ isSecureContext: true, Notification: { permission: "default" } }),
  notifyState({ isSecureContext: false, Notification: { permission: "denied" } }), notifyState({ isSecureContext: true })];
const st = (attention, tasks) => ({ project: { name: "demo" }, attention, tasks });
announce(st([], [{ id: 4, status: "running", title: "t4" }]));                        // first look: quiet page
out.first = shown.length;
announce(st([{ id: 10, kind: "alert", text: "disk low" }], [{ id: 4, status: "review", title: "t4" }]));
announce(st([{ id: 10, kind: "alert", text: "disk low" }, { id: 11, kind: "ask", text: "merge?" }], [{ id: 4, status: "review", title: "t4" }]));
out.shown = shown.slice(); out.sticky = sticky.slice(); out.unseen = unseen;
Notification.permission = "denied"; notifyCard(); out.blocked = [els["#notifystate"].html, els["#notify"].hidden, els["#notifyask"].hidden];
Notification.permission = "default"; notifyCard(); out.ask = [els["#notify"].hidden, els["#notifyask"].hidden];
console.log(JSON.stringify(out));
"""
    r = subprocess.run([node, "-e", stub + block + run], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["states"] == ["on", "blocked", "ask", "insecure", "unsupported"]
    assert out["first"] == 0
    assert out["shown"] == ["demo: problem | disk low", "demo: ready for review | #4 t4", "demo: needs you | merge?"]
    assert out["unseen"] == 3
    assert out["sticky"] == [True, True, True]          # each stays until the user closes it
    assert "blocked by this browser" in out["blocked"][0] and "address bar" in out["blocked"][0]
    assert out["blocked"][1:] == [False, True] and out["ask"] == [False, False]


def test_a_desktop_preview_of_a_long_message_says_where_the_full_text_is():
    from ttp import notifier
    assert notifier.preview("short alert") == "short alert"
    long = notifier.preview("word " * 200)
    assert len(long) <= notifier.PREVIEW and long.endswith("(full text in the chat and web)")
    js = (RUNTIME / "ttp" / "web" / "app.js").read_text()
    assert 'preview(body, 240, "full text in the web chat")' in js and ".slice(0, 240)" not in js


def _relay_chat(p, cid="c1", label="relay-a", created_ago=0.0, last_read=0):
    p.db.x("INSERT INTO chats(id,created,label,last_active,last_read) VALUES(?,?,?,?,?)",
           (cid, time.time() - created_ago, label, time.time() - created_ago, last_read))


def _relay_line_clean(line):
    assert "?" not in line and "`" not in line and "ttp listen" not in line, line


def test_an_ask_the_web_apps_visible_tab_showed_reached_the_user(env):
    from ttp.web import health, web_seen
    p = make(env)
    _relay_chat(p)
    problems, ask = _ask(p, "Option A or B for the account?", blocking="access")
    assert problems == []
    assert health(p, p.db, now=ask["ts"] + 3600)["undelivered"]["asks"] == 1
    web_seen(p.db, ask["id"] - 1)
    assert health(p, p.db, now=ask["ts"] + 3600)["undelivered"]["asks"] == 1, "the tab had not shown the ask yet"
    web_seen(p.db, ask["id"] + 10**6)   # never past the newest message
    assert p.db.one("SELECT last_read FROM chats WHERE id='web'")["last_read"] == p.db.one(
        "SELECT MAX(id) m FROM messages")["m"]
    assert health(p, p.db, now=ask["ts"] + 3600)["undelivered"] is None
    web_seen(p.db, 0)
    assert health(p, p.db, now=ask["ts"] + 3600)["undelivered"] is None, "the web cursor went backwards"
    app = (Path(__file__).resolve().parents[1] / "plugins/tt-project/runtime/ttp/web/app.js").read_text()
    assert "/api/state?visible=1&seen=${lastMsg}" in app and "document.hidden ?" in app


def test_the_relay_warning_counts_normal_alerts_and_asks_no_question(env):
    from ttp.cli import status_text
    from ttp.web import health
    p = make(env)
    _relay_chat(p)
    top = p.db.one("SELECT COALESCE(MAX(id),0) m FROM messages")["m"]
    p.db.x("UPDATE chats SET last_read=? WHERE id='c1'", (top,))
    alert = p.db.post("out", "a service restarted twice", kind="alert", severity="normal")
    p.db.post("out", "a status line", kind="alert", severity="low")
    p.db.x("UPDATE messages SET ts=? WHERE id>?", (time.time() - 3600, top))
    u = health(p, p.db)["undelivered"]
    assert (u["asks"], u["alerts"]) == (0, 1), "a normal alert no reader got was not counted, or a low one was"
    assert u["line"].startswith("0 question(s) and 1 alert(s) reached no chat or web view since ")
    assert "; chat relay-a last read " in u["line"] and u["line"].endswith(", no listener running")
    _relay_line_clean(u["line"])
    out = status_text(p)
    (line,) = [ln for ln in out.splitlines() if ln.startswith("chat relay:")]
    _relay_line_clean(line)
    p.db.x("UPDATE chats SET last_read=? WHERE id='c1'", (alert,))
    assert health(p, p.db)["undelivered"] is None


def test_a_chat_with_no_listener_silent_a_day_leaves_the_readers_with_one_status_line(env):
    from ttp import alerts, chatgone
    from ttp.daemon import Daemon
    from ttp.web import health
    p = make(env)
    _relay_chat(p, created_ago=30 * 3600)
    (p.state / "listen-c1.pid").write_text("999999999")   # a listener that is gone
    problems, ask = _ask(p, "Option A or B for the account?", blocking="access")
    assert problems == []
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (time.time() - 25 * 3600, ask["id"]))
    (c,) = chatgone.chats(p, p.db, p.config(), time.time())
    assert c["gone"] and not c["listener"]
    u = health(p, p.db)["undelivered"]
    assert u["asks"] == 1 and "chat relay-a last read" in u["line"] and "no listener running" in u["line"]
    d = Daemon(p.base)
    for _ in range(3):
        d.check_chats()
    (item,) = p.db.q("SELECT * FROM messages WHERE ref='chat-silent:c1'")
    assert item["severity"] == "low" and item["kind"] == "alert" and item["chat"] is None
    assert item["text"].startswith("chat relay-a has not read since ") and "(message #0)" in item["text"]
    assert "asks and alerts reach the web app and desktop alerts" in item["text"]
    _relay_line_clean(item["text"])
    assert not alerts.sweep(p.db)
    assert [m["state"] for m in alerts.feed(p.db, time.time()) if m["id"] == item["id"]] == ["status"]
    # Its next read clears the line, and the chat counts as a reader again.
    p.db.x("UPDATE chats SET last_read=? WHERE id='c1'", (ask["id"],))
    (ep,) = alerts.sweep(p.db)
    assert ep["key"] == "chat-silent:c1"
    assert [m["state"] for m in alerts.feed(p.db, time.time()) if m["id"] == item["id"]] == ["cleared"]
    assert health(p, p.db)["undelivered"] is None
    d.check_chats()
    assert len(p.db.q("SELECT id FROM messages WHERE ref='chat-silent:c1'")) == 1
    assert not p.db.kv(chatgone.KV)


def test_a_chat_with_a_live_listener_stays_a_reader_however_long_it_is_silent(env):
    from ttp import chatgone
    from ttp.daemon import Daemon
    from ttp.web import health
    p = make(env)
    _relay_chat(p, created_ago=30 * 3600)
    (p.state / "listen-c1.pid").write_text(str(os.getpid()))
    problems, ask = _ask(p, "Option A or B for the account?", blocking="access")
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (time.time() - 25 * 3600, ask["id"]))
    (c,) = chatgone.chats(p, p.db, p.config(), time.time())
    assert c["listener"] and not c["gone"]
    Daemon(p.base).check_chats()
    assert not p.db.q("SELECT id FROM messages WHERE ref='chat-silent:c1'")
    assert health(p, p.db)["undelivered"]["line"].endswith(", listener running")
    p.db.x("UPDATE chats SET last_read=? WHERE id='c1'", (ask["id"],))
    assert health(p, p.db)["undelivered"] is None, "a live chat that read the ask still counts as its reader"



@needs_sockets
def test_only_a_visible_web_poll_with_a_plain_id_moves_the_web_read_cursor(env):
    from ttp import web
    p = make(env)
    port = _start_web(p)
    top = p.db.one("SELECT MAX(id) m FROM messages")["m"]

    def poll(query):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state{query}", headers={"X-TTP-Token": web.token(p)})
        assert urllib.request.urlopen(req, timeout=5).status == 200, query
        row = p.db.one("SELECT last_read FROM chats WHERE id='web'")
        return row and row["last_read"]

    for query in ("", f"?seen={top}", f"?visible=0&seen={top}", "?visible=1&seen=x", "?visible=1&seen=-1",
                  "?visible=1"):
        assert not poll(query), f"{query!r} moved the web cursor"
    assert poll(f"?visible=1&seen={top}") == top


def test_gone_after_zero_keeps_every_chat_a_reader(env):
    from ttp import chatgone
    from ttp.daemon import Daemon
    p = make(env)
    _relay_chat(p, created_ago=30 * 3600)
    problems, ask = _ask(p, "Option A or B for the account?", blocking="access")
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (time.time() - 25 * 3600, ask["id"]))
    assert chatgone.chats(p, p.db, p.config(), time.time())[0]["gone"]
    p.set_config("relay.gone_after_s", 0)
    assert not chatgone.chats(p, p.db, p.config(), time.time())[0]["gone"]
    Daemon(p.base).check_chats()
    assert not p.db.q("SELECT id FROM messages WHERE ref='chat-silent:c1'")


def test_web_app_need_you_pill_counts_only_what_needs_the_user():
    """The header pill matches the 'Needs you now' card: open asks plus blocked tasks that wait on
    the user, plus gated tasks an open ask does not already count. A project-owned blocked task or
    an ask naming its gated task is not counted twice."""
    import shutil, subprocess
    js = (RUNTIME / "ttp" / "web" / "app.js").read_text()
    node = shutil.which("node")
    if not node:
        return
    block = js[js.index("const stuck ="):js.index("function board")]
    run = """
const out = {};
const st = (tasks, attention, gate) => ({ attention, tasks: tasks.map((t) => Object.assign(t, gate ? { gate: gate } : {})) });
const ask = (text, id) => ({ kind: "ask", id, text, ts: 0 });
const blocked = (kind) => ({ id: 1, status: "blocked", wait: { kind, text: "you" } });
// 1 ask + 1 project-owned blocked task (waits on the coordinator, not the user) -> 1
out.one = needsYou(st([blocked("coordinator")], [ask("merge?", 1)]));
// 1 ask + 1 user-wait task -> 2
out.two = needsYou(st([blocked("user")], [ask("approve?", 2)]));
// nothing -> 0 (the pill hides)
out.none = needsYou({ attention: [], tasks: [] });
// a gated task with no open ask naming it, with an attention alert (not an ask): alert + gated task
out.gated = needsYou(st([{ id: 3, status: "queued" }], [{ kind: "alert", id: 5, text: "disk" }], { ask: true }));
// an open ask naming the gated task as #3: the ask counts once, the task is not double-counted
out.dedup = needsYou(st([{ id: 3, status: "queued" }], [ask("approve #3?", 4)], { ask: true }));
console.log(JSON.stringify(out));
"""
    r = subprocess.run([node, "-e", block + run], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    # The alert attention (1) plus the gated task (1): the gated task counts when no ask names it.
    assert out == {"one": 1, "two": 2, "none": 0, "gated": 2, "dedup": 1}
    # The pill uses needsYou; the old count of every blocked task plus attention is gone.
    assert "const needs = needsYou(st)" in js and "filter((t) => t.status === \"blocked\").length" not in js


def test_a_say_without_a_chat_replies_to_one_chat_per_caller_that_counts_as_a_reader(env, monkeypatch, capsys):
    from ttp import cli
    from ttp import coordinator as coord
    from ttp.web import health
    p = make(env)
    monkeypatch.setattr(cli, "here", lambda: None)
    monkeypatch.setenv("TTP_CLIENT_HOST", "relay-host")

    def said(*argv):
        capsys.readouterr()
        cli.main(["say", "demo", *argv])
        return (p.db.one("SELECT id, chat FROM messages WHERE direction='in' ORDER BY id DESC LIMIT 1"),
                capsys.readouterr().out)

    m1, out = said("--", "first")
    m2, _ = said("--context", "relayed", "--", "second")
    chat = m1["chat"]
    assert chat and chat.startswith(cli.SAY_CHAT_PREFIX) and m2["chat"] == chat, "one chat per caller, not per call"
    assert f"ttp listen demo --chat {chat} --once" in out
    row = p.db.one("SELECT label, last_read FROM chats WHERE id=?", (chat,))
    assert row["label"] == "ttp say from relay-host" and row["last_read"] < m1["id"], "the first message's reply is unread"
    assert p.db.one("SELECT COUNT(*) n FROM chats WHERE id LIKE 'say-%'")["n"] == 1
    # Another caller (an explicit --caller, or another project) gets its own chat.
    m3, _ = said("--caller", "project other", "--", "third")
    assert m3["chat"] not in (None, chat)
    monkeypatch.setattr(cli, "here", lambda: type("P", (), {"name": "other"})())
    m4, _ = said("--", "fourth")
    assert m4["chat"] == m3["chat"], "a calling project names its chat"
    # --chat behaves as before: no new chat, the given one, the old confirmation.
    m5, out = said("--chat", "c9", "--", "fifth")
    assert m5["chat"] == "c9" and "ttp listen" not in out and "answers in this chat" in out
    assert p.db.one("SELECT COUNT(*) n FROM chats")["n"] == 2
    # The coordinator's reply to the message goes to that chat (the turn's default chat is the message's).
    monkeypatch.setattr(cli, "here", lambda: None)
    m6, _ = said("--", "sixth")
    assert coord.apply(p, [{"type": "reply", "text": "done: the fix landed"}], default_chat=m6["chat"]) == []
    reply = p.db.one("SELECT id, chat FROM messages WHERE kind='reply' ORDER BY id DESC LIMIT 1")
    assert reply["chat"] == chat
    # Unread for an hour, the reply reached nobody; once the chat reads past it, it did.
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (time.time() - 3600, reply["id"]))
    u = health(p, p.db)["undelivered"]
    assert (u["asks"], u["alerts"]) == (0, 1), u
    p.db.x("UPDATE chats SET last_read=? WHERE id=?", (reply["id"], chat))
    assert health(p, p.db)["undelivered"] is None
    # A reply to an ordinary chat is still not counted. The say chat is reply-only: reading past a
    # broadcast alert is not reading it, so it still reached nobody.
    p.db.post("out", "for c9", chat="c9", kind="reply")
    alert = p.db.post("out", "a service restarted twice", kind="alert", severity="normal")
    p.db.x("UPDATE messages SET ts=? WHERE id>?", (time.time() - 3600, reply["id"]))
    assert health(p, p.db)["undelivered"]["alerts"] == 1
    p.db.x("UPDATE chats SET last_read=? WHERE id=?", (alert, chat))
    assert health(p, p.db)["undelivered"]["alerts"] == 1


def test_a_say_chat_gets_replies_to_its_own_messages_never_the_projects_alerts_or_status(env, monkeypatch, capsys):
    """A one-off `ttp say` (a hand-off, a question, a finding from another project) subscribes its
    caller's chat to the reply, not to the project's alerts: its listen prints the reply and no broadcast,
    it is never the chat the hourly status goes to, and a followed chat still gets every alert."""
    from ttp import cli, hourly
    from ttp import coordinator as coord
    from ttp.db import REPLIES_ONLY
    from ttp.web import health
    p = make(env)
    _relay_chat(p)
    monkeypatch.setattr(cli, "here", lambda: None)
    cli.main(["say", "demo", "--caller", "project other", "--", "a finding for you"])
    chat = p.db.one("SELECT chat FROM messages WHERE direction='in' ORDER BY id DESC LIMIT 1")["chat"]
    assert p.db.one("SELECT min_severity FROM chats WHERE id=?", (chat,))["min_severity"] == REPLIES_ONLY
    alert = p.db.post("out", "a service restarted twice", kind="alert", severity="critical")
    p.db.post("out", "status: 3 tasks running", kind="info", severity="normal")
    p.db.post("out", "should I drop the old branch?", kind="ask", severity="high")
    assert coord.apply(p, [{"type": "reply", "text": "thanks, queued a fix"}], default_chat=chat) == []
    p.db.x("UPDATE messages SET ts=? WHERE id>=?", (time.time() - 3600, alert))
    capsys.readouterr()
    cli.main(["listen", "demo", "--chat", chat, "--once"])
    out = capsys.readouterr().out
    assert "thanks, queued a fix" in out and not any(
        x in out for x in ("restarted twice", "3 tasks running", "old branch")), out
    u = health(p, p.db)["undelivered"]
    assert (u["asks"], u["alerts"]) == (1, 2), ("the say chat read nothing meant for the user", u)
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--all"])
    out = capsys.readouterr().out
    assert "restarted twice" in out and "old branch" in out and "thanks, queued a fix" not in out, out
    assert health(p, p.db)["undelivered"] is None


def test_older_say_chats_become_reply_only_and_connect_follows_or_unfollows_a_chat(env, monkeypatch, capsys):
    """The one-off migration makes every say chat reply-only and leaves chats made by `ttp connect`
    following. `ttp connect --unfollow` stops a chat's alerts and keeps its replies; connecting the
    chat again follows again."""
    from ttp import cli, weblink
    from ttp.db import CHAT_RANK, REPLIES_ONLY, SAY_REPLIES_MIGRATION, chat_floor
    p = make(env)
    monkeypatch.setattr(weblink, "local", lambda p, url: ("web app: checked", 0))
    for cid in ("say-0123abcd", "c1", "c2"):
        _relay_chat(p, cid)
    p.db.x("UPDATE chats SET min_severity='high' WHERE id='c2'")
    p.db.x("DELETE FROM meta WHERE key=?", (SAY_REPLIES_MIGRATION,))
    p.db._migrate()
    floors = {r["id"]: r["min_severity"] for r in p.db.q("SELECT id, min_severity FROM chats")}
    assert floors == {"say-0123abcd": REPLIES_ONLY, "c1": "normal", "c2": "high"}, floors
    assert chat_floor(REPLIES_ONLY, "high") == REPLIES_ONLY and CHAT_RANK[chat_floor("normal", "high")] == 2
    alert = p.db.post("out", "a service restarted twice", kind="alert", severity="critical")
    mine = p.db.post("out", "answer to c1", chat="c1", kind="reply")

    def unread(cid):
        return [m["id"] for m in p.db.unread_for_chat(cid, 0, p.db.one("SELECT min_severity FROM chats WHERE id=?",
                                                                       (cid,))["min_severity"])]
    assert unread("c1") == [alert, mine] and unread("say-0123abcd") == []
    cli.main(["connect", "demo", "--chat", "c1", "--unfollow"])
    assert "unfollowed demo" in capsys.readouterr().out
    assert unread("c1") == [mine], "an unfollowed chat keeps its replies, never the alerts"
    with pytest.raises(SystemExit):
        cli.main(["connect", "demo", "--chat", "nosuch", "--unfollow"])
    assert "no chat nosuch" in capsys.readouterr().err
    cli.main(["connect", "demo", "--chat", "say-0123abcd"])
    assert unread("say-0123abcd") == [alert], "connecting a chat follows the project"
    cli.main(["connect", "demo", "--chat", "c2"])
    assert p.db.one("SELECT min_severity FROM chats WHERE id='c2'")["min_severity"] == "high", "its own floor stays"
    p.db._migrate()
    assert unread("say-0123abcd") == [alert], "the migration runs once: a say chat connected later keeps following"


def test_a_remote_say_sends_the_callers_label_and_drops_it_for_an_older_runtime(env, monkeypatch):
    from ttp import cli
    sent = []

    def fake(entry, argv, capture=False):
        sent.append(list(argv))
        unknown = any(x.startswith("--caller") for x in argv) and len(sent) == 1
        return subprocess.CompletedProcess(argv, 2 if unknown else 0, "", "unrecognized arguments: --caller x"
                                           if unknown else "")
    monkeypatch.setattr(cli, "_ssh", fake)
    monkeypatch.setattr(cli, "flush_outbox", lambda name, entry: None)
    monkeypatch.setattr(cli.outbox, "entries", lambda name: [])
    rc, _ = cli._say_remote("demo", {"host": "far", "dir": "/x"}, "hi", None, caller="project other")
    assert rc == 0 and "--caller" in sent[0] and sent[-1] == ["say", "--client-id=" + sent[-1][1][12:], "demo",
                                                              "--", "hi"]
    sent.clear()
    cli._say_remote("demo", {"host": "far", "dir": "/x"}, "hi", "c1", caller="project other")
    assert "--caller" not in sent[0], "a chat given: no caller label"


def _say_from_relay(p, capsys, *argv):
    """`ttp say demo <argv>`: the newest inbound message, stdout and stderr."""
    from ttp import cli
    capsys.readouterr()
    cli.main(["say", "demo", *argv])
    cap = capsys.readouterr()
    return p.db.one("SELECT id, chat FROM messages WHERE direction='in' ORDER BY id DESC LIMIT 1"), cap.out, cap.err


def test_a_say_shows_the_callers_unread_replies_and_marks_read_only_those_it_showed(env, monkeypatch, capsys):
    from ttp import cli
    from ttp.web import health
    p = make(env)
    monkeypatch.setattr(cli, "here", lambda: None)
    monkeypatch.setenv("TTP_CLIENT_HOST", "relay-host")
    m1, out, _ = _say_from_relay(p, capsys, "--", "first")
    chat = m1["chat"]
    assert "[#" not in out and "the next ttp say shows them" in out, "nothing unread yet"
    reply = p.db.post("out", "done: the fix landed", chat=chat, kind="reply")
    p.db.x("UPDATE messages SET ts=? WHERE id=?", (time.time() - 3600, reply))
    assert health(p, p.db)["undelivered"]["alerts"] == 1
    m2, out, _ = _say_from_relay(p, capsys, "--", "second")
    assert f"[#{reply} coordinator] done: the fix landed" in out
    assert out.index("done: the fix landed") < out.index(f"sent (#{m2['id']})"), "replies first, then the send"
    assert health(p, p.db)["undelivered"] is None, "the reply reached the caller"
    assert p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"] == reply
    m3, out, _ = _say_from_relay(p, capsys, "--", "third")
    assert "fix landed" not in out, "a shown reply is not shown again"
    # More than one say shows: the read position stops at the last one shown; the rest come next time.
    monkeypatch.setattr(cli, "SAY_REPLIES_MAX", 2)
    r = [p.db.post("out", f"reply {i}", chat=chat, kind="reply") for i in range(3)]
    other = p.db.post("out", "for another chat", chat="c9", kind="reply")
    _, out, _ = _say_from_relay(p, capsys, "--", "fourth")
    assert "reply 0" in out and "reply 1" in out and "reply 2" not in out and "1 more unread" in out
    assert p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"] == r[1]
    _, out, _ = _say_from_relay(p, capsys, "--", "fifth")
    assert "reply 2" in out and "reply 1" not in out and "for another chat" not in out
    assert p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"] == r[2] < other
    # A say with --chat leaves the say chat alone.
    p.db.post("out", "later", chat=chat, kind="reply")
    _, out, _ = _say_from_relay(p, capsys, "--chat", "c9", "--", "sixth")
    assert "later" not in out and p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"] == r[2]


def test_a_say_is_sent_when_showing_or_marking_its_replies_fails(env, monkeypatch, capsys):
    import sqlite3
    from ttp import cli
    p = make(env)
    monkeypatch.setattr(cli, "here", lambda: None)
    monkeypatch.setenv("TTP_CLIENT_HOST", "relay-host")
    m1, _, _ = _say_from_relay(p, capsys, "--", "first")
    chat = m1["chat"]
    reply = p.db.post("out", "the answer", chat=chat, kind="reply")
    before = p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"]

    def broken(*a, **k):
        raise sqlite3.DatabaseError("database disk image is malformed")
    unread_for_chat = type(p.db).unread_for_chat
    monkeypatch.setattr(type(p.db), "unread_for_chat", broken)
    m2, out, err = _say_from_relay(p, capsys, "--", "second")
    assert m2["id"] > m1["id"] and f"sent (#{m2['id']})" in out and "not shown" in err and "sending anyway" in err
    assert p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"] == before, "nothing shown, nothing read"
    monkeypatch.setattr(type(p.db), "unread_for_chat", unread_for_chat)
    monkeypatch.setattr(cli, "_listen_write", broken)
    m3, out, err = _say_from_relay(p, capsys, "--", "third")
    assert m3["id"] > m2["id"] and "the answer" in out and "not marked read" in err
    assert p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"] == before


def test_say_wait_shows_the_reply_to_the_message_just_sent_or_gives_up_after_its_time(env, monkeypatch, capsys):
    from ttp import cli
    p = make(env)
    monkeypatch.setattr(cli, "here", lambda: None)
    monkeypatch.setenv("TTP_CLIENT_HOST", "relay-host")
    m1, _, _ = _say_from_relay(p, capsys, "--", "first")
    chat = m1["chat"]
    naps = []

    def nap(s):   # the coordinator answers while the say waits
        naps.append(s)
        if len(naps) == 2:
            p.db.post("out", "answer to second", chat=chat, kind="reply")
    monkeypatch.setattr(cli.time, "sleep", nap)
    m2, out, _ = _say_from_relay(p, capsys, "--wait", "30", "--", "second")
    assert "answer to second" in out and out.index(f"sent (#{m2['id']})") < out.index("answer to second")
    assert len(naps) == 2 and "no reply within" not in out
    reply = p.db.one("SELECT MAX(id) n FROM messages WHERE direction='out'")["n"]
    assert p.db.one("SELECT last_read FROM chats WHERE id=?", (chat,))["last_read"] == reply
    # No reply in time: it says so, and the next say shows the reply.
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    _, out, _ = _say_from_relay(p, capsys, "--wait", "0.01", "--", "third")
    assert "no reply within 0.01 s" in out
    for bad in ("nan", "-5"):   # never an endless or negative wait
        _, out, _ = _say_from_relay(p, capsys, "--wait", bad, "--", "fourth")
        assert "no reply within" not in out and "sent (#" in out
    monkeypatch.setattr(cli, "SAY_WAIT_MAX", 0.02)
    _, out, _ = _say_from_relay(p, capsys, "--wait", "inf", "--", "fifth")
    assert "no reply within 0.02 s" in out, "capped at SAY_WAIT_MAX"
    with pytest.raises(SystemExit):
        cli.main(["say", "demo", "--chat", "c9", "--wait", "5", "--", "x"])
    assert "--wait reads the caller's reply chat" in capsys.readouterr().err


def test_a_remote_say_forwards_wait_and_drops_it_for_an_older_runtime_or_a_queued_message(env, monkeypatch):
    from ttp import cli
    sent = []

    def fake(entry, argv, capture=False):
        sent.append(list(argv))
        unknown = "--wait" in argv[:argv.index("--")] and len(sent) == 1
        return subprocess.CompletedProcess(argv, 2 if unknown else 0, "", "unrecognized arguments: --wait 5"
                                           if unknown else "")
    monkeypatch.setattr(cli, "_ssh", fake)
    monkeypatch.setattr(cli, "flush_outbox", lambda name, entry: None)
    monkeypatch.setattr(cli.outbox, "entries", lambda name: [])
    rc, _ = cli._say_remote("demo", {"host": "far", "dir": "/x"}, "--wait", None, caller="relay", wait=5)
    assert rc == 0 and sent[0][sent[0].index("--wait") + 1] == "5"
    assert sent[-1][-2:] == ["--", "--wait"] and "--wait" not in sent[-1][:-1], "the message text is kept"
    assert cli._drop_wait(["say", "demo", "--", "--wait", "3"]) == ["say", "demo", "--", "--wait", "3"]
    queued = []
    monkeypatch.setattr(cli, "flush_outbox", lambda name, entry: 1)
    monkeypatch.setattr(cli.outbox, "add", lambda name, argv, cid, chat: queued.append(argv))
    cli._say_remote("demo", {"host": "far", "dir": "/x"}, "hi", None, caller="relay", wait=5)
    assert queued and "--wait" not in queued[0], "nobody waits on a message sent later"


def test_status_puts_holds_then_the_relay_backlog_above_waiting_and_a_cut_hold_line_keeps_how_to_lift(env):
    """`ttp status`: what stops work (a machine-wide hold) comes right after the needs-you lines, then
    alerts no chat read, and only then the waiting list; a hold line cut short loses its reason, not
    the action."""
    from ttp import fleethold
    from ttp import machines as mm
    from ttp.cli import clip, status_text
    p = make(env)
    _relay_chat(p)
    top = p.db.one("SELECT COALESCE(MAX(id),0) m FROM messages")["m"]
    p.db.x("UPDATE chats SET last_read=? WHERE id='c1'", (top,))
    p.db.post("out", "a service restarted twice", kind="alert", severity="normal")
    p.db.x("UPDATE messages SET ts=? WHERE id>?", (time.time() - 3600, top))
    mm.add("box-a", tags="device")
    reason = "rack move and cabling check " * 12
    fleethold.set_hold("box-a", reason.strip(), "user", p.name, {"until": time.time() + 7200})
    t = p.db.add_task("waits", "s", kind="work", tier="light", origin="user")
    p.db.update_task(t, status="queued", not_before=time.time() + 7200, blocked_reason="waiting for a build")
    out = status_text(p).splitlines()
    hold = next(i for i, ln in enumerate(out) if "box-a held machine-wide" in ln)
    relay = next(i for i, ln in enumerate(out) if ln.startswith("chat relay:"))
    waiting = out.index("waiting:")
    budget = next(i for i, ln in enumerate(out) if ln.startswith("budget:"))
    assert hold < relay < budget < waiting, out
    assert all(ln.startswith("  needs you") for ln in out[1:hold]), out[:hold]
    assert "to lift" in out[hold] and "why: rack move" in out[hold], out[hold]
    line = fleethold.line(fleethold.active()["box-a"], p)
    assert line.index("to lift") < line.index("why:"), line
    assert "to lift it, say so in chat" in clip(line, 160), clip(line, 160)


def test_a_long_once_listen_blocks_in_one_call_and_returns_at_the_first_reply_or_empty_at_its_timeout(
        env, monkeypatch, capsys):
    """A host with no background wake-up waits with one `ttp listen --once --timeout 600`: it returns
    as soon as a reply arrives, long before the timeout, and with no output once the timeout runs out."""
    from ttp import cli
    p = make(env)
    _relay_chat(p)
    monkeypatch.setattr(cli, "here", lambda: None)
    post = [True]

    def answer(n):
        if post[0] and n == 3:
            p.db.post("out", "the answer", chat="c1")
    # A frozen clock moved only by this test's own naps: the heartbeat thread of a parallel checks run
    # sleeps for real (its sleeps are not naps), and no wall time of a loaded host shortens the timeout.
    clock, naps = _fake_clock(cli, monkeypatch, on_nap=answer, frozen=True)
    capsys.readouterr()
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "600", "--ack", "0"])
    out = capsys.readouterr().out
    assert "the answer" in out and len(naps) == 3 and clock[0] < 600, (out, naps)
    # Nothing arrives: one call, empty output, back at the timeout.
    naps.clear()
    post[0] = False
    last = p.db.one("SELECT MAX(id) m FROM messages")["m"]
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "10", "--ack", str(last)])
    assert capsys.readouterr().out == "" and 4 <= len(naps) <= 7, naps


def _fake_clock(cli, monkeypatch, step=2.0, on_nap=None, frozen=False):
    # time.sleep is patched process-wide: only this test's own thread moves the clock, so a sleep in any
    # other thread (a pytest plugin, a leftover helper) neither skips the test's waits nor counts as a nap.
    # `frozen`: the clock starts at the real time and moves only by the naps, never by the host's wall time.
    real_time, real_sleep, clock, naps = time.time, time.sleep, [0.0], []
    if frozen:
        base = real_time()
        real_time = lambda: base
    owner = threading.get_ident()

    def nap(s):
        if threading.get_ident() != owner:
            return real_sleep(s)
        naps.append(s)
        clock[0] += step
        if on_nap:
            on_nap(len(naps))
    monkeypatch.setattr(cli.time, "time", lambda: real_time() + clock[0])
    monkeypatch.setattr(cli.time, "sleep", nap)
    return clock, naps


def test_listen_wakes_a_relayer_only_for_user_facing_messages_and_batches_broadcast_alerts(env, monkeypatch, capsys):
    """Each printed line wakes a relayer chat: routine updates are not printed, a broadcast alert waits
    up to --batch for company, and this chat's own reply prints at once with what was waiting."""
    from ttp import cli
    p = make(env)
    _relay_chat(p)
    monkeypatch.setattr(cli, "here", lambda: None)
    p.db.post("out", "task 4 done", kind="info")
    p.db.post("out", "ask 2 resolved", kind="resolved")
    alert = p.db.post("out", "disk nearly full", kind="alert")
    clock, naps = _fake_clock(cli, monkeypatch)
    capsys.readouterr()
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--batch", "60", "--holder", "h/a"])
    out = capsys.readouterr().out
    assert "disk nearly full" in out and "task 4 done" not in out and "resolved" not in out, out
    assert 29 <= len(naps) <= 31, len(naps)      # held for the 60 s window, not printed at once
    # A reply to this chat prints at once and brings the alert waiting for its window along.
    alert2 = p.db.post("out", "box rebooted", kind="alert")
    p.db.post("out", "here is the answer", kind="reply", chat="c1")
    naps.clear()
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--batch", "600", "--holder", "h/a"])
    out = capsys.readouterr().out
    assert out.index("box rebooted") < out.index("here is the answer") and not naps, (out, naps)
    # An ask and a high alert never wait; --all prints routine updates too.
    p.db.post("out", "Which board?", kind="ask")
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--batch", "600", "--holder", "h/a"])
    assert "Which board?" in capsys.readouterr().out and not naps
    p.db.post("out", "task 5 done", kind="info")
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--all", "--holder", "h/a"])
    assert "task 5 done" in capsys.readouterr().out
    assert alert < alert2


def test_a_listener_picks_up_a_link_base_that_answers_after_it_started(env, monkeypatch, capsys):
    """A web app or kept tunnel still coming up when the listener starts: the first message goes
    out with no URL (its base never checked), and the base is decided again about once a minute,
    so messages from later batches carry the checked link without the listener restarting."""
    from ttp import cli, weblink
    p = make(env)
    _relay_chat(p)
    weblink._ANSWERED.clear()
    task = p.db.x("INSERT INTO tasks(created,title,spec) VALUES(?,?,?)", (0, "t", ""))
    srv = _web_app(p)                     # this project's web app, still coming up
    p.db.set_kv("web", {"port": srv.server_address[1]})
    p.db.post("out", f"first, about #{task}", chat="c1", kind="reply", severity="normal")
    checks, real = [0], weblink.page_answers

    def first_fails(*a):
        checks[0] += 1
        return real(*a) if checks[0] > 1 else False   # its first check fails, later ones answer
    monkeypatch.setattr(weblink, "page_answers", first_fails)
    monkeypatch.setattr(cli, "here", lambda: None)

    def second(n):   # past the once-a-minute recheck bound: a message that should get the link
        if n == int(cli.LINK_BASE_RECHECK_S / 2) + 1:   # the clock step is 2 s a nap
            p.db.post("out", f"second, about task #{task}", chat="c1", kind="reply", severity="normal")
    _fake_clock(cli, monkeypatch, on_nap=second)
    try:
        cli.main(["listen", "demo", "--chat", "c1", "--timeout", "70"])
    finally:
        _stop_web_apps(srv)
    first_line, second_line = capsys.readouterr().out.strip().splitlines()
    assert "first" in first_line and "http" not in first_line, first_line
    assert "second" in second_line, second_line
    assert f"(http://127.0.0.1:{srv.server_address[1]}/#task={task})" in second_line, second_line


def test_listen_never_marks_an_alert_still_waiting_for_its_batch_read(env, monkeypatch, capsys):
    """A listener that ends before its batch window leaves the waiting alert for the next one."""
    from ttp import cli
    p = make(env)
    _relay_chat(p)
    monkeypatch.setattr(cli, "here", lambda: None)
    info = p.db.post("out", "task 4 done", kind="info")
    alert = p.db.post("out", "disk nearly full", kind="alert")
    ppid = [os.getppid()]
    monkeypatch.setattr(cli.os, "getppid", lambda: ppid[0])

    def parent_gone(n):
        # time.sleep is patched process-wide: a nap of another thread (a leaked probe starter) or of a busy-db
        # retry before the loop's first pass must not end the listener before it marks anything read.
        if sys._getframe(2).f_code.co_name == "_listen_loop":   # on_nap <- nap <- the caller of time.sleep
            ppid[0] = -1
    _fake_clock(cli, monkeypatch, on_nap=parent_gone)
    cli.main(["listen", "demo", "--chat", "c1", "--batch", "600", "--holder", "h/a"])
    assert "disk nearly full" not in capsys.readouterr().out
    assert p.db.one("SELECT last_read FROM chats WHERE id='c1'")["last_read"] == info < alert


def test_one_relayer_per_chat_id_refuses_another_and_redelivers_what_a_takeover_took(env, monkeypatch, capsys):
    """A relayer listening on another chat's id would take that chat's replies: it is refused while the
    chat's relayer listens, status names it, and what it took after a lapsed lease goes to the owner again."""
    from ttp import cli, relayers
    from ttp.cli import status_text
    p = make(env)
    _relay_chat(p)
    _relay_chat(p, "c2", label="relay-b")
    monkeypatch.setattr(cli, "here", lambda: None)
    clock, _ = _fake_clock(cli, monkeypatch)
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "1", "--holder", "mac/a"])
    capsys.readouterr()
    with pytest.raises(SystemExit) as ex:
        cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "1", "--holder", "mac/b"])
    err = capsys.readouterr().err
    assert ex.value.code == 2 and "mac/a" in err and "own chat id" in err, err
    with pytest.raises(SystemExit):     # nor by reusing the id at connect
        cli.main(["connect", "demo", "--chat", "c1", "--holder", "mac/b"])
    assert any("mac/b" in ln and "chat c1" in ln and "close that relayer chat" in ln
               for ln in status_text(p).splitlines()), status_text(p)
    from ttp import coordinator as coord
    assert "- relay: a second relayer (mac/b) listened on chat c1" in coord.digest(p, {}, [], [])
    # A listener gets only its own chat's replies (and broadcasts).
    p.db.post("out", "for the other chat", kind="reply", chat="c2")
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "1", "--holder", "mac/a"])
    assert "for the other chat" not in capsys.readouterr().out
    # The lease lapses; another relayer takes the chat and a reply; the owner gets it again.
    clock[0] += relayers.LEASE_S + 60
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "1", "--holder", "mac/b"])
    p.db.post("out", "the answer", kind="reply", chat="c1")
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "1", "--holder", "mac/b"])
    assert "the answer" in capsys.readouterr().out
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "1", "--holder", "mac/a"])
    assert "the answer" in capsys.readouterr().out
    with pytest.raises(SystemExit):     # and the chat is the owner's again
        cli.main(["listen", "demo", "--chat", "c1", "--once", "--timeout", "1", "--holder", "mac/b"])


def test_listen_prints_a_reply_posted_to_every_chat_and_never_reads_past_it_unprinted(env, monkeypatch, capsys):
    """A reply to all chats (chat NULL: a coordinator reply to 'all', a hand-off with reply_chat 'all')
    is for the user: every relayer prints it at once, never skips it as routine and marks it read."""
    from ttp import cli, relayers
    p = make(env)
    _relay_chat(p)
    monkeypatch.setattr(cli, "here", lambda: None)
    p.db.post("out", "task 4 done", kind="info")
    reply = p.db.post("out", "the release is out", kind="reply")
    assert p.db.one("SELECT chat FROM messages WHERE id=?", (reply,))["chat"] is None
    _, naps = _fake_clock(cli, monkeypatch)
    capsys.readouterr()
    cli.main(["listen", "demo", "--chat", "c1", "--once", "--batch", "600", "--holder", "h/a"])
    out = capsys.readouterr().out
    assert "the release is out" in out and "task 4 done" not in out and not naps, (out, naps)
    assert p.db.one("SELECT last_read FROM chats WHERE id='c1'")["last_read"] >= reply
    # Each user-facing kind wakes a relayer on any chat; routine kinds on another chat do not.
    for kind, want in (("reply", "now"), ("ask", "now"), ("alert", "batch"), ("info", ""), ("resolved", "")):
        assert relayers.wakes({"chat": None, "kind": kind, "severity": "normal"}, "c1") == want, kind
    assert relayers.wakes({"chat": None, "kind": "info", "severity": "high"}, "c1") == "now"


def test_listen_on_a_half_updated_runtime_prints_the_reply_once_plain_and_re_executes_going_on_after_it(
        env, monkeypatch, capsys):
    """Code loaded before an upgrade imports a module the package on disk lacks (a lazy import of the
    linkifier): the waiting reply goes out once, as plain text, and once the files settled the listener runs
    its launcher again with the same arguments, starting after what it printed, so the reply never repeats, and
    ending when its --timeout would have."""
    import ttp
    from ttp import checkcap, cli
    p = make(env)
    _relay_chat(p)
    monkeypatch.setattr(cli, "here", lambda: None)
    monkeypatch.setattr(checkcap, "upgraded", lambda: "")   # no version or tree change: only the import fails
    reply = p.db.post("out", "see https://example.com/x", kind="reply", chat="c1")
    monkeypatch.delattr(ttp, "links", raising=False)
    monkeypatch.setitem(sys.modules, "ttp.links", None)      # `from . import links` raises ImportError
    for k in (cli.LISTEN_FROM_ENV, cli.LISTEN_REEXEC_ENV, cli.LISTEN_DEADLINE_ENV):
        monkeypatch.setenv(k, "")
    argv = ["/x/bin/ttp", "listen", "demo", "--chat", "c1", "--ack", "0", "--timeout", "600", "--holder", "h/a"]
    monkeypatch.setattr(sys, "argv", argv)
    execs = []

    class Exec(Exception):
        pass

    def execv(exe, args):
        execs.append(args)
        raise Exec
    monkeypatch.setattr(cli.os, "execv", execv)
    monkeypatch.setattr(cli.os.path, "isfile", lambda path: path == argv[0])
    _, naps = _fake_clock(cli, monkeypatch)
    capsys.readouterr()
    start = time.time()
    with pytest.raises(Exec):
        cli.main(argv[1:])
    out = capsys.readouterr().out
    assert out.count(f"[#{reply} ") == 1 and "see https://example.com/x" in out and "](" not in out, out
    assert execs == [[sys.executable] + argv] and 4 <= len(naps) <= 6, (execs, naps)
    assert os.environ[cli.LISTEN_FROM_ENV] == str(reply)
    assert abs(float(os.environ[cli.LISTEN_DEADLINE_ENV]) - (start + 600)) < 1   # --timeout counts from the first
    # The re-executed listener (the linkifier loads again) starts after the reply it printed, despite --ack 0,
    # and ends when the one before it would have, not a whole --timeout later.
    monkeypatch.delitem(sys.modules, "ttp.links")
    monkeypatch.setenv(cli.LISTEN_DEADLINE_ENV, repr(time.time() + 4))
    naps.clear()
    cli.main(argv[1:])
    assert capsys.readouterr().out == "" and len(naps) <= 3, naps
    assert cli.LISTEN_FROM_ENV not in os.environ and cli.LISTEN_DEADLINE_ENV not in os.environ


@pytest.mark.parametrize("ack", [True, False])
@pytest.mark.parametrize("lead", ["reply", "alert"])
def test_listen_re_exec_keeps_every_message_posted_before_during_and_after_it_exactly_once(
        env, monkeypatch, capsys, ack, lead):
    """A listener that re-executes on a runtime update goes on after what it read: messages posted before
    the exec (a printed reply, or an alert still waiting for its batch), in the window between its last
    read and the exec, after the exec and while the resumed listener runs are each printed exactly once,
    with and without --ack."""
    from ttp import checkcap, cli
    p = make(env)
    _relay_chat(p)
    monkeypatch.setattr(cli, "here", lambda: None)
    for k in (cli.LISTEN_FROM_ENV, cli.LISTEN_REEXEC_ENV, cli.LISTEN_DEADLINE_ENV, checkcap.REEXEC_ENV):
        monkeypatch.setenv(k, "")
    argv = ["/x/bin/ttp", "listen", "demo", "--chat", "c1", "--timeout", "600", "--batch", "600",
            "--holder", "h/a"] + (["--ack", "0"] if ack else [])
    monkeypatch.setattr(sys, "argv", argv)
    posted = {}

    def post(name, kind):
        posted[name] = p.db.post("out", f"msg {name}", kind=kind, chat="c1" if kind == "reply" else None)

    post("before", lead)
    execs = []

    class Exec(Exception):
        pass

    def upgraded():   # runs after the pass read up to the newest message: what is posted now is the exec window
        if execs or "during" in posted:
            return ""
        post("during", "reply")
        post("during-alert", "alert")
        return "9.9.9"

    def execv(exe, args):
        execs.append(args)
        raise Exec
    monkeypatch.setattr(checkcap, "upgraded", upgraded)
    monkeypatch.setattr(cli.os, "execv", execv)
    monkeypatch.setattr(cli.os.path, "isfile", lambda path: path == argv[0])
    _fake_clock(cli, monkeypatch)
    capsys.readouterr()
    with pytest.raises(Exec):
        cli.main(argv[1:])
    first = capsys.readouterr().out
    assert len(execs) == 1
    post("after", "reply")   # posted while the new process image starts
    _, naps = _fake_clock(cli, monkeypatch, on_nap=lambda n: post("resumed", "reply") if n == 1 else None)
    monkeypatch.setenv(cli.LISTEN_DEADLINE_ENV, repr(time.time() + 10))
    cli.main(argv[1:])
    out = first + capsys.readouterr().out
    for name, mid in posted.items():
        assert out.count(f"[#{mid} ") == 1, (name, mid, out)


def test_remote_listen_and_connect_retry_without_holder_on_an_older_runtime_but_stop_on_a_lease_refusal(
        env, monkeypatch, capsys):
    """An older runtime there rejects --holder (exit 2, 'unrecognized arguments'): listen and connect
    go on without it. A real lease refusal also exits 2 and is not retried."""
    from ttp import cli
    sent = []
    old = "ttp: error: unrecognized arguments: --holder mac/a"

    def ssh(entry, argv, capture=False, shown=None):
        sent.append(list(argv))
        if "--holder" in argv:
            return subprocess.CompletedProcess(argv, 2, "", old)
        return subprocess.CompletedProcess(argv, 0, "chat: c1\n", "")
    monkeypatch.setattr(cli, "_ssh", ssh)
    monkeypatch.setattr(cli, "_ssh_relay", lambda entry, argv, shown: ssh(entry, argv))
    entry = {"host": "far", "dir": "/x"}
    assert cli.forward(entry, ["listen", "demo", "--chat", "c1", "--holder", "mac/a"], shown=set()) == 0
    assert "--holder" in sent[0] and "--holder" not in sent[-1] and len(sent) == 2
    # connect: an older runtime lacking both --home-tz and --holder names both in one parse error.
    sent.clear()
    both = "ttp: error: unrecognized arguments: --holder mac/a --home-tz UTC --home-from far"

    def ssh2(entry, argv, capture=False):
        sent.append(list(argv))
        if "--holder" in argv or "--home-tz" in argv:
            return subprocess.CompletedProcess(argv, 2, "", both)
        return subprocess.CompletedProcess(argv, 0, "chat: c1\n", "")
    monkeypatch.setattr(cli, "_ssh", ssh2)
    monkeypatch.setattr(cli, "flush_outbox", lambda name, entry: None)
    monkeypatch.setattr(cli.timefmt, "in_ssh_login", lambda: False)
    monkeypatch.setattr(cli, "remote_web", lambda name, entry, out: ("web app: ok", 0))
    assert cli.connect_remote("demo", entry, ["connect", "demo", "--chat", "c1", "--holder", "mac/a"]) == 0
    assert len(sent) == 2 and "--holder" not in sent[-1] and "--home-tz" not in sent[-1], sent
    # A lease refusal (exit 2, no unknown option) is shown and not retried.
    sent.clear()
    refusal = "ttp: chat c1 is another relayer's (mac/b, last listening 1 min ago)."
    monkeypatch.setattr(cli, "_ssh", lambda entry, argv, capture=False: sent.append(argv) or
                        subprocess.CompletedProcess(argv, 2, "", refusal))
    monkeypatch.setattr(cli, "_ssh_relay", lambda entry, argv, shown: sent.append(argv) or
                        subprocess.CompletedProcess(argv, 2, "", refusal))
    assert cli.connect_remote("demo", entry, ["connect", "demo", "--chat", "c1", "--holder", "mac/a"]) == 2
    assert cli.forward(entry, ["listen", "demo", "--chat", "c1", "--holder", "mac/a"], shown=set()) == 2
    assert len(sent) == 2 and "another relayer" in capsys.readouterr().err
