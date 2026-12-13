# Cache-refresh tests of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file.


def _recorded_wake(p, argv, cwd, ttl="1h", **spec):
    """A recorded ok coordinator wake that went at cache lifetime `ttl`: run.json with `argv`, `cwd`
    and any extra `spec` keys, and the session's cache record."""
    from ttp import cachettl, coordsession
    p.db.set_kv(coordsession.KEY, cachettl.session_record(p.db.kv(coordsession.KEY), "new", ttl, 1.0))
    run = p.state / "runs" / "970"
    run.mkdir(parents=True, exist_ok=True)
    (run / "run.json").write_text(json.dumps({"argv": argv, "cwd": cwd, **spec}))
    p.db.x("INSERT INTO runs(role, status, dir) VALUES('coordinator', 'ok', ?)", (str(run),))
    return run


def test_the_refresh_replays_the_last_wakes_request_at_the_read_price(env, monkeypatch):
    """The refresh replays the recorded argv (its --resume id replaced by the session the kv
    knows) with a one-line answer prompt on stdin, and books its spend."""
    from ttp import cacherefresh, cachettl, coordsession
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid-old", "--flag"], str(p.base))
    p.db.set_kv(coordsession.KEY, {**p.db.kv(coordsession.KEY), "id": "sid-now"})
    ran = {}

    def fake_run(argv, input, timeout, capture_output, cwd, env):
        ran["argv"], ran["input"], ran["env"], ran["cwd"] = argv, input, env, cwd
        line = json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "usage": {
            "input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 500}}})
        done = json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 0.31, "usage": {
            "input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 500}})
        return subprocess.CompletedProcess(argv, 0, stdout=(line + "\n" + done + "\n").encode(), stderr=b"")

    monkeypatch.setattr(cacherefresh.subprocess, "run", fake_run)
    logs = []
    assert cacherefresh.refresh(p, {**p.config(), "core_provider": "claude"}, logs.append, background=False) is True
    assert ran["argv"] == ["agent", "--resume", "sid-now", "--flag"], ran["argv"]
    assert ran["cwd"] == str(p.base)
    assert ran["env"]["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "1h", "the refresh did not ask for the 1h lifetime"
    assert ran["input"] == cacherefresh.PROMPT.encode()
    row = p.db.one("SELECT * FROM ledger WHERE source=?", (cacherefresh.SOURCE,))
    assert row and row["usd"] > 0 and row["tokens_in"] == 3, dict(row)
    kv = p.db.kv(cacherefresh.KEY)
    assert kv["n"] == 1 and kv["at"] > 0
    # The next wake judges its lifetime on this 1h write.
    assert p.db.kv(coordsession.KEY)[cachettl.SESSION]["h1"] == kv["at"]
    assert any("kept the session's prompt cache warm" in m for m in logs), logs


def test_a_failed_refresh_books_nothing_and_keeps_the_caches_last_use(env, monkeypatch):
    """A CLI error or an empty usage books no spend and leaves the last good refresh time alone (the
    retry stays inside the cache window); the attempt still counts, so failures stop at the limit."""
    from ttp import cacherefresh, cachettl, coordsession
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base))
    p.db.set_kv(cacherefresh.KEY, {"at": 123.0, "n": 0})
    for n, (rc, out) in enumerate(((1, b""), (0, b'{"type": "result"}\n')), start=1):
        def fake_run(argv, input, timeout, capture_output, cwd, env):
            return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=b"boom")

        monkeypatch.setattr(cacherefresh.subprocess, "run", fake_run)
        logs = []
        cacherefresh.refresh(p, p.config(), logs.append, background=False)
        kv = p.db.kv(cacherefresh.KEY)
        assert kv["n"] == n and kv["fail"] > 0, "a failed attempt is not recorded: the next tick would fire again"
        assert kv["at"] == 123.0, "a failed refresh moved the cache's last use"
        assert any("cache refresh failed" in m for m in logs), logs
        assert not p.db.one("SELECT * FROM ledger WHERE source=?", (cacherefresh.SOURCE,))
        assert p.db.kv(coordsession.KEY)[cachettl.SESSION]["h1"] == 1.0, "a failure refreshed the session record"


def test_fire_skips_a_session_whose_last_wake_went_at_5m(env):
    """A 5m wake's tail is gone by the refresh: a 1h-lifetime request would re-write it."""
    from ttp import cacherefresh
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base), ttl="5m")
    assert cacherefresh.refresh(p, p.config(), lambda m: None, background=False) is False


def test_fire_skips_when_nothing_can_be_replayed(env):
    from ttp import cacherefresh
    p = make(env)
    assert cacherefresh.refresh(p, p.config(), lambda m: None, background=False) is False
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base))
    assert cacherefresh.refresh(p, p.config(), lambda m: None, background=False) is True


