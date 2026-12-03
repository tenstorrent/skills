# Runwatch tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace (see
# _include_cases there): helpers, fixtures and imports come from that file. Add new tests of the live
# run record (runwatch.py, provider `activity`, `ttp runs live`) here.
from __future__ import annotations


def _rw_line(obj) -> str:
    return json.dumps(obj) + "\n"


def _rw_claude_call(cid, name, **inp):
    return _rw_line({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": cid, "name": name,
                                                                    "input": inp}]}})


def _rw_claude_result(cid, error=False):
    return _rw_line({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid,
                                                               "is_error": error, "content": "x"}]}})


def _rw_codex(ev, iid, **item):
    return _rw_line({"type": ev, "item": {"id": iid, **item}})


def _rw_repo(tmp_path) -> pathlib.Path:
    """A worktree on a branch off main with one commit and one file written only by the shell."""
    wt = tmp_path / "wt"
    wt.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(wt), *a], check=True, capture_output=True)   # noqa: E731
    git("init", "-q", "-b", "main")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    git("checkout", "-q", "-b", "work")
    (wt / "committed.py").write_text("x = 1\n")
    git("add", "committed.py")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "work")
    subprocess.run(f"cat > {wt}/heredoc.py <<'EOF'\ny = 2\nEOF", shell=True, check=True)
    return wt


def _rw_run(p, provider, run_dir, cwd=None, role="worker", budget=4.0, cost=1.0, spec=None):
    t = p.db.add_task("watched work", "s", kind="code")
    p.db.x("UPDATE tasks SET budget_usd=?, attempts=2 WHERE id=?", (budget, t))
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({"cwd": str(cwd or ""), "timeout_s": 3600, **(spec or {})}))
    rid = p.db.x("INSERT INTO runs(task,role,provider,started,status,dir,cost_usd) VALUES(?,?,?,?,?,?,?)",
                 (t, role, provider, time.time() - 600, "running", str(run_dir), cost))
    return t, rid


def test_claude_activity_reads_whole_lines_from_an_offset_and_marks_failed_results(tmp_path):
    from ttp.providers.claude import Claude
    out = tmp_path / "output.jsonl"
    text = (_rw_line({"type": "system", "subtype": "init"}) + _rw_claude_call("a", "Bash", command="make " + "x" * 200)
            + _rw_claude_result("a", error=True) + _rw_claude_call("b", "Edit", file_path="/w/f.py", old_string="q"))
    partial = _rw_claude_result("b")
    out.write_text(text + partial[:20])
    events, off = Claude().activity(out, 0)
    assert [(e["kind"], e["id"], e["tool"], e["is_error"]) for e in events] == [
        ("call", "a", "Bash", None), ("result", "a", "", True), ("call", "b", "Edit", None)]
    assert events[0]["input_head"] == ("make " + "x" * 200)[:80] and events[2]["input_head"] == "/w/f.py"
    assert off == len(text.encode()), "a line still being written is left for the next read"
    out.write_text(text + partial)
    events, off2 = Claude().activity(out, off)
    assert [(e["kind"], e["id"], e["is_error"]) for e in events] == [("result", "b", False)]
    assert off2 == out.stat().st_size and Claude().activity(out, off2) == ([], off2)
    assert Claude().activity(tmp_path / "gone.jsonl", 0) == ([], 0)


def test_codex_activity_reads_items_and_counts_a_non_zero_exit_as_failed(tmp_path):
    from ttp.providers.codex import Codex
    out = tmp_path / "output.jsonl"
    out.write_text(_rw_line({"type": "thread.started", "thread_id": "t"})
                   + _rw_codex("item.started", "i1", type="command_execution", command="bash -lc 'pytest -q'",
                               status="in_progress")
                   + _rw_codex("item.completed", "i1", type="command_execution", command="bash -lc 'pytest -q'",
                               exit_code=1, status="failed")
                   + _rw_codex("item.completed", "i2", type="agent_message", text="hi")
                   + _rw_codex("item.completed", "i3", item_type="file_change",
                               changes=[{"path": "/w/a.py", "kind": "update"}], status="completed"))
    events, off = Codex().activity(out, 0)
    assert [(e["kind"], e["id"], e["tool"], e["is_error"]) for e in events] == [
        ("call", "i1", "command_execution", None), ("result", "i1", "command_execution", True),
        ("result", "i3", "file_change", False)]
    assert events[2]["input_head"] == "/w/a.py" and off == out.stat().st_size


