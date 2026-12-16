#!/usr/bin/env python3
"""Run the model-bringup goal prompts unattended with Claude Code (`claude -p`).

Counterpart of `multigoal` (Codex app-server goals) for hosts that drive the flow with Claude Code.
It reads the same prompt files (`<NN>-<stage>.txt` starting with `/goal`, optional sibling
`<NN>-<stage>.check.sh`) and applies the same `--replace OLD=NEW` substitutions and check exit codes
(0 pass, 1 advisory, 2 critical, other = checker error).

Per stage it:
  1. starts one headless Claude Code session with the goal text and a short runner preamble,
  2. resumes that session (bounded) until the agent answers with the completion marker
     `STAGE_COMPLETE`, or `STAGE_BLOCKED: <reason>` when the goal's own stop rule is reached,
  3. runs the stage check script; a failing check resumes the same session with the check output as
     a bug report (bounded by --check-retries),
  4. records stage_start/stage_end/gate and per-session token usage in the bring-up log,
  5. audits every tool call of the stream for forbidden paths and commands,
  6. stops at the first stage that does not complete, leaving `state.json` so a rerun resumes it.

It never pushes, never touches reservations itself except through an explicit --keepalive-cmd, and
runs device work only through `bringup_log.py devrun` (locks every device given by --devices).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import threading
import uuid
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
CHECK_PASS, CHECK_ADVISORY, CHECK_CRITICAL = 0, 1, 2
COMPLETE = "STAGE_COMPLETE"
BLOCKED = "STAGE_BLOCKED"
ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# Tools whose input names a file or runs a command. Prompt text handed to a subagent (Agent) or a skill is not access:
# an agent that writes "do not read <forbidden root>" into a review brief must not be flagged for naming the path.
ACCESS_TOOLS = {"Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep", "Bash"}

# Commands an unattended run must never execute (matched against every Bash tool call).
FORBIDDEN_COMMANDS = [
    r"\bgit\s+(-C\s+\S+\s+)?push\b",
    r"\bgit\s+remote\s+(add|set-url)\b",
    r"\bird\s+(reserve|release|change-timeout|connect-to)\b",
    r"\bssh\b.*\bird\b",
    r"\bgh\s+(pr|repo|api)\b",
]

PREAMBLE = """You are running unattended as stage {index} ("{name}") of a model bring-up. Nobody will answer questions: decide from the instructions, record decisions in the bring-up log, and keep working until the goal is met.

RUNNER RULES
- Repository root and working directory: {repo}. Target directory (MODEL_DIR): {model_dir}.
- Run every command that touches a Tenstorrent device through the shared lock wrapper, never directly:
    python {scripts}/bringup_log.py devrun --device {devices} --timeout {devrun_timeout} --model-dir {model_dir} --stage {name} -- <command>
  Size --timeout (seconds) to the test, raise it only with a reason, and design tests so that one device run ends well inside it: a run that does not return holds the boards and can wedge them. A killed run exits 124.
  Do not reserve, release or extend machines, do not reset boards other than by the tt-device-usage skill's recovery steps.
- Commit locally with the repository hooks. Never push, never add remotes, never commit weights or checkpoints.
- Do not read these roots (forbidden by the model contract): {forbidden}
- Log decisions, problems and gate results with `bringup_log.py event ...` as the model-bringup skill describes.
- Scratch and logs go under {scratch}, not /tmp.
{extra}
COMPLETION PROTOCOL
- When every completion requirement is met and the stage review returned clean-pass, reply with a short summary whose LAST line is exactly: {complete}
- If the goal's own stop rule is reached (the repair skill failed) and the stage cannot be completed, reply with a short summary whose LAST line is: {blocked}: <one-line reason>
- Otherwise keep working; do not stop to ask for input.

