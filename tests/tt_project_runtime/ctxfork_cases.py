# Coordinator-context tests of tests/test_tt_project_runtime.py, which runs this file in its own namespace
# (see _include_cases there): helpers, fixtures and imports come from that file. Add new tests of ctxfork
# (a worker or reviewer run starting from a fork of the coordinator's session, else its context on disk) here.
from __future__ import annotations

import datetime
import uuid


def _fork_line(kind, sid, content, **extra):
    return json.dumps({"type": kind, "sessionId": sid, "uuid": str(uuid.uuid4()),
                       "message": {"role": kind, "content": content}, **extra})


def _fork_meta(kind, sid):
    return json.dumps({"type": kind, "sessionId": sid, "uuid": str(uuid.uuid4())})


def _fork_transcript(cfg_dir, cwd, sid):
    """A coordinator transcript as Claude Code writes it under --json-schema: each wake's answer is a
    StructuredOutput call with no tool result, followed by bookkeeping rows; its last wake is still
    running (a tool call open and a partial line)."""
    folder = cfg_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sid}.jsonl"
    path.write_text("\n".join([
        _fork_line("user", sid, "digest: the user ordered full context"),
        _fork_meta("attachment", sid),
        _fork_line("assistant", sid, [{"type": "thinking", "thinking": "plan"}]),
        _fork_line("assistant", sid, [{"type": "tool_use", "id": "s1", "name": "StructuredOutput",
                                       "input": {"actions": []}}]),
        _fork_meta("last-prompt", sid), _fork_meta("atis-latch", sid), _fork_meta("cost-state", sid),
        _fork_line("user", sid, "next wake"),
        _fork_line("assistant", sid, [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]),
    ]) + "\n" + '{"type": "user", "sessionId": "' + sid)
    return path


def _fork_daemon(env, monkeypatch, tmp_path, provider="claude", copy=True):
    from ttp import daemon as dmod

    class Proc:   # never a real runner
        pid = 4242
    real = subprocess.Popen
    monkeypatch.setattr(dmod.subprocess, "Popen",
                        lambda argv, *a, **k: Proc() if "ttp.runner" in argv else real(argv, *a, **k))
    from ttp.providers import claude
    monkeypatch.setattr(claude, "_FLAGS", {"--resume": True, "--session-id": True})
    cfg_dir = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.delenv("TTP_TEST_WORKER_CONTEXT")
    p = make(env)
    if not copy:   # the whole-session fork mechanics, not the compacted copy
        p.set_config("coordinator.session.worker_fork_copy", False)
    d = dmod.Daemon(p.base)

    def run(role="worker", resume=None):
        tid = p.db.add_task(f"t {uuid.uuid4().hex[:6]}", "do the one thing", kind="code", origin="user")
        rid = d.start_run(role, "TASK PROMPT", provider, "standard", str(p.root), task=p.db.task(tid),
                          resume=resume)
        spec = json.loads((p.runs / str(rid) / "run.json").read_text())
        row = p.db.one("SELECT note, session_id FROM runs WHERE id=?", (rid,))
        return (spec["argv"], (p.runs / str(rid) / "prompt.md").read_text(),
                json.loads(row["note"] or "{}").get("coord_context"), row["session_id"])
    return p, d, cfg_dir, run


def test_a_worker_run_forks_the_coordinator_session_and_never_writes_into_it(env, monkeypatch, tmp_path):
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    sid = str(uuid.uuid4())
    src = _fork_transcript(cfg_dir, p.base, sid)
    before = src.read_bytes()
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    for role in ("worker", "reviewer"):
        argv, prompt, got, session = run(role)
        assert got["how"] == "fork", got
        assert got["tokens"] == 50000 and got["session"] == session != sid
        assert argv[argv.index("--resume") + 1] == session and "--session-id" not in argv
        # The hand-off rule comes last, after the task (a fork ended with an {"actions"} answer and no
        # result.json, note 3ffd887187e94de1).
        assert prompt.startswith(ctxfork.FORK_HEAD) and prompt.rstrip().endswith(ctxfork.HANDOFF_TAIL)
        assert prompt.index("TASK PROMPT") < prompt.index(ctxfork.HANDOFF_TAIL)
        copy = cfg_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(p.root)) / f"{session}.jsonl"
        rows = [json.loads(x) for x in copy.read_text().splitlines()]
        # It ends at the last whole answer, the StructuredOutput call: the bookkeeping rows after it, the
        # open tool call, the wake's prompt and the partial line are left out; a thinking-only line is
        # no answer. Every line carries the run's own id.
        assert [r["type"] for r in rows] == ["user", "attachment", "assistant", "assistant"]
        assert rows[-1]["message"]["content"][0]["name"] == "StructuredOutput"
        assert {r["sessionId"] for r in rows} == {session}
        assert oct(copy.stat().st_mode & 0o777) == "0o600"
    assert src.read_bytes() == before   # the coordinator's own transcript is untouched
    # A lost run continuing its own session gets neither a fork nor the disk block.
    argv, prompt, got, session = run(resume=str(uuid.uuid4()))
    assert got["how"] == "resume" and not prompt.startswith(ctxfork.FORK_HEAD) and ctxfork.DISK_HEAD not in prompt
    assert ctxfork.HANDOFF_TAIL not in prompt


def test_the_shipped_default_forks_a_coordinator_session_of_any_size(env, monkeypatch, tmp_path):
    """No size cap by default (owner's order): a session far past the old 120k cap
    still forks for workers and reviews; the run compacts in place if it must. A cap of 0 or below is none."""
    from ttp import coordsession
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    assert coordsession.settings(p.config())["worker_fork_max_tokens"] == 0
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    for tokens in (143209, 900000):
        p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": tokens})
        for role in ("worker", "reviewer"):
            argv, prompt, got, session = run(role)
            assert got["how"] == "fork" and got["tokens"] == tokens, got
            assert argv[argv.index("--resume") + 1] == session != sid
    for cap in (-1, 0):
        p.set_config("coordinator.session.worker_fork_max_tokens", cap)
        d.cfg = p.config()
        assert run()[2]["how"] == "fork", cap
    # A cap the user sets: at the cap forks, above it takes the disk block.
    p.set_config("coordinator.session.worker_fork_max_tokens", 900000)
    d.cfg = p.config()
    assert run()[2]["how"] == "fork"
    p.set_config("coordinator.session.worker_fork_max_tokens", 899999)
    d.cfg = p.config()
    got = run()[2]
    assert got["how"] == "disk" and "over worker_fork_max_tokens 899999" in got["why"], got


def test_a_worker_run_falls_back_to_the_coordinator_context_on_disk(env, monkeypatch, tmp_path):
    from ttp import coordsession, ctxfork, obligations
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    sid = str(uuid.uuid4())
    src = _fork_transcript(cfg_dir, p.base, sid)
    p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,1)",
           (time.time(), "in", "web", "user", "use threads for independent parts"))
    obligations.add(p, "split independent parts into threads")
    coordsession.save_note(p, sid, "decided: fork workers from the session")

    def disk(why):
        argv, prompt, got, session = run()
        assert got["how"] == "disk" and why in got["why"], got
        assert "--resume" not in argv and prompt.startswith(ctxfork.DISK_HEAD)
        assert "split independent parts into threads" in prompt   # the order ledger
        assert "use threads for independent parts" in prompt       # the chat, verbatim
        return prompt

    disk("no coordinator session saved")
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "codex", "context_tokens": 50000})
    assert "decided: fork workers from the session" in disk("runs on codex")
    # A cap the user sets still holds (the shipped default has none).
    p.set_config("coordinator.session.worker_fork_max_tokens", 120000)
    d.cfg = p.config()
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 500000})
    disk("over worker_fork_max_tokens 120000")
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 5000})
    old = time.time() - 30 * 3600
    os.utime(src, (old, old))
    disk("last written 30 h ago")
    src.unlink()
    disk("not on disk")
    # A transcript with no finished answer cannot be forked either.
    _fork_transcript(cfg_dir, p.base, sid).write_text(_fork_line("user", sid, "only a prompt") + "\n")
    disk("no finished answer")
    # Off: neither the fork nor the disk block.
    p.set_config("coordinator.session.worker_context", "off")
    d.cfg = p.config()
    argv, prompt, got, session = run()
    assert got["how"] == "none" and prompt.startswith("TASK PROMPT")
    # "disk" skips the fork even when it could run.
    _fork_transcript(cfg_dir, p.base, sid)
    p.set_config("coordinator.session.worker_context", "disk")
    d.cfg = p.config()
    disk("worker_context disk")


def test_fork_session_per_provider(env, monkeypatch, tmp_path):
    """Claude Code forks by a transcript copy (the chat provider runs Claude Code: the same copy); Codex
    by a rollout copy (codex_fork cases below); Cursor keeps no forkable session (the disk block stands
    in); the fake copies its saved session."""
    from ttp.providers import get_provider as get
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    sid = str(uuid.uuid4())
    _fork_transcript(tmp_path / "cfg", "/somewhere/else", sid)
    claude = get("claude")
    assert claude.fork_session(sid, "/w" + "x" * 300, None, str(uuid.uuid4())).startswith("the run's working")
    assert claude.fork_session(sid, "/w", None, "../escape") == "bad session id"
    assert claude.fork_session(str(uuid.uuid4()), "/w", None, str(uuid.uuid4())) == \
        "the session's transcript is not on disk"
    own = tmp_path / "other-account"   # the run's own config directory gets the copy
    new = str(uuid.uuid4())
    assert claude.fork_session(sid, "/w", {"CLAUDE_CONFIG_DIR": str(own)}, new, src_cwd="/somewhere/else") == ""
    assert (own / "projects" / "-w" / f"{new}.jsonl").is_file()
    assert "cannot fork" in get("cursor").fork_session(sid, "/w", None, str(uuid.uuid4()))
    assert get("chat").session_format == claude.session_format and not get("cursor").session_format
    # The copy starts at the session's last compaction: the agent resumes from there anyway.
    src = next((tmp_path / "cfg" / "projects").glob(f"*/{sid}.jsonl"))
    src.write_text(_fork_line("user", sid, "before compaction") + "\n"
                   + json.dumps({"type": "system", "subtype": "compact_boundary", "sessionId": sid}) + "\n"
                   + src.read_text())
    new = str(uuid.uuid4())
    assert claude.fork_session(sid, "/w", None, new, src_cwd="/somewhere/else") == ""
    rows = [json.loads(x) for x in (tmp_path / "cfg" / "projects" / "-w" / f"{new}.jsonl").read_text().splitlines()]
    assert rows[0]["subtype"] == "compact_boundary" and "before compaction" not in json.dumps(rows)
    monkeypatch.setenv("TTP_FAKE_SESSIONS", str(tmp_path / "fake"))
    (tmp_path / "fake").mkdir()
    (tmp_path / "fake" / f"{sid}.jsonl").write_text("{}\n")
    assert get("fake").fork_session(sid, "/w", None, new) == "" and (tmp_path / "fake" / f"{new}.jsonl").is_file()


def test_fork_session_ends_at_a_text_or_structured_answer_never_at_another_open_call(monkeypatch, tmp_path):
    """A --json-schema answer (StructuredOutput) and a plain text answer both end a copy; a line that
    also calls another tool, or calls only another tool, does not."""
    from ttp.providers import get_provider as get
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    claude, sid = get("claude"), str(uuid.uuid4())
    folder = tmp_path / "cfg" / "projects" / "-src"
    folder.mkdir(parents=True)
    so = {"type": "tool_use", "id": "s1", "name": "StructuredOutput", "input": {"actions": []}}
    bash = {"type": "tool_use", "id": "b1", "name": "Bash", "input": {}}

    def last(*tail):
        (folder / f"{sid}.jsonl").write_text("\n".join([_fork_line("user", sid, "wake"), *tail]) + "\n")
        new = str(uuid.uuid4())
        why = claude.fork_session(sid, "/w", None, new, src_cwd="/src")
        if why:
            return why
        rows = (tmp_path / "cfg" / "projects" / "-w" / f"{new}.jsonl").read_text().splitlines()
        return json.loads(rows[-1])["message"]["content"]

    assert last(_fork_line("assistant", sid, [so]), _fork_meta("cost-state", sid)) == [so]
    assert last(_fork_line("assistant", sid, [{"type": "text", "text": "ok"}])) == [{"type": "text", "text": "ok"}]
    assert last(_fork_line("assistant", sid, [so]), _fork_line("assistant", sid, [so, bash])) == [so]
    assert last(_fork_line("assistant", sid, [{"type": "text", "text": "x"}, bash])) == \
        "the session has no finished answer to start from"
    assert last(_fork_line("assistant", sid, [{"type": "thinking", "thinking": "t"}])) == \
        "the session has no finished answer to start from"


def test_a_rejected_fork_requeues_free_and_the_next_start_takes_the_disk_block(env, monkeypatch, tmp_path):
    """A forked run the agent rejects before doing anything ("No conversation found") costs no attempt,
    and the task's next start uses the coordinator's context on disk with the reason, not the same fork."""
    from ttp import coordsession, ctxfork
    from ttp import daemon as dmod
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 5000})
    tid = p.db.add_task("forked one", "do the one thing", kind="code", origin="user")
    rid = d.start_run("worker", "TASK PROMPT", "claude", "standard", str(p.root), task=p.db.task(tid))
    assert ctxfork.forked(json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"]))
    usage = types.SimpleNamespace(cost_usd=0.0, output_tokens=0)
    assert dmod._resume_never_started({ctxfork.KEY: {"how": "fork"}}, usage)
    assert not dmod._resume_never_started({ctxfork.KEY: {"how": "disk"}}, usage)
    # The run ended as the daemon records a failed resume that never started.
    note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"])
    note.update(not_waste="resume", resume_error="No conversation found with session ID: x")
    p.db.x("UPDATE runs SET status='failed', ended=?, note=? WHERE id=?", (time.time(), json.dumps(note), rid))
    got = ctxfork.prepare(p, d.cfg, dmod.get_provider("claude"), "claude", str(p.root), None, task=tid)
    assert got["how"] == "disk" and f"run {rid}'s fork was rejected" in got["why"] \
        and "No conversation found" in got["why"], got
    # Another task, or this task after a run that did start, forks as before.
    assert ctxfork.prepare(p, d.cfg, dmod.get_provider("claude"), "claude", str(p.root), None)["how"] == "fork"
    note["not_waste"] = "handoff"
    p.db.x("UPDATE runs SET note=? WHERE id=?", (json.dumps(note), rid))
    assert ctxfork.prepare(p, d.cfg, dmod.get_provider("claude"), "claude", str(p.root), None,
                           task=tid)["how"] == "fork"


def test_a_forked_run_records_the_copied_sessions_total_as_its_base(env, monkeypatch, tmp_path):
    """The copy's note keeps the coordinator session's total as Claude Code last reported it: the base its
    run's report starts from (_book_cost). With no run of that session showing a total, none is kept."""
    from ttp import coordsession
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 5000})
    got = run()[2]
    assert got["how"] == "fork" and "base_usd" not in got, got
    p.db.x("INSERT INTO runs(role, provider, started, ended, status, session_id, note) "
           "VALUES('coordinator','claude',?,?,'ok',?,?)",
           (time.time() - 120, time.time() - 60, sid, json.dumps({"session_cost_usd": 700.0})))
    got = run()[2]
    assert got["how"] == "fork" and got["base_usd"] == 700.0, got


_FORK_CWDS: dict = {}   # session id -> the cwd its fixture run had (written into run.json by _ok_run)


def _worker_session(cfg_dir, cwd, sid, said="I changed daemon.py and handed off"):
    """A finished worker run's transcript: its prompt and its last answer, a text."""
    folder = cfg_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    _FORK_CWDS[sid] = str(cwd)
    path = folder / f"{sid}.jsonl"
    path.write_text("\n".join([_fork_line("user", sid, "the task's prompt"),
                               _fork_line("assistant", sid, [{"type": "text", "text": said}])]) + "\n")
    return path


