# Held-machine tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file, and pytest collects
# these tests under its name. Fake projects, locks, tasks and ledger entries only; no real ssh,
# crontab, systemd or power state is touched.
from __future__ import annotations

_HM_BOX = "hm-box"


def _hm_hold(reason="lent to another team", alias=_HM_BOX):
    from ttp import fleethold
    return fleethold.set_hold(alias, reason, "user", "user", {"until": time.time() + 3600})


def _hm_setup(env, probe=""):
    """Two projects, a machine, and one item of each kind on it: (alpha, beta)."""
    from ttp import machines
    alpha = make(env, "alpha")
    beta = _second_project(env, "beta")
    machines.add(_HM_BOX, tags="device")
    if probe:
        beta.set_config("machines.live_probe", {_HM_BOX: probe})
    tid = beta.db.add_task("run on the box", "", kind="work", tier="standard", priority=3, budget_usd=1.0)
    beta.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps([f"exclusive:{_HM_BOX}"]), tid))
    return alpha, beta


def test_the_inventory_lists_every_projects_locks_tasks_and_standing_changes(env):
    from ttp import heldwork, locks, machine_ledger as ml, shared
    alpha, beta = _hm_setup(env)
    ml.add_change(_HM_BOX, "edge VM service is installed", "systemctl disable --now svc", by="alpha", expires="1h")
    ml.add_change(_HM_BOX, "a probe of a counter", "none: a read-only probe", by="alpha", expires="1h")
    held = locks.try_take(locks.slot_paths(shared.root() / f"{_HM_BOX}-dev", f"{_HM_BOX}-dev", 1),
                          "beta task #5 (run 3)", extra={"project": "beta", "task_id": 5, "run_id": 3})
    try:
        its = heldwork.live_items(_HM_BOX)
        got = [(i["kind"], i["project"]) for i in its]
        assert ("lock", "beta") in got and ("task", "beta") in got and ("change", "alpha") in got, its
        assert all(not (i["kind"] == "change" and i["project"] != "alpha") for i in its)
        assert not any("probe of a counter" in i["text"] for i in its), "a noop undo is no standing setup"
        text = heldwork.still_on_line(_HM_BOX, its)
        assert text.startswith(f"still on {_HM_BOX}: ") and "task #5" in text and "open change" in text
    finally:
        held.close()
    assert all(i["project"] != "beta" for i in heldwork.live_items(_HM_BOX) if i["kind"] == "lock")


def test_a_live_probe_runs_and_a_hold_turns_it_into_unverified(env):
    from ttp import fleethold, heldwork, machine_ledger as ml
    alpha, beta = _hm_setup(env, probe="echo service-active")
    ml.add_change(_HM_BOX, "sync cron line", "crontab -r", by="beta", expires="1h")
    [before] = [i for i in heldwork.live_items(_HM_BOX) if i["kind"] == "change"]
    assert "live probe: service-active" in before["text"], before
    _hm_hold()
    [held_item] = [i for i in heldwork.live_items(_HM_BOX) if i["kind"] == "change"]
    assert "unverified: owner beta must confirm" in held_item["text"], held_item
    fleethold.lift(_HM_BOX, True, "test")


def test_the_hook_refuses_ssh_to_a_held_machine(tmp_path, monkeypatch, env):
    from ttp import fleethold, heldwork, hook, machines
    machines.add(_HM_BOX, tags="device")
    replay = "timeout 30 ssh -o BatchMode=yes -o ConnectTimeout=5 hm-box true"   # the replayed step
    assert heldwork.ssh_refusal(replay) is None, "no hold yet"
    _hm_hold()
    why = heldwork.ssh_refusal(replay)
    assert why and "held machine-wide" in why and "hold 1" in why, why
    for cmd in ("scp data hm-box:/srv", "rsync -a src hm-box:/dst", replay):
        assert heldwork.ssh_refusal(cmd), cmd
    assert heldwork.ssh_refusal("ssh other-box true") is None
    # the live hook refuses the same step (the guard runs on every provider and model)
    run = tmp_path / "run"
    run.mkdir()
    (run / "progress.md").write_text("")
    monkeypatch.setenv("TTP_RUN_DIR", str(run))
    out = hook._pre_tool_use({"tool_name": "Bash", "tool_input": {"command": replay}, "cwd": str(tmp_path)})[0]
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny", out
    monkeypatch.delenv("TTP_RUN_DIR")
    fleethold.lift(_HM_BOX, True, "test")
    assert heldwork.ssh_refusal(replay) is None, "the hold is gone"


