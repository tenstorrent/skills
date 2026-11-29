# Price calibration tests (localspend.calibrate, Daemon._check_price_table) of
# tests/test_tt_project_runtime.py, which runs this file in its own namespace (see _include_cases
# there): helpers, fixtures and imports come from that file. The project corrects its own price-table
# drift within bounds and tells the user once per model and price-table row, never asking them to edit it.
from __future__ import annotations

_PRICED = 15 + 0.3 + 3   # each run's log below at the claude-sonnet-4-5 row


def _priced_runs(tmp_path, monkeypatch, n=4, model="claude-sonnet-4-5-20250929"):
    logs = _claude_logs(tmp_path, monkeypatch)
    now, M = time.time(), 1_000_000
    for i in range(n):
        _log(logs, f"r{i}", [_call(f"r{i}", f"m{i}", now, model=model, output_tokens=M, cache_read_input_tokens=M)])
        _log(logs, f"r{i}", [_call(f"r{i}", f"s{i}", now, model=model, input_tokens=M)], sub="agent-x")
    return logs


def _price_daemon(env, monkeypatch):
    p = make(env)
    from ttp.daemon import Daemon
    d = Daemon(p.base)
    d.cfg["budget"]["global_daily_usd"] = 100
    sent = []
    monkeypatch.setattr(d, "alert", lambda key, text, severity="high", every_s=6 * 3600:
                        sent.append((key, text, severity)))
    return p, d, sent


def _finish(d, sid, usd):
    d._check_price_table({"provider": "claude"}, types.SimpleNamespace(estimated=False, cost_usd=usd, session_id=sid))


def test_a_steady_small_drift_is_corrected_without_an_alert(env, tmp_path, monkeypatch):
    from ttp import globalcap as gcap
    from ttp import localspend as ls
    logs = _priced_runs(tmp_path, monkeypatch)
    p, d, sent = _price_daemon(env, monkeypatch)
    for day in range(3):   # day after day: still no alert
        for i in range(4):
            _finish(d, f"r{i}", _PRICED * 1.03)   # Claude Code reports 3% more than the table
    assert sent == [], sent
    m = ls.load_calibration()["models"]["claude-sonnet-4-5"]
    assert m["applied"] and abs(m["factor"] - 1.03) < 1e-3 and m["samples"] == ls.CALIBRATION_KEEP, m
    assert m["release"] and m["rates"] == list(ls.PRICES["claude-sonnet-4-5"])
    # The estimate of other sessions now counts the measured cost, not the table's.
    now = time.time()
    _log(logs, "other", [_call("other", "o1", now - 60, output_tokens=1_000_000)])
    b = _far_day(now)
    ls.scan(b, now)
    start, end = gcap.day_bounds(b, now)
    assert abs(ls.estimate(b, start, end, now)["usd"] - (15 + 4 * _PRICED) * 1.03) < 1e-3   # the runs' logs count too
    # A run's own calibration still prices at the table, so the factor never feeds on itself.
    usd, _, unknown = ls._session_priced("r0")
    assert (usd, unknown) == (_PRICED, set())


def test_a_large_drift_is_corrected_and_alerted_once_per_model_and_price_row(env, tmp_path, monkeypatch):
    from ttp import localspend as ls
    _priced_runs(tmp_path, monkeypatch)
    p, d, sent = _price_daemon(env, monkeypatch)
    for _ in range(3):
        for i in range(4):
            _finish(d, f"r{i}", _PRICED / 1.3)   # the table prices 30% above the reported cost
    assert len(sent) == 1, sent
    key, text, severity = sent[0]
    assert key.startswith("claude_price_table:drift:claude-sonnet-4-5:") and severity == "low"
    assert "30% above" in text and "scales" in text and "0.77" in text, text
    assert "update" not in text.lower() and "edit" not in text.lower() and "pricing.claude" not in text
    assert ls.factors(ls.table()[0]) == {"claude-sonnet-4-5": pytest.approx(1 / 1.3, abs=1e-3)}
    # Another daemon on this machine (a restart, another project) does not tell it again.
    from ttp.daemon import Daemon
    d2 = Daemon(p.base)
    d2.cfg["budget"]["global_daily_usd"] = 100
    monkeypatch.setattr(d2, "alert", lambda *a, **k: sent.append(a))
    _finish(d2, "r0", _PRICED / 1.3)
    assert len(sent) == 1
    # A new release with the same table does not tell it again: releases move many times a day.
    import ttp
    for n in range(3):
        monkeypatch.setattr(ttp, "__version__", ttp.__version__ + f".{n}")
        _finish(d, f"r{n}", _PRICED / 1.3)
    assert len(sent) == 1, sent
    assert ls.load_calibration()["models"]["claude-sonnet-4-5"]["release"] == ttp.__version__
    # New rates for the model (here a pricing.claude override) end it; a drift that holds against them
    # is told exactly once more.
    _new_rates(monkeypatch, ls, 1.1)
    for _ in range(3):
        for i in range(4):
            _finish(d, f"r{i}", _PRICED * 1.1 / 1.3)
    assert len(sent) == 2 and sent[1][0] != sent[0][0], sent
    assert sent[1][0].startswith("claude_price_table:drift:claude-sonnet-4-5:")