def test_fire_skips_a_recorded_wake_with_no_session_to_refresh(env, monkeypatch):
    """A one-shot recording (no --resume) refreshes a prefix no wake reads, so it never fires."""
    from ttp import cacherefresh
    p = make(env)
    _recorded_wake(p, ["agent", "--flag"], str(p.base))
    assert cacherefresh.refresh(p, p.config(), lambda m: None, background=False) is False


def test_fire_skips_a_wake_whose_argv_names_deleted_private_files(env, tmp_path):
    """An MCP config a finished run deleted cannot be replayed."""
    from ttp import cacherefresh
    p = make(env)
    _recorded_wake(p, ["agent", "--resume", "sid"], str(p.base),
                   private_files=[str(tmp_path / "gone.json")])
    assert cacherefresh.refresh(p, p.config(), lambda m: None, background=False) is False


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
    assert cacherefresh.refresh(p, p.config(), lambda m: None, background=False) is True


def test_the_gap_replay_counts_a_call_once_however_many_content_blocks_it_logged(tmp_path):
    """The CLI logs one assistant event per content block, each repeating its call's usage."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("cache_gap_replay", RUNTIME.parents[2] / "scripts" / "cache_gap_replay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def event(mid, read, write):
        return json.dumps({"type": "assistant", "message": {"id": mid, "usage": {
            "input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": read,
            "cache_creation": {"ephemeral_1h_input_tokens": write}}}})

    run = tmp_path / "7"
    run.mkdir()
    (run / "output.jsonl").write_text("\n".join(
        [event("a", 0, 1000), event("a", 0, 1000), event("b", 1000, 10), event("b", 1000, 10)]))
    got = mod.tokens_of("7", str(tmp_path))
    assert (got["read"], got["w1"], got["f1"], got["in"], got["out"]) == (1000, 1010, 1000, 2, 4), got


def test_the_gap_replay_prices_the_shipped_rule_two_refreshes_then_cold(tmp_path):
    """A gap past what coordinator.cache_wake_max refreshes reach is a cold wake that also paid them."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("cache_gap_replay", RUNTIME.parents[2] / "scripts" / "cache_gap_replay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    now = time.time()
    # Wakes ending at -10 h, -8.5 h (a gap of 90 min after the first), then at -1.5 h (a gap of 7 h).
    for run, (start, end) in {1: (-10.2, -10.0), 2: (-8.5, -8.4), 3: (-1.4, -1.3)}.items():
        d = tmp_path / str(run)
        d.mkdir()
        (d / "prefix.json").write_text("{}")
        (d / "exit.json").write_text(json.dumps({"started": now + start * 3600, "ended": now + end * 3600}))
        (d / "output.jsonl").write_text(json.dumps({"type": "assistant", "message": {"id": "a", "usage": {
            "input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 0,
            "cache_creation": {"ephemeral_1h_input_tokens": 100000}}}}))
    rows = {r["run"]: r for r in mod.wake_rows(str(tmp_path), 2)}
    assert rows[2]["rewrite"] == 100000 and rows[2]["warm_usd"] < rows[2]["cold_usd"], rows[2]
    assert rows[3]["rewrite"] == 0 and rows[3]["warm_usd"] > rows[3]["cold_usd"], rows[3]


def test_the_wake_that_started_the_session_is_refreshed_by_resuming_it(env, monkeypatch):
    """A wake launched with --session-id (the session's first) leaves a cache the next wake
    resumes: its refresh resumes the session the kv knows."""
    from ttp import cacherefresh, coordsession
    p = make(env)
    _recorded_wake(p, ["agent", "--session-id", "sid-first", "--flag"], str(p.base))
    p.db.set_kv(coordsession.KEY, {**p.db.kv(coordsession.KEY), "id": "sid-now"})
    ran = {}

    def fake_run(argv, input, timeout, capture_output, cwd, env):
        ran["argv"] = argv
        line = json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 1}}})
        return subprocess.CompletedProcess(argv, 0, stdout=(line + "\n").encode(), stderr=b"")

    monkeypatch.setattr(cacherefresh.subprocess, "run", fake_run)
    assert cacherefresh.refresh(p, p.config(), lambda m: None, background=False) is True
    assert ran["argv"] == ["agent", "--resume", "sid-now", "--flag"], ran["argv"]