def _ok_run(p, tid, sid, provider="claude", ended=None, role="worker"):
    ended = time.time() - 60 if ended is None else ended
    rid = p.db.x("INSERT INTO runs(task, role, provider, started, ended, status, session_id, note) "
                 "VALUES(?,?,?,?,?,'ok',?,?)", (tid, role, provider, ended - 600, ended, sid,
                                               json.dumps({"session_id": sid})))
    if sid in _FORK_CWDS:   # a run's session is saved under its own cwd, which its run.json names
        (p.runs / str(rid)).mkdir(parents=True, exist_ok=True)
        (p.runs / str(rid) / "run.json").write_text(json.dumps({"cwd": _FORK_CWDS[sid]}))
    return rid


def _start(p, d, tid, role="worker", provider="claude"):
    rid = d.start_run(role, "TASK PROMPT", provider, "standard", str(p.root), task=p.db.task(tid))
    spec = json.loads((p.runs / str(rid) / "run.json").read_text())
    row = p.db.one("SELECT note, session_id FROM runs WHERE id=?", (rid,))
    return (rid, spec["argv"], (p.runs / str(rid) / "prompt.md").read_text(),
            json.loads(row["note"] or "{}").get("coord_context"), row["session_id"])


def test_follow_ups_resume_the_session_of_the_run_they_carry_on(env, monkeypatch, tmp_path):
    """Owner's order: continue hops, review fixes, rebases and re-reviews start from a copy
    of the session of the last ok run of the task they carry on, never writing into it, with the
    coordinator's newer context as a delta. A first review stays independent of its author's session."""
    from ttp import coordsession, ctxfork, obligations
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    code = p.db.add_task("the change", "do it", kind="code", origin="user")
    s_code = str(uuid.uuid4())
    src = _worker_session(cfg_dir, tmp_path / "wt-code", s_code)
    before = src.read_bytes()
    r_code = _ok_run(p, code, s_code, ended=time.time() - 3600)
    p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,1)",
           (time.time() - 7200, "in", "web", "user", "an order from before the run"))
    p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,1)",
           (time.time() - 60, "in", "web", "user", "a newer order: use threads"))
    obligations.add(p, "split independent parts into threads")

    def resumed(tid, run, role="worker"):
        rid, argv, prompt, got, session = _start(p, d, tid, role)
        assert got["how"] == "resume" and got["run"] == run, got
        assert session == got["session"] and session not in (s_code, coord)
        assert argv[argv.index("--resume") + 1] == session
        assert prompt.startswith(ctxfork.RESUME_HEAD) and prompt.rstrip().endswith("TASK PROMPT")
        assert "a newer order: use threads" in prompt and "an order from before the run" not in prompt
        assert "split independent parts into threads" in prompt
        assert ctxfork.forked({ctxfork.KEY: got})
        return session

    hop = p.db.add_task("continue: the change", "the rest", kind="code", origin="coordinator",
                        labels=[f"continues:{code}"])
    session = resumed(hop, r_code)
    copy = cfg_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(p.root)) / f"{session}.jsonl"
    rows = [json.loads(x) for x in copy.read_text().splitlines()]
    assert rows[-1]["message"]["content"][0]["text"] == "I changed daemon.py and handed off"
    assert {r["sessionId"] for r in rows} == {session}
    assert src.read_bytes() == before   # the earlier run's session is untouched
    # A first review is independent: it forks the coordinator, never the author's session; so does a
    # review a coordinator labelled as continuing the code task.
    review = p.db.add_task("Review #x", "review it", kind="review", origin="daemon", labels=[f"auto_review:{code}"])
    odd = p.db.add_task("Review again", "review it", kind="review", origin="coordinator",
                        labels=[f"continues:{code}"])
    for t in (review, odd):
        got = _start(p, d, t, "reviewer")[3]
        assert got["how"] == "fork" and "run" not in got, got
    fix = p.db.add_task(f"Fix review #{review}: the change", "fix", kind="code", origin="daemon",
                        labels=[f"continues:{code}", f"review_fix:{review}"])
    resumed(fix, r_code)
    s_rev = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-review", s_rev, "verdict: fail")
    r_rev = _ok_run(p, review, s_rev, ended=time.time() - 3600, role="reviewer")
    rereview = p.db.add_task(f"Re-review #{review}: x", "again", kind="review", origin="daemon",
                             labels=[f"auto_review:{fix}", f"continues:{review}"])
    resumed(rereview, r_rev, "reviewer")
    rebase = p.db.add_task("Rebase b onto the push branch", "rebase", kind="review", origin="daemon",
                           labels=[f"continues:{review}", "push_rebase:abc"])
    resumed(rebase, r_rev, "reviewer")
    # A follow-up's later run resumes its own last ok run, not the source again.
    s_hop = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-hop", s_hop, "first half done")
    r_hop = _ok_run(p, hop, s_hop, ended=time.time() - 3600)
    resumed(hop, r_hop)


def test_a_follow_up_falls_back_to_the_coordinator_fork_then_disk(env, monkeypatch, tmp_path):
    from ttp import coordsession, ctxfork
    from ttp import daemon as dmod
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    code = p.db.add_task("the change", "do it", kind="code", origin="user")
    hop = p.db.add_task("continue", "the rest", kind="code", origin="user", labels=[f"continues:{code}"])
    # No ok run to resume: the coordinator fork, as before.
    got = _start(p, d, hop)[3]
    assert got["how"] == "fork" and "no resume" not in got["why"], got
    # Its run was on a provider whose sessions this one cannot read.
    s = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt", s)
    r = _ok_run(p, code, s, provider="codex")
    got = _start(p, d, hop)[3]
    assert got["how"] == "fork" and f"no resume: run {r} ran on codex" in got["why"], got
    # Its transcript is gone.
    p.db.x("UPDATE runs SET provider='claude', session_id=?, note='{}' WHERE id=?", (str(uuid.uuid4()), r))
    got = _start(p, d, hop)[3]
    assert got["how"] == "fork" and "not on disk" in got["why"], got
    # Nor can the coordinator's be forked: the disk block, naming both reasons.
    p.db.set_kv(coordsession.KEY, {})
    got = _start(p, d, hop)[3]
    assert got["how"] == "disk" and "no resume" in got["why"] and "no coordinator session" in got["why"], got
    # mode off: neither.
    monkeypatch.setenv("TTP_TEST_WORKER_CONTEXT", "off")
    assert _start(p, d, hop)[3]["how"] == "none"
    monkeypatch.delenv("TTP_TEST_WORKER_CONTEXT")
    # A rejected resume is never retried: then a rejected fork ends on the disk block, never a loop.
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    p.db.x("UPDATE runs SET session_id=? WHERE id=?", (s, r))
    hop2 = p.db.add_task("continue 2", "the rest", kind="code", origin="user", labels=[f"continues:{code}"])
    usage = types.SimpleNamespace(cost_usd=0.0, output_tokens=0)
    seen = []
    for _ in range(4):
        rid, _a, _pr, got, _s = _start(p, d, hop2)
        seen.append(got["how"])
        note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"])
        if not dmod._resume_never_started(note, usage):
            break
        note.update(not_waste="resume", resume_error="No conversation found")
        p.db.x("UPDATE runs SET status='failed', ended=?, note=? WHERE id=?", (time.time(), json.dumps(note), rid))
    assert seen == ["resume", "fork", "disk"], seen


def _resumed_run(p, cfg_dir, tmp_path, tid, src_run, how="resume"):
    """An ok run of `tid` that started by `how` (resuming run `src_run`), its transcript on disk."""
    from ttp import ctxfork
    sid = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / f"wt-{tid}", sid, f"task {tid} handed off")
    rid = _ok_run(p, tid, sid)
    got = {"how": how, "why": "x", "session": sid}
    if how == "resume":
        got["run"] = src_run
    p.db.x("UPDATE runs SET note=? WHERE id=?", (json.dumps({"session_id": sid, ctxfork.KEY: got}), rid))
    return rid


def _fix_chain(p, cfg_dir, tmp_path):
    """A code task with an ok run, and a daemon review fix that continues it, ready to start."""
    code = p.db.add_task("the change", "do it", kind="code", origin="user")
    s = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-code", s)
    r_code = _ok_run(p, code, s, ended=time.time() - 3600)
    return code, r_code


def _fix(p, prev, n):
    review = p.db.add_task(f"Review #{prev}", "review it", kind="review", origin="daemon",
                           labels=[f"auto_review:{prev}"])
    return p.db.add_task(f"Fix review #{review}: the change ({n})", "fix", kind="code", origin="daemon",
                         labels=[f"continues:{prev}", f"review_fix:{review}"])


def test_a_related_worker_task_resumes_a_recent_runs_session_one_lane_at_a_time_up_to_the_cap(
        env, monkeypatch, tmp_path):
    """User 11-12 (no amnesiac workers): a worker task that continues none resumes a copy of the session of
    a related task's run that ended within worker_lane_idle_s (its cache still warm): one it waits on first.
    Each source feeds one lane; past worker_lane_max in a row, a stale source, an unrelated task, a
    review or worker_lane off start from the coordinator's fork as before."""
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    a = p.db.add_task("measure box-a", "do it", kind="work", origin="coordinator")
    s_a = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-a", s_a, "box-a measured")
    r_a = _ok_run(p, a, s_a, ended=time.time() - 30)
    b = p.db.add_task("act on box-a's numbers", "then this", kind="work", origin="coordinator", depends_on=[a])
    rid_b, argv, prompt, got, session = _start(p, d, b)
    assert got["how"] == "resume" and got["run"] == r_a and got["lane"] == 1, got
    assert "waits on it" in got["why"] and argv[argv.index("--resume") + 1] == session != s_a
    assert prompt.startswith(ctxfork.RESUME_HEAD) and "a related task this project finished minutes ago" in prompt
    assert prompt.rstrip().endswith("TASK PROMPT")
    other = p.db.add_task("unrelated", "x", kind="work", origin="coordinator")
    assert _start(p, d, other)[3]["how"] == "fork"
    twin = p.db.add_task("also after box-a", "x", kind="work", origin="coordinator", depends_on=[a])
    assert _start(p, d, twin)[3]["how"] == "fork", "a source already carried on feeds one lane only"
    review = p.db.add_task("Review #x", "review it", kind="review", origin="daemon", depends_on=[a])
    assert "run" not in _start(p, d, review, "reviewer")[3], "a review never takes a lane"
    # the lane's next task: depth 2; past worker_lane_max it starts fresh
    s_b = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-b", s_b, "acted")
    p.db.x("UPDATE runs SET status='ok', ended=?, session_id=? WHERE id=?", (time.time() - 10, s_b, rid_b))
    spec_b = json.loads((p.runs / str(rid_b) / "run.json").read_text())
    (p.runs / str(rid_b) / "run.json").write_text(json.dumps({**spec_b, "cwd": str(tmp_path / "wt-b")}))
    c = p.db.add_task("next step", "x", kind="work", origin="coordinator", depends_on=[b])
    p.set_config("coordinator.session.worker_lane_max", 1)
    d.cfg = p.config()
    assert _start(p, d, c)[3]["how"] == "fork", "past worker_lane_max the lane starts fresh"
    p.set_config("coordinator.session.worker_lane_max", 4)
    d.cfg = p.config()
    c2 = p.db.add_task("next step again", "x", kind="work", origin="coordinator", depends_on=[b])
    got = _start(p, d, c2)[3]
    assert got["how"] == "resume" and got["lane"] == 2, got
    # a stale source (its cache is cold) and worker_lane off: no lane
    old = p.db.add_task("old", "x", kind="work", origin="coordinator")
    s_old = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-old", s_old)
    _ok_run(p, old, s_old, ended=time.time() - 900)
    after_old = p.db.add_task("after old", "x", kind="work", origin="coordinator", depends_on=[old])
    assert _start(p, d, after_old)[3]["how"] == "fork"
    sib = p.db.add_task("sibling", "x", kind="work", origin="coordinator", parent=a)
    p.set_config("coordinator.session.worker_lane", False)
    d.cfg = p.config()
    assert ctxfork.lane_source(p, d.cfg, sib) is None


def test_a_task_s_next_run_resumes_its_own_warm_session_and_code_runs_keep_it_warm_an_hour(env, monkeypatch, tmp_path):
    """User 11-12 (no amnesiac workers): a wake of a waiting task resumes its own last ok worker run's
    session while that is still in the prompt cache (240 s after a 5m run, 55 min after a 1h one) instead of
    a fresh prompt. Code tasks and tasks that waited before run at 1h unless budget.worker_cache_ttl is set."""
    from ttp import cachettl, coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    t = p.db.add_task("land the fix", "do it", kind="work", origin="coordinator")
    s1 = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-t", s1, "checks started; waiting")
    r1 = _ok_run(p, t, s1, ended=time.time() - 60)
    rid, argv, prompt, got, session = _start(p, d, t)
    assert got["how"] == "resume" and got["run"] == r1 and "lane" not in got and "its own run" in got["why"], got
    assert argv[argv.index("--resume") + 1] == session != s1
    assert prompt.startswith(ctxfork.RESUME_HEAD) and "your own earlier run of this task" in prompt
    cold = p.db.add_task("other", "x", kind="work", origin="coordinator")
    s2 = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-c", s2)
    r2 = _ok_run(p, cold, s2, ended=time.time() - 900)
    assert _start(p, d, cold)[3]["how"] == "fork", "a 5m run 15 min ago is cold"
    p.db.x("UPDATE runs SET note=? WHERE id=?", (json.dumps({"session_id": s2, "cache_ttl": "1h"}), r2))
    got = _start(p, d, cold)[3]
    assert got["how"] == "resume" and got["run"] == r2, "a 1h run 15 min ago is still warm"
    # the lifetime each run starts with
    budget = {}
    assert cachettl.worker_for_task(budget, "worker", {"kind": "code"})[0] == "1h"
    assert cachettl.worker_for_task(budget, "worker", {"kind": "work", "result": None})[0] == "5m"
    assert cachettl.worker_for_task(budget, "worker", {"kind": "work", "result": json.dumps({"waits": 2})})[0] == "1h"
    assert cachettl.worker_for_task(budget, "reviewer", {"kind": "code"})[0] == "5m"
    assert cachettl.worker_for_task({"worker_cache_ttl": "5m"}, "worker", {"kind": "code"}) == ("5m", "configured")
    code = p.db.add_task("a change", "x", kind="code", origin="coordinator")
    rid = _start(p, d, code)[0]
    note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"])
    assert note["cache_ttl"] == "1h", note


def test_a_run_the_quota_cuts_is_carried_on_by_its_stand_in_whatever_its_age_or_model(env, monkeypatch, tmp_path):
    """A run cut by its model's token quota (status limit) is carried on by the next run from
    a copy of its session, even hours later and on another model, instead of starting over; an old ok run
    of the same age stays cold."""
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    t = p.db.add_task("land the fix", "do it", kind="work", origin="coordinator")
    s1 = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-t", s1, "half way through")
    r1 = _ok_run(p, t, s1, ended=time.time() - 6 * 3600)
    p.db.x("UPDATE runs SET model='glm-5.3' WHERE id=?", (r1,))
    assert ctxfork.own_source(p, d.cfg, t) is None, "an ok run six hours ago is cold"
    p.db.x("UPDATE runs SET status='limit' WHERE id=?", (r1,))
    assert ctxfork.own_source(p, d.cfg, t)["limit"] is True
    rid, argv, prompt, got, session = _start(p, d, t)
    assert got["how"] == "resume" and got["run"] == r1 and "cut by its model's quota" in got["why"], got
    assert argv[argv.index("--resume") + 1] == session != s1
    assert ctxfork.own_source(p, d.cfg, t) is None, "a later run of the task ends the carry-on of the cut one"


def test_a_review_fix_resumes_the_code_tasks_session_and_counts_its_hops(env, monkeypatch, tmp_path):
    """#7754 (b): a daemon fix resumes the session of the task it fixes; a later round's fix resumes the
    earlier fix's session, one hop deeper, while within review.hop_max (default 2)."""
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    assert ctxfork.hop_max(d.cfg) == 2
    code, r_code = _fix_chain(p, cfg_dir, tmp_path)
    fix1 = _fix(p, code, 1)
    got = _start(p, d, fix1)[3]
    assert got["how"] == "resume" and got["run"] == r_code, got
    assert ctxfork.hops(p, ctxfork.follow_source(p, fix1), fix1) == 1
    r_fix1 = _resumed_run(p, cfg_dir, tmp_path, fix1, r_code)
    fix2 = _fix(p, fix1, 2)
    assert ctxfork.hops(p, ctxfork.follow_source(p, fix2), fix2) == 2
    got = _start(p, d, fix2)[3]
    assert got["how"] == "resume" and got["run"] == r_fix1, got
    # A later run of the same fix resumes its own run: no extra hop.
    r_fix2 = _resumed_run(p, cfg_dir, tmp_path, fix2, r_fix1)
    assert ctxfork.hops(p, ctxfork.follow_source(p, fix2), fix2) == 2
    assert _start(p, d, fix2)[3]["run"] == r_fix2
    assert not p.db.one("SELECT id FROM events WHERE kind=?", (ctxfork.HOP_CAP_KIND,))


