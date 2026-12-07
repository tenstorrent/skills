# A daemon step never walks an agent's whole session tree: the run's own folder is looked in, and the search
# of every project folder (a session its working directory does not name) runs in the detached masking job.
# Run from tests/test_tt_project_runtime.py (see _include_cases there): helpers, fixtures and imports
# come from that file.
from __future__ import annotations

_SS_SID = "0123abcd-4567-89ef-0123-456789abcdef"


def _ss_walk_guard(monkeypatch, tmp_path):
    """Any glob or scan across a projects folder (or a sessions/ day tree) fails the test."""
    import os
    import pathlib
    real_glob, real_scandir = pathlib.Path.glob, os.scandir

    def glob(self, pattern, *a, **k):
        if pattern.startswith("*") and self.name in ("projects", "sessions", "chats"):
            raise AssertionError(f"walked every folder of {self}: {pattern}")
        return real_glob(self, pattern, *a, **k)

    def scandir(path="."):
        if str(path).endswith("projects"):
            raise AssertionError(f"scanned every project folder of {path}")
        return real_scandir(path)
    monkeypatch.setattr(pathlib.Path, "glob", glob)
    monkeypatch.setattr(os, "scandir", scandir)


def _ss_crowd(projects, n=3000):
    projects.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (projects / f"-crowd-{i}").mkdir()


def test_sessionscan_claude_looks_only_in_the_cwd_folder_of_each_config_dir(tmp_path, monkeypatch):
    from ttp.providers.claude import Claude
    own, daemon_dir = tmp_path / "own", tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(daemon_dir))
    for base in (own, daemon_dir):
        _ss_crowd(base / "projects")
    main = own / "projects" / "-w-x" / f"{_SS_SID}.jsonl"
    sub = own / "projects" / "-w-x" / _SS_SID / "subagents" / "agent-1.jsonl"
    for f in (main, sub):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("{}\n")
    moved = daemon_dir / "projects" / "-elsewhere" / "moved-1.jsonl"
    moved.parent.mkdir()
    moved.write_text("{}\n")
    _ss_walk_guard(monkeypatch, tmp_path)
    c, env = Claude(), {"CLAUDE_CONFIG_DIR": str(own)}
    assert c.session_saved(_SS_SID, "/w/x", env) and not c.session_saved(_SS_SID, "/w/y", env)
    assert not c.session_saved(_SS_SID, "", env) and not c.session_saved("moved-1", "/w/x", env)
    assert c.session_paths(_SS_SID, "/w/x", env) == [main, sub]
    assert c.session_paths("moved-1", "/w/x", env) == [] and c.session_paths(_SS_SID, "", env) == []
    # a path over 200 characters is cut and hashed: found by its start, never by a walk
    long_cwd = "/" + "d" * 230
    slug = "-" + "d" * 230
    hashed = own / "projects" / (slug[:200] + "-abc123") / f"{_SS_SID}.jsonl"
    hashed.parent.mkdir()
    hashed.write_text("{}\n")
    assert c.session_paths(_SS_SID, long_cwd, env) == [hashed] and c.session_saved(_SS_SID, long_cwd, env)


def test_sessionscan_wide_search_finds_a_moved_session_and_stops_at_its_deadline(tmp_path, monkeypatch):
    import time
    from ttp.providers.claude import Claude
    cfg = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    _ss_crowd(cfg / "projects", 50)
    main = cfg / "projects" / "-crowd-7" / f"{_SS_SID}.jsonl"
    sub = cfg / "projects" / "-crowd-7" / _SS_SID / "subagents" / "agent-1.jsonl"
    for f in (main, sub):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("{}\n")
    c = Claude()
    got, done = c.session_paths_wide(_SS_SID, {}, time.monotonic() + 60)
    assert done and sorted(got) == sorted([main, sub])
    assert c.session_paths_wide(_SS_SID, {}, time.monotonic() - 1)[1] is False
    assert c.session_paths_wide("../x", {}, time.monotonic() + 60) == ([], True)


def _ss_run(tmp_path, cfg, cwd="/w/x", provider="claude"):
    import json
    run = tmp_path / "runs" / "7"
    run.mkdir(parents=True)
    (run / "output.jsonl").write_text(json.dumps({"type": "system", "subtype": "init", "session_id": _SS_SID}) + "\n")
    (run / "run.json").write_text(json.dumps({"provider": provider, "cwd": cwd, "env": {"CLAUDE_CONFIG_DIR": str(cfg)}}))
    return run


def _ss_key():
    dash = "-" * 5
    body = "\n".join("QUJD" * 16 for _ in range(6))
    return f"{dash}BEGIN OPENSSH PRIVATE KEY{dash}\n{body}\n{dash}END OPENSSH PRIVATE KEY{dash}\n"


