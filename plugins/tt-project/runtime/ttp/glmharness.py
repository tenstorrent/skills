# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A live mini-swe-agent worker for the code arm's GLM side (codearm.py, `route.code_sonnet.glm.harness`).

Claude Code runs the arm's model through the chat bridge today, and landed 0 of 8 in the benchmark; the arm's
live harness is mini-swe-agent, whose command layer is the guard (glmenv.GuardedEnvironment: glmguard's
side-effect rules before every command). apply() turns a run's spec into a mini run:

- the agent is the harness install (benchrun.harness_ready, a folder the plugin owns, never ~/.local), launched
  by a script that reads the run's prompt from stdin (prompt.md, the system text leading it);
- its model is the chat bridge's OpenAI-compatible relay (`openai_env`), so the run's cost and tokens are the
  bridge's, cached prompt tokens priced at the cache-read rate (chatbridge, billing) like any chat-provider run;
- its environment class is ttp.glmenv.GuardedEnvironment, with a per-command timeout fit for a build or a test;
- a harness that cannot be installed ends the run at once as a hand-back to Opus (glmguard.hit), never as a
  failed attempt.

The hand-off is the worker prompt's own (result.json in the run folder); the runner, the daemon's bounce path
and `ttp push` treat the run like any other on the arm."""
from __future__ import annotations

import json
import shlex
from pathlib import Path

HARNESS = "mini-swe-agent"
COMMAND_TIMEOUT_S = 900   # one command (a build, a test), over mini's 30 s default
STEP_LIMIT = 0            # no step cap: the run's own timeout, stall and budget end it

# The run's task message, in place of mini's own (`mini.yaml` instance_template: "Please solve this issue",
# a step-by-step workflow with a reproduce script and an edge-case pass, one short command per example). On
# that template GLM code runs took a median 94.5 tool calls against Opus's 49 at about the same seconds per call,
# most of them one search or one short read each. `{{task}}` is the run's prompt (worker rules, hand-off and
# spec); mini renders the template with jinja, so it holds no other `{{`. `@WORKTREE@` is the run's worktree and
# `@RUNDIR@` its run folder, where result.json and the temporary files go (files() fills both in).
SUBMIT = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
WORKTREE_TOKEN = "@WORKTREE@"
RUNDIR_TOKEN = "@RUNDIR@"
INSTANCE_TEMPLATE = """Your worktree is @WORKTREE@. Every write stays under it or the run folder @RUNDIR@ (your
result.json and temporary files). Never read secrets files or the environment (no `env`, `printenv`, `.env` or
credential files).

{{task}}

## Working through the bash tool

Every response makes at least one bash tool call. Each call runs in a new subshell: start it with
`cd <folder> && ...` when it needs a folder. Every model call costs about as long as a short command, so make
each one count:

- Batch: put independent reads and searches in one command (`grep -n a f1; sed -n 1,200p f2; git log -5
  --oneline`), or make several bash tool calls in one response. Never spend a call on one `ls` or one short
  grep when you already know the next ones you need.
- Read in large pieces: a whole function or 200+ lines at once (`sed -n 'A,Bp' file`), not 20-line slices.
- Edit in one go: make related edits with one script (a heredoc python or a patch), then check them with one
  focused test run.
- Run the narrowest tests that cover the change while you work, and the task's required checks once at the end.
- Before the hand-off, grep every caller of each function you changed, and add or run one test for each new
  branch or edge case (an empty or missing value, a failed read, each state the code can really hold).
- In the hand-off, list each item of the task's spec, then the file:line or test that meets it.

Finish only as the task above says (its hand-off). Then run `%s` as a command of its own, combined with
nothing else; after it you cannot continue.
""" % SUBMIT


def _installed(root: Path) -> str:
    """The newest mini-swe-agent version already installed under `root`, '' when none is."""
    best = ""
    try:
        for f in root.glob(f"{HARNESS}-*/harness.json"):
            ver = f.parent.name[len(HARNESS) + 1:]
            if ver and (not best or [int(x) if x.isdigit() else 0 for x in ver.split(".")]
                        > [int(x) if x.isdigit() else 0 for x in best.split(".")]):
                best = ver
    except OSError:
        return ""
    return best


def install(version: str = "", root: Path | None = None) -> dict:
    """The installed harness {kind, version, dir, bin}: `version`, else the newest already installed, else the
    current release. Raises benchrun.BenchError when it cannot be had."""
    from . import benchrun
    base = Path(root or benchrun.HARNESS_DIR)
    return benchrun.harness_ready(HARNESS, version or _installed(base), base)


def _glm(cfg: dict) -> dict:
    """The `route.code_sonnet.glm` settings, {} when unset."""
    got = ((cfg.get("route") or {}).get("code_sonnet") or {}).get("glm")
    return got if isinstance(got, dict) else {}


def digest_on(cfg: dict) -> bool:
    """`route.code_sonnet.glm.digest`: a command's long output reaches the model as a digest (glmenv.digest).
    Off by default; the dry run's GLM arm turns it on."""
    return _glm(cfg).get("digest") is True


