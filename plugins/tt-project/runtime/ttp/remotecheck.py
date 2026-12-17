# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A check that runs on another machine over ssh: `delivery.checks_host`, or a check's own `host`.

Some projects may not run test suites on the machine that coordinates them. A check with a host
runs there instead: the exact commit being checked (--commit, else HEAD of the checkout) goes to a bare
mirror of the repository in the host's tt-project folder (check-mirrors/, keyed by the repository's root
commits) as an incremental git bundle of only the commits it lacks (_push: a new mirror is seeded in steps
a cut-short copy resumes; first from a clone already there when `delivery.checks_seed` names one, so only
what that clone lacks crosses the link), is checked out of it into a fresh temporary directory (a --shared
clone) and its check ref deleted afterwards. No tree is sent from here: a host without usable git is a host
fault, unless TTP_REMOTE_TREE_COPY=1 sends it the tree with `git archive` over a compressed ssh (_archive),
made a git checkout there when it can. Every copy prints its progress,
and one that overruns its limit or stalls is the host's fault (_copy). The command runs in it with
the check's `env` exported (values expand in the remote shell, e.g. "$HOME/.local/bin:$PATH"). Its
output streams back and its exit code is the check's. A stopped check (a timeout, a stop) stops
its command there too (_run_script). The temporary directory is always removed.

