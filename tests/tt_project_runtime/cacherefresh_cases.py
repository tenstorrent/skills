# Cache-refresh tests of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file.


def _recorded_wake(p, argv, cwd, blocks=None):
    """A recorded ok coordinator wake: run.json with `argv` and `cwd`, input.jsonl when `blocks`."""
    run = p.state / "runs" / "970"
    run.mkdir(parents=True, exist_ok=True)
    (run / "run.json").write_text(json.dumps({"argv": argv, "cwd": cwd}))
    if blocks is not None:
        msg = {"type": "user", "message": {"role": "user", "content": blocks}}
        (run / "input.jsonl").write_text(json.dumps(msg) + "\n")
    p.db.x("INSERT INTO runs(role, status, dir) VALUES('coordinator', 'ok', ?)", (str(run),))
    return run


def test_the_refresh_replays_the_last_wakes_request_at_the_read_price(env, monkeypatch):
    """The refresh replays the recorded argv (its --resume id replaced by the session the kv
    knows) with the wake's cached blocks and a one-line answer prompt, and books its spend."""
    from ttp import cacherefresh, coordsession
    p = make(env)
    blocks = [{"type": "text", "text": "cached context", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
              {"type": "text", "text": "the wake's own message"}]
    _recorded_wake(p, ["agent", "--resume", "sid-old", "--flag"], str(p.base), blocks)
    p.db.set_kv(coordsession.KEY, {"id": "sid-now"})
    ran = {}

    def fake_run(argv, input, timeout, capture_output, cwd, env):
        ran["argv"], ran["input"], ran["env"], ran["cwd"] = argv, input, env, cwd
        line = json.dumps({"type": "assistant", "message": {"model": "opus-x", "usage": {
            "input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 500}}})
        return subprocess.CompletedProcess(argv, 0, stdout=(line + "\n").encode(), stderr=b"")

    monkeypatch.setattr(cacherefresh.subprocess, "run", fake_run)
    logs = []
    assert cacherefresh.fire(p, p.config(), logs.append, background=False) is True
    assert ran["argv"] == ["agent", "--resume", "sid-now", "--flag"], ran["argv"]
    assert ran["cwd"] == str(p.base)
    assert cacherefresh.ttl_env({"core_provider": "claude"})["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "1h"
    blocks = json.loads(ran["input"])["message"]["content"]
    assert [b["text"] for b in blocks] == ["cached context", cacherefresh.PROMPT], "the wake message is dropped, the cached block stays"
    row = p.db.one("SELECT * FROM ledger WHERE source=?", (cacherefresh.SOURCE,))
    assert row and row["usd"] > 0 and row["tokens_in"] == 3, dict(row)
    kv = p.db.kv(cacherefresh.KEY)
    assert kv["n"] == 1 and kv["at"] > 0
    assert any("kept the session's prompt cache warm" in m for m in logs), logs


def test_a_failed_refresh_books_nothing_and_keeps_the_record(env, monkeypatch):
    """A CLI error or an empty usage books no spend and does not advance the refresh record."""
    from ttp import cacherefresh
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base))
    p.db.set_kv(cacherefresh.KEY, {"at": 123.0, "n": 1})
    for rc, out in ((1, b""), (0, b'{"type": "result"}\n')):
        done = {}

        def fake_run(argv, input, timeout, capture_output, cwd, env):
            done["proc"] = subprocess.CompletedProcess(argv, rc, stdout=out, stderr=b"boom")
            return done["proc"]

        monkeypatch.setattr(cacherefresh.subprocess, "run", fake_run)
        logs = []
        cacherefresh.fire(p, p.config(), logs.append, background=False)
        assert p.db.kv(cacherefresh.KEY) == {"at": 123.0, "n": 1}, "the record moved on a failure"
        assert logs and "cache refresh failed" in logs[0], logs
        assert not p.db.one("SELECT * FROM ledger WHERE source=?", (cacherefresh.SOURCE,))


def test_fire_skips_when_nothing_can_be_replayed(env):
    from ttp import cacherefresh
    p = make(env)
    assert cacherefresh.fire(p, p.config(), lambda m: None, background=False) is False
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base))
    assert cacherefresh.fire(p, p.config(), lambda m: None, background=False) is True


def test_fire_skips_a_recorded_wake_with_no_session_to_refresh(env, monkeypatch):
    """A one-shot recording (no --resume) refreshes a prefix no wake reads, so it never fires."""
    from ttp import cacherefresh
    p = make(env)
    _recorded_wake(p, ["agent", "--flag"], str(p.base))
    assert cacherefresh.fire(p, p.config(), lambda m: None, background=False) is False


def test_stdin_bytes_keeps_cached_blocks_and_drops_the_wake_message(env, tmp_path):
    from ttp import cacherefresh
    blocks = [{"type": "text", "text": "cached", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
              {"type": "text", "text": "wake message"}]
    (tmp_path / "input.jsonl").write_text(json.dumps({"message": {"content": blocks}}) + "\n")
    out = json.loads(cacherefresh.stdin_bytes(tmp_path).decode())
    assert [b["text"] for b in out["message"]["content"]] == ["cached", cacherefresh.PROMPT]
    (tmp_path / "input.jsonl").unlink()
    assert cacherefresh.stdin_bytes(tmp_path) == cacherefresh.PROMPT.encode()
