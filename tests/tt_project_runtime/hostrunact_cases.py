# Tests of the coordinator's `host_run` action (hostrun.submit and collect), run by tests/test_tt_project_runtime.py
# in its namespace (see _include_cases there). The daemon is stood in for by hostrun.serve; commands are this
# interpreter or stubs on PATH, never a real device, power or sudo tool.
from __future__ import annotations


def _hra_serve(p, rid, timeout_s=30):
    from ttp import hostrun
    q, end = p.state / hostrun.QUEUE, time.monotonic() + timeout_s
    while time.monotonic() < end:
        hostrun.serve(p, wait=True)
        if (q / f"{rid}.out.json").exists() and not (q / f"{rid}.running").exists():
            return
        time.sleep(0.05)


def _hra_rids(p):
    from ttp import hostrun
    return list(p.db.kv(hostrun.PENDING_KV, {}))


def test_host_run_action_runs_an_allowed_entry_logs_it_by_the_coordinator_and_the_receipt_reaches_the_digest(env, monkeypatch):
    from ttp import coordinator as coord, hostrun
    cmd = [sys.executable, "-c", "import sys; print('freed 7'); sys.exit(0)"]
    p = _hostrun_setup(env, monkeypatch, [shlex.join(cmd)], by="coordinator")
    assert coord.apply(p, [{"type": "host_run", "argv": cmd}], turn=41) == []
    rid, = _hra_rids(p)
    _hra_serve(p, rid)
    assert hostrun.collect(p) == 1
    line = json.loads((p.state / hostrun.LOG).read_text().splitlines()[-1])
    assert line["by"] == "coordinator" and line["turn"] == 41 and line["rid"] == rid and line["rc"] == 0
    ev = p.db.one("SELECT id, text, status FROM events WHERE kind='host_run_done'")
    assert ev["status"] == "queued" and "exit 0" in ev["text"] and "freed 7" in ev["text"]
    assert "freed 7" in coord.digest(p, {}, [ev["id"]], [])
    assert hostrun.collect(p) == 0 and not p.db.kv(hostrun.PENDING_KV, {})


def test_host_run_action_refuses_an_unlisted_command_and_runs_nothing(env, monkeypatch, tmp_path):
    from ttp import coordinator as coord, hostrun
    marker = tmp_path / "ran"
    p = _hostrun_setup(env, monkeypatch, ["true"], by="coordinator")
    out = coord.apply(p, [{"type": "host_run", "argv": ["touch", str(marker)]}], turn=1)
    assert any("not allowed by config runner.host_commands" in n and "touch" in n for n in out), out
    assert not list((p.state / hostrun.QUEUE).glob("*.json")) and not marker.exists()
    assert not p.db.kv(hostrun.PENDING_KV, {})
    p2 = _hostrun_setup(env, monkeypatch, [], by="coordinator")   # an empty list allows nothing
    assert coord.apply(p2, [{"type": "host_run", "argv": "true"}], turn=2)


def test_host_run_action_follows_the_prefix_and_exact_rules_and_splits_a_string_argv(env, monkeypatch, tmp_path):
    from ttp import coordinator as coord, hostrun
    stub = tmp_path / "bin" / "stubtool"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\necho \"stub $*\"\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    p = _hostrun_setup(env, monkeypatch, ["stubtool --list", {"cmd": "stubtool --once", "exact": True}], by="coordinator")
    out = coord.apply(p, [{"type": "host_run", "argv": "stubtool --list extra words"},   # a prefix entry takes more words
                            {"type": "host_run", "argv": ["stubtool", "--once", "more"]},   # an exact one takes none
                            {"type": "host_run", "argv": ["stubtool", "--other"]}], turn=3)
    assert len(out) == 2 and all("not allowed" in n for n in out), out
    rid, = _hra_rids(p)
    _hra_serve(p, rid)
    hostrun.collect(p)
    assert "stub --list extra words" in p.db.one("SELECT text FROM events WHERE kind='host_run_done'")["text"]


def test_host_run_action_applied_twice_queues_one_request(env, monkeypatch):
    from ttp import coordinator as coord, hostrun
    cmd = [sys.executable, "-c", "print(1)"]
    p = _hostrun_setup(env, monkeypatch, [shlex.join(cmd)], by="coordinator")
    a = [{"type": "host_run", "argv": cmd}]
    assert coord.apply(p, a, turn=9) == [] and coord.apply(p, a, turn=9) == []
    assert len(_hra_rids(p)) == 1
    assert len(list((p.state / hostrun.QUEUE).glob("*.json"))) == 1


