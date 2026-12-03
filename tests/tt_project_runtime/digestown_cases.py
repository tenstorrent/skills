# Coordinator-digest size tests of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers and imports come from that file. Fake projects, holds
# and tasks only.
from __future__ import annotations


def _own_setup(env):
    """Project alpha with machines: own-a (in its settings), task-b (named by an open task's resources),
    held-c (neither); all held machine-wide for another project's sake."""
    from ttp import fleethold, machines
    alpha = make(env, "alpha")
    for alias in ("own-a", "task-b", "held-c"):
        machines.add(alias, tags="device")
        fleethold.set_hold(alias, "lent to a team", "user", "gamma", {"until": time.time() + 3600})
    alpha.set_config("machines.allowed", ["own-a"])
    alpha.db.add_task("run on task-b", "", kind="work", tier="standard", priority=3, budget_usd=1.0)
    alpha.db.x("UPDATE tasks SET labels=?", (json.dumps(["exclusive:task-b"]),))
    return alpha


def test_the_digest_lists_only_own_held_machines_in_full_and_folds_the_rest(env, monkeypatch):
    from ttp import coordinator as coord, heldwork
    alpha = _own_setup(env)
    many = [{"kind": "schedule", "project": "gamma", "text": f"command schedule 'w{n}' names this machine"} for n in range(9)]
    many += [{"kind": "change", "project": "gamma", "text": "open change x"} for _ in range(15)]
    mine = [{"kind": "schedule", "project": "alpha", "text": "command schedule 'mine' names this machine"}]
    monkeypatch.setattr(heldwork, "live_items", lambda alias, now=None, where=None: many + mine)
    text = dict(coord.digest_parts(alpha, {}, [], [])[0])["paused"]
    assert "own-a held machine-wide" in text and "task-b held machine-wide" in text, text
    assert "held-c held machine-wide" not in text and "1 other machine is held for other projects (`ttp machines list`)" in text
    assert "command schedule 'mine'" in text and "'w0'" not in text, text
    assert "gamma: 15 open machine changes, 9 schedules" in text, text
    old = sum(len(heldwork.still_on_line(a, many + mine)) for a in ("own-a", "task-b", "held-c"))
    assert len(text) < old / 2, (len(text), old)


def test_an_unchanged_expiring_line_folds_and_shows_in_full_again_when_it_changes_or_a_day_passes(env):
    from ttp import coordinator as coord, memexpiry
    p = make(env, "alpha")
    names = [p.add_memory(f"a decision about to lapse {n}", kind="decision").stem for n in "ab"]
    now = time.time()
    memexpiry._rewrite(p, names[0], now + 2 * 86400, False)
    course = lambda seen: dict(coord.digest_parts(p, {}, [], [], seen)[0]).get("course_check", "")
    parts, seen = coord.digest_parts(p, {}, [], [])
    assert f"- expiring: {names[0]} (last cited never)" in dict(parts)["course_check"]
    # A second expiring entry changes the section: the first line is unchanged, so it is counted, the new one is whole.
    memexpiry._rewrite(p, names[1], now + 2 * 86400, False)
    text = course(seen)
    assert f"- expiring: {names[1]} (last cited never)" in text and f"- expiring: {names[0]}" not in text, text
    assert "1 advisory lines unchanged since " in text and f": expiring: {names[0]}" in text, text
    whole = []   # the full digest a compacted session reads keeps every line
    coord.digest_parts(p, {}, [], [], seen, whole=whole)
    assert f"- expiring: {names[0]} (last cited never)" in dict(whole)["course_check"]
    # A reworded line is whole again.
    memexpiry.cite(p, [{"why": f"per {names[0]}"}], now)
    assert f"- expiring: {names[0]} (last cited {time.strftime('%Y-%m-%d', time.gmtime(now))})" in course(seen)
    # All lines are whole again a day after the last time they all were.
    lines = [f"- expiring: {n} (last cited never)" for n in names]
    out, store = coord.fold_advisory(p, lines, None, now)
    assert out == lines
    assert coord.fold_advisory(p, lines, store, now + 3600)[0][0].startswith("- 2 advisory lines unchanged since")
    assert f"expiring: {names[1]}" in coord.fold_advisory(p, lines, store, now + 3600)[0][0]
    assert coord.fold_advisory(p, lines, store, now + 86401)[0] == lines


def test_temporary_instruction_lines_are_never_folded_in_the_digest(env, monkeypatch):
    from ttp import coordinator as coord, ends
    p = make(env, "alpha")
    # The 'possibly over' items already appear at most once a day: the digest never folds them.
    head = "## Temporary instructions possibly over (retire each that clearly is)"
    items = ["- Hold releases: until the freeze is lifted", "- Quiet hours: until the audit is done"]
    monkeypatch.setattr(ends, "digest_lines", lambda *a, **k: [head] + items)
    seen = coord.digest_parts(p, {}, [], [])[1]
    text = dict(coord.digest_parts(p, {}, [], [], seen)[0])["ends"]
    assert all(i in text for i in items) and "advisory lines unchanged" not in text, text


def test_the_folded_advisory_line_names_a_command_that_lists_the_folded_lines(env, monkeypatch, capsys):
    from ttp import cli, coordinator as coord
    p = make(env, "alpha")
    now = time.time()
    lines = ["- expiring: rule-a (last cited never)", "- expiring: rule-b (last cited never)"]
    _, store = coord.fold_advisory(p, lines, None, now)
    out, store = coord.fold_advisory(p, lines, store, now + 3600)
    assert "2 advisory lines unchanged since " in out[0] and "(list them: `ttp advisory`)" in out[0], out
    p.db.set_kv(coord.DIGEST_SEEN_KEY, {coord.ADVISORY_SEEN_KEY: store})   # what the daemon stores after a turn
    monkeypatch.setattr(cli, "need", lambda name, argv: p)
    cli.cmd_advisory(type("A", (), {"name": "alpha"})())
    assert capsys.readouterr().out.splitlines() == lines