def batch_on(cfg: dict) -> bool:
    """`route.code_sonnet.glm.batch_steps`: the run's task message is INSTANCE_TEMPLATE (batched reads and
    searches) rather than mini's own step-by-step one. On by default; false keeps mini's template."""
    return _glm(cfg).get("batch_steps") is not False


# mini retries a failed model call 10 times by default and sets no timeout of its own (litellm's is hours): a call
# the bridge cut (chatbridge.CALL_TIMEOUT_S) is retried this many times in all, then mini exits on the error, the
# endpoint's fault for routing. Its own timeout is a backstop just past the bridge's.
MODEL_ATTEMPTS = 3
CLIENT_GRACE_S = 180   # past the bridge's call limit and one idle limit (a trickling whole answer is cut at the next line)


def files(run_dir: Path, inst: dict, model: str, runtime_dir: str, digest: bool = False,
          batch: bool = True, call_s: float = 0.0, cwd: str = "") -> list[str]:
    """Write the launch script and the guarded config into `run_dir`; returns the argv. The prompt is read from
    stdin (the `-t` task), the trajectory goes to trajectory.json. `batch` sets INSTANCE_TEMPLATE as the run's
    task message (a JSON string is a YAML double-quoted scalar, so it needs no block indenting). `call_s`: the
    bridge's call limit, 0 for none: mini's own call timeout is then just past it. `cwd`: the run's worktree,
    named with `run_dir` in the template's preamble."""
    q = shlex.quote
    from . import glmenv
    def named(path: str, fallback: str) -> str:   # a path jinja or YAML would misread is not named
        return path if path and not any(c in path for c in "{}%#\n") else fallback
    task_msg = INSTANCE_TEMPLATE.replace(WORKTREE_TOKEN, named(cwd, "the folder this run starts in")) \
        .replace(RUNDIR_TOKEN, named(str(run_dir), "$TTP_RUN_DIR"))
    conf = ("agent:\n  mode: yolo\n  cost_limit: 0\n"
            f"  step_limit: {STEP_LIMIT}\n"
            + (f"  instance_template: {json.dumps(task_msg)}\n" if batch else "") +
            "model:\n  cost_tracking: ignore_errors\n  model_kwargs:\n    drop_params: true\n"
            + (f"    timeout: {call_s + CLIENT_GRACE_S:g}\n" if call_s > 0 else "") +
            f"environment:\n  environment_class: {glmenv.CLASS_PATH}\n  timeout: {COMMAND_TIMEOUT_S}\n")
    from .project import durable_write
    durable_write(run_dir / "mini.yaml", conf)
    body = ("export MSWEA_CONFIGURED=true MSWEA_SILENT_STARTUP=1 MSWEA_COST_TRACKING=ignore_errors "
            f"MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT={MODEL_ATTEMPTS} "
            + (f"{glmenv.DIGEST_ENV}=1 " if digest else "") +
            f"MSWEA_GLOBAL_CONFIG_DIR={q(str(run_dir / 'mswea'))} PYTHONPATH={q(runtime_dir)}\n"
            f"exec {q(inst['bin'])} -y --exit-immediately -l 0 -m {q('openai/' + model)} -c mini.yaml "
            f"-c {q(str(run_dir / 'mini.yaml'))} -o {q(str(run_dir / 'trajectory.json'))} -t \"$(cat)\"\n")
    durable_write(run_dir / "harness.sh", "#!/bin/sh\n" + body)
    return ["/bin/sh", str(run_dir / "harness.sh")]


def wanted(cfg: dict) -> str:
    """The version setting (`route.code_sonnet.glm.harness_version`), '' for the newest installed or current."""
    return str(_glm(cfg).get("harness_version") or "")


def apply(spec: dict, run_dir: Path, cfg: dict, runtime_dir: str, budget_usd=None, install_fn=None) -> str:
    """Make `spec` (a GLM-arm worker's run spec, already written as prompt.md) a mini-swe-agent run; '' on
    success, else why the harness is unavailable (the run is then ended as a hand-back to Opus). mini's only
    model is the chat bridge's endpoint: a spec without one (its route fell back to the core provider on a
    limit, quota or hold, or no endpoint is set) keeps its provider's own harness, also ''."""
    from . import glmguard
    if not (spec.get("bridge") or {}).get("endpoint"):
        return ""
    run_dir = Path(run_dir)
    try:
        inst = (install_fn or install)(wanted(cfg))
    except Exception as e:   # BenchError, a missing pip or network, a timeout
        why = f"harness unavailable: {str(e)[:160]}"
        glmguard.hit(str(run_dir), why)
        spec["argv"] = ["/bin/sh", "-c", "exit 0"]
        spec.pop("stdin", None)
        return why
    lead = ""
    try:
        lead = (run_dir / "system.md").read_text()
    except OSError:
        pass
    prompt = (run_dir / "prompt.md").read_text()
    if lead and lead not in prompt:
        from .project import durable_write
        durable_write(run_dir / "prompt.md", lead + "\n\n" + prompt)
    from .chatbridge import CALL_TIMEOUT_S
    call_s = float((spec.get("bridge") or {}).get("call_timeout_s", CALL_TIMEOUT_S) or 0)
    spec["argv"] = files(run_dir, inst, str(spec.get("model") or ""), runtime_dir, digest_on(cfg), batch_on(cfg), call_s,
                         str(spec.get("cwd") or ""))
    spec.pop("stdin", None)   # mini reads plain text, not Claude Code's stream-json
    spec["openai_env"] = True
    spec["harness"] = {"kind": HARNESS, "version": inst.get("version")}
    spec["tool_timeout_s"] = COMMAND_TIMEOUT_S   # a command may run this long without the stall guard ending the run
    if spec.get("budget_usd") is None and budget_usd is not None:
        spec["budget_usd"] = budget_usd   # mini has no cap of its own: the runner enforces it on the bridge's counts
    return ""