def test_a_known_outage_refuses_ssh_only_while_it_covers_the_whole_machine(env):
    from ttp import heldwork, machines, machine_ledger as ml
    machines.add(_HM_BOX, tags="device")
    ml.set_outage(_HM_BOX, "board repair", "alpha", "1h")
    why = heldwork.ssh_refusal("ssh hm-box true")
    assert why and "`ttp detach --stop <name>`" in why, "it names the stop route a raw ssh cannot take"
    assert heldwork.ssh_refusal("ssh hm-box 'kill -TERM -4242'"), "a raw ssh stop stays refused"
    ml.clear_outage(_HM_BOX)
    ml.set_outage(_HM_BOX, "tray 3 is out", "alpha", "1h", covers="tray")
    assert heldwork.ssh_refusal("ssh hm-box true") is None, "a partial outage leaves ssh alone"
    ml.clear_outage(_HM_BOX)


def test_a_new_hold_notes_each_owner_project_and_status_shows_still_on(env):
    from ttp import coordinator as coord, fleethold, heldwork, machines, upstream
    from ttp import machine_ledger as ml
    alpha, beta = _hm_setup(env)
    inbox = pathlib.Path(upstream.path())
    before = inbox.read_text() if inbox.exists() else ""
    line = coord.pause_machine(alpha, _HM_BOX, True, reason="lent out", by="user", users_word=True,
                               end={"until": time.time() + 3600})
    assert "held machine-wide" in line
    after = inbox.read_text() if inbox.exists() else ""
    notes = [json.loads(ln) for ln in after[len(before):].strip().splitlines()] if after[len(before):] else []
    assert any(n.get("to") == "beta" and _HM_BOX in n.get("spec", "") and "ask the user or the machine's owner to stop" in n["spec"] for n in notes), notes
    # re-holding the same machine notes nobody again
    before2 = inbox.read_text()
    coord.pause_machine(alpha, _HM_BOX, True, reason="lent out", by="user", users_word=True,
                        end={"until": time.time() + 3600})
    assert inbox.read_text() == before2, "an update of the hold notes nobody"
    # ttp status: the still-on line under the hold
    from ttp.cli import status_text
    out = status_text(alpha)
    assert f"still on {_HM_BOX}:" in out, out
    fleethold.lift(_HM_BOX, True, "test")
    assert f"still on {_HM_BOX}:" not in status_text(alpha), "the list is empty: no line"


def test_machine_status_and_lines_show_the_still_on_items(env):
    from ttp import heldwork, responsibilities, machines
    from ttp import machine_ledger as ml
    alpha, beta = _hm_setup(env)
    _hm_hold()
    rec = next(r for r in responsibilities.machine_status(_HM_BOX, where=alpha) if r["alias"] == _HM_BOX)
    lines = responsibilities.machine_lines(rec)
    assert any(ln.startswith(f"  still on {_HM_BOX}:") for ln in lines), lines
    assert any("task #" in ln for ln in lines)


