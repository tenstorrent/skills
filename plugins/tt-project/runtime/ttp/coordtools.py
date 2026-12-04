# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The tools and the per-wake budget of the persistent coordinator session (always on: coordsession.py). Claude takes the hooks below through --settings; an agent without tool_hooks gets them through
its own hook config (Provider.coord_tools: Codex runs HOOK_EVENT and POST_EVENT per call), and a
whole-wake guard (wake_snapshot, wake_guard) puts back protected files after any such wake. A provider that keeps no session (the chat provider,
coordsession.keeps_session) runs a stateless turn with no tools.

Full tools (coordinator.session.tools "full", the default): a session wake (a new or resumed session)
gets a worker's tools under a worker's guards. On Claude that is Claude Code's whole
standard set, whatever the build ships (its subagent tool, Agent or Task, among them): no --tools list, no --restricted,
bypassPermissions as a worker (full_argv), and its text appended to Claude Code's own system prompt
(daemon._with_system_prompt). Withheld: the web tools under no_internet and the project's
providers.claude.disallowed_tools (--disallowedTools), and the harness tools (hook.HARNESS_TOOLS:
cron, wake-ups, remote triggers, worktree switches, push notifications), refused by the hook. The
worker PreToolUse checks (hook.pre_tool_use: the PR draft and gh guards, no posting as the user, no
credential reads, the kill guard, the device-run broker rule, no direct full suite, no search from /
or the home folder) run on every call, a subagent's too (the hook matches every tool), the run's PATH
starts with the harness's gh and git wrappers, and it runs unsandboxed as every coordinator turn does. On top of them (full_refusal): no direct write to the project's
charter, memory, project.json or state database (Edit/Write deny rules and the hook; the denial names
the action or command that applies the same checks), no raw `git push` and no landing `ttp push` (a
--land, --own, --detach or --move-tag push, or a plain one: code goes to a worker task, its review and
the push queue; a channel tag moves only in a release cut task after its candidate checks; `ttp push
--queue`, `--result`, `--free`, `--cancel` and `--stop-batch` stay), and no foreground command past coordinator.session.tool_timeout_s
(TOOL_TIMEOUT_S; the CLI's own Bash timeout is set to it too): longer work goes to `ttp detach` or a
worker. Every call that is not a read (Bash off the read-only list, Edit, Write) is logged with its
exit to the run's AUDIT file and its progress.md, which the web app shows (post_tool_use). The Bash
checks read the command text, so a command that builds a protected path at run time (a variable, a glob,
a script file) passes them; around each Bash call a guard compares the charter, memory and project.json
with a snapshot taken before it (snapshot, guard), puts back what changed outside ttp's own writes (which
project.protected_log records) and reports it in the tool result and as an event. The state database is
not compared, as the daemon writes it all the time: only the command-text refusal covers it. A push built
at run time is refused again at run time: `ttp push` (cli.cmd_push) and the harness's git
wrapper (gitguard.main) refuse a landing or any `git push` in a coordinator run (coordinator_run: FULL_ENV,
or ROLE_ENV, which the daemon sets for every run), except `ttp push` (or `--land`) of a HEAD an independent
review approved (push.approved_landing, delivery.code_tasks_may_push "approved", the default): its own
`git push` passes only as a child of that `ttp push`, sending exactly the head its approval marker
records (push._mark_approved, gitguard.approved_push). A coordinator run also holds no device
(TTP_NO_DEVICE=1), so the worker device-command refusals (hook.device_command) bind it (heavy device work
goes to a worker). Event text stays untrusted data (later hardening: #6095, #6098). A stateless turn
(a provider with no session) never gets them.

Read-only tools ("read_only", any value but "full"): Read (and Grep/Glob where the CLI has them) on the project folder, and Bash for a fixed list of
read-only `ttp` commands, `ttp hostcheck` among them (hostcheck.py: git log/show, lock holders and the
other host checks). No write tool, no free shell. Three fences hold it: the CLI's tool list, its
allow and deny rules under the dontAsk permission mode (anything not allowed is refused), and a
PreToolUse hook (pre_tool_use) that denies every call outside the list, also a Bash line with a shell
operator, redirect or substitution. The one other tool it allows is StructuredOutput, the CLI's
own tool for the turn's --json-schema answer, without which the turn has no structured result; the
hook denies an answer with an action coord.apply would refuse, with the reason (coordprecheck.py).

Budget: a wake stops at whichever comes first of coordinator.session.wake_budget_usd (the CLI's
--max-budget-usd) and wake_budget_s (the run's timeout); there is no tool-call cap. Unset, the dollar
limit is sized to the session (seedcap.wake_usd: twice the dearest recent resumed wake that ended ok,
never below the sized turn budget, coordinator.turn_budget_usd, default $1, nor past what the dollar
caps leave; with no such wake yet, seedcap.NO_HISTORY_USD, sized to a measured session wake), and a
wake its dollar cap stopped reruns with seedcap.RERUN_FACTOR times that cap, even over a set value,
within the dollar caps only (seedcap.rerun_usd), so a rerun never repeats the cap that stopped it.
The time limit is the effort-sized turn timeout (coordlimits.turn_timeout). A new
session's first wake also gets its expected seed cost on top (seedcap.cap). A typical wake costs less
than its ceiling: the session's cached context is read, not resent. A wake that hits either limit ends
with what it has; once it did work in a saved session, the next wake reruns its batch resuming that
same session (coordsession.fail), never a new or stateless one. The project and account dollar caps
stay the hard limits; there is no other coordinator cost gate."""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from contextlib import contextmanager
from pathlib import Path

from .coordlimits import positive

HOOK_EVENT = "CoordPreToolUse"
DENIED_ENV = "TTP_COORD_DENIED_READS"
FILE_TOOLS = ("Read", "Grep", "Glob")
CLI_TOOLS = ("Read", "Bash")   # Grep and Glob are not in every CLI: --tools names only these two
# The CLI's tool for a --json-schema answer: a turn ends only through it, and it writes nothing.
ANSWER_TOOL = "StructuredOutput"
# `ttp <words...>` prefixes a session coordinator may run, each followed by any plain arguments.
# "*" is one project name: the CLI rules name the coordinator's own, the hook takes any (all read-only).
READ_COMMANDS = (("status",), ("task", "*", "show"), ("task", "*", "list"), ("said",), ("eta",), ("landed",),
                 ("stats",), ("hostcheck",), ("machines", "list"), ("machines", "activity"), ("machines", "status"),
                 ("checks", "queue"))
# The queue commands a session coordinator may run too (checksqueue: park, cancel, resume a queued checks run).
# They change the queue, so they are no read: full tools audit them; the read-only hook admits them by
# queue_refusal, with quoted reasons and a `--until` probe of PROBES only.
QUEUE_COMMANDS = (("checks", "park"), ("checks", "cancel"), ("checks", "resume"))
# A parked run's `--until` probe a read-only session may set: a read-only command, or a time check.
PROBES = (("checks", "--result"), ("lock", "--probe"), ("upstream", "--fixed"), ("eta",), ("landed",))
_TIME_PROBE = re.compile(r'test "\$\(date \+%s\)" -ge \d+')
_QUOTED = re.compile(r"'[^']*'|\"[^\"$`\\!]*\"")
FULL_ENV = "TTP_COORD_FULL_TOOLS"   # "1": the hook applies full_refusal, not the read-only list
ROLE_ENV = "TTP_ROLE"   # the run's role, set for every run (daemon.start_run): "coordinator" in a coordinator's
# `ttp push` forms that land or move nothing (cli.cmd_push; `--cancel` only stops one): the only ones a coordinator may run; a
# batch's stop (push.stop_batch) puts its entries back in the queue and lands nothing
PUSH_READS = (("--queue",), ("--free",), ("--result", "*"), ("--result", "*", "--pushed"), ("--cancel", "*"),
              ("--help",), ("-h",),
              ("--stop-batch", "*", "--why", "*"), ("--why", "*", "--stop-batch", "*"))   # a batch's supported stop
PUSH_REFUSAL = ("a coordinator lands only a head an independent review approved, with `ttp push --land` in "
                "its worktree (the push checks run as for any push), and moves no tag: never a raw `git push`; "
                "other changes go through a worker task, its review and the push queue, and a channel tag "
                "moves only in a release cut task once its candidate checks pass")


def coordinator_run(env=None) -> bool:
    """Whether this process runs in a coordinator run (its tools, or a command one of them started)."""
    env = os.environ if env is None else env
    return env.get(FULL_ENV) == "1" or env.get(ROLE_ENV) == "coordinator"
PROTECTED_ENV = "TTP_COORD_PROTECTED"   # the files no tool writes directly, os.pathsep-separated
TIMEOUT_ENV = "TTP_COORD_TOOL_TIMEOUT_S"
POST_EVENT, FAIL_EVENT = "CoordPostToolUse", "CoordPostToolUseFailure"
AUDIT = "tool-audit.jsonl"   # in the run dir: one line per mutating tool call
WHAT_CHARS = 300            # chars of a call's one-line AUDIT summary
CMD_BOUND = 8192             # chars of a call's command its AUDIT line keeps whole; a longer one is cut and marked


def stored_command(text: str) -> str:
    """The command as its AUDIT line stores it: stored secrets masked first, then at most CMD_BOUND chars
    with a marker naming how many were cut."""
    from . import redact
    text = redact.scrub(text)
    return text if len(text) <= CMD_BOUND else f"{text[:CMD_BOUND]} …[cut: {len(text) - CMD_BOUND} more chars]"
ASKED = "why-asked"   # in the run dir: the why ask was made this turn (once)
GUARD_DIR = "coord-guard"   # in the run dir: each Bash call's snapshot of the protected files (snapshot, guard)
GUARD_EVENT = "coord_protected_write"   # the event of a protected file guard put back
PUT_BACK_DIR = "coord-put-back"   # in a project's state folder: content guard put back, by its sha256
PUT_BACK_LOG = "coord-put-back.jsonl"   # in a project's state folder: one line per put-back (guard)
TOOL_TIMEOUT_S = 300   # a foreground command's limit by default
MAX_TOOL_TIMEOUT_S = 600   # the CLI's own Bash ceiling
MODES = ("full", "read_only")
EDITS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "eval", "ssh", "su", "sudo", "script"}
# Anything a shell would act on: operators, redirects, substitutions, globs, comments, escapes.
SHELL_META = re.compile(r"[;&|<>`$\\(){}*?\[\]!#\n\r]")


@contextmanager
def audit_locked(run: str | Path):
    """One writer at a time on the run's AUDIT file: the hook's append and coordfix.backfill's
    rewrite (which renames a new copy over it) both hold this, so no appended line lands in the
    copy being replaced."""
    import fcntl
    fd = os.open(str(Path(run) / (AUDIT + ".lock")), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def session(cfg: dict) -> dict:
    s = (cfg.get("coordinator") or {}).get("session")
    return s if isinstance(s, dict) else {}


def session_on(cfg: dict, provider: str | None = None) -> bool:
    """Always on: every coordinator wake is a session wake, and no setting turns it off. With `provider`,
    off only for a provider that keeps no session (coordsession.keeps_session: the chat provider)."""
    from .coordsession import keeps_session
    return provider is None or keeps_session(provider)


def tools_mode(cfg: dict) -> str:
    """coordinator.session.tools: "full" when unset or "full", else "read_only" (an unknown value fails closed)."""
    v = session(cfg).get("tools")
    return "full" if v is None or str(v).strip().lower() == "full" else "read_only"


def tools_mode_of(value) -> str:
    """The config_set validator of coordinator.session.tools."""
    mode = str(value).strip().lower()
    if mode not in MODES:
        raise ValueError(f"coordinator.session.tools: give one of {', '.join(MODES)}")
    return mode


def tool_timeout_s(cfg: dict) -> int:
    """A foreground command's limit: coordinator.session.tool_timeout_s, else TOOL_TIMEOUT_S, at most the CLI's."""
    return int(min(positive(session(cfg).get("tool_timeout_s"), TOOL_TIMEOUT_S), MAX_TOOL_TIMEOUT_S))


def protected_paths(p) -> list[str]:
    """The project files a coordinator changes only through actions and the ttp CLI."""
    return [str(x) for x in (p.charter_path, p.memory_index, p.harness / "memory", p.config_path,
                             p.state / "project.db")]


def _rules(project: str) -> list[str]:
    out = []
    for words in READ_COMMANDS + QUEUE_COMMANDS:
        line = " ".join(project if w == "*" else w for w in ("ttp", *words))
        out += [f"Bash({line})", f"Bash({line} *)"]
    return out


def hook_settings(denied_reads=(), *, full: bool = False, protected=(), timeout_s: int = TOOL_TIMEOUT_S) -> dict:
    """The coordinator's PreToolUse hook (every tool goes through it) and the files it never reads,
    as --settings JSON; `full`: also its audit hooks, the protected files' Edit deny rules and the
    CLI's Bash timeout."""
    from pathlib import Path
    runtime = str(Path(__file__).resolve().parents[1])
    from .providers.base import isolated_module_argv
    cmd = shlex.join(isolated_module_argv("ttp.hook", runtime))   # never imports from the project folder
    deny = [str(p) for p in denied_reads if os.path.isabs(p)]
    hook = lambda event: [{"matcher": "*", "hooks": [{"type": "command", "command": f"{cmd} {event}", "timeout": 20}]}]  # noqa: E731
    out = {"hooks": {"PreToolUse": hook(HOOK_EVENT)}, "permissions": {"deny": [f"Read(/{p})" for p in deny]},
           "env": {"PYTHONPATH": runtime, DENIED_ENV: os.pathsep.join(deny)},
           # No Bash sandbox, even one the user's own settings turn on (as providers.claude.worker_settings).
           "sandbox": {"enabled": False}}
    if full:
        mine = [str(p) for p in protected if os.path.isabs(p)]
        out["hooks"].update(PostToolUse=hook(POST_EVENT), PostToolUseFailure=hook(FAIL_EVENT))
        out["permissions"]["deny"] += [f"Edit(/{p}{'/**' if not os.path.splitext(p)[1] else ''})" for p in mine]
        ms = str(int(timeout_s) * 1000)
        out["env"].update({FULL_ENV: "1", PROTECTED_ENV: os.pathsep.join(mine), TIMEOUT_ENV: str(int(timeout_s)),
                           "BASH_DEFAULT_TIMEOUT_MS": ms, "BASH_MAX_TIMEOUT_MS": ms})
    return out


def full_tools(cfg: dict, session_mode: str) -> bool:
    """Whether this coordinator turn gets the full tools: a session wake with coordinator.session.tools full."""
    return session_on(cfg) and session_mode in ("new", "resume") and tools_mode(cfg) == "full"


def without_edit_deny(argv: list[str]) -> list[str]:
    """`argv` without the read-only turn's `--disallowedTools Edit Write NotebookEdit` (providers/claude.build)."""
    seq = ["--disallowedTools", "Edit", "Write", "NotebookEdit"]
    for i in range(len(argv) - len(seq) + 1):
        if argv[i:i + len(seq)] == seq:
            return argv[:i] + argv[i + len(seq):]
    return argv


def full_argv(argv: list[str]) -> list[str]:
    """The read-only turn's `argv` (providers/claude.build) made a full-tools session's, as a worker's: no
    Edit/Write deny, no --restricted (it drops Bash and the other code-running tools unless --tools names
    them, and confines the file tools to the working directory), and bypassPermissions for dontAsk (which
    refuses every tool no allow rule names). The rules hold through the hook on every tool and the deny
    rules in --settings, which the CLI applies in every permission mode."""
    out = [a for a in without_edit_deny(argv) if a != "--restricted"]
    for i in range(len(out) - 1):
        if out[i] == "--permission-mode":
            out[i + 1] = "bypassPermissions"
    return out


def session_tool_args(cfg: dict, *, project: str = "", root: str = "", denied_reads=(), session_mode: str = "",
                      protected=(), web: bool = True, disallowed_tools=()) -> list[str]:
    """The CLI arguments that give a session coordinator its tools: the full set for a session wake
    (full_tools), else the read-only set."""
    if not session_on(cfg):
        return []
    deny = [f"Read(/{p})" for p in denied_reads if os.path.isabs(p)]
    if full_tools(cfg, session_mode):
        # Claude Code's full standard tool set, Agent included, as a worker's: no --tools
        # list. Withheld only: the web tools where the project may not use the web, and the project's
        # own providers.claude.disallowed_tools. The hook (pre_tool_use) and the deny rules hold the rest.
        from .providers.claude import WEB_TOOLS, lean_settings
        deny = [*([] if web else WEB_TOOLS), *[t for t in disallowed_tools if t not in WEB_TOOLS], *deny]
        return [*(["--disallowedTools", ",".join(deny)] if deny else []),
                "--settings", json.dumps({**hook_settings(denied_reads, full=True, protected=protected,
                                                          timeout_s=tool_timeout_s(cfg)), **lean_settings()})]
    allow = [f"Read(/{os.path.abspath(root)}/**)"] if root else []
    args = ["--tools", ",".join(CLI_TOOLS), "--allowedTools", ANSWER_TOOL, *allow, *_rules(project or "*")]
    if deny:   # one comma-separated value, so a later flag is no rule
        args += ["--disallowedTools", ",".join(deny)]
    return args + ["--settings", json.dumps(hook_settings(denied_reads))]


def _denied_read(path: str, denied: list[str], search: bool = False) -> bool:
    """Whether reading `path` reads a denied file; a search (Grep, Glob) also when it would walk into one."""
    try:
        real = os.path.realpath(path)
        files = [os.path.realpath(d) for d in denied]
    except (OSError, ValueError):
        return True
    return any(real == f or search and f.startswith(real.rstrip(os.sep) + os.sep) for f in files)


def bash_refusal(cmd: str) -> str | None:
    """Why the coordinator may not run `cmd` (None: a listed read-only `ttp` command)."""
    if SHELL_META.search(cmd):
        return "a session coordinator runs one plain read-only command: no shell operators, redirects or substitutions"
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return "the command does not parse"
    if argv[:1] != ["ttp"]:
        return ("a session coordinator runs only read-only ttp commands (status, task <project> show|list, said, eta, "
                "landed, stats, machines list|activity|status, hostcheck)")
    for words in READ_COMMANDS:
        head = argv[1:1 + len(words)]
        if len(head) == len(words) and all(w == "*" and not h.startswith("-") or h == w for w, h in zip(words, head)):
            return None
    return f"`ttp {' '.join(argv[1:3])}` is not one of the coordinator's read-only commands"


QUEUE_OPTIONS = ("--task", "--reason", "--until", "--json")   # the first three take a value


def queue_refusal(cmd: str) -> str | None:
    """Why a read-only session coordinator may not run `cmd` as a queue command (None: `ttp checks
    park|cancel|resume ...`, shell characters only inside quotes, a `--until` probe of PROBES)."""
    if SHELL_META.search(_QUOTED.sub("''", cmd)):
        return "no shell operators, redirects or substitutions outside quotes"
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return "the command does not parse"
    if argv[:1] != ["ttp"] or tuple(argv[1:3]) not in QUEUE_COMMANDS:
        return "not a queue command"
    i = 3
    while i < len(argv):
        w, probe = argv[i], None
        name = w.split("=", 1)[0]
        if w.startswith("-") and name not in QUEUE_OPTIONS:
            return f"unknown option {name} (only {', '.join(QUEUE_OPTIONS)}, written in full)"
        if name in QUEUE_OPTIONS[:3] and "=" not in w and argv[i + 1:i + 2] and argv[i + 1].startswith("-"):
            return f"{name}'s value starts with '-': write it as {name}=<value>"
        if name == "--until":
            probe = w[len("--until="):] if "=" in w else (argv[i + 1] if i + 1 < len(argv) else None)
        i += 2 if name in QUEUE_OPTIONS[:3] and "=" not in w else 1
        if probe is not None and not _TIME_PROBE.fullmatch(probe.strip()):
            words = shlex.split(probe) if not SHELL_META.search(probe) else []
            if words[:1] != ["ttp"] or not any(tuple(words[1:1 + len(p)]) == p for p in PROBES) and bash_refusal(probe):
                return ("a parked run's --until probe is a read-only ttp check (checks --result, lock --probe, "
                        "upstream --fixed, eta, landed or a listed read) or test \"$(date +%s)\" -ge <epoch>")
    return None


def _answer_check(payload: dict) -> dict | None:
    """A denial carrying the reasons coord.apply would refuse actions of the answer, to fix in this
    turn (coordprecheck.py); None lets it through, also on any error: the answer always can end the turn."""
    from .hook import _deny
    try:
        from .coordprecheck import refusal
        why = refusal(payload)
    except Exception:
        return None
    return _deny(why) if why else None


def _protected_hit(path: str, protected: list[str]) -> str:
    """The protected path `path` writes ("" for none): the file itself, a sibling CHARTER* file, a file
    under a protected folder, or the database's -wal/-shm/-journal companion."""
    real = os.path.realpath(path)
    for f in protected:
        f = os.path.realpath(f)
        name = os.path.basename(f)
        if real == f or real.startswith(f.rstrip(os.sep) + os.sep) or real.startswith(f + "-") \
                or name.startswith("CHARTER") and os.path.dirname(real) == os.path.dirname(f) \
                and os.path.basename(real).startswith("CHARTER"):
            return f
    return ""


def _protected_why(f: str) -> str:
    name = os.path.basename(f)
    how = ("change it with the `charter_update` action, which takes the user's word for a Restriction"
           if name.startswith("CHARTER") else
           "change memory with the `memory_add` and `memory_forget` actions" if name in ("MEMORY.md", "memory") else
           "change settings with the `config_set` action or `ttp config KEY VALUE` (both refuse the user-only "
           "keys: spend caps and the rest; ask the user for those)"
           if name == "project.json" else
           "the state database (tasks, kv) changes only through actions and the ttp CLI (task_add, task_update, "
           "`ttp task ...`)")
    return f"a coordinator never writes {name} directly, so the daemon's checks stay in the path; {how}"


def _named(cmd: str, f: str, cwd: str) -> bool:
    """Whether the command text names protected path `f`: its absolute or cwd-relative path, or (a
    file) its distinctive name."""
    name = os.path.basename(f)
    rel = os.path.relpath(f, cwd) if cwd else f
    keys = {f, os.path.realpath(f), rel} | ({"CHARTER"} if name.startswith("CHARTER") else
                                           {name} if name in ("MEMORY.md", "project.json", "project.db") else set())
    return any(k and k not in (".", "..") and k in cmd for k in keys)


def _runs(cmd: str, hit, inner_re: str, depth: int = 0) -> bool:
    """Whether a segment of `cmd` is a `hit`, also inside `sh -c`, ssh, eval and the like (or any text
    there matching `inner_re`)."""
    from .hook import _segments
    for seg in _segments(cmd):
        if hit(seg):
            return True
        if os.path.basename(seg[0]) in SHELLS:
            inner = " ".join(seg[1:])
            if depth < 3 and _runs(inner, hit, inner_re, depth + 1) or re.search(inner_re, inner, re.S):
                return True
    return False


def _git_push(seg: list[str]) -> bool:
    from . import gitguard
    return os.path.basename(seg[0]) == "git" and gitguard.split(seg[1:])[1] == "push"


def _ttp_push(seg: list[str]) -> bool:
    """A `ttp push` (also after `ttp clip --` and the like) other than a PUSH_READS form."""
    for i, w in enumerate(seg[:-1]):
        if os.path.basename(w) == "ttp" and seg[i + 1] == "push":
            rest = seg[i + 2:]
            return not any(len(rest) == len(f) and all(x == "*" or x == r for x, r in zip(f, rest))
                           for f in PUSH_READS)
    return False


def _pushes(cmd: str) -> bool:
    """Whether `cmd` runs `git push`: a git command (by any path, under wrappers) whose subcommand is
    push, also inside `sh -c`, ssh, eval and the like (any later word `git ... push` there)."""
    return _runs(cmd, _git_push, r"\bgit\b.*\bpush\b")


def _lands(cmd: str) -> bool:
    """Whether `cmd` runs a `ttp push` that may land or move a tag (any but PUSH_READS)."""
    return _runs(cmd, _ttp_push, r"\bttp\s+push\b(?!\s+--(?:queue|free|result|cancel|stop-batch)\b)")


def _ttp_push_other(seg: list[str]) -> bool:
    """A `ttp push` that moves a tag, publishes a branch of its own or runs a batch: never a coordinator's."""
    for i, w in enumerate(seg[:-1]):
        if os.path.basename(w) == "ttp" and seg[i + 1] == "push":
            return any(x.split("=")[0] in ("--move-tag", "--own", "--own-branch", "--batch", "--marker")
                       for x in seg[i + 2:])
    return False


def _moves(cmd: str) -> bool:
    """Whether `cmd` runs a `ttp push` other than a landing of the checkout's HEAD (_ttp_push_other), or any
    landing inside `sh -c`, ssh and the like; the plain landing goes on to cmd_push, which runs it only
    for a head a review approved."""
    return _runs(cmd, _ttp_push_other, r"\bttp\s+push\b(?!\s+--(?:queue|free|result)\b)")   # nested: any


def full_refusal(tool: str, args: dict, cwd: str) -> str | None:
    """Why a full-tools coordinator may not make this call before the worker checks run (None: go on)."""
    protected = [d for d in os.environ.get(PROTECTED_ENV, "").split(os.pathsep) if d]
    if tool in EDITS:
        path = str(args.get("file_path") or args.get("notebook_path") or "")
        if not path:
            return "the edit names no file"
        hit = _protected_hit(path if os.path.isabs(path) else os.path.join(cwd, path), protected)
        return _protected_why(hit) if hit else None
    if tool != "Bash":
        return None
    cmd = str(args.get("command") or "")
    limit = positive(os.environ.get(TIMEOUT_ENV), TOOL_TIMEOUT_S)
    asked = positive(args.get("timeout"), 0) / 1000
    if asked > limit or args.get("run_in_background"):
        return (f"a coordinator's foreground command runs at most {int(limit)} s (coordinator.session.tool_timeout_s); "
                "run longer work with `ttp detach <name> -- <cmd>` or give it to a worker task")
    if _pushes(cmd) or _moves(cmd):   # a plain `ttp push` / `--land`: cmd_push checks its head was approved
        return PUSH_REFUSAL
    if bash_refusal(cmd) is None:   # a listed read-only ttp command
        return None
    hit = next((f for f in protected if _named(cmd, f, cwd)), "")
    return (_protected_why(hit) + "; read it with Read or Grep") if hit else None


def _full_pre_tool_use(tool: str, args: dict, payload: dict):
    from . import hook
    if tool == ANSWER_TOOL:   # the turn's structured answer, checked as in read-only mode
        return _answer_check(payload)
    from . import pathguard
    why = (pathguard.refusal(payload) or hook.harness_tool(tool)
           or full_refusal(tool, args, str(payload.get("cwd") or os.getcwd())))
    if why:
        return hook._deny(why)
    # A worker's own checks on every tool (Agent and its subagents' calls, MCP connector posts, the
    # project's guards in localguard.py), as a worker's run meets them.
    out = hook.pre_tool_use(payload)[0]
    if tool == "Bash" and (out or {}).get("hookSpecificOutput", {}).get("permissionDecision") != "deny":
        snapshot(payload)
    return out


def _guard_key(payload: dict) -> str:
    key = re.sub(r"[^A-Za-z0-9_-]", "", str(payload.get("tool_use_id") or ""))[:80]
    if not key:
        import hashlib
        key = hashlib.sha256(json.dumps(payload.get("tool_input") or {}, sort_keys=True).encode()).hexdigest()[:32]
    return key


def _guarded_files(protected=None) -> list[str]:
    """The files a coordinator Bash call's guard compares: the charter (and sibling CHARTER* files), the
    memory index, every memory entry and project.json; never the state database, which the daemon writes
    all the time (only the command-text refusal covers it)."""
    out = set()
    for f in _protected_list(protected):
        if os.path.basename(f) == "project.db":
            continue
        if os.path.isdir(f):
            out.update(os.path.join(d, n) for d, _, names in os.walk(f) for n in names
                       if not (n.startswith(".") and n.endswith(".tmp")))   # durable_write's temporary files
        else:
            out.add(f)
            name, parent = os.path.basename(f), os.path.dirname(f)
            if name.startswith("CHARTER") and os.path.isdir(parent):
                out.update(os.path.join(parent, n) for n in os.listdir(parent) if n.startswith("CHARTER"))
    return sorted({os.path.abspath(x) for x in out})   # not realpath: a symlink planted there is put back, never followed


def _protected_list(protected=None) -> list[str]:
    """`protected` (the daemon's wake guard), else the hook's PROTECTED_ENV."""
    got = protected if protected is not None else os.environ.get(PROTECTED_ENV, "").split(os.pathsep)
    return [str(d) for d in got if d]


def _digests(files: list[str]) -> dict[str, tuple[str, bytes]]:
    import hashlib
    out = {}
    for f in files:
        try:
            data = open(f, "rb").read()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            continue
        out[f] = (hashlib.sha256(data).hexdigest(), data)
    return out


def snapshot(payload: dict, run=None, protected=None) -> None:
    """Before a full-tools coordinator's Bash call: record the protected files' hashes (and their bytes,
    once per content) in the run dir, for guard to compare after the call. `run` and `protected` (else
    TTP_RUN_DIR and PROTECTED_ENV): the daemon's whole-wake guard (wake_snapshot)."""
    from pathlib import Path
    from .project import durable_write
    run = run or os.environ.get("TTP_RUN_DIR")
    if not run:
        return
    d = Path(run) / GUARD_DIR
    ts = time.time()   # before the reads: a logged write while they run counts
    files = _digests(_guarded_files(protected))
    for sha, data in files.values():
        if not (d / "blobs" / sha).exists():
            durable_write(d / "blobs" / sha, data, sync=False)
    durable_write(d / f"{_guard_key(payload)}.json",
                  json.dumps({"ts": ts, "files": {f: sha for f, (sha, _) in files.items()}}), sync=False)


def guard(payload: dict, run=None, protected=None) -> str | None:
    """After a full-tools coordinator's Bash call: put back every protected file the call changed,
    created or removed outside ttp's own writes, from the snapshot, record an event, and return the
    notice for the tool result (None: nothing changed out of band). ttp's writers log each protected
    write at one choke point (project.durable_write, durable_append, the memory archive renames,
    project.tree_writes around every git command that changes the harness checkout, and a task run's git
    staging or committing in it, gitguard.noting_commits); a change whose
    path and new digest are logged since the snapshot is kept. Before a put-back the changed content is
    saved (PUT_BACK_DIR under the project's state folder, indexed by PUT_BACK_LOG with path, digest,
    time and command), and the notice names it, so nothing is lost. A changed file no ttp writer logs
    for (project.protected_log is None: outside a project's harness folder) is reported, never put
    back. It reads files, not commands, so a variable, glob or script write is caught too. Accepted
    gaps: a user's own editor edit to the charter, memory or project.json during the call, and a harness
    task's edit not yet staged when the call ends, are put back (saved and reported), not recognised as
    theirs; a call whose post hook never runs (an interrupted
    call) and a write by a process the call left in the background are not checked; a script that also
    forges the write log passes. Write/log race: durable_write logs only after its os.replace and
    fsync_dir, and tree_writes only after its git command ends, so a check inside that window takes
    ttp's own write as unlogged and puts it back (saved and reported), and a ttp write landing between
    this read and the put-back is overwritten unsaved. Restore-to-snapshot: the put-back restores the
    pre-call snapshot, so a call holding a logged ttp write and a later unlogged edit to the same file
    also undoes the ttp write (the combined content is saved)."""
    from pathlib import Path
    from .project import durable_append, durable_write, note_protected, protected_log
    run = run or os.environ.get("TTP_RUN_DIR")
    snap = Path(run) / GUARD_DIR / f"{_guard_key(payload)}.json" if run else None
    if snap is None or not snap.exists():
        return None
    before = json.loads(snap.read_text())
    files = sorted(set(before["files"]) | set(_guarded_files(protected)))
    after = _digests(files)
    now = {f: sha for f, (sha, _) in after.items()}
    logs = {protected_log(f) for f in files} - {None}
    logged = set()
    for log in logs:
        for path in (log.with_name(log.name + ".1"), log):
            try:
                lines = path.read_text().splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    e = json.loads(line)
                    if e["ts"] >= before["ts"]:
                        logged.add((e["path"], e["sha"]))
                except (ValueError, KeyError, TypeError):
                    continue
    changed = [f for f in files if before["files"].get(f) != now.get(f) and (f, now.get(f)) not in logged]
    command = str((payload.get("tool_input") or {}).get("command") or "")
    bad, saved = [], []
    for f in changed:
        if protected_log(f) is None:
            continue   # no ttp writer logs it: reported only
        if f in after:   # the changed content, kept before the put-back; unsaved, it stays as is
            sha, data = after[f]
            state = protected_log(f).parent
            try:
                durable_write(state / PUT_BACK_DIR / sha, data)
                durable_append(state / PUT_BACK_LOG, json.dumps({
                    "ts": time.time(), "path": f, "sha": sha, "saved": str(state / PUT_BACK_DIR / sha),
                    "command": command[:2000]}) + "\n")
            except OSError:
                continue
            saved.append(str(state / PUT_BACK_DIR / sha))
        bad.append(f)
        if f in before["files"]:
            durable_write(Path(f), (snap.parent / "blobs" / before["files"][f]).read_bytes())
        else:
            os.unlink(f)
            note_protected(f)
    snap.unlink(missing_ok=True)
    if not changed:
        return None
    how = sorted({_protected_why(next((p for p in _protected_list(protected) if _protected_hit(f, [p])), f))
                  for f in changed})
    left = [f for f in changed if f not in bad]
    text = "tt-project: " + " ".join(filter(None, [
        bad and (f"this command changed {', '.join(bad)} outside the coordinator's checks; each is put back as it "
                 f"was before the call" + (f" (the changed content is saved as {', '.join(saved)})" if saved else "")
                 + "."),
        left and f"{', '.join(left)} changed during this command; no ttp writer logs it (or its content could "
                 f"not be saved), so it is left as is.",
        "; ".join(how)]))
    try:
        from .project import Project
        Project(next(iter(logs)).parent.parent).db.x(
            "INSERT INTO events(ts,source,kind,severity,text,data,status) VALUES(?,?,?,?,?,?,?)",
            (time.time(), "coordinator", GUARD_EVENT, "normal", text[:1500],
             json.dumps({"files": bad, "left": left, "saved": saved, "command": command[:500]}),
             "handled"))
    except Exception:   # the files are back either way; only the record is lost
        pass
    return text


WAKE = {"tool_use_id": "wake"}   # the whole-wake guard's snapshot key (tool call ids never take it)


def wake_snapshot(run_dir, protected) -> None:
    """Before a coordinator wake on an agent without ttp's tool hooks (Provider.tool_hooks False): the
    per-call guard's snapshot, taken once around the whole wake."""
    snapshot(WAKE, str(run_dir), list(protected))


def wake_guard(run_dir, protected) -> str | None:
    """After that wake, before its output is applied: guard() over the whole wake, so a protected file
    it changed outside ttp's own writes is saved, put back and reported as on a hooked agent. Its
    accepted gaps are guard()'s, over the wake's whole span: a user's own edit while it runs is put back
    (saved and reported)."""
    return guard(WAKE, str(run_dir), list(protected))


def pre_tool_use(payload: dict) -> tuple[dict | None, None]:
    """Deny every coordinator tool call outside its tools (the read-only list, or with FULL_ENV the
    full set under full_refusal and a worker's checks); no opinion on the rest, so the CLI's own allow
    rules still apply. Any error denies."""
    from .hook import _deny
    try:
        tool = str(payload.get("tool_name") or "")
        args = payload.get("tool_input") or {}
        if os.environ.get(FULL_ENV) == "1" and tool not in FILE_TOOLS:
            return _full_pre_tool_use(tool, args, payload), None
        if tool in FILE_TOOLS:
            denied = [d for d in os.environ.get(DENIED_ENV, "").split(os.pathsep) if d]
            search = tool != "Read"
            path = str(args.get("file_path") or args.get("path") or (os.getcwd() if search else ""))
            from .credguard import tool_refusal
            if path and (_denied_read(path, denied, search) or tool_refusal(tool, args)):
                return _deny("that file holds a credential; a coordinator never reads it"), None
            from .hook import local_guard, search_scope   # the project's own guards, as on a worker's Read
            why = search_scope(tool, args if isinstance(args, dict) else {}, str(payload.get("cwd") or os.getcwd()))
            why = why or local_guard(payload)
            return (_deny(why) if why else None), None
        if tool == ANSWER_TOOL:   # the turn's structured answer (module doc)
            return _answer_check(payload), None
        if tool == "Bash":
            from .hook import local_guard
            cmd = str(args.get("command") or "")
            why = (None if queue_refusal(cmd) is None else bash_refusal(cmd)) or local_guard(payload)
            return (_deny(why) if why else None), None
        return _deny(f"a session coordinator has read-only tools only; {tool or 'this tool'} is not one"), None
    except Exception as e:   # fail closed
        return _deny(f"the coordinator tool check failed ({type(e).__name__})"), None


def post_tool_use(payload: dict, failed: bool = False) -> tuple[dict | None, None]:
    """Put back what a full-tools coordinator's Bash call wrote to a protected file out of band (guard;
    its notice goes into the tool result), and log the coordinator's mutating call (Edit, Write, a Bash
    command off the read-only list) with its exit to the run's AUDIT file and progress.md (the web app's
    run view); a Bash call that only reads (coordfix.reads_only) is marked `reads`, never flagged. A
    failed call's exit code is read from its error ("Exit code N"), else 1. Never blocks the call."""
    notice = None
    try:
        if os.environ.get(FULL_ENV) == "1" and payload.get("tool_name") == "Bash":
            notice = guard(payload)
    except Exception:
        pass
    tool = str(payload.get("tool_name") or "")
    args = payload.get("tool_input") or {}
    try:
        logged = _logged(tool, args)
    except Exception:
        logged = None
    if ask := why_ask(payload, logged):   # a mutating call with no why is asked for one in-turn, once a turn
        notice = f"{notice} — {ask}" if notice else ask
    out = {"hookSpecificOutput": {"hookEventName": "PostToolUseFailure" if failed else "PostToolUse",
                                  "additionalContext": notice}} if notice else None
    try:
        run = os.environ.get("TTP_RUN_DIR")
        if not run or os.environ.get(FULL_ENV) != "1" or payload.get("agent_id"):
            return out, None
        if logged is None:
            return out, None   # `ttp audit why` itself, a listed read-only ttp command, or a tool not logged
        what, reads = logged
        m = re.search(r"[Ee]xit code (\d+)", str(payload.get("error") or ""))
        code = (int(m.group(1)) if m else 1) if failed else 0
        from pathlib import Path
        from . import timefmt
        from . import coordfix
        from .project import durable_append
        said = " ".join(str(args.get("description") or "").split())[:WHAT_CHARS] if tool == "Bash" else ""
        why = coordfix.intent(run)   # the why, order and undo declared before it (coordfix.py)
        with audit_locked(run):
            target = stored_command(what)
            durable_append(Path(run) / AUDIT, json.dumps({"ts": time.time(), "tool": tool, "target": target,
                                                          "what": said or f"{tool} {target[:WHAT_CHARS]}", "exit": code,
                                                          **({"reads": True} if reads else {}), **why}) + "\n")
        line = " ".join(what.split())[:200]
        tag = (f" (why: {why['why'][:120]}; serves {why['serves']})" if why
               else " (read-only)" if reads else " (no why recorded)")
        durable_append(Path(run) / "progress.md", f"{timefmt.clock()} coordinator {tool} exit {code}: {line}{tag}\n")
    except Exception:
        pass
    return out, None


def _logged(tool: str, args: dict) -> tuple[str, bool] | None:
    """What a coordinator call logs to AUDIT as (target, reads_only), or None when it is not logged
    or asked about: a plain `ttp audit why` (the record), a listed read-only ttp command, a tool that
    changes nothing. Shared by the log and the why ask, so they agree on what a change is."""
    from . import coordfix
    if tool in EDITS:
        return str(args.get("file_path") or args.get("notebook_path") or ""), False
    if tool != "Bash":
        return None
    cmd = str(args.get("command") or "")
    if _records_why(cmd):
        return None
    reads = coordfix.reads_only(cmd)
    return None if reads and bash_refusal(cmd) is None else (cmd, reads)


def why_ask(payload: dict, logged: tuple[str, bool] | None) -> str | None:
    """The one in-turn ask for a why on a state-changing call that carries none (`logged`: its
    _logged answer): a notice in the tool's own result (not a refusal), so the why is written before
    the turn ends. Once a run."""
    from pathlib import Path
    from . import coordfix
    from .project import durable_write
    try:
        run = os.environ.get("TTP_RUN_DIR")
        if not run or os.environ.get(FULL_ENV) != "1" or payload.get("agent_id") or not logged or logged[1]:
            return None
        if coordfix.intent(run) or (Path(run) / ASKED).exists():
            return None
        durable_write(Path(run) / ASKED, "")
        return ("record why for the change just made: run `ttp audit why \"<why>\" --serves <o12|msg123|task456> "
                "--undo \"<how>\"` (it also covers this change and the ones after it)")
    except Exception:
        return None


def _records_why(cmd: str) -> bool:
    """True for a plain `ttp audit why ...` call: no unquoted shell operator and no substitution, so
    it runs nothing else (a chained or substituted command is logged as any other)."""
    if "$(" in cmd or "`" in cmd or "\n" in cmd or "\r" in cmd:
        return False
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split, lex.commenters = True, ""   # `#` read as a word: a `;` after it still counts
        words = list(lex)
    except ValueError:
        return False
    return words[:3] == ["ttp", "audit", "why"] and not any(w and set(w) <= set("();<>|&") for w in words)


def wake_budget(cfg: dict, turn_usd: float | None, turn_timeout_s: float,
                measured: float | None = None) -> tuple[float | None, float]:
    """(dollars, seconds) one session wake may use: wake_budget_usd and wake_budget_s where set and
    positive, else the larger of the sized turn budget and `measured` (the session's own wake cost,
    seedcap.wake_usd, within the dollar caps), and the turn timeout (module doc)."""
    s = session(cfg)
    usd = positive(s.get("wake_budget_usd"), 0) or (
        max(float(turn_usd), float(measured or 0)) if turn_usd is not None else turn_usd)
    secs = positive(s.get("wake_budget_s"), 0) or turn_timeout_s
    return usd, secs