def test_runwatch_records_a_claude_run_live_incrementally_with_git_files_checks_and_steer(env, tmp_path):
    from ttp import runwatch
    p = make(env)
    p.set_config("delivery.base_ref", "main")
    wt = _rw_repo(tmp_path)
    run_dir = p.runs / "rw1"
    t, rid = _rw_run(p, "claude", run_dir, cwd=wt)
    out = run_dir / "output.jsonl"
    out.write_text(_rw_claude_call("a", "Bash", command="pytest -q") + _rw_claude_result("a", error=True)
                   + _rw_claude_call("b", "Bash", command="cat > heredoc.py <<'EOF'"))
    (run_dir / "progress.md").write_text("10:00:00 PST building the parser\n10:05:00 PST checks: queued\n")
    (run_dir / "steer.md").write_text("\n## Update Thu 10:06 PST\nstop and commit\n")
    now = time.time()
    e = runwatch.tick(p, now)["runs"][str(rid)]
    assert e["task"] == t and e["attempt"] == 2 and e["role"] == "worker"
    assert e["note"].endswith("building the parser") and e["checks"].endswith("checks: queued")
    assert e["last_tool"]["tool"] == "Bash" and not e["last_tool"]["done"] and e["pending_s"] == 0
    assert e["failed_last_20"] == 1 and e["offset"] == out.stat().st_size
    assert e["files"] == ["committed.py", "heredoc.py"], "a shell-only edit is found through git"
    assert e["spend"] == {"run_usd": 1.0, "task_usd": 1.0, "budget_usd": 4.0, "share": 0.25}
    assert e["wall"]["limit_s"] == 3600 and 0.15 < e["wall"]["share"] < 0.2
    assert e["steer"]["last"].startswith("Update") and e["steer"]["read"] is False
    assert "stop and commit" in e["steer"]["text"]
    assert "running" in runwatch.doing(e) and "cat > heredoc.py" in runwatch.doing(e)
    # Next tick: only the new bytes are read; the pending call ends; the steer update was read.
    out.write_text(out.read_text() + _rw_claude_result("b"))
    (run_dir / "steer.offset").write_text(str((run_dir / "steer.md").stat().st_size))
    (wt / "later.py").write_text("z = 3\n")
    e2 = runwatch.tick(p, now + 90)["runs"][str(rid)]
    assert e2["last_tool"]["done"] and e2["pending_s"] is None and e2["failed_last_20"] == 1
    assert [c["id"] for c in e2["recent"]] == ["a", "b"] and e2["offset"] == out.stat().st_size
    assert e2["steer"]["read"] is True
    assert e2["files"] == ["committed.py", "heredoc.py"], "cached by HEAD and the index mtime within the TTL"
    e3 = runwatch.tick(p, now + 90 + runwatch.GIT_TTL_S)["runs"][str(rid)]
    assert "later.py" in e3["files"] and e3["files_n"] == 3
    # A run that ended leaves the record.
    p.db.x("UPDATE runs SET status='ok' WHERE id=?", (rid,))
    assert runwatch.tick(p)["runs"] == {} and runwatch.load(p)["runs"] == {}


def test_runwatch_records_a_codex_run_and_leaves_its_steer_read_state_unknown(env, tmp_path):
    from ttp import runwatch
    p = make(env)
    run_dir = p.runs / "rw2"
    _, rid = _rw_run(p, "codex", run_dir)
    (run_dir / "output.jsonl").write_text(
        _rw_codex("item.started", "i1", type="command_execution", command="make", status="in_progress")
        + _rw_codex("item.completed", "i1", type="command_execution", command="make", exit_code=2))
    (run_dir / "steer.md").write_text("\n## Update Thu 10:06 PST\nnew order\n")
    e = runwatch.tick(p)["runs"][str(rid)]
    assert e["failed_last_20"] == 1 and e["last_tool"]["is_error"] and "(failed)" in runwatch.doing(e)
    assert e["steer"]["read"] is None, "Codex has no update hook: it reads steer.md itself"
    assert e["files"] == [] and e["note"] == ""
    # A broken line and a result whose call came before the record started: counted, never the last call.
    with open(run_dir / "output.jsonl", "a") as f:
        f.write('{"type": "item.completed", "item": {"type": "command_execution" BROKEN\n')
        f.write(_rw_codex("item.started", "i2", type="command_execution", command="ls", status="in_progress"))
    e = runwatch.tick(p)["runs"][str(rid)]
    assert e["last_tool"]["id"] == "i2" and not e["last_tool"]["done"] and e["failed_last_20"] == 1