def test_schedules_and_watcher_scripts_that_name_the_machine_are_listed(env):
    from ttp import heldwork
    from ttp import schedule as sched
    alpha, beta = _hm_setup(env)
    # a command schedule whose inline command names the machine
    sched.upsert(alpha.db, "watch-boxes", "command", "10m", payload={"command": "check hm-box"})
    # one whose script's box list names it
    script = beta.root / "scripts" / "watch.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/bin/sh\nfor box in hm-box hm-other; do probe $box; done\n")
    sched.upsert(beta.db, "journal-prompt-check", "command", "10m",
                 payload={"command": f"sh {script}"})
    sched.upsert(beta.db, "unrelated", "command", "10m", payload={"command": "echo nothing"})
    got = heldwork.live_items(_HM_BOX)
    kinds = [(i["kind"], i["project"]) for i in got if i["kind"] == "schedule"]
    assert ("schedule", "alpha") in kinds and ("schedule", "beta") in kinds, got
    texts = [i["text"] for i in got if i["kind"] == "schedule"]
    assert any("watch-boxes" in t for t in texts) and any("journal-prompt-check" in t for t in texts), texts
    assert not any("unrelated" in t for t in texts)


def test_a_hold_placed_without_a_project_context_still_notes_the_owners(env):
    from ttp import heldwork, machines
    from ttp import machine_ledger as ml
    from ttp import upstream as up
    machines.add(_HM_BOX, tags="device")
    ml.add_change(_HM_BOX, "edge VM service", "systemctl disable --now svc", by="gamma", expires="1h")
    inbox = pathlib.Path(up.path())
    before = inbox.read_text() if inbox.exists() else ""
    heldwork.notes(None, heldwork.live_items(_HM_BOX))
    after = inbox.read_text() if inbox.exists() else ""
    notes = [json.loads(ln) for ln in after[len(before):].strip().splitlines()] if after[len(before):] else []
    assert any(n.get("to") == "gamma" and _HM_BOX in n.get("spec", "") for n in notes), notes


def test_the_guard_and_inventory_match_a_machine_by_every_name_it_goes_by(env, monkeypatch):
    from ttp import fleethold, heldwork, machines
    from ttp import machine_ledger as ml
    machines.add(_HM_BOX, tags="device", hostname="hm-box-host.internal")
    ml.add_change(_HM_BOX, "edge VM service", "systemctl disable --now svc", by="gamma", expires="1h")
    _hm_hold()
    # ssh by the machine's host name, not only its alias: refused
    why = heldwork.ssh_refusal("ssh hm-box-host.internal true")
    assert why and "held machine-wide" in why, why
    # the schedule inventory matches a script naming the host name too
    from ttp import schedule as sched
    alpha, beta = _hm_setup(env)
    script = alpha.root / "scripts" / "watch.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/bin/sh\nfor h in hm-box-host.internal; do probe $h; done\n")
    sched.upsert(alpha.db, "watch-hosts", "command", "10m", payload={"command": f"sh {script}"})
    assert any(i["kind"] == "schedule" for i in heldwork.live_items(_HM_BOX)), heldwork.live_items(_HM_BOX)
    fleethold.lift(_HM_BOX, True, "test")




def test_a_nothing_runs_line_for_a_held_machine_reads_unverified(env):
    from ttp import fleethold, heldwork, machines
    _hm_setup(env)
    _hm_hold()
    from ttp import machines
    machines.add("hm-idle", tags="device")
    fleethold.set_hold("hm-idle", "lent to another team", "user", "user",
                       {"until": time.time() + 3600})
    try:
        fixed = heldwork.mark_nothing_claims(f"Nothing of ours runs on {_HM_BOX}.")
        assert "unverified: still on hm-box:" in fixed and "open task" in fixed, fixed
        # a claim about a held machine with an empty inventory, and one naming no machine, stay
        assert heldwork.mark_nothing_claims("Nothing of ours runs on hm-idle.") == \
               "Nothing of ours runs on hm-idle."
        assert heldwork.mark_nothing_claims("Nothing of ours runs on hm-box. It is ours to keep.") \
            .count("(unverified") == 1
    finally:
        fleethold.lift(_HM_BOX, True, "test")
        fleethold.lift("hm-idle", True, "test")
    assert heldwork.mark_nothing_claims("Nothing of ours runs on it.") == "Nothing of ours runs on it."


