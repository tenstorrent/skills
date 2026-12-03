def test_a_worker_run_sizes_its_compact_window_above_its_fixed_prompt(env, monkeypatch):
    """A light window of 100k compacts near 67k: a run whose fixed prompt is about 70k tokens compacted
    on its first tool result and thrashed until it died. The window is raised to fit the fixed prompt,
    the compaction margin and some headroom; the raise is recorded on the run."""
    from ttp import daemon as dmod

    class Proc:   # never a real runner
        pid = 4242
    real = subprocess.Popen
    monkeypatch.setattr(dmod.subprocess, "Popen",
                        lambda argv, *a, **k: Proc() if "ttp.runner" in argv else real(argv, *a, **k))
    p = make(env)
    d = dmod.Daemon(p.base)
    p.set_config("budget.compact_window_tokens", {"light": 100000, "standard": 150000, "deep": 400000})
    d.cfg = p.config()

    def run(tier, prompt, **kw):
        tid = p.db.add_task(f"t {tier} {len(prompt)}", "s", kind="code", tier=tier, origin="user")
        rid = d.start_run("worker", prompt, "claude", tier, str(p.root), task=p.db.task(tid), **kw)
        env_ = json.loads((p.runs / str(rid) / "run.json").read_text())["env"]
        note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"] or "{}")
        return int(env_.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") or 0), note

    # About 70k tokens of fixed prompt (with the tool allowance), split over the task prompt and the
    # system text: the window clears it by the compaction margin plus headroom.
    chars = round((70_000 - dmod.TOOL_ALLOWANCE_TOKENS) * dmod.FIXED_PROMPT_CHARS_PER_TOKEN)
    window, note = run("light", "p" * (chars // 2), append_system="s" * (chars // 2))
    assert window >= 143_000
    assert note["compact_window"] == {"tier_tokens": 100000, "raised_to": window, "fixed_prompt_tokens": 70_000}
    assert "compact window raised to 143000" in (p.logs / "daemon.log").read_text()
    # A system prompt and its context count too.
    assert run("light", "go", system="s" * (chars // 2), context="c" * (chars // 2))[0] == window
    # A small prompt keeps the tier's window and records nothing.
    window, note = run("light", "go")
    assert window == 100000 and "compact_window" not in note
    assert run("standard", "go")[0] == 150000
    # A configured window above the floor is kept, even for the long prompt.
    window, note = run("deep", "p" * chars)
    assert window == 400000 and "compact_window" not in note
    # The raise stops at the agent's 1M ceiling.
    window, note = run("light", "p" * 5_000_000)
    assert window == 1_000_000 and note["compact_window"]["raised_to"] == 1_000_000
    # A task whose earlier run measured a bigger first model call than the estimate sizes by that call.
    tid = p.db.add_task("t measured", "s", kind="code", tier="light", origin="user")
    p.db.x("INSERT INTO runs(task,role,provider,started,status,note) VALUES(?,?,?,?,?,?)",
           (tid, "worker", "claude", 1.0, "done", json.dumps({"cache_telemetry": {"first_context": 90_000}})))
    rid = d.start_run("worker", "go", "claude", "light", str(p.root), task=p.db.task(tid))
    note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"] or "{}")
    assert note["compact_window"] == {"tier_tokens": 100000, "raised_to": 163_000, "fixed_prompt_tokens": 90_000}
    # A copied coordinator session is not fixed prompt: a fork counts without its history, a resume not at all.
    for began, raised in (({"how": "fork", "tokens": 200_000}, 163_000), ({"how": "resume", "run": 1}, None)):
        tid = p.db.add_task(f"t {began['how']}", "s", kind="code", tier="light", origin="user")
        p.db.x("INSERT INTO runs(task,role,provider,started,status,note) VALUES(?,?,?,?,?,?)",
               (tid, "worker", "claude", 1.0, "done", json.dumps({"cache_telemetry": {"first_context": 290_000},
                                                                  "coord_context": began})))
        rid = d.start_run("worker", "go", "claude", "light", str(p.root), task=p.db.task(tid))
        note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"] or "{}")
        assert (note.get("compact_window") or {}).get("raised_to") == raised
    # 0 keeps compaction off, whatever the prompt.
    p.set_config("budget.compact_window_tokens", {"light": 0, "standard": 150000, "deep": 200000})
    d.cfg = p.config()
    window, note = run("light", "p" * chars)
    assert window == 0 and "compact_window" not in note


def test_fit_compact_window_bounds():
    from ttp.daemon import fit_compact_window, COMPACT_MARGIN_TOKENS, COMPACT_HEADROOM_TOKENS
    assert fit_compact_window(100000, 0) == (100000, None)
    assert fit_compact_window(0, 10_000_000) == (0, None)
    assert fit_compact_window(-1, 10_000_000) == (-1, None)
    assert fit_compact_window(100000, -5) == (100000, None)
    assert fit_compact_window(100000, 10_000_000) == (1_000_000, 3_723_703)
    # Exactly at the floor: kept, not reported as raised.
    floor = 20_000 + COMPACT_MARGIN_TOKENS + COMPACT_HEADROOM_TOKENS + 10_000
    assert fit_compact_window(floor, 27_000) == (floor, None)
    assert fit_compact_window(floor - 1, 27_000) == (floor, 30_000)
    # A 200k-char worker prompt runs about 93k tokens: a 150k window is raised clear of it.
    assert fit_compact_window(150_000, 199_755) == (166_983, 93_983)
    # A measured first call above the estimate wins; one below it changes nothing.
    assert fit_compact_window(150_000, 199_755, 120_000) == (193_000, 120_000)
    assert fit_compact_window(150_000, 199_755, 50_000) == (166_983, 93_983)
    assert fit_compact_window(150_000, 0, 120_000) == (193_000, 120_000)
