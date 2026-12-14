# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A model-free guard on the side effects of a run on the code arm's GLM side.

A GLM-arm run (codearm.py) builds what its spec decided and hands the result back; it does not talk to a
person or another project, write the project's records or touch anything outside its worktree. A prompt
rule cannot hold that for a cheaper model, so the harness enforces it in code, with no model call, on
every harness the arm runs:

The guard is a short explicit denylist of the harmful kinds measured on real GLM runs;
everything else runs, with Opus's plan and the post-run audit as the backstop (deviceplan.py):
- writes or deletes outside the run's worktree, run folder and scratch folder but for ones below the home
  folder or /tmp that harm nobody (_open_write) (a redirect, tee, a writing verb's target, a copy's
  destination; never inferred from interpreter code), any write an ssh call makes on
  another host (REMOTE_WHY: a device plan's own step may), a write into a project's tt-project state or harness
  folder unless it is the run's own worktree or run folder, and the guard's own files, its identity variables
  and the project's database and machine records (TAMPER, STATE_DB); a git write (branch, tag, worktree,
  stash, reset, commit...) aimed at another repository (_git_scope_refusal); protected and served paths are
  pathguard's (guards.protected_paths), on every run;
- srun, sbatch or salloc on held nodes and recorded undos of user-ordered changes: ruleguard's (slurm_nodes,
  user_undo), on every run;
- pushes and landing before review: a raw `git push`, `ttp land`, `ttp express`, `ttp push --land` (`ttp push`
  keeps its own checks and review gates);
- outward posts: `ttp notify`, `say`, `ask`, `upstream`, a note routed past the run's own log (NOTE_ROUTES),
  a `gh` write, an HTTP post, mail and raw sockets (nc, telnet);
- resets, power cycles and flashes outside the approved routes (deviceplan.power_refusal, and deviceplan.risky
  outside a device plan, whose steps need an Opus step check);
- machine-ledger writes: any `ttp machines` call but its reads;
- service state changes: `systemctl` start, stop, restart, enable, disable or mask and `service <name>` start,
  stop or restart anywhere in the command's text, heredoc bodies and ssh commands included (SERVICE_RE; a device
  plan's own step may);
- every connector tool, and a Write or Edit outside the run's folders (tool_refusal).
A script file run by its path (`bash s.sh`, `bash < s.sh`, `ssh box bash < s.sh`) is opaque to the guard: its
contents are not read, and neither is a `$(...)` in a heredoc body a program other than a shell reads. Opus's
plan and the post-run audit are the backstop there. Protected names are read in the command's raw text, all but a
quoted heredoc body (`<<'EOF'`) only written to a file; an unquoted body is checked like command text. A search for
one (`grep project.db`) is refused, so are any command but a plain reader naming the guard's own files
(`git log -S glm_guard.json`; `cat glm_guard.json` reads) and setting the guard flag (`TTP_CODE_ARM_GUARD=1`)
like any other mention, and so is a `$TMPDIR` write after interpreter code that names TMPDIR
(`os.environ["TMPDIR"]` reads as setting it).
The hook (hook.pre_tool_use, Claude Code and any provider with hooks), `ttp` itself (cli.glm_gate) and the
command layer of a harness without hooks (glmenv, for mini-swe-agent) ask it before each call.