def test_the_reply_check_marks_a_nothing_runs_line_on_a_held_machine(env):
    from ttp import coordinator as coord, fleethold
    alpha, beta = _hm_setup(env)
    _hm_hold()
    try:
        notes: list = []
        fixed = coord._deploy_checked(alpha, f"Nothing of ours runs on {_HM_BOX}.", notes)
        assert "unverified: still on hm-box:" in fixed, fixed
        assert any("heldwork" in n for n in notes), notes
        notes.clear()
        again = coord._deploy_checked(alpha, fixed, notes)
        assert again == fixed, "a mark is never applied twice"
        assert not notes, notes
    finally:
        fleethold.lift(_HM_BOX, True, "test")
    notes.clear()
    assert coord._deploy_checked(alpha, f"Nothing of ours runs on {_HM_BOX}.", notes) == \
           f"Nothing of ours runs on {_HM_BOX}."
    assert not notes, notes


def test_the_digest_names_what_is_still_on_a_held_machine(env):
    from ttp import coordinator as coord, fleethold
    alpha, beta = _hm_setup(env)
    try:
        coord.pause_machine(alpha, _HM_BOX, True, reason="lent to another team", by="user",
                            users_word=True, end={"until": time.time() + 3600})
        parts = dict(coord.digest_parts(alpha, {}, [], [])[0])
        assert any(ln.strip().startswith(f"still on {_HM_BOX}:") for ln in parts["paused"].splitlines())
    finally:
        fleethold.lift(_HM_BOX, True, "test")
        parts = dict(coord.digest_parts(alpha, {}, [], [])[0])
        assert not any(f"still on {_HM_BOX}" in ln for ln in parts.get("paused", "").splitlines())


def test_a_note_that_cannot_be_sent_names_its_owner_in_the_return(env, monkeypatch):
    from ttp import heldwork
    from ttp import upstream as up
    alpha, beta = _hm_setup(env)
    def full(state, source, task, to, text, severity="normal"):
        return ("full", 0)
    monkeypatch.setattr(up, "send_or_queue", full)
    monkeypatch.setattr(up, "send", lambda *a, **k: "limited")
    mine, failed = heldwork.notes(alpha, heldwork.live_items(_HM_BOX))
    assert mine == [] and failed and f"note to beta failed" in failed[0], failed
    # the queue result is enough; nothing fails
    monkeypatch.undo()
    monkeypatch.setattr(up, "send_or_queue", lambda *a, **k: ("queued", 3))
    mine, failed = heldwork.notes(alpha, heldwork.live_items(_HM_BOX))
    assert mine == [] and not failed, failed


def test_a_machine_named_by_prefix_of_another_one_is_not_this_machine_s(env):
    from ttp import heldwork, machines
    alpha, beta = _hm_setup(env)
    machines.add("hm-box-2", tags="device")
    from ttp import heldwork
    assert heldwork._text_names(_HM_BOX, "check hm-box")
    assert not heldwork._text_names(_HM_BOX, "check hm-box-2 and hm-other"), "another machine's alias"
    assert heldwork._text_names(_HM_BOX, "lock hm-box-dev")


def test_an_outage_only_machine_gets_the_still_on_line_too(env):
    from ttp import coordinator as coord, machines
    from ttp import machine_ledger as ml
    from ttp.cli import status_text
    alpha, beta = _hm_setup(env)
    ml.set_outage(_HM_BOX, "board repair", "alpha", "1h")
    from ttp import heldwork
    out = status_text(alpha)
    assert f"still on {_HM_BOX}:" in out, out
    parts = dict(coord.digest_parts(alpha, {}, [], [])[0])
    assert any(ln.strip().startswith(f"still on {_HM_BOX}:")
               for ln in parts["paused"].splitlines()), parts["paused"]
    ml.clear_outage(_HM_BOX)
    assert f"still on {_HM_BOX}:" not in status_text(alpha)


