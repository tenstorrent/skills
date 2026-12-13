# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Claude Code (`claude -p`). Every run streams JSON: a `rate_limit_event` carrying the account's
plan windows (utilization as a 0..1 fraction plus reset times), per-message usage, and a final
`result` with the reported cost, the last message and any schema-validated output.

Workers run with bypassPermissions and the Bash sandbox off (worker_settings).

Credential reads: a worker's `--settings` denies `Read(//<project>/tt-project/state/web.token)`
(worker_settings); under bypassPermissions it refused both the Read tool and a plain `cat` of the
file (measured, CLI 2.1.296). The Bash hook also refuses a command naming `state/web.token`. Like
the Edit deny rules (a `python3 -c` write passed those), a check and not a fence; reads from an
interpreter were not probed."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import NamedTuple

from . import register
from .. import statcache
from ..budget import Window
from ..coordsession import LONG_SUFFIX, LONG_WINDOW
from ..util import read_dict
from .base import (LIMIT_RE, auth_error, challenged, MAX_ARG_BYTES, MAX_CACHE_BREAKPOINTS, Provider, RunUsage, cap_cache_breakpoints,
                   cli_output, last_json_object, request_rejected, status_check, strict_schema,
                   drop_nulls, head80, input_hash, isolated_module_argv, jsonl_from, CMD_MAX)

EXCLUDE_DYNAMIC = "--exclude-dynamic-system-prompt-sections"
APPEND_SYSTEM = "--append-system-prompt"
APPEND_SYSTEM_FILE = "--append-system-prompt[-file]"   # how `--help` names the (unlisted) file form
SYSTEM_PROMPT = "--system-prompt"
SYSTEM_PROMPT_FILE = "--system-prompt[-file]"   # likewise for the replacing flag
INPUT_FORMAT = "--input-format"
# The prompt cache lifetimes the CLI takes in CLAUDE_CODE_PROMPT_CACHE_TTL. Unset, it picks 1 h on a
# plan within its limits and 5 min otherwise (API key, or a plan past its limits).
CACHE_TTLS = ("5m", "1h")
_FLAGS: dict[str, bool] = {}   # CLI flag support, probed once per daemon from `claude --help`
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
# Claude Code's bundled skills, which workers have never used: listed by name only (still callable),
# which saves ~2.1k tokens a call. "off" and disableBundledSkills both add tokens instead. Then the
# skills of its built-in plugins, and the Anthropic skills a claude.ai account brings: by name only
# they cut a worker's first call by another ~2.1k tokens (CLI 2.1.296). No worker called Skill in
# the 14 days to 2026-10-24. Plugin skills (tt-project's own, a project's plugin_dirs) stay listed.
# --disable-slash-commands is no way out: it drops the Skill tool, and every plugin skill with it.
BUNDLED_SKILLS = ("dataviz", "update-config", "keybindings-help", "code-review", "simplify",
                  "fewer-permission-prompts", "loop", "schedule", "claude-api", "workflow-authoring", "run",
                  "init", "security-review", "deep-research", "design", "design-sync", "verify", "debug",
                  "batch", "doctor", "run-skill-generator", "plugin-authoring",
                  *(f"anthropic-skills:{name}" for name in ("docs", "docx", "google-workspace", "import-memory",
                                                            "morning", "pdf", "pptx", "skill-creator", "xlsx")))
# A CLI flag that limits the built-in tools. Workers and reviewers no longer get it:
# they run on Claude Code's full standard tool set, Agent included, so they can start subagents. The
# harness's rules hold through ttp.hook's PreToolUse on every tool (subagents' calls included: their
# payload carries `agent_id`, checked live, CLI 2.1.296) and through permission rules, never by
# withholding a tool. The tools that would step outside the harness are refused by the hook with the
# way the harness offers instead (hook.HARNESS_TOOLS). Only these are still withheld: the web tools
# under the no_internet restriction, and a project's own providers.claude.disallowed_tools.
TOOLS = "--tools"
# The user's claude.ai connectors load in every run that is not isolated (--strict-mcp-config drops them
# too): their deferred tool names and instructions, also for those that need a login. Measured on the
# first call of a 'reply OK' worker run (CLI 2.1.296, 17 connectors, 1 logged in): 16.5k tokens -> 14.5k
# with ENABLE_CLAUDEAI_MCP_SERVERS=false, which keeps the user's, project's and plugins' own servers.
# In the 14 days to 2026-10-24 no worker of three projects (~6,700 runs) called a connector's tool.
CONNECTORS_OFF = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
# A run that keeps them waits for their list before its first turn. By default the CLI loads them
# fully async and a resumed worker often starts without them (init mcp_servers [] in 8 of 10 of one
# project's worker runs on 2026-11-09); blocking, every replay had them. 2.1.285 reads MCP_CONNECT_TIMEOUT_MS for
# the connectors' wait (its changelog), MCP_TIMEOUT for the other servers. providers.<p>.connect_timeout_ms
# sets the wait (the default below).
CONNECT_TIMEOUT_MS = 20000
SLUG_MAX = 200   # longest transcript folder name Claude Code keeps whole; a longer one is cut and hashed
DEAD_BASE_URL = "http://127.0.0.1:9"   # nothing listens: a probe that must not reach the API
WINDOW_PROBE_TIMEOUT_S = 30
MIN_COMPACT_WINDOW = 100_000   # the CLI clamps its compaction window to MIN_COMPACT_WINDOW..LONG_WINDOW
TOKENS_PER_K = 1000
CONNECTORS_WAIT = {"MCP_CONNECTION_NONBLOCKING": "false", "MCP_CONNECT_TIMEOUT_MS": str(CONNECT_TIMEOUT_MS)}
CONNECTOR_PREFIXES = ("claude.ai", "claude_ai_", "mcp__claude_ai_")   # server name, its tools' prefix
WORKER_TOOLS = ("Bash", "Read", "Edit", "Write", "Skill", "ToolSearch")
WEB_TOOLS = ("WebFetch", "WebSearch")
SPAWN_TOOLS = ("Agent", "Task")   # Claude Code's subagent tool (older CLIs name it Task)


def _prompt_row(row: dict) -> bool:
    """A transcript row that opens a turn: a user message that is no tool's result."""
    c = (row.get("message") or {}).get("content") if isinstance(row.get("message"), dict) else None
    return row.get("type") == "user" and c is not None and not (
        isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c))