def test_runwatch_steer_read_state_is_per_run_not_per_provider_class(env, tmp_path):
    """A Codex or Cursor run whose hook ran (HOOKED_FILE) shows read/unread from steer.offset like
    Claude; one whose hook never ran shows read once `ttp note` or `ttp steer` moved the offset to the
    end (hook.mark_seen), else unknown, since it may read steer.md itself."""
    from ttp import hook, runwatch
    p = make(env)
    dirs, rids = {}, {}
    for prov in ("codex", "cursor"):
        for hooked in (True, False):
            key = (prov, hooked)
            dirs[key] = p.runs / f"rw-{prov}-{'h' if hooked else 'u'}"
            _, rids[key] = _rw_run(p, prov, dirs[key])
            (dirs[key] / "steer.md").write_text("\n## Update Thu 10:06 PST\nnew order\n")
            if hooked:
                hook.mark_hooked(dirs[key])

    def read():
        runs = runwatch.tick(p)["runs"]
        return {k: runs[str(rid)]["steer"]["read"] for k, rid in rids.items()}

    for (prov, hooked), state in read().items():
        assert state is (False if hooked else None), f"{prov} hooked={hooked}: unread update showed {state}"
    for d in dirs.values():
        hook.mark_seen(d, (d / "steer.md").stat().st_size)
    for (prov, hooked), state in read().items():
        assert state is True, f"{prov} hooked={hooked}: an update handed over showed {state}"
    # A newer update past the offset: hooked shows unread, unhooked unknown again.
    for d in dirs.values():
        with open(d / "steer.md", "a") as f:
            f.write("\n## Update Thu 10:20 PST\nanother order\n")
    for (prov, hooked), state in read().items():
        assert state is (False if hooked else None), f"{prov} hooked={hooked}: newer update showed {state}"


def test_missed_update_counts_a_codex_or_cursor_run_whose_hook_ran_as_hooked(env, tmp_path):
    """_missed_update: a hooked run's unread update is missed even if result.json came later; an
    unhooked run's is missed only when steer.md changed after its result.json. Codex and Cursor go by
    the run's hook marker, Claude by its provider; a chat (mini-swe-agent) run has none even though
    its class inherits Claude's steer_hook flag."""
    import os
    from ttp import hook
    from ttp.daemon import Daemon
    p = make(env)
    d = Daemon(p.base)
    tid = p.db.add_task("steered", "first spec", kind="code")
    task = p.db.task(tid)

    def run(name, provider, hooked):
        rd = tmp_path / name
        rd.mkdir()
        (rd / "steer.md").write_text("\n## Update Thu 10:06 PST\nnew order\n")
        (rd / "result.json").write_text("{}")
        t = time.time()
        os.utime(rd / "steer.md", (t - 60, t - 60))   # the update came before the hand-off
        if hooked:
            hook.mark_hooked(rd)
        return rd, {"provider": provider, "note": json.dumps({"spec_sha": "older"})}

    for prov in ("codex", "cursor"):
        h_dir, h = run(f"{prov}-h", prov, True)
        u_dir, u = run(f"{prov}-u", prov, False)
        assert d._missed_update(h, task, h_dir)["text"].endswith("new order"), \
            f"a hooked {prov} run was treated as unhooked"
        assert d._missed_update(u, task, u_dir) is None, f"an unhooked {prov} run may have read steer.md itself"
        later = (u_dir / "result.json").stat().st_mtime + 60
        os.utime(u_dir / "steer.md", (later, later))   # an update after the hand-off is surely unread
        assert d._missed_update(u, task, u_dir)["text"].endswith("new order")
        hook.mark_seen(h_dir, (h_dir / "steer.md").stat().st_size)
        assert d._missed_update(h, task, h_dir) is None, f"a hooked {prov} run's read update counted as missed"
    cl_dir, cl = run("cl", "claude", False)
    assert d._missed_update(cl, task, cl_dir)["text"].endswith("new order"), "Claude changed"
    # A chat (mini-swe-agent) run: unhooked despite the steer_hook flag Chat inherits from Claude.
    m_dir, m = run("chat-mini", "chat", False)
    (m_dir / "run.json").write_text(json.dumps({"harness": {"kind": "mini-swe-agent", "version": "2.4.6"}}))
    assert d._missed_update(m, task, m_dir) is None, \
        "a mini-swe-agent run may have read steer.md itself: not missed while result.json is newer"
    later = (m_dir / "result.json").stat().st_mtime + 60
    os.utime(m_dir / "steer.md", (later, later))   # an update after the hand-off is surely unread
    assert d._missed_update(m, task, m_dir)["text"].endswith("new order")
    # Its command layer hands updates over (glmenv.with_update, which marks the run): read up to steer.offset,
    # so an unread update older than its hand-off is missed too.
    earlier = (m_dir / "result.json").stat().st_mtime - 60
    os.utime(m_dir / "steer.md", (earlier, earlier))
    hook.mark_hooked(m_dir)
    assert d._missed_update(m, task, m_dir)["text"].endswith("new order"), "a hooked mini run read as unhooked"
    hook.mark_seen(m_dir, (m_dir / "steer.md").stat().st_size)
    assert d._missed_update(m, task, m_dir) is None, "a hooked mini run's read update counted as missed"