def _new_rates(monkeypatch, ls, scale):
    """Scale the claude-sonnet-4-5 row by `scale`, as a release with a new table would."""
    rates = [x * scale for x in ls.PRICES["claude-sonnet-4-5"]]
    monkeypatch.setitem(ls.PRICES, "claude-sonnet-4-5", tuple(rates))


def test_an_unpriced_model_is_told_once_per_machine_in_the_chat_and_is_not_calibrated(env, tmp_path, monkeypatch):
    from ttp import localspend as ls
    _priced_runs(tmp_path, monkeypatch, model="claude-newmodel-9")
    p, d, sent = _price_daemon(env, monkeypatch)
    for _ in range(2):
        for i in range(4):
            _finish(d, f"r{i}", 5.0)
    assert len(sent) == 1, sent
    key, text, severity = sent[0]
    # Normal, not low: a low alert never reaches the chat, so a guessed price stayed unseen.
    assert key == "unpriced-model:claude-newmodel-9" and severity == "normal", sent
    assert "claude-newmodel-9" in text and "guessed" in text and "claude-opus-4" in text, text
    assert "edit" not in text.lower() and "update" not in text.lower()
    assert not ls.load_calibration().get("models") and not ls.load().get("calibration")
    # Another daemon on this machine (a restart, another project) or another release does not tell it again.
    import ttp
    from ttp.daemon import Daemon
    monkeypatch.setattr(ttp, "__version__", ttp.__version__ + ".1")
    d2 = Daemon(p.base)
    d2.cfg["budget"]["global_daily_usd"] = 100
    monkeypatch.setattr(d2, "alert", lambda *a, **k: sent.append(a))
    _finish(d2, "r0", 5.0)
    _finish(d, "r0", 5.0)
    assert len(sent) == 1, sent


@pytest.mark.parametrize("rolling", [True, False])
def test_another_sessions_unpriced_model_is_told_once(env, tmp_path, monkeypatch, rolling):
    from ttp import localspend as ls
    logs = _claude_logs(tmp_path, monkeypatch)
    now = time.time()
    _log(logs, "other", [_call("other", "o1", now - 60, model="claude-fable-9-1", output_tokens=1_000_000)])
    p, d, sent = _price_daemon(env, monkeypatch)
    d.cfg["budget"] = {**_far_day(now), **({"day_start": ""} if rolling else {})}   # "": the rolling 24 h default
    monkeypatch.setattr(ls, "account_budget", lambda: d.cfg["budget"])
    ls.scan(d.cfg["budget"], now)
    d._tell_guessed_others(now)
    assert [(k, s) for k, _, s in sent] == [("unpriced-model:claude-fable-9-1", "normal")], sent
    assert "the most expensive row of its family (claude-fable-5)" in sent[0][1], sent
    d._guess_round = 0.0
    d._tell_guessed_others(now + 1)
    assert len(sent) == 1, sent


def test_fable_5_2_has_its_own_list_price():
    from ttp import localspend as ls
    M = 1_000_000
    assert ls.price("claude-fable-5-2", {"cache_read_input_tokens": M}) == (0.2, False)
    assert ls.price("claude-fable-5-2-20261101", {"input_tokens": M, "output_tokens": M}) == (48.0, False)
    assert ls.price("claude-fable-5-2", {"cache_creation": {"ephemeral_5m_input_tokens": M,
                                                            "ephemeral_1h_input_tokens": M}}) == (26.0, False)
    assert ls.PRICES["claude-mythos-5-2"] == ls.PRICES["claude-fable-5-2"]
    assert ls.price("claude-sonnet-5-5", {"cache_read_input_tokens": M}) == (0.1, False)