def test_a_second_project_s_outage_still_notes_the_owners(env, monkeypatch):
    """A record by one project must not mute the notes when another project records its own
    outage entry for the same machine (the old check treated any project's entry as 'already
    told')."""
    import argparse
    from ttp import machine_ledger as ml
    from ttp.cli import _machine_outage
    from ttp import upstream as up
    alpha, beta = _hm_setup(env)   # beta owns the machine's one open task
    monkeypatch.setenv("TTP_PROJECT", str(alpha.base))   # each record is made from its own project
    _machine_outage(argparse.Namespace(alias=_HM_BOX, why="board repair", by="alpha", expires="1h",
                                       owner="", covers=None, json=False, clear=False))
    ml.add_change(_HM_BOX, "edge VM service", "systemctl disable --now svc", by="alpha", expires="1h")
    inbox = pathlib.Path(up.path())
    before = inbox.read_text() if inbox.exists() else ""
    monkeypatch.setenv("TTP_PROJECT", str(beta.base))
    _machine_outage(argparse.Namespace(alias=_HM_BOX, why="second view", by="beta",
                                       expires="1h", owner="", covers=None, json=False, clear=False))
    after = inbox.read_text() if inbox.exists() else ""
    new = [json.loads(ln) for ln in after[len(before):].strip().splitlines()] if len(after) > len(before) else []
    assert any(n.get("to") == "alpha" and _HM_BOX in n.get("spec", "") and "edge VM" in n.get("spec", "")
               for n in new), (new,)
    # the task item's owner was already told this machine's items; its note is not duplicated
    assert not any(n.get("to") == "beta" for n in new), new


def test_a_network_only_outage_notes_no_owner_and_a_box_outage_still_does(env, monkeypatch):
    """A down route leaves the box and what runs on it working: a first record covering only the
    network sends no project a note to stop its work there; one covering the box does."""
    import argparse
    from ttp import machine_ledger as ml
    from ttp.cli import _machine_outage
    from ttp import upstream as up
    alpha, beta = _hm_setup(env)   # beta owns the machine's one open task
    monkeypatch.setenv("TTP_PROJECT", str(alpha.base))
    inbox = pathlib.Path(up.path())

    def record(covers, clear=True):
        before = inbox.read_text() if inbox.exists() else ""
        _machine_outage(argparse.Namespace(alias=_HM_BOX, why="route down", by="alpha", expires="1h",
                                           owner="", covers=covers, json=False, clear=False))
        after = inbox.read_text() if inbox.exists() else ""
        if clear:
            ml.clear_outage(_HM_BOX)
        return [json.loads(ln) for ln in after[len(before):].strip().splitlines() if ln.strip()]

    def told(notes):
        return any(n.get("to") == "beta" and _HM_BOX in n.get("spec", "") for n in notes)

    # one project's entry, first network only, then the whole machine: the owner is told only then
    assert not told(record("network", clear=False)), "network only: no note"
    assert told(record(None, clear=False))
    # a new item, so neither note below is a repeat of an earlier one
    ml.add_change(_HM_BOX, "edge VM service", "systemctl disable --now svc", by="beta", expires="1h")
    assert not told(record("host")), "an entry already covering the box was told; setting it again tells no one"
    assert told(record("network,host")), "the box is out besides its route"


def test_a_path_after_a_machine_name_still_names_that_machine_only(env):
    from ttp import heldwork, machines
    machines.add(_HM_BOX, tags="device")
    machines.add("hm-box-2", tags="device")
    assert heldwork._text_names(_HM_BOX, "rsync out hm-box/some/path")
    assert heldwork._text_names(_HM_BOX, "logs at hm-box-dev/tt0/run.log"), "a resource on it, then a path"
    assert not heldwork._text_names(_HM_BOX, "logs at hm-box-2/tt0"), "another machine's alias, then a path"