def _drift_note_setup(env, tmp_path, update, role=None, phase=None):
    """A code task whose run ends done while `update` sits unread in its steer.md, and the task's
    spec moved on after the run started (so the run's spec_sha is stale): the state a finish with an
    unread update is judged on."""
    from ttp.daemon import Daemon
    from ttp.prompts import spec_digest
    from ttp.providers.base import RunUsage as Usage
    from ttp import carry, worktree
    p = make(env)
    d = Daemon(p.base)
    tid = p.db.add_task("land the fix", "Land the fix.", kind="code", tier="standard", origin="coordinator")
    p.db.update_task(tid, status="running")
    path, branch = worktree.ensure(p, p.db.task(tid))   # the change its review reads
    (path / "fix.py").write_text("fixed\n")
    _git_out(path, "add", ".")
    _git_out(path, *_IDENT, "commit", "-qm", "the fix")
    p.db.update_task(tid, branch=branch)
    started = spec_digest(p.db.task(tid))
    p.db.update_task(tid, spec="Land the fix. Cover the edge case too.")
    run_dir = tmp_path / f"drift-finish-{tid}"
    run_dir.mkdir()
    (run_dir / "result.json").write_text(json.dumps({"status": "done", "summary": "landed"}))
    (run_dir / "steer.md").write_text(update)
    if phase:
        carry.advance(p.db, tid, phase)
    d._finish_worker({"task": tid, "provider": "claude", "note": json.dumps({"spec_sha": started}),
                      **({"role": role} if role else {})}, Usage(cost_usd=1.0), "ok", run_dir)
    return p, tid


def test_a_done_run_whose_only_unread_update_is_a_drift_note_is_accepted(env, tmp_path):
    """A drift note is the harness's own model-free health check, never an instruction from the
    coordinator or the user: a run that ends done with one unread is accepted as if nothing was
    unread, not requeued to redo finished work."""
    update = ("\n## Update Thu 12:45 PST (turn drift-7-quiet)\nDrift check (harness, model-free), "
              "quiet: no tool call, note or commit for 16 min. Fix the cause, or say with `ttp note` "
              "why this is right.\n")
    p, tid = _drift_note_setup(env, tmp_path, update)
    t = p.db.task(tid)
    assert t["status"] == "done", (t["status"], "the drift note must not send the finished run back")
    assert p.db.one("SELECT id FROM tasks WHERE kind='review' AND labels LIKE ?", (f"%auto_review:{tid}%",)), \
        "its review is queued"


def test_a_done_run_with_an_unread_real_spec_update_is_sent_back(env, tmp_path):
    """A real unread update still sends the run back, alone or beside a drift note: only a stretch
    that is nothing but drift notes is accepted."""
    updates = ("\n## Update Thu 12:45 PST\nAdd the leak scan to the checks before you hand off.\n",
               "\n## Update Thu 12:45 PST (turn drift-9-quiet)\nDrift check (harness, model-free), quiet: "
               "no tool call, note or commit for 16 min.\n"
               "\n## Update Thu 12:46 PST\nAdd the leak scan to the checks before you hand off.\n")
    for update in updates:
        p, tid = _drift_note_setup(env, tmp_path, update)
        t = p.db.task(tid)
        assert t["status"] == "queued" and "reached your last run" in str(t["result"]), (update[:40], t["result"])