def test_an_unlisted_model_is_priced_at_its_own_familys_dearest_row():
    from ttp import localspend as ls
    M = 1_000_000
    rows = ls.table()[0]
    assert ls.guess_key("claude-fable-5-3", rows) == "claude-fable-5"
    assert ls.price("claude-fable-5-3", {"output_tokens": M}) == (rows["claude-fable-5"][1], True)
    assert ls.price("us.anthropic.claude-sonnet-9-1@20270101", {"input_tokens": M}) == (
        rows[ls.guess_key("claude-sonnet-9", rows)][0], True)
    assert ls.guess_key("claude-sonnet-9", rows).startswith("claude-sonnet-")


def test_a_model_with_no_family_row_takes_the_tables_dearest_row():
    from ttp import localspend as ls
    M = 1_000_000
    rows = ls.table()[0]
    top = max(rows.values(), key=lambda r: (r[1], r[0], r))
    for model in ("claude-newmodel-9", "claude-3-7-sonnet", ""):
        assert ls.price(model, {"output_tokens": M}) == (top[1], True), model


def test_a_new_price_table_reprices_the_days_a_scan_keeps(env, tmp_path, monkeypatch):
    from ttp import globalcap as gcap
    from ttp import localspend as ls
    logs = _claude_logs(tmp_path, monkeypatch)
    now = time.time()
    _log(logs, "other", [_call("other", "o1", now - 60, model="claude-fable-5-2", cache_read_input_tokens=10_000_000)])
    b = _far_day(now)
    monkeypatch.setitem(ls.PRICES, "claude-fable-5-2", (15.0, 75.0, 1.5, 18.75, 30.0))   # the old guess
    ls.scan(b, now)
    start, end = gcap.day_bounds(b, now)
    assert ls.estimate(b, start, end, now)["usd"] == pytest.approx(15.0)
    monkeypatch.setitem(ls.PRICES, "claude-fable-5-2", (8.0, 40.0, 0.2, 10.0, 16.0))   # a release with the row
    ls.scan(b, now + 1)
    ls._MEMO.clear()
    assert ls.estimate(b, start, end, now + 2)["usd"] == pytest.approx(2.0)
    ls.scan(b, now + 3)   # an unchanged table reads only what the logs added
    ls._MEMO.clear()
    assert ls.estimate(b, start, end, now + 4)["usd"] == pytest.approx(2.0)


def test_a_factor_out_of_bounds_is_not_applied_and_alerts_once(env, tmp_path, monkeypatch):
    from ttp import globalcap as gcap
    from ttp import localspend as ls
    logs = _priced_runs(tmp_path, monkeypatch)
    p, d, sent = _price_daemon(env, monkeypatch)
    for i in range(4):
        _finish(d, f"r{i}", _PRICED * 1.1)   # in bounds: applied
    assert ls.factors(ls.table()[0])
    for _ in range(3):
        for i in range(4):
            _finish(d, f"r{i}", _PRICED * 3)   # 3x the table: past FACTOR_MAX
    assert [s[0].split(":")[1] for s in sent] == ["bound"], sent
    assert "outside" in sent[0][1] and "edit" not in sent[0][1].lower()
    import ttp
    monkeypatch.setattr(ttp, "__version__", ttp.__version__ + ".1")
    _finish(d, "r0", _PRICED * 3)
    assert len(sent) == 1, "a new release with the same table told it again"
    m = ls.load_calibration()["models"]["claude-sonnet-4-5"]
    assert not m["applied"] and m["factor"] > ls.FACTOR_MAX, m
    assert ls.factors(ls.table()[0]) == {}, "the earlier in-bound factor still applies"
    now = time.time()
    _log(logs, "other", [_call("other", "o1", now - 60, output_tokens=1_000_000)])
    b = _far_day(now)
    ls.scan(b, now)
    start, end = gcap.day_bounds(b, now)
    assert ls.estimate(b, start, end, now)["usd"] == pytest.approx(15 + 4 * _PRICED)   # at the table
    # A state file edited by hand past the bounds, or measured against other rates, is not applied.
    rates = list(ls.PRICES["claude-sonnet-4-5"])
    for bad in ({"factor": 5.0, "applied": True, "rates": rates}, {"factor": 0.1, "applied": True, "rates": rates},
                {"factor": 1.1, "applied": True, "rates": [1, 2, 3, 4, 5]}, {"factor": "x", "applied": True},
                {"factor": 1.1, "applied": True, "rates": 5}, {"factor": 1.1, "applied": "yes", "rates": rates},
                "1.1", [1.1]):
        ls.project.write_json(ls.calibration_path(), {"models": {"claude-sonnet-4-5": bad}})
        assert ls.factors(ls.table()[0]) == {}, bad
    for raw in ("{torn", "[]", '{"models": [1]}', '{"models": {"claude-sonnet-4-5": null}}'):
        ls.calibration_path().write_text(raw)
        assert ls.factors(ls.table()[0]) == {}, raw
        assert ls.scan(b, now)["ok"]
    # calibrate() starts the file over from a broken one.
    ls.calibration_path().write_text('{"models": [1], "alerted": {"x": 1}}')
    assert ls.calibrate("r0", _PRICED * 3)["samples"] and isinstance(ls.load_calibration()["models"], dict)