def test_the_guard_resolves_the_ssh_target_so_another_config_alias_is_refused(env, monkeypatch):
    from ttp import fleethold, heldwork, machines
    machines.add(_HM_BOX, tags="device", hostname="hm-box.example")
    box = {"hostname": "hm-box.example", "port": "22"}
    routes = {"hm-box-alt": box, "hm-box.example": box, "other-alt": {"hostname": "other.example", "port": "22"},
              "gw-2222": {"hostname": "hm-box.example", "port": "2222"},
              "via-jump": {"hostname": "hm-box.example", "port": "22", "proxyjump": "jump-host"}}
    monkeypatch.setattr(heldwork, "_ssh_g", lambda n: routes.get(n, {}))
    _hm_hold()
    why = heldwork.ssh_refusal("ssh hm-box-alt true")
    assert why and "`hm-box` is held machine-wide" in why, why
    assert heldwork.ssh_refusal("scp f other-alt:/tmp") is None, "a config alias of another host"
    for other in ("gw-2222", "via-jump"):   # the same HostName on another port, or behind a jump host
        assert heldwork.ssh_refusal(f"ssh {other} true") is None, other
    fleethold.lift(_HM_BOX, True, "test")


def test_an_unread_inventory_item_is_never_a_note_to_its_project(env, monkeypatch):
    """A project whose database or open tasks cannot be read is listed under every held machine as unverified;
    a hold's notes name only what is on the machine, so neither read failure asks its project to stop work."""
    from ttp import heldwork
    from ttp import upstream as up
    alpha, beta = _hm_setup(env)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(up, "send_or_queue", lambda state, source, task, to, text, severity="normal":
                        sent.append((to, text)) or ("sent", 1))
    its = heldwork.live_items(_HM_BOX) + [heldwork._unread("gamma", "database", OSError("unable to open")),
                                          heldwork._unread("beta", "open tasks", RuntimeError("locked"))]
    mine, failed = heldwork.notes(alpha, its)
    assert [to for to, _ in sent] == ["beta"] and "run on the box" in sent[0][1], sent
    assert "could not be read" not in sent[0][1] and mine == [] and not failed, (sent, mine, failed)


def test_a_failed_task_read_keeps_the_schedules_and_says_so(env, monkeypatch):
    """cells: heldwork-schedules. Follow-up 42924: a project whose open tasks cannot be read still has its
    schedules listed, and the failed read is an item of its own (unverified), never a silent skip; so is a
    project database that cannot be opened."""
    from ttp import heldwork, machine_ledger as ml, schedule as sched
    alpha, beta = _hm_setup(env)
    sched.upsert(beta.db, "watch-box", "command", "10m", payload={"command": f"ssh {_HM_BOX} true"})

    def locked(db, on):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(ml, "tasks_on", locked)
    its = heldwork.live_items(_HM_BOX)
    assert any(i["kind"] == "schedule" and i["project"] == "beta" for i in its), its
    [unread] = [i for i in its if i["kind"] == "unread" and i["project"] == "beta"]
    assert "open tasks could not be read" in unread["text"] and "unverified" in unread["text"], unread
    assert not any(i["kind"] == "task" for i in its), its
    monkeypatch.setattr(ml, "project_dbs", lambda: iter([("gamma", None, OSError("unable to open database file"))]))
    [gone] = [i for i in heldwork.live_items(_HM_BOX) if i["project"] == "gamma"]
    assert gone["kind"] == "unread" and "database could not be read" in gone["text"], gone


def test_a_schedule_scan_gathers_the_machine_names_once_for_all_its_texts(env, monkeypatch):
    from ttp import heldwork, machines
    p = make(env)
    machines.add(_HM_BOX, tags="device")
    for i in range(6):
        p.db.x("INSERT INTO schedules(name, kind, every_s, payload) VALUES(?,?,?,?)",
               (f"check-{i}", "command", 60, json.dumps({"command": f"true {i}" if i < 5 else f"ssh {_HM_BOX} true"})))
    gathered = []
    real = heldwork._known_names
    monkeypatch.setattr(heldwork, "_known_names", lambda alias: gathered.append(alias) or real(alias))
    got = heldwork._schedules(_HM_BOX, "alpha", p.base, p.db)
    assert [i["text"] for i in got] == ["command schedule 'check-5' names this machine"]
    assert gathered == [_HM_BOX]