def test_a_review_fix_past_the_hop_cap_starts_fresh_and_raises_one_event(env, monkeypatch, tmp_path):
    """Past review.hop_max resumed hops the fix starts from the coordinator's context (fork, else disk),
    and the coordinator gets one review_hop_cap event per fix task, however often it starts."""
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    code, r_code = _fix_chain(p, cfg_dir, tmp_path)
    fix1 = _fix(p, code, 1)
    r_fix1 = _resumed_run(p, cfg_dir, tmp_path, fix1, r_code)
    fix2 = _fix(p, fix1, 2)
    r_fix2 = _resumed_run(p, cfg_dir, tmp_path, fix2, r_fix1)
    fix3 = _fix(p, fix2, 3)
    got = _start(p, d, fix3)[3]
    assert got["how"] == "fork" and "run" not in got, got
    assert "review.hop_max 2" in got["why"] and f"resuming run {r_fix2} would be hop 3" in got["why"], got
    ev = p.db.q("SELECT * FROM events WHERE kind=?", (ctxfork.HOP_CAP_KIND,))
    assert len(ev) == 1 and ev[0]["task"] == fix3 and ev[0]["status"] == "queued", ev
    assert f"#{fix3}" in ev[0]["text"] and f"#{fix2}" in ev[0]["text"]
    assert json.loads(ev[0]["data"]) == {"hops": 3, "cap": 2, "run": r_fix2, "source_task": fix2}
    # No coordinator session either: the disk block, still no second event.
    p.db.set_kv(coordsession.KEY, {})
    got = _start(p, d, fix3)[3]
    assert got["how"] == "disk" and "review.hop_max 2" in got["why"], got
    assert len(p.db.q("SELECT id FROM events WHERE kind=?", (ctxfork.HOP_CAP_KIND,))) == 1
    # A coordinator's own continue hop is not capped; review.hop_max 0 turns the cap off.
    hop = p.db.add_task("continue: the change", "more", kind="code", origin="coordinator",
                        labels=[f"continues:{fix2}"])
    assert _start(p, d, hop)[3]["how"] == "resume"
    d.cfg.setdefault("review", {})["hop_max"] = 0
    assert _start(p, d, fix3)[3]["how"] == "resume"


def test_a_review_fix_on_a_provider_without_resume_falls_back_and_a_fresh_start_resets_the_count(
        env, monkeypatch, tmp_path):
    """Provider parity: a fix on a provider that cannot resume the code task's session
    (Cursor, or another session format) takes the coordinator fork, else disk, like any follow-up; a fix
    that started fresh ends its lineage's count, so the next round's fix resumes it as hop 1."""
    from ttp import coordsession, ctxfork
    from ttp import daemon as dmod
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    code, r_code = _fix_chain(p, cfg_dir, tmp_path)
    fix1 = _fix(p, code, 1)
    cursor = dmod.get_provider("cursor")
    got = ctxfork.prepare(p, d.cfg, cursor, "cursor", str(p.root), None, task=fix1)
    assert got["how"] in ("fork", "disk") and "run" not in got and "no resume" in got["why"], got
    codex = dmod.get_provider("codex")
    got = ctxfork.prepare(p, d.cfg, codex, "codex", str(p.root), None, task=fix1)
    assert got["how"] in ("fork", "disk") and f"no resume: run {r_code} ran on claude" in got["why"], got
    # The chat provider runs Claude Code: it resumes the same session format.
    assert ctxfork.prepare(p, d.cfg, dmod.get_provider("chat"), "chat", str(p.root), None,
                           task=fix1)["how"] == "resume"
    r_fix1 = _resumed_run(p, cfg_dir, tmp_path, fix1, None, how="fork")
    fix2 = _fix(p, fix1, 2)
    r_fix2 = _resumed_run(p, cfg_dir, tmp_path, fix2, r_fix1)
    fix3 = _fix(p, fix2, 3)
    assert ctxfork.hops(p, ctxfork.follow_source(p, fix3), fix3) == 2
    got = _start(p, d, fix3)[3]
    assert got["how"] == "resume" and got["run"] == r_fix2, got
    assert not p.db.one("SELECT id FROM events WHERE kind=?", (ctxfork.HOP_CAP_KIND,))


def test_stats_show_how_worker_runs_started_and_follow_ups_resumed(env):
    from ttp import coordstats, ctxfork
    p = make(env)
    a = p.db.add_task("a", "x", kind="code", origin="user")
    b = p.db.add_task("b", "x", kind="code", origin="user", labels=[f"continues:{a}"])
    c = p.db.add_task("c", "x", kind="code", origin="user", labels=[f"continues:{a}"])
    now = time.time()
    for tid, how in ((a, "fork"), (b, "resume"), (c, "fork"), (a, "disk"), (a, None)):
        note = {ctxfork.KEY: {"how": how}} if how else {}
        p.db.x("INSERT INTO runs(task, role, started, status, note) VALUES(?, 'worker', ?, 'ok', ?)",
               (tid, now - 10, json.dumps(note)))
    s = coordstats.report(p.db, p.runs, "UTC", 1, now=now)
    (day,) = s["worker_context"]
    assert day["runs"] == 5 and day["how"] == {"fork": 2, "resume": 1, "disk": 1, "unrecorded": 1}
    assert day["follow_ups"] == 2 and day["resumed"] == 1
    text = coordstats.text(s)
    assert "fork 2 (40%)" in text and "follow-ups resumed 1 of 2" in text


def _fork_codex_rollout(home, sid, cwd="/coord"):
    """A Codex rollout as `codex exec` 0.160 saves it: session meta, a finished turn naming the thread,
    then a turn still running and a last line still being written."""
    folder = home / "sessions" / _codex_day()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-2026-11-08T10-00-00-{sid}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        {"type": "session_meta", "payload": {"id": sid, "session_id": sid, "cwd": cwd}},
        {"type": "turn_context", "payload": {"turn_id": "t1", "cwd": cwd}},
        {"type": "event_msg", "payload": {"type": "item_completed", "thread_id": sid, "text": "decided X"}},
        {"type": "event_msg", "payload": {"type": "task_complete", "thread_id": sid}},
        {"type": "event_msg", "payload": {"type": "task_started", "thread_id": sid}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "text": "next wake"}},
    ]) + "\n" + '{"type": "event_msg", "payload": {"thread_id": "' + sid)
    return path