def test_sessionscan_a_step_scrubs_the_cwd_folder_and_leaves_a_moved_session_to_the_detached_job(tmp_path, monkeypatch):
    import json
    from ttp import project, redact
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "empty-home")
    cfg = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    _ss_crowd(cfg / "projects")
    run = _ss_run(tmp_path, cfg)
    key = _ss_key()
    here = cfg / "projects" / "-w-x" / f"{_SS_SID}.jsonl"
    sub = cfg / "projects" / "-w-x" / _SS_SID / "subagents" / "agent-1.jsonl"
    for f in (here, sub):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"c": key}) + "\n")
    _ss_walk_guard(monkeypatch, tmp_path)
    left: list = []
    assert redact.scrub_run(run, step=True, left=left) == 2
    assert redact.KEY_MASK in here.read_text() and redact.KEY_MASK in sub.read_text() and left == []
    assert not (run / redact.WIDE_MARK).exists()
    # the same run, its session in a folder its cwd does not name: the step marks it and leaves it
    here.unlink()
    moved = cfg / "projects" / "-crowd-9" / f"{_SS_SID}.jsonl"
    moved.write_text(json.dumps({"c": key}) + "\n")
    assert redact.scrub_run(run, step=True, left=left) == 0
    assert left == [run] and (run / redact.WIDE_MARK).read_text().strip() == "pending" and redact.KEY_MASK not in moved.read_text()
    left.clear()
    assert redact.scrub_run(run, step=True, left=left) == 0 and left == []   # marked once: not queued again


def test_sessionscan_the_detached_pass_searches_every_folder_and_marks_it_done_or_pending(tmp_path, monkeypatch):
    import json
    from ttp import project, redact
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "empty-home")
    cfg = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    _ss_crowd(cfg / "projects", 20)
    run = _ss_run(tmp_path, cfg)
    key = _ss_key()
    moved = cfg / "projects" / "-crowd-9" / f"{_SS_SID}.jsonl"
    moved.write_text(json.dumps({"c": key}) + "\n")
    (run / redact.WIDE_MARK).write_text("pending\n")
    monkeypatch.setattr(redact, "WIDE_SCRUB_S", -1.0)   # out of time at once: nothing masked, still pending
    assert redact.scrub_run(run) == 0 and redact.KEY_MASK not in moved.read_text()
    assert (run / redact.WIDE_MARK).read_text().strip() == "pending"
    monkeypatch.setattr(redact, "WIDE_SCRUB_S", 60.0)
    assert redact.scrub_run(run) == 1 and redact.KEY_MASK in moved.read_text()
    assert (run / redact.WIDE_MARK).read_text().strip() == "done"
    moved.write_text(json.dumps({"c": key}) + "\n")
    assert redact.scrub_run(run) == 0 and redact.KEY_MASK not in moved.read_text()   # done: not searched again


def test_sessionscan_pending_marks_are_resumed_after_a_restart(tmp_path, monkeypatch):
    import types
    from ttp import daemon, redact
    started = []
    monkeypatch.setattr(redact, "scrub_later", lambda paths, log: started.append((list(paths), log)) or 1)
    runs = {}
    for name, mark in (("pend", "pending\n"), ("done", "done\n"), ("none", None)):
        d = tmp_path / name
        d.mkdir()
        if mark:
            (d / redact.WIDE_MARK).write_text(mark)
        runs[name] = d
    rows = [{"id": i, "dir": str(d)} for i, d in enumerate(runs.values())] + [{"id": 9, "dir": str(tmp_path / "gone")}]
    asked = []
    stub = types.SimpleNamespace(
        p=types.SimpleNamespace(db=types.SimpleNamespace(q=lambda sql, args=(): asked.append(sql) or rows),
                                logs=tmp_path / "logs"),
        _run_dir=lambda r: daemon.Path(r["dir"]))
    (tmp_path / "logs").mkdir()
    daemon.Daemon._resume_scrubs(stub)
    assert asked and started == [([runs["pend"]], runs["pend"] / "scrub.log")]