def test_ssh_g_runs_once_per_alias_within_its_ttl_and_again_after_it(env, monkeypatch):
    import subprocess
    from ttp import heldwork
    monkeypatch.delenv("TTP_TEST_NO_SSH_CHECK", raising=False)
    monkeypatch.setattr(heldwork, "_SSH_G", {})
    ran, clock = [], [1000.0]
    monkeypatch.setattr(heldwork.time, "time", lambda: clock[0])
    monkeypatch.setattr(heldwork.subprocess, "run", lambda cmd, **kw: (cmd[0] == "ssh" and ran.append(cmd[-1]))
                        or subprocess.CompletedProcess(cmd, 0, stdout=f"host {cmd[-1]}\nhostname {cmd[-1]}.example\n", stderr=""))
    for _ in range(20):
        assert heldwork._ssh_g("box-a") == {"hostname": "box-a.example"}
    heldwork._ssh_g("box-b")
    assert ran == ["box-a", "box-b"]
    clock[0] += heldwork.SSH_G_TTL_S + 1
    heldwork._ssh_g("box-a")
    assert ran == ["box-a", "box-b", "box-a"]


def test_a_word_scan_runs_no_pattern_on_a_text_without_the_needle(monkeypatch):
    from ttp import responsibilities as rs
    searched = []
    real = rs.re.search
    monkeypatch.setattr(rs.re, "search", lambda *a, **kw: searched.append(1) or real(*a, **kw))
    assert not rs._word("hm-box", "nothing of the sort here " * 400) and not searched
    assert rs._word("hm-box", "ssh hm-box true") and not rs._word("hm-box", "ssh hm-box.example true") and len(searched) == 2


def test_the_digest_folds_a_held_machines_changes_and_collapses_an_unchanged_paused_section(env):
    from ttp import coordinator as coord, heldwork, machine_ledger as ml
    alpha, beta = _hm_setup(env)
    ml.set_outage(_HM_BOX, "board repair", "alpha", "1h")
    for n in range(4):
        ml.add_change(_HM_BOX, f"setup {n} " + "w" * 200, "systemctl disable --now svc", by="alpha", expires="1h")
    its = heldwork.live_items(_HM_BOX)
    full, folded = heldwork.still_on_line(_HM_BOX, its), heldwork.still_on_line(_HM_BOX, its, own="alpha")
    assert "setup 3" in full and "setup 3" not in folded and "other projects: beta: 1 open tasks" in folded, folded
    assert f"4 open machine changes (`ttp machines change list {_HM_BOX}`)" in folded
    assert len(folded) < len(full) / 2
    gates = {}
    parts, seen = coord.digest_parts(alpha, gates, [], [])
    assert "setup 3" not in dict(parts)["paused"] and "open machine changes" in dict(parts)["paused"]
    again, _ = coord.digest_parts(alpha, gates, [], [], seen)
    assert dict(again)["paused"].count("\n") == 0 and "(as last turn)" in dict(again)["paused"]
    ml.clear_outage(_HM_BOX)