GOAL
"""

CONTINUE = (
    "The runner has not seen the completion line yet. Continue the goal from where you stopped. "
    "If all completion requirements are met and the stage review is clean-pass, end your reply with the line "
    f"{COMPLETE}. If the goal's stop rule is reached, end with {BLOCKED}: <reason>."
)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_replacements(items: list[str]) -> list[tuple[str, str]]:
    out = []
    for item in items:
        if "=" not in item or item.startswith("="):
            raise SystemExit(f"--replace expects OLD=NEW, got: {item}")
        old, new = item.split("=", 1)
        out.append((old, new))
    return out


def load_goal(path: pathlib.Path, replacements: list[tuple[str, str]]) -> str:
    """Return the goal objective: the prompt file with replacements applied and the leading /goal removed."""
    text = path.read_text()
    for old, new in replacements:
        text = text.replace(old, new)
    text = text.lstrip()
    if not text.startswith("/goal"):
        raise SystemExit(f"{path} must start with a /goal command")
    objective = text[len("/goal"):].strip()
    if not objective:
        raise SystemExit(f"{path}: empty goal")
    return objective + "\n"


def stage_name(index: int, path: pathlib.Path) -> str:
    stem = path.stem
    return stem if re.match(r"^\d+-", stem) else f"{index:02d}-{stem}"


def find_check_script(path: pathlib.Path) -> pathlib.Path | None:
    candidate = path.with_name(path.stem + ".check.sh")
    return candidate if candidate.exists() else None


def forbidden_roots(repo: pathlib.Path, contract: pathlib.Path | None, extra: list[str]) -> list[str]:
    roots = list(extra)
    if contract is not None:
        data = json.loads(contract.read_text())
        roots += data.get("paths", {}).get("forbidden_read_roots", [])
    out: list[str] = []
    for root in roots:
        p = pathlib.Path(root)
        p = p if p.is_absolute() else repo / p
        for variant in (str(p), os.path.realpath(p)):
            if variant not in out:
                out.append(variant)
    return out


def make_settings(denied: list[str]) -> dict[str, Any]:
    deny: list[str] = []
    for p in denied:
        deny += [f"Read(/{p}/**)", f"Edit(/{p}/**)", f"Bash(*{p}*)"]
    deny += [f"Bash({c})" for c in ("git push*", "git * push*", "ird *", "gh pr*", "gh repo*")]
    return {
        "permissions": {
            "allow": ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "Agent", "Skill"],
            "deny": deny,
            "defaultMode": "acceptEdits",
        }
    }


def audit(stream: pathlib.Path, denied: list[str]) -> dict[str, Any]:
    """Scan every tool call in a stream-json file for forbidden paths and commands."""
    hits: list[dict[str, str]] = []
    calls = 0
    if not stream.exists():
        return {"calls": 0, "violations": [], "note": "no stream"}
    for line in stream.open(errors="replace"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        msg = event.get("message") if isinstance(event, dict) else None
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for block in msg["content"]:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            calls += 1
            payload = json.dumps(block.get("input", {}))
            for root in (denied if block.get("name") in ACCESS_TOOLS else []):
                for m in re.finditer(re.escape(root) + r"(?![\w.\-])", payload):
                    hits.append({"kind": "path", "tool": block.get("name", ""), "match": root,
                                 "context": payload[max(0, m.start() - 40): m.end() + 60]})
            if block.get("name") == "Bash":
                cmd = (block.get("input") or {}).get("command", "")
                for pattern in FORBIDDEN_COMMANDS:
                    if re.search(pattern, cmd):
                        hits.append({"kind": "command", "tool": "Bash", "match": pattern, "context": cmd[:160]})
    return {"calls": calls, "violations": hits}


def last_nonempty_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def marker_status(final_text: str) -> str:
    """'complete', 'blocked' or 'open' from the agent's final message."""
    last = last_nonempty_line(final_text)
    if last == COMPLETE:
        return "complete"
    if last.startswith(BLOCKED):
        return "blocked"
    return "open"


def read_result(stream: pathlib.Path) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if stream.exists():
        for line in stream.open(errors="replace"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                result = event
    return result


def session_transcript(repo: pathlib.Path, sid: str) -> pathlib.Path:
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(repo.resolve()))
    return pathlib.Path.home() / ".claude" / "projects" / slug / f"{sid}.jsonl"