def test_sessionscan_codex_looks_in_the_days_of_the_session_only(tmp_path, monkeypatch):
    import time
    from datetime import datetime, timezone
    from ttp.providers.codex import Codex
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "sessions" / "2026" / "01" / "01").mkdir(parents=True)
    for i in range(300):
        (home / "sessions" / "2026" / "01" / f"{i:02d}").mkdir(exist_ok=True)
    at = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    v7 = f"{int(at.timestamp() * 1000):012x}"
    v7 = f"{v7[:8]}-{v7[8:]}-7abc-8def-0123456789ab"
    day = home / "sessions" / "2026" / "11" / "20"
    day.mkdir(parents=True)
    rollout = day / f"rollout-2026-11-20T12-00-00-{v7}.jsonl"
    rollout.write_text("{}\n")
    today = time.strftime("%Y/%m/%d", time.gmtime())
    plain = home / "sessions" / today / f"rollout-x-{_SS_SID}.jsonl"
    plain.parent.mkdir(parents=True, exist_ok=True)
    plain.write_text("{}\n")
    old = home / "sessions" / "2026" / "01" / "01" / "rollout-x-aaaa-bbbb.jsonl"
    old.write_text("{}\n")
    _ss_walk_guard(monkeypatch, tmp_path)
    c = Codex()
    assert c.session_paths(v7, "", {}) == [rollout] and c.session_saved(v7, "/w", {})
    assert c.session_paths("x*", "", {}) == []
    monkeypatch.undo()
    monkeypatch.setenv("CODEX_HOME", str(home))
    assert c.session_paths(_SS_SID, "", {}) == [plain]   # no time in the id: every day folder
    assert c.session_paths("aaaa-bbbb", "", {}) == [old]
    got, done = c.session_paths_wide(_SS_SID, {}, time.monotonic() + 60)
    assert done and sorted(got) == sorted([main, sub])
    assert c.session_paths_wide(_SS_SID, {}, time.monotonic() - 1)[1] is False
    assert c.session_paths_wide("../x", {}, time.monotonic() + 60) == ([], True)


def _ss_run(tmp_path, cfg, cwd="/w/x", provider="claude"):
    import json
    run = tmp_path / "runs" / "7"
    run.mkdir(parents=True)
    (run / "output.jsonl").write_text(json.dumps({"type": "system", "subtype": "init", "session_id": _SS_SID}) + "\n")
    (run / "run.json").write_text(json.dumps({"provider": provider, "cwd": cwd, "env": {"CLAUDE_CONFIG_DIR": str(cfg)}}))
    return run


def _ss_key():
    dash = "-" * 5
    body = "\n".join("QUJD" * 16 for _ in range(6))
    return f"{dash}BEGIN OPENSSH PRIVATE KEY{dash}\n{body}\n{dash}END OPENSSH PRIVATE KEY{dash}\n"


def test_sessionscan_a_step_scrubs_the_cwd_folder_and_leaves_a_moved_session_to_the_detached_job(tmp_path, monkeypatch):
    import json
    from ttp import project, redact
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "empty-home")
    cfg = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    _ss_crowd(cfg / "projects")
    run = _ss_run(tmp_path, cfg)
    key = _ss_key()
    here = cfg / "projects" / "-w-x" / f"{_SS_SID}.jsonl"
    sub = cfg / "projects" / "-w-x" / _SS_SID / "subagents" / "agent-1.jsonl"
    for f in (here, sub):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"c": key}) + "\n")
    _ss_walk_guard(monkeypatch, tmp_path)
    left: list = []
    assert redact.scrub_run(run, step=True, left=left) == 2
    assert redact.KEY_MASK in here.read_text() and redact.KEY_MASK in sub.read_text() and left == []
    assert not (run / redact.WIDE_MARK).exists()
    # the same run, its session in a folder its cwd does not name: the step marks it and leaves it
    here.unlink()
    moved = cfg / "projects" / "-crowd-9" / f"{_SS_SID}.jsonl"
    moved.write_text(json.dumps({"c": key}) + "\n")
    assert redact.scrub_run(run, step=True, left=left) == 0
    assert left == [run] and (run / redact.WIDE_MARK).read_text().strip() == "pending" and redact.KEY_MASK not in moved.read_text()
    left.clear()
    assert redact.scrub_run(run, step=True, left=left) == 0 and left == []   # marked once: not queued again


def test_sessionscan_the_detached_pass_searches_every_folder_and_marks_it_done_or_pending(tmp_path, monkeypatch):
    import json
    from ttp import project, redact
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "empty-home")
    cfg = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    _ss_crowd(cfg / "projects", 20)
    run = _ss_run(tmp_path, cfg)
    key = _ss_key()
    moved = cfg / "projects" / "-crowd-9" / f"{_SS_SID}.jsonl"
    moved.write_text(json.dumps({"c": key}) + "\n")
    (run / redact.WIDE_MARK).write_text("pending\n")
    monkeypatch.setattr(redact, "WIDE_SCRUB_S", -1.0)   # out of time at once: nothing masked, still pending
    assert redact.scrub_run(run) == 0 and redact.KEY_MASK not in moved.read_text()
    assert (run / redact.WIDE_MARK).read_text().strip() == "pending"
    monkeypatch.setattr(redact, "WIDE_SCRUB_S", 60.0)
    assert redact.scrub_run(run) == 1 and redact.KEY_MASK in moved.read_text()
    assert (run / redact.WIDE_MARK).read_text().strip() == "done"
    moved.write_text(json.dumps({"c": key}) + "\n")
    assert redact.scrub_run(run) == 0 and redact.KEY_MASK not in moved.read_text()   # done: not searched again