def _fork_fake_codex(tmp_path, monkeypatch):
    """A codex CLI whose `exec --help` lists the resume subcommand, as 0.160's does."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / "codex"
    exe.write_text("#!/bin/sh\necho 'Commands:'\necho '  resume  Resume a previous session by id'\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")


def test_codex_fork_session_copies_the_rollout_under_a_new_id(monkeypatch, tmp_path):
    from ttp.providers import get_provider as get
    codex = get("codex")
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sid, new = str(uuid.uuid4()), str(uuid.uuid4())
    _fork_codex_rollout(home, sid)
    assert codex.fork_session(sid, "/run", None, "../x") == "bad session id"
    assert codex.fork_session(str(uuid.uuid4()), "/run", None, new) == "the session's rollout is not on disk"
    own = tmp_path / "run-home"   # the run's own CODEX_HOME gets the copy
    assert codex.fork_session(sid, "/run", {"CODEX_HOME": str(own)}, new) == ""
    [copy] = list((own / "sessions").glob(f"*/*/*/rollout-*-{new}.jsonl"))
    assert copy.stat().st_mode & 0o777 == 0o600
    text = copy.read_text()
    assert sid not in text and text.endswith("\n")   # every id swapped; the partial last line left out
    rows = [json.loads(x) for x in text.splitlines()]   # up to the last finished turn
    assert rows[-1]["payload"]["type"] == "task_complete" and "next wake" not in text
    assert len(rows) == 4 and rows[0]["payload"] == {"id": new, "session_id": new, "cwd": "/run"}
    assert rows[2]["payload"]["thread_id"] == new and rows[2]["payload"]["text"] == "decided X"
    assert codex.session_saved(new, "/run", {"CODEX_HOME": str(own)})
    # A rollout with no session meta, or with no finished turn, is not one to start from.
    bad = str(uuid.uuid4())
    _fork_codex_rollout(home, bad).write_text(json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}}) + "\n")
    assert "no session_meta" in codex.fork_session(bad, "/run", None, str(uuid.uuid4()))
    path = _fork_codex_rollout(home, bad)
    path.write_text("\n".join(x for x in path.read_text().splitlines() if "task_complete" not in x) + "\n")
    assert "no finished turn" in codex.fork_session(bad, "/run", None, str(uuid.uuid4()))


def test_ctxfork_forks_across_providers_only_into_the_same_session_format(env, monkeypatch, tmp_path):
    """A chat-provider run forks a Claude coordinator's session (it runs Claude Code); a Codex run forks a
    Codex coordinator's (rollout copy, resumed by `codex exec resume`); a Codex or Cursor run of a
    Claude coordinator, or a Claude run of a Codex one, takes the disk block, saying why."""
    from ttp import coordsession, ctxfork
    from ttp.providers import claude as claude_mod, get_provider as get
    monkeypatch.setattr(claude_mod, "_FLAGS", {"--resume": True, "--session-id": True})
    monkeypatch.delenv("TTP_TEST_WORKER_CONTEXT")
    cfg_dir, home = tmp_path / "claude-config", tmp_path / "codex-home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("CODEX_HOME", str(home))
    _fork_fake_codex(tmp_path, monkeypatch)
    p = make(env)
    cfg = p.config()
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 9000})
    got = ctxfork.prepare(p, cfg, get("chat"), "chat", str(p.root), None)
    assert got["how"] == "fork" and got["from"] == "claude" and got["tokens"] == 9000, got
    assert get("chat").resume_args(got["session"]) == ["--resume", got["session"]]
    assert list((cfg_dir / "projects").glob(f"*/{got['session']}.jsonl"))
    got = ctxfork.prepare(p, cfg, get("codex"), "codex", str(p.root), None)
    assert got["how"] == "disk" and "cannot resume its sessions" in got["why"], got
    got = ctxfork.prepare(p, cfg, get("cursor"), "cursor", str(p.root), None)
    assert got["how"] == "disk" and "has no fork" in got["why"], got
    csid = str(uuid.uuid4())
    _fork_codex_rollout(home, csid)
    p.db.set_kv(coordsession.KEY, {"id": csid, "provider": "codex", "context_tokens": 7000})
    got = ctxfork.prepare(p, cfg, get("codex"), "codex", str(p.root), None)
    assert got["how"] == "fork" and got["from"] == "codex", got
    assert get("codex").resume_args(got["session"]) == ["resume", got["session"]]
    assert list((home / "sessions").glob(f"*/*/*/rollout-*-{got['session']}.jsonl"))
    for name in ("claude", "chat"):
        assert ctxfork.prepare(p, cfg, get(name), name, str(p.root), None)["how"] == "disk"
    # An unknown provider name in the saved state is another format, never an error.
    p.db.set_kv(coordsession.KEY, {"id": csid, "provider": "gone", "context_tokens": 7000})
    assert "runs on gone" in ctxfork.prepare(p, cfg, get("codex"), "codex", str(p.root), None)["why"]


def test_a_continued_run_records_that_it_resumed_its_own_session(env, monkeypatch, tmp_path):
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    own = str(uuid.uuid4())
    argv, prompt, got, session = run(resume=own)
    assert got == {"how": "resume", "why": "continues its own session", "session": own}
    assert "--resume" in argv and not prompt.startswith(("# FORKED", "# COORDINATOR CONTEXT"))


def test_each_provider_reports_its_start_mode_through_one_method(monkeypatch, tmp_path):
    """fork_gap says, per provider and session source, whether a run forks or takes the disk block, and
    start_from_session is the one call that does it: claude and chat fork a Claude Code session, codex a
    Codex rollout, cursor none (it resumes only its own chats); an unknown source is another format."""
    from ttp.providers import claude as claude_mod, get_provider as get
    monkeypatch.setattr(claude_mod, "_FLAGS", {"--resume": True, "--session-id": True})
    _fork_fake_codex(tmp_path, monkeypatch)
    for run, src in (("claude", "claude"), ("chat", "claude"), ("claude", "chat"), ("codex", "codex")):
        assert get(run).fork_gap(src) == "", (run, src)
    assert "cannot resume its sessions" in get("codex").fork_gap("claude")
    assert "cannot resume its sessions" in get("claude").fork_gap("codex")
    assert "runs on gone" in get("chat").fork_gap("gone")
    for src in ("cursor", "claude", "codex"):
        assert "has no fork" in get("cursor").fork_gap(src)
    gap = get("cursor").start_from_session("cursor", str(uuid.uuid4()), "/run", None, str(uuid.uuid4()))
    assert "has no fork" in gap
    gap = get("codex").start_from_session("claude", str(uuid.uuid4()), "/run", None, str(uuid.uuid4()))
    assert "cannot resume its sessions" in gap   # never reaches the copy
    monkeypatch.setattr(claude_mod, "_FLAGS", {"--resume": False, "--session-id": True})
    assert "cannot resume a session" in get("claude").fork_gap("claude")


def _sub_rollout(home, day, sid, parent, totals, stamp="2026-11-08T10:00:00.000Z"):
    folder = home / "sessions" / _codex_day(1 if day == "08" else 0)   # "09": the day after
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"id": sid, "session_id": parent or sid}
    if parent:
        meta.update(parent_thread_id=parent,
                    source={"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1}}})
    rows = [{"type": "session_meta", "payload": meta}]
    for t, (i, c, o) in zip([stamp] * len(totals) if isinstance(stamp, str) else stamp, totals):
        rows.append({"timestamp": t, "type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": i, "cached_input_tokens": c, "output_tokens": o}}}})
    (folder / f"rollout-2026-11-{day}T10-00-00-{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_codex_sub_agents_count_in_the_run_cost(monkeypatch, tmp_path):
    """A Codex worker's sub-agents (multi_agent, on in 0.160) write their own rollouts and are not in
    turn.completed: their tokens, at any depth and past midnight, are added to the run's usage and to
    the runner's cost_so_far; another thread's sub-agents are not; a resumed run counts only since."""
    from ttp.providers import get_provider as get
    from ttp.providers.base import RunUsage
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    codex = get("codex").use("gpt-5.5", None)
    root, child, grand, other, stranger = (str(uuid.uuid4()) for _ in range(5))
    _sub_rollout(home, "08", root, None, [(46268, 42752, 88)])
    _sub_rollout(home, "08", child, root, [(15112, 12032, 7)])
    _sub_rollout(home, "09", grand, child, [(1000, 0, 10)])   # started past midnight UTC
    _sub_rollout(home, "08", other, None, [(5, 0, 5)])
    _sub_rollout(home, "08", stranger, other, [(99999, 0, 999)])   # another thread's sub-agent
    out = tmp_path / "output.jsonl"
    out.write_text(json.dumps({"type": "thread.started", "thread_id": root}) + "\n" + json.dumps(
        {"type": "turn.completed", "usage": {"input_tokens": 46268, "cached_input_tokens": 42752,
                                             "output_tokens": 88}}) + "\n")
    u = codex.parse(out)
    own = u.cost_usd
    assert (u.input_tokens, u.cache_read_tokens, u.output_tokens) == (46268 - 42752, 42752, 88)
    codex.add_subagent_usage(u, out)
    assert u.extra["subagent_tokens"] == [16112, 12032, 17]
    assert (u.input_tokens, u.cache_read_tokens, u.output_tokens) == (46268 - 42752 + 4080, 42752 + 12032, 105)
    assert u.cost_usd == own + codex._price(16112, 12032, 17) > own
    assert codex.cost_so_far(out) == u.cost_usd
    # A resumed run: a sub-agent's tokens before the run started are not its own.
    _sub_rollout(home, "08", child, root, [(15112, 12032, 7), (20112, 12032, 9)],
                 stamp=["2026-11-08T09:00:00.000Z", "2026-11-08T11:00:00.000Z"])
    since = datetime.datetime(2026, 11, 8, 10, tzinfo=datetime.timezone.utc).timestamp()
    assert codex._subagent_tokens(out, since) == (5000 + 1000, 0, 2 + 10)   # the grandchild ran after
    # A sub-agent whose first line is still being written is read once it is whole.
    late = str(uuid.uuid4())
    part = home / "sessions" / _codex_day(1) / f"rollout-2026-11-08T10-00-00-{late}.jsonl"
    part.write_text('{"type": "session_meta", "payload": {"id": "' + late + '", "parent_thread_id": "' + root)
    assert codex._subagent_tokens(out) == (16112 + 5000, 12032, 17 + 2)
    _sub_rollout(home, "08", late, root, [(7, 0, 1)])
    assert codex._subagent_tokens(out) == (16112 + 5000 + 7, 12032, 17 + 2 + 1)
    # No thread, no rollouts, or a layout that moved: nothing added, never an error.
    bare = RunUsage()
    (tmp_path / "none.jsonl").write_text("")
    codex.add_subagent_usage(bare, tmp_path / "none.jsonl")
    assert bare.cost_usd == 0 and "subagent_tokens" not in bare.extra


def _finish_codex_run(p, home, lines, started):
    """A Codex worker run with CODEX_HOME at `home`, finished through Daemon.finish_run; its row."""
    from ttp.daemon import Daemon
    d = Daemon(p.base)
    tid = p.db.add_task("build", "", kind="work", tier="standard", priority=3, budget_usd=8.0, labels=[])
    p.db.update_task(tid, status="running")
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status,boot_id,note) "
                 "VALUES(?,'worker','codex','opus',?,'running',?,'{}')", (tid, started, d.boot))
    run_dir = p.runs / str(rid)
    run_dir.mkdir(parents=True)
    p.db.x("UPDATE runs SET dir=? WHERE id=?", (str(run_dir), rid))
    (run_dir / "output.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    (run_dir / "stderr.log").write_text("")
    (run_dir / "run.json").write_text(json.dumps({"budget_usd": 4.0, "timeout_s": 1200, "argv": [],
                                                  "env": {"CODEX_HOME": str(home)}}))
    d.finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                 {"rc": 0, "started": started, "ended": time.time(), "stopped": "budget", "slept_s": 0})
    return p.db.one("SELECT * FROM runs WHERE id=?", (rid,))


def test_a_cut_off_codex_run_with_sub_agents_books_its_own_thread_and_theirs_once(env, monkeypatch):
    """A Codex run cut off mid-turn (no turn.completed) that spawned a sub-agent: its own thread is
    priced from its rollout and the sub-agent added once; the sub-agent's cost alone must not make
    the run look priced and skip the cut-off pricing. A completed run books turn.completed plus its
    sub-agents once."""
    home = env["tmp"] / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    started = time.time() - 600
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(started + 30))
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    _sub_rollout(home, "08", root, None, [(2_000_000, 0, 50_000)], stamp=stamp)
    _sub_rollout(home, "08", child, root, [(10_000, 0, 100)], stamp=stamp)
    p = make(env)
    p.set_config("pricing", {"codex": {"opus": [1.0, 0.1, 2.0]}})
    own, sub = 2_000_000 / 1e6 + 50_000 * 2.0 / 1e6, 10_000 / 1e6 + 100 * 2.0 / 1e6
    run = _finish_codex_run(p, home, [{"type": "thread.started", "thread_id": root}], started)
    assert run["cost_basis"] == "tokens", dict(run)
    assert run["cost_usd"] == pytest.approx(own + sub), dict(run)
    done = _finish_codex_run(p, home, [{"type": "thread.started", "thread_id": root}, {
        "type": "turn.completed", "usage": {"input_tokens": 300_000, "cached_input_tokens": 0,
                                            "output_tokens": 1_000}}], started)
    assert done["cost_usd"] == pytest.approx(0.3 + 0.002 + sub), dict(done)


def test_a_resumed_runs_delta_shows_only_triaged_chat_and_none_when_chat_is_off(env):
    """A resumed worker sees only handled inbound chat (as coordsession.chat_lines), never a user message the
    coordinator has not triaged; worker_chat_chars 0 leaves the chat section out, as disk_block does."""
    from ttp import ctxfork
    p = make(env)
    since = time.time() - 600
    for text, handled in (("a triaged order", 1), ("an untriaged order", 0)):
        p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,?)",
               (time.time() - 60, "in", "web", "user", text, handled))
    p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,1)",
           (time.time() - 30, "out", "web", "reply", "on it"))
    got = ctxfork.delta_block(p, {}, since)
    assert "a triaged order" in got and "on it" in got and "an untriaged order" not in got
    assert "left out" not in got
    off = ctxfork.delta_block(p, {"coordinator": {"session": {"worker_chat_chars": 0}}}, since)
    assert "### Chat since then" not in off and "a triaged order" not in off
    assert "### Order ledger" in off


def _delta_setup(env, note: str, chat: int):
    from ttp import coordsession, obligations
    p = make(env)
    sid = str(uuid.uuid4())
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 5000})
    path = coordsession._note_path(p, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(note)
    for i in range(6):
        obligations.add(p, f"open order {i} " + "o" * 150)
    for i in range(chat):
        p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,1)",
               (time.time() - 300 + i, "in", "web", "user", f"chat {i} é " + "c" * 300))
    return p, path


def test_a_resumed_runs_delta_fits_worker_delta_chars_and_keeps_the_ledger_and_fresh_note(env):
    """The resumed-session block is capped by coordinator.session.worker_delta_chars, in bytes: the order ledger
    is never cut, the newest message comes next, then a fresh note (cut to its newest part, with a line naming
    its file, only when it does not fit), then older chat; 0 is no cap."""
    from ttp import ctxfork
    note = "old note line\n" * 200 + "the newest note line"
    p, path = _delta_setup(env, note, chat=30)
    since = time.time() - 600
    got = ctxfork.delta_block(p, {}, since)
    assert len(got.encode()) <= ctxfork.DELTA_CHARS, len(got.encode())
    assert "open order 0 " in got and "the newest note line" in got and "chat 29 " in got and "chat 0 " not in got
    assert f"(note cut; full text: state/coord-session/{path.name})" in got
    short = "a short fresh note"
    path.write_text(short)
    crowded = ctxfork.delta_block(p, {}, since)   # chat never crowds out a note that fits
    assert short in crowded and "chat 29 " in crowded and len(crowded.encode()) <= ctxfork.DELTA_CHARS
    path.write_text(note)
    whole = ctxfork.delta_block(p, {"coordinator": {"session": {"worker_delta_chars": 0}}}, since)
    assert note in whole and "chat 0 " not in whole and len(whole) > 6000   # worker_chat_chars still bounds chat
    for n in (100, -5):
        tiny = ctxfork.delta_block(p, {"coordinator": {"session": {"worker_delta_chars": n}}}, since)
        if n < 0:   # negative: no cap
            assert note in tiny
            continue
        # the floors: the whole ledger and the newest part of a fresh note
        assert all(f"open order {i} " in tiny for i in range(6)) and "the newest note line" in tiny
        assert len(tiny.split("### Latest note")[1].split("### Chat")[0]) < ctxfork.NOTE_MIN_CHARS + 200


def test_a_resumed_runs_delta_names_a_note_the_resumed_prompt_held_and_keeps_another(env):
    """A note the resumed run's prompt carried whole is already in its session: one line names its file.
    A note it did not carry whole (newer, or cut) stays."""
    from ttp import ctxfork
    p, path = _delta_setup(env, "a note the copied session already saw", chat=0)
    since = time.time() - 600
    held = ctxfork.delta_block(p, {}, since, seen="prompt ... a note the copied session already saw ...")
    assert "already saw" not in held and f"already holds it: state/coord-session/{path.name}" in held
    assert "open order 0 " in held
    cut = ctxfork.delta_block(p, {}, since, seen="prompt ... the copied session already saw ...")
    assert "a note the copied session already saw" in cut


def test_a_resumed_runs_delta_fits_the_prompt_caps_headroom(env, monkeypatch, tmp_path):
    """The daemon passes prepare the prompt cap's headroom (worker.prompt_max_bytes less the counted prompt), so
    the resumed-session block it adds after the fitting is cut to it; no cap: no headroom. No headroom left
    keeps only the ledger and the newest part of a fresh note."""
    from ttp import ctxfork
    p, path = _delta_setup(env, "note line\n" * 300, chat=10)
    since = time.time() - 600
    roomy, tight = ctxfork.delta_block(p, {}, since, room=50000), ctxfork.delta_block(p, {}, since, room=2000)
    assert len(tight.encode()) <= 2000 < len(roomy.encode()) <= ctxfork.DELTA_CHARS and "open order 5 " in tight
    none = ctxfork.delta_block(p, {}, since, room=0)
    assert all(f"open order {i} " in none for i in range(6)) and "### Chat" not in none
    assert len(none.split("### Latest note")[1]) < ctxfork.NOTE_MIN_CHARS + 200
    seen = []
    p2, d, _cfg, run = _fork_daemon(env, monkeypatch, tmp_path)
    real = ctxfork.prepare
    monkeypatch.setattr(ctxfork, "prepare", lambda *a, **k: seen.append(k.get("room")) or real(*a, **k))
    p2.set_config("worker", {"prompt_max_bytes": 60000})
    run()
    p2.set_config("worker", {"prompt_max_bytes": 0})
    run()
    assert seen[0] is not None and 0 < seen[0] <= 60000 and seen[1] is None, seen


def test_a_resume_through_prepare_fits_its_lead_to_the_room_and_names_a_held_note(env, monkeypatch):
    """prepare's resume lead (wrapper and delta) fits the room it is given, and a note the source run's
    prompt held whole is named by its file."""
    from ttp import ctxfork
    p, path = _delta_setup(env, "the note the source run was sent", chat=30)
    (p.runs / "7").mkdir(parents=True, exist_ok=True)
    (p.runs / "7" / "prompt.md").write_text("rules\nthe note the source run was sent\nmore")
    src = {"run": 7, "task": 3, "title": "earlier work", "session": str(uuid.uuid4()), "provider": "claude",
           "model": "", "ended": time.time() - 600}
    monkeypatch.setattr(ctxfork, "follow_source", lambda p, task: src)
    for name in ("_role_missed", "_cross_model", "_fork_rejected", "_hop_capped"):
        monkeypatch.setattr(ctxfork, name, lambda *a, **k: "")
    monkeypatch.setattr(ctxfork, "_resume_gap", lambda *a: "")
    prov = type("Prov", (), {"start_from_session": lambda self, *a, **k: ""})()
    monkeypatch.setenv("TTP_TEST_WORKER_CONTEXT", "fork")
    got = ctxfork.prepare(p, {}, prov, "claude", str(p.base), {}, task=3, room=2500)
    assert got["how"] == "resume", got
    assert len(got["lead"].encode()) + 2 <= 2500 and "open order 5 " in got["lead"]
    assert "the note the source run was sent" not in got["lead"] and path.name in got["lead"]


def test_the_disk_context_stays_under_its_cap_and_keeps_the_open_orders_and_newest_user_words(env):
    """Long chats and a long note: the block fits DISK_CHARS, keeps the open order ledger whole, then the
    newest exchange, then the note, and leaves the oldest chat out first. Its last line names a file
    that holds the full text. A small context is passed whole, with no such line."""
    from ttp import coordsession, ctxfork, obligations
    p = make(env)
    sid = str(uuid.uuid4())
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "cursor", "context_tokens": 5000})
    obligations.add(p, "keep the flange gauge at 3 mm")
    coordsession.save_note(p, sid, "decided: small note")
    small = ctxfork.disk_block(p, {})
    assert "keep the flange gauge at 3 mm" in small and "decided: small note" in small
    assert "the full text:" not in small and len(small) < ctxfork.DISK_CHARS
    coordsession.save_note(p, sid, "\n".join(f"decided: note line {i} " + "n" * 80 for i in range(40)))
    for i in range(3):
        p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,1)",
               (time.time() - 300 + i, "in", "web", "user", f"chat order {i} " + "c" * 1500))
        p.db.x("INSERT INTO messages(ts,direction,chat,kind,text,handled) VALUES(?,?,?,?,?,1)",
               (time.time() - 290 + i, "out", "web", "reply", f"reply {i} " + "r" * 900))
    got = ctxfork.disk_block(p, {})
    assert len(got) <= ctxfork.DISK_CHARS, len(got)
    order, newest, note = (got.index(x) for x in ("keep the flange gauge at 3 mm", "chat order 2 ",
                                                  "decided: note line 0 "))
    assert order < newest < note and "chat order 0 " not in got
    tail = got.splitlines()[-1]
    assert "the full text: " in tail
    full = pathlib.Path(tail.split("the full text: ", 1)[1].rstrip(")")).read_text()
    assert "chat order 0 " in full and "decided: note line 39 " in full and "keep the flange gauge" in full
    assert coordsession.latest_note(p, skip=sid) == ("", "")   # never read back as a session note


def test_forked_runs_send_the_coordinator_prefix_and_keep_their_own_text_after_it(env, monkeypatch, tmp_path):
    """The cache matches tools, then the system prompt, then the history. Two forks with a
    different task, run id and worktree send the coordinator's last launch's system prompt, answer
    schema and Bash timeouts byte for byte; their own system prompt and task follow in the prompt."""
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    from ttp.providers import claude
    monkeypatch.setattr(claude, "_FLAGS", {**claude._FLAGS, claude.APPEND_SYSTEM_FILE: True})
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})

    def start(cwd, own="# WORKER RULES\nwrite result.json"):
        tid = p.db.add_task(f"t {uuid.uuid4().hex[:6]}", "do the one thing", kind="code", origin="user")
        rid = d.start_run("worker", f"TASK PROMPT {tid}", "claude", "standard", str(cwd), task=p.db.task(tid),
                          append_system=own)
        rd = p.runs / str(rid)
        note = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"] or "{}")
        return (json.loads((rd / "run.json").read_text())["argv"], (rd / "prompt.md").read_text(),
                (rd / "system.md").read_text(), note.get("coord_context") or {})

    argv, prompt, system, ctx = start(p.root)   # no coordinator run yet: the run's own system prompt
    assert system.startswith("# WORKER RULES") and "prefix" not in ctx and "--json-schema" not in argv
    # The coordinator's last launch, as a full-tools session wake records it: the worker's tools plus its
    # answer schema and the Bash timeouts of its tool hooks.
    coord_dir = tmp_path / "coord-run"
    coord_dir.mkdir()
    (coord_dir / "system.md").write_text("# Role\nYou coordinate.")
    settings = json.loads(argv[argv.index("--settings") + 1])
    settings = {**settings, "hooks": {"PreToolUse": []},
                "env": {"TTP_COORD_FULL_TOOLS": "1", "BASH_DEFAULT_TIMEOUT_MS": "300000", "BASH_MAX_TIMEOUT_MS": "300000"}}
    coord = [a for a in argv if a != "-"]
    i = coord.index("--append-system-prompt-file")
    del coord[i:i + 2]   # the coordinator's own, below
    coord[coord.index("--settings") + 1] = json.dumps(settings)
    coord += ["--json-schema", '{"type": "object"}', "--append-system-prompt-file", str(coord_dir / "system.md")]
    p.db.x("INSERT INTO runs(role,status,started,dir) VALUES('coordinator','ok',?,?)", (time.time(), str(coord_dir)))
    (coord_dir / "run.json").write_text(json.dumps({"argv": coord}))
    runs = []
    for wt in ("wt1", "wt2"):
        (tmp_path / wt).mkdir()
        runs.append(start(tmp_path / wt))
    for argv, prompt, system, ctx in runs:
        assert ctx["how"] == "fork" and ctx["prefix"] == "coordinator", ctx
        assert system == "# Role\nYou coordinate."
        assert "--json-schema" not in argv   # the run's answer schema is never the coordinator's
        got = json.loads(argv[argv.index("--settings") + 1])
        assert got["env"]["BASH_MAX_TIMEOUT_MS"] == "300000" and "TTP_COORD_FULL_TOOLS" not in got["env"]
        assert got["hooks"] != {"PreToolUse": []}   # the run keeps its own hooks
        lead, _, rest = prompt.partition("# WORKER RULES\nwrite result.json")
        assert lead.startswith(ctxfork.FORK_HEAD) and "TASK PROMPT" in rest
    # Up to the per-run part, the two requests are the same: model, tools' settings, system prompt.
    shape = lambda a: ({k: v for k, v in json.loads(a[a.index("--settings") + 1]).items() if k != "hooks"},  # noqa: E731
                       a[a.index("--model") + 1] if "--model" in a else "")
    assert shape(runs[0][0]) == shape(runs[1][0]) and runs[0][2] == runs[1][2]
    assert runs[0][1].split("TASK PROMPT")[0] == runs[1][1].split("TASK PROMPT")[0]
    # Another model cannot read the coordinator's cache: the run keeps its own prefix and says why.
    other = [*coord, "--model", "other-model"] if "--model" not in coord else \
        [("other-model" if i and coord[i - 1] == "--model" else a) for i, a in enumerate(coord)]
    (coord_dir / "run.json").write_text(json.dumps({"argv": other}))
    argv, prompt, system, ctx = start(p.root)
    assert system.startswith("# WORKER RULES") and "--json-schema" not in argv
    if "--model" in argv:   # it takes the disk block, not a fork it would write again
        assert ctx["how"] == "disk" and "is not the coordinator's other-model" in ctx["why"], ctx
        assert prompt.startswith(ctxfork.DISK_HEAD)
    else:
        assert "differs" in ctx["prefix"]
    # A coordinator system prompt holding its no-tools or read-only rule is never a worker's,
    # cache or not: the fork keeps the run's own system prompt and answer format.
    for rule in ctxfork.COORD_TOOL_RULES:
        (coord_dir / "run.json").write_text(json.dumps({"argv": coord}))
        (coord_dir / "system.md").write_text(f"# Role\nYou coordinate.\n{rule}: only your answer.")
        argv, prompt, system, ctx = start(p.root)
        assert ctx["how"] == "fork" and "prefix" not in ctx and "--json-schema" not in argv, ctx
        assert system.startswith("# WORKER RULES") and not ctxfork.coord_only([system, prompt]), system


def test_sonnet_workers_and_reviewers_share_one_system_prompt_while_memory_changes(env, monkeypatch, tmp_path):
    """The cache matches tools, then the system prompt. A worker and a reviewer run on the same
    model, with a different task, run id and worktree, and a memory entry added between them, send the
    same settings and system prompt byte for byte; memory, which changes most often, leads each run's
    own prompt after it."""
    from ttp.prompts import worker_system, worker_task
    p, d, _cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    from ttp.providers import claude
    monkeypatch.setattr(claude, "_FLAGS", {**claude._FLAGS, claude.APPEND_SYSTEM_FILE: True})
    p.add_memory("MEM-ONE the nightly report goes to notes/.", kind="decision", title="one", audience="workers")

    def start(role, wt, kind):
        (tmp_path / wt).mkdir()
        tid = p.db.add_task(f"{kind} {uuid.uuid4().hex[:6]}", f"do the {wt} thing", kind=kind, origin="user")
        task = p.db.task(tid)
        rid = d.start_run(role, worker_task(p, task, str(tmp_path / wt), f"ttp/t{tid}"), "claude", "standard",
                          str(tmp_path / wt), task=task, append_system=worker_system(p, task))
        rd = p.runs / str(rid)
        return json.loads((rd / "run.json").read_text())["argv"], (rd / "prompt.md").read_text(), \
            (rd / "system.md").read_text()

    a = start("worker", "wtA", "code")
    p.add_memory("MEM-TWO the bench box is shared.", kind="fact", title="two", audience="workers")
    b = start("reviewer", "wtB", "review")
    shape = lambda a: ({k: v for k, v in json.loads(a[a.index("--settings") + 1]).items() if k != "hooks"},  # noqa: E731
                       a[a.index("--model") + 1] if "--model" in a else "")
    assert shape(a[0]) == shape(b[0]) and a[2] == b[2]
    assert "MEM-ONE" not in a[2] and "PROJECT MEMORY" not in a[2]
    assert "MEM-ONE" in a[1] and "MEM-TWO" not in a[1] and "MEM-TWO" in b[1]


def test_a_run_on_another_claude_model_forks_the_coordinators_last_turns_else_takes_the_disk_block(env, monkeypatch, tmp_path):
    """The prompt cache is per model, so a Sonnet fork of an Opus
    coordinator cannot read its cache. It forks only the session's last turns (worker_fork_other_model_tokens,
    "tail"), the same copy for every such run, so they share one cache entry; a model outside the Claude
    families, or the setting at 0, takes the disk block. A run on the coordinator's model forks it whole."""
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    coord_dir = tmp_path / "coord-run"
    coord_dir.mkdir()
    (coord_dir / "run.json").write_text(json.dumps({"argv": ["claude", "-p", "--model", "claude-opus-5-5"]}))
    p.db.x("INSERT INTO runs(role,status,started,dir) VALUES('coordinator','ok',?,?)", (time.time(), str(coord_dir)))
    from ttp.providers import get_provider
    prov = get_provider("claude")
    copies = []
    for model, how in (("sonnet", "fork"), ("claude-sonnet-5-5", "fork"), ("claude-opus-5-5", "fork"),
                       ("opus", "fork"), (None, "fork"), ("glm-5.3", "disk")):
        got = ctxfork.prepare(p, p.config(), prov, "claude", str(p.root), {}, model=model)
        assert got["how"] == how, (model, got)
        assert ("tail" in got) == (model in ("sonnet", "claude-sonnet-5-5")), (model, got)
        if "tail" in got:
            assert got["tail"] == 8000 and got["tokens"] == 8000, got
            path = [x for x in prov.session_paths(got["session"], str(p.root), {}) if x.name.endswith(".jsonl")][0]
            copies.append([{k: v for k, v in json.loads(line).items() if k != "sessionId"}
                           for line in path.read_text().splitlines()])
        if how == "disk":
            assert "not the coordinator's claude-opus-5-5" in got["why"] and got["lead"].startswith(ctxfork.DISK_HEAD)
    assert len(copies) == 2 and copies[0] == copies[1]   # one shared copy: the same history, byte for byte
    p.set_config("coordinator.session.worker_fork_other_model_tokens", 0)
    got = ctxfork.prepare(p, p.config(), prov, "claude", str(p.root), {}, model="sonnet")
    assert got["how"] == "disk" and "not the coordinator's" in got["why"], got
    assert ctxfork.same_model("opus", "claude-opus-5-5") and not ctxfork.same_model("sonnet", "claude-opus-5-5")
    assert not ctxfork.same_model("claude-opus-4-1", "claude-opus-5-5")
    assert not ctxfork.same_model("claude-fable-5-2", "claude-fable-5-2[1m]")   # a 200k window cannot fork a 1M session