def test_an_inline_review_or_fix_run_with_an_unread_spec_update_is_sent_back(env, tmp_path):
    """The carry cells rule changes a review or fix hand-off on the way in, never whether an unread
    update sends it back."""
    from ttp import carry
    update = "\n## Update Thu 12:45 PST\nAdd the leak scan to the checks before you hand off.\n"
    for role, phase in ((carry.ROLE, None), (None, carry.FIX)):
        p, tid = _drift_note_setup(env, tmp_path, update, role=role, phase=phase)
        t = p.db.task(tid)
        assert t["status"] == "queued" and "reached your last run" in str(t["result"]), (role, phase, t["result"])


def test_runwatch_keeps_the_last_call_when_a_result_arrives_for_a_call_it_never_saw(env, tmp_path):
    from ttp import runwatch
    p = make(env)
    run_dir = p.runs / "rw8"
    _, rid = _rw_run(p, "claude", run_dir)
    out = run_dir / "output.jsonl"
    out.write_text(_rw_claude_call("a", "Read", file_path="/w/x.py"))
    runwatch.tick(p)
    out.write_text(out.read_text() + _rw_claude_result("zz", error=True))
    e = runwatch.tick(p)["runs"][str(rid)]
    assert e["last_tool"]["id"] == "a" and e["failed_last_20"] == 1
    out.write_text(_rw_claude_call("n", "Grep", pattern="def"))   # a shorter stream: a restarted run
    e = runwatch.tick(p)["runs"][str(rid)]
    assert e["last_tool"]["id"] == "n" and [c["id"] for c in e["recent"]] == ["n"] and e["failed_last_20"] == 0


def test_runwatch_falls_back_to_progress_and_git_for_a_provider_without_activity(env, tmp_path):
    from ttp import runwatch
    p = make(env)
    p.set_config("delivery.base_ref", "main")
    wt = _rw_repo(tmp_path)
    run_dir = p.runs / "rw3"
    _, rid = _rw_run(p, "fake", run_dir, cwd=wt, budget=None)
    (run_dir / "output.jsonl").write_text(_rw_claude_call("a", "Bash", command="ls"))
    (run_dir / "progress.md").write_text("10:00:00 PST writing tests\n")
    e = runwatch.tick(p)["runs"][str(rid)]
    assert e["last_tool"] is None and e["recent"] == [] and e["failed_last_20"] == 0
    assert e["note"].endswith("writing tests") and e["files"] == ["committed.py", "heredoc.py"]
    assert e["spend"]["share"] is None and e["steer"] is None


def test_runwatch_git_read_takes_no_index_lock_in_a_workers_worktree(env, tmp_path):
    """A plain `git status` refreshes a stat-dirty index and rewrites it under index.lock, which can
    fail the worker's own `git add`/`commit` running at the same moment; the observer reads only."""
    from ttp import runwatch
    p = make(env)
    p.set_config("delivery.base_ref", "main")
    wt = _rw_repo(tmp_path)
    f, index = wt / "committed.py", wt / ".git" / "index"
    later = index.stat().st_mtime_ns + 5_000_000_000
    os.utime(f, ns=(later, later))      # tracked file newer than its index entry: status would refresh
    before = index.stat().st_mtime_ns
    _, rid = _rw_run(p, "fake", p.runs / "rw-lock", cwd=wt, budget=None)
    e = runwatch.tick(p)["runs"][str(rid)]
    assert e["files"] == ["committed.py", "heredoc.py"]
    assert index.stat().st_mtime_ns == before, "runwatch's git read rewrote the worker's index"


def test_runwatch_marks_a_vanished_run_dir_and_skips_the_coordinator(env, tmp_path):
    from ttp import runwatch
    p = make(env)
    _, gone = _rw_run(p, "claude", p.runs / "rw4")
    shutil.rmtree(p.runs / "rw4")
    _, coord = _rw_run(p, "claude", p.runs / "rw5", role="coordinator")
    runs = runwatch.tick(p)["runs"]
    assert runs[str(gone)]["gone"] is True and str(coord) not in runs
    assert "run dir gone" in runwatch.text({"runs": runs})


