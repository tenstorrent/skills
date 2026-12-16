# Tests of a pinned model that cannot take an input type (`capability_mismatch`, capability.py and its
# block in Daemon._finish_worker), of tests/test_tt_project_runtime.py, which runs this file in its own
# namespace (see _include_cases there): helpers, fixtures and imports come from that file.
from __future__ import annotations


def _pinned_failed_run(env, model, exit_info, final_text="", result=None):
    p = make(env)
    from ttp.daemon import Daemon
    tid = p.db.add_task("describe the screenshot", "s", kind="work", tier="light", origin="user")
    p.db.update_task(tid, status="running", **({"model": model} if model else {}))
    rid = p.db.x("INSERT INTO runs(task,role,provider,model,started,status) VALUES(?,?,?,?,?,'running')",
                 (tid, "worker", "claude", model or "", time.time()))
    run_dir = p.runs / str(rid)
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps({"budget_usd": 2.0, "timeout_s": 100}))
    out = [{"type": "assistant", "message": {"content": [{"type": "text", "text": final_text}]}}] if final_text else []
    (run_dir / "output.jsonl").write_text("".join(json.dumps(x) + "\n" for x in out))
    if result:
        (run_dir / "result.json").write_text(json.dumps(result))
    t0 = time.time() - 5
    Daemon(p.base).finish_run(p.db.one("SELECT * FROM runs WHERE id=?", (rid,)),
                              {"rc": 1, "started": t0, "ended": t0 + 5, **exit_info})
    return p, tid


def test_missing_input_reads_the_providers_omitted_and_unsupported_markers():
    from ttp.capability import missing_input
    assert missing_input("", omitted={"image": 2}) == "image"
    assert missing_input("", omitted={"image": 0}) == ""
    assert missing_input("the tool returned [image omitted] for step 2") == "image"
    assert missing_input("ok", "[Audio omitted]") == "audio"
    assert missing_input("this model does not support video input") == "video"
    assert missing_input("pdf input is not supported by the endpoint") == "pdf"
    for text in ("", "the diff was omitted for length", "it does not support it", "the model does not support streaming", "does not accept text input", "tool not supported here",
                 "the image was omitted from the report", "all fine"):
        assert missing_input(text) == "", text


def test_the_chat_bridge_counts_the_images_a_tool_result_loses():
    from ttp.chatbridge import to_chat
    omitted: dict = {}
    body = {"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}},
        {"type": "text", "text": "a chart"}]}]}]}
    sent = to_chat(body, "some-model", omitted=omitted)
    assert omitted == {"image": 1} and "[image omitted]" in sent["messages"][0]["content"]
    to_chat(body, "some-model")   # no counter given: still converts


def test_a_pinned_model_that_missed_an_input_type_blocks_its_task_once_without_an_attempt(env):
    p, tid = _pinned_failed_run(env, "made-up-model", {"bridge": {"omitted": {"image": 3}}})
    task = p.db.task(tid)
    assert task["status"] == "blocked" and task["attempts"] == 0 and task["model"] == "made-up-model", task
    assert task["blocked_reason"].startswith("capability_mismatch:")
    assert "made-up-model" in task["blocked_reason"] and "image" in task["blocked_reason"]
    result = json.loads(task["result"])
    assert result["failure_class"] == "capability_mismatch" and result["missing_input"] == "image"
    events = p.db.q("SELECT * FROM events WHERE task=? AND kind='task_blocked'", (tid,))
    assert len(events) == 1 and events[0]["status"] == "queued", "one event, for the coordinator"
    assert "made-up-model" in events[0]["text"] and "image" in events[0]["text"] and f"#{tid}" in events[0]["text"]


def test_an_error_that_says_an_input_type_is_unsupported_blocks_a_pinned_task_too(env):
    p, tid = _pinned_failed_run(env, "made-up-model", {}, final_text="the endpoint does not support audio input")
    assert p.db.task(tid)["status"] == "blocked" and p.db.task(tid)["attempts"] == 0


def test_the_marker_changes_nothing_without_a_pin_or_with_a_hand_off_that_stands(env):
    p, tid = _pinned_failed_run(env, "", {"bridge": {"omitted": {"image": 3}}})
    assert p.db.task(tid)["status"] != "blocked" and p.db.task(tid)["attempts"] == 1, "no pin: the usual retry"
    assert not p.db.q("SELECT id FROM events WHERE task=? AND kind='task_blocked'", (tid,))
    p, tid = _pinned_failed_run(env, "made-up-model", {"rc": 0, "bridge": {"omitted": {"image": 3}}},
                                result={"status": "done", "summary": "described it from the text"})
    assert p.db.task(tid)["status"] == "done", "the run finished: its hand-off stands"