def test_a_planned_check_uses_its_check_model_and_disk_context(env, monkeypatch, tmp_path):
    """A chat-linked non-device check starts on its available check model; the other model takes the disk context."""
    from ttp import chatdigest, cli, coordsession, coordtools, ctxfork, glmguard, hook, modelquota, project, route
    from ttp.providers import get_provider
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    coord_dir = tmp_path / "coord-run"
    coord_dir.mkdir()
    (coord_dir / "run.json").write_text(json.dumps({"argv": ["claude", "-p", "--model", "claude-opus-5-5"]}))
    p.db.x("INSERT INTO runs(role,status,started,dir) VALUES('coordinator','ok',?,?)", (time.time(), str(coord_dir)))
    monkeypatch.setattr(project, "HOME_DIR", tmp_path / "account")
    project.set_account_setting(modelquota.ALT_KEY, ["alt-a"])
    p.set_config("providers.chat", {"endpoint": "placeholder", "base_url": "https://chat.invalid/v1",
                                    "tiers": {"light": {"model": "glm-main", "route": True}}})
    p.set_config("route.glm_work", {"on": True, "model": "glm-main", "quota_alt": True})
    p.set_config("waiting.check_plan", {"model": "alt-a"})
    d._load_config()
    route.write_served(p.state, "chat", True, "HTTP 200", ["glm-main", "alt-a"], time.time())
    prov = get_provider("chat")
    available = ctxfork.prepare(p, d.cfg, prov, "chat", str(p.root), {}, model="claude-opus-5-5")
    assert available["how"] == "fork", available
    task = {"id": 7, "kind": "work", "priority": 1, "reply_chat": "chat-1", "spec": "Goal: watch the job.",
            "result": json.dumps({"status": "waiting", "wake_reason": "plan_check"})}
    got = d._route(task, "light", None, time.time(), cls="worker_wake")
    assert got["model"] == "alt-a" and got["fallback"] == "none", got
    ctx = ctxfork.prepare(p, d.cfg, prov, "chat", str(p.root), {}, task=7, model=got["model"])
    assert ctx["how"] == "disk" and ctx["lead"].startswith(ctxfork.DISK_HEAD), ctx
    device = {**task, "priority": 3,
              "spec": "Goal: reset the device with tt-smi and run the test on the board", "resources": ["board-device"]}
    assert d._route(device, "light", None, time.time(), cls="worker_wake") is None
    rd = tmp_path / "guard-run"
    rd.mkdir()
    monkeypatch.setenv("TTP_RUN_DIR", str(rd))
    guard_env = glmguard.run_env("chat", {route.KEY: got})
    monkeypatch.setenv(glmguard.RUN_ENV, guard_env[glmguard.RUN_ENV])
    for command in ("ttp notify 'do not send'", "ttp say 'do not send'"):
        out, _ = hook.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(p.root)})
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", command
    assert len(glmguard.drafts(rd)) == 2
    monkeypatch.delenv(coordtools.ROLE_ENV, raising=False)
    with _pytest.raises(SystemExit):
        cli.cmd_urgent_reply(types.SimpleNamespace(chat="chat-1", text="do not send"))
    chatdigest.handoff(p.db, d.cfg, {**task, "title": "watch the job"}, "done", "verbatim model hand-off")
    got = chatdigest.fallbacks(p, time.time() + 2 * chatdigest.DEFAULT_FALLBACK_S)
    assert len(got) == 1
    assert "verbatim model hand-off" not in p.db.one("SELECT text FROM messages WHERE id=?", (got[0],))["text"]


def test_a_last_turns_copy_opens_on_a_user_turn_and_its_start_moves_only_in_steps(monkeypatch, tmp_path):
    """The copy a run on another model starts from holds about tail_tokens of the session's
    last turns, opens on a user turn (never a tool's result) with no parent, and keeps its start while the
    session grows by less than half the cap, so the forks in between share one cache entry. A provider
    that cannot copy only the last turns says so, and the caller takes the disk block."""
    from ttp.providers import get_provider as get
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    claude, sid = get("claude"), str(uuid.uuid4())
    folder = tmp_path / "cfg" / "projects" / "-src"
    folder.mkdir(parents=True)
    so = [{"type": "tool_use", "id": "s1", "name": "StructuredOutput", "input": {"actions": []}}]
    lines = []
    for i in range(10):
        lines += [_fork_line("user", sid, f"wake {i} " + "x" * 4000),
                  _fork_line("assistant", sid, [{"type": "tool_use", "id": f"b{i}", "name": "Bash", "input": {}}]),
                  _fork_line("user", sid, [{"type": "tool_result", "tool_use_id": f"b{i}", "content": "y" * 2000}]),
                  _fork_line("assistant", sid, so)]

    def copy(cap):
        (folder / f"{sid}.jsonl").write_text("\n".join(lines) + "\n")
        new = str(uuid.uuid4())
        assert claude.fork_session(sid, "/w", None, new, tail_tokens=cap, src_cwd="/src") == ""
        return [json.loads(x) for x in (tmp_path / "cfg" / "projects" / "-w" / f"{new}.jsonl").read_text().splitlines()]

    rows = copy(3000)
    assert rows[0]["message"]["content"].startswith("wake ") and rows[0]["parentUuid"] is None
    assert sum(len(json.dumps(r["message"])) // 4 for r in rows) <= 3000 and len(rows) < len(lines)
    assert len(copy(10 ** 6)) == len(lines)   # under the cap: the whole session
    starts = set()
    for i in range(12):   # about 1000 tokens in all: under the step of 1500
        lines += [_fork_line("user", sid, f"small {i}"), _fork_line("assistant", sid, so)]
        starts.add(copy(3000)[0]["uuid"])
    assert len(starts) <= 2, starts
    for name in ("codex", "fake"):
        assert "cannot copy only" in get(name).start_from_session(name, sid, "/w", None, str(uuid.uuid4()),
                                                                  tail_tokens=3000)


def test_a_fork_of_the_last_turns_sends_the_coordinators_prefix_on_its_own_model():
    """Every Sonnet fork of an Opus coordinator sends the coordinator's tools, answer schema
    and system prompt on its own model, so all of them share one prefix; a whole-session fork on another
    model is still refused the shape."""
    from ttp import ctxfork
    coord = ["claude", "-p", "--model", "claude-opus-5-5",
             "--settings", json.dumps({"env": {"BASH_MAX_TIMEOUT_MS": "300000"}}), "--json-schema", '{"type": "object"}']
    shape = {"argv": coord, "system": "# Role"}
    runs = [["claude", "-p", "--model", "sonnet", "--settings", json.dumps({"hooks": {"h": n}}), "-"] for n in (1, 2)]
    got, why = ctxfork.shape_argv(runs[0], shape)
    assert got is None and "model differs" in why
    out = [ctxfork.shape_argv(a, shape, other_model=True)[0] for a in runs]
    for a in out:
        assert a[a.index("--model") + 1] == "sonnet" and "--json-schema" not in a   # its answers are its own
        assert json.loads(a[a.index("--settings") + 1])["env"] == {"BASH_MAX_TIMEOUT_MS": "300000"} and a[-1] == "-"
    assert [x for x in out[0] if "hooks" not in x] == [x for x in out[1] if "hooks" not in x]


def test_a_follow_up_on_another_model_starts_fresh_never_resuming_the_other_models_session(env, monkeypatch, tmp_path):
    """Owner's order: the prompt cache is per model, so a follow-up that resumed a
    session another model made (Sonnet resuming an Opus run or the reverse) wrote its whole history again
    and never read it. It starts as a fresh run of its model does (the
    coordinator fork, shaped, or the disk block), with the task it continues and that task's last
    hand-off in its prompt and none of the other run's history. A same-model follow-up still resumes."""
    from ttp import coordsession, ctxfork
    from ttp.prompts import worker_task
    from ttp.providers import get_provider
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    coord = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, coord)
    p.db.set_kv(coordsession.KEY, {"id": coord, "provider": "claude", "context_tokens": 5000})
    code = p.db.add_task("the change", "do it", kind="code", origin="user")
    p.db.update_task(code, status="done", result=json.dumps({"status": "done", "summary": "HANDOFF: half of it done"}))
    s_code = str(uuid.uuid4())
    _worker_session(cfg_dir, tmp_path / "wt-code", s_code, "OTHER MODEL'S HISTORY")
    r_code = _ok_run(p, code, s_code, ended=time.time() - 60)
    hop = p.db.add_task("continue: the change", "the rest", kind="code", origin="coordinator",
                        labels=[f"continues:{code}"])
    prov = get_provider("claude")

    def prep(run_model, model):
        p.db.x("UPDATE runs SET model=? WHERE id=?", (run_model, r_code))
        return ctxfork.prepare(p, p.config(), prov, "claude", str(p.root), {}, task=hop, model=model)

    # Same model, or one's bare family alias, or a model unknown on either side: it resumes as before.
    for run_model, model in (("claude-opus-5-5", "claude-opus-5-5"), ("claude-opus-5-5", "opus"),
                             ("sonnet", "claude-sonnet-5-5"), ("", "claude-sonnet-5-5"), ("claude-opus-5-5", None)):
        got = prep(run_model, model)
        assert got["how"] == "resume" and got["run"] == r_code, (run_model, model, got)
    # Across models: never a resume. With no coordinator model known it forks the coordinator as a fresh run does.
    for run_model, model in (("claude-opus-5-5", "claude-sonnet-5-5"), ("sonnet", "opus")):
        got = prep(run_model, model)
        assert got["how"] == "fork" and "run" not in got, got
        assert f"no resume: run {r_code} ran on {run_model}, this run on {model}" in got["why"], got
        assert not got["lead"].startswith(ctxfork.RESUME_HEAD)
    # A coordinator on Opus: a Sonnet follow-up of an Opus run forks the coordinator's last turns, as a fresh
    # Sonnet run does; a non-Claude model, or the setting at 0, takes the disk block.
    coord_dir = tmp_path / "coord-run"
    coord_dir.mkdir()
    (coord_dir / "run.json").write_text(json.dumps({"argv": ["claude", "-p", "--model", "claude-opus-5-5"]}))
    p.db.x("INSERT INTO runs(role,status,started,dir) VALUES('coordinator','ok',?,?)", (time.time(), str(coord_dir)))
    got = prep("claude-opus-5-5", "claude-sonnet-5-5")
    assert got["how"] == "fork" and got.get("tail") and "run" not in got, got
    assert "no resume: run" in got["why"] and "ran on claude-opus-5-5" in got["why"], got
    assert not got["lead"].startswith(ctxfork.RESUME_HEAD)
    got = prep("claude-opus-5-5", "glm-5.3")
    assert got["how"] == "disk" and got["lead"].startswith(ctxfork.DISK_HEAD), got
    assert "ran on claude-opus-5-5" in got["why"] and "not the coordinator's" in got["why"], got
    p.set_config("coordinator.session.worker_fork_other_model_tokens", 0)
    got = prep("claude-opus-5-5", "claude-sonnet-5-5")
    assert got["how"] == "disk" and "not the coordinator's" in got["why"], got
    p.set_config("coordinator.session.worker_fork_other_model_tokens", 8000)
    assert prep("claude-sonnet-5-5", "claude-opus-5-5")["how"] == "fork"   # an Opus follow-up: the coordinator fork
    # Through the daemon: the run's own model against the source run's, and its prompt carries the record.
    p.db.x("DELETE FROM runs WHERE role='coordinator'")
    (tmp_path / "wt-hop").mkdir()
    task = p.db.task(hop)

    def start():
        rid = d.start_run("worker", worker_task(p, task, str(tmp_path / "wt-hop"), f"ttp/t{hop}"), "claude",
                          "standard", str(p.root), task=task)
        rd = p.runs / str(rid)
        argv = json.loads((rd / "run.json").read_text())["argv"]
        row = p.db.one("SELECT model, note, session_id FROM runs WHERE id=?", (rid,))
        return argv, (rd / "prompt.md").read_text(), json.loads(row["note"] or "{}")["coord_context"], row
    p.db.x("UPDATE runs SET model=NULL WHERE id=?", (r_code,))
    _a, _pr, got, row = start()
    assert got["how"] == "resume" and got["run"] == r_code, got   # the source has no model: as before
    assert row["model"], "the run records its model, which the next follow-up compares"
    p.db.x("UPDATE runs SET model=? WHERE id=?", (row["model"], r_code))
    assert start()[2]["how"] == "resume"   # the same model: it resumes
    p.db.x("UPDATE runs SET model=? WHERE id=?", ("some-other-model", r_code))
    argv, prompt, got, row = start()
    assert got["how"] == "fork" and f"run {r_code} ran on some-other-model" in got["why"], got
    assert prompt.startswith(ctxfork.FORK_HEAD) and ctxfork.RESUME_HEAD not in prompt
    assert f"This task continues #{code}" in prompt and "HANDOFF: half of it done" in prompt
    copy = cfg_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(p.root)) / f"{got['session']}.jsonl"
    assert "OTHER MODEL'S HISTORY" not in copy.read_text()
    assert argv[argv.index("--resume") + 1] == got["session"] != s_code