ssh failing (an unreachable host, a refused key, a dropped connection) or a host that cannot take
the tree is an environment fault, not the change's (ssh's shared connection refusing one more session
first tries the check again from the start on a connection of its own, MUX_BACKOFF_S; a first login that fails
is tried again after each wait of LINK_RETRY_S on a connection of its own, and a check whose ssh ends mid-run
with exit 255 runs once more from the start), and so is a host that is paused (paused: this
project's, a shared or another project's pause; nothing reaches it over ssh): this exits FAULT_RC, which the callers
(`ttp checks`, `ttp push`, the push queue) treat as envfault does a missing runner. A command's own
exit FAULT_RC is reported as 1, so it never reads as a fault. A check spilled with a remote wrapper
(--wrap: push.spill_to) runs behind it there; a wrapper missing or not executable on the host (a
relative path in the copy of the commit, else a name on the host's PATH) is a fault too: the check
never runs unwrapped. So is a wrapper that refuses the run (a busy host): it writes the file its
TTP_WRAP_REFUSED variable names and exits FAULT_RC, and the check runs again elsewhere; exit FAULT_RC
without that file still reads as 1. `--py` files (the tests gate's select plugin, cli._remote_select) are written into the
run folder's .git, out of the tree the check sees, and put first on PYTHONPATH; `--literal` variables are
exported as given, never expanded there.

At most UPLOADS_PER_HOST tree copies to one host run from this machine at once (upload_slot, every
project here sharing them): a copy waits for a free one, saying so, and one still waiting after
UPLOAD_WAIT_S is a host fault. A run writes RUN_PID once its copy is in, so a host's probe
(checkspill._PROBE) counts started runs, never copies that stalled. A host whose pinned env cannot be
made (NO_ENV) is marked down for every project here (checkspill.down_add) until a run there passes its
env step or DOWN_RETRY_S lets one more run try.

`host` is an ssh alias (a machines-list alias is one): `ssh <host>` must reach it without a prompt."""
from __future__ import annotations

import hashlib
import fcntl
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import remoteload, sshagent, tailnet

FAULT_RC = 75
STOP_RC = 143
FAULT_TEXT_MAX = 300
GUARD_REFUSED = "the run's guard refused a command before it started"
HARNESS_FAULT = "the checks' own spill code failed"
OWN_FAULTS = (GUARD_REFUSED, HARNESS_FAULT)   # a fault of the calling run itself, never its check host's
GUARD_WORDS = "tt-project guard:"   # how the run's write guard starts the refusal it raises
# A failure line of a timing-sensitive test (a timeout, a deadline, an elapsed-time assert): such a failure on
# a host whose CPU demand is near its cores at the end of the run is the host's load, not the change (_fault).
TIMING = re.compile(r"Timeout(Error|Expired)?\b|timed out|took too long|too slow|deadline exceeded|\belapsed\b",
                    re.I)
ENV_DIR = ".git/ttp-env"   # the pinned Python env's maker and lock in the run folder (runnerenv.remote_lines)
SHIP_DIR = ".git/ttp-py"   # where shipped Python files go in the run folder: never in the tree the check sees
RUN_PID = ".git/ttp-run.pid"   # the run script's pid in the run folder: checkspill never removes a live run's folder
SCRATCH_BASE = "/tmp"   # a run's temp root goes here (scratch_dir): short on every host
# Removes each folder given that is this user's and no link; a tree a check made read-only gets write and search
# rights first. One line names a folder still left, never rm's own errors (a run's output stays readable).
RM_FN = ('_ttp_rm() { for _d; do [ -d "$_d" ] && [ ! -L "$_d" ] && [ -O "$_d" ] || continue; '
         'rm -rf "$_d" 2>/dev/null || { chmod -R u+rwX "$_d" 2>/dev/null; rm -rf "$_d" 2>/dev/null; } '
         '|| echo "ttp: could not remove $_d" >&2; done; }\n')
NO_ENV = "no-env"     # ... and when the pinned Python env cannot be made there (runnerenv.remote_lines): a host fault
NO_WRAP = "no-wrap"   # the exit marker's form when the remote wrapper is missing there: a host fault
WRAP_REFUSED = "wrap-refused"   # ... and when the wrapper refused the run (WRAP_REFUSED_ENV): a host fault
WRAP_REFUSED_ENV = "TTP_WRAP_REFUSED"   # the file a wrapper writes before it exits FAULT_RC to refuse a run
WRAP_STARTED = "wrap-started"   # the marker's form the command prints first behind a wrapper: the wrapper started it
CHECK_STARTED = "check-started"   # every command's actual start, after staging and wrapper admission
WRAP_PROBE_TIMEOUT_S = 15   # a cheap admission probe; past it the staged attempt decides
REAL_HOME = "ttp_real_home"   # the remote shell variable scratchhome.remote_lines keeps the real HOME in
# Behind a spill wrapper: the pinned checks env first on PATH again and the user site off (runnerenv.remote_lines)
REFRONT = ('if [ -n "${TTP_CHECKS_ENV_BIN:-}" ]; then PATH="$TTP_CHECKS_ENV_BIN${PATH:+:$PATH}"; '
           'PYTHONNOUSERSITE=1; export PATH PYTHONNOUSERSITE; unset PIP_USER; fi\n'
           'if [ -n "${TTP_DEVSTUB_BIN:-}" ]; then PATH="$TTP_DEVSTUB_BIN${PATH:+:$PATH}"; export PATH; fi\n')
LOCAL = "local"      # a check's `host` that keeps it here when delivery.checks_host is set
HOST_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@+:-]{0,252}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A link that drops mid-check ends in exit 255 within about a minute, never hangs to the wall-time cap.
# A keepalive every 5 s: a proxy in the path may cut a link idle for 15 s, as when a test suite prints
# nothing for a while on a connection of its own (DIRECT, or ssh's own fallback when its shared one refuses).
# No agent forwarding: a check never signs on the host, so it holds no agent connection open.
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=5", "-o", "ForwardAgent=no",
       "-o", "ServerAliveCountMax=12"]
# A connection of its own, never ssh's shared one (ControlMaster), whose sessions the host caps (MaxSessions).
DIRECT = ["-o", "ControlMaster=no", "-o", "ControlPath=none"]
# ssh's words when the shared connection refuses one more session: not the host's fault. The check is
# tried again from the start on a connection of its own after each wait here, then it is a fault.
MUX_REFUSED = "Session open refused by peer"
MUX_BACKOFF_S = (2, 5)
# A first login that fails (ssh exit 255 or a timeout) is tried again after each of these waits (seconds) on a
# connection of its own before the host is an environment fault: a link that dropped once, a forwarded port
# that reopens after a gap, a forwarded agent that did not answer for a moment (an access bridge relinks its
# agent within about 30 s) or a host still booting is not yet the host's fault. The last failure is the fault at
# once. LINK_RETRY_ENV: one wait in place of each (tests).
LINK_RETRY_S = (20, 60)
LINK_RETRY_ENV = "TTP_REMOTE_LINK_RETRY_S"
# Under the checks' silence limit (checkwall.SILENT_S, 600 s): a copy that stalls is the host's fault
# (another host or here takes the check), never a silent "hang" blamed on the change.
SETUP_TIMEOUT_S = 540
COPY_TIMEOUT_ENV = "TTP_REMOTE_COPY_TIMEOUT_S"   # a shorter copy timeout (_copy_timeout_s), never a longer one
COPY_TIMEOUT = "copying the tree timed out"   # the fault said when a bulk copy overran or stalled: that host is kept off the rerun (checkspill.SLOW)
UPLOADS_PER_HOST = 2   # tree copies to one host from this machine at once (upload_slot)
UPLOAD_WAIT_S = 300    # a copy that found no free upload slot this long is a host fault
UPLOAD_TELL_S = 60     # while it waits, it says so this often (under the checks' silence limit)
CLEANUP_TIMEOUT_S = 120
# A spilled check re-reads its project's spill list this often while it runs: a host taken off it (a ban in the
# account's checks.no_spill_hosts) stops the run there, a fault, so it reruns elsewhere. LIST_CHECK_ENV: shorter (tests).
LIST_CHECK_S = 60
LIST_CHECK_ENV = "TTP_REMOTE_LIST_CHECK_S"
# Where a spilled run's cleanup also removes the host's stale pytest temp folders of this user
# (orphanchecks.pytest_reap_script); empty: none (tests, whose fake host is this machine).
PYTEST_ROOTS_ENV = "TTP_REMOTE_PYTEST_ROOTS"
PROBE_TIMEOUT_S = remoteload.TIMEOUT_S   # a login (key exchange, auth) on a slow host takes 30-40 s; ConnectTimeout does not bound it
# After a tree copy timed out (STAGE_TIMED_OUT), the host's fault clears only once a sample copy of
# STAGE_SAMPLE_BYTES (incompressible, so ssh's compression does not flatter it) lands there within
# STAGE_PROBE_S: about 35 KB/s, twice what a 10 MB compressed tree needs within SETUP_TIMEOUT_S.
# A host that only answers ssh would wake its waiting tasks into the same timed-out copy.
STAGE_TIMED_OUT = "copying the tree timed out"
STAGE_SAMPLE_BYTES = 1 << 20
STAGE_PROBE_S = 30
STOP_GRACE_S = 5   # a stopped command's TERM before KILL on the host
SIG = "env:check-host:"
_TMP = re.compile(r"/[A-Za-z0-9._/-]*/ttp-check\.[A-Za-z0-9]+")
# Runs the module from this runtime whatever the check's PYTHONPATH: argv[1] is the runtime folder.
_BOOT = "import sys; sys.path.insert(0, sys.argv[1]); from ttp.remotecheck import main; sys.exit(main(sys.argv[2:]))"


def host_problem(v) -> str:
    """Why `v` cannot be a check host, or ""."""
    if not isinstance(v, str) or not HOST_RE.fullmatch(v.strip()):
        return f"{v!r}: a check host is an ssh alias (letters, digits and . _ - @ + :), or {LOCAL!r}"
    return ""


def env_problem(v) -> str:
    """Why `v` cannot be a check's remote `env`, or ""."""
    if not isinstance(v, dict) or not all(isinstance(k, str) and ENV_NAME.fullmatch(k) and isinstance(x, str)
                                          for k, x in v.items()):
        return f"{v!r}: env must map variable names to string values"
    return ""


def argv(cmd: str, host: str, env: dict | None = None, commit: str = "", wrap: tuple[str, ...] = (),
         py: tuple[str, ...] = (), literal: dict | None = None, spill: str = "") -> list[str]:
    """The local command that runs check `cmd` on `host` (main): on `commit` when given (the commit a
    `ttp checks` run records), else on the checkout's HEAD; behind `wrap` there when given. `py`: local
    Python files copied there onto PYTHONPATH (shipped); `literal`: variables exported as given, unexpanded.
    `spill`: the project folder whose spill list `host` was picked from (checkspill): main checks it is still
    on it before it starts the check there."""
    return [sys.executable, "-c", _BOOT, str(Path(__file__).resolve().parents[1]), "--host", host,
            "--env", json.dumps(env or {}, sort_keys=True), *(["--commit", commit] if commit else []),
            *(["--wrap", json.dumps(list(wrap))] if wrap else []),
            *(["--py", json.dumps(list(py))] if py else []),
            *(["--literal", json.dumps(literal, sort_keys=True)] if literal else []),
            *(["--spill", spill] if spill else []), "--", cmd]


def real_home_env() -> list[str]:
    """`env HOME=<real HOME>` when this process runs under a check's scratch HOME (scratchhome.REAL_HOME_ENV
    names the account's real one), else []. ssh reads the account's config under HOME, and its Match exec
    probes (an agent socket, a certificate check) expand it: under the scratch HOME they fail and ssh offers
    only file keys. The check's own commands keep the scratch HOME; nothing but HOME is named here."""
    from . import scratchhome
    real = os.environ.get(scratchhome.REAL_HOME_ENV, "")
    if not real or not os.path.isabs(real) or "\n" in real or real == os.environ.get("HOME"):
        return []
    return ["env", f"HOME={real}"]


def _config_args(host: str, p=None) -> list[str]:
    """`-F <file>` for a spill host whose entry names its own ssh config (checkspill.ssh_config_of), read in the
    project this process runs in, with the options that file must not loosen: no agent forwarding, and only a
    host key already trusted (a config may say accept-new; the command line wins); [] for any other host or when
    that project cannot be read. `p`: the project a caller knows (else project.here()). A named file that is
    no longer one only this user may write (moved or loosened since it was set; ssh would still read a loosened
    one) is not read at all, and that ssh connects nowhere."""
    from . import checkspill, project
    try:
        p = p or project.here()
        path = checkspill.ssh_config_of(p.config() if p is not None else None, host)
    except Exception:
        return []
    if path and not checkspill._config_file(path):
        return ["-F", "none", "-o", "ProxyCommand=false"]
    return ["-F", path, "-o", "ForwardAgent=no", "-o", "StrictHostKeyChecking=yes"] if path else []


def _ssh(host: str, script: str, direct: bool = False, compress: bool = False, command: str = "", p=None) -> list[str]:
    # The login shell parses the command line: hand it one quoted word for sh, whatever that shell is.
    # compress: the tree copy (a plain tar, about 3x smaller compressed) on a slow link.
    # command: the whole remote command, instead of `sh -c <script>` (_ssh_fed's literal `sh -s`).
    # Every caller (checkspill's probe) takes this argv, so each ssh runs under the real HOME.
    return [*real_home_env(), *SSH, *_config_args(host, p), *(DIRECT if direct else []),
            *(["-o", "Compression=yes"] if compress else []), host, command or f"sh -c {shlex.quote(script)}"]


FED_RUN = "}; exit"


def _ssh_fed(host: str, script: str, direct: bool = False) -> tuple[list[str], str]:
    """(argv, stdin text) for `script` sent on ssh's stdin, not in its command line: the command is the literal
    `sh -s`, which reads the text as one brace group, so it runs the script only once its closing line is in
    and stdin, kept open, still stops it when it ends (_run_script's watcher). The harness's own scripts name
    credential stores and kill process groups on the host, which a run's guard reads as its own reads and kills
    here, and a command line holding an expansion (`$( )`, `eval`) is refused by a guard that cannot read it;
    stdin it never judges. A stream that ends before that line runs nothing (exit 97)."""
    return _ssh(host, "", direct, command="sh -s"), f"trap 'exit 97' EXIT\n{{ trap - EXIT\n{script.rstrip(chr(10))}\n{FED_RUN}\n"


def paused(host: str, where: str | Path | None = None) -> str:
    """paused_in for check host `host` in the project the check runs in (project.here, from `where` else this
    folder); with none, or one it cannot read, nothing is paused."""
    from . import project
    try:
        p = project.here(where)
        return paused_in(p, p.config(), host) if p is not None else ""
    except Exception:
        return ""


def paused_in(p, cfg: dict, host: str, machine: dict | None = None) -> str:
    """"paused by <who>: <reason>" when `host` is paused for project `p`, else "": a pause of this project or
    a shared one (lockprobe.pause), or one another project set on its alias or host name
    (checkspill.paused_elsewhere; `machine` its machines record, else read); "held, not probed (<why>)" when
    its machine is out whole (machine_ledger.no_ssh). Errors propagate."""
    from . import checkspill, lockprobe, machine_ledger as ml, machines
    held = lockprobe.pause(p, cfg, host)
    who = (held.get("project") if isinstance(held, dict) else "") or p.name
    if held is None and (got := checkspill.paused_elsewhere(p, host, machine or machines.load().get(host))):
        who, held = got
    if held is None:
        return f"held, not probed ({closed[host]})" if (closed := ml.no_ssh([host])) else ""
    reason = held.get("reason") if isinstance(held, dict) else ""
    return f"paused by {who}{f': {reason}' if reason else ''}"


def _last(err: str) -> str:
    return (err.strip().splitlines() or ["exit 255"])[-1][:200]


def login(host: str, script: str, direct: bool = False, retry: bool = True) -> tuple[Any, str]:
    """`script` run on `host` as a first login: (its CompletedProcess, "") or (None, why) when ssh timed out.
    With `retry`, a login that failed (exit 255 that is not a shared connection's refusal or a locked agent
    here, or a timeout) is tried again after each wait of LINK_RETRY_S on a connection of its own, and said
    so; the last try's outcome is the answer. OSError (no ssh) propagates."""
    said, last = "", None
    for wait in (None, *LINK_RETRY_S):
        again = wait is not None
        if again:
            if not retry:
                break
            wait = max(0.0, _knob(LINK_RETRY_ENV, wait))
            _say(f"ssh to {host} failed ({said}): trying again in {wait:g} s on a connection of its own")
            time.sleep(wait)
        try:
            r = subprocess.run(_ssh(host, script, direct or again), stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=PROBE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            said, last = f"ssh timed out after {PROBE_TIMEOUT_S} s", None
            if sshagent.password_manager():
                return None, f"{said}: {sshagent.WHY}"
            continue
        if r.returncode != 255 or _refused(r.stderr) or sshagent.locked(r.stderr):
            return r, ""
        said, last = f"exit 255: {_last(r.stderr)}", r
    return (last, "") if last is not None else (None, said)


def agent_hint(host: str, err: str, config: Path | None = None, probe=None) -> str:
    """When ssh to `host` was refused a key (`err`) and its login signs through an access bridge's forwarded
    agent (bridgewatch.links in `config`, default this account's ssh config): a note naming that agent and
    whether it answers now, else "". The host is then most likely fine: the workstation's bridge was down."""
    if "Permission denied" not in (err or ""):
        return ""
    from . import bridgewatch
    try:
        found = bridgewatch.links((config or bridgewatch.config_path()).read_text(errors="replace"))
    except (OSError, ValueError):
        return ""
    for path, hosts in found.items():
        if host in hosts:
            up = (probe or bridgewatch.answers)(path)
            return (f"; its login signs through the access bridge's forwarded agent {bridgewatch.name(path)!r}, "
                    + ("which answers again now" if up else "which does not answer now")
                    + ": the workstation's bridge was down, not the host; it reconnects by itself")
    return ""


def reachable(host: str, retry: bool = False) -> str:
    """"" when ssh reaches `host` and it has git and tar (what a remote check needs), else why not. `retry`:
    a failed login is tried again after each wait of LINK_RETRY_S (login) before it is the answer."""
    try:
        r, why = login(host, "command -v git >/dev/null && command -v tar >/dev/null", retry=retry)
    except OSError as e:
        return f"cannot run ssh: {e}"
    if r is None:
        return f"ssh to {host} {why.removeprefix('ssh ')}" + ("" if sshagent.WHY in why else tailnet.suffix())
    if r.returncode == 0:
        return ""
    if r.returncode == 255 and sshagent.locked(r.stderr):
        return f"ssh to {host} failed: {sshagent.WHY}"
    if r.returncode == 255:
        return f"ssh cannot reach {host}: {_last(r.stderr)}" + agent_hint(host, r.stderr) + tailnet.suffix()
    return f"{host} lacks git or tar"


def staging_ok(host: str) -> str:
    """"" when a sample copy (STAGE_SAMPLE_BYTES) to a temporary folder on `host` finishes within
    STAGE_PROBE_S, else why not: a tree copy that timed out there can work again."""
    script = (f't=$({mktemp_cmd({})}) && cat > "$t/sample" && test "$(wc -c < "$t/sample")" -eq {STAGE_SAMPLE_BYTES}; '
              'r=$?; rm -rf "$t"; exit $r')
    try:
        r = subprocess.run(_ssh(host, script, direct=True, compress=True), input=os.urandom(STAGE_SAMPLE_BYTES),
                           capture_output=True, timeout=STAGE_PROBE_S)
    except subprocess.TimeoutExpired:
        return (f"a {STAGE_SAMPLE_BYTES >> 20} MiB test copy to {host} did not finish within {STAGE_PROBE_S} s, "
                "so the tree copy would time out again")
    except OSError as e:
        return f"cannot run ssh: {e}"
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", errors="replace").strip().splitlines() or [f"exit {r.returncode}"]
        return f"a test copy to {host} failed: {err[-1][:200]}"
    return ""


def fault(host: str, cmd: str, cwd: str, why: str = "") -> dict:
    """The envfault record of a check host that cannot run checks."""
    return {"kind": "host", "host": host, "runner": host, "sig": SIG + host, "cmd": cmd, "cwd": cwd,
            **({"why": why} if why else {})}


def said_why(text: str, host: str) -> str:
    """The reason of the last environment fault of `host` a remote check's output `text` names (_fault's
    line), so the fault and its observation say why (a refused key, a timeout), or ""."""
    why = ""
    for line in (text or "")[-65536:].splitlines():
        _, sep, rest = line.partition(f"environment fault {SIG}{host}: ")
        if sep:
            why = re.split(r"\. (?:This is the host|Not the host)", rest, maxsplit=1)[0].strip()[:400]
    return why


def local_why(text: str, host: str) -> str:
    """The reason of the last fault of `host` that `text` names when it is this run's own (its guard refused a
    local step, or the spill code failed here): never the host's, so no environment fault records it; else ""."""
    why = said_why(text, host)
    return why if why.startswith(OWN_FAULTS) else ""


def local_line(host: str, why: str) -> str:
    """What a run is told when its own fault (local_why) stopped its check on `host`."""
    return (f"{why} on check host {host}: a fault of this run's own environment, not the host or the change; "
            "nothing is recorded against the host. Fix it in this run and run the checks again")


_TOLD: dict = {}   # what this run has said once (its priority line)


_ERROR_LINE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception)\b:?[^\n]*)")
_NOISE = re.compile(r"(?:/[^\s'\"]+)+|0x[0-9a-fA-F]+|\d+")


_TEST_LINE = re.compile(r"^(?:FAILED|ERROR) (\S+)")
SIG_MAX = 200


def fail_sig(text: str, rc: Any = None) -> str:
    """A failed check's signature from its output's tail: its last error line (`ModuleNotFoundError: No module
    named 'yaml'`), paths and numbers cut so the same fault on two hosts reads the same, then the sorted ids of
    pytest's `FAILED <id>` / `ERROR <id>` lines in brackets (a long list: its count and hash), under SIG_MAX
    chars; neither: `exit <rc>`, which never matches another failure (shared_sig). The harness's own `ttp ...:`
    lines never count (checkspill.strike_settle tells a config fault by it)."""
    lines = [line for line in (text or "")[-65536:].splitlines() if not line.lstrip().startswith("ttp ")]
    hits = [m.group(1) for line in lines for m in _ERROR_LINE.finditer(line)]
    ids = sorted({m.group(1) for line in lines if (m := _TEST_LINE.match(line))})
    err = _NOISE.sub("#", hits[-1]).strip()[:SIG_MAX] if hits else ""
    if not ids:
        return err or f"exit {rc}"
    tag = f"[{' '.join(ids)}]"
    if len(err) + len(tag) + 1 > SIG_MAX:
        tag = f"[{len(ids)} tests {hashlib.sha1(chr(10).join(ids).encode()).hexdigest()[:12]}]"
    return f"{err[:SIG_MAX - len(tag) - 1]} {tag}".strip()


def shared_sig(sig: str) -> bool:
    """Whether failure signature `sig` may match another host's (a config fault): never a bare `exit <rc>` or
    an empty one, which say nothing of the cause."""
    return bool(sig) and not re.fullmatch(r"exit \S*", sig)


def _say(msg: str) -> None:
    sys.stdout.write(f"ttp remote check: {msg}\n")
    sys.stdout.flush()


WRAP_MISSING_SAID = "is missing or not executable there"   # a wrapper fault's words for a missing wrapper
WRAP_SETTING = "(checks.spill_wrap_cmd, or the check's own spill_wrap_cmd)"   # names the wrapper's setting


def wrap_fault(text: str) -> tuple[str, str]:
    """(host, why) of the last spill wrapper fault (missing or refused) in a checks log's `text`, else ("", "")."""
    found = ("", "")
    for line in text.splitlines():
        head, sep, rest = line.partition(f"environment fault {SIG}")
        host, _, why = rest.partition(": ")
        if sep and why.startswith("the spill wrapper ") and WRAP_SETTING in why:
            found = (host, why.partition(", so the check")[0].partition(" (exit ")[0])
    return found


def wrap_busy(text: str) -> tuple[str, str]:
    """(host, reason) when the last spill wrapper fault in a checks log's `text` (wrap_fault) is the wrapper
    declining the run (WRAP_REFUSED_ENV: a busy host, its own workload), else ("", ""): a missing wrapper is
    none. The reason is the one the wrapper gave, or "its own workload"."""
    host, why = wrap_fault(text)
    if " refused the run there " not in why:
        return "", ""
    return host, why.partition(WRAP_SETTING)[2].removeprefix(":").strip() or "its own workload"


def yielded(text: str, host: str) -> bool:
    """Whether the last environment fault of `host` in a check's output `text` is the spill giving way to a
    device job (checkspill.GIVES_WAY): by design, never a fault of the host (its record is checkspill.yield_add)."""
    from . import checkspill
    return checkspill.GIVES_WAY in said_why(text, host)


def overloaded(host: str) -> str:
    """Why `host` is overloaded now (a fresh remoteload reading: demand at or above remoteload.factor() x its
    cores), or "": not, unreadable, or the load guard off."""
    if not (f := remoteload.factor()) or (r := remoteload.reading(host, fresh=True)) is None or r[0] < f * r[1]:
        return ""
    return f"its CPU was overloaded (runnable demand {r[0]:.1f} cores, near its {r[1]} cores)"


def judged(host: str, rc: int, timing: bool) -> int:
    """The check's exit `rc` on `host`, or FAULT_RC (an environment fault: the host, not the change) when it
    failed with a timing-sensitive test's failure in its output (`timing`: TIMING) while `host` is
    overloaded at its end (overloaded): load alone fails such tests, so the run goes again elsewhere or
    once the host's load drops, never failing the change."""
    if rc in (0, 143) or not timing or not (why := overloaded(host)):
        return rc
    return _fault(host, f"timing-sensitive tests failed while {why}: load alone fails them")


def _staged(why: str) -> str:
    """A copy step's link fault; one that overran its limit or stalled reads STAGE_TIMED_OUT (a `staging` fault)."""
    return f"{STAGE_TIMED_OUT} ({why})" if " overran its limit after " in why or " stalled: " in why else why


def _fault(host: str, why: str) -> int:
    # this run's own environment or harness (the ssh agent here, its guard): neither the host nor the change
    here = sshagent.WHY in why or why.startswith(OWN_FAULTS)
    _say(f"environment fault {SIG}{host}: {why}. "
         + ("Not the host and not the change: the run waits and retries" if here else "This is the host, not the change"))
    return FAULT_RC


def _git(*args: str) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def exports(env: dict) -> str:
    # Double quotes: a value may expand remote variables ($HOME, $PATH); \ " and ` stay literal.
    return "".join(f'export {k}="' + re.sub(r'([\\"`])', r"\\\1", v) + '"\n' for k, v in sorted(env.items()))


def shipped(files: list[str], literal: dict) -> str:
    """The host's lines, after the check's exports, that write `files` (local paths) into the run folder's
    .git/ttp-py (out of the tree the check sees) and put it first on PYTHONPATH, then export `literal`
    as given. OSError when a file cannot be read."""
    out = ""
    if files:
        out = f"mkdir -p {SHIP_DIR}\n"
        for f in files:
            text, end = Path(f).read_text(), f"TTP_PY_{secrets.token_hex(8)}"
            out += f"cat > {SHIP_DIR}/{shlex.quote(Path(f).name)} <<'{end}'\n{text.rstrip(chr(10))}\n{end}\n"
        out += f'export PYTHONPATH="$PWD/{SHIP_DIR}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
    return out + "".join(f"export {k}={shlex.quote(v)}\n" for k, v in sorted(literal.items()))


# Over ssh a check's stdout is a pipe, so Python block-buffers it: pytest's progress then arrives only at
# exit, and a run longer than the silence limit (checkwall.SILENT_S) was stopped as a hang while it was
# passing. Unbuffered, each write streams back as it happens.
UNBUFFERED = "PYTHONUNBUFFERED=1; export PYTHONUNBUFFERED\n"


def _priority(prio: tuple[list, list] | None) -> str:
    """The host's lines that put the command (in "$@") behind `nice` and `ionice` (testslots.priority_args),
    each only where the host has it: the lowest priority there too, so its live services go first."""
    if not prio:
        return ""
    return "".join(f"if command -v {words[0]} >/dev/null 2>&1; then set -- {' '.join(map(shlex.quote, words))} \"$@\"; fi\n"
                   for words in reversed(prio) if words)


# The host's end of a run (its EXIT trap; @Q@ is the run's directory, quoted): what the command left
# behind ends with it. The run's own gpg-agent and other GnuPG daemons (its GNUPGHOME, in its temp root), then
# its group, then (Linux /proc) every process of this user, bar this shell and its ancestors, in the run's
# session (where setsid made one) or whose working directory or an argument is in that directory, the run's
# own; then the directory.
_END = RM_FN + """_ttp_end() {
  set +e
  cd / || :
  if [ -d "$_ttp_s/gnupg" ] && command -v gpgconf >/dev/null 2>&1; then
    t=; command -v timeout >/dev/null 2>&1 && t="timeout 10"
    $t gpgconf --homedir "$_ttp_s/gnupg" --kill all >/dev/null 2>&1
  fi
  [ -n "${pid:-}" ] && kill -KILL -"$pid" 2>/dev/null
  if [ -r /proc/self/status ]; then
    keep=" $$ " p=$$
    while [ -n "$p" ] && [ "$p" != 0 ] && [ "$p" != 1 ]; do
      p=$(sed -n 's/^PPid:[[:space:]]*//p' "/proc/$p/status" 2>/dev/null) || p=; keep="$keep$p "
    done
    for d in /proc/[0-9]*; do
      n=${d#/proc/}
      case $keep in *" $n "*) continue ;; esac
      [ -O "$d" ] || continue
      { read -r st < "$d/stat"; } 2>/dev/null || st=
      set -- ${st##*) }
      [ -n "${pid:-}" ] && [ "${4:-}" = "$pid" ] && { kill -KILL "$n" 2>/dev/null; continue; }
      c=$(readlink "$d/cwd" 2>/dev/null) a=$(tr '\\0' / < "$d/cmdline" 2>/dev/null)
      for root in @Q@ "$_ttp_s"; do
        case $c in "$root"|"$root"/*) kill -KILL "$n" 2>/dev/null; continue 2 ;; esac
        case $a in *"$root/"*) kill -KILL "$n" 2>/dev/null; continue 2 ;; esac
      done
    done
  fi
  _ttp_rm @Q@ "$_ttp_s"
}
trap _ttp_end EXIT
"""


def _run_script(q: str, exports_: str, cmd: str, mark: str, wrap: tuple[str, ...] = (),
                prio: tuple[list, list] | None = None) -> str:
    """The host's side of a check run in directory `q`: the command in a process group of its own
    (setsid, else perl's setpgrp), with stdin from /dev/null and Ctrl-C and quit at their default, and a watcher that stops that group (TERM,
    then KILL after STOP_GRACE_S) once ssh's stdin ends: without a tty, ssh signals nothing when the
    local side stops or dies, and the command would run on. Then the exit-code marker, and the
    directory and its temp root (scratch_dir) are removed, with what the command left in them (_END), also when a hangup, interrupt or TERM ends the script.
    CHECK_STARTED marks the command's actual start for admission accounting and spill-state recovery. The
    script's pid goes in RUN_PID first, so the spill probe never removes the folder of a run still going. With `wrap`, the command runs behind it, and a wrapper that is missing or not
    executable there prints the marker's NO_WRAP form instead of starting anything, and one that exits
    FAULT_RC after writing the file WRAP_REFUSED_ENV names prints its WRAP_REFUSED form. With `prio`, it all
    runs behind the host's `nice` and `ionice` (_priority). Behind a wrapper the pinned checks env
    (TTP_CHECKS_ENV_BIN, runnerenv.remote_lines) goes first on PATH again, so a wrapper that puts its own env first never hides it.
    Python's output is unbuffered there (UNBUFFERED, before the check's env, which may set it otherwise).
    Behind a wrapper the command first prints the marker's WRAP_STARTED form: a wrapper that fails before it
    starts the command (its own `set -e` step tripping on a busy host) is then a host fault, not the check's exit."""
    cmd = f"printf '\\n%s%s\\n' {mark} {CHECK_STARTED}\n" + cmd
    if wrap:
        cmd = f"printf '\\n%s%s\\n' {mark} {WRAP_STARTED}\n" + REFRONT + cmd
    # The temp root comes in as $1 (_ttp_s below): a wrapper that resets the environment passes it on.
    # Its own GNUPGHOME there too: a gpg-agent git starts is the run's, and _END stops it by that folder.
    cmd = ('_ttp_t=$1; shift; mkdir -p "$_ttp_t" && mkdir -p -m 700 "$_ttp_t/gnupg"\nexport TMPDIR="$_ttp_t" TMP="$_ttp_t" '
           'TEMP="$_ttp_t" GNUPGHOME="$_ttp_t/gnupg" PYTEST_DEBUG_TEMPROOT="$_ttp_t" GIT_CEILING_DIRECTORIES="${GIT_CEILING_DIRECTORIES:+$GIT_CEILING_DIRECTORIES:}'
           f'$_ttp_t:"{q}/.git\n{cmd}')
    w = " ".join(map(shlex.quote, wrap))
    if wrap:   # the wrapper finds its own files under the account's real HOME; the check runs in the scratch one
        w = f'env HOME="${{{REAL_HOME}:-$HOME}}" {w} env HOME="$HOME" GIT_CEILING_DIRECTORIES="$GIT_CEILING_DIRECTORIES"'
    run = f"{w} bash -e -o pipefail -c {shlex.quote(cmd)} ttp \"$_ttp_s\"".lstrip()
    has, gone = "", ""
    if wrap:
        exe = shlex.quote(wrap[0])
        test = f"[ -f {exe} ] && [ -x {exe} ]" if "/" in wrap[0] else f"command -v {exe} >/dev/null 2>&1"
        has = (f"if ! {{ {test}; }}; then printf '\\n%s%s\\n' {mark} {NO_WRAP}; exit 96; fi\n"
               f"export {WRAP_REFUSED_ENV}={q}/.git/ttp-wrap-refused\n")
        gone = (f"if [ \"$rc\" = 126 ] || [ \"$rc\" = 127 ]; then if ! {{ {test}; }}; then "
                f"printf '\\n%s%s\\n' {mark} {NO_WRAP}; fi; fi\n")
    refused = (f"if [ \"$rc\" = {FAULT_RC} ] && [ -e \"${WRAP_REFUSED_ENV}\" ]; then "
               f"printf '\\n%s%s %s\\n' {mark} {WRAP_REFUSED} \"$(head -n 1 \"${WRAP_REFUSED_ENV}\" | "
               "tr -d '\\r' | cut -c 1-200)\"; fi\n") if wrap else ""
    from . import orphanchecks
    # Who owns the run: once that process is gone, orphanchecks stops what still runs here.
    owner = f"printf '%s\\n' {shlex.quote(orphanchecks.owner_line())} > {orphanchecks.OWNER_FILE}\n"
    # dash runs no EXIT trap when a signal ends the shell (its ssh session hung up, its host stopping it): each
    # of these stops the command and exits, which runs the EXIT trap, so the folder is never left behind.
    stop = ("[ -n \"$pid\" ] && { kill -TERM -$pid 2>/dev/null || kill -TERM $pid 2>/dev/null; }; "
            "[ -n \"$watch\" ] && kill $watch 2>/dev/null; exit")
    traps = "".join(f"trap '{stop} {128 + n}' {sig}\n" for sig, n in (("HUP", 1), ("INT", 2), ("TERM", 15)))
    # A short temp root of the run's own (scratch_dir), made fresh: one already there is not ours, and the
    # run's temp files then go in its own folder.
    scratch = f"_ttp_s={shlex.quote(scratch_dir(shlex.split(q)[0]))}; mkdir -m 700 \"$_ttp_s\" 2>/dev/null || _ttp_s={q}/.git/ttp-temp\n"
    return (f"cd {q} || exit 97\n{scratch}pid=; watch=\n{owner}{UNBUFFERED}{_END.replace('@Q@', q)}{traps}"
            f"{{ echo $$ > {RUN_PID}; }} 2>/dev/null\n"
            f"{exports_}{has}"
            f"if command -v bash >/dev/null 2>&1; then set -- {run}; else set -- {w} sh -e -c {shlex.quote(cmd)} ttp \"$_ttp_s\"; fi\n"
            f"{_priority(prio)}"
            # A background job's stdin is /dev/null unless redirected: the watcher reads ssh's from fd 3.
            "exec 3<&0\n"
            # It also starts with SIGINT and SIGQUIT ignored, which no shell can undo: reset both first.
            "if command -v perl >/dev/null 2>&1; then "
            "set -- perl -e '$SIG{INT}=$SIG{QUIT}=\"DEFAULT\"; exec {$ARGV[0]} @ARGV or exit 127' \"$@\"\n"
            "elif command -v python3 >/dev/null 2>&1; then set -- python3 -c 'import os, signal, sys\n"
            "for s in (signal.SIGINT, signal.SIGQUIT): signal.signal(s, signal.SIG_DFL)\n"
            "os.execvp(sys.argv[1], sys.argv[1:])' \"$@\"\nfi\n"
            "if command -v setsid >/dev/null 2>&1; then setsid \"$@\" </dev/null 3<&- &\n"
            "elif command -v perl >/dev/null 2>&1; then perl -e 'setpgrp(0,0); exec @ARGV or exit 127' \"$@\" </dev/null 3<&- &\n"
            "else \"$@\" </dev/null 3<&- &\nfi\n"
            "pid=$!\n"
            "(cat <&3 >/dev/null; kill -TERM -$pid 2>/dev/null || kill -TERM $pid 2>/dev/null; "
            f"sleep {STOP_GRACE_S}; kill -KILL -$pid 2>/dev/null || kill -KILL $pid 2>/dev/null) >/dev/null 2>&1 &\n"
            "watch=$!\nexec 3<&-\n"
            "wait $pid\nrc=$?\nkill $watch 2>/dev/null\ntrap '' PIPE\n"
            f"{gone}{refused}printf '\\n%s%s\\n' {mark} \"$rc\"\nexit $rc\n")


class _Stop(Exception):
    pass


def upload_slot(host: str, wait_s: float | None = None):
    """One of the UPLOADS_PER_HOST tree copies to `host` from this machine (an flock in the checks slot
    folder, shared by every project here): its open file, held until closed, or None after `wait_s`
    (default UPLOAD_WAIT_S). While it waits it says so every UPLOAD_TELL_S. A slot folder that cannot be
    written caps nothing: a file that is no lock (None is only a timeout)."""
    from . import checkcap
    d = checkcap.slot_dir() / "uploads"
    name = re.sub(r"[^A-Za-z0-9._-]", "_", host)
    end = time.monotonic() + (UPLOAD_WAIT_S if wait_s is None else wait_s)
    told = 0.0
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return open(os.devnull)
    while True:
        for i in range(UPLOADS_PER_HOST):
            try:
                fh = open(d / f"{name}.{i}.lock", "a")
            except OSError:
                return open(os.devnull)
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fh
            except OSError:
                fh.close()
        now = time.monotonic()
        if now >= end:
            return None
        if now - told >= UPLOAD_TELL_S:
            _say(f"waiting for a copy slot to {host}: {UPLOADS_PER_HOST} copies to it from this machine run now")
            told = now
        time.sleep(min(2.0, max(0.05, end - now)))


def scratch_dir(run_dir: str) -> str:
    """The temp root of the check run in `run_dir` (a ttp-check.<id> folder): <SCRATCH_BASE>/ttp-rc-<id>, about 30
    bytes. Under the run's folder, sockets tests made in pytest's temp tree passed the 107-byte AF_UNIX limit."""
    return f"{SCRATCH_BASE}/ttp-rc-{run_dir.rstrip('/').rsplit('/', 1)[-1].removeprefix('ttp-check.')}"


def mktemp_cmd(env=None) -> str:
    """The shell command that makes the run's folder on the host. A run that holds a checks slot here names
    this machine in it: should the host be this machine, its slot counts it there once (checkcap.pool_runs)."""
    from . import checkcap
    tag = checkcap.host_tag() if (os.environ if env is None else env).get(checkcap.HELD_ENV) else ""
    return f'mktemp -d "${{TMPDIR:-/tmp}}/ttp-check.{tag}XXXXXXXX"'


def _stop(_sig, _frame) -> None:
    raise _Stop()


def guarded_tmp() -> str:
    """The check's configured scratch folder, recreated if removed, or "" when none is configured."""
    from . import checkdirs, glmguard, pyaudit
    scratch = tempfile.tempdir or next((os.environ.get(k, "") for k in ("TMPDIR", "TMP", "TEMP")
                                        if os.environ.get(k)), "")
    allocated = os.environ.get("TTP_CHECKS_TMP_FD") and os.environ.get("TTP_CHECK_OUTPUT_DIR")
    try:
        managed = checkdirs.scratch(dict(os.environ))
    except OSError:
        managed = None
    if managed:
        scratch = managed
    elif not allocated:
        try:
            run_dir = json.loads(os.environ.get(pyaudit.POLICY_ENV) or "{}")["glm"]["run_dir"]
            scratch = glmguard.scratch_env(run_dir, os.environ)["TMPDIR"]
        except (ValueError, KeyError, TypeError, OSError):
            pass
    if scratch:
        # A managed scratch is made without following links, 0700; an unmanaged inherited TMPDIR may go through one.
        checkdirs.writable(scratch, create=True) if allocated else os.makedirs(scratch, exist_ok=True)
        tempfile.tempdir = scratch
    return scratch


def _harness_fault(host: str, e: Exception) -> int:
    if GUARD_WORDS in str(e):   # a guard refusal, also one a local OSError quotes (a run folder it could not make)
        return _fault(host, f"{GUARD_REFUSED}: {(str(e).strip().splitlines() or [''])[0][:FAULT_TEXT_MAX]}")
    return _fault(host, f"{HARNESS_FAULT} ({type(e).__name__}: {str(e)[:FAULT_TEXT_MAX]})")


def probe_wrap(host: str, wrap: tuple[str, ...], env: dict | None = None) -> dict:
    """Cheaply probe a host-resolved wrapper before staging. A project-relative wrapper is not probed: only the
    staged commit holds it and its repository context. Only an absent-executable marker, checked again after a
    126/127 exit, is missing; another exit stays inconclusive unless it uses the refusal protocol.
    `env`: the check's exports, so a bare name resolves as there."""
    if not wrap:
        return {}
    if "/" in wrap[0] and not wrap[0].startswith(("/", "~")):
        return {}   # only the staged commit supplies a project wrapper and its repository context
    exe = shlex.quote(wrap[0])   # quoted as the staged run quotes it, so both read one wrapper the same
    test = f"[ -f {exe} ] && [ -x {exe} ]" if "/" in wrap[0] else f"command -v {exe} >/dev/null 2>&1"
    run = " ".join([exe, *(shlex.quote(w) for w in wrap[1:]), "sh", "-c", ":"])
    refused = '"${TMPDIR:-/tmp}/ttp-wrap-probe.$$.refused"'
    missing = "ttp-wrap-probe-missing"
    script = (exports(env or {}) + f"if ! {{ {test}; }}; then printf '%s\\n' {missing}; exit 127; fi\n"
              f"export {WRAP_REFUSED_ENV}={refused}; rm -f \"${WRAP_REFUSED_ENV}\"; "
              "trap 'rm -f \"$TTP_WRAP_REFUSED\"' EXIT\n"
              f"env HOME=\"${{{REAL_HOME}:-$HOME}}\" {run} >/dev/null 2>&1; rc=$?\n"
              f"if [ \"$rc\" = 126 ] || [ \"$rc\" = 127 ]; then if ! {{ {test}; }}; then printf '%s\n' {missing}; fi; fi\n"
              f"if [ \"$rc\" = {FAULT_RC} ] && [ -e \"${WRAP_REFUSED_ENV}\" ]; then head -n 1 \"${WRAP_REFUSED_ENV}\"; "
              f"exit {FAULT_RC}; fi\n"
              f"if [ \"$rc\" = {FAULT_RC} ]; then exit {FAULT_RC + 1}; fi\n"
              "exit $rc")
    try:
        r = subprocess.run(_ssh(host, script), capture_output=True, text=True, timeout=WRAP_PROBE_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError):
        return {}   # inconclusive: the staged attempt's link retries and guard handling decide
    if r.returncode == 0:
        return {"state": "ok", "why": ""}
    if r.returncode == FAULT_RC:
        why = r.stdout.strip()
        return {"state": "busy", "why": why or "its spill wrapper refused the run"}
    if missing in r.stdout.splitlines():
        return {"state": "fail", "why": "the spill wrapper is missing"}
    return {}


def missing_condition(why: str, wrap: tuple[str, ...]) -> str:
    """The missing-wrapper fact's condition when `why` (wrap_fault) says `wrap` is missing, else ""."""
    return _wrap_condition(wrap) if wrap and WRAP_MISSING_SAID in why else ""


def _wrap_condition(wrap: tuple[str, ...]) -> str:
    import hashlib
    from . import machine_ledger
    return machine_ledger.WRAP_MISSING + hashlib.sha1(shlex.join(wrap).encode()).hexdigest()[:12]


def _command_started(host: str, spill: str, wrap: tuple[str, ...]) -> None:
    """The staged command really started: record admission and clear only state older than this start."""
    from . import checkspill, gatetime
    now = time.time()
    gatetime.admission_started()
    checkspill.busy_clear(host, now)
    if spill:
        _wrap_fact(spill, host, wrap, False, now)


def _wrap_fact(spill: str, host: str, wrap: tuple[str, ...], missing: bool,
               admitted_at: float | None = None) -> None:
    """Maintain one informational condition per host and wrapper; clear only a fact older than admission."""
    from . import machine_ledger, project
    condition = _wrap_condition(wrap)
    try:
        by = project.Project(spill).name
        if missing:
            machine_ledger.report(by, host, condition,
                                  f"the checks spill wrapper {shlex.join(wrap)!r} is missing or not executable")
        else:
            machine_ledger.report(by, host, condition, cleared=True, not_after=admitted_at)
    except (OSError, TypeError, ValueError):
        pass


def main(args: list[str]) -> int:
    host, env, commit, wrap, py, literal, spill = "", {}, "", (), [], {}, ""
    while args and args[0] != "--":
        flag, value, args = args[0], args[1] if len(args) > 1 else "", args[2:]
        if flag == "--host":
            host = value
        elif flag == "--env":
            env = json.loads(value or "{}")
        elif flag == "--commit":
            commit = value
        elif flag == "--wrap":
            wrap = tuple(str(w) for w in json.loads(value or "[]"))
        elif flag == "--py":
            py = [str(f) for f in json.loads(value or "[]")]
        elif flag == "--literal":
            literal = json.loads(value or "{}")
        elif flag == "--spill":
            spill = value
    try:
        guarded_tmp()
    except OSError as e:
        return _harness_fault(host, e)
    cmd = " ".join(args[1:])
    if host_problem(host) or host == LOCAL or env_problem(env) or env_problem(literal) or not cmd:
        _say(f"usage: --host <ssh alias> [--env <json>] -- <command> "
             f"({host_problem(host) or env_problem(env) or env_problem(literal)})")
        return 2
    from . import testslots   # a fixed `-n N` above the host's worker grant (checkspill.workers_env) is lowered to it
    cmd = testslots.clamp_for(cmd, literal)
    mark = f"ttp-remote-rc:{secrets.token_hex(8)}:"
    from . import checkspill
    # A spill host builds the env only where the project lets it (checks.spill_install); a check host always may.
    build = not spill or checkspill.may_install(checkspill.config_of(spill))
    try:   # the pinned Python env there, as here (runnerenv): no env, no run (NO_ENV)
        from . import runnerenv
        extra = shipped(py, literal) + runnerenv.remote_lines(os.environ.get(runnerenv.LOCK_ENV), ENV_DIR,
                                                               f"printf '\\n%s%s\\n' {mark} {NO_ENV}; exit 95", build)
    except OSError as e:
        _say(f"cannot read a file to copy there: {e}")
        return 2
    # A paused host may be lent to others: no ssh to it until the pause lifts.
    if why := paused(host):
        return _fault(host, why)
    # A spill host taken off the project's list since the run picked it gets no new check: a later check of a
    # long run starts only where the list still allows it (the fault reruns it elsewhere).
    if spill and (why := checkspill.off_list(spill, host) or checkspill.yield_why(spill, host, log=True)):
        return _fault(host, why)
    if spill and wrap and (probe := probe_wrap(host, wrap, env)):
        if probe["state"] == "busy":
            return _fault(host, f"the spill wrapper {wrap[0]!r} refused the run there {WRAP_SETTING}: {probe['why']} "
                                f"(exit {FAULT_RC} and {WRAP_REFUSED_ENV}), so the check did not run there")
        if probe["state"] == "fail":
            _wrap_fact(spill, host, wrap, True)
            return _fault(host, f"the spill wrapper {wrap[0]!r} {WRAP_MISSING_SAID} {WRAP_SETTING}, "
                                "so the check did not run there")
    # The commit given, never the checkout's HEAD in its place: that may have moved since the run began.
    top = _git("rev-parse", "--show-toplevel")
    head = "" if commit.startswith("-") else _git("rev-parse", "--verify", "-q", f"{commit or 'HEAD'}^{{commit}}")
    if not top or not head:
        _say(f"no commit {commit[:12]} in this checkout; nothing to copy" if commit and top
             else "not in a git checkout with a commit; nothing to copy")
        return 2
    from . import gitmemo
    gitmemo.forget_repo()   # every later git call names `top` or its scratch repository
    return _run_tries(host, top, head, env, extra, cmd, mark, wrap, build, spill)


def _run_tries(host, top, head, env, extra, cmd, mark, wrap, build, spill) -> int:
    """Runs the check there: again on a connection of its own when ssh's shared one refuses a session (MUX_BACKOFF_S),
    and once from the start when ssh ended mid-run; the last failed try is the one environment fault."""
    why, waits, dropped = "", [None, *MUX_BACKOFF_S], False
    while waits:
        try:
            rc, why = _attempt(host, top, head, env, extra, cmd, mark, wrap, waits.pop(0), build, spill)
        except _Stop:
            return STOP_RC
        except Exception as e:   # staging or cleanup here failed; the remote command's own exit is returned above
            return _harness_fault(host, e)
        if why.startswith(DROP):   # the link dropped mid-run: the check runs once more from the start
            if dropped:
                return _fault(host, why[len(DROP):] + ", also when the check ran again")
            dropped = True
            _say(f"{why[len(DROP):]}: running the check again from the start on a connection of its own")
            waits.insert(0, 0)
            continue
        if not why:
            return rc
        if waits:
            _say(f"ssh's shared connection to {host} refused a session ({MUX_REFUSED}): trying again "
                 f"in {waits[0]} s on a connection of its own")
    return _fault(host, f"{why}; ssh's shared connection refused a session ({MUX_REFUSED}) on each of "
                        f"{1 + len(MUX_BACKOFF_S)} tries")


def _copy_timeout_s() -> float:
    """SETUP_TIMEOUT_S, or less with COPY_TIMEOUT_ENV (the tests' fake slow host): never more."""
    try:
        return min(SETUP_TIMEOUT_S, float(os.environ.get(COPY_TIMEOUT_ENV) or SETUP_TIMEOUT_S))
    except ValueError:
        return SETUP_TIMEOUT_S


def _refused(text: str | bytes) -> bool:
    return MUX_REFUSED in (text.decode(errors="replace") if isinstance(text, bytes) else text or "")


MIRRORS = "check-mirrors"   # under the host's tt-project folder (${TTP_HOME:-$HOME/.tt-project}), beside checks-env
MIRROR_MARK, BASE_MARK = "ttp-mirror:", "ttp-base:"   # the probe's lines naming the mirror and its base refs
MIRROR_RE = re.compile(r"/[A-Za-z0-9._/+@-]*/" + MIRRORS + r"/[0-9a-f]{16}\.git")
LINK, MUX = "link:", "mux:"   # a copy step's why: the link's fault, ssh's shared connection refusing a session
DROP = "drop:"   # an attempt's why: ssh ended mid-run with exit 255 (the check reruns once, main)
PROGRESS_S = 30     # a copy prints how far it got this often, so the checks' silence limit never stops a live one
STALL_S = 300       # ... and one whose progress has not moved this long is the link's fault (ssh's window,
                    # a few MB written at once, drains at the link's pace after the last byte moves)
SEED_STEP = 500     # first-parent commits per bundle while a mirror catches up: each lands, the next resumes there
BASE_KEEP = 20      # base refs a mirror keeps (the newest)
CHECK_REF_AGE_S = 2 * 86400   # a check ref left this long (a killed run) is removed
MIRROR_AGE_D = 30   # a mirror unused this many days is removed


def _knob(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return float(default)


def mirror_key(top: str, head: str) -> str:
    """The repository's identity on a check host: its root commits, the same in every clone of it."""
    roots = sorted(_git("-C", top, "rev-list", "--max-parents=0", head).split())
    return hashlib.sha256(" ".join(roots).encode()).hexdigest()[:16] if roots else ""


def _mirror_probe(key: str) -> str:
    """The host's side, after mktemp: makes the bare mirror of the repository keyed `key` (mirror_key) when
    git is there, and prints its path and its newest base refs. Prints nothing (never fails) without git."""
    if not key:
        return "true"
    return (f'if git --version >/dev/null 2>&1; then m="${{TTP_HOME:-$HOME/.tt-project}}/{MIRRORS}/{key}.git"; '
            'if { [ -f "$m/HEAD" ] || { mkdir -p "$m" && git init -q --bare "$m"; }; } >/dev/null 2>&1 '
            '&& m=$(cd "$m" && pwd -P) && [ "$(git -C "$m" rev-parse --is-bare-repository 2>/dev/null)" = true ]; '
            f'then touch "$m"; echo "{MIRROR_MARK}$m"; git -C "$m" for-each-ref --sort=-committerdate --count=50 '
            f"--format='{BASE_MARK}%(objectname)' refs/heads/base 2>/dev/null; fi; fi; true")


def _mirror_cleanup(mirror: str, ref: str) -> str:
    """The host's side after a check: its ref goes; so do check refs a killed run left, base refs past the
    newest BASE_KEEP and mirrors unused for MIRROR_AGE_D days. gc (auto) runs only while no check holds a ref."""
    m = shlex.quote(mirror)
    return ("{ " f"m={m}; git -C \"$m\" update-ref -d {shlex.quote(ref)}; now=$(date +%s); "
            "git -C \"$m\" for-each-ref --format='%(refname)' refs/heads/check | while read -r r; do "
            "t=${r##*/}; t=${t%%-*}; case $t in ''|*[!0-9]*) continue;; esac; "
            f"[ $((now - t)) -gt {CHECK_REF_AGE_S} ] && git -C \"$m\" update-ref -d \"$r\"; done; "
            "git -C \"$m\" for-each-ref --sort=-committerdate --format='%(refname)' refs/heads/base "
            f"| tail -n +{BASE_KEEP + 1} | while read -r r; do git -C \"$m\" update-ref -d \"$r\"; done; "
            "[ -n \"$(git -C \"$m\" for-each-ref refs/heads/check)\" ] || git -C \"$m\" gc --auto --quiet; "
            f"find \"${{m%/*}}\" -mindepth 1 -maxdepth 1 -name '*.git' -type d -mtime +{MIRROR_AGE_D} "
            "-exec rm -rf {} +; true; } >/dev/null 2>&1")


def _checkout_script(q: str, mirror: str, ref: str, head: str) -> str:
    """The host's side once `head` is in its mirror at `ref`: a --shared clone of it checked out at `head` in
    the run's folder `q` (a fresh one: the objects stay in the mirror), and `head` kept as a base ref there."""
    m, branch = shlex.quote(mirror), shlex.quote(ref[len("refs/heads/"):])
    return (f"set -e; cd {q}; git clone -q --shared --no-checkout --no-tags --single-branch --branch {branch} {m} .; "
            f"git -c advice.detachedHead=false checkout -q --detach {head}; "
            f'[ "$(git rev-parse HEAD)" = {head} ]; '
            f"git -C {m} update-ref refs/heads/base/{head} {head} >/dev/null 2>&1 || true")


def _watch(proc, progress, label: str, deadline: float, stall_s: float | None) -> str:
    """Waits for `proc`, printing `progress()` every PROGRESS_S s: "" once it ended, else LINK and why after
    killing it when it overran `deadline` (monotonic) or its progress has not moved for `stall_s` s."""
    start = moved = time.monotonic()
    seen, every = progress(), _knob("TTP_REMOTE_PROGRESS_S", PROGRESS_S)
    say = start + every
    try:
        while proc.poll() is None:
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            now, cur = time.monotonic(), progress()
            if cur != seen:
                seen, moved = cur, now
            why = (f"{label} overran its limit after {now - start:.0f} s" if now >= deadline else
                   f"{label} stalled: nothing moved for {now - moved:.0f} s" if stall_s and now - moved >= stall_s
                   else "")
            if why and proc.poll() is None:
                return f"{LINK}{why} ({cur or 'nothing yet'})"
            if now >= say:
                _say(f"{label}: {cur or 'started'} ({now - start:.0f} s)")
                say = now + every
        return ""
    finally:
        if proc.poll() is None:
            try:   # its own process group (start_new_session): what ssh started here goes with it
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()


def _tail(f) -> str:
    f.seek(0)
    return f.read().decode(errors="replace")


def _host_step(host: str, script: str, direct: bool, deadline: float, label: str, said: list | None = None) -> str:
    """Runs `script` on the host: "", or why it failed (LINK: ssh's, MUX: its shared connection refused).
    `said` gets what it printed."""
    guarded_tmp()
    with tempfile.TemporaryFile() as out:
        # own session: _watch's finally kills the group (os.killpg), so what ssh started goes with it
        proc = subprocess.Popen(_ssh(host, script, direct), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                start_new_session=True)
        why = _watch(proc, lambda: "", label, deadline, None)
        text = _tail(out)
    if said is not None:
        said.append(text)
    last = (text.strip().splitlines() or [""])[-1][:200]
    if why or proc.returncode == 0:
        return why
    if proc.returncode == 255:
        return (MUX if _refused(text) else LINK) + f"{label} failed (ssh exit 255: {last})"
    return f"{label} failed (exit {proc.returncode}: {last})"


SEED_RE = re.compile(r"/[A-Za-z0-9._/+@-]+")


def seed_path(host: str) -> str:
    """The clone already on `host` its new mirror is seeded from (`delivery.checks_seed`: {host: absolute
    path}), so the first copy from here sends only what that clone lacks; "" when none is named."""
    from . import testslots
    seeds = ((testslots._cfg() or {}).get("delivery") or {}).get("checks_seed")
    path = seeds.get(host) if isinstance(seeds, dict) else None
    return path if isinstance(path, str) and SEED_RE.fullmatch(path) and ".." not in path else ""


SEED_SAMPLE = 25    # every this many first-parent commits of the head, one is asked for in a freshly seeded mirror


def _seed_script(mirror: str, seed: str, ours: list[str]) -> str:
    """The host's side: fetches the seed clone's branches into the mirror (refs/seed/; a plain fetch from
    that path reads it and never writes there), then makes the newest of `ours` (commits of the head here,
    newest first) the mirror has a base ref and prints it. Its own commits may differ from ours (a rebase
    rewrites them): only one both sides have saves a copy."""
    m = shlex.quote(mirror)
    return (f"set -e; s={shlex.quote(seed)}; git -C \"$s\" rev-parse -q --verify HEAD >/dev/null; "
            f"git -C {m} fetch -q --no-tags --no-write-fetch-head \"$s\" '+refs/heads/*:refs/seed/heads/*' "
            f"'+refs/remotes/*:refs/seed/remotes/*'; for c in {' '.join(ours)}; do "
            f"if git -C {m} cat-file -e \"$c^{{commit}}\" 2>/dev/null; then "
            f"git -C {m} update-ref refs/heads/base/$c $c; echo \"{BASE_MARK}$c\"; break; fi; done")


def _objects(top: str) -> str:
    return str(Path(_git("-C", top, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "objects")


def _copy_argv(host: str, script: str, direct: bool, compress: bool) -> list[str]:
    """The ssh that takes a bulk copy (a bundle, a tree): the one place its connection is chosen."""
    return _ssh(host, script, direct, compress=compress)


def _copy(host, source: list[str], script: str, direct: bool, deadline: float, label: str,
          compress: bool = False) -> tuple[int, int, str, str]:
    """Every bulk copy to a host: `source`'s output streamed into `script` there, printing the bytes sent
    every PROGRESS_S s; killed at `deadline` or after STALL_S s with nothing sent. (source's exit, ssh's
    exit, LINK and why when killed else "", the host's output)."""
    sent = [0]
    guarded_tmp()
    with tempfile.TemporaryFile() as out:
        src = subprocess.Popen(source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        # own session: _watch's finally kills the group (os.killpg), so what ssh started goes with it
        proc = subprocess.Popen(_copy_argv(host, script, direct, compress), stdin=subprocess.PIPE, stdout=out,
                                stderr=out, start_new_session=True)
        pumper = threading.Thread(target=_pump, args=(src.stdout, proc.stdin, sent), daemon=True)
        t0 = time.monotonic()
        pumper.start()
        why = _watch(proc, lambda: f"{sent[0] / 1e6:.2f} MB sent", label, deadline,
                     _knob("TTP_REMOTE_COPY_STALL_S", STALL_S))
        if why:   # the link to that host is slow or stalled: its fault names it, and that host is kept off the rerun
            why = f"{LINK}{COPY_TIMEOUT}: {why[len(LINK):]}"
        if why or proc.returncode:
            src.kill()
        pumper.join(timeout=10)
        src.wait()
        text = _tail(out)
    if not why and proc.returncode == 0 and src.returncode == 0:
        _say(f"{label}: done in {time.monotonic() - t0:.0f} s ({sent[0] / 1e6:.2f} MB)")
    return src.returncode, proc.returncode, why, text


def _send_bundle(host, top, sha, dst, have, mirror, direct, deadline) -> str:
    """A git bundle of `sha` without what reaches from `have` (commits the host's mirror holds), streamed
    over ssh into a file beside the mirror and fetched from there to `dst`: only objects it lacks travel.
    The bundle is made in a scratch repository borrowing this one's objects, so no ref here moves."""
    label = f"sending {sha[:12]} to {host}'s mirror"
    m = shlex.quote(mirror)
    incoming = shlex.quote(f"{mirror}.in-{secrets.token_hex(6)}.bundle")
    script = (f"set -e; umask 077; f={incoming}; trap 'rm -f \"$f\"' EXIT; cat > \"$f\"; "
              f"git -C {m} fetch -q --no-tags --no-write-fetch-head \"$f\" refs/heads/ttp-send:{shlex.quote(dst)}"
              # another check seeding the same step got there first: its commit is what this one needs
              + (f" || git -C {m} cat-file -e {sha}^{{commit}}" if dst.startswith("refs/heads/base/") else ""))
    guarded_tmp()
    with tempfile.TemporaryDirectory(prefix="ttp-bundle.") as scratch:
        step, r = "init", subprocess.run(["git", "init", "-q", "--bare", scratch], capture_output=True, text=True)
        if not r.returncode:
            Path(scratch, "objects", "info", "alternates").write_text(_objects(top) + "\n")
            step, r = "update-ref", subprocess.run(["git", "--git-dir", scratch, "update-ref", "refs/heads/ttp-send",
                                                    sha], capture_output=True, text=True)
        if r.returncode:   # git's own words, never a bare exit code
            return f"{label} failed (git {step} exit {r.returncode}: {' '.join(r.stderr.split())[:200]})"
        src_rc, rc, why, text = _copy(host, ["git", "--git-dir", scratch, "bundle", "create", "-q", "-",
                                             "refs/heads/ttp-send", *(["--not", *have] if have else [])],
                                      script, direct, deadline, label)
    if why:
        return why
    last = (text.strip().splitlines() or [""])[-1][:200]
    if rc == 255:
        return (MUX if _refused(text) else LINK) + f"{label} failed (ssh exit 255: {last})"
    if src_rc or rc:
        return f"{label} failed (bundle exit {src_rc}, host exit {rc}: {last})"
    return ""


def _pump(src, dst, sent) -> None:
    """Copies `src` to `dst` (closing both), counting bytes in sent[0]: a copy's progress."""
    try:
        while chunk := src.read(65536):
            dst.write(chunk)
            sent[0] += len(chunk)
    except (OSError, ValueError):
        pass
    finally:
        src.close()
        try:
            dst.close()
        except OSError:
            pass


def _push(host, top, head, mirror, ref, bases, direct, deadline) -> str:
    """Puts `head` in the host's mirror at `ref`. A mirror far behind (a new one) catches up first in steps of
    SEED_STEP first-parent commits, each kept as a base ref: a copy cut short resumes from the last step."""
    have = []
    if bases:
        r = subprocess.run(["git", "-C", top, "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                           input="\n".join(bases) + "\n", capture_output=True, text=True)
        have = [ln.split()[0] for ln in r.stdout.splitlines() if ln.endswith(" commit")]
    behind = _git("-C", top, "rev-list", "--first-parent", "--reverse", head, "--not", *have).split()
    if not behind:   # the mirror has it: a ref to it is all the check needs
        return _host_step(host, f"git -C {shlex.quote(mirror)} update-ref {shlex.quote(ref)} {head}", direct, deadline,
                          f"marking {head[:12]} in {host}'s mirror")
    step = max(1, int(_knob("TTP_REMOTE_SEED_STEP", SEED_STEP)))
    steps = [behind[i] for i in range(step - 1, len(behind) - 1, step)]
    if steps:
        _say(f"{host}'s mirror lacks {len(behind)} commits: sending them in {len(steps) + 1} steps")
    for sha, dst in [*((s, f"refs/heads/base/{s}") for s in steps), (head, ref)]:
        if why := _send_bundle(host, top, sha, dst, have, mirror, direct, deadline):
            return why
        have = [*have, sha]
    return ""


def _archive(host, top, head, q, direct, deadline) -> tuple[int, str]:
    """The tree of `head` over a compressed ssh into the run's folder `q` (emptied first), made a git checkout
    when the host has git: (0, ""), (2, "") when git archive failed here, else (0, why) as _host_step."""
    setup = f"set -e; rm -rf {q}; mkdir -m 700 {q}; cd {q}; tar -xf -"
    init = (f"set -e; cd {q}; if git --version >/dev/null 2>&1; then git -c init.defaultBranch=main init -q; "
            "git add -A -f .; git -c user.name=ttp -c user.email=ttp@localhost -c commit.gpgsign=false commit -q "
            f"--no-verify --allow-empty -m {shlex.quote('ttp check of ' + head)}; fi")
    src_rc, rc, why, text = _copy(host, ["git", "-C", top, "archive", "--format=tar", head], setup, direct, deadline,
                                  f"sending {head[:12]}'s tree to {host} (transfer; ssh compresses it)", compress=True)
    if why:
        return 0, why
    if rc != 0:
        why = (f"cannot unpack the tree there (transfer) (exit {rc}: "
               f"{(text.strip().splitlines() or [''])[-1][:200]})")
        return 0, (MUX + why if rc == 255 and _refused(text) else why)
    if src_rc != 0:
        _say(f"git archive of {head[:12]} failed (exit {src_rc})")
        return 2, ""
    label = f"making {head[:12]}'s tree a git checkout on {host} (setup)"
    t0 = time.time()
    why = _host_step(host, init, direct, deadline, label)
    if not why:
        _say(f"{label}: done in {time.time() - t0:.0f} s")
    return 0, why


def _list_watch(proc: subprocess.Popen, spill: str, host: str, taker: dict | None = None) -> list[str]:
    """For a spilled check (`spill`: its project), a thread that closes ssh's stdin, which stops the command
    on `host`, once checkspill.off_list says the host left the project's list or checkspill.yield_why says a
    device job waits for it; the list it returns then holds why. `taker`, when given, is filled with that job
    (checkspill.yield_taker) and `at`, the time it fired, for a yield."""
    why: list[str] = []
    if not spill:
        return why
    from . import checkspill
    try:
        every = max(0.05, min(LIST_CHECK_S, float(os.environ.get(LIST_CHECK_ENV) or LIST_CHECK_S)))
    except ValueError:
        every = LIST_CHECK_S

    def watch():
        while proc.poll() is None:
            time.sleep(every)
            if proc.poll() is None and (gone := checkspill.off_list(spill, host) or checkspill.yield_why(spill, host)):
                why.append(gone)
                if taker is not None and not checkspill.off_list(spill, host):
                    taker.update(checkspill.yield_taker(spill, host), at=time.time())
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
                return
    threading.Thread(target=watch, daemon=True).start()
    return why


def _attempt(host, top, head, env, extra, cmd, mark, wrap, wait, build=True, spill="") -> tuple[int, str]:
    """One try of the check on `host` (main), after `wait` s on a connection of its own when given:
    (exit code, ""), or (FAULT_RC, why) when ssh failed after its shared connection refused a session, or
    (FAULT_RC, DROP + why) when ssh ended mid-run with exit 255 (no fault line yet: main decides)."""
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, _stop)
    direct = wait is not None
    tmp, proc, cleanup_ref, slot = "", None, None, None
    guarded_tmp()
    try:
        if direct:
            time.sleep(wait)
        if (slot := upload_slot(host)) is None:
            return _fault(host, f"{UPLOADS_PER_HOST} tree copies to it from this machine were still running "
                                f"after {UPLOAD_WAIT_S} s"), ""
        key = mirror_key(top, head)
        # The first login: one that fails goes again on a connection of its own after each LINK_RETRY_S wait (login).
        made, why = login(host, f"{mktemp_cmd()} && {{ {_mirror_probe(key)}; }}", direct)
        if made is None:
            return _fault(host, why + ("" if sshagent.WHY in why else ", also when tried again")), ""
        lines = made.stdout.strip().splitlines()
        tmp = lines[0].strip() if lines else ""
        if made.returncode != 0 or not _TMP.fullmatch(tmp):
            tmp = ""
            why = (f"cannot make a temporary directory there (ssh exit {made.returncode}: "
                   f"{(made.stderr.strip().splitlines() or [''])[-1][:200]})")
            if made.returncode == 255 and _refused(made.stderr):
                return FAULT_RC, why
            if made.returncode == 255 and sshagent.locked(made.stderr):
                why = f"ssh failed: {sshagent.WHY}"
            elif made.returncode == 255:
                why += ", also when tried again" + agent_hint(host, made.stderr)
            return _fault(host, why), ""
        mirror = next((ln[len(MIRROR_MARK):] for ln in lines if ln.startswith(MIRROR_MARK)), "")
        bases = [ln[len(BASE_MARK):] for ln in lines if ln.startswith(BASE_MARK)]
        odd_mirror = ""
        if mirror and not MIRROR_RE.fullmatch(mirror):
            odd_mirror, mirror = mirror, ""
        _say(f"checking {head[:12]} on {host} in {tmp}")
        q = shlex.quote(tmp)
        deadline = time.monotonic() + min(_knob("TTP_REMOTE_COPY_LIMIT_S", SETUP_TIMEOUT_S), _copy_timeout_s())
        tree_copy = _knob("TTP_REMOTE_TREE_COPY", 0) == 1
        copied = False
        if mirror and not bases and (seed := seed_path(host)):   # a new mirror: from the clone there first
            said: list = []
            ours = _git("-C", top, "rev-list", "--first-parent", head).split()[::int(_knob("TTP_REMOTE_SEED_SAMPLE",
                                                                                         SEED_SAMPLE)) or 1]
            why = _host_step(host, _seed_script(mirror, seed, ours[:2000]), direct, deadline,
                             f"seeding {host}'s mirror from {seed} there", said)
            if why.startswith(MUX):
                return FAULT_RC, why[len(MUX):]
            if why.startswith(LINK):
                return _fault(host, _staged(why[len(LINK):])), ""
            bases = [ln.strip()[len(BASE_MARK):] for ln in "".join(said).splitlines()
                     if ln.strip().startswith(BASE_MARK)]
            _say(f"{why}; sending the whole history instead" if why else
                 f"seeded {host}'s mirror from {seed}" + ("" if bases else ": it has none of this history"))
        if mirror:
            ref = f"refs/heads/check/{int(time.time())}-{secrets.token_hex(6)}"
            why = _push(host, top, head, mirror, ref, bases, direct, deadline)
            if not why:
                cleanup_ref = (mirror, ref)
                why = _host_step(host, _checkout_script(q, mirror, ref, head), direct, deadline,
                                 f"checking {head[:12]} out of its mirror there")
            copied = not why
            if why.startswith(MUX):
                return FAULT_RC, why[len(MUX):]
            if why.startswith(LINK):
                return _fault(host, _staged(why[len(LINK):])), ""
            if why and not tree_copy:
                return _fault(host, f"the copy into its mirror failed ({why})"), ""
            if why:
                _say(f"the mirror copy failed ({why}); sending the tree compressed instead")
        if not copied and not tree_copy:   # trees go box to box, never from here, unless the project allows it
            return _fault(host, (f"its mirror path {odd_mirror[:200]!r} " + (
                                 "has a character other than letters, digits and . _ / + @ -, so it is not used"
                                 if re.search(rf"/{MIRRORS}/[0-9a-f]{{16}}\.git", odd_mirror) else
                                 f"is not under {MIRRORS}/<16 hex>.git in the host's tt-project folder, so it is not used")
                                 if odd_mirror else "no usable git there for its mirror")
                          + ", and tree copies from here are off (TTP_REMOTE_TREE_COPY=1 allows them)"), ""
        if not copied:   # no mirror there (no usable git there), or it failed: the tree, compressed
            rc, why = _archive(host, top, head, q, direct, deadline)
            if why.startswith(MUX):
                return FAULT_RC, why[len(MUX):]
            if why:
                return _fault(host, _staged(why[len(LINK):]) if why.startswith(LINK) else why), ""
            if rc:
                return rc, ""
        slot.close()   # its copy is in: the next one to this host may start
        from . import testslots
        cfg = testslots._cfg()
        script = _run_script(q, exports(env) + extra, cmd, mark, wrap, testslots.priority_args(cfg))
        if not _TOLD.get("prio"):   # the priority it runs at there, with its settings: once per run, not per retry
            _say(testslots.priority_line(cfg, host))
            _TOLD["prio"] = True
        # A device-tagged box's lock is held for the suite's run only, and freed the moment it ends.
        from . import checkspill
        free, hold = checkspill.box_run_hold(spill, host, f"{host} suite") if spill else (True, None)
        if not free:
            checkspill.yield_held(spill, host)
            return _fault(host, f"a device job holds the box's lock; {checkspill.GIVES_WAY}"), ""
        # stdin stays open after the script: its end on the host (we stopped, died or lost ssh) stops the command.
        argv, fed = _ssh_fed(host, script, direct)
        guarded_tmp()
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            proc.stdin.write(fed.encode())
            proc.stdin.flush()
        except OSError:   # ssh already gone: what it printed says why
            pass
        taker: dict = {}
        dropped = _list_watch(proc, spill, host, taker)
        rc, held, no_wrap, refused, wrap_refused, timing = None, b"", False, False, False, False
        started = not wrap   # behind a wrapper: once the command printed the WRAP_STARTED marker
        out = sys.stdout.buffer
        for raw in iter(proc.stdout.readline, b""):
            text = raw.decode(errors="replace").strip()
            refused = refused or _refused(text)
            timing = timing or bool(TIMING.search(text))
            if text.startswith(mark) and text[len(mark):].isdigit():
                rc = int(text[len(mark):])
                held = b""   # the blank line printed before the marker is ours
                continue
            if text.startswith(mark + WRAP_REFUSED):   # the wrapper's reason after it, if it wrote one
                wrap_refused, held = " ".join(text[len(mark + WRAP_REFUSED):].split()) or True, b""
                continue
            if text == mark + WRAP_STARTED:
                started, held = True, b""
                continue
            if text == mark + CHECK_STARTED:
                held = b""
                _command_started(host, spill, wrap)
                continue
            if text in (mark + NO_WRAP, mark + NO_ENV):
                no_wrap, held = text[len(mark):], b""
                continue
            if held:
                out.write(held)
            held = raw if raw in (b"\n", b"\r\n") else b""
            if not held:
                out.write(raw)
            out.flush()
        proc.wait()
        if hold is not None:
            hold.close()
        if taker.get("at"):   # the box's lock is free now: the yield's proof (checkspill.YIELDS_FILE)
            checkspill.yield_add(spill, host, taker, time.time() - taker["at"])
        if dropped:
            return _fault(host, f"{dropped[0]}; its run there was stopped"), ""
        if no_wrap == NO_ENV and not build:   # this project's setting, not the host's fault: no mark for others
            from .runnerenv import NO_INSTALL
            from . import checkspill   # off this project's pool, so its next checks do not pick it again
            checkspill.no_install_off(spill, host)
            return _fault(host, f"{NO_INSTALL} there, so the check did not run"), ""
        if no_wrap == NO_ENV:
            why = ("the checks' pinned Python env could not be made there (its error is above), "
                   "so the check did not run (never with that host's user site)")
            from . import checkspill
            checkspill.down_add(host, why)
            return _fault(host, why), ""
        if rc is not None:   # its env step passed there: a mark from an earlier failure no longer holds
            from . import checkspill
            checkspill.down_clear(host)
            checkspill.clear_backoff(host)
        if no_wrap and not started:   # a vanished wrapper matters only before its command started
            if spill:
                _wrap_fact(spill, host, wrap, True)
            return _fault(host, f"the spill wrapper {wrap[0]!r} {WRAP_MISSING_SAID} {WRAP_SETTING}, "
                                "so the check did not run (never unwrapped)"), ""
        if rc is None:
            why = f"ssh ended before the command reported its exit code (ssh exit {proc.returncode})"
            if proc.returncode == 255:
                return FAULT_RC, (why if refused else DROP + why)
            return _fault(host, why), ""
        if rc == FAULT_RC and wrap_refused:
            said = f": {wrap_refused}" if isinstance(wrap_refused, str) else ""
            return _fault(host, f"the spill wrapper {wrap[0]!r} refused the run there {WRAP_SETTING}{said} (exit "
                                f"{FAULT_RC} and {WRAP_REFUSED_ENV}; its reason, if any, is above), so the check did not "
                                "run there"), ""
        if rc and not started:
            return _fault(host, f"the spill wrapper {wrap[0]!r} exited {rc} before it started the check {WRAP_SETTING}, "
                                "so the check did not run there"), ""
        if rc == FAULT_RC:
            _say(f"the command exited {FAULT_RC}; reported as 1, so it does not read as an unreachable host")
            return 1, ""
        return judged(host, rc, timing), ""
    except _Stop:
        return 143, ""
    finally:
        if slot is not None:
            slot.close()
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(s, signal.SIG_IGN)
        if proc is not None and proc.poll() is None:
            try:   # closes stdin: the host stops the command's group, removes its directory and exits
                proc.communicate(timeout=STOP_GRACE_S + 15)
            except (OSError, ValueError, subprocess.SubprocessError):
                proc.kill()
                proc.wait()
        if proc is not None and proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        if tmp:
            try:
                # Not a bare `rm -rf`: a run whose ssh broke goes on there with its folder gone, owned by
                # nothing. Its own process groups are stopped first, then the folder goes.
                from . import orphanchecks
                argv, fed = _ssh_fed(host, (f"{_mirror_cleanup(*cleanup_ref)}\n" if cleanup_ref else "")
                                     + orphanchecks.pytest_reap_script(os.environ.get(PYTEST_ROOTS_ENV, "/dev/shm /tmp").split()
                                                                       if spill else [])
                                     + orphanchecks.reap_script([tmp], STOP_GRACE_S), direct)
                subprocess.run(argv, input=fed.encode(), capture_output=True, timeout=CLEANUP_TIMEOUT_S)
            except (OSError, subprocess.SubprocessError):
                _say(f"could not remove {tmp} on {host}")