def usage_cost(prov, usage: dict) -> float | None:
    """A usage priced exactly as the run's exit books it (benchrun.harness_spend at the provider's price
    row): None when no call was counted, so nothing is guessed."""
    from . import benchrun
    if not usage.get("calls"):
        return None
    return float(benchrun.harness_spend(prov, usage)["cost_usd"])


def cost_so_far(bridge, prov) -> float | None:
    """The run's spend so far, from the bridge's token counts (cached prompt tokens at the cache-read rate)."""
    return usage_cost(prov, (bridge.stats() or {}).get("usage") or {})


def context_per_call(usage: dict) -> int:
    """The average context a call carried: prompt tokens (fresh and cached) over the bridge's call count. The
    digest's measure (glmenv.digest): the same task with it on and off."""
    calls = int(usage.get("calls") or 0)
    if not calls:
        return 0
    return round((int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)) / calls)


def step_record(run_dir, seen: int = 0) -> tuple[list[dict], int, dict]:
    """A running mini-swe-agent run's step record: (its new steps past message `seen` as provider
    activity events (providers.base.Provider.activity's shape), the cursor to read from next, its
    usage so far). The trajectory is saved after every step, so a step is an assistant message's
    tool calls (a `call` each, its id, input hash and shell command) and the tool message that
    answers one (a `result`, failed when its returncode is not 0). ([], seen, {}) while the run has
    no readable trajectory."""
    try:
        msgs = json.loads((Path(run_dir) / "trajectory.json").read_text()).get("messages") or []
    except (OSError, ValueError, AttributeError):
        return [], seen, {}
    if not isinstance(msgs, list):
        return [], seen, {}
    if len(msgs) < seen:   # a replaced record (a restarted run): read it afresh
        seen = 0
    from .chatbridge import tool_input, usage_of
    from .providers.base import CMD_MAX, head80, input_hash
    events, usage = [], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        extra = m.get("extra") or {}
        if isinstance((resp := extra.get("response") or {}), dict) and isinstance(resp.get("usage"), dict):
            usage["calls"] += 1
            for k, v in usage_of(resp["usage"]).items():
                usage[k] = usage.get(k, 0) + int(v)
        if i < seen or m.get("role") == "exit":
            continue
        if m.get("role") == "tool":
            events.append({"kind": "result", "id": str(m.get("tool_call_id") or ""), "tool": "",
                           "input_head": "", "is_error": bool(extra.get("returncode")),
                           "ts": extra.get("timestamp")})
            continue
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            args = tool_input(fn.get("arguments"))
            cmd = args.get("command") if isinstance(args.get("command"), str) else ""
            name = str(fn.get("name") or "")
            events.append({"kind": "call", "id": str(call.get("id") or ""), "tool": name,
                           "input_head": head80(cmd or args), "is_error": None,
                           "ts": (extra.get("response") or {}).get("created"),
                           "hash": input_hash(name, args), "command": cmd[:CMD_MAX]})
    return events, len(msgs), usage


def result_line(stats: dict | None, prov) -> str:
    """A Claude-stream `result` line carrying the bridge's usage, which the provider's parser reads as the run's
    tokens (a mini-swe-agent run streams none): '' when the bridge counted no call."""
    from . import benchrun
    usage = (stats or {}).get("usage") or {}
    if not usage.get("calls"):
        return ""
    got = benchrun.harness_spend(prov, usage)
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "",
                       "total_cost_usd": got["cost_usd"],
                       "usage": {"input_tokens": got["input_tokens"], "output_tokens": got["output_tokens"],
                                 "cache_read_input_tokens": got["cache_read_tokens"],
                                 "cache_creation_input_tokens": int(usage.get("cache_write_tokens") or 0)},
                       "ttp_calls": int(usage["calls"]), "ttp_context_tokens_per_call": context_per_call(usage)}) + "\n"


def write_result(out_path, stats: dict | None, prov) -> None:
    """Append result_line() to the run's output (never raises: the run's accounting must not fail its end)."""
    try:
        line = result_line(stats, prov)
        if line:
            with open(out_path, "ab") as f:
                f.write(line.encode())
    except Exception:
        pass