def test_host_run_receipt_says_lost_when_a_request_left_no_answer(env, monkeypatch):
    from ttp import coordinator as coord, hostrun
    cmd = [sys.executable, "-c", "print(1)"]
    p = _hostrun_setup(env, monkeypatch, [shlex.join(cmd)], by="coordinator")
    assert coord.apply(p, [{"type": "host_run", "argv": cmd}], turn=5) == []
    rid, = _hra_rids(p)
    assert hostrun.collect(p) == 0   # queued and recent: still waiting
    (p.state / hostrun.QUEUE / f"{rid}.json").unlink()
    pending = p.db.kv(hostrun.PENDING_KV, {})
    pending[rid]["ts"] -= hostrun.QUEUE_WAIT_S + 5
    p.db.set_kv(hostrun.PENDING_KV, pending)
    assert hostrun.collect(p) == 1
    ev = p.db.one("SELECT text FROM events WHERE kind='host_run_done'")
    assert f"exit {hostrun.UNKNOWN}" in ev["text"] and "lost" in ev["text"]
    assert not p.db.kv(hostrun.PENDING_KV, {})


def test_host_run_remove_entry_drops_only_the_exact_entry_as_a_coordinator_config_write(env, monkeypatch):
    from ttp import configwho, coordinator as coord, hostrun
    cmd = [sys.executable, "-c", "print('gone')"]
    other = f"{shlex.join(cmd)} --other"   # the same words with more: a different entry
    p = _hostrun_setup(env, monkeypatch, [shlex.join(cmd), {"cmd": other, "timeout_s": 30}, "keepme now"],
                       by="coordinator")
    assert coord.apply(p, [{"type": "host_run", "argv": cmd, "remove_entry": True}], turn=5) == []
    _hra_serve(p, _hra_rids(p)[0])
    hostrun.collect(p)
    assert p.config()["runner"]["host_commands"] == [{"cmd": other, "timeout_s": 30}, "keepme now"]
    assert configwho.lookup(p.db, hostrun.KEY, p.raw_config())["by"] == "coordinator"
    assert "its entry was removed" in p.db.one("SELECT text FROM events WHERE kind='host_run_done'")["text"]
    # Run again with the entry already gone: refused, nothing removed.
    assert coord.apply(p, [{"type": "host_run", "argv": cmd, "remove_entry": True}], turn=6)
    assert len(p.config()["runner"]["host_commands"]) == 2


def test_host_run_detach_returns_at_once_and_one_receipt_follows_the_end(env, monkeypatch, tmp_path):
    from ttp import coordinator as coord, hostrun
    gate = tmp_path / "go"
    cmd = [sys.executable, "-c", f"import os, time\nwhile not os.path.exists({str(gate)!r}): time.sleep(0.05)\nprint('late')"]
    p = _hostrun_setup(env, monkeypatch, [{"cmd": shlex.join(cmd), "timeout_s": 900}], by="coordinator")
    assert coord.apply(p, [{"type": "host_run", "argv": cmd, "detach": True}], turn=7) == []
    rid, = _hra_rids(p)
    q = p.state / hostrun.QUEUE
    end = time.monotonic() + 30
    while "pid" not in (json.loads((q / f"{rid}.running").read_text()) if (q / f"{rid}.running").exists() else {}) \
            and time.monotonic() < end:
        hostrun.serve(p)
        time.sleep(0.05)
    assert hostrun.collect(p) == 0 and hostrun.status(p, rid) == 1   # still running: no receipt yet
    gate.write_text("")
    end = time.monotonic() + 60
    while (not (q / f"{rid}.rc").exists() or (q / f"{rid}.running").exists()) and time.monotonic() < end:
        time.sleep(0.05)
    assert hostrun.status(p, rid) == 0 and hostrun.collect(p) == 1
    assert "late" in p.db.one("SELECT text FROM events WHERE kind='host_run_done'")["text"]
    assert hostrun.collect(p) == 0


def test_host_run_action_is_in_the_schema_and_stays_out_of_the_light_lane():
    from ttp import coordinator as coord, coordroute
    assert "host_run" in coord.ACTION_TYPES and "host_run" not in coordroute.ALLOWED
    props = coord.ACTIONS_SCHEMA["properties"]["actions"]["items"]["properties"]
    assert {"argv", "detach", "remove_entry"} <= set(props)


def test_host_run_remove_entry_leaves_a_list_the_user_set_alone_and_says_so(env, monkeypatch):
    from ttp import coordinator as coord, hostrun
    cmd = [sys.executable, "-c", "print('ok')"]
    p = _hostrun_setup(env, monkeypatch, [shlex.join(cmd)], by="user")
    assert coord.apply(p, [{"type": "host_run", "argv": cmd, "remove_entry": True}], turn=8) == []
    _hra_serve(p, _hra_rids(p)[0])
    assert hostrun.collect(p) == 1   # the receipt is filed all the same
    assert "not removed" in p.db.one("SELECT text FROM events WHERE kind='host_run_done'")["text"]
    assert p.config()["runner"]["host_commands"] == [shlex.join(cmd)]