_CODEX_COORD_TEXT = "# Role\nYou coordinate.\nThis session has no tools: no files, shell, ssh or web; only your answer."


def _dev(*texts):
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": t} for t in texts]}


def _codex_rollout_with_instructions(home, sid, cwd="/coord"):
    """A Codex coordinator rollout as `codex exec` saves it: the harness's developer instructions next to
    Codex's own <...> blocks, a compaction whose histories carry them again, then a finished turn."""
    path = _fork_codex_rollout(home, sid, cwd)
    rows = [json.loads(x) for x in path.read_text().split("\n")[:4]]
    dev = [{"type": "response_item", "payload": _dev(_CODEX_COORD_TEXT, "<skills_instructions>skills</skills_instructions>")},
           {"type": "response_item", "payload": _dev("<multi_agent_role>root</multi_agent_role>")},
           {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                 "content": [{"type": "input_text", "text": "# a user digest"}]}}]
    compacted = {"type": "compacted", "payload": {"message": "", "replacement_history": [_dev(_CODEX_COORD_TEXT)],
                                                  "guardian_history": [{"items": [_dev(_CODEX_COORD_TEXT)]}]}}
    path.write_text("\n".join(json.dumps(r) for r in rows[:1] + dev + rows[1:3] + [compacted] + rows[3:]) + "\n")
    return path


def test_codex_own_instructions_replace_the_sessions_harness_text_everywhere(monkeypatch, tmp_path):
    """`codex exec resume` keeps the rollout's developer messages and takes no new
    developer_instructions, so a worker forked from a coordinator without tools ran under "This session has
    no tools". The run's own text replaces the harness's blocks (top level and inside compactions); Codex's
    own <...> blocks, user messages and the source session stay; Claude takes each launch's system prompt."""
    from ttp.providers import get_provider as get
    codex = get("codex")
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sid, new = str(uuid.uuid4()), str(uuid.uuid4())
    src = _codex_rollout_with_instructions(home, sid)
    before = src.read_bytes()
    own = {"CODEX_HOME": str(tmp_path / "run-home")}
    assert codex.fork_session(sid, "/run", own, new) == ""
    worker = "# WORKER RULES\nuse your tools"
    assert codex.own_instructions(new, "/run", own, worker) == ""
    [copy] = list((tmp_path / "run-home" / "sessions").glob(f"*/*/*/rollout-*-{new}.jsonl"))
    text = copy.read_text()
    assert "no tools" not in text and text.count("WORKER RULES") == 3   # top level, replacement and guardian
    assert "<skills_instructions>" in text and "<multi_agent_role>" in text and "# a user digest" in text
    assert copy.stat().st_mode & 0o777 == 0o600 and src.read_bytes() == before
    rows = [json.loads(x) for x in text.splitlines()]
    assert rows[-1]["payload"]["type"] == "task_complete"
    # Twice is the same; a message holding the harness text twice keeps the run's text once, and its
    # other parts stay.
    assert codex.own_instructions(new, "/run", own, worker) == "" and copy.read_text().count("WORKER RULES") == 3
    two = str(uuid.uuid4())
    path = _fork_codex_rollout(home, two)
    path.write_text(json.dumps({"type": "response_item", "payload": _dev("# a", "<x>", "# a", "# b")}) + "\n" + '{"partial')
    assert codex.own_instructions(two, "/", None, worker) == ""
    lines = path.read_text().split("\n")
    assert [c["text"] for c in json.loads(lines[0])["payload"]["content"]] == [worker, "<x>", "# b"]
    assert lines[-1] == '{"partial'   # a line still being written stays as it was
    assert codex.own_instructions(str(uuid.uuid4()), "/", None, worker) == ""   # no session here: nothing to do
    bare = str(uuid.uuid4())
    _fork_codex_rollout(home, bare)
    assert "no developer instructions" in codex.own_instructions(bare, "/", None, worker)
    assert get("claude").own_instructions(sid, "/run", None, worker) == "" and src.read_bytes() == before


def test_codex_own_instructions_keep_codexs_memory_block(monkeypatch, tmp_path):
    """Codex appends its own "## Memory" block (no "<") to the developer
    message after the harness text. The swap replaces only the harness text, at top level and inside
    compactions; the Memory block, Codex's <...> blocks and their order stay exactly as they were."""
    from ttp.providers import get_provider as get
    codex = get("codex")
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sid, new = str(uuid.uuid4()), str(uuid.uuid4())
    path = _fork_codex_rollout(home, sid)
    memory = "## Memory\n\nYou have notes from earlier sessions.\n- prefer short answers"
    msg = _dev(_CODEX_COORD_TEXT, memory, "<skills_instructions>skills</skills_instructions>")
    rows = [json.loads(x) for x in path.read_text().split("\n")[:4]]
    compacted = {"type": "compacted", "payload": {"message": "", "replacement_history": [msg],
                                                  "guardian_history": [{"items": [msg]}]}}
    alone = _dev("  " + memory)   # a message holding only Codex's Memory block: nothing of ours to replace
    path.write_text("\n".join(json.dumps(r) for r in rows[:1] + [{"type": "response_item", "payload": msg},
                                                                  {"type": "response_item", "payload": alone}]
                              + rows[1:3] + [compacted] + rows[3:]) + "\n")
    before = path.read_bytes()
    own = {"CODEX_HOME": str(tmp_path / "run-home")}
    assert codex.fork_session(sid, "/run", own, new) == ""
    worker = "# WORKER RULES\nuse your tools"
    assert codex.own_instructions(new, "/run", own, worker) == ""
    [copy] = list((tmp_path / "run-home" / "sessions").glob(f"*/*/*/rollout-*-{new}.jsonl"))
    text = copy.read_text()
    assert "no tools" not in text and "You coordinate" not in text and text.count("WORKER RULES") == 3
    want = [worker, memory, "<skills_instructions>skills</skills_instructions>"]
    got = []

    def walk(node):
        if isinstance(node, dict) and node.get("role") == "developer":
            got.append([c["text"] for c in node["content"]])
        elif isinstance(node, (list, dict)):
            for x in (node if isinstance(node, list) else node.values()):
                walk(x)
    for line in text.splitlines():
        walk(json.loads(line))
    assert got == [want, ["  " + memory], want, want], got   # top level, alone, replacement, guardian
    assert path.read_bytes() == before   # the coordinator's session is never written
    assert codex.own_instructions(new, "/run", own, worker) == "" and copy.read_text() == text   # twice is the same


def test_codex_worker_runs_start_with_their_own_instructions_and_the_coordinator_keeps_its(env, monkeypatch, tmp_path):
    """A Codex worker forked from a Codex coordinator, a follow-up resuming that worker's
    session and the worker's own continued session all run under the worker's system prompt with none
    of the coordinator-only text; a Codex coordinator run keeps its own."""
    from ttp import coordsession, ctxfork
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    _fork_fake_codex(tmp_path, monkeypatch)
    p, d, _cfg, _run = _fork_daemon(env, monkeypatch, tmp_path, provider="codex")
    csid = str(uuid.uuid4())
    coord_src = _codex_rollout_with_instructions(home, csid, str(p.base))
    p.db.set_kv(coordsession.KEY, {"id": csid, "provider": "codex", "context_tokens": 7000})
    worker = "# WORKER RULES\nuse your tools and write result.json"

    def start(tid, **kw):
        rid = d.start_run("worker", "TASK PROMPT", "codex", "standard", str(p.root), task=p.db.task(tid),
                          append_system=worker, **kw)
        argv = json.loads((p.runs / str(rid) / "run.json").read_text())["argv"]
        got = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"] or "{}").get("coord_context")
        [path] = [f for f in tmp_path.rglob(f"rollout-*-{got['session']}.jsonl")]
        start.prompt = (p.runs / str(rid) / "prompt.md").read_text()
        return argv, got, path.read_text()

    tid = p.db.add_task("the change", "do it", kind="code", origin="user")
    argv, got, text = start(tid)
    assert got["how"] == "fork" and argv[argv.index("resume") + 1] == got["session"], (got, argv)
    assert "no tools" not in text and "WORKER RULES" in text and "<multi_agent_role>" in text
    assert "This session has no tools" in coord_src.read_text()   # the coordinator's session is untouched
    # The prompt overrides the coordinator's rules the copy may still hold and
    # carries the worker's own, once, as a shaped Claude fork's does (forks without it wrote no result).
    lead, rest = start.prompt.split("TASK PROMPT", 1)[0], start.prompt.split("TASK PROMPT", 1)[1]
    assert lead.startswith(ctxfork.FORK_HEAD) and "are the coordinator's and do not apply" in lead
    assert start.prompt.count("WORKER RULES") == 1 and "WORKER RULES" in lead, start.prompt
    _argv, again, text = start(tid, resume=got["session"])   # its own session, continued
    assert again["how"] == "resume" and "no tools" not in text and "WORKER RULES" in text
    assert "do not apply" not in start.prompt   # its own session held the worker's rules already
    # A follow-up resumes a copy of an earlier run's session (whatever it held): it gets its own text too.
    _ok_run(p, tid, csid, provider="codex", ended=time.time() - 60)
    hop = p.db.add_task("continue: the change", "the rest", kind="code", origin="coordinator",
                        labels=[f"continues:{tid}"])
    _argv, follow, text = start(hop)
    assert follow["how"] == "resume" and "no tools" not in text and "WORKER RULES" in text, follow
    # A coordinator run keeps the coordinator's instructions, and no worker start rewrote its session.
    rid = d.start_run("coordinator", "decide", "codex", "standard", str(p.base), read_only=True,
                      append_system=_CODEX_COORD_TEXT)
    argv = json.loads((p.runs / str(rid) / "run.json").read_text())["argv"]
    assert any(a.startswith("developer_instructions=") and "This session has no tools" in a for a in argv)
    assert coord_src.read_text().count("This session has no tools") == 3


def test_the_launch_role_check_knows_the_coordinators_own_rules_and_no_worker_prompt_has_one():
    """The model-free launch-role check matches the coordinator prompts' own tool and answer
    rules, so a template edit cannot silently disarm it; no worker, reviewer or other prompt carries one."""
    from ttp import ctxfork
    prompts = pathlib.Path(ctxfork.__file__).resolve().parents[2] / "template" / "prompts"
    session = (prompts / "coordinator-session.md").read_text()
    assert all(rule in session for rule in ctxfork.COORD_TOOL_RULES)
    assert ctxfork.COORD_ANSWER_RULE in (prompts / "coordinator.md").read_text()
    for path in prompts.glob("*.md"):
        if not path.name.startswith("coordinator"):
            assert ctxfork.coord_only([path.read_text()]) == "", path.name


def test_a_codex_worker_fork_that_keeps_the_coordinators_rules_starts_from_the_disk_block(env, monkeypatch, tmp_path):
    """Two workers forked from a Codex coordinator session without tools handed off having run
    nothing, under its "This session has no tools". Where the copied rollout still carries a coordinator-only
    rule after the run's own instructions went in, the launch takes the disk block, checked model-free
    before the agent starts: no resume, the run's own developer instructions, the reason in its note."""
    from ttp import coordsession, ctxfork
    from ttp.providers import codex as cmod
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    _fork_fake_codex(tmp_path, monkeypatch)
    p, d, _cfg, _run = _fork_daemon(env, monkeypatch, tmp_path, provider="codex")
    csid = str(uuid.uuid4())
    _codex_rollout_with_instructions(home, csid, str(p.base))
    p.db.set_kv(coordsession.KEY, {"id": csid, "provider": "codex", "context_tokens": 7000})
    worker = "# WORKER RULES\nuse your tools and write result.json"
    # A Codex whose rollout the swap does not reach (another layout, another nesting).
    monkeypatch.setattr(cmod.Codex, "own_instructions", lambda self, *a: "")
    tid = p.db.add_task("the change", "do it", kind="code", origin="user")
    rid = d.start_run("worker", "TASK PROMPT", "codex", "standard", str(p.root), task=p.db.task(tid),
                      append_system=worker)
    argv = json.loads((p.runs / str(rid) / "run.json").read_text())["argv"]
    got = json.loads(p.db.one("SELECT note FROM runs WHERE id=?", (rid,))["note"] or "{}")["coord_context"]
    assert got["how"] == "disk" and "This session has no tools" in got["role_gap"] and "session" not in got, got
    assert "resume" not in argv and (p.runs / str(rid) / "prompt.md").read_text().startswith(ctxfork.DISK_HEAD)
    assert not ctxfork.coord_only(argv) and any("WORKER RULES" in a for a in argv), argv


