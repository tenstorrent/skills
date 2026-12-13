# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What every agent harness adapter provides. Adapters build a command line and read results;
they never run anything themselves (the detached runner does), so they stay easy to test."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

# Services start with a minimal PATH; agent CLIs usually live in the user's own bin directories.
EXTRA_BIN_DIRS = ["~/.local/bin", "~/.npm-global/bin", "~/bin", "/opt/homebrew/bin", "/usr/local/bin",
                  "~/.bun/bin", "~/.cargo/bin"]

AUTH_RE = re.compile(r"(authentication_failed|failed to authenticate|authentication required|oauth (session|token) (expired|invalid)|"
                     r"not logged in|please (run )?/?login|invalid api key|unauthorized|(status|http|error)[ :=]*401\b)", re.I)

# A gateway's bot challenge or HTML error page in front of the API (a CDN's "Attention Required" or
# "Just a moment" page, its cf-mitigated header): the network path refused the request, not the
# account. It is a transient network fault, retried with backoff, never a logout, even after the
# CLI's own "Failed to authenticate" prefix (auth_error).
CHALLENGE_RE = re.compile(r"(attention required|cloudflare|cf-mitigated|cf-ray|just a moment|"
                          r"<!doctype html|<html[\s>]|<title>)", re.I)


def challenged(text: str) -> bool:
    """Whether `text` (a failed run's error or stderr) is a gateway challenge or HTML error page."""
    return bool(text and CHALLENGE_RE.search(text))


def auth_error(text: str) -> bool:
    """Whether `text` reports a real auth failure (a 401, an expired OAuth session, an invalid key, not
    logged in): AUTH_RE, and no gateway challenge (challenged), which is a network fault instead."""
    return bool(text and AUTH_RE.search(text) and not challenged(text))


LIMIT_RE = re.compile(r"(usage limit|limit reached|rate limit|quota exceeded|out of credits|"
                      r"insufficient (credits|balance|funds)|spend(ing)? limit)", re.I)
# The limits only the user can lift (funds or a spend control on the account), unlike a usage or
# rate limit that resets by itself.
FUNDS_RE = re.compile(r"(out of credits|insufficient (credits|balance|funds)|spend(ing)? limit|quota exceeded|"
                      r"credit balance)", re.I)


# The API rejected the request itself (a 400, an invalid request or schema): a retry sends the same
# request and fails the same way. Matched only on a failed run's typed error (an error event or its
# terminal result), never on stderr or the agent's text; an account error keeps its own recovery.
REQUEST_RE = re.compile(r"(invalid[ _-]?request|invalid[ _-](json[ _-])?schema|bad request|"
                        r"(status|http|error)[\" :=]*400\b)", re.I)
ACCOUNT_RE = re.compile(r"(\b(401|402|403|429)\b|authentication|permission_error|billing|rate[ _]limit|overloaded)", re.I)


def request_rejected(text: str) -> bool:
    return bool(text and REQUEST_RE.search(text) and not (
        ACCOUNT_RE.search(text) or AUTH_RE.search(text) or LIMIT_RE.search(text) or FUNDS_RE.search(text)))


# Strict output pads absent optional fields with null. These schedule fields also have an
# explicit-null operation; clear_fields distinguishes that operation from padding. Sparse
# legacy actions without clear_fields retain their original explicit-null semantics.
NULL_OPERATIONS = ("debounce_h", "rewake_after_h", "issue_lifecycle", "heal", "precheck", "budget_usd_run")


def normalize_action(action: dict) -> dict:
    clears = action.get("clear_fields") or []
    if not isinstance(clears, list) or any(k not in NULL_OPERATIONS for k in clears):
        raise ValueError("clear_fields must list nullable schedule fields")
    if clears and action.get("type") != "schedule_set":
        raise ValueError("clear_fields is only for schedule_set")
    legacy = "clear_fields" not in action
    out = {k: drop_nulls(v) for k, v in action.items() if k != "clear_fields" and
           (v is not None or legacy and k in NULL_OPERATIONS)}
    for k in clears:
        if action.get(k) is not None:
            raise ValueError(f"clear_fields {k}: supply null, not a value")
        out[k] = None
    return out


def drop_nulls(value, sparse: bool = False):
    """`sparse`: an answer under a schema that lets unused fields be left out (strict_schema with
    require_all=False). A null there is padding too, as under the all-required schema: only
    clear_fields clears a schedule field, so a left-out clear_fields is not the legacy form."""
    if isinstance(value, dict):
        if value.get("type") and ("clear_fields" in value or any(k in value for k in NULL_OPERATIONS)):
            if sparse and "clear_fields" not in value:
                value = {**value, "clear_fields": None}
            try:
                return normalize_action(value)
            except ValueError:
                return value   # the application boundary rejects an invalid clear operation
        return {k: drop_nulls(v, sparse) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_nulls(v, sparse) for v in value]
    return value