def test_runwatch_incremental_read_of_a_2mb_stream_stays_under_50ms(env, tmp_path):
    from ttp import runwatch
    p = make(env)
    run_dir = p.runs / "rw6"
    _, rid = _rw_run(p, "claude", run_dir)
    out = run_dir / "output.jsonl"
    chunk = "".join(_rw_claude_call(f"c{i}", "Bash", command="echo " + "y" * 400) + _rw_claude_result(f"c{i}")
                     + _rw_line({"type": "assistant", "message": {"content": [{"type": "text", "text": "z" * 2000}]}})
                     for i in range(800))
    out.write_text(chunk)
    assert out.stat().st_size > 2_000_000
    now = time.time()
    runwatch.tick(p, now)
    with open(out, "a") as f:
        f.write(_rw_claude_call("last", "Bash", command="pytest"))
    old = runwatch.load(p)["runs"]
    best = min(_rw_timed(lambda: runwatch._tools("claude", out, old[str(rid)], now + 60)) for _ in range(3))
    assert best < 0.05, f"incremental read took {best:.3f} s"
    assert runwatch.tick(p, now + 60)["runs"][str(rid)]["last_tool"]["id"] == "last"


def _rw_timed(fn) -> float:
    t0 = time.perf_counter()
    fn()
    return time.perf_counter() - t0


def test_runs_live_command_and_web_view_read_the_record(env, tmp_path, capsys):
    from ttp import cli
    from ttp.daemon import Daemon
    from ttp.web import health
    p = make(env)
    run_dir = p.runs / "rw7"
    t, rid = _rw_run(p, "claude", run_dir)
    (run_dir / "output.jsonl").write_text(_rw_claude_call("a", "Bash", command="make all"))
    (run_dir / "progress.md").write_text("10:00:00 PST compiling\n")
    d = Daemon(p.base)
    d.watch_runs()
    assert str(rid) in json.loads((p.state / "runwatch.json").read_text())["runs"]
    cli.main(["runs", "live", p.name, "--task", f"#{t}", "--json"])
    got = json.loads(capsys.readouterr().out)["runs"]
    assert [e["run"] for e in got] == [rid] and got[0]["last_tool"]["input_head"] == "make all"
    cli.main(["runs", "live", p.name])
    text = capsys.readouterr().out
    assert f"run {rid} #{t}" in text and "doing: Bash: make all" in text and "note:" in text
    cli.main(["runs", "live", p.name, "--task", "999999"])
    assert "no running worker" in capsys.readouterr().out
    w = next(w for w in health(p, p.db)["working"] if w["run"] == rid)
    assert w["doing"].startswith("Bash: make all") and w["note"].endswith("compiling") and "dir" not in w


def _rw_mini_call(mid, cmd, ts, prompt=1000, cached=900, completion=100):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": mid, "type": "function", "function": {"name": "bash", "arguments": json.dumps({"command": cmd})}}],
        "extra": {"response": {"created": int(ts), "usage": {
            "prompt_tokens": prompt, "completion_tokens": completion,
            "prompt_tokens_details": {"cached_tokens": cached}}}}}


def _rw_mini_result(mid, rc, ts):
    return {"role": "tool", "tool_call_id": mid, "content": json.dumps({"returncode": rc, "output": "x"}),
            "extra": {"returncode": rc, "timestamp": ts}}