def test_an_outage_on_a_machine_with_many_items_still_notes_its_owner_within_the_limit(env, monkeypatch):
    """Many open tasks, machine changes and schedules on the machine: the owner's note gives a count of
    each kind and the commands that list them instead of every item, so it fits the note limit."""
    import argparse
    from ttp import machine_ledger as ml
    from ttp import schedule as sched
    from ttp import upstream as up
    from ttp.cli import _machine_outage
    alpha, beta = _hm_setup(env)   # beta owns the machine's first open task
    for n in range(40):
        tid = beta.db.add_task(f"soak run {n} of the long device sweep on the box", "", kind="work",
                               tier="standard", priority=3, budget_usd=1.0)
        beta.db.x("UPDATE tasks SET labels=? WHERE id=?", (json.dumps([f"exclusive:{_HM_BOX}"]), tid))
        ml.add_change(_HM_BOX, f"service unit {n} installed for the long device sweep",
                      f"systemctl disable --now sweep-{n}", by="beta", expires="1h")
    for n in range(5):
        sched.upsert(beta.db, f"watch-{n}", "command", "10m", payload={"command": f"check {_HM_BOX} part {n}"})
    inbox = pathlib.Path(up.path())
    before = inbox.read_text() if inbox.exists() else ""
    monkeypatch.setenv("TTP_PROJECT", str(alpha.base))   # the record is made from its own project
    _machine_outage(argparse.Namespace(alias=_HM_BOX, why="board repair", by="alpha", expires="1h",
                                       owner="", covers=None, json=False, clear=False))
    after = inbox.read_text() if inbox.exists() else ""
    new = [json.loads(ln) for ln in after[len(before):].strip().splitlines()] if len(after) > len(before) else []
    to_beta = [n["spec"] for n in new if n.get("to") == "beta"]
    assert len(to_beta) == 1, new
    spec = to_beta[0]
    assert len(spec) <= up.SPEC_CHARS and f"{_HM_BOX} has a known outage" in spec, spec
    assert "40 open machine changes" in spec and "5 schedules" in spec and "41 open tasks" in spec, spec
    assert f"`ttp machines change list {_HM_BOX}`" in spec and "`ttp task <project> list`" in spec and "`ttp schedules <project>`" in spec, spec


def test_a_test_run_inside_a_live_project_never_queues_into_its_outbox(env, monkeypatch, tmp_path):
    """Under the suite, here() keeps to the test roots: a run started in a live project's worktree
    records an outage's notes from the test project and leaves the live project's outbox alone."""
    import argparse
    from ttp.cli import _machine_outage
    from ttp import project, upstream as up
    alpha, beta = _hm_setup(env)
    live = _second_project(env, "live")   # stands for the live project the suite was started in
    outbox = live.state / up.OUTBOX_FILE
    outbox.write_text(json.dumps({"to": "other", "text": "queued earlier"}) + "\n")   # queued, not sent straight
    monkeypatch.chdir(live.root)
    assert project.here() and project.here().name == "live"
    monkeypatch.setenv(project.HERE_ROOTS_ENV, str(tmp_path / "tests-only"))   # the live project lies outside
    assert project.here() is None
    _machine_outage(argparse.Namespace(alias=_HM_BOX, why="board repair", by="alpha", expires="1h",
                                       owner="", covers=None, json=False, clear=False))
    assert len(outbox.read_text().splitlines()) == 1, outbox.read_text()
    assert any(n.get("to") == "beta" for n in map(json.loads, pathlib.Path(up.path()).read_text().splitlines()))


def test_machines_status_shows_the_machine_wide_hold_ttp_lock_enforces(env, capsys):
    """A machine-wide hold pauses the alias for `ttp lock`; `ttp machines status` lists it as a pause,
    plain and --json, with its id, who set it and why, though no project or shared pause names it."""
    from ttp import cli, fleethold, machines
    machines.add("hm-lent", tags="device")
    hold, _ = fleethold.set_hold("hm-lent", "lent to another team", "user", "user", {"until": time.time() + 3600})
    try:
        cli.main(["machines", "status", "hm-lent", "--json"])
        rec = json.loads(capsys.readouterr().out)[0]
        assert rec["pauses"] == [{"resource": "hm-lent", "project": "user", "reason": "lent to another team",
                                  "by": "user", "end": rec["pauses"][0]["end"], "fleet": hold["id"]}], rec
        cli.main(["machines", "status", "hm-lent"])
        out = capsys.readouterr().out
        assert f"paused: hm-lent machine-wide hold {hold['id']} set by user (lent to another team)" in out, out
        fleethold.lift("hm-lent", True, "test")
        hold, _ = fleethold.set_hold("hm-lent", "soak running", "coordinator", "alpha")
        cli.main(["machines", "status", "hm-lent"])
        out = capsys.readouterr().out
        assert f"paused: hm-lent machine-wide hold {hold['id']} set by coordinator of alpha (soak running)" in out, out
    finally:
        fleethold.lift("hm-lent", True, "test")