def strict_schema(schema, require_all: bool = True):
    """Close every object (including nullable objects and anyOf branches), and require all
    properties (require_all=False: only each object's own `required`, so an answer leaves unused
    fields out instead of padding them with nulls). Optional properties are nullable either way.
    Pattern validation stays in the local parser so the wire schema also works with
    providers/models that do not accept that keyword.
    Unspecified free-form objects are refused instead of silently losing their keys.
    """
    if not isinstance(schema, dict):
        return schema
    out = {k: v for k, v in schema.items() if k != "pattern"}
    for key in ("items",):
        if key in out:
            out[key] = strict_schema(out[key], require_all)
    if "anyOf" in out:
        out["anyOf"] = [strict_schema(s, require_all) for s in out["anyOf"]]
    if "$defs" in out:
        out["$defs"] = {k: strict_schema(v, require_all) for k, v in out["$defs"].items()}
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    if "object" in types or "properties" in schema:
        props = schema.get("properties")
        if not isinstance(props, dict):
            raise ValueError("strict output requires a full object properties schema")
        required = set(schema.get("required") or [])
        out["properties"] = {k: strict_schema(v, require_all) if k in required
                             else _nullable(strict_schema(v, require_all)) for k, v in props.items()}
        out["required"] = list(props) if require_all else [k for k in props if k in required]
        out["additionalProperties"] = False
    return out


def _nullable(sub):
    sub = dict(sub)
    if "anyOf" in sub or "$ref" in sub:
        if {"type": "null"} not in sub.get("anyOf", []):
            return {"anyOf": [sub, {"type": "null"}]}
        return sub
    t = sub.get("type")
    types = t if isinstance(t, list) else [t]
    sub["type"] = types if "null" in types else [*types, "null"]
    if "enum" in sub and None not in sub["enum"]:
        sub["enum"] = [*sub["enum"], None]
    return sub


# Starts a ttp module with only the runtime and the installed Python's own paths on sys.path (`python -I`): a
# hook or guard child starts in the agent's worktree, where `-m` would import a ttp/ or json.py the agent
# wrote there first. PYTHONPATH is ignored too, so the runtime comes as an argument (-P needs Python 3.11):
# `python -I -c <boot> <runtime> -m <module> <args>`, the same tail as a plain `python -m` line.
ISOLATED_BOOT = ("import sys,runpy;r,m=sys.argv[1],sys.argv[3];del sys.argv[1:4];sys.path.insert(0,r);"
                 "runpy.run_module(m,run_name='__main__',alter_sys=True)")


def isolated_module_argv(module: str, runtime: str, *args: str) -> list[str]:
    """`python -m <module> <args>` from `runtime`, never importing from the current directory."""
    return [sys.executable, "-I", "-c", ISOLATED_BOOT, runtime, "-m", module, *args]


# Linux refuses one argument longer than 128 KiB (MAX_ARG_STRLEN; the exec fails with E2BIG), so a
# provider passes longer text some other way: a file flag, or leading the prompt (stdin).
MAX_ARG_BYTES = 120_000
# The API takes at most this many cache_control breakpoints per request; one more fails the whole
# call with a 400 ("A maximum of 4 blocks with cache_control may be provided").
MAX_CACHE_BREAKPOINTS = 4
_TRIM_LOGGED: set[str] = set()