def _session_refresh(monkeypatch, cacherefresh, total):
    """subprocess.run replaced by a resumed refresh whose result reports the session's running `total`."""
    def fake_run(argv, input, timeout, capture_output, cwd, env):
        done = json.dumps({"type": "result", "subtype": "success", "total_cost_usd": total, "usage": {
            "input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 500}})
        return subprocess.CompletedProcess(argv, 0, stdout=(done + "\n").encode(), stderr=b"")
    monkeypatch.setattr(cacherefresh.subprocess, "run", fake_run)


def _wake_output(run, total, compacted=False):
    """The replayed wake's output.jsonl: its last result reports the session's running `total`."""
    lines = [{"type": "system", "subtype": "compact_boundary", "compact_metadata": {"pre_tokens": 181975}}] \
        if compacted else []
    lines.append({"type": "result", "subtype": "success", "total_cost_usd": total})
    (run / "output.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


def _refresh_booked(p):
    return [round(r["usd"], 4) for r in p.db.q("SELECT usd FROM ledger WHERE source='cache-refresh' ORDER BY id")]


def test_a_refresh_after_a_compacted_wake_books_what_the_session_total_rose_by(env, monkeypatch):
    """The refresh resumes the session, so Claude Code reports its running total: after a wake that
    compacted in place at 918.63, a refresh reporting 919.44 books about 0.81, not the whole total."""
    from ttp import cacherefresh
    p = make(env)
    _wake_output(_recorded_wake(p, ["agent", "--resume", "sid"], str(p.base)), 918.63, compacted=True)
    _session_refresh(monkeypatch, cacherefresh, 919.44)
    assert cacherefresh.refresh(p, {**p.config(), "core_provider": "claude"}, lambda m: None, background=False)
    assert _refresh_booked(p) == [0.81], _refresh_booked(p)


def test_refreshes_in_a_row_net_against_each_other(env, monkeypatch):
    """A second refresh of the same session nets against the first's report, not the replayed wake's."""
    from ttp import cacherefresh
    p = make(env)
    _wake_output(_recorded_wake(p, ["agent", "--resume", "sid"], str(p.base)), 918.63)
    for total in (919.44, 919.6):
        _session_refresh(monkeypatch, cacherefresh, total)
        p.db.set_kv(cacherefresh.KEY, {**(p.db.kv(cacherefresh.KEY) or {}), "n": 0})
        assert cacherefresh.refresh(p, {**p.config(), "core_provider": "claude"}, lambda m: None, background=False)
    assert _refresh_booked(p) == [0.81, 0.16], _refresh_booked(p)


def test_a_refresh_reporting_below_the_last_total_books_as_it_stands(env, monkeypatch):
    """A report below the session's last total (a restarted CLI's count) is the refresh's own cost."""
    from ttp import cacherefresh
    p = make(env)
    _wake_output(_recorded_wake(p, ["agent", "--resume", "sid"], str(p.base)), 918.63)
    _session_refresh(monkeypatch, cacherefresh, 0.4)
    assert cacherefresh.refresh(p, {**p.config(), "core_provider": "claude"}, lambda m: None, background=False)
    assert _refresh_booked(p) == [0.4], _refresh_booked(p)


def test_the_refresh_renet_runs_once_and_only_lowers(env, monkeypatch):
    """Refreshes booked at the session's running total come down, by a negative ledger row at their own
    time, to what the total rose by since the wake they replayed or an earlier refresh after it; one
    below that base stays; a second pass changes nothing."""
    from ttp import cacherefresh
    p = make(env)
    t0 = cacherefresh.RENET_SINCE + 3600
    run = p.state / "runs" / "971"
    run.mkdir(parents=True)
    _wake_output(run, 918.63, compacted=True)
    p.db.x("INSERT INTO runs(role, status, dir, started, ended) VALUES('coordinator', 'ok', ?, ?, ?)",
           (str(run), t0 - 60, t0))
    for dt, usd in ((600, 919.44), (1200, 919.6), (1800, 0.3)):
        p.db.spend("claude", usd, cacherefresh.SOURCE, account="claude", ts=t0 + dt)
    p.db.spend("claude", 5.0, cacherefresh.SOURCE, ts=cacherefresh.RENET_SINCE - 1)   # before the window
    rows = p.db.one("SELECT COUNT(*) n FROM ledger")["n"]
    with monkeypatch.context() as m:   # a pass that fails before its marker leaves no row behind
        m.setattr(p.db, "set_kv", lambda *a: (_ for _ in ()).throw(RuntimeError("busy")))
        with pytest.raises(RuntimeError):
            cacherefresh.renet(p.db)
    assert p.db.one("SELECT COUNT(*) n FROM ledger")["n"] == rows
    changed = cacherefresh.renet(p.db)
    assert [(round(a, 2), round(b, 2)) for _, a, b in changed] == [(919.44, 0.81), (919.6, 0.16)], changed
    total = p.db.one("SELECT ROUND(SUM(usd), 2) s FROM ledger WHERE source=?", (cacherefresh.SOURCE,))["s"]
    assert total == round(0.81 + 0.16 + 0.3 + 5.0, 2), total
    assert all(r["usd"] >= 0 or r["ts"] in (t0 + 600, t0 + 1200)
               for r in p.db.q("SELECT * FROM ledger WHERE source=?", (cacherefresh.SOURCE,)))
    assert cacherefresh.renet(p.db) == [] and p.db.kv(cacherefresh.RENET_KEY)["rows"] == 2