def test_every_providers_worker_launch_from_the_coordinators_session_carries_the_worker_role(env, monkeypatch, tmp_path):
    """On each provider path the harness ships: a worker started while the coordinator has a
    session gets either a copy it can run its own role in or the disk block, and the launch-role check
    refuses a copy whose instructions carry a coordinator-only rule on every provider."""
    from ttp import coordsession, ctxfork
    from ttp.providers import all_providers
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    names = sorted({prov.name for prov in all_providers()})
    assert {"claude", "codex", "cursor", "chat"} <= set(names), names
    for name in names:
        prov = next(x for x in all_providers() if x.name == name)
        p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 5000})
        got = ctxfork.prepare(p, d.cfg, prov, name, str(p.root), None)
        assert got["how"] in ("fork", "disk"), (name, got)
        assert not ctxfork.coord_only([got.get("lead", "")]), name
        fake = {"how": "fork", "session": str(uuid.uuid4())}
        assert ctxfork.own_role(prov, fake, str(p.root), None, "# WORKER RULES") == "", name
        assert "This session has no tools" in ctxfork.own_role(prov, fake, str(p.root), None,
                                                              "# WORKER RULES\nThis session has no tools."), name
        prov.session_instructions = lambda *a: [_CODEX_COORD_TEXT]   # a session keeping the coordinator's
        assert "no tools" in ctxfork.own_role(prov, fake, str(p.root), None, "# WORKER RULES"), name


def test_a_run_that_did_no_work_under_the_coordinators_role_is_not_retried_the_same_way(env, monkeypatch, tmp_path):
    """A worker that handed off having run nothing because it got the coordinator's role
    (no tools, its {"actions"} answer) is marked; a copied session's task restarts from the disk block, and
    a run with no copy, which would start the same way again, is not retried or topped up."""
    from ttp import coordsession, ctxfork
    from ttp.daemon import Daemon
    from ttp.providers.base import RunUsage
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 5000})
    said = "Nothing was run: this session has no tools under the coordinator-only instructions."
    assert ctxfork.role_miss("", {"status": "failed", "summary": said})
    assert ctxfork.role_miss('{"actions": []}', None) and not ctxfork.role_miss('{"actions": []}', {"status": "done"})
    assert not ctxfork.role_miss("", {"status": "failed", "summary": "the build failed: no tools package on the box"})

    def finish(note, handoff=None, final=""):
        tid = p.db.add_task(f"t {uuid.uuid4().hex[:6]}", "do it", kind="code", origin="user")
        p.db.update_task(tid, status="running")
        run_dir = tmp_path / f"run-{tid}"
        run_dir.mkdir()
        if handoff:
            (run_dir / "result.json").write_text(json.dumps(handoff))
        rid = p.db.x("INSERT INTO runs(task, role, provider, started, ended, status, note) VALUES(?,?,?,?,?,?,?)",
                     (tid, "worker", "claude", time.time() - 60, time.time(), "ok",
                      json.dumps({**note, "role_miss": "x"})))
        Daemon(p.base)._finish_worker({"id": rid, "task": tid, "role": "worker", "note": json.dumps(note)},
                                      RunUsage(cost_usd=0.5, final_text=final), "ok", run_dir)
        return tid, p.db.task(tid)

    # No copied session: the same start again would repeat it, so the task fails with the reason.
    for handoff, final in (({"status": "failed", "summary": said}, ""), (None, '{"actions": []}')):
        tid, t = finish({ctxfork.KEY: {"how": "disk"}}, handoff, final)
        assert t["status"] == "failed" and "not retried" in t["result"], (t["status"], t["result"])
    # A fork: retried, and the next start takes the disk block, not the same fork.
    tid, t = finish({ctxfork.KEY: {"how": "fork", "session": "s"}}, {"status": "failed", "summary": said})
    assert t["status"] == "queued", t["status"]
    from ttp.providers import get_provider
    got = ctxfork.prepare(p, d.cfg, get_provider("claude"), "claude", str(p.root), None, task=tid)
    assert got["how"] == "disk" and "coordinator's role" in got["why"], got

    # The retry gets the hand-off rule last, saying why; a second role miss of a fork is not retried again.
    assert ctxfork.role_misses(p, tid) == 1 and "result.json" in ctxfork.handoff_tail(ctxfork._role_missed(p, tid))
    assert ctxfork.handoff_tail("x").startswith("Your task's last run ended under the coordinator's role (x)")
    p.db.update_task(tid, status="running")
    rid = p.db.x("INSERT INTO runs(task, role, provider, started, ended, status, note) VALUES(?,?,?,?,?,?,?)",
                 (tid, "worker", "claude", time.time() - 60, time.time(), "ok",
                  json.dumps({ctxfork.KEY: {"how": "fork", "session": "s2"}, "role_miss": "x"})))
    run_dir = tmp_path / f"run-{tid}-2"
    run_dir.mkdir()
    Daemon(p.base)._finish_worker({"id": rid, "task": tid, "role": "worker",
                                   "note": json.dumps({ctxfork.KEY: {"how": "fork", "session": "s2"}})},
                                  RunUsage(cost_usd=0.5, final_text='{"actions": []}'), "ok", run_dir)
    t = p.db.task(tid)
    assert t["status"] == "failed" and "not retried again" in t["result"], (t["status"], t["result"])


def test_a_forked_worker_that_compacts_uses_its_own_role_and_never_the_coordinators_answer_shape(env, monkeypatch, tmp_path):
    """Upstream note 8c27bc648ed1d864: a forked worker ran under the coordinator's compaction rules and
    answer schema, so its auto-compact wrote a coordinator summary and its run ended with the
    coordinator's StructuredOutput {"actions"} object. The fork never carries the coordinator's answer
    schema or compaction instructions: the worker's lead names its own compaction rule, its argv carries
    no --json-schema, and a mid-run compaction records the run's own role, not the coordinator's."""
    from ttp import coordsession, ctxfork
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path, provider="fake")
    monkeypatch.undo()   # the Popen stub of the helper is undone: this run's runner is a real process
    sid = str(uuid.uuid4())
    (cfg_dir / "projects").mkdir(parents=True, exist_ok=True)   # the fake reads transcripts from TTP_FAKE_SESSIONS
    sessions = tmp_path / "fake-sessions"
    sessions.mkdir()
    monkeypatch.setenv("TTP_FAKE_SESSIONS", str(sessions))
    # A saved coordinator transcript: the worker's run forks it (Fake.fork_session copies the file).
    (sessions / f"{sid}.jsonl").write_text(json.dumps({"role": "coordinator", "prompt": "wake 1"}) + "\n")
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "fake", "context_tokens": 5000})
    p.set_config("budget.compact_window_tokens", {"light": 100000, "standard": 150000, "deep": 200000})
    # The fake worker's own summary of its context, as its agent compaction would write one.
    monkeypatch.setenv("TTP_FAKE_AGENT_COMPACTS", "1")
    monkeypatch.setenv("TTP_FAKE_CONTEXT", "200000")   # past the window: it compacts mid-run
    monkeypatch.setenv("TTP_FAKE_COMPACT_SUMMARY", "fake worker summary")
    tid = p.db.add_task(f"t {uuid.uuid4().hex[:6]}", "do the one thing", kind="code", origin="user")
    rid = d.start_run("worker", f"TASK PROMPT {tid}", "fake", "standard", str(p.root), task=p.db.task(tid),
                      append_system="# WORKER RULES\nwrite result.json")
    # The start: a fork of the coordinator's transcript with no answer schema of the coordinator's.
    spec = json.loads((p.runs / str(rid) / "run.json").read_text())
    row = p.db.one("SELECT note, session_id FROM runs WHERE id=?", (rid,))
    ctx = json.loads(row["note"] or "{}").get("coord_context") or {}
    assert ctx["how"] == "fork" and ctx["session"] == row["session_id"] != sid
    assert "--json-schema" not in spec["argv"] and "CompactBoundary" not in spec["argv"]
    prompt = (p.runs / str(rid) / "prompt.md").read_text()
    assert ctxfork.COMPACT_LEAD in prompt or ctxfork.COMPACT_LEAD[:40] in prompt
    assert "StructuredOutput" not in prompt
    assert (sessions / f"{row['session_id']}.jsonl").exists(), "the fork copied the transcript"
    _finish_runs(p, d)   # reap it: the fork's runner is a real process here (no Proc stub on this path)
    assert p.db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "ok"
    # Its hand-off is its own channel: result.json, read off disk; never the coordinator's answer shape.
    result = json.loads((p.runs / str(rid) / "result.json").read_text())
    assert result["status"] == "done" and p.db.task(tid)["status"] in ("done", "review")
    assert not ctxfork.role_miss(json.dumps(result), None)
    # A mid-run compaction of the forked session is the run's own, never the coordinator's session_note.
    out = json.loads((p.runs / str(rid) / "output.jsonl").read_text())
    assert out.get("subtype") == "compact_boundary" and out.get("summary") == "fake worker summary"


def test_no_worker_or_reviewer_run_of_any_provider_gets_the_coordinators_answer_schema_or_tool(env, monkeypatch, tmp_path):
    """Upstream note 3faa1c4e81d3e26b: no worker or reviewer path on any provider may give the run
    the coordinator's StructuredOutput tool or its answer schema. start_run passes a schema only for
    the coordinator role, and the shaped fork injects none: a worker's argv on every provider that
    takes a schema flag carries no schema flag, and its prompt tells it to call no StructuredOutput."""
    from ttp import coordsession, ctxfork
    from ttp.daemon import Daemon
    from ttp.providers import get_provider
    p, d, cfg_dir, _run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    tid = p.db.add_task(f"t {uuid.uuid4().hex[:6]}", "do the one thing", kind="code", origin="user")
    flags = ("--json-schema", "--output-schema")
    for provider in ("claude", "codex", "fake"):   # the providers whose build() takes a schema flag
        rid = d.start_run("worker", "TASK PROMPT", provider, "standard", str(p.root), task=p.db.task(tid),
                          append_system="# WORKER RULES")
        argv = json.loads((p.runs / str(rid) / "run.json").read_text())["argv"]
        assert not [a for a in argv if any(a == f or a.startswith(f) for f in flags)], (provider, argv)
        prompt = (p.runs / str(rid) / "prompt.md").read_text()
        assert "StructuredOutput" not in prompt and '{"actions"' not in prompt, provider
    # The coordinator alone gets the schema: its StructuredOutput tool never reaches a worker's tools.
    got = get_provider("claude").build(role="coordinator", model="", effort="medium", cwd=str(p.root),
                                       budget_usd=1, read_only=True, schema=coordsession.schema(),
                                       restrictions={})[0]
    assert "--json-schema" in got
    worker = get_provider("claude").build(role="worker", model="", effort="medium", cwd=str(p.root),
                                          budget_usd=1, read_only=False, schema=None, restrictions={})[0]
    assert "--json-schema" not in worker and "StructuredOutput" not in json.dumps(worker)
    assert ctxfork.handoff_tail() == ctxfork.HANDOFF_TAIL
    # A forked run's prompt never carries an instruction to call StructuredOutput with an actions object.
    for text in (ctxfork.fork_lead(), ctxfork.shared_lead("X"), ctxfork.HANDOFF_TAIL):
        assert "StructuredOutput" not in text and '{"actions"' not in text, text[:60]


def test_a_task_run_never_attaches_to_the_coordinators_live_session(env, monkeypatch, tmp_path):
    """A worker or reviewer starts from a copy under its own new id, never the coordinator's session id,
    even when the session it is told to resume is the coordinator's (a fork whose summary claimed the
    coordinator's role, upstream note 1fa82f20767cbe4c)."""
    from ttp import coordsession
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path, copy=False)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    for role in ("worker", "reviewer"):
        for resume in (None, sid):
            argv, _prompt, got, session = run(role, resume=resume)
            assert got["how"] == "fork" and session and session != sid, (role, resume, got)
            assert argv[argv.index("--resume") + 1] == session and sid not in argv
    own = str(uuid.uuid4())   # a lost run still continues its own session
    assert run(resume=own)[3] == own


def _compacts(path, n):
    with open(path, "a") as f:
        for _ in range(n):
            f.write(json.dumps({"type": "system", "subtype": "compact_boundary",
                                "compact_metadata": {"trigger": "auto", "pre_tokens": 170000}}) + "\n")


def test_a_compacted_task_run_gets_its_role_and_task_again_on_every_provider(env, monkeypatch, tmp_path):
    """After a task run's agent compacts its context (a fork can compact before its own prompt is read,
    its summary then speaking as the coordinator), the harness restates its role and task model-free:
    Claude Code by its SessionStart compact hook, every provider by the run watch's update, once each."""
    from ttp import coordsession, hook, rolerestore
    from ttp.providers import claude, get_provider
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    run("worker")
    row = p.db.one("SELECT id, task FROM runs ORDER BY id DESC LIMIT 1")
    rid, tid = row["id"], row["task"]
    run_dir = p.runs / str(rid)
    body = (run_dir / rolerestore.ROLE_FILE).read_text()
    title = p.db.task(tid)["title"]
    assert f"worker run of project {p.name} on task #{tid} (code): {title}." in body
    assert "do the one thing" in body and "result.json" in body and "You are not the coordinator" in body
    assert "hands-on manager" not in body and "You are the coordinator" not in body
    # Claude Code: the hook's added context follows the summary; other starts get nothing.
    hooks = claude.hook_settings()["hooks"]["SessionStart"]
    assert hooks[0]["matcher"] == "compact" and hooks[0]["hooks"][0]["command"].endswith(" SessionStart")
    monkeypatch.setenv("TTP_RUN_DIR", str(run_dir))
    out = io.StringIO()
    for source, want in (("startup", ""), ("compact", body.strip())):
        out.seek(0), out.truncate()
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart", "source": source})))
        monkeypatch.setattr(sys, "stdout", out)
        assert hook.main(["hook", "SessionStart"]) == 0
        got = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"] if out.getvalue() else ""
        assert got == want, source
    assert rolerestore.restated(run_dir) == 1
    assert rolerestore.hook_output(tmp_path) is None   # a run without the file (the coordinator's)
    # The run watch: the hook already restated the first compaction; the second gets one update.
    steer = run_dir / hook.STEER_FILE
    live = {"runs": {str(rid): {"run": rid, "role": "worker", "provider": "fake", "started": time.time() - 60}}}
    _compacts(run_dir / "output.jsonl", 1)
    assert rolerestore.check(p, live) == [] and not steer.exists()
    _compacts(run_dir / "output.jsonl", 1)
    assert rolerestore.check(p, live) == [rid] and rolerestore.check(p, live) == []
    assert steer.read_text().count("You are not the coordinator") == 1 and f"task #{tid}" in steer.read_text()
    assert rolerestore.check(p, {"runs": {str(rid): {**live["runs"][str(rid)], "ended": time.time()}}}) == []
    # Codex shows compactions in its saved rollout, counted from the run's start (a forked rollout also
    # holds the copied session's).
    home, thread = tmp_path / "codex-home", str(uuid.uuid4())
    path = _fork_codex_rollout(home, thread)
    path.write_text("\n".join(json.dumps({"type": "compacted", "timestamp": t, "payload": {}})
                              for t in ("2026-11-08T09:00:00.000Z", "2026-11-08T11:00:00.000Z")) + "\n")
    stream = tmp_path / "codex-out.jsonl"
    stream.write_text(json.dumps({"type": "thread.started", "thread_id": thread}) + "\n")
    codex = get_provider("codex")
    since = datetime.datetime(2026, 11, 8, 10, tzinfo=datetime.timezone.utc).timestamp()
    assert codex.compactions(stream, {"CODEX_HOME": str(home)}, since=since) == 1
    assert codex.compactions(stream, {"CODEX_HOME": str(home)}) == 2
    assert get_provider("claude").compactions(run_dir / "output.jsonl") == 2