def cap_cache_breakpoints(blocks, limit: int = MAX_CACHE_BREAKPOINTS, source: str = "",
                          log=None) -> list:
    """Copies of `blocks` (content blocks, stable prefix first) with at most `limit` cache_control
    marks: the earliest are kept, as they cover the most stable prefix, and the later, more volatile
    ones are dropped. Logs once per `source` through `log` when it drops one. Never raises: on input
    it cannot read, every mark is dropped."""
    try:
        limit, kept, dropped, out = max(int(limit), 0), 0, 0, []
        for b in blocks:
            if isinstance(b, dict) and "cache_control" in b:
                if kept < limit:
                    kept += 1
                else:
                    b = {k: v for k, v in b.items() if k != "cache_control"}
                    dropped += 1
            out.append(b)
    except Exception:
        try:
            return [{k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b
                    for b in blocks]
        except Exception:
            return []
    if dropped and source not in _TRIM_LOGGED and log is not None:
        _TRIM_LOGGED.add(source)
        try:
            log(f"prompt cache: {source} had {kept + dropped} cache breakpoints with room for {limit}; "
                f"dropped {dropped} from the latest blocks")
        except Exception:
            pass
    return out


def new_session_id() -> str:
    """A new session id: a version 7 UUID, whose first 48 bits are the time in milliseconds, so a
    provider that files sessions by day (Codex) finds a copy's day from its id."""
    rand = uuid.uuid4().hex   # its variant bits stay; the time and version replace the rest
    return str(uuid.UUID(f"{int(time.time() * 1000):012x}7{rand[13:]}"))


def find_binary(*names: str) -> str | None:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
        for d in EXTRA_BIN_DIRS:
            c = Path(os.path.expanduser(d)) / n
            if c.is_file() and os.access(c, os.X_OK):
                return str(c)
    return None


def service_path() -> str:
    dirs = [os.path.expanduser(d) for d in EXTRA_BIN_DIRS] + ["/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return ":".join(dict.fromkeys(d for d in dirs if os.path.isdir(d)))


@dataclass
class RunUsage:
    cost_usd: float = 0.0
    estimated: bool = False          # True when computed from token counts, not reported
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    final_text: str = ""             # the agent's last message
    structured: dict | None = None   # schema-validated output, when requested and supported
    actions_text: str = ""           # the newest main-agent text holding an {"actions": [...]} object
    answer: dict | None = None       # a whole final answer the run's budget end kept from being applied
    auth_failed: bool = False        # the provider is logged out or its credentials are invalid
    challenged: bool = False         # a gateway challenge or HTML error page refused it: a network fault (challenged())
    limited: bool = False            # the provider refused for quota/limit reasons
    limit_note: str = ""
    error: str = ""
    request_error: bool = False      # a failed run's typed error: the API rejected the request (request_rejected)
    session_id: str = ""
    extra: dict = field(default_factory=dict)


class Provider:
    name = "base"
    binaries: tuple[str, ...] = ()
    # The API host a run needs to resolve: after a run could not reach it, new runs wait until it
    # resolves (Daemon.net_held). api_base_env names the variable that points the CLI elsewhere.
    api_host = ""
    api_base_env = ""
    login_hint = "log in to the agent CLI there"   # how the user fixes "logged out" on this provider
    efforts: tuple[str, ...] = ()    # effort levels the CLI takes, lowest first (failover keeps a pin in them)
    # The agent CLI enforces a run's budget itself (a flag), so the runner does not (cost_so_far).
    caps_budget = False
    model = ""                       # the run's model and the project's price rows, for providers
    prices: dict = {}                # whose cost is estimated from tokens (see use())
    billing = "auto"                 # the project's providers.<name>.billing (billing.declared)
    entry: dict | None = None        # the project's providers.<name> settings, for a login check that needs them
    # Read-only turns run from scratch_dir(), not the project: this agent otherwise loads the
    # project's AGENTS.md or rules from its working directory into a decision-only turn.
    isolate_read_only = False
    # Cache breakpoints the agent itself places on one request, at most (on any call of a run, not
    # only the first): runtime-added marks get what is left of MAX_CACHE_BREAKPOINTS.
    own_cache_breakpoints = 0
    # The agent keys its prompt cache to the session, so a fresh session misses even an identical
    # prefix (the coordinator resumes its one persistent session every wake: coordsession.py).
    cache_key_per_session = False
    # Workers get coordinator updates (steer.md) from a hook after each tool call (ttp.hook); without
    # one, `ttp note` and `ttp steer` print them (cli.print_update). Either marks them read (steerack).
    steer_hook = False
    # Its runs refuse to end without a valid hand-off in-run (ttp.hook Stop). Without one, the daemon
    # continues a run's session once to write it (Daemon._handoff_resume), where the session can resume.
    stop_hook = False
    # How a persistent coordinator session (coordsession.py) keeps its history between wakes: "agent"
    # when the CLI saves and resumes it (resume_args, session_saved, RunUsage.session_id); "" when it
    # cannot yet, and session_gap says why: its wakes then run stateless with that reason (the chat
    # provider only; every agent CLI the coordinator runs on keeps one).
    coord_session = ""
    session_gap = "its CLI keeps no session the harness can resume"
    # The prompt that makes a resumed session compact itself in place (a slash command in a headless
    # run), sent by the harness after a wake's answer (compactturn.py). "": the CLI has none, so its
    # session compacts at the start of the wake that crosses coordsession.limit().
    compact_prompt = ""

    @property
    def after_answer(self) -> bool:
        """Whether the harness compacts the coordinator session after a wake's answer (compactturn.py)
        rather than at the start of the wake that crosses coordsession.limit()."""
        return bool(self.compact_prompt)

    def compact_turn(self, argv: list[str], _session_id: str) -> tuple[list[str], str] | None:
        """(argv, stdin text) of the harness's compaction request on the resumed session: the answer's
        recorded request `argv` (already resuming it) with the compaction prompt. None: it cannot be built."""
        return (argv, self.compact_prompt) if self.compact_prompt else None

    def compact_note(self, _out: bytes) -> str:
        """The summary a compaction turn returned as its answer (a provider with no compaction switch,
        compactturn.py saves it as the session's note); "" for one whose CLI compacts itself."""
        return ""

    def compact_result(self, out: bytes, _session_id: str, since: float, _env: dict | None = None) -> int | None:
        """The history's size right after a compaction turn that began at `since` (`out`: its output;
        0: the agent gave none), from Claude Code's compact_boundary event; None when nothing compacted."""
        for line in out.splitlines():
            if b'"compact_boundary"' not in line:
                continue
            try:
                meta = json.loads(line).get("compact_metadata") or {}
            except ValueError:
                continue
            return int(meta.get("post_tokens") or meta.get("postTokens") or 0)
        return None

    # How a resumed coordinator session takes a changed system prompt, charter or schema
    # (coordsession.decide, changed_block): "reread", the resumed run takes this run's system prompt
    # and schema; "diff", the harness also sends the system prompt's diff, as the resume may keep the
    # old one; "": it cannot resume with a changed prompt, and a change starts a new session.
    resume_new_prompt = ""
    # The CLI runs ttp's PreToolUse/PostToolUse hooks (coordtools.hook_settings): the coordinator's tool
    # policy and per-call protected-file guard. Without them the daemon guards the protected files
    # around the whole coordinator wake (coordtools.wake_snapshot, wake_guard).
    tool_hooks = False
    # The agent's web tools run where no tool hook sees them (Codex: a hosted search on the model's
    # server), so a project's guards.local tool_refusal cannot ask about them: such a project's runs
    # start with the web off (localguard.asks_tools).
    web_unhooked = False

    def reach_host(self, env: dict | None = None) -> str:
        """The host this provider's runs reach its API at: the base URL's host when its variable is
        set, else api_host. Empty: nothing to check."""
        base = (os.environ if env is None else env).get(self.api_base_env, "") if self.api_base_env else ""
        if base:
            return urlparse(base if "://" in base else "https://" + base).hostname or ""
        return self.api_host

    def use(self, model: str = "", prices: dict | None = None, billing: str = "auto") -> "Provider":
        """Price this run's tokens with `model` and the project's `pricing.<provider>` rows, billed as
        the project declares (`billing`: auto, plan or usage)."""
        self.model, self.prices, self.billing = model or "", dict(prices or {}), billing or "auto"
        return self

    def binary(self) -> str | None:
        return find_binary(*self.binaries)

    def credential_files(self) -> list[str]:
        """Files a login writes; a change to one ends a logged-out pause without waiting it out."""
        return []

    def credentials_stamp(self) -> str:
        """Cheap fingerprint (path, mtime, size) of credential_files(); "" when this provider has none."""
        parts = []
        for f in self.credential_files():
            try:
                st = os.stat(f)
                parts.append(f"{f}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                parts.append(f"{f}:-")
        return "|".join(parts)

    def available(self) -> bool:
        return self.binary() is not None

    def login_check(self) -> bool | None:
        """Whether the agent CLI is logged in, asked without a model call (its own status command):
        True or False, or None when this CLI has no such check (a run then checks the login)."""
        return None

    def login_state(self, cfg: dict | None = None) -> bool | None:
        """login_check for a project with config `cfg`: a provider whose key a project setting names
        (an endpoint alias) also checks, model-free, that the key is saved."""
        return self.login_check()

    def key_missing(self, cfg: dict | None = None) -> bool:
        """Whether no key is saved yet for the endpoint a project setting names (model-free, no request):
        its logout is then a status line only, never a sign-in ask, and runs resume once a key is saved."""
        return False

    def build(self, *, role: str, model: str, effort: str, cwd: str, budget_usd: float | None,
              read_only: bool, schema: dict | None, restrictions: dict,
              disallowed_tools: list[str] | tuple = (), denied_reads: list[str] | tuple = (),
              web: bool = True) -> tuple[list[str], dict]:
        """Return (argv, extra_env) for a headless run whose prompt arrives on stdin. A worker's run
        also denies `disallowed_tools` (the project's providers.<p>.disallowed_tools), and reads of the
        files in `denied_reads` (absolute paths: the user's credentials, such as the web token), where
        the agent can. `web` False keeps the web tools from the run (a benchmark arm), where the agent
        can; the no_internet restriction does too."""
        raise NotImplementedError

    def parse(self, output_path: Path, stderr_path: Path | None = None) -> RunUsage:
        raise NotImplementedError

    def plugin_args(self, dirs: list[str]) -> list[str]:
        """Arguments that load extra skill plugins for one run; [] when the agent cannot."""
        return []

    def prepare_run(self, cwd: str, run_dir: Path) -> str:
        """Set up what a worker run needs in its cwd before it starts (Cursor: the harness hook's
        `.cursor/hooks.json`); "" or why it could not. runner.remove_private undoes it."""
        return ""

    def plugin_dirs_gap(self, dirs: list[str], isolated: bool) -> str:
        """The line saying this agent's workers run without the plugins in `dirs`, for when
        plugin_args loaded none of them (the daemon's one alert and `ttp doctor`)."""
        return (f"{self.name} workers run without the plugins in providers.{self.name}.plugin_dirs "
                f"({', '.join(dirs)}): {self.plugin_dirs_why(isolated)}")

    def plugin_dirs_why(self, isolated: bool) -> str:
        return f"{self.name} cannot load plugins for one run."

    def session_args(self, session_id: str) -> list[str]:
        """Arguments that make a new run's agent session use `session_id`, so the session is known
        before the agent writes anything; [] when the agent cannot."""
        return []

    def resume_args(self, session_id: str) -> list[str]:
        """Arguments that continue the saved agent session `session_id` instead of starting a new
        one; [] when the agent cannot, and a lost run then starts fresh."""
        return []

    def session_saved(self, session_id: str, cwd: str, env: dict | None = None) -> bool:
        """Whether the transcript of `session_id`, run in `cwd` with the environment `env` (the run's
        own, which may point the agent at another config directory), is still on disk to resume."""
        return False

    # The saved-session format fork_session copies: a session saved by one provider can be forked into a
    # run of another with the same format (the chat provider runs Claude Code, so it forks a Claude
    # session; ctxfork.py). "" for none.
    session_format = ""
    # The agent keeps a resumed session's saved system prompt (Codex: the developer messages in its rollout),
    # so a fork of the coordinator's session starts under the coordinator's rules unless the prompt
    # overrides them (ctxfork.kept_system_lead).
    resume_keeps_system = False
    no_fork_why = ""   # why this provider has no fork_session, for fork_gap's report
    # fork_session takes tail_tokens: a copy of only the session's last turns, cut where forks share it
    # (ctxfork: a run on another model than the session's starts from such a copy).
    fork_tail = False

    def fork_session(self, session_id: str, cwd: str, env: dict | None, new_id: str, src_cwd: str = "") -> str:
        """Copy the saved session `session_id` to a new session `new_id` that a run in `cwd` with the
        environment `env` resumes (resume_args(new_id)), so the run starts from its history and never
        writes into it (ctxfork.py); "" once done, else why not. `src_cwd` is the cwd of the run that saved
        the session when it is not `cwd` (a provider that files sessions by cwd looks there)."""
        return f"{self.name} cannot fork a saved session"

    def fork_gap(self, src_provider: str) -> str:
        """Why a run on this provider cannot start from a session a `src_provider` run saved; "" when it
        can (the same session format, and it resumes sessions). The report of each provider's start mode
        (fork, else the disk block) and the check every caller makes before start_from_session."""
        if type(self).fork_session is Provider.fork_session:
            return self.no_fork_why or f"{self.name} cannot fork a saved session"
        if src_provider != self.name:
            from . import get_provider
            try:
                other = get_provider(src_provider).session_format
            except KeyError:
                other = ""
            if not other or other != self.session_format:
                return (f"the session runs on {src_provider or 'another provider'}, this run on {self.name}, "
                        "which cannot resume its sessions")
        if not self.resume_args("x"):
            return f"{self.name} cannot resume a session"
        return ""

    def start_from_session(self, src_provider: str, session_id: str, cwd: str, env: dict | None,
                           new_id: str, tail_tokens: int = 0, src_cwd: str = "") -> str:
        """The one way any caller (a worker forking the coordinator, a follow-up resuming its worker's
        session) starts a run on this provider from a saved session: copy `session_id`, saved by a
        `src_provider` run, to `new_id`, which resume_args(new_id) continues; the source is never
        written. `src_cwd` is the working directory the source run had (a session is saved under its run's
        own, not this run's; empty: this run's). `tail_tokens` (fork_tail providers only): copy only about that many tokens of its last
        turns. "" once done, else why not (the caller then takes the disk block)."""
        if tail_tokens and not self.fork_tail:
            return f"{self.name} cannot copy only a session's last turns"
        return self.fork_gap(src_provider) or (
            self.fork_session(session_id, cwd, env, new_id, src_cwd=src_cwd, tail_tokens=tail_tokens) if tail_tokens
            else self.fork_session(session_id, cwd, env, new_id, src_cwd=src_cwd))

    fork_compact = False   # compact_copy exists: workers fork a compacted copy of the coordinator's session (forkcopy.py)

    def session_size(self, session_id: str, cwd: str, env: dict | None = None) -> int:
        """The bytes of a saved session on disk (0: not found)."""
        return 0

    def compact_copy(self, session_id: str, cwd: str, env: dict | None, new_id: str, instructions: str = "",
                     src_cwd: str = "") -> dict:
        """A copy of the session saved as `new_id` and summarized in place by the agent, which a fork of it
        starts from without compacting: {"tokens", "pre", "usd"}, or {"error": why not}."""
        return {"error": f"{self.name} cannot compact a copy of a session"}

    def drop_session(self, session_id: str, cwd: str, env: dict | None = None) -> None:
        """Delete a session copy this harness made."""

    def own_instructions(self, session_id: str, cwd: str, env: dict | None, text: str) -> str:
        """Give a worker or reviewer run that resumes a saved session (a fork of the coordinator's, a
        follow-up's resume, its own continued one) `text`, this launch's system prompt, where the agent
        keeps the session's first one on a resume. "" once done or not needed (default: the agent takes
        each launch's system prompt, as Claude Code's --append-system-prompt-file), else why not."""
        return ""

    def session_instructions(self, session_id: str, cwd: str, env: dict | None) -> list[str]:
        """The developer or system texts saved session `session_id` gives a run that resumes it (the
        launch-role check, ctxfork.own_role). Default: none, as the agent takes each launch's system
        prompt and its sessions keep no instructions of their own."""
        return []

    def add_subagent_usage(self, usage: "RunUsage", output_path: Path, since: float | None = None,
                           env: dict | None = None) -> None:
        """Add to `usage` (parse's) what the run's sub-agents spent where the agent books them apart from
        the run's own stream (Codex: each in its own rollout). Default: nothing apart."""

    def own_usage(self, usage: "RunUsage", output_path: Path, since: float | None = None,
                  env: dict | None = None, prior: tuple | None = None, resumed: bool = False) -> None:
        """Set `usage` (parse's) to the run's own tokens and cost where the agent reports a resumed
        session's running totals (Codex), from a baseline it can prove: `prior` is the same session's
        terminal counters an earlier run recorded (extra "thread_totals"). Default: parse's usage is
        the run's own."""

    def coord_tools(self, argv: list[str], cwd: str, settings: dict, full: bool,
                    web: bool = True) -> tuple[list[str], dict]:
        """A session coordinator's tools on an agent without tool_hooks: `argv` changed to give them
        and the run env they need (coordtools.hook_settings' "env"), from `settings` (hook_settings)
        and `full` (coordtools.full_tools). Default: unchanged, no tools beyond the turn's own. Sets
        coord_tools_note to why it gave fewer tools than asked ("" when none), for the daemon's log."""
        return argv, {}

    coord_tools_note = ""   # coord_tools' last fallback, named in daemon.log

    def coord_tool_set(self, cwd: str) -> tuple[str, str]:
        """What a full-tools session coordinator wake run in `cwd` really gets, for its prompt's Tools
        section (prompts.coordinator_session_role): ("full", "") a worker's tools, ("read", why)
        read-only tools, ("none", why) none beyond its answer. `why` is a fixed phrase without paths,
        so the prompt stays byte-stable for one provider and tool state. Default: no tools."""
        return "none", f"{self.name} gives a coordinator no tools beyond its answer"

    def session_context(self, session_id: str, since: float, env: dict | None = None) -> dict | None:
        """For an agent whose stream gives no per-call usage: what its saved session says of the run that
        started at `since`, {"first_context", "last_context": a model call's prompt plus answer,
        "compacted": the agent compacted the history}; None when it says nothing."""
        return None

    def session_paths(self, session_id: str, cwd: str, env: dict | None = None) -> list[Path]:
        """The transcript files the agent keeps for `session_id` (subagents' too), for masking stored
        secrets in them once a run ends (redact.scrub_run); [] when the agent keeps none."""
        return []

    wide_session_search = False   # True where session_paths_wide can find a session its cwd lookup missed

    def session_paths_wide(self, session_id: str, env: dict | None, until: float) -> tuple[list[Path], bool]:
        """The transcript files for `session_id` wherever the agent keeps sessions, and whether the search
        finished before the monotonic time `until`. A walk of the agent's whole session tree: only in a
        detached job (redact.scrub_run), never in a daemon step. `env` is the run's environment (its
        config directory)."""
        return [], True

    def append_system_args(self, path: Path) -> list[str]:
        """Arguments that add the text in `path` to the agent's system prompt, where a provider
        caches it across runs; [] when the agent cannot, and the text then leads the prompt."""
        return []

    def instructions_recorded(self, output_path: Path, argv: list[str], expected: str,
                              env: dict | None = None) -> dict | None:
        """Whether the agent's own transcript shows it took the text `expected` that `argv` passed
        by append_system_args, read cheaply while the run goes on: {"state": "recorded" | "missing"
        (its transcript is far enough along and lacks it) | "pending" | "no_session" | "no_rollout" |
        "unreadable", "cli_version"}. None when this run or agent cannot be checked."""
        return None

    def system_prompt_args(self, path: Path) -> list[str]:
        """Arguments that make the text in `path` the agent's whole system prompt; [] when the agent
        cannot (or not for text that long), and the text then leads the prompt."""
        return []

    # The agent takes a worker's MCP servers as arguments (mcp_args), with or without isolation, in
    # place of an isolated run's config file (mcp_servers, with_mcp_config).
    mcp_by_args = False

    def isolation_args(self) -> list[str]:
        """Arguments that keep the user's own MCP servers, plugins, hooks and settings out of a
        worker (the project's approved plugins and the harness hook still load); [] if unsupported."""
        return []

    def keep_connectors(self, argv: list[str], deny: list[str]) -> list[str] | None:
        """`argv` for an isolated run that keeps the account connectors the project lists, in place of
        isolation_args(): not strict, and every MCP server in `deny` kept out by name; None if this
        agent cannot (the run then stays strict)."""
        return None

    def mcp_server_names(self, dirs: list[str]) -> list[str]:
        """Every MCP server the user's own agent config defines for the directories `dirs`."""
        return []

    def mcp_servers(self, names: list[str], dirs: list[str]) -> tuple[dict, list[str]]:
        """The named MCP server definitions from the user's own agent config, looked up for the
        directories `dirs`, and the names not found. They may hold secrets: never log them."""
        return {}, list(names)

    def with_mcp_config(self, argv: list[str], path: Path) -> list[str]:
        """`argv` that also loads the MCP servers in the config file `path`; unchanged if unsupported."""
        return argv

    def mcp_args(self, names: list[str], dirs: list[str], argv: list[str],
                 environ: dict | None = None) -> tuple[list[str], dict, list[str]] | None:
        """For an agent that takes a worker's MCP servers as arguments, not a config file: the arguments
        that give the worker launched with `argv` exactly the servers `names` (looked up for `dirs`),
        the environment holding their secrets (never logged) and the names it cannot give, each with
        why (a server whose secrets would change `environ`, the worker's environment, among them).
        Called only when mcp_by_args is set."""
        return None

    def connector_env(self, keep: bool, timeout_ms: int | None = None) -> dict[str, str]:
        """Environment that leaves the user's account connectors (servers the agent's account adds,
        not the user's or project's own) out of a non-isolated worker unless `keep`; with `keep`, any
        environment the agent needs to load them reliably, waiting up to `timeout_ms` for them where
        the agent has such a wait (unset: its default). {} if this agent has none."""
        return {}

    def is_connector(self, name: str) -> bool:
        """Whether `name` (an MCP server or tool name) is one of the account's connectors."""
        return False

    def writable_args(self, dirs: list[str], restrictions: dict | None = None) -> list[str]:
        """Arguments that let a sandboxed worker also write `dirs` (run dir, project state, git
        metadata); [] when the agent has no write sandbox. `restrictions`: the project's."""
        return []

    def fence_args(self, argv: list[str], dirs: list[str], cwd: str = "",
                   restrictions: dict | None = None) -> tuple[list[str], bool]:
        """`argv` with the write fence that also lets the worker write `dirs`, and whether the run is
        fenced. `restrictions`: the project's (see writable_args)."""
        extra = self.writable_args(dirs, restrictions)
        return (argv[:-1] + extra + ["-"] if argv[-1:] == ["-"] else argv + extra), bool(extra)

    def write_fence(self, restrictions: dict | None = None) -> str:
        """Why this provider's workers can write outside their writable dirs, as built today; ""
        when the no_internet restriction's OS sandbox fences them. Shown by `ttp doctor`; changes nothing."""
        return "no write sandbox"

    def read_only_args(self, argv: list[str], restrictions: dict | None = None) -> list[str]:
        """`argv` of a read-only (coordinator) turn as it launches; unchanged by default."""
        return argv

    def launch_sandbox(self, argv: list[str]) -> str:
        """The OS sandbox launch `argv` starts the agent in, read from the argv itself ("" for none):
        recorded with each run (run.json `sandbox`, the daemon log's run start line)."""
        return ""

    def fenced(self, restrictions: dict | None = None) -> bool:
        """Whether a worker run is write-fenced, as fence_args decides it: a mode without a sandbox
        (write_fence) leaves it off."""
        return not self.write_fence(restrictions)

    # The environment variable that sets the model the agent's own subagents run ("": it has none). A task
    # pinned to a model pins its subagents through it, unless that variable is already set explicitly.
    subagent_model_env = ""

    def compact_env(self, tokens: int) -> dict[str, str]:
        """Environment that makes the agent compact its context near `tokens`; {} when it has no
        such switch or `tokens` is 0."""
        return {}

    def model_window(self, model: str) -> int:
        """The context window the agent itself gives `model`, which caps any compaction setting above
        it; 0 when it does not say (or has no such cap)."""
        return 0

    def long_form(self, model: str) -> str:
        """The id the agent should run for the configured `model`: the same, unless the agent's own
        table cannot give a newer id the window its family has."""
        return model

    def compact_args(self, tokens: int) -> list[str]:
        """Arguments that make the agent compact its context near `tokens`, for agents whose switch
        is a flag or config override rather than an environment variable; [] if none or 0."""
        return []

    def cap_output(self, argv: list[str], chars: int) -> list[str]:
        """`argv` with the agent keeping a command's output inline only up to `chars` characters (the
        rest in a file it is pointed to); `argv` unchanged when it has no such setting or `chars` is 0."""
        return argv

    def cache_env(self, ttl: str) -> dict[str, str]:
        """Environment that sets the prompt cache lifetime (`5m`, `1h`); {} when the agent has no
        such switch or `ttl` is not one it takes."""
        return {}

    def cached_input(self, stable: str, rest: str, ttl: str, log=None) -> tuple[list[str], str] | None:
        """Arguments and stdin for a prompt sent as two blocks with a cache breakpoint after
        `stable`, so a change in `rest` alone re-reads `stable` from the cache; None when the agent
        cannot mark one or has no breakpoint to spare (the caller then puts `stable` in the system
        prompt as before). Blocks go through cap_cache_breakpoints; `log` takes its trim note."""
        return None

    def streams(self, argv: list[str]) -> bool:
        """Whether a run started with `argv` writes its output as it goes, so an empty output means
        the agent did nothing (rather than that it had not finished)."""
        return True

    def cost_so_far(self, output_path: Path, since: float | None = None, env: dict | None = None) -> float | None:
        """Mid-run spend, when the provider streams it and does not enforce a budget itself. `since`
        (the run's start) and `env` (its environment) help find spend kept outside the output."""
        return None

    def cut_off_cost(self, output_path: Path, since: float | None = None, env: dict | None = None) -> float | None:
        """The price of the tokens a run spent before it was cut off without reporting usage, when
        the provider can tell (None: the daemon books the elapsed share of the budget instead). It
        includes what add_subagent_usage would add: the daemon adds that only when this did not price
        the run."""
        return None

    def windows_so_far(self, output_path: Path, since: float | None = None, env: dict | None = None,
                       now: float | None = None) -> list[dict]:
        """Plan windows a running run has seen so far ({"window", "utilization", "resets_at",
        "read_at"}), only while fresh: [] leaves the gate on its other readings (the meter's)."""
        return []

    def activity(self, output_path: Path, offset: int = 0) -> tuple[list[dict], int]:
        """Tool events a running run wrote to its output after byte `offset`, and the offset to read
        from next: {"kind": "call" | "result", "id", "tool", "input_head" (80 chars), "is_error"
        (None on a call), "ts" (None when the stream has no time)}; a call may add "hash" (of its whole
        input) and "command" (a shell command, CMD_MAX chars), which drift.py reads, and "payloads" (the
        hook-shaped {"tool_name", "tool_input"} of each thing it does, whole), which streamguard checks. Only
        whole lines count, so a line still being written is read next time. None here: runwatch falls back
        to progress.md and git."""
        return [], offset

    def compactions(self, output_path: Path, env: dict | None = None, since: float | None = None) -> int:
        """How many times a running run's agent has compacted its context since it started (`since`, for
        a saved session that also holds what it was copied from), as its stream shows it
        (rolerestore.check): Claude Code's stream-json `compact_boundary` events (the chat provider runs
        it, the fake provider writes the same). 0 for a stream that shows none."""
        events, _ = jsonl_from(Path(output_path), 0, (b'"compact_boundary"',))
        return sum(1 for ev in events if ev.get("type") == "system" and ev.get("subtype") == "compact_boundary")

    final_events: tuple[str, ...] = ()   # stream event types that end a run (its last turn's result)

    def stream_ended(self, output_path: Path) -> bool:
        """Whether the run's stream already holds its final event (one of final_events) among its last
        STREAM_END_BYTES: the run's work is over even before its runner writes exit.json. False when the
        provider names none or the stream cannot be read."""
        if not self.final_events:
            return False
        try:
            with open(output_path, "rb") as fh:
                fh.seek(max(os.fstat(fh.fileno()).st_size - STREAM_END_BYTES, 0))
                tail = fh.read().decode(errors="replace")
        except OSError:
            return False
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") in self.final_events:
                return True
        return False

    def harness_hook(self, argv: list[str]) -> bool:
        """Whether a run started with `argv` passes its tool calls through the harness hook (ttp.hook);
        False: the runner checks them from the stream instead (streamguard)."""
        return False

    def resolved_session(self, argv: list[str], cwd: str, env: dict | None = None) -> dict | None:
        """The model and reasoning effort a run started with `argv` in `cwd` would actually use, asked
        from the agent without starting a model turn: {"model", "effort"}, or {"error"} when the
        question failed. None when this agent cannot be asked."""
        return None

    def account(self) -> str:
        """Who pays: an email/org/plan label. Never a secret."""
        return ""

    def account_kind(self) -> str:
        """The kind of account it is logged in as (plan, billing or login mode), safe to show:
        never an email address or a name. Empty when unknown."""
        return ""

    def meter(self) -> list:
        """Plan-window utilization for the whole account, when the provider exposes it. A meter that
        also reads credits and free window resets leaves them in `last_credits` (credits.parse)."""
        return []

    last_credits: dict | None = None

    def consume_reset(self, credit_id: str, key: str) -> dict | None:
        """Consume one free window reset: {"outcome"} for an answer, {"error", "transport"} for an
        error (transport: it may not have reached the provider, so a retry is safe); None when the
        provider has none. `key` is the idempotency key: the same key never consumes twice."""
        return None


_CLI_OUTPUT: dict[tuple, str] = {}
_CLI_STAMP: dict[tuple, str] = {}   # argv -> binary_stamp() of argv[0] when its output was cached


def jsonl_from(path: Path, offset: int, needles: tuple[bytes, ...]) -> tuple[list[dict], int]:
    """The JSON objects on whole lines of `path` after byte `offset` that hold one of `needles` (the
    rest are skipped unparsed, which keeps a large stream cheap), and the offset after the last whole
    line. A missing file reads as nothing."""
    out: list[dict] = []
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            for raw in f:
                if not raw.endswith(b"\n"):
                    break
                offset += len(raw)
                if any(n in raw for n in needles):
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        out.append(ev)
    except OSError:
        pass
    return out, offset


STREAM_END_BYTES = 65536   # the end of a run's stream stream_ended reads
CMD_MAX = 400   # characters of a shell command an activity event keeps


def input_hash(tool: str, value) -> str:
    """A short hash of a tool call's whole input, to find the same call repeated."""
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha1(f"{tool}\0{text}".encode(errors="replace")).hexdigest()[:12]


def head80(value) -> str:
    """The first 80 characters of a tool input, on one line."""
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return " ".join(text.split())[:80]


def binary_stamp(binary: str) -> str:
    """Path, mtime and size of `binary` as installed (symlinks followed); "" when it cannot be read.
    An upgrade moves it."""
    try:
        real = os.path.realpath(shutil.which(binary) or binary)
        st = os.stat(real)
        return f"{real}:{st.st_mtime_ns}:{st.st_size}"
    except (OSError, TypeError, ValueError):
        return ""


def cli_output(*argv: str) -> str:
    """What a quick CLI query (`--help`, a feature list) prints, cached per process and binary stamp
    (a CLI upgrade asks again without a restart); "" when it cannot run. Flags differ between CLI
    versions, so adapters check before using newer ones."""
    key = binary_stamp(argv[0]) if argv else ""
    if argv not in _CLI_OUTPUT or _CLI_STAMP.get(argv, key) != key:
        try:
            out = subprocess.run(list(argv), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
            _CLI_OUTPUT[argv] = out.stdout + out.stderr
        except (OSError, subprocess.SubprocessError):
            _CLI_OUTPUT[argv] = ""
        _CLI_STAMP[argv] = key
    return _CLI_OUTPUT[argv]


def status_check(argv: list[str], timeout_s: float = 30) -> tuple[int, str] | None:
    """Exit code and output of a quick, model-free status command; None when it cannot run."""
    try:
        out = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.returncode, out.stdout + out.stderr


def scratch_dir(key: str) -> str:
    """An empty per-project directory outside any repository, for turns that need nothing on disk."""
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "ttp" / "scratch"
    path = base / hashlib.sha256(key.encode()).hexdigest()[:16]
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(path)


def stderr_tail(stderr_path: Path | None, chars: int = 2000) -> str:
    try:
        return Path(stderr_path).read_text(errors="replace")[-chars:] if stderr_path else ""
    except OSError:
        return ""


def price_row(defaults: dict, overrides: dict, model: str) -> tuple[float, float, float]:
    """($ per million input, cached input, output tokens) for `model`: the project's
    `pricing.<provider>` rows win over the adapter's, and unknown models use "default"."""
    rows = {k: v for k, v in (overrides or {}).items() if isinstance(v, (list, tuple)) and len(v) == 3}
    table = {**defaults, **rows}
    return tuple(float(x) for x in (table.get(model) or table["default"]))


def last_json_object(text: str) -> dict | None:
    """The last top-level {...} in free text; used when a provider cannot enforce a schema."""
    import json
    depth, start, found = 0, None, None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                found = (start, i + 1)
    if not found:
        return None
    try:
        return json.loads(text[found[0]:found[1]])
    except ValueError:
        return None
