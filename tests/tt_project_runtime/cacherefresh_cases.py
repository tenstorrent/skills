# Cache-refresh tests of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file.


def _recorded_wake(p, argv, cwd, **spec):
    """A recorded ok coordinator wake: run.json with `argv`, `cwd` and any extra `spec` keys."""
    run = p.state / "runs" / "970"
    run.mkdir(parents=True, exist_ok=True)
    (run / "run.json").write_text(json.dumps({"argv": argv, "cwd": cwd, **spec}))
    p.db.x("INSERT INTO runs(role, status, dir) VALUES('coordinator', 'ok', ?)", (str(run),))
    return run


def test_the_refresh_replays_the_last_wakes_request_at_the_read_price(env, monkeypatch):
    """The refresh replays the recorded argv (its --resume id replaced by the session the kv
    knows) with a one-line answer prompt on stdin, and books its spend."""
    from ttp import cacherefresh, coordsession
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid-old", "--flag"], str(p.base))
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
    assert ran["input"] == cacherefresh.PROMPT.encode()
    row = p.db.one("SELECT * FROM ledger WHERE source=?", (cacherefresh.SOURCE,))
    assert row and row["usd"] > 0 and row["tokens_in"] == 3, dict(row)
    kv = p.db.kv(cacherefresh.KEY)
    assert kv["n"] == 1 and kv["at"] > 0
    assert any("kept the session's prompt cache warm" in m for m in logs), logs


def test_a_failed_refresh_books_nothing_and_counts_toward_the_limit(env, monkeypatch):
    """A CLI error or an empty usage books no spend; the attempt still counts, so failures stop at the limit."""
    from ttp import cacherefresh
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base))
    for n, (rc, out) in enumerate(((1, b""), (0, b'{"type": "result"}\n')), start=1):
        done = {}

        def fake_run(argv, input, timeout, capture_output, cwd, env):
            done["proc"] = subprocess.CompletedProcess(argv, rc, stdout=out, stderr=b"boom")
            return done["proc"]

        monkeypatch.setattr(cacherefresh.subprocess, "run", fake_run)
        logs = []
        cacherefresh.fire(p, p.config(), logs.append, background=False)
        kv = p.db.kv(cacherefresh.KEY)
        assert kv["n"] == n and kv["at"] > 0, "a failed attempt is not recorded: the next tick would fire again"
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


def test_fire_skips_a_wake_whose_argv_names_deleted_private_files(env):
    """An MCP config a finished run deleted cannot be replayed."""
    from ttp import cacherefresh
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base), private_files=["/tmp/gone.json"])
    assert cacherefresh.fire(p, p.config(), lambda m: None, background=False) is False


def test_a_lane_turn_recorded_after_the_session_wake_does_not_hide_it(env):
    """A routine-lane or shadow turn resumes no session: the refresh replays the wake before it."""
    from ttp import cacherefresh, coordroute
    p = make(env)
    run = _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base))
    lane = p.state / "runs" / "971"
    lane.mkdir(parents=True)
    (lane / "run.json").write_text(json.dumps({"argv": ["agent", "--model", "cheap"], "cwd": str(p.base)}))
    p.db.x("INSERT INTO runs(role, status, dir, note) VALUES('coordinator', 'ok', ?, ?)",
           (str(lane), json.dumps({coordroute.LANE: "routine"})))
    assert cacherefresh.last_run(p.db)[2] == run
    assert cacherefresh.fire(p, p.config(), lambda m: None, background=False) is True