def test_sessionscan_pending_marks_are_resumed_after_a_restart(tmp_path, monkeypatch):
    import types
    from ttp import daemon, redact
    started = []
    monkeypatch.setattr(redact, "scrub_later", lambda paths, log: started.append((list(paths), log)) or 1)
    runs = {}
    for name, mark in (("pend", "pending\n"), ("done", "done\n"), ("none", None)):
        d = tmp_path / name
        d.mkdir()
        if mark:
            (d / redact.WIDE_MARK).write_text(mark)
        runs[name] = d
    rows = [{"id": i, "dir": str(d)} for i, d in enumerate(runs.values())] + [{"id": 9, "dir": str(tmp_path / "gone")}]
    asked = []
    stub = types.SimpleNamespace(
        p=types.SimpleNamespace(db=types.SimpleNamespace(q=lambda sql, args=(): asked.append(sql) or rows),
                                logs=tmp_path / "logs"),
        _run_dir=lambda r: daemon.Path(r["dir"]))
    (tmp_path / "logs").mkdir()
    daemon.Daemon._resume_scrubs(stub)
    assert asked and started == [([runs["pend"]], runs["pend"] / "scrub.log")]


def test_sessionscan_codex_looks_in_the_days_of_the_session_only(tmp_path, monkeypatch):
    import time
    from datetime import datetime, timezone
    from ttp.providers.codex import Codex
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    (home / "sessions" / "2026" / "01" / "01").mkdir(parents=True)
    for i in range(300):
        (home / "sessions" / "2026" / "01" / f"{i:02d}").mkdir(exist_ok=True)
    at = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    v7 = f"{int(at.timestamp() * 1000):012x}"
    v7 = f"{v7[:8]}-{v7[8:]}-7abc-8def-0123456789ab"
    day = home / "sessions" / "2026" / "11" / "20"
    day.mkdir(parents=True)
    rollout = day / f"rollout-2026-11-20T12-00-00-{v7}.jsonl"
    rollout.write_text("{}\n")
    today = time.strftime("%Y/%m/%d", time.gmtime())
    plain = home / "sessions" / today / f"rollout-x-{_SS_SID}.jsonl"
    plain.parent.mkdir(parents=True, exist_ok=True)
    plain.write_text("{}\n")
    old = home / "sessions" / "2026" / "01" / "01" / "rollout-x-aaaa-bbbb.jsonl"
    old.write_text("{}\n")
    _ss_walk_guard(monkeypatch, tmp_path)
    c = Codex()
    assert c.session_paths(v7, "", {}) == [rollout] and c.session_saved(v7, "/w", {})
    assert c.session_paths(_SS_SID, "", {}) == [plain]   # no time in the id: every day folder
    assert c.session_paths("x*", "", {}) == []
    assert c.session_paths("aaaa-bbbb", "", {}) == [] and not c.session_saved("aaaa-bbbb", "/w", {})
    monkeypatch.undo()
    monkeypatch.setenv("CODEX_HOME", str(home))
    got, done = c.session_paths_wide("aaaa-bbbb", {}, time.monotonic() + 60)
    assert got == [old] and done


def test_sessionscan_cursor_checks_the_cwds_own_chat_folder_only(tmp_path, monkeypatch):
    import hashlib
    import os
    from ttp.providers.cursor import Cursor
    cfg = tmp_path / "cursor"
    own = hashlib.md5(os.path.abspath("/w/x").encode()).hexdigest()
    (cfg / "chats" / own / "s-1").mkdir(parents=True)
    (cfg / "chats" / own / "s-1" / "store.db").write_text("")
    other = cfg / "chats" / ("f" * 32) / "s-2"
    other.mkdir(parents=True)
    (other / "store.db").write_text("")
    _ss_walk_guard(monkeypatch, tmp_path)
    c, env = Cursor(), {"CURSOR_CONFIG_DIR": str(cfg)}
    assert c.session_saved("s-1", "/w/x", env) and not c.session_saved("s-1", "/w/y", env)
    assert not c.session_saved("s-2", "/w/x", env) and not c.session_saved("s-1", "", env)