def test_fork_session_copies_from_the_last_compaction_without_parsing_the_lines_before_it(monkeypatch, tmp_path):
    """The copy starts at the last compaction before the last whole answer; a compaction after that
    answer is dropped with the partial tail, and the lines before the copied compaction are never parsed."""
    from ttp.providers import get_provider as get
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    claude, sid = get("claude"), str(uuid.uuid4())
    folder = tmp_path / "cfg" / "projects" / "-src"
    folder.mkdir(parents=True)
    boundary = json.dumps({"type": "system", "subtype": "compact_boundary", "sessionId": sid})
    answer = _fork_line("assistant", sid, [{"type": "text", "text": "ok"}])
    old = [_fork_line("user", sid, f"old {i}") for i in range(50)]
    (folder / f"{sid}.jsonl").write_text("\n".join(
        [*old, boundary, _fork_line("user", sid, "wake"), answer, boundary, _fork_line("user", sid, "late")]) + "\n")
    parsed = []
    real = json.loads
    monkeypatch.setattr(json, "loads", lambda s, *a, **k: parsed.append(s) or real(s, *a, **k))
    new = str(uuid.uuid4())
    assert claude.fork_session(sid, "/w", None, new, src_cwd="/src") == ""
    monkeypatch.setattr(json, "loads", real)
    rows = [json.loads(x) for x in (tmp_path / "cfg" / "projects" / "-w" / f"{new}.jsonl").read_text().splitlines()]
    assert [(r["type"], r.get("subtype")) for r in rows] == \
        [("system", "compact_boundary"), ("user", None), ("assistant", None)]
    assert {r["sessionId"] for r in rows} == {new}
    assert not set(old) & set(parsed)


def _copy_transcript(cfg_dir, cwd, sid, tokens=9000):
    """A coordinator session after a headless /compact: a boundary, its summary and bookkeeping rows."""
    folder = cfg_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sid}.jsonl"
    path.write_text("\n".join([
        _fork_line("user", sid, "old"), _fork_line("assistant", sid, [{"type": "text", "text": "old"}]),
        json.dumps({"type": "system", "subtype": "compact_boundary", "sessionId": sid,
                    "compactMetadata": {"post_tokens": tokens}}),
        _fork_line("user", sid, "SUMMARY of the coordinator's session", isCompactSummary=True),
        _fork_meta("attachment", sid), _fork_meta("cost-state", sid)]) + "\n")
    return path


def test_a_compacted_copy_forks_at_its_summary_not_the_rows_before_the_compaction(monkeypatch, tmp_path):
    from ttp.providers import get_provider as get
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    sid, new = str(uuid.uuid4()), str(uuid.uuid4())
    _copy_transcript(tmp_path / "cfg", "/src", sid)
    assert get("claude").fork_session(sid, "/w", None, new, src_cwd="/src") == ""
    rows = [json.loads(x) for x in (tmp_path / "cfg" / "projects" / "-w" / f"{new}.jsonl").read_text().splitlines()]
    assert [(r["type"], r.get("subtype")) for r in rows] == [("system", "compact_boundary"), ("user", None)]
    assert rows[-1]["isCompactSummary"] is True


def _stub_compaction(monkeypatch, claude, *, post=5800, total=3.1, fail=False):
    """subprocess.run as `claude -p /compact`: it prints the stream and compacts the resumed copy."""
    calls = []

    def fake(argv, **kw):
        calls.append(argv)
        out = [json.dumps({"type": "system", "subtype": "compact_boundary",
                           "compact_metadata": {"pre_tokens": 198000, "post_tokens": post}})] if not fail else []
        out.append(json.dumps({"type": "result", "total_cost_usd": total, "usage": {
            "input_tokens": 1000, "output_tokens": 500, "cache_read_input_tokens": 100000,
            "cache_creation_input_tokens": 0}, "modelUsage": {"claude-opus-4-5": {}}}))
        return subprocess.CompletedProcess(argv, 0, "\n".join(out).encode(), b"boom" if fail else b"")
    monkeypatch.setattr(claude.subprocess, "run", fake)
    return calls


def test_compact_copy_forks_the_session_runs_one_headless_compaction_and_returns_its_usage(monkeypatch, tmp_path):
    from ttp.providers import claude as cl, get_provider as get
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    prov, sid, new = get("claude"), str(uuid.uuid4()), str(uuid.uuid4())
    _fork_transcript(tmp_path / "cfg", "/src", sid)
    calls = _stub_compaction(monkeypatch, cl)
    got = prov.compact_copy(sid, "/src", None, new, "keep the orders", src_cwd="/src", model="opus[1m]")
    assert got["tokens"] == 5800 and got["usage"].input_tokens == 1000 and got["usage"].cache_read_tokens == 100000
    argv = calls[0]
    assert argv[1:4] == ["-p", "/compact keep the orders", "--resume"] and argv[4] == new
    assert argv[argv.index("--model") + 1] == "opus[1m]"   # the session's own model, so a 1M window fits
    assert prov.session_size(new, "/src") > 0 and prov.session_size(sid, "/src") > 0
    # No boundary in the stream: nothing was compacted, and the copy is no copy.
    _stub_compaction(monkeypatch, cl, fail=True)
    assert "not compacted" in prov.compact_copy(sid, "/src", None, str(uuid.uuid4()), src_cwd="/src")["error"]
    # A source that is not on disk fails before any run.
    assert prov.compact_copy(str(uuid.uuid4()), "/src", None, str(uuid.uuid4()), src_cwd="/src")["error"]
    prov.drop_session(new, "/src")
    assert prov.session_size(new, "/src") == 0


def _copy_state(p, cfg_dir, cwd, src_id, **extra):
    """A built copy on disk and in the state file, made from coordinator session `src_id`."""
    from ttp import forkcopy
    from ttp.providers import get_provider as get
    copy = str(uuid.uuid4())
    _copy_transcript(cfg_dir, cwd, copy)
    st = {"src": src_id, "src_size": get("claude").session_size(src_id, str(cwd)), "copy": copy, "tokens": 9000,
          "built": time.time(), **extra}
    forkcopy._write_copy_state(p, st)
    return st


def test_the_copy_is_reused_until_the_session_changes_grows_or_ages_and_rebuilt_early(env, monkeypatch, tmp_path):
    from ttp import forkcopy
    from ttp.providers import get_provider as get
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    prov, sid = get("claude"), str(uuid.uuid4())
    src = _fork_transcript(cfg_dir, p.base, sid)
    cfg, now = p.config(), time.time()
    assert forkcopy.usable(p, cfg, prov, None, sid, now) == (None, True)   # none built yet
    st = _copy_state(p, cfg_dir, p.base, sid)
    got, rebuild = forkcopy.usable(p, cfg, prov, None, sid, now)
    assert got["copy"] == st["copy"] and not rebuild   # a hit: no model call, nothing to build
    assert forkcopy.usable(p, cfg, prov, None, str(uuid.uuid4()), now)[0] is None   # another session: a miss
    src.write_text(src.read_text() + "x" * 1_000_000)   # a busy coordinator's minutes of growth: still used, no rebuild
    got, rebuild = forkcopy.usable(p, cfg, prov, None, sid, now)
    assert got["copy"] == st["copy"] and not rebuild
    src.write_text(src.read_text() + "x" * 16_000_000)   # past the limit: no use
    assert forkcopy.usable(p, cfg, prov, None, sid, now) == (None, True)   # past the limit: a build is wanted
    _copy_state(p, cfg_dir, p.base, sid, built=now - 3000)   # past half the age: reuse, rebuild
    got, rebuild = forkcopy.usable(p, cfg, prov, None, sid, now)
    assert got and rebuild
    _copy_state(p, cfg_dir, p.base, sid, built=now - 4000)   # past the age
    assert forkcopy.usable(p, cfg, prov, None, sid, now) == (None, True)
    src.write_text("short\n")   # a session rewritten shorter than the copy's source is another session
    _copy_state(p, cfg_dir, p.base, sid, src_size=10_000)
    assert forkcopy.usable(p, cfg, prov, None, sid, now) == (None, True)


def test_a_non_numeric_copy_limit_reads_as_its_default_so_a_fresh_copy_is_still_used(env, monkeypatch, tmp_path):
    from ttp import coordsession, forkcopy
    from ttp.providers import get_provider as get
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    prov, sid, now = get("claude"), str(uuid.uuid4()), time.time()
    src = _fork_transcript(cfg_dir, p.base, sid)
    st = _copy_state(p, cfg_dir, p.base, sid, built=now - 60)   # a minute old, from a session that then grew
    src.write_text(src.read_text() + "x" * 1000)
    for key, field, bad in (("worker_fork_copy_bytes", "bytes", "200k"), ("worker_fork_copy_age_s", "age_s", "1h")):
        cfg = {"coordinator": {"session": {key: bad}}}
        assert forkcopy.copy_limits(cfg)[field] == coordsession.DEFAULTS[key]
        got, rebuild = forkcopy.usable(p, cfg, prov, None, sid, now)
        assert got["copy"] == st["copy"] and not rebuild, key   # a hit: no fresh compaction per fork


def _booked(p) -> float:
    from ttp import forkcopy
    return float(p.db.one("SELECT COALESCE(SUM(usd),0) s FROM ledger WHERE source=?", (forkcopy.SOURCE,))["s"])


def test_one_build_runs_at_a_time_a_failure_waits_and_a_good_one_replaces_the_old_copy(env, monkeypatch, tmp_path):
    from ttp import forkcopy
    from ttp.providers import claude as cl, get_provider as get
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    prov, sid, now = get("claude"), str(uuid.uuid4()), time.time()
    _fork_transcript(cfg_dir, p.base, sid)
    queued = []
    assert forkcopy.start_build(p, prov, None, sid, now, spawn=queued.append)
    assert forkcopy.building(p, now)
    assert not forkcopy.start_build(p, prov, None, sid, now + 5, spawn=queued.append)   # the second waits for it
    assert len(queued) == 1
    assert forkcopy.start_build(p, prov, None, sid, now + forkcopy.BUILD_STALE_S + 1, spawn=queued.append)   # a dead one
    queued.clear()
    _stub_compaction(monkeypatch, cl, fail=True)
    queued_fn = []
    forkcopy._write_copy_state(p, {})
    assert forkcopy.start_build(p, prov, None, sid, now, spawn=queued_fn.append)
    queued_fn[0]()   # the build thread's body: it fails and clears its marker
    st = forkcopy.read_copy_state(p)
    assert "building" not in st and st["error"] and not st.get("copy")
    assert _booked(p) > 0   # a failed compaction that ran is still spend, in the ledger the caps read
    # A build that raises is recorded too, and backs off like a failed one.
    forkcopy._write_copy_state(p, {})
    with monkeypatch.context() as m:
        m.setattr(prov, "compact_copy", lambda *a, **k: 1 / 0)
        assert "ZeroDivisionError" in forkcopy.build_copy(p, prov, None, sid)["error"] and forkcopy.read_copy_state(p)["error_at"]
    assert not forkcopy.start_build(p, prov, None, sid, time.time() + 5, spawn=queued.append)   # backed off
    assert forkcopy.start_build(p, prov, None, sid, time.time() + forkcopy.RETRY_S + 5, spawn=queued.append)
    # A good build keeps the copy and its cost, then a rebuild drops the older copy's file.
    forkcopy._write_copy_state(p, {})
    _stub_compaction(monkeypatch, cl, post=7000, total=2.9)
    first = forkcopy.build_copy(p, prov, None, sid)
    assert first["tokens"] == 7000 and first["src"] == sid and first["src_size"] > 0
    assert prov.session_size(first["copy"], str(p.base)) > 0
    second = forkcopy.build_copy(p, prov, None, sid)
    assert prov.session_size(first["copy"], str(p.base)) == 0 and prov.session_size(second["copy"], str(p.base)) > 0
    # Each of the three runs that compacted booked its own tokens at list price, never the session's running total.
    rows = p.db.q("SELECT usd FROM ledger WHERE source=?", (forkcopy.SOURCE,))
    assert len(rows) == 3 and len({round(r["usd"], 6) for r in rows}) == 1 and 0 < rows[0]["usd"] < 3.1
    assert p.db.spent_since(0) >= sum(r["usd"] for r in rows)   # counted by the caps


def test_a_worker_forks_the_compacted_copy_and_gets_what_is_newer_in_its_lead(env, monkeypatch, tmp_path):
    from ttp import coordsession, ctxfork, forkcopy
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 210000})
    st = _copy_state(p, cfg_dir, p.base, sid)
    started = []
    monkeypatch.setattr(forkcopy, "start_build", lambda *a, **k: started.append(a) or True)
    for role in ("worker", "reviewer"):
        argv, prompt, got, session = run(role)
        assert got["how"] == "fork" and got["compacted"] is True, got
        assert got["tokens"] == 9000   # the copy's size, not the session's 210000: a retry's top-up measures the copy
        assert argv[argv.index("--resume") + 1] == session != st["copy"]
        assert prompt.startswith(ctxfork.FORK_HEAD) and ctxfork.DISK_HEAD in prompt and "compacted into a summary" in prompt
        assert "## Order ledger" in prompt and prompt.rstrip().endswith(ctxfork.HANDOFF_TAIL)
        rows = [json.loads(x) for x in (cfg_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(p.root))
                                        / f"{session}.jsonl").read_text().splitlines()]
        assert [r["type"] for r in rows] == ["system", "user"] and {r["sessionId"] for r in rows} == {session}
        assert "--tools" not in argv   # the coordinator's tool set is not copied: no cache to share with the copy
        spec = json.loads((p.runs / str(p.db.one("SELECT MAX(id) m FROM runs")["m"]) / "run.json").read_text())
        assert int(spec["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]) > got["tokens"]   # the copy fits under the window
    assert not started   # a usable copy needs no build


def test_a_worker_with_no_usable_copy_starts_from_disk_with_no_compaction_and_starts_a_build(env, monkeypatch, tmp_path):
    from ttp import coordsession, forkcopy
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    started = []
    monkeypatch.setattr(forkcopy, "start_build", lambda *a, **k: started.append(a) or True)
    argv, prompt, got, session = run()
    assert got["how"] == "disk" and "--resume" not in argv and "compacted" not in got, got
    assert len(started) == 1
    # The copy file lost to a race: the same disk start.
    st = _copy_state(p, cfg_dir, p.base, sid)
    next(iter((cfg_dir / "projects").glob("*/" + st["copy"] + ".jsonl"))).unlink()
    started.clear()
    assert run()[2]["how"] == "disk" and len(started) == 1
    # Switched off, or a provider that cannot compact a copy: no build, the whole-session fork as before.
    started.clear()
    _copy_state(p, cfg_dir, p.base, sid)
    p.set_config("coordinator.session.worker_fork_copy", False)
    d.cfg = p.config()
    assert run()[2]["how"] == "fork" and not started
    p.set_config("coordinator.session.worker_fork_copy", True)
    d.cfg = p.config()
    from ttp.providers import get_provider as get
    monkeypatch.setattr(type(get("claude")), "fork_compact", False)
    assert run()[2]["how"] == "fork" and not started


def test_a_failure_in_the_copy_start_takes_the_disk_block_not_a_compaction(env, monkeypatch, tmp_path):
    from ttp import coordsession, ctxfork, forkcopy
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    _copy_state(p, cfg_dir, p.base, sid)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(forkcopy, "usable", boom)
    got = run()[2]
    assert got["how"] == "disk" and "disk full" in got["why"], got


def test_a_fast_growing_session_rebuilds_the_copy_once_per_half_age_not_per_growth(env, monkeypatch, tmp_path):
    from ttp import forkcopy
    from ttp.providers import get_provider as get
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    prov, sid, now = get("claude"), str(uuid.uuid4()), time.time()
    src = _fork_transcript(cfg_dir, p.base, sid)
    _copy_state(p, cfg_dir, p.base, sid, built=now)
    cfg, wanted = p.config(), []
    for minute in range(1, 61):   # 120 KB a minute for an hour; a worker starts every minute
        src.write_text(src.read_text() + "x" * 120_000)
        got, rebuild = forkcopy.usable(p, cfg, prov, None, sid, now + minute * 60)
        assert got, minute   # the copy serves every start of its hour
        if rebuild:
            wanted.append(minute)
    assert wanted and wanted[0] == 31   # no rebuild before half the age, however fast the session grew


def test_a_build_gets_the_coordinators_model_so_a_long_window_session_fits(env, monkeypatch, tmp_path):
    from ttp import coordsession, ctxfork, forkcopy
    p, d, cfg_dir, run = _fork_daemon(env, monkeypatch, tmp_path)
    sid = str(uuid.uuid4())
    _fork_transcript(cfg_dir, p.base, sid)
    p.db.set_kv(coordsession.KEY, {"id": sid, "provider": "claude", "context_tokens": 50000})
    monkeypatch.setattr(ctxfork, "coord_model", lambda p_: "opus[1m]")
    started = []
    monkeypatch.setattr(forkcopy, "start_build", lambda *a, **k: started.append(a) or True)
    run()
    assert started and started[0][-1] == "opus[1m]"