def _rw_mini_traj(messages):
    return json.dumps({"info": {"model_stats": {"instance_cost": 0.0, "api_calls": len(messages) // 2}},
                       "messages": messages, "trajectory_format": "mini-swe-agent-1.1"})


def test_runwatch_fills_a_chat_runs_entry_from_its_own_step_record(env, tmp_path):
    """A mini-swe-agent (chat-provider) run's entry comes from its trajectory, its own step record:
    its steps are tool calls (so drift's quiet, loop and repeat_fail work on it as on a Claude run),
    its spend so far is that record's usage at its price row, and with no hook its steer state is
    unknown until the run's own step that hands the update over marks it read."""
    from ttp import runwatch
    p = make(env)
    run_dir = p.runs / "rw-mini"
    spec = {"harness": {"kind": "mini-swe-agent", "version": "2.4.6"}, "model": "glm-x",
            "prices": {"default": [0.6, 0.1, 2.5]}}
    _, rid = _rw_run(p, "chat", run_dir, spec=spec)
    now = time.time()
    (run_dir / "trajectory.json").write_text(_rw_mini_traj([
        _rw_mini_call("a", "cd /w && pytest -q tests/a.py", now - 400), _rw_mini_result("a", 1, now - 390),
        _rw_mini_call("b", "cat > f.py <<'EOF'", now - 300), _rw_mini_result("b", 0, now - 290)]))
    (run_dir / "output.jsonl").write_text("Building agent config from specs: ...\n")   # plain text, no events
    (run_dir / "steer.md").write_text("\n## Update Thu 10:06 PST\nnew order\n")
    e = runwatch.tick(p, now)["runs"][str(rid)]
    assert [c["id"] for c in e["recent"]] == ["a", "b"] and e["traj_n"] == 4
    assert e["last_tool"] == {"id": "b", "tool": "bash", "input_head": "cat > f.py <<'EOF'",
                              "since": int(now - 300), "done": True, "is_error": False, "ended": now - 290}
    assert e["fail_streak"] == {"pytest -q tests/a.py": 1} and e["failed_last_20"] == 1
    assert e["active_at"] == now - 290, "the latest step's own time, not the run's start"
    assert e["spend"]["run_usd"] == pytest.approx((200 * 0.6 + 1800 * 0.1 + 200 * 2.5) / 1e6)
    assert e["steer"]["read"] is None, "a mini run has no hook: the update may be read by a step, or not"
    assert "last bash" in runwatch.doing(e)
    # The run's own `ttp note` step hands the update over (cli.print_update): the offset reaches the end.
    (run_dir / "steer.offset").write_text(str((run_dir / "steer.md").stat().st_size))
    assert runwatch.tick(p, now + 30)["runs"][str(rid)]["steer"]["read"] is True
    # A newer update past the offset is unknown again; only the new steps are folded next tick.
    (run_dir / "steer.md").write_text("\n## Update Thu 10:20 PST\nanother order\n")
    (run_dir / "trajectory.json").write_text(_rw_mini_traj([
        _rw_mini_call("a", "cd /w && pytest -q tests/a.py", now - 400), _rw_mini_result("a", 1, now - 390),
        _rw_mini_call("b", "cat > f.py <<'EOF'", now - 300), _rw_mini_result("b", 0, now - 290),
        _rw_mini_call("c", "ttp note 'done'", now + 5), _rw_mini_result("c", 0, now + 6)]))
    e2 = runwatch.tick(p, now + 60)["runs"][str(rid)]

    assert e2["traj_n"] == 6 and [c["id"] for c in e2["recent"]] == ["a", "b", "c"]
    assert e2["steer"]["read"] is None and e2["steer"]["last"].startswith("Update")
    assert e2["active_at"] == now + 6 and e2["spend"]["run_usd"] == pytest.approx(e["spend"]["run_usd"] * 1.5)


def test_a_replaced_chat_record_is_read_afresh_and_drops_the_old_fail_state(env, tmp_path):
    """A restarted chat (mini-swe-agent) run replaces its trajectory with a shorter one: the entry
    reads the new record afresh and drops the old one's ladder state, so a command the old record
    failed is not counted again into the new run's fails."""
    from ttp import runwatch
    p = make(env)
    run_dir = p.runs / "rw-mini-restart"
    spec = {"harness": {"kind": "mini-swe-agent", "version": "2.4.6"}, "model": "glm-x",
            "prices": {"default": [0.6, 0.1, 2.5]}}
    _, rid = _rw_run(p, "chat", run_dir, spec=spec)
    now = time.time()
    (run_dir / "trajectory.json").write_text(_rw_mini_traj([
        _rw_mini_call("a", "cd /w && pytest -q tests/a.py", now - 400), _rw_mini_result("a", 1, now - 390),
        _rw_mini_call("b", "cd /w && pytest -q tests/a.py", now - 300), _rw_mini_result("b", 1, now - 290)]))
    e = runwatch.tick(p, now)["runs"][str(rid)]
    assert e["traj_n"] == 4 and e["fails"] == {"pytest -q tests/a.py": 2}
    # The run restarts: the new record is shorter than the cursor the old one left behind.
    (run_dir / "trajectory.json").write_text(_rw_mini_traj([
        _rw_mini_call("c", "cat > f.py <<'EOF'", now - 100), _rw_mini_result("c", 0, now - 90)]))
    e2 = runwatch.tick(p, now + 30)["runs"][str(rid)]
    assert e2["traj_n"] == 2 and [c["id"] for c in e2["recent"]] == ["c"]
    assert e2["fails"] == {} and e2["fail_streak"] == {}, "the replaced record's failures are not counted twice"
