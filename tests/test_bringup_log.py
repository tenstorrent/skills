from __future__ import annotations

import importlib.util
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "plugins" / "tt-model-bringup" / "scripts" / "bringup_log.py"
spec = importlib.util.spec_from_file_location("bringup_log", SCRIPT)
log = importlib.util.module_from_spec(spec)
spec.loader.exec_module(log)


def run(model_dir, *args):
    return log.main([args[0], "--model-dir", str(model_dir), *args[1:]])


def event(model_dir, kind, text, *args):
    return log.main(["event", "--model-dir", str(model_dir), kind, text, *args])


def test_init_is_idempotent_and_renders(tmp_path):
    assert run(tmp_path, "init", "--text", "open") == 0
    assert run(tmp_path, "init") == 0
    events = log.read_events(tmp_path)
    assert [e["type"] for e in events] == ["session_start"]
    assert (tmp_path / "doc/bringup_log/BRINGUP_LOG.md").is_file()
    assert json.loads((tmp_path / "doc/bringup_log/summary.json").read_text())["events"] == 1


def test_event_ids_unique_and_problem_ids_assigned(tmp_path, capsys):
    event(tmp_path, "problem", "gate fails", "--stage", "s1")
    event(tmp_path, "problem", "second", "--stage", "s1")
    ids = [e["id"] for e in log.read_events(tmp_path)]
    assert len(set(ids)) == 2
    assert [e["problem_id"] for e in log.read_events(tmp_path)] == ["P1", "P2"]


def test_resolution_requires_problem(tmp_path):
    with pytest.raises(SystemExit):
        event(tmp_path, "resolution", "fixed")


def test_gate_requires_valid_status(tmp_path):
    with pytest.raises(SystemExit):
        event(tmp_path, "gate", "pcc", "--status", "maybe")


def test_numbers_must_be_numeric(tmp_path):
    with pytest.raises(SystemExit):
        event(tmp_path, "gate", "pcc", "--status", "pass", "--num", "pcc=high")


def test_check_flags_open_problem_and_unanswered_failed_gate(tmp_path, capsys):
    assert run(tmp_path, "check") == 2  # no log
    event(tmp_path, "stage_start", "go", "--stage", "s1")
    event(tmp_path, "gate", "lane tol", "--stage", "s1", "--status", "fail")
    event(tmp_path, "problem", "tolerance exceeded", "--stage", "s1")
    assert run(tmp_path, "check") == 1
    out = capsys.readouterr().out
    assert "problem P1 has no resolution" in out and "failed gate" in out
    event(tmp_path, "resolution", "relaxed with evidence", "--stage", "s1", "--problem", "P1")
    event(tmp_path, "stage_end", "done", "--stage", "s1", "--status", "complete")
    assert run(tmp_path, "check") == 0


def test_summary_counts_stage_times_and_commits(tmp_path):
    event(tmp_path, "stage_start", "go", "--stage", "s1", "--at", "2026-12-01T10:00:00.000Z")
    event(tmp_path, "gate", "g", "--stage", "s1", "--status", "pass", "--at", "2026-12-01T10:30:00.000Z")
    event(tmp_path, "decision", "pick A", "--stage", "s1", "--why", "faster", "--alternative", "B",
          "--ref", "commit=abcdef1234567890", "--at", "2026-12-01T11:00:00.000Z")
    event(tmp_path, "stage_end", "ok", "--stage", "s1", "--status", "complete", "--at", "2026-12-01T12:00:00.000Z")
    summary = json.loads((tmp_path / "doc/bringup_log/summary.json").read_text())
    stage = summary["stages"]["s1"]
    assert stage["wall_seconds"] == 7200.0
    assert stage["gates"]["pass"] == 1 and stage["decisions"] == 1
    assert stage["commits"] == ["abcdef1234567890"]
    assert stage["status"] == "complete"