def test_inconsistent_runs_or_mixed_model_runs_change_no_factor(env, tmp_path, monkeypatch):
    from ttp import localspend as ls
    _priced_runs(tmp_path, monkeypatch)
    for i, x in enumerate((0.8, 1.0, 1.25, 1.5)):   # no DRIFT_RUNS of them agree within CONSISTENT
        got = ls.calibrate(f"r{i}", _PRICED * x)
    assert got["samples"] == 0 and not got["applied"] and ls.factors(ls.table()[0]) == {}, got
    # A run mostly on another model is not a pair of either.
    logs = ls.logs_root()
    now = time.time()
    _log(logs, "mix", [_call("mix", "a", now, output_tokens=1_000_000),
                       _call("mix", "b", now, model="claude-opus-4-1", output_tokens=1_000_000)])
    n = len(ls.load()["calibration"])
    assert ls.calibrate("mix", 90.0)["model"] == "claude-opus-4-1" and len(ls.load()["calibration"]) == n


def test_the_global_cap_still_trips_on_the_calibrated_estimate(env, tmp_path, monkeypatch):
    from ttp import budget
    from ttp import localspend as ls
    p = make(env)
    logs = _priced_runs(tmp_path, monkeypatch)
    for i in range(4):
        ls.calibrate(f"r{i}", _PRICED * 0.97)   # the table prices 3% above the reported cost
    assert ls.factors(ls.table()[0]) == {"claude-sonnet-4-5": pytest.approx(0.97, abs=1e-3)}
    now = time.time()
    _log(logs, "other", [_call("other", f"o{k}", now - 60, output_tokens=1_000_000) for k in range(7)])   # 7 x $15
    b = ls.account_budget()
    ls.scan(b, now)
    # The runs' own logs count too: (7 x 15 + 4 x 18.3) x 0.97 = 172.85; at the table it would be 178.2.
    for cap, red in ((172.0, True), (175.0, False)):
        g = budget.Gate("claude")
        budget._global(p.db, g, {**b, "global_daily_usd": cap}, "claude", None, now)
        assert (g.level == "red") is red, (cap, g.level, g.numbers)
        assert g.numbers["global_today"] == pytest.approx(172.85, abs=0.01), g.numbers


def _booked_run(d, calls, booked, note, ended=None):
    """A finished worker run whose output.jsonl streams one claude-fable-5-2 call per entry of `calls` (its
    output tokens) and a $9 report; booked at `booked` (task spend and ledger too) with `note`."""
    db = d.p.db
    tid = db.add_task("fix", "", kind="code", tier="standard", priority=1, budget_usd=200.0, labels=[])
    ended = ended or time.time() - 60
    rid = db.x("INSERT INTO runs(task,role,provider,model,started,ended,status,cost_usd,cost_basis,session_id,note) "
               "VALUES(?,'worker','claude','claude-fable-5-2',?,?,'ok',?,'reported','S',?)",
               (tid, ended - 60, ended, booked, json.dumps(note)))
    run_dir = d.p.runs / str(rid)
    run_dir.mkdir(parents=True)
    zero = {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    (run_dir / "output.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (
        {"type": "system", "subtype": "init", "session_id": "S", "model": "claude-fable-5-2"},
        *({"type": "assistant", "parent_tool_use_id": None, "session_id": "S",
           "message": {"id": f"m{i}", "model": "claude-fable-5-2", "role": "assistant",
                       "content": [{"type": "text", "text": "."}], "usage": {**zero, "output_tokens": n}}}
          for i, n in enumerate(calls)),
        {"type": "result", "subtype": "success", "session_id": "S", "total_cost_usd": 9.0,
         "usage": {**zero, "output_tokens": sum(calls)}})))
    db.x("UPDATE tasks SET spent_usd=? WHERE id=?", (booked, tid))
    db.spend("claude", booked, f"task:{tid}", ts=ended)
    return tid, rid