def _tail(rows: list[dict], cap: int) -> list[dict]:
    """The session's last turns, at most about `cap` tokens (4 characters each), opening on a user turn:
    the copy a run on another model starts from. Its start moves only in steps
    of half the cap as the session grows, so every fork between two steps sends the same history and
    reads the one cache entry the first wrote. The last turn alone when it is longer than the cap."""
    sizes = [len(json.dumps(r["message"])) // 4 if "message" in r else 0 for r in rows]
    total = sum(sizes)
    if total <= cap:
        return rows
    step = max(cap // 2, 1)
    floor = -(-(total - cap) // step) * step
    seen, cut = 0, None
    for i, r in enumerate(rows):
        if seen >= floor and _prompt_row(r):
            cut = i
            break
        seen += sizes[i]
    if cut is None:
        cut = max((i for i, r in enumerate(rows) if _prompt_row(r)), default=len(rows))
    out = rows[cut:]
    if out:
        out[0] = {**out[0], "parentUuid": None}   # the copy's first turn; nothing before it was kept
    return out


@register
class Claude(Provider):
    name = "claude"
    binaries = ("claude",)
    final_events = ("result",)   # base.stream_ended
    api_host, api_base_env = "api.anthropic.com", "ANTHROPIC_BASE_URL"
    # Measured (CLI 2.1.285, its system prompt and latest messages): three on a run's first call and
    # four on every later one (after a tool result or a schema retry). A user block's own mark on top
    # made those later calls fail with a 400 (found 5), losing the turn.
    # CLI 2.1.296 used three; giving the fourth to that mark (charter and memory as their own block)
    # was tried and measured: coordinator cost per turn rose and the hit rate barely moved. So all
    # four stay reserved and the stable part ends the system prompt.
    own_cache_breakpoints = 4
    login_hint = "run `claude` there and use /login"
    efforts = ("low", "medium", "high", "xhigh", "max")
    steer_hook = True   # worker_settings() routes PostToolUse through ttp.hook
    stop_hook = True    # and Stop (hook_settings)

    def __init__(self) -> None:
        self._windows: dict[str, int] = {}   # /autocompact output already read for each model id

    def credential_files(self) -> list[str]:
        return [str(claude_config_dir() / ".credentials.json")]

    def harness_hook(self, argv):
        return True   # every run's settings route PreToolUse through ttp.hook (hook_settings)

    def login_check(self) -> bool | None:
        b = self.binary()
        if not b or "status" not in cli_output(b, "auth", "--help"):
            return None   # a CLI without `claude auth status`
        got = status_check([b, "auth", "status", "--json"])
        if got is None:
            return None
        rc, text = got
        try:
            return bool(json.loads(text[text.index("{"):text.rindex("}") + 1]).get("loggedIn"))
        except ValueError:
            return rc == 0

    caps_budget = True   # --max-budget-usd
    coord_session = "agent"   # --resume <session id>
    compact_prompt = "/compact"   # a headless resume runs it and emits a compact_boundary
    resume_new_prompt = "reread"   # --system-prompt-file and --json-schema are per run, --resume or not
    session_format = "claude-code"   # projects/<cwd slug>/<id>.jsonl (fork_session); the chat provider's too
    tool_hooks = True
    subagent_model_env = "CLAUDE_CODE_SUBAGENT_MODEL"

    def coord_tool_set(self, cwd):
        # The session tools come only with ttp's tool hooks (coordtools.session_tool_args); a subclass
        # without them (chat) runs its coordinator turns tool-less.
        return ("full", "") if self.tool_hooks else ("none", "ttp's tool hooks are not wired for this provider yet")

    def build(self, *, role, model, effort, cwd, budget_usd, read_only, schema, restrictions,
              disallowed_tools=(), denied_reads=(), web=True):
        argv = [self.binary() or "claude", "-p", "--output-format", "stream-json", "--verbose", "--no-chrome"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if budget_usd:
            argv += ["--max-budget-usd", f"{float(budget_usd):.2f}"]
        if read_only:
            # No command execution, no web, user/project settings ignored: a decision-only turn.
            argv += ["--restricted", "--permission-mode", "dontAsk", "--disallowedTools", "Edit", "Write",
                     "NotebookEdit"]
        else:
            argv += ["--permission-mode", "bypassPermissions"]
        if schema:
            # Only each object's own required fields: requiring all of them made every answer pad its
            # unused fields with null (most of a coordinator answer). parse() reads it as sparse.
            argv += ["--json-schema", json.dumps(strict_schema(schema, require_all=False))]
        if not read_only:
            # The full standard tool set (TOOLS above): only the web tools where the run may not use the
            # web, and the project's own denylist, are withheld.
            web = web and not restrictions.get("no_internet")
            denied = [] if web else list(WEB_TOOLS)
            denied += [t for t in disallowed_tools if t not in denied]
            if denied:
                argv += ["--disallowedTools", *denied]
            argv += ["--settings", json.dumps(worker_settings(denied_reads))]
            # Workers start in many different worktrees; with the per-directory sections out of the
            # system prompt, it stays cached across them (measured: ~30% fewer cache-write tokens).
            if self.supports(EXCLUDE_DYNAMIC):
                argv.append(EXCLUDE_DYNAMIC)
        # A headless run kills its background tasks when it exits, so a job started that way dies
        # with the worker and the run ends with no hand-off. Without them, long jobs are detached.
        env = {"CLAUDE_CODE_ENABLE_CFC": "0", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
        # Each command first puts the harness bin back first on PATH (loopproxy).
        from ..loopproxy import env_file
        env.update(env_file(os.environ))
        return argv, env

    def compact_env(self, tokens: int) -> dict[str, str]:
        # Honoured by headless stream-json runs (checked live: a `compact_boundary` event follows).
        # CLAUDE_AUTOCOMPACT_PCT_OVERRIDE alone did not compact there. The CLI clamps the value to
        # 100000-1000000 (https://code.claude.com/docs/en/env-vars); it is clamped here too, so the
        # run's recorded environment shows the window that applies.
        if not tokens or tokens <= 0:
            return {}
        return {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(min(max(int(tokens), MIN_COMPACT_WINDOW), LONG_WINDOW))}

    def _autocompact(self, model: str) -> str:
        # `/autocompact` prints the window setting and the model's cap without an API call.
        env = {**os.environ, "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(LONG_WINDOW), "ANTHROPIC_BASE_URL": DEAD_BASE_URL}
        try:
            return subprocess.run([self.binary() or "claude", "--model", model, "-p", "/autocompact"],
                                  capture_output=True, text=True, timeout=WINDOW_PROBE_TIMEOUT_S, env=env, cwd="/").stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    @staticmethod
    def _window_of(out: str) -> int:
        # The CLI takes the smaller of CLAUDE_CODE_AUTO_COMPACT_WINDOW and the model's own window, and gives
        # a model id its table lacks (a newer one than the installed CLI knows) 200k, which no setting
        # raises; a "[1m]" id gets 1M (checked live on 2.1.296: "capped to 200k by model"). With the window
        # set to the 1M ceiling, no cap line means 1M.
        if "Auto-compact window for" not in out:
            return 0
        m = re.search(r"capped to (\d+(?:\.\d+)?)([kM]) by model", out)
        return int(float(m.group(1)) * (TOKENS_PER_K if m.group(2) == "k" else LONG_WINDOW)) if m else LONG_WINDOW

    def model_window(self, model: str) -> int:
        if model not in self._windows:
            self._windows[model] = self._window_of(self._autocompact(model))
        return self._windows[model]

    def long_form(self, model: str) -> str:
        # The CLI prints a model id it knows by its display name and one its table lacks as typed. A newer
        # id than the CLI knows has at least the window of its family's previous version, which the CLI
        # does know: when that one is larger than the cap the unknown id gets, run the "[1m]" form.
        parent = re.sub(r"-\d+$", "", model)
        if model.endswith(LONG_SUFFIX) or parent == model:
            return model
        out = self._autocompact(model)
        self._windows[model] = window = self._window_of(out)
        label = re.search(r"Auto-compact window for (\S+):", out)
        if not label or label.group(1) != model or self.model_window(parent) <= window:
            return model
        run = model + LONG_SUFFIX
        self._windows[run] = LONG_WINDOW
        return run

    def cap_output(self, argv: list[str], chars: int) -> list[str]:
        # `bashOutputMaxChars` (CLI 2.1.285): longer output of a successful command is saved to a file
        # and the model gets a short preview plus the path. The CLI clamps it to 4000-128000.
        if not chars or chars <= 0 or "--settings" not in argv:
            return argv
        i = argv.index("--settings") + 1
        try:
            settings = json.loads(argv[i])
        except (IndexError, ValueError):
            return argv
        settings["bashOutputMaxChars"] = min(max(int(chars), 4000), 128000)
        return [*argv[:i], json.dumps(settings), *argv[i + 1:]]

    def cache_env(self, ttl: str) -> dict[str, str]:
        return {"CLAUDE_CODE_PROMPT_CACHE_TTL": ttl} if ttl in CACHE_TTLS else {}

    def cached_input(self, stable: str, rest: str, ttl: str, log=None) -> tuple[list[str], str] | None:
        # The CLI passes a user block's own cache_control through (checked live, CLI 2.1.285: a second
        # call that changed only the last block read the first from the cache; without the mark it
        # missed). Its lifetime must match the CLI's (a longer one may not follow a shorter one), so it
        # is only set together with cache_env(ttl). The mark counts against own_cache_breakpoints.
        if (ttl not in CACHE_TTLS or self.own_cache_breakpoints >= MAX_CACHE_BREAKPOINTS
                or not self.supports(INPUT_FORMAT)):
            return None
        blocks = cap_cache_breakpoints(
            [{"type": "text", "text": stable, "cache_control": {"type": "ephemeral", "ttl": ttl}},
             {"type": "text", "text": rest}],
            MAX_CACHE_BREAKPOINTS - self.own_cache_breakpoints, source="claude cached input", log=log)
        if not any(isinstance(b, dict) and "cache_control" in b for b in blocks):
            return None   # no breakpoint to spare: `stable` ends the system prompt, under the CLI's own
        message = {"type": "user", "message": {"role": "user", "content": blocks}}
        return [INPUT_FORMAT, "stream-json"], json.dumps(message) + "\n"

    def supports(self, flag: str) -> bool:
        if flag not in _FLAGS:
            try:
                out = subprocess.run([self.binary() or "claude", "--help"], capture_output=True, text=True,
                                     timeout=20).stdout
            except (OSError, subprocess.SubprocessError):
                out = ""
            _FLAGS[flag] = flag in out
        return _FLAGS[flag]

    def _events(self, output_path: Path):
        try:
            with open(output_path, errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            yield json.loads(line)
                        except ValueError:
                            continue
        except FileNotFoundError:
            return

    def append_system_args(self, path: Path) -> list[str]:
        if self.supports(APPEND_SYSTEM_FILE):
            return ["--append-system-prompt-file", str(path)]
        return self._inline(APPEND_SYSTEM, path) if self.supports(APPEND_SYSTEM) else []

    def system_prompt_args(self, path: Path) -> list[str]:
        """Arguments that make the text in `path` the whole system prompt; [] when it cannot go on
        the command line, and the text then leads the prompt."""
        if self.supports(SYSTEM_PROMPT_FILE):
            return ["--system-prompt-file", str(path)]
        return self._inline(SYSTEM_PROMPT, path)

    @staticmethod
    def _inline(flag: str, path: Path) -> list[str]:
        # A CLI without the file flag takes the text as one argument. Linux refuses one longer than
        # 128 KiB (E2BIG: the agent never starts), so longer text leads the prompt instead.
        text = Path(path).read_text()
        return [flag, text] if len(text.encode()) <= MAX_ARG_BYTES else []

    def isolation_args(self) -> list[str]:
        # Flag settings (the harness hook) and --plugin-dir load whatever the sources are.
        return ["--strict-mcp-config", "--setting-sources", "project,local"]

    def keep_connectors(self, argv: list[str], deny: list[str]) -> list[str] | None:
        # Not strict, so the account's connectors load; every server in `deny` is kept out twice:
        # deniedMcpServers in the run's flag settings stops it starting at all, and a whole-server
        # --disallowedTools rule (mcp__<server>) hides its tools (both checked live, CLI 2.1.296).
        argv = list(argv)
        tail = ["-"] if argv[-1:] == ["-"] else []
        argv = argv[:len(argv) - len(tail)]
        if "--settings" in argv:
            i = argv.index("--settings") + 1
            try:
                settings = json.loads(argv[i])
            except ValueError:
                return None   # a settings file, not JSON: stay strict rather than lose either
        else:
            settings, i = {}, None
        if deny:
            settings = {**settings, "deniedMcpServers": [*(settings.get("deniedMcpServers") or []),
                                                         *({"serverName": n} for n in deny)]}
        if i is None:
            argv += ["--settings", json.dumps(settings)]
        else:
            argv[i] = json.dumps(settings)
        from ..mcpgap import tool_name
        if deny:   # one comma-separated value; --disallowedTools takes several, so a flag follows it
            argv += ["--disallowedTools", ",".join(dict.fromkeys(f"mcp__{tool_name(n)}" for n in deny))]
        return argv + ["--setting-sources", "project,local"] + tail

    def mcp_server_names(self, dirs: list[str]) -> list[str]:
        return list(dict.fromkeys(n for scope in self._scopes(dirs) if isinstance(scope, dict) for n in scope))

    def _scopes(self, dirs: list[str]) -> list:
        # Claude Code's own scopes, most specific first: local (per directory, in the user's
        # config), project (`.mcp.json`), user. `claude mcp get` has no machine-readable output.
        user_cfg = read_dict(claude_config_path())
        scopes = [((user_cfg.get("projects") or {}).get(d) or {}).get("mcpServers") for d in dirs]
        scopes += [read_dict(Path(d) / ".mcp.json").get("mcpServers") for d in dirs]
        scopes.append(user_cfg.get("mcpServers"))
        return scopes

    def mcp_servers(self, names: list[str], dirs: list[str]) -> tuple[dict, list[str]]:
        scopes = self._scopes(dirs)
        found: dict = {}
        for name in names:
            for scope in scopes:
                if isinstance(scope, dict) and isinstance(scope.get(name), dict):
                    found[name] = scope[name]
                    break
        return found, [n for n in names if n not in found]

    def connector_env(self, keep: bool, timeout_ms: int | None = None) -> dict[str, str]:
        if not keep:
            return dict(CONNECTORS_OFF)
        try:   # a hand-edited config value that is no whole number keeps the default
            ms = int(timeout_ms) if timeout_ms is not None and not isinstance(timeout_ms, bool) else 0
        except (TypeError, ValueError):
            ms = 0
        return {**CONNECTORS_WAIT, **({"MCP_CONNECT_TIMEOUT_MS": str(ms)} if ms > 0 else {})}

    def is_connector(self, name: str) -> bool:
        return str(name).lower().startswith(CONNECTOR_PREFIXES)

    def with_mcp_config(self, argv: list[str], path: Path) -> list[str]:
        # --mcp-config takes several values, so a flag must follow it, never a positional argument.
        # A run that keeps connectors (keep_connectors) has --setting-sources in place of the strict flag.
        flag = next((f for f in ("--strict-mcp-config", "--setting-sources") if f in argv), None)
        i = argv.index(flag) if flag else len(argv)
        return argv[:i] + ["--mcp-config", str(path)] + argv[i:]

    def session_args(self, session_id: str) -> list[str]:
        return ["--session-id", session_id] if session_id and self.supports("--session-id") else []

    def resume_args(self, session_id: str) -> list[str]:
        return ["--resume", session_id] if session_id and self.supports("--resume") else []

    def session_saved(self, session_id: str, cwd: str, env: dict | None = None) -> bool:
        if not session_id or "/" in session_id:
            return False
        return any((f / f"{session_id}.jsonl").is_file() for f in _session_folders(cwd, env))

    def session_paths(self, session_id: str, cwd: str, env: dict | None = None) -> list[Path]:
        """The session's transcript and its subagents' in the folder its working directory names, under
        the run's own config directory and the daemon's. Never a walk of every project: a daemon step
        calls this (session_paths_wide is the search for a session kept elsewhere)."""
        if not session_id or not re.fullmatch(r"[A-Za-z0-9-]+", session_id):
            return []
        out: list[Path] = []
        for folder in _session_folders(cwd, env):
            out += [f for f in (folder / f"{session_id}.jsonl",) if f.is_file()]
            out += sorted((folder / session_id).glob("**/*.jsonl"))
        return out

    wide_session_search = True

    def session_paths_wide(self, session_id: str, env: dict | None, until: float) -> tuple[list[Path], bool]:
        """The session's files in any project folder (a moved working directory), and whether the search
        finished before the monotonic time `until`. Walks every project: never inside a daemon step."""
        if not session_id or not re.fullmatch(r"[A-Za-z0-9-]+", session_id):
            return [], True
        out: list[Path] = []
        for base in _config_dirs(env):
            try:
                with os.scandir(base / "projects") as it:
                    for d in it:
                        if time.monotonic() > until:
                            return out, False
                        folder = Path(d.path)
                        out += [f for f in (folder / f"{session_id}.jsonl",) if f.is_file()]
                        out += sorted((folder / session_id).glob("**/*.jsonl"))
            except OSError:
                continue
        return out, True

    fork_tail = True

    def fork_session(self, session_id: str, cwd: str, env: dict | None, new_id: str, tail_tokens: int = 0,
                     src_cwd: str = "") -> str:
        # A copy, not `--fork-session`: Claude Code looks a session up under the run's working directory
        # (and its config directory), and the coordinator runs elsewhere. The copy starts at the session's
        # last compaction and ends at its last whole answer with no tool call open (a wake still running
        # leaves a partial tail), every line carries the new id, and it is written owner-only beside the
        # run's other transcripts.
        if not re.fullmatch(r"[A-Za-z0-9-]+", new_id or ""):
            return "bad session id"
        slug = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
        if len(slug) > SLUG_MAX:
            return "the run's working directory path is too long to place a session copy"
        src = [x for x in self.session_paths(session_id, src_cwd or cwd, env) if x.name == f"{session_id}.jsonl"]
        if not src:
            return "the session's transcript is not on disk"
        raw = max(src, key=lambda x: x.stat().st_mtime).read_bytes()
        # Walk the lines from the end: drop those after the last whole answer, and stop at the last
        # compaction before it (the agent resumes from there anyway, and the copy stays small), so the
        # lines before that compaction are never split, decoded or parsed.
        rows: list[dict] = []
        end = raw.rfind(b"\n")   # a line not yet ended by a newline is partial
        while end >= 0:
            start = raw.rfind(b"\n", 0, end) + 1
            line, end = raw[start:end].decode(errors="replace"), start - 1
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or (not rows and not _whole_answer(row)):
                continue
            rows.append(row)
            if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
                break
        rows.reverse()
        if tail_tokens > 0:
            rows = _tail(rows, tail_tokens)
        if not rows:
            return "the session has no finished answer to start from"
        for row in rows:
            if "sessionId" in row:
                row["sessionId"] = new_id
        own = (env or {}).get("CLAUDE_CONFIG_DIR")
        folder = (Path(own).expanduser() if own else claude_config_dir()) / "projects" / slug
        from ..project import durable_write
        durable_write(folder / f"{new_id}.jsonl", "".join(json.dumps(r) + "\n" for r in rows), mode=0o600)
        return ""

    fork_compact = True
    COMPACT_COPY_TIMEOUT_S = 300

    def session_size(self, session_id: str, cwd: str, env: dict | None = None) -> int:
        """The bytes of the session's transcript (0 when it is not on disk)."""
        try:
            return max([x.stat().st_size for x in self.session_paths(session_id, cwd, env)
                        if x.name == f"{session_id}.jsonl"], default=0)
        except OSError:
            return 0

    def drop_session(self, session_id: str, cwd: str, env: dict | None = None) -> None:
        """Delete a session this harness made (a compacted copy it replaced); never one it did not."""
        for x in self.session_paths(session_id, cwd, env):
            if x.name == f"{session_id}.jsonl":
                x.unlink(missing_ok=True)

    def compact_copy(self, session_id: str, cwd: str, env: dict | None, new_id: str, instructions: str = "",
                     src_cwd: str = "") -> dict:
        """A copy of the session (fork_session) that one headless `/compact` run has summarized in place:
        {"tokens": its size after, "pre": before, "usd": what the run cost} or {"error": why not}. A fork
        of that copy (fork_session ends a compacted session on its summary) starts with the summary alone, so
        the agent finds nothing to compact at its start."""
        if err := self.fork_session(session_id, cwd, env, new_id, src_cwd=src_cwd):
            return {"error": err}
        path = next((x for x in self.session_paths(new_id, cwd, env) if x.name == f"{new_id}.jsonl"), None)
        before = _cost_state(path) if path else 0.0
        argv = [self.binary() or "claude", "-p", f"/compact {instructions}".strip(), "--resume", new_id,
                "--output-format", "stream-json", "--verbose"]
        try:
            got = subprocess.run(argv, capture_output=True, text=True, timeout=self.COMPACT_COPY_TIMEOUT_S, cwd=cwd,
                                 env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            return {"error": f"compaction did not finish: {type(e).__name__}"}
        meta, total = {}, 0.0
        for line in got.stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("subtype") == "compact_boundary":
                meta = ev.get("compact_metadata") or {}
            elif ev.get("type") == "result":
                total = float(ev.get("total_cost_usd") or 0)
        usd = round(max(total - before, 0.0), 4)
        if not meta.get("post_tokens"):
            return {"error": "the session was not compacted: " + (got.stderr or got.stdout)[-200:].strip(),
                    "usd": usd}
        return {"tokens": int(meta["post_tokens"]), "pre": int(meta.get("pre_tokens") or 0), "usd": usd}

    def plugin_args(self, dirs: list[str]) -> list[str]:
        out: list[str] = []
        for d in dirs:
            out += ["--plugin-dir", d]
        return out

    def activity(self, output_path, offset=0):
        """stream-json: an assistant message's tool_use blocks are calls, a user message's
        tool_result blocks their results (is_error: a failed command or a refused call)."""
        lines, offset = jsonl_from(Path(output_path), offset, (b'"tool_use"', b'"tool_result"'))
        events = []
        for ev in lines:
            content = (ev.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    key = next((k for k in ("command", "file_path", "pattern", "path", "url", "query",
                                            "description", "skill") if isinstance(inp.get(k), str)), None)
                    cmd = inp.get("command") if isinstance(inp.get("command"), str) else ""
                    events.append({"kind": "call", "id": str(b.get("id") or ""), "tool": str(b.get("name") or ""),
                                   "input_head": head80(inp[key] if key else inp), "is_error": None, "ts": None,
                                   "hash": input_hash(str(b.get("name") or ""), inp), "command": cmd[:CMD_MAX]})
                elif b.get("type") == "tool_result":
                    events.append({"kind": "result", "id": str(b.get("tool_use_id") or ""), "tool": "",
                                   "input_head": "", "is_error": bool(b.get("is_error")), "ts": None})
        return events, offset

    def parse(self, output_path, stderr_path=None) -> RunUsage:
        u = RunUsage()
        last_text = ""
        saw_result = False
        rejected = ""
        typed: list[str] = []   # assistant `error` events and a failed result's errors and message
        # One API message streams as several events (one per content block), each repeating its
        # usage: count every message id once, at its highest reading.
        per_msg: dict[str, dict[str, int]] = {}
        reported: dict[str, set[str]] = {}
        cache_keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        cache_complete = False
        tool_ids: set[str] = set()   # tool calls, each block once (a streamed message repeats its blocks)
        # Subagents the run started (an Agent call, Task in older CLIs), each call once, by subagent_type.
        spawns: dict[str, str] = {}
        u.extra["subagents_spawned"] = 0
        pending: tuple[str, dict] | None = None   # the newest main-agent StructuredOutput call not run yet
        for n, ev in enumerate(self._events(output_path)):
            t = ev.get("type")
            if t == "rate_limit_event":
                u.extra["windows"] = windows_from_event(ev)
                u.extra["credits"] = credits_from_event(ev)
                info = ev.get("rate_limit_info") or {}
                if info.get("status") == "rejected":
                    rejected = f"rate limit rejected: {info.get('rateLimitType') or 'unknown'}"
            elif t == "assistant":
                msg = ev.get("message") or {}
                if ev.get("error"):
                    typed.append(f"{ev['error']}: " + " ".join(str(b.get("text") or "") for b in msg.get("content") or []
                                                         if isinstance(b, dict) and b.get("type") == "text"))
                us = msg.get("usage") or {}
                ident = str(msg.get("id") or f"event-{n}")
                seen = per_msg.setdefault(ident, {})
                reported.setdefault(ident, set()).update(k for k in cache_keys
                                                        if isinstance(us.get(k), int) and us[k] >= 0)
                for k in USAGE_KEYS:
                    seen[k] = max(seen.get(k, 0), int(us.get(k) or 0))
                for block in msg.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_ids.add(str(block.get("id") or f"{ident}:{len(tool_ids)}"))
                        u.extra["tool_calls"] = len(tool_ids)
                        if block.get("name") in SPAWN_TOOLS:
                            args = block.get("input") if isinstance(block.get("input"), dict) else {}
                            spawns[str(block.get("id") or f"{ident}:{len(spawns)}")] = \
                                str(args.get("subagent_type") or "general-purpose")[:60]
                            u.extra["subagents_spawned"] = len(spawns)
                            u.extra["subagent_types"] = dict(Counter(spawns.values()))
                    if isinstance(block, dict) and block.get("type") == "text":
                        last_text = block.get("text") or last_text
                        # A coordinator that put its actions in an earlier message, then ended on prose
                        # (Daemon._finish_coordinator): a subagent's text never counts.
                        if not ev.get("parent_tool_use_id") and "actions" in (block.get("text") or "") \
                                and isinstance((last_json_object(block["text"]) or {}).get("actions"), list):
                            u.actions_text = block["text"]
                    elif isinstance(block, dict) and block.get("type") == "tool_use" \
                            and block.get("name") == "StructuredOutput" and not ev.get("parent_tool_use_id") \
                            and isinstance(block.get("input"), dict):
                        pending = (str(block.get("id") or ""), block["input"])
                    elif isinstance(block, dict) and block.get("type") == "tool_use" \
                            and self.is_connector(str(block.get("name") or "")):
                        # Its workers then keep the connectors (Daemon._connectors_needed).
                        used = u.extra.setdefault("connectors_used", [])
                        name = str(block["name"]).split("__")[1]
                        if name not in used:
                            used.append(name)
            elif t == "user" and pending:
                # The answer call ran (taken, refused by the schema or denied by a hook): never kept below.
                if any(isinstance(b, dict) and b.get("type") == "tool_result" and str(b.get("tool_use_id")) == pending[0]
                       for b in (ev.get("message") or {}).get("content") or []):
                    pending = None
            elif t == "system" and ev.get("subtype") == "init":
                if "model" in u.extra:   # a later init: the CLI started again, on the login it found then
                    u.extra["reinit"] = True
                u.session_id = ev.get("session_id", "")
                u.extra["model"] = ev.get("model", "")
            elif t == "result":
                saw_result = True
                usage = ev.get("usage") or {}
                cache_complete = all(isinstance(usage.get(k), int) and usage[k] >= 0 for k in cache_keys)
                u.cost_usd = float(ev.get("total_cost_usd") or 0.0)
                u.input_tokens = int(usage.get("input_tokens") or 0)
                u.output_tokens = int(usage.get("output_tokens") or 0)
                u.cache_read_tokens = int(usage.get("cache_read_input_tokens") or 0)
                u.cache_write_tokens = int(usage.get("cache_creation_input_tokens") or 0)
                if ids := model_usage_ids(ev):   # the model ids the run really used (pricing: daemon._list_cost)
                    u.extra["model_usage"] = ids
                u.final_text = ev.get("result") if isinstance(ev.get("result"), str) else json.dumps(ev.get("result"))
                u.structured = drop_nulls(ev.get("structured_output"), sparse=True)
                if ev.get("is_error"):
                    u.error = f"{ev.get('subtype')}: {str(ev.get('result'))[:300]}"
                    typed += [str(e) for e in ev.get("errors") or []] + [str(ev.get("result") or "")]
                else:
                    typed = []   # the CLI got past the errors it streamed
                u.extra["subtype"] = ev.get("subtype")
                if ev.get("subtype") == "error_max_budget_usd" and pending and not u.structured:
                    # The budget ran out on the call that gave the final answer, so the CLI never ran it.
                    # A tool block streams whole: the daemon may apply it (Daemon._finish_coordinator).
                    u.answer = drop_nulls(pending[1], sparse=True)
                u.session_id = ev.get("session_id", u.session_id)
        if not saw_result:
            # Ended before the result line (killed, lost): the tokens the stream showed are all there
            # is. The cost is left to the daemon, which prices them at this project's observed rate.
            u.final_text = last_text
            u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens = (
                sum(m[k] for m in per_msg.values()) for k in USAGE_KEYS)
            u.estimated = True
            cache_complete = bool(per_msg) and all(set(cache_keys) <= keys for keys in reported.values())
        # CLI turns/message IDs are not HTTP request counts (retries can be hidden).
        # Keep missing request metadata unknown rather than inventing a denominator.
        u.extra["cache_telemetry"] = {"complete": cache_complete, "requests": None,
                                      "source": "result" if saw_result else "messages"}
        # API messages and the first one's prompt (the prefix every later call re-reads): `ttp stats`
        prompts = [(m, t) for m, t in ((m, sum(m.get(k, 0) for k in cache_keys)) for m in per_msg.values()) if t]
        u.extra["cache_telemetry"].update(calls=len(prompts), first_context=prompts[0][1] if prompts else 0)
        if prompts:   # what the first call found cached: a cold start reads little (bud.cold_starts)
            u.extra["cache_telemetry"]["first_cache_read"] = prompts[0][0].get("cache_read_input_tokens", 0)
            # The last call's prompt and answer: the session's real size (coordsession.context_tokens).
            u.extra["cache_telemetry"]["last_context"] = prompts[-1][1] + prompts[-1][0].get("output_tokens", 0)
        stderr = ""
        if stderr_path and Path(stderr_path).exists():
            stderr = Path(stderr_path).read_text(errors="replace")[-2000:]
        # Not final_text: a killed worker's last message may just be discussing a 401 or a rate limit.
        blob = u.error + " " + stderr
        for ev in self._events(output_path):
            if ev.get("type") == "assistant" and ev.get("error") == "authentication_failed":
                # The CLI types a gateway's challenge page as an auth failure too ("Failed to
                # authenticate. API Error: 403 Attention Required!"): its own text tells them apart.
                said = " ".join(str(c.get("text") or "") for c in (ev.get("message") or {}).get("content") or []
                                if isinstance(c, dict))
                if challenged(said + " " + blob):
                    u.challenged = True
                else:
                    u.auth_failed = True
        if not u.cost_usd and challenged(blob) and not u.auth_failed:
            u.challenged = True
        elif not u.cost_usd and auth_error(blob):
            u.auth_failed = True
        hit = LIMIT_RE.search(blob)
        if (rejected or hit) and (u.error or not u.cost_usd) and not (u.auth_failed or u.challenged):
            u.limited, u.limit_note = True, rejected or hit.group(0)
        # Only a run that failed and spent nothing: a priced run's error was not the request.
        cause = next((t for t in typed if request_rejected(t)), "")
        if cause and (u.error or not saw_result) and not (u.cost_usd or u.output_tokens or u.auth_failed or u.limited
                                                           or u.challenged):
            u.request_error, u.error = True, cause[:400]
        return u

    def account(self) -> str:
        try:
            data = json.loads(claude_config_path().read_text())
        except (OSError, ValueError):
            return ""
        acct = data.get("oauthAccount") or {}
        who = acct.get("emailAddress") or ""
        org = acct.get("organizationName") or ""
        bill = acct.get("billingType") or data.get("billingType") or ""
        return " | ".join(x for x in (who, org if org and who not in org else "", bill) if x)

    def account_kind(self) -> str:
        try:
            data = json.loads(claude_config_path().read_text())
        except (OSError, ValueError):
            return ""
        return str((data.get("oauthAccount") or {}).get("billingType") or data.get("billingType") or "")


def model_usage_ids(ev: dict) -> list[str]:
    """The model ids a result event's modelUsage names, the most used (output, then input tokens) first."""
    mu = ev.get("modelUsage")
    if not isinstance(mu, dict):
        return []

    def used(k):
        v = mu[k] if isinstance(mu[k], dict) else {}
        return (int(v.get("outputTokens") or 0), int(v.get("inputTokens") or 0) + int(v.get("cacheReadInputTokens") or 0))
    return [str(k) for k in sorted(mu, key=used, reverse=True) if k][:8]


def result_models(path: Path) -> tuple[list[str], str]:
    """(modelUsage ids of the last result, the init event's model) read from a run's output.jsonl, or
    ([], '') when it has none; for runs booked before the ids were recorded."""
    ids, init = [], ""
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if '"modelUsage"' not in line and not (not init and '"init"' in line):
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "result":
                    ids = model_usage_ids(ev) or ids
                elif ev.get("type") == "system" and ev.get("subtype") == "init" and not init:
                    init = str(ev.get("model") or "")
    except OSError:
        return [], ""
    return ids, init


def result_total(path: Path) -> float | None:
    """The total_cost_usd of the last result event in a run's output.jsonl (for a resumed or forked
    session, the session's running total), or None when it has none."""
    total = None
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if '"total_cost_usd"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("type") == "result" and ev.get("total_cost_usd") is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        total = float(ev["total_cost_usd"])
    except OSError:
        return None
    return total


class CallsCost(NamedTuple):
    usd: float           # the run's Anthropic calls at list price
    calls: int           # how many calls (message ids) that is
    models: list[str]    # their model ids
    unknown: list[str]   # those no price row names: priced at a guessed row (over-counted)
    logged: int = 0      # calls whose final usage the session transcript gave


_MSG_ID = re.compile(rb'"id"\s*:\s*"(msg_[^"]+)"')


def _keep_highest(seen: dict, usage: dict) -> None:
    """Merge one reading of a message's usage into `seen`: each count at its highest reading (a nested
    one too, cache_creation's split and server_tool_use), any other value at its last one."""
    for k, v in usage.items():
        if isinstance(v, dict):
            sub = seen[k] if isinstance(seen.get(k), dict) else {}
            _keep_highest(sub, v)
            seen[k] = sub
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            old = seen.get(k)
            seen[k] = max(old, v) if isinstance(old, (int, float)) and not isinstance(old, bool) else v
        elif v not in (None, ""):
            seen[k] = v


def _logged_line(line: bytes, wanted: set[str] | None, got: dict[str, dict]) -> None:
    """Merge one session-log line's assistant usage into `got` (logged_usage, LogTail): only a message id
    in `wanted`, or any when `wanted` is None."""
    if b'"assistant"' not in line or b'"usage"' not in line:
        return
    if wanted is not None:
        ids = {m.decode(errors="replace") for m in _MSG_ID.findall(line)}
        if ids and not ids & wanted:   # most lines: another run's call, never parsed
            return
    try:
        ev = json.loads(line)
    except ValueError:
        return
    msg = ev.get("message") if isinstance(ev, dict) and isinstance(ev.get("message"), dict) else {}
    ident = str(msg.get("id") or "")
    if ev.get("type") == "assistant" and ident and (wanted is None or ident in wanted) \
            and isinstance(msg.get("usage"), dict):
        _keep_highest(got.setdefault(ident, {}), msg["usage"])


def logged_usage(paths, wanted: set[str]) -> dict[str, dict]:
    """The usage Claude Code's session transcripts (`paths`: the session's log and its subagents') recorded
    for each message id in `wanted`, every count at its highest reading: a call's final counts, which its
    stream line does not carry. Reads each file whole: for a run that is still going use a LogTail."""
    got: dict[str, dict] = {}
    for p in paths:
        try:
            f = open(p, "rb")
        except OSError:
            continue
        with f:
            for line in f:
                _logged_line(line, wanted, got)
    return got


class LogTail:
    """logged_usage for a run that is still going (Daemon.meter_running prices it every minute): each
    session log is read once, then only from the byte offset its last read ended at (a whole line), so a
    forked or resumed session's log of tens of MB is not read again each minute. A file that shrank or was
    replaced (another inode) is read again from its start. The first read of a file keeps only the ids
    `wanted` names (the session's earlier calls are not this run's); later reads keep every call's usage,
    since a call's log line can come before its stream line names it. Its figures are an estimate: the
    run's end books from a whole read (logged_usage)."""

    def __init__(self) -> None:
        self.files: dict[str, list] = {}   # path -> [(dev, inode), offset, {message id: usage}]
        self.read_bytes = 0                # bytes read over all passes (for tests and timing)

    def usage(self, paths, wanted: set[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        live = set()
        for p in paths:
            key = str(p)
            live.add(key)
            try:
                st = os.stat(p)
            except OSError:
                continue
            ent = self.files.get(key)
            if ent is None or ent[0] != (st.st_dev, st.st_ino) or st.st_size < ent[1]:
                ent = self.files[key] = [(st.st_dev, st.st_ino), 0, {}]
            if st.st_size > ent[1]:
                first = ent[1] == 0
                try:
                    with open(p, "rb") as f:
                        f.seek(ent[1])
                        for line in f:
                            if not line.endswith(b"\n"):   # a line still being written: read it next pass
                                break
                            ent[1] += len(line)
                            self.read_bytes += len(line)
                            _logged_line(line, wanted if first else None, ent[2])
                except OSError:
                    pass
            for ident in wanted & ent[2].keys():
                _keep_highest(out.setdefault(ident, {}), ent[2][ident])
        for key in set(self.files) - live:
            del self.files[key]
        return out


def stream_calls(path: Path, empty_ok: bool = False) -> tuple[dict[str, tuple[str, dict]], str] | None:
    """A run's Anthropic API calls named in its own stream output (output.jsonl), {message id: (model,
    usage)}, and the session id its init event names. Each assistant message is one call, streamed as one
    line per content block, each repeating its usage: every count is kept at its highest reading. A
    forked or resumed session's earlier calls are not in a run's stream; a subagent's calls are
    (parent_tool_use_id). '<synthetic>' messages (no API call) and another vendor's models (a chat
    endpoint's GLM) are not Anthropic spend. None when no assistant message carries usage, or one carries
    usage with no model id (a Claude Code that streams none, a run that never got an answer). With
    `empty_ok`, a stream with no assistant usage at all but an init event (Claude Code ran and made no
    call that answered) is ({}, session): a resumed or forked run books $0, never the session's total."""
    from .. import localspend
    per: dict[str, tuple[str, dict]] = {}
    saw, session = False, ""
    try:
        with open(path, "rb") as f:
            for n, line in enumerate(f):
                if not session and b'"init"' in line:
                    with contextlib.suppress(ValueError, AttributeError):
                        ev = json.loads(line)
                        if ev.get("type") == "system" and ev.get("subtype") == "init":
                            session = str(ev.get("session_id") or "")
                if b'"assistant"' not in line or b'"usage"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or ev.get("type") != "assistant":
                    continue
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                model = str(msg.get("model") or "")
                if not model:   # a call with no model id cannot be priced: the whole output is not per call
                    return None
                saw = True
                if model == localspend.SYNTHETIC or "claude" not in model.lower():
                    continue
                ident = str(msg.get("id") or ev.get("uuid") or f"line-{n}")
                _, seen = per.setdefault(ident, (model, {}))
                _keep_highest(seen, usage)
    except OSError:
        return None
    return (per, session) if saw or (empty_ok and session) else None


def price_calls(per: dict[str, tuple[str, dict]], overrides: dict | None = None,
                logged: dict[str, dict] | None = None) -> CallsCost:
    """The calls `per` (stream_calls) at list price, each at its own model (localspend.price: 5-minute and
    1-hour cache writes apart, web searches, fast mode), with `overrides` (the account's pricing.claude) on
    the table. A call's stream lines carry the usage from its start (output_tokens a handful): its counts
    in `logged` (logged_usage, the session log's final ones) are taken where higher."""
    from .. import localspend
    rows = localspend.table(overrides)
    usd, models, unknown, found = 0.0, set(), set(), 0
    for ident, (model, usage) in per.items():
        if logged and ident in logged:
            usage = dict(usage)
            _keep_highest(usage, logged[ident])
            found += 1
        got, est = localspend.price(model, usage, rows=rows)
        usd += got
        models.add(model)
        if est:
            unknown.add(model)
    return CallsCost(round(usd, 6), len(per), sorted(models), sorted(unknown), found)


def calls_cost(path: Path, overrides: dict | None = None, transcripts=(), tail: LogTail | None = None,
               empty_ok: bool = False) -> CallsCost | None:
    """What a run's Anthropic API calls cost at list price, each call once: the way Anthropic bills, which
    the session's total_cost_usd is not (in a resumed or forked session it is the running total, the
    parent's calls included). The calls are those the run's own stream names (stream_calls), each at its
    final usage from `transcripts`, Claude Code's session log and its subagents' logs (logged_usage;
    without them output is under-counted), priced by price_calls. None when the stream has no per-call
    usage: the caller books the old way. `tail` (a LogTail kept for a running run) reads the logs
    incrementally; `empty_ok` as stream_calls."""
    got = stream_calls(path, empty_ok)
    if got is None:
        return None
    per = got[0]
    logged = None
    if per and transcripts:
        logged = tail.usage(transcripts, set(per)) if tail is not None else logged_usage(transcripts, set(per))
    return price_calls(per, overrides, logged)


def subagent_calls(output_path: Path, session_id: str, env: dict | None = None, cwd: str = "") -> list[dict]:
    """A run's subagent API calls (the Agent or Task tool, nested ones too), which its result's usage
    leaves out: [{"model", "usage"}], each message once at its fullest reading (most output tokens).
    Read from the stream's events with parent_tool_use_id set and from the session's subagent
    transcripts (<config dir>/projects/*/<session>/subagents/), which also hold the messages and
    final token counts the stream leaves out."""
    best: dict[str, dict] = {}

    def take(n: int, ev, where: str) -> None:
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            return
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        usage, model = msg.get("usage"), str(msg.get("model") or "")
        if not isinstance(usage, dict) or model == "<synthetic>":   # written by the CLI, no API call
            return
        key = str(msg.get("id") or ev.get("uuid") or f"{where}:{n}")
        rank = (int(usage.get("output_tokens") or 0), sum(int(usage.get(k) or 0) for k in USAGE_KEYS))
        if key not in best or rank > best[key]["rank"]:
            best[key] = {"model": model, "usage": usage, "rank": rank}

    prov = Claude()
    for n, ev in enumerate(prov._events(Path(output_path))):
        if ev.get("parent_tool_use_id"):
            take(n, ev, "stream")
    for path in prov.session_paths(session_id, cwd, env):
        if "subagents" in path.parts:
            for n, ev in enumerate(prov._events(path)):
                take(n, ev, str(path))
    return [{"model": c["model"], "usage": c["usage"]} for c in best.values()]


def _cost_state(path: Path) -> float:
    """The running total (USD) of the last `cost-state` line of a transcript; 0 when it has none."""
    try:
        for line in reversed(path.read_bytes().splitlines()):
            if b'"cost-state"' in line:
                row = json.loads(line)
                if isinstance(row, dict) and row.get("type") == "cost-state":
                    return float(row.get("totalCostUSD") or 0)
    except (OSError, ValueError, TypeError):
        pass
    return 0.0


def _whole_answer(row: dict) -> bool:
    """A transcript line that is the assistant's answer with no tool call left open after it: a text
    answer, or a --json-schema run's StructuredOutput call (the coordinator's every answer; it gets no
    tool result, and a resume continues from exactly there)."""
    if row.get("isCompactSummary") is True:   # a compacted session ends on its summary
        return True
    if row.get("type") != "assistant":
        return False
    content = (row.get("message") or {}).get("content")
    if not isinstance(content, list):
        return isinstance(content, str) and bool(content.strip())
    blocks = [b for b in content if isinstance(b, dict)]
    calls = {b.get("name") for b in blocks if b.get("type") == "tool_use"}
    if calls:
        return calls == {"StructuredOutput"}
    return any(b.get("type") == "text" for b in blocks)


def claude_config_dir() -> Path:
    """Where Claude Code keeps credentials and session transcripts."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def _config_dirs(env: dict | None) -> list[Path]:
    """The run's own config directory (another account's), then the daemon's."""
    own = (env or {}).get("CLAUDE_CONFIG_DIR")
    return list(dict.fromkeys(([Path(own).expanduser()] if own else []) + [claude_config_dir()]))


_LONG_FOLDERS: dict[tuple[Path, str], tuple[int, list[Path]]] = {}   # (projects/, slug) -> (its mtime, matches)


def _session_folders(cwd: str, env: dict | None) -> list[Path]:
    """Claude Code's transcript folders for a working directory: its path with every character but
    letters and digits as "-" (one over SLUG_MAX characters is cut and hashed, so the folders with that
    start), under each config directory. None without a directory."""
    if not cwd:
        return []
    slug = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
    out: list[Path] = []
    for base in _config_dirs(env):
        out += [base / "projects" / slug] if len(slug) <= SLUG_MAX else _long_folders(base / "projects", slug)
    return out


def _long_folders(projects: Path, slug: str) -> list[Path]:
    """The folders of a cut and hashed slug. The hash depends on the runtime Claude Code ran in, so the
    folders are found by listing projects/ (thousands of entries); that answer is reused while projects/
    is unchanged. One changed within statcache.RACY_S is listed every time: a coarse clock can hide a
    second quick change."""
    try:
        st = projects.stat()
    except OSError:
        return []
    seen = _LONG_FOLDERS.get((projects, slug))
    if seen and seen[0] == st.st_mtime_ns:
        return seen[1]
    found = sorted(projects.glob(f"{slug[:SLUG_MAX]}-*"))
    if time.time() - st.st_mtime > statcache.RACY_S:
        _LONG_FOLDERS[(projects, slug)] = (st.st_mtime_ns, found)
    return found


def claude_config_path() -> Path:
    """Where Claude Code keeps user- and local-scope MCP servers."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base).expanduser() / ".claude.json" if base else Path.home() / ".claude.json"


STOP_HOOK_TIMEOUT_S = 150   # over handoffcheck.STOP_BUDGET_S: the hook ends the checks itself


def hook_settings() -> dict:
    """Route tool-use and Stop events through `ttp.hook`, so coordinator updates reach a running worker,
    Bash calls cannot get around the PR draft guard and a task run does not end without a hand-off.

    Passed as JSON on the command line: nothing is written to the user's settings files, and one
    project never changes another's behavior.
    """
    runtime = str(Path(__file__).resolve().parents[2])
    cmd = shlex.join(isolated_module_argv("ttp.hook", runtime))   # never imports from the worktree
    return {"hooks": {"PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": f"{cmd} PostToolUse",
                                                                  "timeout": 20}]}],
                      # A failed call gets no PostToolUse: the same updates.
                      "PostToolUseFailure": [{"matcher": "*", "hooks": [{"type": "command",
                                                                         "command": f"{cmd} PostToolUseFailure",
                                                                         "timeout": 20}]}],
                      # Denies Bash calls that would get around the harness's PR draft guard, and edits
                      # to the harness's gh wrapper and gh.d pre-hooks outside a harness task, and connector
                      # posts to others without the AI-authorship tag (aitag), and file tool reads of a
                      # credential store (credguard).
                      # Every tool, so a tool the run has but no guard knows still meets the hook
                      # (HARNESS_TOOLS, the reviewer's write rule), and subagents' calls too.
                      "PreToolUse": [{"matcher": "*",
                                      "hooks": [{"type": "command", "command": f"{cmd} PreToolUse", "timeout": 20}]}],
                      # After a compaction, the task run's role and task again (rolerestore.py).
                      "SessionStart": [{"matcher": "compact",
                                        "hooks": [{"type": "command", "command": f"{cmd} SessionStart", "timeout": 20}]}],
                      # Refuses to end a task run whose result.json is missing or no hand-off (twice at most),
                      # or fails a hand-off check (the checks get handoffcheck.STOP_BUDGET_S in all).
                      "Stop": [{"hooks": [{"type": "command", "command": f"{cmd} Stop",
                                           "timeout": STOP_HOOK_TIMEOUT_S}]}]},
            "env": {"PYTHONPATH": runtime}}


def lean_settings() -> dict:
    """Bundled skills by name only, no auto-memory: a worker's, and a full-tools coordinator's, so a
    fork of its session lists the same skills (ctxfork.shape_argv)."""
    return {"skillOverrides": {name: "name-only" for name in BUNDLED_SKILLS}, "autoMemoryEnabled": False}


def worker_settings(denied_reads=()) -> dict:
    """The hook, plus a leaner context: bundled skills by name only, no auto-memory (the project
    keeps its own). Skills from a project's plugin dirs stay fully listed. Each absolute path in
    `denied_reads` gets a Read deny rule (`//` starts an absolute path in a rule); deny rules hold
    under bypassPermissions."""
    out = {**hook_settings(), **lean_settings(),
           # No Bash sandbox, even one the user's own settings turn on.
           "sandbox": {"enabled": False}}
    if denied_reads:
        out["permissions"] = {"deny": [f"Read(/{p})" for p in denied_reads if os.path.isabs(p)]}
    return out


def windows_from_event(ev: dict) -> list[dict]:
    info = ev.get("rate_limit_info") or {}
    out = []
    for name, w in (info.get("unifiedWindows") or {}).items():
        util = w.get("utilization")
        if util is None:
            continue
        util = float(util)
        out.append({"window": name, "utilization": util * 100 if util <= 1.0 else util,
                    "resets_at": w.get("resetsAt")})
    return out


def credits_from_event(ev: dict) -> dict:
    """The event's overage fields as a credits.parse reading: paid credits are open only when
    `overageStatus` is 'allowed', closed for any other status or a disabled reason, and unknown
    (None) when the event carries neither."""
    from ..credits import parse
    info = ev.get("rate_limit_info") or {}
    status, reason = info.get("overageStatus"), info.get("overageDisabledReason")
    has = None
    if isinstance(status, str) and status:
        has = status == "allowed" and not reason
    elif isinstance(reason, str) and reason:
        has = False
    reading = parse({"credits": {"hasCredits": has}})
    reading["overage"] = {"status": status if isinstance(status, str) else None,
                          "using": info.get("isUsingOverage") if isinstance(info.get("isUsingOverage"), bool) else None,
                          "disabled_reason": reason if isinstance(reason, str) else None}
    return reading


def as_windows(extra_windows: list[dict], account: str) -> list[Window]:
    return [Window("claude", w["window"], w["utilization"], w.get("resets_at"), account) for w in extra_windows]