A refused command never runs. refused() records it in the run's glm_refusals.jsonl and decides it by RULES, the one
table of refusal rules: a redirect (a database or record read, `ttp upstream`, a scratch file outside the run's
folders) shows the run the reason and the allowed way, and the run goes on; a harmful attempt (a device, machine
or service act, publishing or speaking, credentials, a write to a project's records or tree, a delete or overwrite
outside the run's folders), the run's third refusal (route.glm_refusals.hand_back_after) or redirects switched off
(route.glm_refusals.redirect false) end the run as a hand-back to Opus: hit() writes the run's glm_guard.json and
a `needs_opus` result.json (reason `guard: <what>`), the runner stops the agent at its next look and the daemon
requeues the task on Opus without spending an attempt (codearm.bounce_reason). deny_list() is the prompt's
short list of the same rules, each with its allowed way. The guard applies to
runs where active() holds: the daemon sets TTP_CODE_ARM_GUARD for a run whose arm is glm and writes MARK in
its run folder, so a run that unsets the variable is still guarded. Other runs are not touched.

Every run on the chat model, whatever route sent it there (run_env: the chat provider, a code arm's GLM run, a
routine coordinator lane), also gets these rules; the daemon sets RUN_ENV and writes RUN_MARK:
- the guard above, in the tool hook (hook._pre_tool_use), whatever route sent the run there;
- human interaction stays on Opus: an outward post (outward: `ttp notify`, `say`, `ask`, `ttp note --to/--reply`,
  a `gh` write, an HTTP post, mail, any connector tool) is refused and recorded as a draft (DRAFTS: channel,
  target, text, why, command), and the run goes on; after the run the daemon hands the drafts to the
  coordinator's Opus session, which reviews each and sends or drops it (daemon.relay_glm_drafts);
- on a device task (its resources name a device or machine), the first failed gate command (a `check:` or
  `gate:` line of the spec, `ttp checks`, `ttp lock`, a broker status or preflight) ends the run as a hand-back
  to Opus with the command and its output, or as a wait when it could not reach its host (gate_stop); any other
  failed command does not."""
from __future__ import annotations

import glob
import json
import os
import re
import time
from pathlib import Path

from . import glmassist
from .coordtools import READ_COMMANDS

ENV = "TTP_CODE_ARM_GUARD"
MARK = "glm_guard.on"        # in the run folder: the daemon wrote it before launch (MARK_CREATED once the guard records created paths)
MARK_CREATED = "2"
HIT = "glm_guard.json"       # in the run folder: {"why", "ts"}; the runner stops the agent when it exists
KEPT = "result.pre-guard.json"   # a hand-off the run wrote before the guard replaced it
RETRY = "glm_gate_retry.json"   # in the run folder: a gate could not reach its host; the run ends as a wait (gate_stop)
RETRY_S = 900                # how long a run its gate could not reach a host for waits before it runs again

# The ttp commands the denylist refuses outright: those that post outward or land a head (a `ttp machines`
# write is refused by read_only).
OUT_TTP = frozenset({"notify", "say", "ask", "upstream"})
LANDING = frozenset({"land", "express"})
# `ttp note` flags that send a note on, or change a record beyond the run's own log: refused on the GLM arm.
NOTE_ROUTES = ("--to", "--reply", "--urgent", "--severity", "--confirms")   # --status ID only reads
GH_READS = frozenset({"view", "list", "diff", "status", "checks"})
# Every tool of a connector server (`mcp__<server>__<tool>`) is refused, as is a `gh` call that is no read (GH_READS):
# a spec step that reads through one (CONNECTOR_READ) would read nothing, so glmwork.spec_keeps keeps it on core.
CONNECTOR = "mcp__"
CONNECTOR_READ = re.compile(
    r"(?i)\b(?:search(?:es|ed|ing)?|reads?|reading|fetch(?:es|ed|ing)?|pull(?:s|ed|ing)?|quer(?:y|ies|ied|ying)"
    r"|look(?:s|ed|ing)?\s+up)\b[^\n.;]{0,40}?\b(?:slack|jira|confluence|github\s+code)\b"
    rf"|\b(?:use|call|via|through|with)\s+`?{CONNECTOR}\w+|`?\bgh\s+search\b")
# read-only ttp queries, by word prefix: the coordinator's reads and the machine ledger's list
READS = READ_COMMANDS + (("machines", "change", "list"), ("machines", "change", "show"), ("occupancy",))
# The machine-ledger calls a device run makes for itself, each with the only options it may give: no auto-undo, probe,
# power cycle, other owner or user's order, which act later outside the guard or speak for someone else.
OWN_LEDGER = {("machines", "change", "add"): {"--undo", "--expires", "--expect", "--test", "--since"},
              ("machines", "change", "close"): {"--why"}}
_LEDGER_OPTS = ("--undo", "--expires", "--until-probe", "--until-task", "--power-cycle-at", "--by", "--user-msg",
                "--expect", "--test", "--auto-undo", "--allow-met-probe", "--since", "--why")
NET = frozenset({"nc", "ncat", "netcat", "telnet"})
COPIERS = frozenset({"scp", "rsync", "sftp"})
REMOTE_WHY = "it writes on another host"   # a device plan's own step may (deviceplan.refusal)
# A service started, stopped or switched on a box can take its devices from others: only a step of Opus's device
# plan may (deviceplan.refusal); a run with no plan never does. Read on the raw text, so a heredoc body or an ssh
# command is covered without parsing either.
SERVICE_WHY = "it changes a service's state"
SERVICE_RE = re.compile(r"\bsystemctl(?:\s+--?[\w-]+(?:=\S+)?)*\s+(?:start|stop|restart|enable|disable|mask)\b"
                        r"|\bservice\s+[\w@.-]+\s+(?:start|stop|restart)\b")
HTTP = frozenset({"curl", "wget", "http", "https", "httpie"})
HTTP_DATA = re.compile(r"(?:^|\s)(?:-X\s*(?:POST|PUT|PATCH|DELETE)|--request\s+(?:POST|PUT|PATCH|DELETE)|-d\b|--data\S*|"
                       r"-F\b|--form\S*|-T\b|--upload-file|--post-\S+)", re.I)
# A command that edits what identifies the run: the guard's own variable, or the run's identity. Only where a shell
# reads an assignment (the start of a command, after a wrapper such as sudo or env, or a -c or eval script), so
# `echo TTP_RUN_DIR=$TTP_RUN_DIR` is a read, while `TTP_RUN_DIR=x cmd`, `export`, `env`, `unset`, `read` and
# `printf -v` of one are edits.
_IDS = r"(?:TTP_CODE_ARM_GUARD|TTP_RUN_DIR|TTP_TASK|TTP_PROJECT|TTP_RUN_ID)"
_AT = (r"(?:^|[;&|({}\n`!]|\$\(|\b(?:then|do|else|elif|if|while|until)\s|(?:-c|eval)\s+['\"]?)\s*"
       r"(?:(?:sudo|exec|command|nohup|time|nice|xargs|builtin|doas)\s+(?:-\S+\s+)*)*")
# `env -i` drops the guard's variables: refused only before what can reach the guard (ttp, a shell, an interpreter, a
# wrapper of one, an expansion); `env -i make test` runs
_ENV_I_RUNS = (r"""(?:["']?\$|["']?(?:\S*/)?(?:ttp|[a-z]*sh|python[\d.]*|perl|node|ruby|php|lua|tclsh|env|sudo|doas|exec|"""
               r"""eval|source|nohup|setsid|nice|time|timeout|stdbuf|xargs|command|builtin)(?![\w.-]))""")
TAMPER = re.compile(   # an id after `$` or `${` is a value read (`export TMPDIR="$TTP_RUN_DIR/tmp"`), not a name set
    _AT + r"(?:(?:unset|export|declare|typeset|local|readonly|env|set|read|mapfile|readarray|for)\b[^;|&\n]*(?<!\w)(?<!\$)(?<!\$\{)"
    + _IDS + r"\b|printf\s+-v\s*" + _IDS + r"\b|(?:[A-Za-z_]\w*=\S*\s+)*" + _IDS + r"\+?=)"
    r"|\benv(?:\s+-\S+)*\s+-i(?:\s+(?:-[uC]\s*\S+|-\S+|[A-Za-z_]\w*=\S*))*\s+(?:--\s+)?" + _ENV_I_RUNS, re.M)
# A run identity unset for a test run (`env -u TTP_RUN_DIR python3 -m pytest ...`): still an edit (the run's own test
# code would then run as no run), but a redirect with a hint, not a hand-back (UNSET_TEST_WHY)
UNSET_FOR_TESTS = re.compile(
    r"\benv((?:\s+(?:-u\s*|--unset=)(?:TTP_RUN_DIR|TTP_TASK|TTP_PROJECT|TTP_RUN_ID)(?![\w=]))+)"
    r"(?=(?:\s+(?:-u\s*|--unset=)\w+|\s+(?!TTP_)[A-Za-z_]\w*=[^\s;&|<>()`]*)*\s+(?:\S*/)?"
    r"(?:python[\d.]*\s+-m\s+pytest|pytest)(?=[\s;&|)]|$))", re.M)
# the guard's own files: a command line of plain readers only may name them (`cat <run>/glm_guard.json 2>&1`,
# another run's too); one with any other command is refused, and a write to one is a run record's write (writes_outside, _run_record)
GUARD_FILE = re.compile(r"\bglm_guard\.(?:on|json)\b")
# readers with no output-file form (`uniq IN OUT`, `sort -o`, `less -o` write one) and no command-running form
# (`rg --pre`, `find -exec`, `xargs` run one): only these may name the guard's files
GUARD_READERS = frozenset({"cat", "grep", "egrep", "fgrep", "head", "tail", "wc", "cut", "jq", "ls", "tr"})
SAME_ID = re.compile(r"\b(TTP_RUN_DIR|TTP_TASK|TTP_PROJECT|TTP_RUN_ID)=(['\"]?)([^\s'\"`$~\\;&|<>()]*)\2(?=[\s;&|)]|$)",
                     re.M)   # not TTP_CODE_ARM_GUARD: setting the guard switch stays refused
# an identity set to its own value (`TTP_RUN_DIR=$TTP_RUN_DIR`, `TTP_TASK="${TTP_TASK}"`): it edits nothing; a single-quoted
# one sets the literal text, so it stays an edit
SELF_ID = re.compile(r"\b(TTP_RUN_DIR|TTP_TASK|TTP_PROJECT|TTP_RUN_ID)=(\"?)\$(\{)?\1(?(3)\})\2(?=[\s;&|)]|$)", re.M)
# A redirection's fd digit (the 2 of `2>/dev/null`): no word of the command it follows
_FD = re.compile(r"(?<![\w$.])\d+(?=[<>])")
# A shell redirection (`2>&1`, `>out.log`, `<in`): its fd digit and target are no words of a ttp call.
# the target stops at a quote: `ssh h "ls > f"` keeps its closing quote, so the remote command stays one word
REDIRECT = re.compile(r"(?<![\w$])\d*(?:&>>?|>>?|<<?<?|>&|<&)\s*(?:&?\d+-?|[^\s;|&<>()'\"]+)?")
# A program name, a variable's name or a `sleep` time the guard cannot read: a command word that is an expansion
# (`$S 2`, `$(printf sleep)`, a backtick), `eval` of one, an indirect `${!n}` or `${${S}EC}`, `sleep $I`. Matched on
# the command-word view only (shell_refusal), so a quoted string or a quoted heredoc body naming one is text.
_CMD_AT = r"(?:[;&|(]|\b(?:do|then|else)\s)\s*"
HIDDEN = re.compile(rf"""(?m)(?:^\s*|{_CMD_AT})(?:["']?\\?\$(?:\{{\w+\}}|[A-Za-z_]\w*)["']?(?=[\s;&|)]|$)|\\?\$\()"""
                    rf"""|(?:^\s*|{_CMD_AT})["']?(?:[\w-]+\\?\$[{{A-Za-z_]|\\?\$\{{\w+\}}[\w-])"""
                    rf"""|{_CMD_AT}`|(?:^\s*|{_CMD_AT})eval\s+["'$\\]|\$\{{(?:\\?\$|!\w+\}})|(?<![\w.-])sleep\s+["']?\\?\$""")
HIDDEN_WHY = "a program name or a checked operand comes from an expansion the guard cannot read"
LOOP_WHY = "a write or delete names the variable of a loop over a list the guard cannot read"
STATE_DB_WHY = "a run on the GLM arm may not read or write the project's database or machine records by hand"
# the plain literal form to resend, named in every such refusal
HIDDEN_HINT = ("write the target path literally in the command's own words, with no $VAR, ${...}, $( ), backticks or "
               "globs in it (for example `rm /abs/dir/file` or `echo x > /abs/dir/file`)")
# the refusal's longer form: the two cases that most often need a rewrite beyond the plain literal path
HIDDEN_REFUSAL_HINT = (HIDDEN_HINT + "; a variable inside a double-quoted `sh -c` or `bash -c` string is written out as "
                       "the literal `sh -c '<command>'`; a heredoc script with a variable program is refused only when "
                       "written and run in one command, so write it in one call and run it in the next")
STATE_DB = re.compile(r"\bproject\.db\b|\bmachine-workers\.json\b|\b\.tt-project/(?:locks|machines)\b")
# Every run on the chat model (the code arm, a GLM work route, a routine coordinator lane, a bench run as a task):
# human interaction stays on Opus, so its outward posts become drafts an Opus step reviews and sends.
SCRATCH = "tmp"               # in the run folder: the run's own scratch folder, its TMPDIR (TMP, TEMP)
SCRATCH_VARS = ("TMPDIR", "TMP", "TEMP")
SCRATCH_LINE = ("## The allowed ways\n"
                "- Write only under your worktree, your run folder or `$TMPDIR` (a folder of your own in it): write"
                ' `> "$TMPDIR/body.md"`. Never write in another project, a hidden home entry or a `state/` folder.\n'
                "- Never edit the guard's files (`glm_guard.*`) or the run's `TTP_*` identity; reading them is fine.\n"
                "- Spell each command out: no program or operand from a variable (other than `$TMPDIR`), `$(...)` or `eval`.\n"
                "- Name the run folder and your worktree by their literal paths, not `$TTP_RUN_DIR` or `$(pwd)`.\n"
                "- For a `ttp` control call, a publish, secrets or a device step, stop and hand back to Opus with the"
                " reason (`needs_opus`). The guard refuses everything else outside these ways.")
# What a code run's own checklist (template kind-code.md) leaves out of its check before it hands off done: the
# review fails tests that pass without the change, and a large diff with no reason.
HANDOFF_LINE = ("Before you hand off done, check your own diff as the independent review will. Revert your fix once and"
                " see each new or changed test fail, then restore it; assert behaviour, not message wording; leave no"
                " unused test setup. If the diff stays large, add a `why this size:` line to your summary. Every claim"
                " in your summary cites the command or file that shows it.")
# `$TMPDIR`, `${TMPDIR}` or `${TMPDIR:-<default>}` (`:=`, `-`, `=`): the default is its value only where it is unset
_SCRATCH_REF = re.compile(r"\$(?:\{(TMPDIR|TMP|TEMP)(?:(:?)[-=]([^{}$`\"']*))?\}|(TMPDIR|TMP|TEMP)(?!\w))")
_SCRATCH_SET = re.compile(r"(?<![\w${])(?:TMPDIR|TMP|TEMP)(?!\w)")   # the command names one itself (sets it)
_SCRATCH_OWN = re.compile(r"(?<![\w${])(?:TMPDIR|TMP|TEMP)=([\"']?)([^\s;&|\"'`()]+)\1(?=[\s;&|]|$)")   # `TMPDIR=<value>`
# A naming that keeps the value: `TMPDIR="$TMPDIR"` or `TMPDIR="${TMPDIR:-x}"` (an echo of it too) while it is set, and
# a Python read of it
_SCRATCH_KEEP = re.compile(r"(?<![\w${])(\"?)(TMPDIR|TMP|TEMP)=(\"?)\$(?:\{\2(?::?[-=][^{}$`\"']*)?\}|\2(?!\w))\3\1"
                           r"(?=[\s;&|)]|$)|\b(?:environ\[|environ\.get\(|getenv\()[\"'](TMPDIR|TMP|TEMP)[\"'](?!\]\s*\S?=(?!=))")


# A naming that sets it to a value the guard does not read: `read TMPDIR`, `for TMPDIR in`, `unset TMPDIR`, a
# `printf -v`, a `declare`, or a Python environment write (`os.environ["TMPDIR"] = ...`, `putenv`, `update`, `pop`)
_SCRATCH_HIDDEN = re.compile(
    r"\b(?:read|for|unset|mapfile|readarray|getopts|declare|typeset|local|readonly|printf\s+-v)(?:\s+-\w+)*\s+"
    r"(?:\w+\s+)*$|(?:putenv|update|setdefault|pop|del\s+\S*environ)\W*$|environ\W*$")


def _scratch_naming(cmd: str, run_dir: str, env) -> tuple[bool, bool, list[str] | None]:
    """(told, own, values) for the namings of TMPDIR (TMP, TEMP) in `cmd`: `told` where one may set it to something
    else, `own` where one sets it to the run's own scratch folder (the folder itself or `$TTP_RUN_DIR/tmp`) and every
    other keeps its value (_SCRATCH_KEEP); `values`: what the command sets it to (`TMPDIR=~`, `export TMPDIR=/x`),
    each as the guard reads it, or None where one sets it to a value the guard cannot read."""
    own = {m.start() for m in _SCRATCH_OWN.finditer(cmd)
           if _own_tmp(m.group(2).replace("${TTP_RUN_DIR}", run_dir).replace("$TTP_RUN_DIR", run_dir), run_dir)}
    keep = {m.start(4) if m.group(4) else m.start(2) for m in _SCRATCH_KEEP.finditer(cmd)
            if m.group(4) or env.get(m.group(2))}
    sets = {m.start(): m.group(2) for m in _SCRATCH_OWN.finditer(cmd)}
    home = str(env.get("HOME") or os.path.expanduser("~"))
    told, values = False, []
    for m in _SCRATCH_SET.finditer(cmd):
        if m.start() in own | keep:
            continue
        told = True
        if m.start() in sets:
            v = re.sub(r"\$\{?TTP_RUN_DIR\}?(?!\w)", run_dir, sets[m.start()])
            v = re.sub(r"^(?:~|\$\{?HOME\}?)(?=/|$)", home, v)
            if values is not None:
                values = None if re.search(r"[$`~*?\[]", v) or not v.startswith("/") else values + [v]
        elif re.match(r"=\"?\$\(mktemp -d\)\"?(?=[\s;&|)]|$)", cmd[m.end():]):   # a new folder in its TMPDIR
            values = values if values is None else values + [os.path.join(str(env.get("TMPDIR") or "/tmp"), "tmp.made")]
        elif cmd[m.end():].startswith(("=", "+=")) or _SCRATCH_HIDDEN.search(cmd[max(0, m.start() - 60):m.start()]):
            values = None
    return told, bool(own) and not told, values if told else []


def _scratch_value(m: re.Match, env, own_tmp: str, told: bool, value: str | None = "") -> str:
    """What a `$TMPDIR` reference (_SCRATCH_REF) reads as: the run's own folder where the command sets it so, `value`
    where it sets it to that (its value before, when `value` is ""), `/` where it sets it to a value the guard
    cannot read (None) or the reference has a default (it may be either: a write there stays refused), else its
    value (`/` where it has none), the default only where it is unset (or empty, for `:-`)."""
    if own_tmp:
        return own_tmp
    if value is None or told and m.group(3) is not None:
        return "/"
    if value:
        return value
    name = m.group(1) or m.group(4)
    if m.group(3) is None or (env.get(name) if m.group(2) else name in env):
        return str(env.get(name) or "/")
    return m.group(3)

RUN_ENV = "TTP_GLM_RUN"       # "1", or DEVICE for a run on a device task
RUN_MARK = "glm_run.json"     # in the run folder: {"device", "gates", "plan", "cwd", "dirs"}, read where the variable is gone
DEVICE = "device"
DRAFTS = "outbound.jsonl"     # in the run folder: one {channel, target, text, why, command, ts} per refused post
GATE = "gate"
OUTPUT_TAIL = 2000
OUT_SUBS = frozenset({"notify", "say", "ask"})
OUT_NOTE = ("--to", "--reply")
MAIL = frozenset({"mail", "mailx", "sendmail", "mutt"})
GATE_SUBS = frozenset({"checks", "lock"})
BUSY = 75                     # `ttp lock` and the checks queue: busy, not failed
BROKER = re.compile(r"(?i)\bbroker\b.*\b(?:status|preflight)\b|\bpreflight\b")
GATE_LINE = re.compile(r"(?im)^\s*[-*]?\s*(?:check|gate)\s*:\s*`?([^`\n]+?)`?\s*$")
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch", "ApplyPatch"}
READ_TOOLS = {"Read", "Grep", "Glob", "LS", "TodoWrite", "Task", "WebSearch", "WebFetch"}


def active(env=None) -> bool:
    """Whether this process is a run on the GLM arm: the variable, or the marker in its run folder."""
    e = os.environ if env is None else env
    if e.get(ENV) == "1":
        return True
    rd = e.get("TTP_RUN_DIR") or ""
    return bool(rd) and (Path(rd) / MARK).exists()


def arm_env(note: dict | None) -> dict[str, str]:
    """The run environment's flag for a run whose arm is glm (empty otherwise): `note` is the run note."""
    from . import codearm
    arm = (note or {}).get(codearm.KEY)
    return {ENV: "1"} if isinstance(arm, dict) and arm.get("run") == "glm" else {}


def scratch_env(run_dir, env=None) -> dict[str, str]:
    """TMPDIR, TMP and TEMP for a run under the GLM guards: `env`'s own short temp dir (a fenced run's, from
    shorttmp) when it has one, else the run folder's scratch folder, made here. The guard lets writes go there."""
    tmp = (env or {}).get("TMPDIR") or ""
    if not _own_tmp(tmp, str(run_dir)):
        tmp = str(Path(run_dir) / SCRATCH)
        Path(tmp).mkdir(exist_ok=True)
    return {var: tmp for var in SCRATCH_VARS}


def _own_tmp(tmp: str, run_dir: str) -> bool:
    """Whether `tmp` is a run's own scratch folder: its run folder's, or a short temp dir shorttmp made."""
    from . import shorttmp
    return bool(tmp) and ((bool(run_dir) and os.path.normpath(tmp) == os.path.normpath(Path(run_dir) / SCRATCH))
                          or shorttmp.owned(tmp))


def on_arm(run_dir) -> bool:
    """Whether the run in `run_dir` is on the GLM arm as the daemon launched it (its MARK or RUN_MARK): only such a
    run records refusals and is ended by one, so a probe that sets the variable in another run never ends that run."""
    return bool(run_dir) and any((Path(run_dir) / m).exists() for m in (MARK, RUN_MARK))


def mark(run_dir) -> None:
    """The daemon's marker for a run on the arm (read by active() where the variable is gone)."""
    from .project import durable_write
    durable_write(Path(run_dir) / MARK, MARK_CREATED)


def handed_done(run_dir) -> bool:
    """Whether the run already wrote a `done` hand-off (result.json)."""
    try:
        got = json.loads((Path(run_dir) / "result.json").read_text()) if run_dir else None
    except (OSError, ValueError):
        return False
    return isinstance(got, dict) and got.get("status") == "done"


def hit(run_dir, why: str, kind: str = "guard", detail: str = "") -> None:
    """End the run as a hand-back to Opus: record the refusal and replace its hand-off with a `needs_opus`
    one (a hand-off it already wrote is kept beside it). The runner stops the agent when HIT exists;
    the daemon requeues the task on Opus. `kind`: "guard" for a refused side effect, GATE for a failed gate
    command on a device run, whose output tail is `detail`. Never raises: a guard that cannot write still
    refuses."""
    why = why.strip()[:280]
    _end(run_dir, HIT, {"status": "blocked", "needs_opus": f"{kind}: {why}", "summary": f"needs Opus: {kind}: {why}"},
         why, kind, detail)


def _end(run_dir, marker: str, result: dict, why: str, kind: str, detail: str) -> None:
    """End the run with hand-off `result` and record why in `marker` (HIT or RETRY), which the runner stops the
    agent on; a hand-off the run already wrote is kept beside it (KEPT). Never raises."""
    if not run_dir:
        return
    d = Path(run_dir)
    out = {"gate_output": detail[-OUTPUT_TAIL:]} if detail else {}
    try:
        from .project import durable_write
        res = d / "result.json"
        if res.exists() and not (d / KEPT).exists():
            try:
                durable_write(d / KEPT, res.read_bytes())
            except OSError:
                pass
        durable_write(res, json.dumps({**result, **out}))
        durable_write(d / marker, json.dumps({"why": why, "kind": kind, "ts": time.time(),
                                              **({"output": out["gate_output"]} if out else {})}))
    except OSError:
        pass


def hit_kind(run_dir) -> str:
    """The kind (hit()) the guard recorded when it ended the run as a hand-back to Opus, '' when it did not. A hit
    from before the guard_timeout class whose reason is TIMEOUT_WHY is TIMED_OUT too."""
    try:
        got = json.loads((Path(run_dir) / HIT).read_text()) if run_dir else None
    except (OSError, ValueError, TypeError):
        return ""
    if not isinstance(got, dict):
        return ""
    return TIMED_OUT if str(got.get("why") or "") == TIMEOUT_WHY else str(got.get("kind") or "")


_PLAIN_READERS = frozenset({"grep", "egrep", "fgrep", "head", "tail", "wc", "cat", "ls"})


def only_names_identity(run_dir) -> bool:
    """Whether the run's hand-back was the identity refusal (GUARD_WHY) of a command that only reads: every command
    of it is a plain reader (_PLAIN_READERS) with no redirect or substitution outside single quotes, so the
    identity name was a search pattern, not an edit. The guard still refuses such a command; the judge counts its
    bounce neutral."""
    from . import hook
    if not hit_reason(run_dir).startswith(GUARD_WHY):
        return False
    cmds = [str(r.get("command") or "") for r in glmassist.rows(Path(run_dir) / hook.REFUSALS_FILE)
            if r.get("guard") == "credentials" and GUARD_WHY in str(r.get("reason") or "")]
    if not cmds:
        return False
    cmd = cmds[-1]
    rest = re.sub(r"'[^']*'", "", cmd)
    segs = hook._segments(cmd, strip=False)   # an `X=y prog` prefix stays the first word
    return bool(segs) and not re.search(r"[<>`]|\$\(|\$\{", rest) and all(
        w and os.path.basename(w[0]) in _PLAIN_READERS for w in segs)


def own_scratch_delete(run_dir) -> bool:
    """Whether the run's hand-back was the refusal of an `rm`, `rmdir` or `unlink` the guard allows now (_own_delete):
    one of a path in the open area that the run made. A run launched before the guard kept that record (a MARK not
    MARK_CREATED) cannot show it, so there the open area alone decides. A run that has the record and was refused
    did not make the path: its bounce counts, as does a delete of anything else (another project's files, the
    harness, links out)."""
    got = re.fullmatch(r"(?:refusal \d+ in one run: )?it writes outside its worktree: (\S+) \(((?:rm|rmdir|unlink) target)\)",
                       hit_reason(run_dir))
    try:
        recorded = (Path(run_dir) / MARK).read_text().strip() == MARK_CREATED
    except OSError:
        recorded = False
    return bool(got) and _own_delete(got[1], got[2], _created(run_dir) if recorded else None, os.path.expanduser("~"))


def own_tree_write(run_dir, task) -> bool:
    """Whether the run's hand-back was the refusal of a write in task `task`'s own worktree of another repository,
    which the guard allows now (task_worktree) and the core arm is never refused: the worktree as it stands, or one the
    run removed since, a task-named folder below the path that is gone and sat in a scratch place (a shared temp dir
    or a `tmp` folder). A write in another task's worktree, the project's records, a live folder (its `bin`) or
    anywhere else still counts."""
    got = re.fullmatch(rf"(?:refusal \d+ in one run: )?it writes {_OUTSIDE}: (.+?)(?: \(([^()]*)\))?",
                       hit_reason(run_dir))
    if not got or not str(task).isdigit() or records_write(got[1], os.path.expanduser("~")):
        return False
    if task_worktree(got[1], str(task), str(run_dir)):
        return True
    p = Path(os.path.normpath(got[1]))
    named = next((a for a in reversed((p, *p.parents)) if _task_named(a.name, str(task), prefixed=True)), None)
    tmps = {d for t in _TMP for d in (t, os.path.realpath(t))}
    return named is not None and not os.path.lexists(named) \
        and (str(named.parent) in tmps or named.parent.name == SCRATCH) \
        and not (_other_project(str(named.parent)) and not _own_tree(named.parent, str(run_dir)))


def hit_reason(run_dir, marker: str = HIT) -> str:
    """The reason the guard ended the run in `run_dir` as a hand-back to Opus, '' when it did not; with `marker`
    RETRY, as a wait on a gate that could not reach its host."""
    try:
        got = json.loads((Path(run_dir) / marker).read_text())
    except (OSError, ValueError, TypeError):
        return ""
    return str(got.get("why") or "guard") if isinstance(got, dict) else "guard"


# A refusal is a redirect or a hand-back (refused()). RULES is the one table of the guard's refusals: (rule, class,
# the reason's pattern, what the prompt tells a run never to do, the allowed way). A redirect shows the run the reason
# and the allowed way, and the run goes on. A harmful attempt (a device, machine or service act, publishing or
# speaking, credentials, a write to a project's records or tree, a delete or overwrite outside the run's folders), or
# the run's hand_back_after-th refusal (route.glm_refusals), ends the run as a hand-back to Opus (hit()). The first
# match wins; a reason no rule names is harmful. A guard that timed out (TIMEOUT_WHY) also ends the run, but is no
# attempt at anything: it is its own class, counted as a hand-back and never as harmful.
HARMFUL, REDIRECTED, TIMED_OUT = "harmful", "redirect", "guard_timeout"
TIMEOUT_WHY = "an expansion the guard must run first took over 10 s"
REFUSALS = "glm_refusals.jsonl"   # in the run folder: one {ts, rule, class, why, n, back} per refusal
# The run folder's own records: the rest of it is the run's to write (`> "$TTP_RUN_DIR/advise.out"`)
CREATED = "glm_created.jsonl"     # in the run folder: one {"path"} per file or folder its allowed commands made in the open area
MAX_CREATED = 200
RUN_RECORDS = frozenset({"run.json", "refusals.jsonl", RUN_MARK, MARK, HIT, REFUSALS, CREATED})
GUARD_WHY = "a command may not edit the run's identity or the guard's own files"
GUARD_READ_WHY = "a command reading the guard's own files must use a plain reader"
UNSET_TEST_WHY = "a test run may not unset the run's identity"
# what to write instead of `TTP_PROJECT=<other> ttp ...`: these reads take the project as an argument
OTHER_PROJECT_HINT = "to read another project, name it as an argument (ttp status <project>, ttp task <project> show <id>, ttp eta <id> <project>)"


def _run_record(path: str, run_dir: str) -> bool:
    """Whether `path` is one of the run folder's own records (RUN_RECORDS)."""
    return bool(run_dir) and os.path.basename(path) in RUN_RECORDS \
        and os.path.realpath(os.path.dirname(path)) == os.path.realpath(run_dir)
SECRET_WHY = "a run on the GLM arm may not read stored secrets or credential files"
SECRET_TEXT_WHY = "a script's text names a key or credential file, which may read it"
REFUSAL_KEY = "glm_refusals"      # route.glm_refusals: {"hand_back_after": 3, "redirect": true}
HAND_BACK_AFTER = 3
_OUTSIDE = "outside its worktree"
_PUBLISH = ("commit on your branch and hand off done; the review publishes the head, so skip every publish, push or "
            "`published` step your spec or the publish rules above give")
_DEVICE_PUBLISH = ("a device run publishes nothing itself: hand off done and name in the hand-off the commit to land or "
                   "the tag to move; the task's delivery lands it with `ttp push` after its checks")
_OWN_TREE = ("change only files in your worktree and `$TMPDIR`, and say in your hand-off "
             "what else should change")
GIT_REPO_WHY = "a run on the GLM arm changes branches, worktrees and refs only in its own worktree"
RULES = (
    ("guard_reader", REDIRECTED, re.escape(GUARD_READ_WHY), None,
     "use cat, head, tail or grep to read the guard files"),
    ("test_id", REDIRECTED, re.escape(UNSET_TEST_WHY), None,
     "run the tests as they are, without `env -u`: the run's identity stays set for its own test code"),
    ("expansion", REDIRECTED, re.escape(HIDDEN_WHY) + "|" + re.escape(LOOP_WHY), "build a program name, a variable's name or a `sleep` time "
     "from a variable, `$(...)` or `eval`", "write the program and its operands literally"),
    ("db_read", REDIRECTED, r"database or machine records by hand",
     "open the project's database or machine records (sqlite or any other tool)",
     "read them with `ttp status`, `ttp task <project> show <id>` (or `list`), `ttp machines list` and the run "
     "folders' `state/runs/<run>/result.json`"),
    ("upstream", REDIRECTED, r"`ttp upstream`", "run `ttp upstream`",
     "write the note as a hand-off follow-up titled `upstream: ...`"),
    ("secret_text", REDIRECTED, re.escape(SECRET_TEXT_WHY), "",   # the credentials line covers it in the prompt
     "leave key and credential paths out of test strings"),
    ("scratch", REDIRECTED, _OUTSIDE, "create files outside your worktree, the home folder and /tmp",
     'write scratch files under `"$TMPDIR"` (a folder of your own) or in your worktree'),
    ("records", HARMFUL, None, "write in a project's `state/` folder, another task's worktree or another project, or "
     "delete or overwrite a file outside your worktree, the home folder and /tmp, or in a hidden home entry or ~/bin",
     _OWN_TREE),
    ("delete", HARMFUL, None, None, _OWN_TREE),
    ("git_repo", REDIRECTED, re.escape(GIT_REPO_WHY), "change branches, worktrees or refs of a repository outside your "
     "worktree", "work in your own worktree, and hand back saying which other repository the task needs"),
    ("note_out", REDIRECTED, r"`ttp note --(?:to|reply)` is not allowed", None,   # the prompt's outward line covers it
     "put the note's text, word for word, and the project or person it is for in your hand-off summary; the "
     "coordinator sends it, and your run goes on"),
    ("outward", HARMFUL, r"`ttp (?:notify|say|ask|note)\b", "post outward (`ttp notify`, `ttp say`, "
     "`ask`, `ttp note --to`/`--reply`)", 'put what a person should read in your hand-off summary; a plain `ttp note "<text>"` '
     "goes to your task's own log"),
    ("publish", HARMFUL, r"lands a head|never `git push`|moves a channel tag", "run `git push`, `ttp land` or `ttp express`", _PUBLISH),
    ("land", REDIRECTED, None, None, _PUBLISH),   # a publish where a review lands the head (_lands_by_review)
    ("device_land", REDIRECTED, None, None, _DEVICE_PUBLISH),   # a publish in a device run under Opus's plan
    ("post", HARMFUL, r"post to GitHub|send data to a service|reaches a person or another service|connector tool",
     "post to GitHub (`gh` writes), send HTTP posts or mail, or call a connector tool",
     "put the text in your hand-off summary; `gh pr view` and `gh pr diff` only read and run"),
    ("machines", HARMFUL, r"machine ledger|`ttp remove`", "change the machine ledger (`ttp machines` writes) or "
     "remove a project", "say in your hand-off what changed; read the ledger with `ttp machines list`"),
    ("device", HARMFUL, r"^out of plan|power cycle|reset|flash|firmware|" + re.escape(SERVICE_WHY) + "|"
     + re.escape(REMOTE_WHY), "reset, power-cycle, flash or reboot a device, start or stop a service, or write on "
     "another host", "on a device task these run only as steps of Opus's device plan; otherwise hand off and say "
     "what is needed"),
    ("credentials", HARMFUL, r"secrets|credential|identity or the guard's own files|run a local program",
     "read stored secrets, keys or credential files, or change the run's `TTP_*` variables",
     "hand off and say which access the task needs"),
    ("guard_timeout", TIMED_OUT, re.escape(TIMEOUT_WHY), None, "hand off and say what the task needs"),
    ("other", HARMFUL, r"", None, "hand off and say what the task needs"),
)
_DELETES = re.compile(r"\b(?:rm|rmdir|shred|unlink|truncate|chmod|chown|chgrp) target\b|\bmv source\b|\bdd of=|sed -i")
_NEW_ONLY = re.compile(r"\b(?:mkdir|touch) target\b")
_TMP = ("/tmp", "/var/tmp", "/dev/shm")


def _tt_dir(run_dir) -> Path | None:
    """The tt-project folder of a run folder `<tt-project>/state/runs/<run>`, else None."""
    runs = Path(os.path.realpath(run_dir)) if run_dir else None
    if not runs or runs.parent.name != "runs" or runs.parents[1].name != "state" \
            or runs.parents[2].name != "tt-project":
        return None
    return runs.parents[2]


def _own_tree(q: Path, run_dir: str) -> bool:
    """`q` is in the run's own project tree (the root above its `tt-project/state/runs/<run>`) outside its tt-project
    folder: not a record, another task's worktree or another project."""
    tt = _tt_dir(run_dir)
    if not tt:
        return False
    root, rel = tt.parent, Path(os.path.realpath(q))
    own = next((a for a in rel.parents if (a / "tt-project" / "state").is_dir()), None)   # a nested project is its own
    return own == root and rel.relative_to(root).parts[0] != "tt-project"


def _local_rule(why: str, run_dir: str = "") -> str:
    """The rule of a refused local write (`it writes outside its worktree: <path> (<how>)`): a delete or overwrite of
    what exists, a project's records or tree, a glob or variable it cannot resolve (expansion), else a new file or
    folder, a delete of nothing or any write in a shared temp dir (scratch: the command never runs). A new file or
    folder in the run's own project tree (_own_tree) is scratch too: the run writes it under `$TMPDIR` instead."""
    m = re.match(r"it writes outside its worktree: (.+?)(?: \(([^()]*)\))?$", why.strip())
    path, how = (m.group(1), m.group(2) or "") if m else ("", "")
    unread = bool(re.search(r"[$*?\[]", path))   # a glob or variable the guard cannot resolve
    # by its real path: a symlink in /tmp to a file elsewhere is not scratch
    real, tmps = os.path.realpath(path) if path else "", {d for t in _TMP for d in (t, os.path.realpath(t))}
    tmp = bool(real) and (real in tmps or real.startswith(tuple(t + "/" for t in tmps)))
    if _DELETES.search(how) and not tmp and (os.path.lexists(path) or unread and glob.glob(path)):
        return "delete"
    q = Path(path)
    if ".tt-project" in q.parts or records_write(path, os.path.expanduser("~")) or any(
            (a / "tt-project" / "state").is_dir() for a in list(q.parents)[:-1]) and not _own_tree(q, run_dir):
        return "records"
    if unread:
        return "expansion"
    if tmp:
        return "scratch"
    return "delete" if path and os.path.lexists(path) and not _NEW_ONLY.search(how) else "scratch"


def _lands_by_review(run_dir: str, cfg: dict | None = None) -> bool:
    """A review on Opus publishes this run's done hand-off: the run started (glm_run.json's cwd) in a task worktree of
    its own tt-project (`worktrees/t<id>`, a code task's) and the project's delivery has a review step the daemon
    queues (review.auto and push.review_required, as Daemon._auto_review reads them; a carry task's inline review
    too)."""
    tt = _tt_dir(run_dir)
    cwd = Path(os.path.realpath((glm_run({"TTP_RUN_DIR": str(run_dir)}) or {}).get("cwd") or "/")) if tt else None
    if not cwd or cwd.parent != tt / "worktrees" or not re.fullmatch(r"t\d+", cwd.name):
        return False
    from . import deviceplan, push
    cfg = (deviceplan._cfg() if cfg is None else cfg) or {}
    return bool((cfg.get("review") or {}).get("auto", True)) and push.review_required(cfg.get("delivery") or {})


def classify(why: str, run_dir: str | None = None, cfg: dict | None = None) -> tuple[str, str, str]:
    """(rule, class, allowed way) of a refusal's reason, from RULES; `run_dir` (default: the run's TTP_RUN_DIR) is the
    run that was refused. A publish (`git push`, `ttp push --land`) where a review publishes the run's head
    (_lands_by_review) is the land redirect to that hand-off, and in a device run under Opus's plan (a tag move too)
    the device_land redirect to its delivery: the push still never runs. Elsewhere a tag move (`ttp push
    --move-tag`, a `git push` of tags) is not (no review or push queue moves one): it goes back to Opus."""
    by = {r[0]: r for r in RULES}
    key = next(r[0] for r in RULES if r[2] is not None and re.search(r[2], why or ""))
    rd = os.environ.get("TTP_RUN_DIR", "") if run_dir is None else run_dir
    if key == "scratch":
        key = _local_rule(why, rd)
    elif key == "publish":
        from . import deviceplan
        tag = re.search(r"moves a (channel )?tag", why)
        key = "land" if not tag and _lands_by_review(rd, cfg) else "device_land" if deviceplan.marked(rd) else key
    return key, by[key][1], by[key][4]


def refusal_settings(cfg: dict | None = None) -> dict:
    """route.glm_refusals: `redirect` false (the off switch) hands the task back on the first refusal, as before
    redirects; `hand_back_after` (default 3) is the refusal count in one run that hands it back."""
    if cfg is None:
        from . import deviceplan
        cfg = deviceplan._cfg()
    g = ((cfg or {}).get("route") or {}).get(REFUSAL_KEY)
    g = g if isinstance(g, dict) else {}
    try:
        n = max(1, int(g.get("hand_back_after", HAND_BACK_AFTER)))
    except (TypeError, ValueError):
        n = HAND_BACK_AFTER
    return {"redirect": g.get("redirect") is not False, "hand_back_after": n}


def refusals(run_dir) -> list[dict]:
    """The refusals a run recorded (REFUSALS), oldest first."""
    return glmassist.rows(Path(run_dir) / REFUSALS) if run_dir else []


def refused(run_dir, why: str, kind: str = "guard", cfg: dict | None = None) -> str:
    """Record a refusal (REFUSALS) and decide it: the text the run reads (hit_reason() tells a hand-back). A redirect's text is the
    reason and the allowed way, and the run goes on; a harmful attempt, the run's hand_back_after-th refusal, or
    redirects switched off end the run as a hand-back to Opus (hit()). The refused command never runs either way."""
    why = (why or "").strip()
    rule, cls, instead = classify(why, run_dir or "", cfg)
    if not on_arm(run_dir):   # not a GLM-arm run (a probe setting the variable): refused, nothing recorded or ended
        return f"refused, not run: {why}.\nInstead: {instead}."
    s = refusal_settings(cfg)
    n = len(refusals(run_dir)) + 1
    ends = cls in (HARMFUL, TIMED_OUT)
    back = ends or not s["redirect"] or n >= s["hand_back_after"]
    kept = back and not ends and handed_done(run_dir)   # a redirect never undoes a done hand-off
    back = back and not kept
    if run_dir:
        try:
            from .project import durable_append
            durable_append(Path(run_dir) / REFUSALS, json.dumps(
                {"ts": round(time.time(), 3), "rule": rule, "class": cls, "why": why[:280], "n": n, "back": back},
                sort_keys=True) + "\n")
        except OSError:
            pass
    if back:
        hit(run_dir, why if ends or n == 1 else f"refusal {n} in one run: {why}", TIMED_OUT if cls == TIMED_OUT else kind)
        return f"refused: {why}; the run ends and its task goes back to Opus"
    left = s["hand_back_after"] - n
    if kept:
        return f"refused, not run: {why}.\nInstead: {instead}. Your done hand-off stands."
    return (f"refused, not run: {why}.\nInstead: {instead}. Carry on with the task; "
                   f"{left} more refusal{'s' if left > 1 else ''} in this run hand{'' if left > 1 else 's'} it "
                   "back to Opus.")


def deny_list() -> str:
    """The prompt's short deny list, one line per rule with its allowed way, built from RULES so the two agree."""
    return ("## What the guard refuses, and the allowed way\nA refused command does not run: you read why and the "
            "allowed way, and carry on. A harmful attempt (marked) or a third refusal in one run hands the task "
            "back to Opus.\n" + "\n".join(f"- Never {r[3]}: {r[4]}." + (" (harmful)" if r[1] == HARMFUL else "")
                                          for r in RULES if r[3]))


def note_route(flags) -> str:
    """The first of `flags` (option words of a `ttp note` call, argparse prefixes included) that routes the
    note past the run's own log, else ''."""
    for w in flags:
        opt = str(w).split("=", 1)[0]
        if len(opt) > 2 and opt.startswith("--") and any(o.startswith(opt) for o in NOTE_ROUTES):
            return next(o for o in NOTE_ROUTES if o.startswith(opt))
    return ""


def read_only(words: list[str], flags=()) -> bool:
    """True for a read-only ttp call: its positional `words` (no `ttp`, no leading project name) start with an entry
    of READS, or are the machines call that lists its records (the one that takes at most a machine name, no option but --json).
    Any other call, an unknown subcommand too, is False."""
    if words[:2] == ["machines", "outage"]:
        return len(words) <= 3 and all(f == "--json" for f in flags)
    return any(words[:len(r)] == list(r) for r in READS)


def _own_ledger(words: list, flags) -> bool:
    """True when `ttp <words>` is a ledger call a device run makes for itself (OWN_LEDGER): each option, or the
    prefix argparse reads as one, is one it may give, and each row a close may name (any word after `close`: an
    option's value reads as a word here) is one its own task of its own project added that no user ordered (task
    ids are per project and the ledger is shared; an unknown id closes nothing)."""
    ok = OWN_LEDGER.get(tuple(words[:3]))
    opts = [str(f).split("=", 1)[0] for f in flags]
    if ok is None or not all(len(o) > 2 and (m := [x for x in _LEDGER_OPTS if x.startswith(o)]) and set(m) <= ok
                             for o in opts):
        return False
    if words[2] == "close":
        from . import machine_ledger
        task, name, ids = os.environ.get("TTP_TASK", ""), _own_name(os.environ), {str(w) for w in words[3:]}
        rows = [c for c in machine_ledger.changes() if str(c.get("id")) in ids]
        return bool(task and name) and all(str(c.get("task") or "") == task and c.get("by") == name
                                           and not c.get("user_msg") for c in rows)
    return True


def cli_refusal(cmd: str, action: str = "", flags=(), words=(), ledger: bool = False) -> str | None:
    """Why a GLM-arm run may not run `ttp <cmd> [<action>]` with option words `flags` (and the call's positional
    `words` from the command on, where known), else None: the denylist's ttp kinds only. `ledger`: a device run
    under Opus's plan, which records and closes its own machine changes (`_own_ledger`)."""
    if (cmd in OUT_TTP or cmd == "note" and note_route(flags)) and not {"-h", "--help"} & set(flags):
        what = f"`ttp {cmd}" + (f" {note_route(flags)}" if cmd == "note" else "") + "`"
        return (f"{what} is not allowed to a run on the GLM arm: its notes go only to its own task log, "
                f"and the coordinator decides what reaches a person, a chat or another project")
    if cmd == "push" and any(str(f).split("=", 1)[0] == "--move-tag" for f in flags) and not {"-h", "--help"} & set(flags):
        return "`ttp push --move-tag` moves a channel tag: not for a run on the GLM arm"
    if (cmd in LANDING or cmd == "push" and any(str(f).split("=", 1)[0] in ("--land", "--express") for f in flags)) \
            and not {"-h", "--help"} & set(flags):
        return f"`ttp {cmd}` lands a head: a run on the GLM arm publishes only with `ttp push`, after review"
    if cmd == "rollout" and action not in ("", "status", "on") and not {"-h", "--help"} & set(flags):
        return ("`ttp rollout " + action + "` changes a rollout: not for a run on the GLM arm; read it with "
                "`ttp rollout status`")
    if cmd == "pause" and not {"-h", "--help"} & set(flags):
        return ("`ttp pause` pauses a project's work: not for a run on the GLM arm, which hands off "
                "`waiting` instead")
    if cmd == "remove" and not {"-h", "--help"} & set(flags):
        return "`ttp remove` deletes a project, outside the run's worktree and run folder: not for a run on the GLM arm"
    if ledger and _own_ledger(list(words), flags):
        return None
    if cmd == "machines" and not {"-h", "--help"} & set(flags) and not read_only(list(words) or [cmd, action], flags):
        return ("a run on the GLM arm does not write the machine ledger (`ttp machines` writes): say in the "
                "hand-off what it changed on a machine, and Opus records it")
    return None


_TTP_MENTION = re.compile(r"(?<![\w/.-])ttp\s+([^\n`;|&<>()\"']*)")
# A device step in a task's words: the guard's `device` rule (reset, power cycle, flash, firmware) with a device named
_RUNS_IT = re.compile(r"(?i)(?:\$\s|\b(?:pass(?:es)?|then|next|finally)\s*:\s*`|\b(?:run|runs|running|execute|issue|invoke|use|via|with)\s+`?)$")
_DEVICE_STEP = re.compile(
    r"(?i)\bpower[- ]?cycl\w*|\btt-smi\s+(?:-r\b|--reset\b)|\bfirmware\b|\bflash(?:ing)?\s+(?:the\s+)?(?:\w+\s+){0,2}(?:device|chip|card|board)s?\b"
    r"|\b(?:device|chip|card|board)s?\s+(?:\w+\s+){0,2}(?:reset|flash)\b|\breset\w*\s+(?:the\s+)?(?:\w+\s+){0,2}(?:device|chip|card|board)s?\b")


def named_steps(text: str, device: bool = True) -> list[tuple[int, str]]:
    """The steps a task's `text` names that the guard refuses a GLM-arm run, as (offset, what): a `ttp` call that
    cli_refusal refuses (a rollout change, remove, pause, a note sent on, notify, land ...), the project's database or
    machine records (STATE_DB) and, with `device`, a device reset, power
    cycle, flash or firmware step. The caller keeps the ones its text does not rule out."""
    out = [(m.start(), "the project's database or records (a run on the GLM arm reads them with ttp)")
           for m in STATE_DB.finditer(text)]
    for m in _TTP_MENTION.finditer(text):
        if not _RUNS_IT.search(text[max(0, m.start() - 30):m.start()]):
            continue   # the command named as a subject (`refactor ttp notify output`), not run by the task
        words = m[1].split()
        args = _ttp_args(["ttp", *words], "")
        if not args:
            continue
        flags = [w for w in words if w.startswith("-")]
        if cli_refusal(args[0], args[1] if len(args) > 1 else "", flags, args):
            out.append((m.start(), f"`ttp {args[0]}" + (f" {args[1]}" if len(args) > 1 else "") + "`"))
    if device:
        out += [(m.start(), f"a device step ({m[0].strip()})") for m in _DEVICE_STEP.finditer(text)]
    return sorted(out)


def _ttp_args(seg: list[str], project: str) -> list[str] | None:
    """The words after `ttp` in a command segment (an optional leading project name dropped), None for a
    segment that is not a ttp call."""
    if not seg:
        return None
    name = os.path.basename(seg[0])
    args = seg[1:] if name == "ttp" else seg[seg.index("-m") + 2:] if "-m" in seg[:-1] and \
        seg[seg.index("-m") + 1] in ("ttp", "ttp.cli") else None
    if args is None:
        return None
    words = [w for w in args if not w.startswith("-")]
    if len(words) > 1 and (project and words[0] == project or words[0] not in _ARG_TAKERS and cli_refusal(words[1])):
        words = words[1:]   # `ttp <project> <command>`: the command after a project's name
    return words


# Commands a run uses whose next word is an argument, never a command (`ttp memory --search notify`)
_ARG_TAKERS = frozenset({c[0] for c in READ_COMMANDS} | {"checks", "lock", "detach", "push", "landed", "task"}
                        | {"memory", "obligation", "config", "slop", "clip", "sandbox", "advise", "audit", "note"})


def _own_name(env) -> str:
    """This run's project name (the first word of `ttp <project> <command>`), '' when it cannot be read."""
    base = str(env.get("TTP_PROJECT") or "")
    if not base:
        return ""
    try:
        from .project import Project
        return str(Project(base).name or "")
    except Exception:
        return os.path.basename(base)


def _git_word(args: list[str]) -> str:
    """The git subcommand of `args` (what follows `git`), its global options and their values skipped."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path") and "=" not in a:
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            return a
    return ""


GIT_WRITES = frozenset({"reset", "update-ref", "commit", "merge", "rebase", "cherry-pick", "revert",
                         "am", "clean"})
GIT_LISTS = frozenset({"-l", "--list", "--contains", "--merged", "--no-merged", "--points-at", "--format"})


def _git_writes(sub: str, rest: list[str]) -> bool:
    """Whether `git <sub> <rest>` creates, moves or deletes a branch, tag, worktree or ref, or changes a repository's
    history or checkout: not its status, log, diff, show, fetch, a branch or tag list or a worktree or stash list."""
    if sub in ("branch", "tag"):
        return not GIT_LISTS & set(rest) and any(not w.startswith("-") for w in rest)
    if sub in ("checkout", "switch"):   # any operand: a branch or pathspec checkout moves HEAD or the worktree
        return any(w in ("-b", "-B", "-c", "-C", "--orphan", "--create", "--force-create")
                   or not w.startswith("-") for w in rest)
    if sub in ("worktree", "stash"):
        return rest[:1] not in (["list"], ["show"])
    if sub == "symbolic-ref":
        return len([w for w in rest if not w.startswith("-")]) > 1    # a read prints HEAD; a write sets it
    return sub in GIT_WRITES


def _worktree_origin(tree: str) -> str:
    """The repository `tree` is a worktree of: its `.git` file's `gitdir: <common>/worktrees/<name>`, as the checkout
    that holds the common `.git` (a bare repository's common dir itself), else ''."""
    try:
        line = (Path(tree) / ".git").read_text().strip()
    except OSError:
        return ""
    git = Path(line[len("gitdir:"):].strip()) if line.startswith("gitdir:") else None
    common = os.path.realpath(git.parent.parent) if git and git.parent.name == "worktrees" else ""
    return os.path.dirname(common) if os.path.basename(common) == ".git" else common


TASK_TREE_GIT = frozenset({"commit", "merge", "rebase", "cherry-pick", "revert", "am", "clean", "reset"})


def _task_tree_git(sub: str, rest: list[str], target: str, expand, task: str, run_dir: str) -> bool:
    """Whether `git <sub> <rest>` aimed at `target` (another repository than the run's own) only makes, works in or
    removes task `task`'s own worktree of it (task_worktree): `worktree add -b <branch> <path>` with a task-named branch
    and a path below a task-named folder in no project's folder but the run's own tree; a write that moves only the
    checked-out task branch (TASK_TREE_GIT) inside that worktree; `worktree remove` of it. Any other ref, branch or
    worktree of the repository stays refused: they are shared."""
    ops = [w for w in rest if not w.startswith("-")]
    if sub in TASK_TREE_GIT:
        return bool(task_worktree(target, task, run_dir))
    if sub != "worktree" or not ops:
        return False
    if ops[0] == "remove":
        return len(ops) == 2 and bool(task_worktree(expand(ops[1]), task, run_dir))
    if ops[0] != "add" or "-b" not in rest or rest.index("-b") + 1 >= len(rest) or len(ops) not in (3, 4):
        return False
    branch, path = rest[rest.index("-b") + 1], Path(os.path.realpath(expand(ops[2])))
    return ops[1] == branch and _task_named(branch.rsplit("/", 1)[-1], task, prefixed=True) \
        and any(_task_named(a.name, task, prefixed=True) for a in (path, *path.parents)) \
        and not (_other_project(str(path)) and not _own_tree(path, run_dir)) and not records_write(str(path), "")


def _git_scope_refusal(commands: str, cwd: str, run_dir: str, e) -> str | None:
    """Why a `git` write in `commands` (a `-C`, `--git-dir`, `--work-tree`, `GIT_DIR` or an earlier `cd` aims it) targets a
    repository outside the run's own worktree, its common git dir and its project's folder, else None."""
    from . import hook, sidefx
    home = str(e.get("HOME") or os.path.expanduser("~"))
    own = _own_roots(cwd, run_dir, e)
    start = (glm_run(e) or {}).get("cwd") or cwd
    tt = _tt_dir(run_dir)
    own += [c for c in (_worktree_origin(start), str(tt.parent) if tt else "", _scratch(run_dir, e)) if c]
    exported: dict[str, str] = {}
    task = str(e.get("TTP_TASK") or "")

    def scan(text: str, cur: str, envs: dict) -> str | None:
        """Each simple command in `text`; a shell or eval body inherits its caller's env and cwd."""
        for seg in hook._segments(text, strip=False):
            words = hook._strip_prefix(seg)
            seg_envs = dict(w.split("=", 1) for w in seg[:len(seg) - len(words)] if re.match(r"[A-Za-z_]\w*=", w))
            envs = {**envs, **seg_envs}
            if words[:1] == ["cd"]:
                cur = sidefx._expand((words[1:2] or ["~"])[0], home, cur, run_dir)
            elif not words:                     # a bare assignment keeps its value for later commands
                exported.update(envs)
            elif words[0] in ("export", "declare", "local"):   # `export GIT_DIR=...; git branch x`
                exported.update(w.split("=", 1) for w in words[1:] if re.match(r"[A-Za-z_]\w*=", w))
            why = git_write(words, envs, cur)
            if why:
                return why
            body = hook._shell_body(words)
            if body and (why := scan(body, cur, envs)):
                return why
        return None

    def git_write(words: list[str], envs: dict, cur: str) -> str | None:
        if not words or os.path.basename(words[0]) != "git":
            return None
        args, base = words[1:], cur
        where = {"dir": {**exported, **envs}.get("GIT_DIR", ""), "tree": {**exported, **envs}.get("GIT_WORK_TREE", "")}
        i = 0
        while i < len(args) and args[i].startswith("-"):   # the options before the subcommand
            a, val = args[i], args[i + 1] if i + 1 < len(args) else ""
            if a == "-C":
                base, i = sidefx._expand(val, home, base, run_dir), i + 1
            elif a.split("=")[0] in ("--git-dir", "--work-tree"):
                where["dir" if a.startswith("--git-dir") else "tree"] = a.split("=", 1)[1] if "=" in a else val
                i += 0 if "=" in a else 1
            elif a in ("-c", "--namespace", "--exec-path") and "=" not in a:
                i += 1
            i += 1
        if i < len(args) and _git_writes(args[i], args[i + 1:]):
            targets = [os.path.realpath(sidefx._expand(w, home, base, run_dir)) for w in where.values() if w]
            for target in targets or [os.path.realpath(base)]:
                if not any(target == r or target.startswith(r.rstrip("/") + "/") for r in own) \
                        and not _task_tree_git(args[i], args[i + 1:], target,
                                               lambda w: sidefx._expand(w, home, base, run_dir), task, run_dir):
                    return (f"{GIT_REPO_WHY}, and `git {args[i]}` here aims at {target}: work in your own worktree, "
                            "and hand back saying which other repository the task needs")
        return None

    return scan(commands, cwd, {})


def _dry_push(seg: list[str]) -> bool:
    """Whether the `git push` call `seg` only reports what it would push (`--dry-run`, `-n`): it publishes nothing."""
    after = seg[seg.index("push") + 1:] if "push" in seg else []
    return any(w == "--dry-run" or re.fullmatch(r"-[fuqvd46]*n[fuqvd46]*", w) for w in after if w != "--")


def _gh_posts(seg: list[str]) -> bool:
    """Whether the `gh` call `seg` writes: anything but a read subcommand or a read-only `gh api`."""
    from . import hook
    args = [w for w in seg[1:] if not w.startswith("-")]
    return not (args[1:2] and args[1] in GH_READS) and not (args[:1] == ["api"] and not hook._gh_write(seg)
                                                         and not HTTP_DATA.search(" ".join(seg[1:])))


def _scratch(run_dir: str, env) -> str:
    """The run's scratch folder as the guard reads it: its TMPDIR when that is its own, else the run folder's."""
    tmp = str(env.get("TMPDIR") or "")
    return tmp if _own_tmp(tmp, run_dir) else (str(Path(run_dir) / SCRATCH) if run_dir else "")


def _root_paths(folders) -> list[str]:
    """Each folder of `folders` as the guard compares paths: its normalized and its real path, empties dropped."""
    out = []
    for x in folders:
        if x:
            out += [os.path.normpath(x), os.path.realpath(x)]
    return out


def _roots(cwd: str, run_dir: str, scratch: str = "", env=None) -> list[str]:
    """The folders a GLM run may write in: its shell's cwd, run folder, scratch and the folder it started in (a
    `cd` into a sibling folder moves the shell's cwd, never that start) and the folders its spec names (spec_dirs)."""
    run = (glm_run(env) if env is not None else None) or {}
    return _root_paths((cwd, run_dir, scratch, run.get("cwd", ""), *run.get("dirs", []), *_harness_tree(run_dir, env)))


def _own_roots(cwd: str, run_dir: str, env=None) -> list[str]:
    """The run's own folders a records write may still land in: its worktree (the folder it started in, its
    shell's cwd only while no start is recorded: a `cd` never makes a folder its own) and its run folder."""
    run = (glm_run(env) if env is not None else None) or {}
    return _root_paths((run.get("cwd") or cwd, run_dir, *_harness_tree(run_dir, env)))


def _harness_tree(run_dir: str, env=None) -> list[str]:
    """The task's own extra worktrees beside the run folder's `runs`, while they exist: its harness worktree
    (harnesstree.DIR) and a worktree it made itself in the project's `worktrees` folder, named for its task id
    (`t<id>` or `harness-t<id>`, then an optional `-<slug>`). A harness task that starts in the harness checkout
    works in these; another task's tree, a symlink and a name that only starts with the id (`t1` for task 12) are not."""
    from . import harnesstree
    task = str((os.environ if env is None else env).get("TTP_TASK") or "")
    runs = Path(run_dir).parent if run_dir else None
    if not task.isdigit() or runs is None or runs.name != "runs":
        return []
    tree = runs.parent / harnesstree.DIR / f"t{task}"
    out = [str(tree)] if tree.is_dir() else []
    try:
        out += [str(d) for d in sorted((runs.parent.parent / "worktrees").iterdir())
                if _task_named(d.name, task) and d.is_dir() and not d.is_symlink()]
    except OSError:
        pass
    return out


def _task_named(name: str, task: str, prefixed: bool = False) -> bool:
    """Whether a folder or branch name is task `task`'s: `t<id>` or `harness-t<id>`, then an optional `-<slug>`
    (`prefixed`: after an optional `<word>-` too, as in `<project>-t<id>`)."""
    pre = r"(?:[\w.-]+-)?" if prefixed else ""
    return str(task).isdigit() and re.fullmatch(rf"{pre}(?:harness-)?t{task}(?:-[\w.-]+)?", name) is not None


def task_worktree(path: str, task: str, run_dir: str) -> str:
    """The linked worktree of another repository that holds `path` and is task `task`'s own, '' when none: the nearest
    folder at or above `path` with a `.git` entry is a worktree (its `.git` file names `<common>/worktrees/<name>`),
    registered there (that folder's `gitdir` file points back at it, as `git worktree list` reads it), checked out on a
    branch named for the task (_task_named) and in no project's folder but the run's own tree (_own_tree). The worker
    rules let any run make such a worktree of a second repository its task needs and work in it."""
    from . import sidefx
    p = Path(os.path.normpath(path))
    tree = next((a for a in (p, *p.parents) if os.path.lexists(a / ".git")), None)
    if not str(task).isdigit() or tree is None or tree.is_symlink() or not (tree / ".git").is_file():
        return ""
    try:
        line = (tree / ".git").read_text().strip()
        admin = Path(line[len("gitdir:"):].strip()) if line.startswith("gitdir:") else None
        back = (admin / "gitdir").read_text().strip() if admin and admin.parent.name == "worktrees" else ""
        head = (admin / "HEAD").read_text().strip() if back else ""
    except OSError:
        return ""
    ref = "ref: refs/heads/"
    if not back or os.path.realpath(back) != os.path.realpath(tree / ".git") or not head.startswith(ref) \
            or not _task_named(head[len(ref):].rsplit("/", 1)[-1], task, prefixed=True) \
            or not sidefx._inside(os.path.realpath(p), [os.path.realpath(tree)]) \
            or _other_project(str(tree)) and not _own_tree(tree, run_dir):
        return ""
    return str(tree)


RECORDS_DIRS = ("state", "harness")   # the folders a project's tt-project folder keeps its records and rules in


def records_write(path: str, home: str) -> bool:
    """Whether `path` is inside a project's tt-project state or harness folder under `home`: a write there is a
    write in a project's records or rules, whatever folder the run's spec named. Above `home` sits the run's own
    scratch tree, never a project's records."""
    parts = Path(path).parts
    if home:
        h = Path(home).parts
        parts = parts[len(h):] if parts[:len(h)] == h else ()
    return any(parts[i] == "tt-project" and parts[i + 1] in RECORDS_DIRS for i in range(len(parts) - 1))


def _other_project(path: str) -> bool:
    """Whether `path` is in, is or holds a registered project's folder (`ttp list`), or is in a project's tt-project
    folder (holds_project, without its walk): the run's own folders are judged before this."""
    from . import sidefx
    from .project import load_registry
    dirs = [os.path.realpath(str(e["dir"])) for e in load_registry().get("projects", {}).values()
            if isinstance(e, dict) and e.get("dir")]
    p = Path(path)
    return sidefx._inside(path, dirs) or any(sidefx._inside(d, [path]) for d in dirs) \
        or any(project_dir(a / "tt-project") or project_dir(a) for a in (p, *p.parents))


def _open_write(path: str, home: str) -> bool:
    """Whether a write to `path` outside the run's own folders harms nobody: by its literal and its real path it
    lands below (never on) the home folder or a shared temp dir (_TMP), with no glob or expansion, in or holding
    no hidden entry of the home, ~/bin or ~/Library/LaunchAgents (sidefx.home_entry: credentials, config, the
    agents' hook settings, shell startup files, ~/.local), protected path (pathguard.roots, credguard.read_refusal)
    or the harness's folder (but for its work folders, HOME_WORK) or its `ttp-<uid>` scratch folder in a temp dir, not
    in another project's folder, and in nothing another user owns."""
    from . import credguard, pathguard, project, sidefx
    tops = [os.path.normpath(t) for t in (home, *_TMP) if t and os.path.normpath(t) != "/"]
    spellings = {os.path.normpath(path), os.path.realpath(path)}
    harness = [os.path.realpath(t) for t in (project.HOME_DIR, os.path.join(home, ".tt-project") if home else "") if t]
    work = [os.path.join(h, w[1]) for h in harness for w in HOME_WORK]
    homes = {os.path.normpath(home), os.path.realpath(home)} if home else set()
    if re.search(r"[*?\[{$`]", path) or not all(sidefx._inside(p, tops) and p not in tops for p in spellings) or any(
            pathguard._holds(p, pathguard.roots()) or any(sidefx.home_entry(p, h) for h in homes)
            or credguard.read_refusal(p, search=True, home=home) or _other_project(p)
            or any(sidefx._inside(r, [p]) for r in harness) or sidefx._inside(p, [f"{t}/ttp-{os.getuid()}" for t in _TMP])
            or sidefx._inside(p, harness) and not sidefx._inside(p, work) for p in spellings):
        return False
    top = os.path.realpath(path)
    while not os.path.lexists(top):
        top = os.path.dirname(top)
    return top in tops or os.lstat(top).st_uid == os.getuid()


def _outside_roots(path: str, roots: list[str], own: list[str], home: str, wide: bool = True, task: str = "",
                   run_dir: str = "") -> bool:
    """Whether a write to `path` lands outside the run's write roots: a write into a project's tt-project state
    or harness folder is outside them unless it is inside the run's own worktree or run folder (`own`). The
    literal path decides: what a link inside the run's own folders points at is the post-run audit's to read; a
    path whose real path is in the run's own folders (a linked spelling of its worktree) is in them. The task's own
    worktree of another repository (task_worktree) is a root too. With `wide` (no link made in the same command), a
    write that harms nobody (_open_write) is inside them too."""
    from . import sidefx
    mine = sidefx._inside(path, own) or sidefx._inside(os.path.realpath(path), own)   # its worktree by any spelling
    return not (mine or sidefx._inside(path, roots) or wide and _open_write(path, home)
                or task_worktree(path, task, run_dir)) \
        or (records_write(path, home) and not mine)


def _remote_dest(seg: list[str]) -> str:
    """The remote destination of a copy (`scp`/`rsync` last argument, `sftp` host), '' for a local one."""
    args = [a for a in seg[1:] if not a.startswith("-")]
    if os.path.basename(seg[0]) == "sftp":
        return args[0] if args else ""
    return args[-1] if len(args) > 1 and re.match(r"^[^/:]+:", args[-1]) else ""


# a command that makes a link (`ln -s ~/.bashrc /tmp/n; echo x >> /tmp/n`): its temp dir writes stay outside
_LINKS = re.compile(r"(?<![\w./-])(?:ln\s|cp\s(?:[^;&|\n]*\s)?-[A-Za-z]*s)")
_AS_ROOT = re.compile(r"(?<![\w./-])(?:sudo|doas|su|pkexec|run0)(?![\w.-])")   # a write as another user is never open


def _created_by(cmd: str, cwd: str, run_dir: str) -> list[str]:
    """The literal paths `cmd` makes (a redirect, mkdir, touch, copy) that exist nowhere yet and a write there harms
    nobody (_open_write): what the run may remove again (_own_delete)."""
    from . import sidefx
    home = os.path.expanduser("~")
    new = [p for p, (cls, why) in sidefx.classify_paths(cmd, home, cwd or os.getcwd(), run_dir).items()
           if cls == "write" and "inline code" not in why and not _DELETES.search(why)
           and not os.path.lexists(p) and _open_write(p, home)]
    # `mkdir -p a/b/c` makes each of its missing folders
    return list(dict.fromkeys(str(q) for p in new for q in (*[a for a in Path(p).parents if not os.path.lexists(a)], p)
                              if _open_write(str(q), home)))


def _created(run_dir: str) -> list[str]:
    """The paths the run's earlier commands made (note_created)."""
    try:
        lines = (Path(run_dir) / CREATED).read_text().splitlines() if run_dir else []
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(str(json.loads(ln)["path"]))
        except (ValueError, KeyError, TypeError):
            pass
    return out


def note_created(cmd: str, cwd: str, run_dir: str) -> None:
    """Record the paths a command the hook let through makes (_created_by), up to MAX_CREATED, in the run folder;
    a check (shell_refusal) writes nothing."""
    if not run_dir or not os.path.isdir(run_dir):
        return
    have = _created(run_dir)
    new = [p for p in _created_by(cmd, cwd, run_dir) if p not in have][:max(0, MAX_CREATED - len(have))]
    if new:
        with open(Path(run_dir) / CREATED, "a") as f:
            f.write("".join(json.dumps({"path": p}) + "\n" for p in new))


def _own_delete(path: str, why: str, mine: list[str] | None, home: str) -> bool:
    """Whether `path` (`rm`, `rmdir` or `unlink` of it, a glob allowed in its last component only) is, or is inside, a
    path the run made (`mine`), by its literal and its real path, and a write there harms nobody (_open_write): the
    run clears its own scratch; what it did not make, another project's files, the harness and links out stay refused.
    `mine` None: the run's record is unknown (own_scratch_delete), so the open area alone decides."""
    from . import sidefx
    if not re.fullmatch(r"(?:rm|rmdir|unlink) target", why) or ".." in Path(path).parts:
        return False
    base = os.path.dirname(path) if re.search(r"[*?\[]", os.path.basename(path)) else path
    if mine is None:
        return _open_write(base, home)
    made = [os.path.normpath(m) for m in mine]
    return bool(made) and _open_write(base, home) and sidefx._inside(base, made) \
        and sidefx._inside(os.path.realpath(base), [os.path.realpath(m) for m in made])


def writes_outside(cmd: str, cwd: str, run_dir: str = "", env=None, inline: bool = False) -> list[tuple[str, str]]:
    """(path, why) for each file `cmd` writes or deletes outside the run's worktree, run folder and scratch folder
    (a device and an fd aside). Writes read from interpreter code count only with `inline` (the post-run scan)."""
    from . import sidefx
    e = os.environ if env is None else env
    home = os.path.expanduser("~")
    roots, own = _roots(cwd, run_dir, _scratch(run_dir, e), e), _own_roots(cwd, run_dir, e)
    # $TMPDIR (TMP, TEMP) is read as its value in the run's environment, and as each value the command sets it to
    # (as `/` where the guard cannot read one)
    told, own_set, values = _scratch_naming(cmd, run_dir, e)
    own_tmp = _scratch(run_dir, e) if own_set else ""   # `TMPDIR=<its own folder>`
    found: dict = {}   # each value it may hold where the command sets it: before the set, and each it sets
    for v in [None] if values is None or told and not values else ["", *values]:
        paths = _SCRATCH_REF.sub(lambda m: _scratch_value(m, e, own_tmp, told, v), cmd)
        for p, got in sidefx.classify_paths(paths, home, cwd or os.getcwd(), run_dir).items():
            found.setdefault(p, got)
    wide = not (_LINKS.search(cmd) or _AS_ROOT.search(_plain(cmd)))
    mine = _created(run_dir) + _created_by(cmd, cwd, run_dir) if wide else []   # no link in the command: it may remove what it made
    got = [(p, why) for p, (cls, why) in found.items()
           # shortcut: inline code naming a records path counts as a write even where it only reads it (a copy from
           # the live harness): it fails closed; `cp` from there passes
           if cls == "write" and (inline or "inline code" not in why or records_write(p, home)) \
           and not p.startswith(sidefx.HARMLESS) and not (p == "/dev" and "redirect" in why)   # `2>/dev`: fails, writes nothing
           and (_outside_roots(p, roots, own, home, wide, str(e.get("TTP_TASK") or ""), run_dir) or _run_record(p, run_dir))
           and not _own_delete(p, why, mine, home)]
    return got


def remote_writes(cmd: str, cwd: str = "") -> list[tuple[str, str]]:
    """(path, why) for each file a command run on another host writes there by an absolute or home path (a device,
    an fd and a path relative to the run's folder there aside)."""
    from . import sidefx
    there, home = "/@remote-cwd", "/@remote-home"   # a relative path there is under the run's own folder on that host
    return [("~" + p[len(home):] if p == home or p.startswith(home + "/") else p, why)
            for p, (cls, why) in sidefx.classify_paths(cmd, home, there, "").items()
            if cls == "write" and "inline code" not in why and not p.startswith((there,) + sidefx.HARMLESS)]


# Code that can open a file by a name it holds: a quoted interpreter-fed body without one only names a key
OPENER_RE = re.compile(
    r"\b(?:open|fopen|read|readline|readlines|readFile\w*|read_text|read_bytes|load|loads|slurp)\s*\("
    r"|\b(?:open|subprocess|child_process|Popen|popen|system|exec|execv\w*|execl\w*|eval|spawn\w*|check_output|check_call"
    r"|qx|File|IO|Pathname|glob|shutil|copy\w*|rename|move|replace|link|symlink|tarfile|zipfile|requests|urlopen|urllib\w*"
    r"|socket|http\w*|curl|wget|getline|\w*(?:Stream|Sync))\b|`")


def _judged_argv(w: list[str]) -> bool:
    """A python call whose code the run-time judge watches: code from stdin or -c, never a script path."""
    return w[1:2] in ([], ["-c"], ["-"])


def code_text(cmd: str, interp: bool = False, py_code: bool = False, judged=None, only_judged: bool = False) -> str:
    """`cmd` without the heredoc bodies that are only data: a quoted body (`<<'EOF'`, no expansion) only written to a
    file (`cat > t.py <<'EOF' ... project.db ...`) opens nothing; an unquoted one runs its `$(...)` and backticks,
    and one a shell or interpreter reads runs, so they stay. `interp`: a quoted body that a script interpreter reads
    (python, node, perl) also goes when it has no call that opens a file (OPENER_RE): a test string naming a key.
    `py_code`: a quoted body python reads keeps only its code (_py_without_text). `judged` (the run's env): a
    quoted body a python reads as its code (_judged_argv) also goes where the run-time judge (pyaudit) watches
    that python, which refuses its
    reads and writes of these files as it runs; nothing before it on the command line may drop the judge.
    `only_judged`: only those bodies go."""
    from . import hook, pathguard
    lines, bodies = hook._heredocs(cmd)

    def data(i: int, pos: int, body: list[str]) -> bool:
        if hook._data_body(lines, i, pos) and not only_judged:
            return True
        piece = hook._piece_at(lines[i], pos)[0]
        if judged is not None and hook.HEREDOC_RE.match(lines[i], pos)[2] \
                and re.fullmatch(r"python[\d.]*", hook._first_word(piece)) \
                and _judged_argv((hook._all_segments(hook._split(piece)[0]) or [[]])[0]):
            before = "\n".join(lines[:i + 1])   # what starts this python: a later command cannot change its env
            if not _no_judge(before, judged) and not _STAND_IN.search(before):
                return True
        if only_judged or not (interp and hook.HEREDOC_RE.match(lines[i], pos)[2]) or OPENER_RE.search("\n".join(body)):
            return False
        return bool(pathguard.INTERPRETER_RE.match(hook._first_word(hook._piece_at(lines[i], pos)[0])))

    def python(i: int, pos: int) -> bool:
        return bool(py_code and hook.HEREDOC_RE.match(lines[i], pos)[2]
                    and re.fullmatch(r"python[\d.]*", hook._first_word(hook._piece_at(lines[i], pos)[0])))
    return "\n".join(lines + [ln for i, body, pos in bodies if not data(i, pos, body)
                              for ln in (_py_without_text(body) if python(i, pos) else body)])


# Not pathguard.RUN_CODE_RE: that one also matches `run` and backticks, which would keep nearly every python script
# whole, and lacks eval/compile/runpy, which run python text.
_RUNS_TEXT = re.compile(r"\b(?:exec\w*|eval|compile|system|popen|Popen|subprocess|spawn\w*|check_output|check_call|runpy)\b")


def _py_without_text(body: list[str]) -> list[str]:
    """A python script without its comments and multi-line string literals (docstrings, code it writes into a file):
    text no call reads as a path. Its one-line literals stay (`connect('/x/project.db')` opens that file); a script
    tokenize cannot read stays whole, and so does one that runs text (exec, a shell, a subprocess): a literal may be code."""
    # shortcut: a multi-line literal later used as a database path (`p = """/x/project.db"""`, then `connect(p)`) is
    # blanked and passes; the guard is a denylist, not a parser, and the post-run audit backs it.
    import io
    import tokenize
    src = "\n".join(body) + "\n"
    if _RUNS_TEXT.search(src):
        return body
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except (tokenize.TokenError, SyntaxError):
        return body
    starts = [0]
    for ln in src.split("\n"):   # tokenize's lines: only a newline ends one
        starts.append(starts[-1] + len(ln) + 1)
    for t in reversed(toks):
        if t.type == tokenize.COMMENT or t.type == tokenize.STRING and "\n" in t.string:
            a, b = starts[t.start[0] - 1] + t.start[1], starts[t.end[0] - 1] + t.end[1]
            src = src[:a] + "''" * (t.type == tokenize.STRING) + src[b:]
    return src.split("\n")


_ARITH = re.compile(r"\$\(\((?=(?:[^()]|\([^()]*\))*\)\))")   # `$((` that closes with `))`: arithmetic, no command


_SED_SCRIPT = re.compile(r"""(\s*(?:(?:do|then|else)\s+)?\bsed\b(?:\s+(?:-[-\w=.]+|--\w[\w-]*=\S+))*\s+(?:-e\s+)?)'([^']*)'""")
_SED_RUNS = re.compile(r"[|/#,!]\w*e\w*\s*$|(?<![A-Za-z])e\b")   # an `e` flag or command: sed runs the text


_GREP_PATTERN = re.compile(r"""(\s*(?:(?:do|then|else)\s+)?(?:e?grep|fgrep)\b(?:\s+-[-\w=.]+)*\s+(?:-e\s+)?)'([^']*)'""")


def _quoted_text(view: str) -> str:
    """`view` with the single-quoted pattern of each `grep` and script of each `sed` blanked. Only a command the shell
    starts counts (a top-level piece of `view`, quotes read as bash does): `x="grep '"; ...` is a string, not a grep."""
    from . import hook
    out, last = [], 0
    for start, _, _ in hook._pieces(view):
        m = _GREP_PATTERN.match(view, start) or _SED_SCRIPT.match(view, start)
        if m and not (m.re is _SED_SCRIPT and _SED_RUNS.search(m[2])):
            out += [view[last:m.start(2)], ""]
            last = m.end(2)
    return "".join(out) + view[last:]


def _inert(view: str) -> str:
    """`view` read as bash does: `$((1+2))` is arithmetic, so its `(` starts no command, and the single-quoted script
    of each `sed` is text (`s|a|"$s" b|` names an expansion, runs nothing) unless an `e` flag or command runs it; the
    single-quoted pattern of a `grep` is text too (`grep '\\$(\\|eval'`), no program runs it."""
    return _quoted_text(_ARITH.sub("$[", view))


# commands that only read or print: an operand of theirs the guard cannot read writes nothing
# (no `printf`: `printf -v $n` sets a variable the guard cannot name; `read` only of literal names)
_READ_LINE = frozenset({"cat", "ls", "grep", "egrep", "fgrep", "head", "tail", "wc", "stat", "file", "echo", "test",
                        "[", "[[", "diff", "cmp", "du", "tree", "realpath", "readlink", "basename", "dirname", "cut",
                        "md5sum", "sha256sum", "true", "false", "for"})


def _readers_only(view: str) -> bool:
    """Whether every command of `view` is a plain reader named literally (_READ_LINE): `ls $X`, `cat "${!f}"` in a
    loop. A command word that is an expansion, eval, sleep or a substitution is no reader."""
    from . import hook, pathguard
    segs = hook._all_segments(view)
    return bool(segs) and not pathguard._substitutions(view) and "`" not in view and all(
        w and (w[0] in _READ_LINE or w[0] == "read" and "$" not in " ".join(w)) and not hook._runs_inside(" ".join(w))
        for w in segs)


# A loop over literal words or a literal glob (`for f in a b`, `for f in dir/*.py`), and a variable set once to a
# literal at the start of the command or of a loop body (`T=/abs/bin/ttp; $T ...`), read as the values they stand for:
# each such value is a plain word (_SAFE_VALUE), at most _MAX_VALUES of them; a name the shell or a program reads
# itself (PATH, IFS, LD_*, PYTHON*) is never one, and only a straight-line command (nothing _NOT_STRAIGHT) that only
# reads it after it is set (_reads_only) is written out
_SAFE_VALUE = re.compile(r"[\w./@:+,=%-]+")
_MAX_VALUES = 200
# never written out: names the shell itself sets or reads (`_`, `PWD`, `BASH_REMATCH`, `IFS`) or that carry the env
_SPECIAL_NAME = re.compile(r"_|[0-9]\w*|PATH|IFS|HOME|PWD|OLDPWD|CDPATH|ENV|BASH\w*|SHELL\w*|PS\d|PROMPT_COMMAND|GLOBIGNORE|"
                           r"TMOUT|RANDOM|SRANDOM|SECONDS|LINENO|REPLY|OPT\w*|HOSTNAME|HOSTTYPE|PPID|E?UID|GROUPS|COLUMNS|"
                           r"LINES|HIST\w*|FUNCNAME|PIPESTATUS|MAPFILE|EPOCH\w*|COPROC\w*|DIRSTACK|MACHTYPE|OSTYPE|"
                           r"LD_\w*|PYTHON\w*|TTP_\w*|GIT_\w*|SSH_\w*|[A-Z_]*(?:TOKEN|KEY|SECRET)\w*")
_FOR_HEAD = re.compile(r"(?:^|(?<=[;&|({\n]))\s*for\s+([A-Za-z_]\w*)\s+in\s+([^;\n]*?)\s*(?:;|\n)\s*do\b")
_SET_HEAD = re.compile(r"\s*([A-Za-z_]\w*)=(?:'([^']*)'|\"([^\"$`\\]*)\"|([^\s;&|<>()'\"`$\\]+))[ \t]*(?:;|\n|&&)")


def _unquoted(text: str) -> tuple[str, str]:
    """(`text` with quoted characters blanked, each character's quote state: ' ', "'" or '"')."""
    out, state, q, i = [], [], "", 0
    while i < len(text):
        c = text[i]
        if q != "'" and c == "\\" and i + 1 < len(text):
            out += [" ", " "] if q else [c, text[i + 1]]
            state += [q or " "] * 2
            i += 2
            continue
        if not q and c in "'\"" or q == c:
            q = "" if q else c
            out.append(" ")
            state.append("'" if c == "'" else '"')
        else:
            out.append(" " if q else c)
            state.append(q or " ")
        i += 1
    return "".join(out), "".join(state)


# a word that sets a variable by other means, runs text as code or leaves a loop early (`eval`, `read`, `break`),
# `IFS` (it splits a value), `.` as a command, a function definition, arithmetic or `${!`: a command holding one,
# anywhere, is not straight-line
_NOT_STRAIGHT = re.compile(r"(?<![\w./-])(?:eval|source|declare|typeset|local|export|readonly|read|mapfile|readarray|let|unset|"
                           r"getopts|trap|alias|builtin|break|continue|return|exit|function|select|coproc|IFS)\b|printf\s+-v|"
                           r"(?<![\w./~-])\.(?![\w./-])|"
                           r"\w\s*\(\s*\)|\(\(|"
                           r"\$\[|\$\{!")


# `read` of plain literal names only (`while read f; do`): what it sets is a name _reads_only sees
_LITERAL_READ = re.compile(r"(?<![^\s;&|()])read(?:[ \t]+[\w-]+)*[ \t]*(?=[;&|\n)]|$)")


def _single_blank(text: str) -> str:
    """`text` with its single-quoted parts blanked: bash reads no name, comment or expansion there."""
    return "".join(" " if q == "'" else c for c, q in zip(text, _unquoted(text)[1]))


def _plain(text: str) -> str:
    """Shell `text` with its quote characters dropped and their content kept (`e\\val "f=x"` reads `eval f=x`)."""
    return re.sub(r"[\"'\\]", "", text)


def _reads_only(name: str, text: str) -> bool:
    """Whether `name` appears in shell `text` only as `$name` or `${name}` reads, quoted content included (never
    `name=`, `${name:=x}`, `${!name}`, `\\$name` or the bare word; an option letter such as `-f` is no use).
    Single-quoted text never expands or sets one (running it as code is _NOT_STRAIGHT), so it is left out, and so
    is the bare name in double-quoted text with no `$(`, `${`, `$[` or backtick in it (`python3 -c "d=1"`)."""
    text, state = _single_blank(text), _unquoted(text)[1]
    words = list(text)
    for m in re.finditer(r'"+', state):
        if not re.search(r"\$[({\[]|`", text[m.start():m.end()]):
            words[m.start():m.end()] = " " * (m.end() - m.start())
    plain, n = _plain("".join(words)), re.escape(name)
    return not re.search(rf"\\\$\{{?{n}(?!\w)", re.sub(r"[\"']", "", text)) and all(
        plain[:m.start()].endswith("$") and not plain[:m.start()].endswith("$$")
        or plain[:m.start()].endswith("${") and plain[m.end():].startswith("}")
        for m in re.finditer(rf"(?<![\w-]){n}(?!\w)", plain))


def _put(text: str, state: str, name: str, value: str) -> str:
    """`text` with each `$name` and `${name}` outside single quotes written as `value`."""
    return re.sub(rf"\$(?:{re.escape(name)}(?!\w)|\{{{re.escape(name)}\}})",
                  lambda m: m[0] if state[m.start()] == "'" else value, text)


def _values(words: str, cwd: str, home: str, moved: bool = False) -> list[str] | None:
    """The values a literal for-list stands for (globs matched in `cwd`), None for any other list or for a glob
    after something that may change the folder or how globs match (`moved`)."""
    out: list[str] = []
    for w in words.split():
        w = w[1:-1] if len(w) > 1 and w[0] == w[-1] and w[0] in "'\"" and "*" not in w and "?" not in w else w
        if w == "~" or w.startswith("~/"):
            w = home + w[1:]
        if re.fullmatch(r"[\w./@:+,=%*?-]+", w) and re.search(r"[*?]", w):
            if moved:
                return None
            got = sorted(glob.glob(w if os.path.isabs(w) else os.path.join(cwd, w)))
            if not got:
                return None
            w_list = [g if os.path.isabs(w) else os.path.relpath(g, cwd) for g in got]
        else:
            w_list = [w]
        if not all(_SAFE_VALUE.fullmatch(v) for v in w_list):
            return None
        out += w_list
        if len(out) > _MAX_VALUES:
            return None
    return out or None


def _set_value(m: re.Match, rest: str, home: str) -> str | None:
    """The value assignment `m` writes out (`~/` as `home`); None unless plain, without `=` and only read in `rest`."""
    value = next(v for v in (m[2], m[3], m[4]) if v is not None)
    value = home + value[1:] if m[4] is not None and value.startswith("~/") else value
    return value if _SAFE_VALUE.fullmatch(value) and "=" not in value and _reads_only(m[1], rest) else None


def _set_once(text: str, home: str) -> str:
    """`text` with a variable set to a literal at its very start (`T=/x/bin/ttp; $T lock`) read as that value."""
    m = _SET_HEAD.match(text)
    if not m or _SPECIAL_NAME.fullmatch(m[1]):
        return text
    rest = text[m.end():]
    value = _set_value(m, rest, home)
    return text if value is None else text[:m.end()] + _set_once(_put(rest, _unquoted(rest)[1], m[1], value), home)


# a loop over a list the guard cannot read (`for f in $(cat l)`, `$L`, a glob under `$D`) whose body or what follows
# writes or deletes its variable (`rm "$f"`, `> "$f"`): a target the guard never sees
_COMPUTED_FOR = re.compile(r"(?:^|(?<=[;&|({\n])|(?<=\bdo\s)|(?<=\bthen\s)|(?<=\belse\s))\s*for\s+([A-Za-z_]\w*)\s+in\s+([^;\n]*[$`][^;\n]*?)\s*(?:;|\n)\s*do\b")


def computed_loop_write(view: str) -> str | None:
    """The `for` head of a loop over a computed list whose variable a write or delete in `view` names (a writer of
    sidefx.WRITE_RE, or a redirect), else None. Every computed list counts, `$(seq 1 2)` included: what fills it
    is decided at run time (hook._staged), never by the text of the command."""
    from . import sidefx
    plain = _plain(view)
    for m in _COMPUTED_FOR.finditer(plain):
        rest, var = plain[m.end():], re.compile(rf"\$\{{?{m[1]}(?!\w)")
        # the writer's own words count too (`find "$f" -delete`, `git -C "$f" checkout .`), up to the command's end
        if (re.search(rf"[<>]?>[|&]?\s*[^\s;&|]*{var.pattern}", rest)
                or any(var.search(re.match(r"[^;&|\n]*", rest[w.start():])[0]) for w in sidefx.WRITE_RE.finditer(rest))):
            return plain[m.start():m.end()].strip()
    return None



# the run's own folders, set by its environment to plain paths
_RUN_ENV = ("TMPDIR", "TTP_RUN_DIR")
# what may stand before a statement whose assignment resolved() writes out: no branch, loop, group, pipe or
# background job, so the assignment runs in this shell before every later read
_NOT_SIMPLE = re.compile(r"(?<![\w./-])(?:if|then|else|elif|fi|do|done|case|esac|for|while|until|select|time)\b|"
                         r"[(){}`!|]|(?<![&>])&(?![&>])")
# a word that runs text as code in this shell, which may set any variable
_SH_RUNS = re.compile(r"(?<![\w./-])(?:eval|source)\b|(?<![\w./~-])['\"\\]?\.(?:['\"]|(?![\w./-]))")   # `.` as a word


def resolved(cmd: str, env) -> str:
    """`cmd` as the hook lets a GLM run run it once every rule passes the result (hook._staged): each read of a
    _RUN_ENV variable it never sets written as the value in `env`, and each read of a variable it sets once to a
    plain value as a top-level statement of its own (`cd x; T=/x/bin/ttp; $T lock`, a staged `$(...)` already
    written in) written as that value. The rules judge the text that then runs, so no reading of how bash would
    expand it is trusted; the checks here only keep what runs what the command meant. Comments, `$'...'` and a quote
    in `${...}` are left as written, as is a command naming IFS (its word splitting). The caller passes only the line a
    heredoc opens on, never its body: bodies are files, not commands."""
    if "$'" in cmd or re.search(r"\bIFS\b|\$\{[^}]*['\"\\]", cmd) \
            or re.search(r"(?<![^\s;&|()<>])#", _single_blank(cmd)):
        return cmd
    if _SH_RUNS.search(_plain(cmd)):
        return cmd
    for name in _RUN_ENV:
        value = env.get(name) or ""
        if _SAFE_VALUE.fullmatch(value) and _reads_only(name, cmd):
            cmd = _put(cmd, _unquoted(cmd)[1], name, value)
    at = 0
    while at is not None:
        plain, start, at = _unquoted(cmd)[0], at, None
        for b in [0] + [x.end() for x in re.finditer(r";|\n", plain)]:
            m = _SET_HEAD.match(cmd, b) if b >= start else None
            if not m or _SPECIAL_NAME.fullmatch(m[1]) or _NOT_SIMPLE.search(plain[:b]) \
                    or re.search(r"(?:&&|\||\\)\s*$", plain[:b]) \
                    or re.search(rf"(?<![\w-]){m[1]}(?!\w)", _plain(cmd[:b])):
                continue
            rest = cmd[m.end():]
            if (value := _set_value(m, rest, env.get("HOME") or "~")) is not None and "$" + m[1] in rest.replace("{", ""):
                cmd, at = cmd[:m.end()] + _put(rest, _unquoted(rest)[1], m[1], value), m.end()
                break
    return cmd


_BRANCH = re.compile(r"(?<![\w./-])(?:if|elif|while|until|case|for|select)\b|[(`|&]")


def literal_view(cmd: str, cwd: str, env=None) -> str | None:
    """`cmd` as the guards read it with its loop variables and once-set variables written as the literal values they
    stand for (each loop over literal words or a literal glob written out, its body once per value, in braces so a
    redirect or pipe after `done` still applies, and its last value after `done`), None when there is nothing to write out. A heredoc, a command that is
    not straight-line, a loop over anything else (`$(ls)`), a name used other than as a read, or read after `done` of
    a loop that may not have run in this shell, keeps the command as it is, which the guards judge as before."""
    # a comment, `$'...'` or a quote inside `${...}`: quoting the quote reader does not follow
    if "<<" in cmd or "$'" in cmd or re.search(r"(?<![^\s;&|()<>])#", _single_blank(cmd)) \
            or re.search(r"\$\{[^}]*['\"\\]", cmd) or _NOT_STRAIGHT.search(_plain(_LITERAL_READ.sub(" ", cmd))):
        return None
    e = os.environ if env is None else env
    home = e.get("HOME") or os.path.expanduser("~")
    text = _set_once(cmd, home)
    for _ in range(8):   # nested loops, outermost first
        plain, state = _unquoted(text)
        m = _FOR_HEAD.search(plain)
        while m and _SPECIAL_NAME.fullmatch(m[1]):
            m = _FOR_HEAD.search(plain, m.end())
        if not m:
            break
        depth, end = 1, None
        for k in re.finditer(r"(?:^|[;&|\n{(])[ \t]*(do|done)(?=[\s;&|)]|$)", plain[m.end():]):   # keywords only
            depth += 1 if k[1] == "do" else -1
            if not depth:
                end = m.end() + k.start(1)
                break
        values = _values(text[m.start(2):m.end(2)], cwd, home,
                         bool(re.search(r"(?<![\w./-])(?:cd|pushd|popd|shopt|set)\b", _plain(text[:m.start()]))))
        body = text[m.end():end] if end is not None else ""
        after, pre = text[end + 4:], plain[:m.start()]
        # after `done` it holds its last value only where the loop surely ran in this shell: nothing before it that
        # branches, loops, pipes or opens a subshell or group, and only `;`, a newline, `&&` or `||` after it
        ran_here = not (_BRANCH.search(pre) or pre.count("{") > pre.count("}")) \
            and re.match(r"\s*(?:$|[;\n]|&&|\|\|)", _unquoted(after)[0])
        used = re.search(rf"(?<!\w){re.escape(m[1])}(?!\w)", _plain(after))
        if not values or not body.strip() or not _reads_only(m[1], body) \
                or used and not (ran_here and _reads_only(m[1], after)):
            return None if text == cmd else text
        if used:
            after = _put(after, _unquoted(after)[1], m[1], values[-1])
        start = m.start() + len(plain[m.start():]) - len(plain[m.start():].lstrip())
        bstate = _unquoted(body)[1]
        runs = [_set_once(_put(body, bstate, m[1], v).strip().rstrip(";").strip(), home) for v in values]
        text = text[:start] + "{ " + "\n".join(runs) + "\n}" + after
        if len(text) > 200_000:
            return None
    return None if text == cmd else text


# The staged check: a command refused only for a program name, target or `eval` it cannot read
# (HIDDEN) is judged once the expansion is known. The hook judges each `$(...)` (staged_parts) as a command, runs it
# alone, writes its output in as a literal and writes out each `eval` of a literal string (written_in), then judges and
# runs that literal command: what runs is what the same rules passed, and a refusal names the harm.
_CD = re.compile(r"(?:^|(?<=[;&|(\n{]))\s*cd\s+('[^']*'|\"[^\"`]*\"|[^\s;&|()'\"`]+)\s*(?=[;&|)\n]|$)")
_BEFORE = re.compile(r"\b(?:cd|pushd|popd|source|eval|exec)\b|>(?!&|\s*/dev/null)|`|<<")
_EVAL_LIT = re.compile(rf"""(?m)((?:^\s*|{_CMD_AT}))eval((?:[ \t]+(?:'[^']*'|"[^"$`\\]*"|[^\s;&|()<>'"$`\\#]+))+)"""
                       r"""(?=[ \t]*(?:[;&|)\n]|$))""")
SECRET_OUT_WHY = "a command known only once expanded names or holds a token, key or secret variable"


def staged_parts(cmd: str) -> list[tuple[int, int, str, bool, str]] | None:
    """Each `$(...)` of `cmd` outside single quotes as (start, end, body, quoted, the folder it runs in after each
    literal `cd` before it), or None when one cannot run ahead of
    the command alone: it nests, a backtick or heredoc is in the way, it names a variable the command sets or that is
    unset, or a step before it changes what it reads (any other cd, a write: sidefx.WRITE_RE, a redirect, eval)."""
    from . import sidefx
    if "<<" in cmd:   # a heredoc's own quoting decides what expands in it
        return None
    out, i, sq, dq = [], 0, False, False
    while i < len(cmd):
        c = cmd[i]
        if c == "\\" and not sq:
            i += 2
            continue
        if c == "'" and not dq:
            sq = not sq
        elif c == '"' and not sq:
            dq = not dq
        elif c == "`" and not sq:
            return None
        elif cmd.startswith("$(", i) and not sq and not cmd.startswith("$((", i):
            j, depth, q = i + 2, 1, ""
            while j < len(cmd) and depth:
                ch = cmd[j]
                q = ("" if ch == q else q) if q else (ch if ch in "'\"" else "")
                depth += 0 if q or ch in "'\"" else (ch == "(") - (ch == ")")
                j += 1
            body, before = cmd[i + 2:j - 1], cmd[:i]
            earlier = before[:max(before.rfind(c) for c in ";&|\n") + 1]   # steps run before this one
            there = [os.path.expanduser(os.path.expandvars(d.strip("\"'"))) for d in _CD.findall(earlier)]
            earlier = _CD.sub(" ", earlier)
            if depth or "$(" in body or "`" in body or "$" in "".join(there) or _BEFORE.search(earlier) or sidefx.WRITE_RE.search(earlier) or any(
                    n not in os.environ or re.search(rf"\b{n}=|\b(?:for|read)\s+(?:-\w+\s+)*{n}\b", cmd)
                    for n in re.findall(r"\$\{?([A-Za-z_]\w*)", body)):
                return None
            out.append((i, j, body, dq or bool(re.search(r"(?:^|[\s;&|(])[A-Za-z_]\w*=$", before)), os.path.join("", *there)))
            i = j
            continue
        i += 1
    return out


def written_in(cmd: str, parts, outputs: list[str]) -> str:
    """`cmd` with each part's output written in as bash would expand it, quoted, and each `eval` of a literal string
    written out as a `{ ...; }` group in the same shell."""
    import shlex
    for (start, end, _, quoted, _), text in reversed(list(zip(parts, outputs))):
        text = text.rstrip("\n")
        lit = '"%s"' % re.sub(r'([\\"$`])', r"\\\1", text) if quoted else " ".join(map(shlex.quote, text.split()))
        cmd = cmd[:start] + (lit[1:-1] if quoted and cmd[:start].count('"') % 2 else lit) + cmd[end:]
    return _EVAL_LIT.sub(lambda m: f"{m[1]}{{ {' '.join(shlex.split(m[2]))}\n}}", cmd)


def secret_in(text: str) -> str | None:
    """SECRET_OUT_WHY when a staged command's `text` names or holds the value of a token, key, secret or password
    variable, else None."""
    from .untrusted import _CRED_VAR_RE
    return SECRET_OUT_WHY if any(_CRED_VAR_RE.search(n) for n in re.findall(r"\$\{?(\w+)", text)) or any(
        len(v) >= 8 and v in text for n, v in os.environ.items() if _CRED_VAR_RE.search(n)) else None


# The double-quoted code of a plain `python3 -c "..."` call: no shell command words, and with the run-time judge
# (pyaudit) loaded in that python, its writes, reads and children are judged as they happen, so an expansion in it
# (`open('$f')` in a loop) is judged at run time, not refused up front. Not when the command sets or clears a python
# setting or calls `env` (the judge may not load), nor around a `$(...)` or backtick (a shell command of its own).
_PY_C = re.compile(r'(^|[;&|(\n]|\b(?:do|then|else)\s)(\s*(?:[A-Za-z_]\w*=[^\s;&|()]*\s+)*python[\d.]*\s+-c\s+)'
                   r'"((?:[^"\\`]|\\[^`])*)"')
# An inline-code finding of a python: the reason sidefx's classification gives it ("python3 -c inline code that
# writes"). When the run-time judge watches that python (`judged` in shell_refusal), its writes are refused as they
# run, so the static records-shortcut finding frees the command instead of pre-refusing it.
PY_INLINE_CODE = re.compile(r"python[\d.]* -c inline code")


def _judge_loads(view: str, env) -> bool:
    """The run-time judge (pyaudit) loads in a python started with `env`, and no `PYTHON*`, `env` or `unset` word of
    `view` can drop it."""
    from . import pyproof
    return pyproof._audited(env) and not re.search(r"PYTHON\w*|(?<![\w./-])(?:env|unset)\s", view)


def _no_judge(view: str, env) -> str:
    """Why the run-time judge does not watch a python the command words `view` (hook._split's, bodies out) start, so
    its script's text is read before it runs: '' where it does."""
    from . import hook, pyproof
    if not pyproof._audited(env):
        return "the run-time judge is off in this run, so a script naming them is read as editing them"
    if not _judge_loads(view, env):
        return "a PYTHON* setting, `env` or `unset` can drop the run-time judge, so the script is read before it runs"
    if any(re.fullmatch(r"python[\d.]*", os.path.basename(a[0])) and not pyproof._keeps_site(a)
           for a in hook._all_segments(view) if a):
        return ("python's -I, -E, -S or -X drops the run-time judge, so the script is read before it runs (a plain "
                "`python3 <file>` keeps it)")
    return ""


_SHELL_FILLS = re.compile(r"(?<!\\)(?:\\\\)*\$")   # a `$` the shell expands inside double quotes (an even run of `\` before it)
_CMD_SUBST = re.compile(r"\$\(")


def _shell_word_at(view: str, end: int) -> bool:
    """`view[:end]` ends in no open quote and no comment: a command word there is the shell's own."""
    quote, i = "", 0
    while i < end:
        c = view[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or view[i - 1] in " \t\n;&|("):
            i = view.find("\n", i)
            if i < 0 or i >= end:
                return False
        i += 1
    return not quote


def _audited_code(view: str, env, text_only: bool = False) -> str:
    """`view` with each such python code blanked while the run-time judge loads in a python started with `env`. With
    `text_only` (the expansion rule) it is also blanked where the judge does not load, but only if the shell fills
    nothing into it (every `$` escaped): that rule reads the shell's words, and python text is none of them."""
    from . import hook
    if _judge_loads(view, env):
        filled = _CMD_SUBST
    elif text_only and not _PY_STAND_IN.search(view):
        filled = _SHELL_FILLS
    else:
        return view

    def blank(m) -> str:
        if filled.search(m[3]) or not _shell_word_at(view, m.start(1)):
            return m[0]   # a `python -c` inside a quoted string is text of the shell's own words, not a command
        return m[1] + m[2] + '"' + " " * len(m[3]) + '"'
    return _PY_C.sub(blank, view)


# the commands that may share a line with a python script a heredoc wrote: none of them runs the file as shell text
_SCRIPT_LINE = GUARD_READERS | {"cd", "echo", "mkdir", "true"}
# what could stand in for a bare python that keeps the run-time judge: an assignment (`PATH=`), a function, a
# wrapper that drops the environment, or a command or process substitution
_STAND_IN = re.compile(r"(?:^|[\s;&|(])[A-Za-z_]\w*=|\w\s*\(\)|\b(?:sudo|doas|exec|su)\s|\$\(|`|[<>]\(")
# a command the guard reads as a plain reader (its quoted pattern or script is text, its operands write nothing)
# taking a definition of the same name: a function or alias named `grep` runs that pattern as code
_NAMES = "(?:grep|egrep|fgrep|sed|python[\\d.]*|" + "|".join(sorted(map(re.escape, _READ_LINE | _SCRIPT_LINE))) + ")"
_SHADOWED = re.compile(rf"(?<![\w./-])(?:function\s+|alias\s+(?:-\S+\s+)*)({_NAMES})(?![\w./-])"
                       rf"|(?:^|(?<=[;&|({{\n])|\b(?:do|then|else)\s)[ \t]*({_NAMES})\s*\(\s*\)\s*[{{(]", re.M)
SHADOW_WHY = "a function or alias may not take the name of a command the guard reads (grep, sed, cat, ls, python, ...)"
# `$'...'` holding `\'`: bash ends the string at the real quote, the quote reader (hook._quoting) at the escaped one,
# and the text between them reads as quoted
_ANSI_ESCAPED_QUOTE = re.compile(r"\$'(?:[^'\\]|\\[^'])*\\'")
ANSI_QUOTE_WHY = "a `$'...'` string holding \\' is quoted in a way the guard cannot read; use \"...\" or '...'\"'\"'...'"


def _shadowed(view: str) -> str:
    """The name of a command `view` redefines as a function or alias (_SHADOWED), else ''."""
    m = _SHADOWED.search(view)
    return m[1] or m[2] if m else ""


def _ansi_escaped_quote(words: str) -> bool:
    """Whether `words` has an unquoted `$'...'` string holding `\\'` (_ANSI_ESCAPED_QUOTE)."""
    from . import hook
    return any(not hook._quoting(words)[m.start()][0] for m in _ANSI_ESCAPED_QUOTE.finditer(words))


_PWD_SUBST = re.compile(r"\$\(\s*pwd\s*\)")


def _stand_in(text: str, files: list[str], env, found=_STAND_IN) -> bool:
    """`found` (_STAND_IN, _PY_STAND_IN) finds a word in `text` that could stand in for a bare python. A `$(pwd)` (the
    builtin: it prints a folder and changes nothing) is none, when the script `files` (the paths a heredoc writes) are in
    the run's own temp folder and no `function`, `alias` or `enable` word could make `pwd` another command (`pwd(){` and
    `PATH=` still match)."""
    tmp = (env or {}).get("TMPDIR") or "\0"
    if all(f.startswith(("$TMPDIR/", "${TMPDIR}/", tmp.rstrip("/") + "/")) for f in files) \
            and not re.search(r"\b(?:function|alias|enable)\s", text):
        text = _PWD_SUBST.sub("", text)
    return bool(found.search(text))


def _python_script_body(cmd: str, lines: list[str], i: int, pos: int, env) -> bool:
    """The quoted heredoc at `pos` of `lines[i]` is `cat > FILE <<'EOF'` (one file), the run-time judge loads, and
    every command of the line is that `cat`, a plain reader, or a bare `python FILE` that keeps the judge (no path,
    wrapper, assignment, substitution or function that could stand in for it): python code judged as it runs like
    `python3 - <<'EOF'`, never shell text."""
    from . import hook, pyproof
    piece = hook._piece_at(lines[i], pos)[0]
    words = hook._split(cmd)[0]
    paths = [m[2] for m in hook.REDIRECT_RE.finditer(piece)]
    files = [os.path.basename(f) for f in paths]
    if not (hook.HEREDOC_RE.match(lines[i], pos)[2] and hook._first_word(piece) == "cat" and len(files) == 1
            and _judge_loads(words, env)) or _stand_in(words + "\n".join(lines), paths, env):
        return False
    runs = 0
    for argv in hook._all_segments(words):
        if argv[0] in _SCRIPT_LINE:
            continue
        if not (re.fullmatch(r"python[\d.]*", argv[0]) and pyproof._keeps_site(argv)
                and [os.path.basename(f) for f in hook._run_files(argv)] == files):
            return False
        runs += 1
    return runs > 0


# what could make a `python` word run something else (the expansion rule's read of a python script's text): a PATH or
# loader assignment, a function, a wrapper, a command or process substitution
_PY_SWAP = re.compile(r"(?:^|[\s;&|(])(?:PATH|LD_\w+|BASH_ENV|ENV|SHELL)=|\w\s*\(\)|\b(?:sudo|doas|exec|su|env|hash|alias|function)\s")
_PY_STAND_IN = re.compile(_PY_SWAP.pattern + r"|\$\(|`|[<>]\(")   # (a substitution runs in a subshell: it swaps nothing)


def _python_run_body(cmd: str, lines: list[str], i: int, pos: int, judged: bool = False, env=None) -> bool:
    """For the expansion rule only: the quoted heredoc at `pos` of `lines[i]` is `cat > FILE <<'EOF'` (one file), a
    bare `python FILE` of the command runs that file, and no other word of the command names it (`bash FILE`, `cp`,
    `chmod`): python text, whose `$T` is no expansion of the shell's. It reads no program text and needs no run-time
    judge; every other check of the command still runs. `judged`: each `python` also keeps the judge (no `-I`)."""
    from . import hook, pyproof
    piece = hook._piece_at(lines[i], pos)[0]
    words = hook._split(cmd)[0]
    paths = [m[2] for m in hook.REDIRECT_RE.finditer(piece)]
    files = [os.path.basename(f) for f in paths]
    if not (hook.HEREDOC_RE.match(lines[i], pos)[2] and hook._first_word(piece) == "cat" and len(files) == 1) \
            or _stand_in(words + "\n".join(lines), paths, env, _PY_STAND_IN):
        return False
    runs = 0
    for argv in hook._all_segments(words):
        if argv[0] in _SCRIPT_LINE | {"touch"} or argv[:1] == ["git"] and argv[1:2] in (["show"], ["diff"], ["log"]):
            continue
        if not (re.fullmatch(r"python[\d.]*", argv[0]) and (not judged or pyproof._keeps_site(argv))
                and [os.path.basename(f) for f in hook._run_files(argv)] == files):
            return False   # any other command could run the file as shell text (`sh < f`, `bash f`, `xargs -a f sh`)
        runs += 1
    return runs > 0


# a quoted dict key naming an identity or TMPDIR (`{'TTP_RUN_DIR': x}`)
_KEY = re.compile(r"""(['"])(?:TTP_CODE_ARM_GUARD|TTP_RUN_DIR|TTP_TASK|TTP_PROJECT|TTP_RUN_ID|TMPDIR|TMP|TEMP)\1(?=\s*:(?!=))""")


def _python_keys(cmd: str, env) -> str:
    """`cmd` with the quoted dict keys that name an identity or TMPDIR blanked in the body of a heredoc a bare python
    reads (`python3 - <<EOF`, quoted or not) or a quoted one a bare `python FILE` runs (`cat > FILE <<'EOF'`), only while
    the run-time judge loads and nothing could stand in for that python (_PY_SWAP): python text, which sets nothing. In
    shell text the same words stay a name set, and in a body a shell reads (`bash FILE`, an unquoted `cat > f`) too."""
    from . import hook, pyproof
    lines, bodies = hook._heredocs(cmd)
    words = hook._split(cmd)[0]
    if not bodies or not _judge_loads(words, env) or _PY_SWAP.search(words + "\n".join(lines)):
        return cmd
    for i, body, pos in bodies:
        argv = list(hook._first_argv(hook._piece_at(lines[i], pos)[0]))
        if (argv and re.fullmatch(r"python[\d.]*", argv[0]) and argv[1:] in ([], ["-"]) and pyproof._keeps_site(argv)
                and hook.HEREDOC_RE.match(lines[i], pos)) or _python_run_body(cmd, lines, i, pos, judged=True, env=env):
            cmd = cmd.replace("\n".join(body), "\n".join(_KEY.sub(lambda m: " " * len(m[0]), ln) for ln in body), 1)
    return cmd


def shell_refusal(cmd: str, cwd: str, run_dir: str = "", env=None, remote: bool = False, writes: bool = True,
                  power: bool = True, services: bool = True) -> str | None:
    """Why a shell command of a GLM-arm run is refused (before it runs), else None. The denylist: writes or
    deletes outside the run's worktree and run folder (and on another host), pushes and landing, outward
    posts, machine-ledger writes, service starts and stops (SERVICE_RE) and, with `power`, resets,
    power cycles and flashes outside the approved routes; the hook adds protected paths, held Slurm nodes and
    replayed undos (pathguard, ruleguard). Everything else runs. `remote`: the command an ssh call runs on another
    host. `writes` and `services`: False skips those checks (a step of Opus's plan, deviceplan._static)."""
    from . import credguard, deviceplan, hook, pathguard
    e = os.environ if env is None else env
    cmd = _python_keys(cmd, e)
    lines, bodies = hook._heredocs(cmd)
    named = code_text(cmd, py_code=True)
    # the command words: the quoted text of commands that only print, search for or record it, and their quoted
    # heredoc bodies, gone (a commit message, a grep pattern or an echo naming a command runs none), and so is a
    # quoted body a script interpreter reads (`python3 - <<'EOF'`: its code, not shell); every other body stays
    def command_view(drop_python: bool = False) -> str:
        return "\n".join([hook._split(cmd)[0]] + [
            ln for i, body, pos in bodies if not hook._data_body(lines, i, pos) and not (
                hook.HEREDOC_RE.match(lines[i], pos)[2]
                and pathguard.INTERPRETER_RE.match(hook._first_word(hook._piece_at(lines[i], pos)[0]))
                or _python_script_body(cmd, lines, i, pos, e) or drop_python and _python_run_body(cmd, lines, i, pos, env=e))
            for ln in body])
    view = command_view()
    if name := _shadowed(view):
        return f"{SHADOW_WHY}: {name}"
    if _ansi_escaped_quote("\n".join(lines)):
        return ANSI_QUOTE_WHY
    # an identity set to the value it already has (`TTP_PROJECT=<this run's TTP_PROJECT> ttp ...`) edits nothing
    same = SAME_ID.sub(lambda m: " " * len(m[0]) if m[3] and m[3] == e.get(m[1]) else m[0], view)
    same = SELF_ID.sub(lambda m: " " * len(m[0]), same)
    # every command a reader (`rm $F` can't hide one) or a `cd`, or inline python the run-time judge watches (pyaudit
    # refuses its writes to these files as it runs: `python3 - <<'EOF'`, judged -c code) or a stdin-only `json.tool`,
    # with nothing outside the judged code that could stand in for that python (_STAND_IN: `sudo`, `PATH=`, `exec`)
    judged = _judge_loads(same, e) and not _STAND_IN.search(_audited_code(same, e))
    # a quoted body an interpreter reads left the view above as code, not shell, and so did a data body (`cat > r.py
    # <<'EOF'`) a python later in the command may run: with no run-time judge to refuse its writes as they run, a body
    # naming the guard's own files (`os.remove(... 'glm_guard.on')`) is refused here
    words = py_words = hook._split(cmd)[0]
    runs_py = any(a and re.fullmatch(r"python[\d.]*", os.path.basename(a[0])) for a in hook._all_segments(words))
    for i, body, pos in bodies:
        piece = hook._piece_at(lines[i], pos)[0]
        if (runs_py or hook.HEREDOC_RE.match(lines[i], pos)[2] and pathguard.INTERPRETER_RE.match(hook._first_word(piece))) \
                and any(GUARD_FILE.search(ln) for ln in body) \
                and (why := _no_judge(words, e)):   # `python3 -I - <<'EOF'` drops it too
            return f"{GUARD_WHY}: {why}"
    segments = [w for w in hook._all_segments(hook._split(same)[0]) if w] if GUARD_FILE.search(same) else []
    plain = [os.path.basename(w[0]) in GUARD_READERS | {"echo", "printf", "for", "cd", "read"}
             or (judged and re.fullmatch(r"python[\d.]*", w[0])
                 and (_judged_argv(w) or w[1:3] == ["-m", "json.tool"] and re.fullmatch(r"\d?", "".join(w[3:]))))
             for w in segments]
    if TAMPER.search(same) or GUARD_FILE.search(same) and not all(plain):
        # only a script's text names them (`cat > f.py <<'EOF'` then `python3 -I f.py`): say why it is not judged
        line = SELF_ID.sub("", SAME_ID.sub(lambda m: "" if m[3] and m[3] == e.get(m[1]) else m[0], words))
        why = "" if TAMPER.search(line) or GUARD_FILE.search(line) else _no_judge(line, e)
        if re.search(r"TTP_(?:PROJECT|TASK)\b", (TAMPER.search(line) or [""])[0]):
            why = OTHER_PROJECT_HINT
        if UNSET_FOR_TESTS.search(line) and not GUARD_FILE.search(line) and not TAMPER.search(
                UNSET_FOR_TESTS.sub(lambda m: m[0].replace(m[1], " " * len(m[1])), line)):
            return UNSET_TEST_WHY
        # read-shaped only: no output redirection but to /dev/null or a stream, no `VAR=` prefix (GIT_CONFIG_*)
        if GUARD_FILE.search(line) and not TAMPER.search(line) and not re.search(r">(?!\s*(?:/dev/null|&\d))", line) \
                and not re.search(r"(?:^|[\s;&|(])[A-Za-z_]\w*=", line) and all(
                ok or hook._sed_reads(w) or hook._find_lists(w) or w[:2] == ["git", "ls-files"]
                or w[0] == "sort" and all(re.fullmatch(r"-[bdfghiMnRrsuVz]+|-[kt]\S*|[^-].*", a) for a in w[1:])
                for ok, w in zip(plain, segments)):
            return GUARD_READ_WHY
        return f"{GUARD_WHY}: {why}" if why else GUARD_WHY
    if STATE_DB.search(named):
        return STATE_DB_WHY
    if services and (svc := SERVICE_RE.search(view)):
        return f"{SERVICE_WHY}: {svc.group(0)[:120]}"
    if writes and (m := HIDDEN.search(_inert(_audited_code(command_view(True), e, True)))) \
            and not _readers_only(view):
        return f"{HIDDEN_WHY}: {m.group(0).strip()[:80]}; {HIDDEN_REFUSAL_HINT}"
    if writes and (loop := computed_loop_write(_inert(view))):
        return f"{LOOP_WHY} (`{loop[:80]}`); {HIDDEN_REFUSAL_HINT}"
    commands, _ = hook._split(cmd)   # heredoc bodies a program, not a shell, reads are its input
    for sub in pathguard._substitutions(commands):   # "$(...)" runs a command too
        if why := shell_refusal(sub, cwd, run_dir, e, remote, writes, power, services):
            return why
    # `scp f box:/x 2>/dev/null`: a redirect's fd number is no argument of the call (else it hides the copy's target)
    bare = _FD.sub("", commands)
    if writes and not remote and (why := _git_scope_refusal(bare, cwd, run_dir, e)):
        return why
    segs = hook._all_segments(bare) + hook._segments(bare, strip=False)
    project = _own_name(e)
    # `ttp checks 2>&1`: the 2 is no word of the call; a backtick substitution runs a command of its own, like `$(...)`
    plain, _ = hook._split(REDIRECT.sub(" ", commands).replace("`", ";"))   # heredoc bodies no shell reads: gone
    for seg in hook._all_segments(plain) + hook._segments(plain, strip=False):
        words = _ttp_args(seg, project)
        flags = [w for w in seg[:seg.index("--") if "--" in seg else None] if w.startswith("-")]   # after `--` is text
        if words and (why := cli_refusal(words[0], (words[1:2] or [""])[0], flags, words, deviceplan.marked(run_dir))):
            return why
    for seg in segs:
        if not seg:
            continue
        name = os.path.basename(seg[0])
        if _ttp_args(seg, project) is not None:
            continue   # read above, without its redirections
        elif name == "git" and _git_word(seg[1:]) == "push" and not _dry_push(seg):
            tags = any(w == "tag" or "refs/tags/" in w or len(w) > 2 and any(  # git reads a long option's prefix
                o.startswith(w) for o in ("--tags", "--follow-tags", "--mirror")) for w in seg[1:])
            return ("a run on the GLM arm publishes only with `ttp push` (after its checks), never `git push`"
                    + ("; a tag push moves a tag, which no review does" if tags else ""))
        elif name == "gh" and _gh_posts(seg):
            return "a run on the GLM arm does not post to GitHub (comments, reviews, PRs, issues)"
        elif name in HTTP and HTTP_DATA.search(" ".join(seg[1:])) and not any(
                w.split("=", 1)[0] in ("--unix-socket", "--abstract-unix-socket") for w in seg):
            return "a run on the GLM arm does not send data to a service (an HTTP post)"   # a local socket's API: no
        elif name in MAIL or name in NET:
            return f"`{name}` reaches a person or another service: not for a run on the GLM arm"
        elif name in ("ssh", "scp", "sftp") and credguard.ssh_runs_local(
                seg, lambda v: credguard.ssh_own_file(v) or not remote and _own_ssh_config(v, cmd, cwd, run_dir, e)):
            return f"`{name}` options that run a local program (ProxyCommand and the like) would get past this guard"
        elif name in COPIERS and writes and (dest := _remote_dest(seg)):
            return f"{REMOTE_WHY}: {dest} (a copy)"
        elif name == "ssh":
            from . import deviceplan
            got = deviceplan.ssh_target(seg)
            if got and got[1].strip() and (why := shell_refusal(got[1], cwd, run_dir, e, True, writes, power, services)):
                return why
    if power:
        from . import deviceplan
        s = deviceplan.settings(deviceplan._cfg())
        if why := deviceplan.power_refusal(cmd, s["power_routes"]):
            return why
        if deviceplan.risky(cmd) and not any(deviceplan._matches(w[0], s["power_routes"]) for w in
                                             (x[0] for x in deviceplan._words(cmd) if x)):
            return ("a reset, power cycle, flash or firmware step runs only through the project's approved routes "
                    "or as a checked step of an Opus device plan: " + cmd[:120])
    if not writes:
        return None
    if remote:
        got = remote_writes(cmd)
        return f"{REMOTE_WHY}: {got[0][0]} ({got[0][1]})" if got else None
    got = writes_outside(cmd, cwd, run_dir, e)
    # the judge loads in every python here (no -I, -E, -S or -X: _no_judge) and refuses its writes as they run
    if judged and not _no_judge(py_words, e):
        got = [g for g in got if not PY_INLINE_CODE.match(g[1])]
    if rec := next((p for p, _ in got if _run_record(p, run_dir)), None):
        return f"{GUARD_WHY}: {rec}"
    return f"it writes outside its worktree: {got[0][0]} ({got[0][1]})" if got else None


def _own_ssh_config(value: str, cmd: str, cwd: str, run_dir: str, e) -> bool:
    """`ssh -F value` names a settings file of the run's own: inside its worktree or run folder (by its real
    path) and shaped as ssh's own (credguard.ssh_own_file: known keywords only, so no ProxyCommand or Include),
    in a command that is one plain call (no separator, pipe, redirection or substitution), so no step of that
    command writes the file or moves the folder first (fail closed). Known gap, as for any script in its own
    worktree: a background job an earlier command started can still swap the file in."""
    from . import credguard
    return not credguard.SHELL_META_RE.search(cmd) and credguard.ssh_own_file(
        value, roots=_own_roots(cwd, run_dir, e), cwd=cwd)


def tool_refusal(payload: dict, env=None) -> str | None:
    """Why a hook payload (the tool name, its input, the cwd) of a GLM-arm run is refused, else None: the
    Bash command checks above, a file write outside the worktree and run folder, any connector tool."""
    from . import sidefx
    e = os.environ if env is None else env
    tool = str(payload.get("tool_name") or "")
    args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd, run_dir = str(payload.get("cwd") or os.getcwd()), str(e.get("TTP_RUN_DIR") or "")
    if tool == "Bash":
        return shell_refusal(str(args.get("command") or ""), cwd, run_dir, e)
    if tool.startswith(CONNECTOR):
        return "a connector tool reaches a person or a service outside the hand-off"
    if tool in WRITE_TOOLS:
        home, roots = os.path.expanduser("~"), _roots(cwd, run_dir, _scratch(run_dir, e), e)
        own = _own_roots(cwd, run_dir, e)
        paths = sidefx._arg_paths(args) + sidefx._patch_paths(json.dumps(args) if tool == "apply_patch" else
                                                              str(args.get("input") or args.get("patch") or ""))
        for p in paths:
            full = sidefx._expand(p, home, cwd, run_dir)
            if _run_record(full, run_dir):
                return f"{GUARD_WHY}: {full}"
            if _outside_roots(full, roots, own, home, task=str(e.get("TTP_TASK") or ""), run_dir=run_dir):
                return f"it writes outside its worktree: {full}"
    return None


def run_env(provider: str, note, device: bool = False) -> dict[str, str]:
    """The flag for a run on the chat model, whatever route sent it there (empty for any other run): every
    run on the chat provider or whose note routes it there (glm_work, a tier route, a model pick), a code
    arm's GLM run and a coordinator lane or shadow turn. `device`: its task names a device or machine, so a
    failed gate command stops it (gate_stop)."""
    from . import coordroute, route
    routed = note.get(route.KEY) if isinstance(note, dict) else None
    on = (provider == route.TO or (isinstance(routed, dict) and routed.get("to") == route.TO)
          or bool(arm_env(note)) or bool(coordroute.guard_env(note)))
    return {RUN_ENV: DEVICE if device else "1"} if on else {}


def device_task(task: dict | None, cfg: dict | None = None) -> bool:
    """Whether `task` is device work: labelled `needs_device`, or a resource it names (its resource, exclusive
    and read labels) is a device lock (`*-device`, or one of `cfg`'s device locks) or a machine the machine list
    tags `device`. A CPU-only machine or any other resource is not; an unreadable machine list counts as device
    work, so the stricter guard holds."""
    from . import effort
    from .coordinator import task_resources
    from .util import task_labels
    t = task or {}
    if "needs_device" in task_labels(t):
        return True
    names = task_resources(t)
    return bool(effort.device_resources(names, cfg, unreadable_is_device=True))


def gate_lines(spec: str) -> list[str]:
    """The commands of the `check:` and `gate:` lines of a task spec (or an arm's plan)."""
    return [" ".join(m.split()) for m in GATE_LINE.findall(spec or "")][:20]


SPEC_PATH = re.compile(r"(?<![\w.~/$-])(?:~|/home)/[\w.@+-]+(?:/[\w.@+-]+)+")


# the work folders of ~/.tt-project a spec may name (its runtime, locks and check slots are the harness's)
HOME_WORK = {(".tt-project", "model-bench"), (".tt-project", "scratch")}


WALK_CAP = 20000  # folders read below a spec-named folder looking for a tt-project folder inside it (a bench set runs to thousands)


def project_dir(p: Path) -> bool:
    """Whether `p` is a project's tt-project folder: one that keeps its state or harness folder."""
    return p.name == "tt-project" and ((p / "state").is_dir() or (p / "harness").is_dir())


def holds_project(d: Path, home: Path) -> bool:
    """Whether `d` is in, holds at any depth, or is a project's tt-project folder: never a write root. `home`
    bounds the read of what holds `d`; a tree too big to read counts as holding one, so it gets no root."""
    if project_dir(d):
        return True
    for a in d.parents:                     # in: a folder below `home` holds d inside its tt-project folder
        if a == home:
            break
        if project_dir(a / "tt-project"):
            return True
    seen = 0
    for root, dirs, _ in os.walk(d):         # holds: a tt-project folder sits anywhere below `d`
        seen += 1
        if "tt-project" in dirs and project_dir(Path(root) / "tt-project"):
            return True
        if seen > WALK_CAP:                  # too big to read: held back rather than granted unseen
            return True
    return False


def spec_dirs(spec: str, base) -> list[str]:
    """The existing work folders a task's spec names as its work (`extend ~/x/bench/run.py`: ~/x/bench), roots
    of its writes: only the work folders of ~/.tt-project (HOME_WORK, never the bench's own harness folder), and
    never one in, or holding at any depth, a project's tt-project folder (`base` is this project's)."""
    from .benchrun import HARNESS_DIR
    home, out, seen = Path.home(), [], set()
    for m in SPEC_PATH.findall(spec or ""):
        q = Path(os.path.expanduser(m))
        d = q if q.is_dir() else q.parent
        if ".." in m.split("/") or d in seen:   # each folder is read once, however many of its files the spec names
            continue
        seen.add(d)
        try:
            rel = d.resolve().relative_to(home.resolve()).parts
        except (OSError, ValueError):
            continue
        if (len(rel) < 3 or rel[:2] not in HOME_WORK
                or rel[:3] == HARNESS_DIR.parts[-3:]
                or not d.is_dir() or "tt-project" in rel or Path(base).resolve().is_relative_to(d.resolve())
                or holds_project(d.resolve(), home.resolve())):
            continue
        out.append(str(d))
    return sorted(set(out))[:10]


def mark_run(run_dir, device: bool, gates=(), plan: bool = False, cwd: str = "", dirs=()) -> None:
    """The daemon's marker for a run on the chat model (read by glm_run() where the variable is gone); `plan`: a
    device run under an Opus plan (deviceplan.py); `cwd`: the folder it starts in and `dirs` the ones its spec names
    (spec_dirs), roots of its writes (_roots)."""
    from .project import durable_write
    durable_write(Path(run_dir) / RUN_MARK, json.dumps({"device": bool(device), "gates": list(gates),
                                                       **({"plan": True} if plan else {}), **({"cwd": cwd} if cwd else {}),
                                                       **({"dirs": list(dirs)} if dirs else {})}))


def glm_run(env=None) -> dict | None:
    """{"device", "gates", "plan", "cwd", "dirs"} for a run on the chat model, None for any other run."""
    e = os.environ if env is None else env
    rd = str(e.get("TTP_RUN_DIR") or "")
    try:
        got = json.loads((Path(rd) / RUN_MARK).read_text()) if rd else None
    except (OSError, ValueError):
        got = None
    if isinstance(got, dict):
        gates = got.get("gates") if isinstance(got.get("gates"), list) else []
        return {"device": bool(got.get("device")) or e.get(RUN_ENV) == DEVICE, "gates": [str(g) for g in gates],
                "plan": got.get("plan") is True, "cwd": str(got.get("cwd") or ""),
                "dirs": [str(d) for d in got.get("dirs") or [] if isinstance(d, str)]}
    if e.get(RUN_ENV) in ("1", DEVICE) or active(e):
        return {"device": e.get(RUN_ENV) == DEVICE, "gates": [], "plan": False}
    return None


def _value(seg: list[str], *names: str) -> str:
    """The value of the first of option `names` in `seg` (`--x v` or `--x=v`), '' when absent."""
    for i, w in enumerate(seg):
        for n in names:
            if w == n and i + 1 < len(seg):
                return seg[i + 1]
            if w.startswith(n + "=") and n.startswith("--"):
                return w.split("=", 1)[1]
    return ""


def _outward_seg(seg: list[str], project: str) -> dict | None:
    name = os.path.basename(seg[0])
    words = _ttp_args(seg, project)
    if words is not None:
        if words and words[0] in OUT_SUBS:
            return {"channel": words[0], "target": _value(seg, "--chat") or "user", "text": " ".join(words[1:]),
                    "why": f"`ttp {words[0]}` reaches a person"}
        flags = [w for w in seg if w.startswith("--")]
        if words and words[0] == "note" and (route := note_route(flags)) in OUT_NOTE:
            target = _value(seg, route)
            return {"channel": "note", "target": target, "text": " ".join(w for w in words[1:] if w != target),
                    "why": f"`ttp note {route}` reaches another project or a person"}
        return None
    if name == "gh" and _gh_posts(seg):
        return {"channel": "github", "target": " ".join(w for w in seg[1:4] if not w.startswith("-")),
                "text": _value(seg, "--body", "-b", "--title", "-t"), "why": "a `gh` write posts to GitHub"}
    if name in HTTP and HTTP_DATA.search(" ".join(seg[1:])):
        url = next((w for w in seg[1:] if "://" in w), "")
        return {"channel": "http", "target": url, "text": _value(seg, "-d", "--data", "--data-raw", "-F", "--form"),
                "why": "an HTTP post sends data to a service"}
    if name in MAIL:
        return {"channel": "mail", "target": " ".join(w for w in seg[1:] if not w.startswith("-"))[:200], "text": "",
                "why": "mail reaches a person"}
    return None


def outward_shell(cmd: str, env=None) -> dict | None:
    """The draft of the first outward post in shell command `cmd` (a `ttp notify`, `say` or `ask`, a
    `ttp note --to/--reply`, a `gh` write, an HTTP post, mail), None when it posts nothing."""
    from . import hook
    e = os.environ if env is None else env
    project = _own_name(e)
    plain, _ = hook._split(REDIRECT.sub(" ", cmd), strip=False)   # a message's text stays
    for seg in hook._all_segments(plain) + hook._segments(plain, strip=False):
        if seg and (d := _outward_seg(seg, project)):
            return {**d, "command": cmd[:OUTPUT_TAIL]}
    return None


def outward(payload: dict, env=None) -> dict | None:
    """The draft of a hook payload's outward post (a Bash command as outward_shell, any connector tool), else None."""
    tool = str(payload.get("tool_name") or "")
    args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if tool == "Bash":
        return outward_shell(str(args.get("command") or ""), env)
    if tool.startswith(CONNECTOR):
        target = next((str(args[k]) for k in ("channel", "channel_id", "to", "issueKey", "issue_key", "page_id",
                                               "recipient", "user") if args.get(k)), "")
        text = next((str(args[k]) for k in ("text", "body", "message", "content", "comment") if args.get(k)), "")
        return {"channel": tool, "target": target, "text": text or json.dumps(args)[:OUTPUT_TAIL],
                "why": "a connector tool reaches a person or a service"}
    return None


def outward_cli(cmd: str, text: str = "", to: str = "", reply: str = "", chat: str = "") -> dict | None:
    """The draft of `ttp <cmd>` when it posts outward (the command layer of a run without hooks), else None."""
    if cmd in OUT_SUBS:
        return {"channel": cmd, "target": chat or "user", "text": text, "why": f"`ttp {cmd}` reaches a person"}
    if cmd == "note" and (to or reply):
        return {"channel": "note", "target": to or reply, "text": text,
                "why": f"`ttp note {'--to' if to else '--reply'}` reaches another project or a person"}
    return None


def drafted(run_dir, d: dict) -> str:
    """Record draft `d` in the run's DRAFTS (an identical one once) and return the refusal the model reads."""
    if run_dir:
        from .project import durable_append
        f = Path(run_dir) / DRAFTS
        key = (d.get("channel"), d.get("target"), d.get("text"))
        try:
            seen = any((x.get("channel"), x.get("target"), x.get("text")) == key
                       for x in (json.loads(ln) for ln in f.read_text().splitlines() if ln.strip()))
        except (OSError, ValueError):
            seen = False
        if not seen:
            durable_append(f, json.dumps({**d, "ts": time.time()}) + "\n")
    return (f"not sent: {d.get('why')}, and a run on the chat model hands outward posts off. It is recorded as a "
            f"draft ({DRAFTS} in the run folder); after the run an Opus step reviews it and sends or drops it. "
            f"Carry on with the task and do not retry the post")


def drafts(run_dir) -> list[dict]:
    """The drafts a run recorded."""
    return glmassist.rows(Path(run_dir) / DRAFTS)


def is_gate(cmd: str, gates=(), env=None) -> bool:
    """Whether shell command `cmd` is a gate: a `check:`/`gate:` line of the spec, `ttp checks`, `ttp lock`,
    or a broker status or preflight."""
    norm = " ".join(cmd.split())
    if any(g and (norm == g or norm.startswith(g + " ")) for g in gates):
        return True
    if BROKER.search(cmd):
        return True
    return bool(_ttp_subs(cmd, env) & GATE_SUBS)


def _ttp_subs(cmd: str, env=None) -> set[str]:
    """The ttp subcommands shell command `cmd` runs."""
    from . import hook
    project = _own_name(os.environ if env is None else env)
    plain, _ = hook._split(REDIRECT.sub(" ", cmd), strip=False)   # a message's text stays
    return {w[0] for seg in hook._all_segments(plain) + hook._segments(plain, strip=False)
            if seg and (w := _ttp_args(seg, project))}


TOOL_TIMEOUT = re.compile(r"(?m)^Command timed out after \d")   # the agent tool's own cut-off line
GATE_TIMEOUTS = "glm_gate_timeouts"   # the `ttp checks` calls the tool's time limit cut off once in this run


def gate_stop(run_dir, cmd: str, rc, output: str, env=None) -> str | None:
    """On a device run on the chat model, a gate command that failed (`rc` neither 0 nor busy) ends the run
    as a hand-back to Opus with the command and its output; returns why, None when the run goes on. A
    `ttp checks` the agent tool's time limit cut off (exit 124, 137 or 143 with the tool's cut-off line) did not
    fail: the run goes on to run it once more, and only a second cut-off of the same command ends the run. A gate
    that could not reach its host (ssh's own error, as netwait.ssh_failed reads it, with exit 255 or a time-out)
    ends it as a Claude run would hand off: `waiting`, retried after RETRY_S, never a hand-back to Opus (RETRY).
    Every other failure hands back: a gate that ran on its host and failed or timed out, a `ttp checks` that timed
    out on its own, and a host alias the resolver says does not exist (a broken route, sshfail.unresolved)."""
    g = glm_run(env)
    if not g or not g["device"] or rc in (0, BUSY, None) or not is_gate(cmd, g["gates"], env):
        return None
    from . import netwait, sshfail
    norm, checks = " ".join(cmd.split()), "checks" in _ttp_subs(cmd, env)
    if rc in (124, 137, 143) and TOOL_TIMEOUT.search(output or "") and run_dir and checks:
        f = Path(run_dir) / GATE_TIMEOUTS
        try:
            seen = f.read_text().splitlines()
        except OSError:
            seen = []
        if norm not in seen:
            try:
                from .project import durable_append
                if durable_append(f, norm + "\n"):
                    return None
            except OSError:
                pass   # no record of the retry: the cut-off stops the run, as before
        why = f"a gate was cut off by the tool's time limit twice (exit {rc}): `{norm[:160]}`"
    elif rc == 255 and (gone := sshfail.unresolved(output)):
        why = f"a gate's host `{gone}` does not resolve, a broken route (exit 255): `{norm[:160]}`"
    elif rc in (124, 137, 143, 255) and netwait.ssh_failed(output):
        why = f"a gate could not reach its host (exit {rc}): `{norm[:160]}`"
        until = int(time.time()) + RETRY_S
        _end(run_dir, RETRY, {"status": "waiting", "summary": f"{why}; it runs again in {RETRY_S // 60} min",
                              "waiting_for": "the gate's host to answer", "retry_after_s": RETRY_S,
                              "retry_when": f'test "$(date +%s)" -ge {until}'}, why, GATE, output or "")
        return why
    else:
        why = f"a gate failed (exit {rc}): `{norm[:160]}`"
    hit(run_dir, why, GATE, output or "")
    return why
