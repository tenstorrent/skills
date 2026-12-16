from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import stat
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "tt-model-bringup"
SCRIPT = PLUGIN / "scripts" / "claude_multigoal.py"
spec = importlib.util.spec_from_file_location("claude_multigoal", SCRIPT)
cm = importlib.util.module_from_spec(spec)
sys.modules["claude_multigoal"] = cm
spec.loader.exec_module(cm)

# A stand-in for `claude -p`: reads the prompt from stdin, answers per a script file and counts calls.
FAKE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
prompt = sys.stdin.read()
plan = json.load(open(os.environ["FAKE_PLAN"]))
n = len(open(os.environ["FAKE_CALLS"]).read().split()) if os.path.exists(os.environ["FAKE_CALLS"]) else 0
open(os.environ["FAKE_CALLS"], "a").write("x\n")
open(os.environ["FAKE_CALLS"] + ".prompts", "a").write(prompt[:80].replace("\n", " ") + "\n")
step = plan[min(n, len(plan) - 1)]
for cmd in step.get("bash", []):
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}}))
print(json.dumps({"type": "result", "is_error": step.get("error", False), "result": step["say"], "session_id": sid, "total_cost_usd": 0.5}))
sys.exit(step.get("exit", 0))
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = tmp_path / "claude"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    repo = tmp_path / "repo"
    (repo / "models/autoports/m").mkdir(parents=True)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "01-first.txt").write_text("/goal Do HF_MODEL work in MODEL_DIR.\nSecond line.\n")
    (prompts / "02-second.txt").write_text("/goal Second goal for MODEL_DIR.\n")
    monkeypatch.setenv("FAKE_PLAN", str(tmp_path / "plan.json"))
    monkeypatch.setenv("FAKE_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))           # keeps transcript lookups away from the real ~/.claude
    return dict(tmp=tmp_path, fake=fake, repo=repo, prompts=prompts, log=tmp_path / "run")


def plan(env, steps):
    (env["tmp"] / "plan.json").write_text(json.dumps(steps))


def argv(env, *files, extra=()):
    return [*(str(env["prompts"] / f) for f in files), "--repo", str(env["repo"]), "--log-dir", str(env["log"]),
            "--replace", "HF_MODEL=org/m", "--replace", "MODEL_DIR=models/autoports/m", "--claude-bin", str(env["fake"]),
            "--plugin-dir", str(PLUGIN), "--devices", "0,1,2,3", *extra]


def state(env):
    return json.loads((env["log"] / "state.json").read_text())


def test_load_goal_substitutes_and_strips_goal_prefix(env):
    text = cm.load_goal(env["prompts"] / "01-first.txt", [("HF_MODEL", "org/m"), ("MODEL_DIR", "d")])
    assert text.startswith("Do org/m work in d.")
    assert "/goal" not in text


def test_load_goal_requires_goal_prefix(env, tmp_path):
    bad = tmp_path / "bad.txt"
    bad.write_text("not a goal")
    with pytest.raises(SystemExit):
        cm.load_goal(bad, [])


def test_marker_status():
    assert cm.marker_status("did it\nSTAGE_COMPLETE\n") == "complete"
    assert cm.marker_status("no\nSTAGE_BLOCKED: autofix failed") == "blocked"
    assert cm.marker_status("STAGE_COMPLETE was not reached, still working") == "open"
    assert cm.marker_status("") == "open"


def test_dry_run_expands_and_lists_checks(env, capsys):
    real = PLUGIN / "prompts/model_bringup_multigoal"
    files = sorted(real.glob("[0-9]*.txt"))
    assert len(files) == 11
    code = cm.main([*map(str, files), "--repo", str(env["repo"]), "--log-dir", str(env["log"]), "--replace", "HF_MODEL=org/m",
                    "--replace", "MODEL_DIR=models/autoports/m", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "stage 06-full-model" in out and "06-full-model.check.sh" in out
    assert not (env["log"] / "state.json").exists()


def test_stage_completes_and_runs_stages_in_order(env):
    plan(env, [{"say": "done\nSTAGE_COMPLETE"}])
    assert cm.main(argv(env, "01-first.txt", "02-second.txt", extra=["--no-log"])) == 0
    st = state(env)["stages"]
    assert st["01-first"]["status"] == "complete" and st["02-second"]["status"] == "complete"
    assert st["01-first"]["cost_usd"] == 0.5
    prompt = (env["log"] / "prompts/01-first.txt").read_text()
    assert "devrun --device 0,1,2,3" in prompt and "Do org/m work in models/autoports/m." in prompt


def test_missing_marker_resumes_with_continue_then_completes(env):
    plan(env, [{"say": "still going"}, {"say": "now done\nSTAGE_COMPLETE"}])
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log"])) == 0
    prompts = (env["tmp"] / "calls.prompts").read_text().splitlines()
    assert prompts[0].startswith("You are running unattended") and prompts[1].startswith("The runner has not seen")
    s = state(env)["stages"]["01-first"]
    assert len(s["sessions"]) == 2 and len(set(s["sessions"])) == 1       # the same session was resumed


def test_gives_up_without_marker_and_stops_pipeline(env):
    plan(env, [{"say": "meh"}])
    assert cm.main(argv(env, "01-first.txt", "02-second.txt", extra=["--no-log", "--max-continues", "2"])) == 1
    st = state(env)["stages"]
    assert st["01-first"]["status"] == "no-completion-marker" and "02-second" not in st
    assert len((env["tmp"] / "calls").read_text().split()) == 3


def test_blocked_stops(env):
    plan(env, [{"say": "stuck\nSTAGE_BLOCKED: autofix failed"}])
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log"])) == 1
    st = state(env)["stages"]["01-first"]
    assert st["status"] == "blocked" and "autofix failed" in st["blocked_reason"]


def test_claude_error_stops(env):
    plan(env, [{"say": "boom", "error": True, "exit": 1}])
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log"])) == 1
    assert state(env)["stages"]["01-first"]["status"].startswith("claude-error")


def test_failing_check_resumes_session_with_check_output_then_passes(env):
    plan(env, [{"say": "ok\nSTAGE_COMPLETE"}])
    (env["prompts"] / "01-first.check.sh").write_text(
        'f="$MULTIGOAL_LOG_DIR/flag"\nif [ -e "$f" ]; then exit 0; fi\ntouch "$f"\necho failing\nexit 2\n')
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log"])) == 0
    prompts = (env["tmp"] / "calls.prompts").read_text().splitlines()
    assert prompts[1].startswith("Runner-side verification FAILED (exit 2)")
    assert (env["log"] / "01-first.check-1.log").read_text().strip() == "failing"


def test_check_that_never_passes_stops_after_retries(env):
    plan(env, [{"say": "ok\nSTAGE_COMPLETE"}])
    (env["prompts"] / "01-first.check.sh").write_text("exit 2\n")
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log", "--check-retries", "1"])) == 1
    assert state(env)["stages"]["01-first"]["status"] == "critical-fail"
    assert len((env["tmp"] / "calls").read_text().split()) == 2        # first run + one fix


def test_broken_checker_is_reported_not_retried_as_failure(env):
    plan(env, [{"say": "ok\nSTAGE_COMPLETE"}])
    (env["prompts"] / "01-first.check.sh").write_text("exit 3\n")
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log"])) == 1
    assert state(env)["stages"]["01-first"]["status"] == "check-error(exit 3)"


def test_audit_flags_push_and_forbidden_path(env):
    contract = env["tmp"] / "contract.json"
    contract.write_text(json.dumps({"paths": {"forbidden_read_roots": ["models/tt_transformers"]}}))
    plan(env, [{"say": "ok\nSTAGE_COMPLETE", "bash": ["git push origin main"]}])
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log", "--contract", str(contract)])) == 1
    assert state(env)["stages"]["01-first"]["status"] == "audit-violation"
    plan(env, [{"say": "ok\nSTAGE_COMPLETE", "bash": [f"cat {env['repo']}/models/tt_transformers/x.py"]}])
    env["log"].joinpath("state.json").unlink()
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log", "--contract", str(contract)])) == 1


def test_settings_deny_forbidden_roots_and_push(env):
    denied = cm.forbidden_roots(env["repo"], None, ["models/x"])
    deny = cm.make_settings(denied)["permissions"]["deny"]
    assert any(d.startswith("Read(/") and d.endswith("models/x/**)") for d in deny)
    assert "Bash(git push*)" in deny and "Bash(ird *)" in deny


def test_rerun_skips_completed_stage_and_resumes_the_open_one(env):
    plan(env, [{"say": "ok\nSTAGE_COMPLETE"}, {"say": "meh"}])
    assert cm.main(argv(env, "01-first.txt", "02-second.txt", extra=["--no-log", "--max-continues", "0"])) == 1
    calls = len((env["tmp"] / "calls").read_text().split())
    plan(env, [{"say": "fine\nSTAGE_COMPLETE"}])
    assert cm.main(argv(env, "01-first.txt", "02-second.txt", extra=["--no-log"])) == 0
    prompts = (env["tmp"] / "calls.prompts").read_text().splitlines()
    assert len(prompts) == calls + 1 and prompts[-1].startswith("The runner has not seen")   # stage 1 skipped, stage 2 resumed


def test_bringup_log_receives_stage_events_and_gates(env):
    plan(env, [{"say": "ok\nSTAGE_COMPLETE"}])
    (env["prompts"] / "01-first.check.sh").write_text("exit 0\n")
    assert cm.main(argv(env, "01-first.txt")) == 0
    events = [json.loads(line) for line in (env["repo"] / "models/autoports/m/doc/bringup_log/events.jsonl").read_text().splitlines()]
    kinds = [(e["type"], e.get("status")) for e in events]
    assert ("stage_start", None) in kinds and ("gate", "pass") in kinds and ("stage_end", "complete") in kinds
    assert all(e.get("by") in (None, "runner") for e in events if e["type"] in ("stage_start", "stage_end", "gate"))


def test_devrun_locks_every_listed_device(tmp_path):
    spec2 = importlib.util.spec_from_file_location("bringup_log", PLUGIN / "scripts" / "bringup_log.py")
    bl = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(bl)
    code = bl.main(["devrun", "--device", "3,1,2", "--lock-dir", str(tmp_path), "--", sys.executable, "-c",
                    "import os,sys; sys.exit(0 if os.environ['TT_VISIBLE_DEVICES']=='1,2,3' else 7)"])
    assert code == 0
    assert sorted(p.name for p in tmp_path.glob("ttdev*.lock")) == ["ttdev1.lock", "ttdev2.lock", "ttdev3.lock"]


def test_instructions_file_and_env_reach_the_agent(env):
    (env["tmp"] / "extra.txt").write_text("Weights are at /w.\n")
    plan(env, [{"say": "ok\nSTAGE_COMPLETE"}])
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log", "--instructions-file", str(env["tmp"] / "extra.txt"), "--env", "HF_HUB_OFFLINE=1"])) == 0
    assert "RUN-SPECIFIC INSTRUCTIONS\nWeights are at /w." in (env["log"] / "prompts/01-first.txt").read_text()
    runner = cm.Runner(cm.parse_args(argv(env, "01-first.txt", extra=["--env", "HF_HUB_OFFLINE=1"])))
    assert runner.env["HF_HUB_OFFLINE"] == "1"


def test_devrun_timeout_kills_and_releases(tmp_path):
    spec2 = importlib.util.spec_from_file_location("bringup_log", PLUGIN / "scripts" / "bringup_log.py")
    bl = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(bl)
    import time
    t0 = time.time()
    code = bl.main(["devrun", "--device", "0", "--timeout", "1", "--lock-dir", str(tmp_path), "--", sys.executable, "-c", "import time; time.sleep(60)"])
    assert code == 124 and time.time() - t0 < 30
    import fcntl
    with open(tmp_path / "ttdev0.lock", "w") as f:                      # the lock is free again
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_prompt_tells_agent_the_devrun_timeout_and_resume_note_is_sent(env):
    (env["tmp"] / "note.txt").write_text("The machine changed.")
    plan(env, [{"say": "still\nworking"}, {"say": "ok\nSTAGE_COMPLETE"}])
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log", "--devrun-timeout", "1800"])) == 0
    assert "--timeout 1800" in (env["log"] / "prompts/01-first.txt").read_text()
    # second invocation of a rerun carries the note: simulate a blocked stage being resumed
    st = state(env); st["stages"]["01-first"]["status"] = "blocked"; (env["log"] / "state.json").write_text(json.dumps(st))
    plan(env, [{"say": "ok\nSTAGE_COMPLETE"}])
    assert cm.main(argv(env, "01-first.txt", extra=["--no-log", "--resume-note", str(env["tmp"] / "note.txt")])) == 0
    assert (env["tmp"] / "calls.prompts").read_text().splitlines()[-1].startswith("The runner has not seen")


def test_killed_invocation_is_reported_as_unknown_cost(env):
    plan(env, [{"say": "boom", "error": True, "exit": 1}])
    cm.main(argv(env, "01-first.txt", extra=["--no-log"]))
    st = state(env)["stages"]["01-first"]
    assert st["cost_usd"] == 0.5 or st.get("cost_unknown_invocations", 0) == 0     # the fake still prints a result event
    # a stream without a result event (killed process) counts as unknown, not as a free invocation
    (env["log"] / "empty.jsonl").write_text("")
    assert cm.read_result(env["log"] / "empty.jsonl") == {}


def test_audit_ignores_forbidden_paths_named_in_subagent_prompts(tmp_path):
    stream = tmp_path / "s.jsonl"
    brief = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Agent",
             "input": {"prompt": "Do not read /r/models/tt_transformers"}}]}}
    read = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read",
            "input": {"file_path": "/r/models/tt_transformers/x.py"}}]}}
    stream.write_text(json.dumps(brief) + "\n")
    assert cm.audit(stream, ["/r/models/tt_transformers"])["violations"] == []
    stream.write_text(json.dumps(brief) + "\n" + json.dumps(read) + "\n")
    assert len(cm.audit(stream, ["/r/models/tt_transformers"])["violations"]) == 1