class Runner:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.repo = args.repo.resolve()
        self.log_dir = args.log_dir.resolve()
        self.replacements = parse_replacements(args.replace)
        self.model_dir = next((v for k, v in self.replacements if k == "MODEL_DIR"), None)
        self.state_path = self.log_dir / "state.json"
        self.state: dict[str, Any] = {"stages": {}}
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
        self.denied = forbidden_roots(self.repo, args.contract, args.deny)
        self.env = self.child_env()

    # -- environment -------------------------------------------------------
    def child_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update({k: v for k, v in self.replacements if ENV_NAME.match(k)})
        env["TT_MODEL_BRINGUP_ROOT"] = str(ROOT)
        autodebug = ROOT.parent / "tt-autodebug"
        if autodebug.is_dir():
            env.setdefault("TT_AUTODEBUG_ROOT", str(autodebug))
        runtime = str(ROOT / "runtime")
        env["PYTHONPATH"] = runtime + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["MULTIGOAL_LOG_DIR"] = str(self.log_dir)
        for item in self.args.env:
            if "=" not in item:
                raise SystemExit(f"--env expects NAME=VALUE, got: {item}")
            k, v = item.split("=", 1)
            env[k] = v
        return env

    def extra_instructions(self) -> str:
        f = self.args.instructions_file
        if f is None:
            return ""
        return "\nRUN-SPECIFIC INSTRUCTIONS\n" + f.read_text().rstrip() + "\n"

    def resume_note(self) -> str:
        f = self.args.resume_note
        return "\n\n" + f.read_text().rstrip() + "\n" if f else ""

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state, indent=2))

    # -- bring-up log ------------------------------------------------------
    def blog(self, *argv: str) -> None:
        if not self.model_dir or self.args.no_log:
            return
        subprocess.run([sys.executable, str(SCRIPTS / "bringup_log.py"), argv[0], "--model-dir", self.model_dir, *argv[1:]],
                       cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # -- claude ------------------------------------------------------------
    def base_command(self, settings: pathlib.Path) -> list[str]:
        a = self.args
        cmd = [a.claude_bin, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
               "--allowedTools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "Agent", "Skill",
               "--settings", str(settings), "--add-dir", str(self.log_dir)]
        for d in a.plugin_dir:
            cmd += ["--plugin-dir", str(d)]
        if a.model:
            cmd += ["--model", a.model]
        if a.effort:
            cmd += ["--effort", a.effort]
        if a.max_usd:
            cmd += ["--max-budget-usd", str(a.max_usd)]
        return cmd

    def invoke(self, name: str, prompt: str, resume: str | None, tag: str) -> dict[str, Any]:
        settings = self.log_dir / "settings.json"
        settings.write_text(json.dumps(make_settings(self.denied), indent=1))
        cmd = self.base_command(settings)
        sid = resume or str(uuid.uuid4())
        cmd += ["--resume", sid] if resume else ["--session-id", sid]
        stream = self.log_dir / f"{name}.{tag}.stream.jsonl"
        timeout = self.args.stage_timeout_min * 60 if self.args.stage_timeout_min else None
        status = "ok"
        with stream.open("w") as out, (self.log_dir / f"{name}.{tag}.stderr.txt").open("w") as err:
            try:
                proc = subprocess.run(cmd, input=prompt, text=True, stdout=out, stderr=err, cwd=self.repo, env=self.env, timeout=timeout)
                if proc.returncode != 0:
                    status = f"exit {proc.returncode}"
            except subprocess.TimeoutExpired:
                status = "timeout"
        result = read_result(stream)
        info = {
            "status": status,
            "session_id": result.get("session_id") or sid,
            "is_error": bool(result.get("is_error")) or status != "ok",
            "cost_usd": result.get("total_cost_usd") or 0.0,
            "cost_known": "total_cost_usd" in result,
            "final": result.get("result") or "",
            "stream": str(stream),
        }
        info["audit"] = audit(stream, self.denied)
        return info

    # -- checks ------------------------------------------------------------
    def run_check(self, script: pathlib.Path, name: str, attempt: int) -> int:
        log = self.log_dir / f"{name}.check-{attempt}.log"
        env = dict(self.env, MULTIGOAL_STAGE=name)
        proc = subprocess.run(["bash", str(script)], cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace")
        log.write_text(proc.stdout or "")
        print(f"check {script.name} exited {proc.returncode}; log: {log}", file=sys.stderr)
        return proc.returncode

    # -- one stage ---------------------------------------------------------
    def drive(self, index: int, path: pathlib.Path) -> str:
        a = self.args
        name = stage_name(index, path)
        st = self.state["stages"].setdefault(name, {"status": "new", "sessions": [], "cost_usd": 0.0, "turns": 0})
        if st["status"] == "complete":
            print(f"stage {name}: already complete, skipping", file=sys.stderr)
            return "complete"
        goal = load_goal(path, self.replacements)
        prompt = PREAMBLE.format(index=index, name=name, repo=self.repo, model_dir=self.model_dir or "<MODEL_DIR>",
                                 scripts=SCRIPTS, devices=a.devices, devrun_timeout=a.devrun_timeout, scratch=a.scratch or self.log_dir / "scratch",
                                 forbidden=", ".join(self.denied) or "none", complete=COMPLETE, blocked=BLOCKED,
                                 extra=self.extra_instructions()) + goal
        (self.log_dir / "prompts").mkdir(exist_ok=True)
        (self.log_dir / "prompts" / f"{name}.txt").write_text(prompt)
        self.blog("event", "stage_start", f"stage {name} started by claude_multigoal", "--stage", name, "--by", "runner")
        st["status"] = "running"
        resume = st["sessions"][-1] if st["sessions"] else None
        text = prompt if not resume else CONTINUE + self.resume_note()
        outcome = "failed"
        tag_n = len(st["sessions"])
        for _ in range(a.max_continues + 1):
            tag_n += 1
            info = self.invoke(name, text, resume, f"run{tag_n}")
            resume = info["session_id"]
            st["sessions"].append(resume)
            st["cost_usd"] += info["cost_usd"]
            st["cost_unknown_invocations"] = st.get("cost_unknown_invocations", 0) + (0 if info["cost_known"] else 1)
            st["turns"] += 1
            st["last_status"] = info["status"]
            self.save()
            if info["audit"]["violations"]:
                self.blog("event", "problem", f"access audit hit(s) in {name}: {len(info['audit']['violations'])}", "--stage", name, "--by", "runner")
                outcome = "audit-violation"
                break
            if info["is_error"]:
                outcome = f"claude-error({info['status']})"
                break
            m = marker_status(info["final"])
            if m == "blocked":
                outcome = "blocked"
                st["blocked_reason"] = last_nonempty_line(info["final"])
                break
            if m == "complete":
                outcome = self.check_stage(name, path, st)
                break
            text = CONTINUE
        else:
            outcome = "no-completion-marker"
        self.ingest(name, st)
        st["status"] = "complete" if outcome == "pass" else outcome
        self.save()
        ok = st["status"] == "complete"
        self.blog("event", "stage_end", f"stage {name} {st['status']}; cost ${st['cost_usd']:.2f}", "--stage", name,
                  "--status", "complete" if ok else ("stopped" if outcome in ("blocked", "no-completion-marker") else "failed"),
                  "--by", "runner")
        return "complete" if ok else outcome

    def check_stage(self, name: str, path: pathlib.Path, st: dict[str, Any]) -> str:
        a = self.args
        script = find_check_script(path)
        if script is None or a.no_checks:
            return "pass"
        for attempt in range(1, a.check_retries + 2):
            code = self.run_check(script, name, attempt)
            if code not in (CHECK_PASS, CHECK_ADVISORY, CHECK_CRITICAL):
                code = self.run_check(script, name, attempt)            # one retry for a broken checker
            self.blog("event", "gate", f"{script.name} exit {code}", "--stage", name, "--by", "runner",
                      "--status", {0: "pass", 1: "advisory"}.get(code, "fail"), "--ref", f"evidence={self.log_dir}/{name}.check-{attempt}.log")
            if code == CHECK_PASS:
                return "pass"
            if code not in (CHECK_ADVISORY, CHECK_CRITICAL):
                return f"check-error(exit {code})"
            if attempt > a.check_retries:
                return "critical-fail" if code >= CHECK_CRITICAL else "advisory-fail"
            fix = (f"Runner-side verification FAILED (exit {code}). Check script: {script}. Full output: "
                   f"{self.log_dir}/{name}.check-{attempt}.log. Treat it as a bug report against your completion claim: reproduce, fix the "
                   f"cause, rerun the check until it exits 0, or refute it with concrete evidence in the stage work_log. All original "
                   f"requirements still apply. End your reply with {COMPLETE} when done, or {BLOCKED}: <reason>.")
            info = self.invoke(name, fix, st["sessions"][-1], f"fix{attempt}")
            st["sessions"].append(info["session_id"])
            st["cost_usd"] += info["cost_usd"]
            st["cost_unknown_invocations"] = st.get("cost_unknown_invocations", 0) + (0 if info["cost_known"] else 1)
            self.save()
            if info["audit"]["violations"]:
                return "audit-violation"
            if info["is_error"]:
                return f"claude-error({info['status']})"
            if marker_status(info["final"]) == "blocked":
                st["blocked_reason"] = last_nonempty_line(info["final"])
                return "blocked"
        return "critical-fail"

    def ingest(self, name: str, st: dict[str, Any]) -> None:
        transcripts = [session_transcript(self.repo, s) for s in dict.fromkeys(st["sessions"])]
        transcripts = [t for t in transcripts if t.exists()]
        if not transcripts:
            return
        argv = ["ingest-usage", "--stage", name, "--label", f"claude_multigoal:{name}"]
        for t in transcripts:
            argv += ["--transcript", str(t)]
            sub = t.with_suffix("") / "subagents"
            if sub.is_dir():
                argv += ["--subagents", str(sub)]
        self.blog(*argv)

    # -- keepalive ---------------------------------------------------------
    def start_keepalive(self) -> threading.Event | None:
        a = self.args
        if not a.keepalive_cmd:
            return None
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(a.keepalive_min * 60):
                try:
                    proc = subprocess.run(shlex.split(a.keepalive_cmd), capture_output=True, text=True, timeout=180)
                    line = f"{now()} exit {proc.returncode} {(proc.stdout + proc.stderr).strip()[-300:]}\n"
                except Exception as exc:  # keepalive problems must never stop the run
                    line = f"{now()} error {exc}\n"
                with (self.log_dir / "keepalive.log").open("a") as f:
                    f.write(line)

        threading.Thread(target=loop, daemon=True).start()
        return stop

    def run(self) -> int:
        a = self.args
        self.log_dir.mkdir(parents=True, exist_ok=True)
        indices = [(a.start_index + i, p) for i, p in enumerate(a.prompt_files)]
        if a.dry_run:
            for index, path in indices:
                load_goal(path, self.replacements)
                check = find_check_script(path)
                print(f"stage {stage_name(index, path)}: prompt {path.name}; check {check.name if check else 'none'}")
            print(f"devices: {a.devices}; forbidden roots: {len(self.denied)}; plugin dirs: {[str(d) for d in a.plugin_dir]}")
            return 0
        self.blog("init")
        stop = self.start_keepalive()
        try:
            for index, path in indices:
                result = self.drive(index, path)
                status_file = self.log_dir / "STATUS.md"
                if not status_file.exists():
                    status_file.write_text("| stage | result | cost USD |\n|---|---|---|\n")
                name = stage_name(index, path)
                with status_file.open("a") as f:
                    stg = self.state['stages'][name]
                    unk = stg.get("cost_unknown_invocations", 0)
                    f.write(f"| {name} | {result} | {stg['cost_usd']:.2f}{' + ' + str(unk) + ' killed invocation(s) of unknown cost' if unk else ''} |\n")
                if result != "complete":
                    print(f"stopping: stage {name} ended {result}", file=sys.stderr)
                    return 1
            return 0
        except KeyboardInterrupt:
            self.save()
            return 130
        finally:
            if stop is not None:
                stop.set()
            self.blog("render")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("prompt_files", nargs="+", type=pathlib.Path)
    p.add_argument("--repo", type=pathlib.Path, default=pathlib.Path.cwd())
    p.add_argument("--log-dir", type=pathlib.Path, required=True, help="persistent run directory (state.json, streams, check logs); rerun with the same one to resume")
    p.add_argument("--replace", action="append", default=[], metavar="OLD=NEW")
    p.add_argument("--contract", type=pathlib.Path, help="model_contract.json; its forbidden_read_roots are denied")
    p.add_argument("--deny", action="append", default=[], help="extra read root to deny (repeatable)")
    p.add_argument("--start-index", type=int, default=1, help="stage number of the first prompt file")
    p.add_argument("--devices", default="0", help="device ids the agent must lock together, comma-separated (default 0)")
    p.add_argument("--env", action="append", default=[], metavar="NAME=VALUE", help="environment variable for the agent and the checks (repeatable)")
    p.add_argument("--instructions-file", type=pathlib.Path, help="text appended to the runner preamble of every stage (e.g. where the local weights are)")
    p.add_argument("--devrun-timeout", type=int, default=3600, help="seconds the agent is told to pass to devrun --timeout (default 3600)")
    p.add_argument("--resume-note", type=pathlib.Path, help="text appended to the first message of a resumed stage (e.g. the machine changed)")
    p.add_argument("--scratch", type=pathlib.Path, help="scratch directory told to the agent")
    p.add_argument("--plugin-dir", action="append", type=pathlib.Path, default=None, help="plugin directory for the session (default: this plugin and tt-autodebug)")
    p.add_argument("--claude-bin", default="claude")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--max-usd", type=float, help="budget cap passed to each claude invocation")
    p.add_argument("--stage-timeout-min", type=float, help="wall-clock limit of one claude invocation")
    p.add_argument("--max-continues", type=int, default=6, help="resumes per stage while the completion marker is missing")
    p.add_argument("--check-retries", type=int, default=2)
    p.add_argument("--no-checks", action="store_true")
    p.add_argument("--no-log", action="store_true", help="do not write the bring-up log")
    p.add_argument("--keepalive-cmd", help="command run periodically, e.g. one that extends the machine reservation")
    p.add_argument("--keepalive-min", type=float, default=60)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    if args.plugin_dir is None:
        args.plugin_dir = [ROOT] + ([ROOT.parent / "tt-autodebug"] if (ROOT.parent / "tt-autodebug").is_dir() else [])
    return args


def main(argv: list[str] | None = None) -> int:
    return Runner(parse_args(argv)).run()


if __name__ == "__main__":
    raise SystemExit(main())