def test_a_new_price_table_rebooks_the_windows_runs_priced_per_call_once(env, monkeypatch):
    """A run booked per call while claude-fable-5-2 had no row ($75 per M output, the claude-opus-4 row) is
    booked again at its own row ($40) once the table has it: its task's spend and the ledger (so the global
    cap's runs line) at the run's own time. A run booked from Claude Code's report, one whose calls are not
    all found again, one whose calls its session logs gave at booking but no longer do (logs removed), one
    booked before the logged count was noted that the logs do not give in full, one whose output cannot be
    read and one before the budget window keep theirs; the report kept beside a per-call booking
    stays. Once per price table: a second start changes nothing, a new pricing setting re-books again."""
    from ttp import daemon as dmod, localspend as ls
    p, d, _ = _price_daemon(env, monkeypatch)
    db, M = p.db, 1_000_000
    tid, guessed = _booked_run(d, [M // 2, M // 2], 75.0, {"cost_calls": 2, "cost_logged": 0, "reported_usd": 9.0})
    _, gone = _booked_run(d, [M], 75.0, {"cost_calls": 1, "cost_logged": 1, "reported_usd": 9.0})
    _, unnoted = _booked_run(d, [M], 75.0, {"cost_calls": 1, "reported_usd": 9.0})
    _, reported = _booked_run(d, [M], 9.0, {})
    _, lost = _booked_run(d, [M], 75.0, {"cost_calls": 2, "reported_usd": 9.0})
    _, old = _booked_run(d, [M], 75.0, {"cost_calls": 1, "reported_usd": 9.0}, ended=time.time() - 3 * 86400)
    _, broken = _booked_run(d, [M], 75.0, {"cost_calls": 1, "reported_usd": 9.0})
    book = d._book_cost
    monkeypatch.setattr(d, "_book_cost", lambda r, *a: book(r, *a) if r["id"] != broken else 1 / 0)
    at = db.one("SELECT ended FROM runs WHERE id=?", (guessed,))["ended"]
    assert d.reprice_table_runs() == [(guessed, 75.0, 40.0)]
    row = db.one("SELECT cost_usd, note FROM runs WHERE id=?", (guessed,))
    assert row["cost_usd"] == 40.0 and json.loads(row["note"])["reported_usd"] == 9.0
    assert db.task(tid)["spent_usd"] == 40.0
    assert [(f["ts"], f["usd"]) for f in db.q("SELECT ts, usd FROM ledger WHERE source=? ORDER BY id",
                                              (f"task:{tid}",))] == [(at, 75.0), (at, -35.0)]
    for rid, kept in ((reported, 9.0), (gone, 75.0), (unnoted, 75.0), (lost, 75.0), (old, 75.0), (broken, 75.0)):
        assert db.one("SELECT cost_usd FROM runs WHERE id=?", (rid,))["cost_usd"] == kept
    assert d.reprice_table_runs() is None, "re-priced again at the same table"
    monkeypatch.setattr(ls, "overrides", lambda: {"claude-fable-5-2": [8.0, 20.0, 0.2, 10.0, 16.0]})
    assert d.reprice_table_runs() == [(guessed, 40.0, 20.0)]
    assert db.kv(dmod.PRICE_REPRICE_KEY)["runs"] == 1 and d.reprice_table_runs() is None


def test_a_batch_leads_re_priced_run_moves_its_members_shares_too(env, monkeypatch):
    """A batch lead's run is split pro rata onto its members when booked (batchrun.book): its re-price moves
    the members' shares of the difference too, so neither the lead nor a member keeps the guessed share, even
    when the change is larger than the lead's own share, down or up."""
    from ttp import batchrun, localspend as ls
    p, d, _ = _price_daemon(env, monkeypatch)
    db = p.db
    lead, lead_run = _booked_run(d, [1_000_000], 75.0, {"cost_calls": 1, "cost_logged": 0})
    members = [db.add_task(f"fix {i}", "", kind="code", tier="standard", priority=1, budget_usd=200.0, labels=[])
               for i in range(3)]
    batchrun.record(db, db.task(lead), [db.task(m) for m in members], "ttp/t-lead", p.config())
    batchrun.book(db, lead, 75.0)
    assert [db.task(t)["spent_usd"] for t in (lead, *members)] == [18.75] * 4
    assert len(d.reprice_table_runs()) == 1
    assert [db.task(t)["spent_usd"] for t in (lead, *members)] == [10.0] * 4, "the lead's floor ate the drop"
    monkeypatch.setattr(ls, "overrides", lambda: {"claude-fable-5-2": [8.0, 110.0, 0.2, 10.0, 16.0]})
    assert d.reprice_table_runs() == [(lead_run, 40.0, 110.0)]
    assert [db.task(t)["spent_usd"] for t in (lead, *members)] == [27.5] * 4, "the lead's floor ate the rise"
