# Tests of a pinned model that cannot take an input type (`capability_mismatch`, capability.py, its block in
# Daemon._finish_worker and its dispatch gate), of tests/test_tt_project_runtime.py, which runs this file in
# its own namespace (see _include_cases there): helpers, fixtures and imports come from that file.
from __future__ import annotations


def _failed_run(env, model, error="", rc=1, result=None):
    p = make(env)
    from ttp.daemon import Daemon
    tid = p.db.add_task("describe the screenshot", "s", kind="work", tier="light", origin="user")
    p.db.update_task(tid, status="running", **({"model": model} if model else {}))
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status) VALUES(?,?,?,?,?,'running')",
                 (tid, "worker", "claude", model or "", time.time()))
    run_dir = p.runs / str(rid)
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"budget_usd": 2.0, "timeout_s": 100}))
    out = [{"type": "result", "subtype": "error_during_execution", "is_error": True, "result": error}] if error else []
    (run_dir / "output.jsonl").write_text("".join(json.dumps(x) + "\n" for x in out))
    if result:
        (run_dir / "result.json").write_text(json.dumps(result))
    t0 = time.time() - 5
    Daemon(p.base).finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                              {"rc": rc, "started": t0, "ended": t0 + 5})
    return p, tid


def test_missing_input_reads_the_providers_omitted_and_unsupported_markers():
    from ttp.capability import missing_input
    assert missing_input("the tool returned [image omitted] for step 2") == "image"
    assert missing_input("[Audio omitted]") == "audio"
    assert missing_input("this model does not support video input") == "video"
    assert missing_input("pdf input is not supported by the endpoint") == "pdf"
    for text in ("", "the diff was omitted for length", "it does not support it", "the model does not support "
                 "streaming", "does not accept text input", "the image was omitted from the report", "all fine"):
        assert missing_input(text) == "", text


def test_needs_input_lines_and_declared_inputs_decide_a_task_the_model_lacks():
    from ttp import capability
    spec = "Goal: read the chart.\n- needs_input: Image, audio.\nneeds_input: image\nno needs_input: here"
    assert capability.needs_input(spec) == ["image", "audio"] and capability.needs_input(None) == []
    assert capability.needs_input("needs_input: image (the screenshots), and audio.") == ["image", "audio"]
    cfg = {"runner": {"model_inputs": {"made-up-a": ["image"], "made-up-b": ["text"], "made-up-c": []}}}
    task = {"model": "made-up-a", "spec": spec}
    assert capability.lacks(cfg, task) == "audio", "image is declared, audio is not"
    assert capability.lacks(cfg, {**task, "model": "made-up-b"}) == "image"
    for unknown in ({**task, "model": "made-up-c"}, {**task, "model": "made-up-d"}, {**task, "model": ""},
                    {"model": "made-up-b", "spec": "no input line"}):
        assert capability.lacks(cfg, unknown) == "", unknown   # an empty or missing declaration never blocks
    assert capability.lacks({}, task) == "" and capability.lacks({"runner": {}}, task) == ""
    assert capability.problem({"m": ["image"]}) == "" and capability.problem({}) == ""
    assert all(capability.problem(bad) for bad in ({"m": "image"}, ["image"], {"m": [1]}, {1: ["image"]}))


@pytest.mark.parametrize("said, rc", [("this model does not support image input", 1),
                                      ("bad request: this model does not support image input", 1),
                                      ("this model does not support image input", 0)],
                         ids=["failed", "request_error", "ok_without_hand_off"])
def test_a_pinned_model_that_missed_an_input_type_blocks_its_task_once_without_an_attempt(env, said, rc):
    p, tid = _failed_run(env, "made-up-model", said, rc=rc)
    task = p.db.task(tid)
    assert task["status"] == "blocked" and task["attempts"] == 0 and task["model"] == "made-up-model", task
    assert task["blocked_reason"].startswith("capability_mismatch:")
    assert "made-up-model" in task["blocked_reason"] and "image" in task["blocked_reason"]
    result = json.loads(task["result"])
    assert result["failure_class"] == "capability_mismatch" and result["missing_input"] == "image"
    events = p.db.q("SELECT * FROM events WHERE task=? AND kind='task_blocked'", (tid,))
    assert len(events) == 1 and events[0]["status"] == "queued", "one event, for the coordinator"
    assert "made-up-model" in events[0]["text"] and "image" in events[0]["text"] and f"#{tid}" in events[0]["text"]


def test_the_marker_changes_nothing_without_a_pin_or_with_a_hand_off_or_a_free_end(env):
    err = "[image omitted]"
    p, tid = _failed_run(env, "", err)
    assert p.db.task(tid)["status"] != "blocked" and p.db.task(tid)["attempts"] == 1, "no pin: the usual retry"
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='task_blocked'", (tid,))
    for handoff in ("done", "blocked", "failed"):
        p, tid = _failed_run(env, "made-up-model", err, result={"status": handoff, "summary": "its own words"})
        assert "capability_mismatch" not in (p.db.task(tid)["blocked_reason"] or ""), handoff
        assert "capability_mismatch" not in (p.db.task(tid)["result"] or ""), handoff
    p, tid = _failed_run(env, "made-up-model", "usage limit reached [image omitted]")
    assert "capability_mismatch" not in (p.db.task(tid)["blocked_reason"] or ""), "a limit end waits, never blocks"


def test_a_task_needing_an_input_its_pinned_model_lacks_is_not_dispatched(env, monkeypatch):
    p = make(env)
    from ttp.daemon import Daemon
    d = Daemon(p.base)
    d.cfg = p.config()
    d.cfg["runner"]["model_inputs"] = {"made-up-model": ["text"]}
    tid = p.db.add_task("read the chart", "Goal: read it.\nneeds_input: image", kind="work", tier="light",
                        origin="user", model="made-up-model")
    other = p.db.add_task("plain", "Goal: x", kind="work", tier="light", origin="user", model="made-up-model")
    d._dispatch({})
    task = p.db.task(tid)
    assert task["status"] == "blocked" and task["attempts"] == 0 and task["model"] == "made-up-model"
    assert "capability_mismatch" in task["blocked_reason"] and "image" in task["blocked_reason"]
    assert not p.db.q("SELECT id FROM runs WHERE task=?", (tid,)), "no run was started"
    assert len(p.db.q("SELECT id FROM events WHERE task=? AND kind='task_blocked'", (tid,))) == 1
    assert p.db.task(other)["status"] != "blocked", "a task needing nothing it lacks is dispatched as usual"
    d._dispatch({})
    assert len(p.db.q("SELECT id FROM events WHERE task=? AND kind='task_blocked'", (tid,))) == 1, "once"