def write_transcript(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def assistant(ts, mid, out, cache_read=0):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": mid, "usage": {"input_tokens": 1, "output_tokens": out,
                                              "cache_creation_input_tokens": 2, "cache_read_input_tokens": cache_read}}}


def test_usage_dedupes_by_message_id_and_splits_by_stage(tmp_path):
    transcript = tmp_path / "t.jsonl"
    write_transcript(transcript, [
        assistant("2026-12-01T10:10:00.000Z", "m1", 5),
        assistant("2026-12-01T10:10:01.000Z", "m1", 10),  # streamed copy: last copy wins
        assistant("2026-12-01T13:00:00.000Z", "m2", 7),   # outside any stage window
        {"type": "user", "timestamp": "2026-12-01T10:10:02.000Z"},
    ])
    event(tmp_path, "stage_start", "go", "--stage", "s1", "--at", "2026-12-01T10:00:00.000Z")
    event(tmp_path, "stage_end", "ok", "--stage", "s1", "--status", "complete", "--at", "2026-12-01T12:00:00.000Z")
    assert log.main(["ingest-usage", "--model-dir", str(tmp_path), "--transcript", str(transcript), "--by-stage"]) == 0
    summary = json.loads((tmp_path / "doc/bringup_log/summary.json").read_text())
    assert summary["stages"]["s1"]["tokens"]["output_tokens"] == 10
    assert summary["stages"]["s1"]["tokens"]["messages"] == 1
    assert summary["tokens"]["output_tokens"] == 10


def test_devrun_logs_hold_time_and_exit_code(tmp_path):
    code = log.main(["devrun", "--device", "7", "--model-dir", str(tmp_path), "--stage", "s1",
                     "--lock-dir", str(tmp_path / "locks"), "--", "python3", "-c", "import os,sys;sys.exit(3 if os.environ['TT_VISIBLE_DEVICES']=='7' else 0)"])
    assert code == 3
    runs = [e for e in log.read_events(tmp_path) if e["type"] == "device_run"]
    assert runs[0]["num"]["exit_code"] == 3 and runs[0]["num"]["device"] == 7
    assert "hold_seconds" in runs[0]["num"]


def test_skill_integration_points_exist():
    plugin = ROOT / "plugins" / "tt-model-bringup"
    entry = (plugin / "skills/model-bringup/SKILL.md").read_text()
    assert "references/bringup-log.md" in entry and "bringup_log.py" in entry
    assert (plugin / "skills/model-bringup/references/bringup-log.md").is_file()
    assert "bring-up log" in (plugin / "skills/functional-vision/SKILL.md").read_text()


def test_check_tolerates_backfilled_stage_without_start(tmp_path):
    event(tmp_path, "stage_end", "committed", "--stage", "s0", "--status", "complete", "--source", "backfill")
    assert run(tmp_path, "check") == 0
    event(tmp_path, "stage_end", "committed", "--stage", "s9", "--status", "complete")
    assert run(tmp_path, "check") == 1


def test_resumed_stage_counts_only_active_time(tmp_path):
    run(tmp_path, "init")
    for kind, at in (("stage_start", "2026-01-01T00:00:00Z"), ("stage_end", "2026-01-01T01:00:00Z"),
                     ("stage_start", "2026-01-01T05:00:00Z"), ("stage_end", "2026-01-01T05:30:00Z")):
        event(tmp_path, kind, "x", "--stage", "s1", "--at", at, "--status", "stopped" if kind == "stage_end" else "")
    st = log.summarize(log.read_events(tmp_path))["stages"]["s1"]
    assert st["wall_seconds"] == 5400.0 and st["start"] == "2026-01-01T00:00:00Z"
    event(tmp_path, "stage_start", "x", "--stage", "s1", "--at", "2026-01-02T00:00:00Z")
    st = log.summarize(log.read_events(tmp_path))["stages"]["s1"]
    assert st["end"] is None and st["wall_seconds"] is None            # running again: open, no negative wall time
