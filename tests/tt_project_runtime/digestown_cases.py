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
