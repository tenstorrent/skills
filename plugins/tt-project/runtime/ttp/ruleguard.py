# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Rule checks built from a project's own settings, asked before every tool call of every model.

Each rule reads structured settings only, never charter wording, and ships empty: it acts once a
project names what it protects. The worker hook (hook.pre_tool_use, so Claude Code, Codex and Cursor
alike) and the GLM shell (glmenv.refusal) ask it. RULES, with the setting each reads:
- protected_paths (guards.protected_paths): no write under a listed path, here or in text ssh runs
  on another host. pathguard.py enforces it beside the credential folders it always guards.
- slurm_nodes (guards.slurm): srun, sbatch or salloc naming nodes (-w, --nodelist) that squeue shows
  holding another user's job, or sinfo shows drained, down or reserved; --jobid or --dependency onto
  another user's job; scancel of another user's job (by id or -u); and scontrol update of a node's
  state are refused, also inside ssh to a login host (the same ssh runs the query there). -u $USER
  (or ${USER}, $LOGNAME, $(whoami)) is the caller; a job id squeue no longer knows has no live
  holder. scancel, scontrol hold, release or update of explicit job ids needs squeue to confirm every job is the
  caller's (one that ended passes), and still PENDING for an update of ExcNodeList, NodeList, ReqNodeList or
  Partition. That placement update then takes the partition/preemption read too. A submit that may start
  on a node running another user's job in a partition of lower PriorityTier whose PreemptMode is cancel, requeue or
  suspend is refused too: Slurm would stop that job to start this one (the nodes
  are the -w list, else the partition's, minus --exclude; an sbatch script's #SBATCH -p/-w/-x lines
  count where the command line leaves them open, SBATCH_* environment variables are not read). Any other
  query that fails or times out refuses: the rule never guesses. Set guards.slurm to true on a project that
  uses Slurm; guards.slurm_queue_pinned true also lets an sbatch without --immediate name busy or
  drained nodes, since it only queues. Calls inside wrapper scripts are not seen.
- landing_push (delivery.push_branch, delivery.fast_forward_also, delivery.mirror_remotes and
  delivery.channel_tags): a raw `git push` to one of them is refused; `ttp push` is the route, which
  pushes only what the push queue approved.
- user_undo (the shared machine-change ledger): a command that runs the undo of an entry recorded
  as user-ordered (`ttp machines change add ... --user-msg <id>`) is refused, naming the entries, until
  the end the user's order named (`--order-ends`) has passed and its daemon stamped `order_ended_at`.
  A rule PAUSED names ships off for every project.
- host_reboot (the shared machine-change ledger and guards.reboot_lead_s): a command that reboots,
  halts or powers off a host (reboot, shutdown, poweroff, halt, systemctl reboot|poweroff|halt|kexec or
  their targets, kexec -e, a write to /proc/sysrq-trigger, logind's Reboot or PowerOff over D-Bus,
  ipmitool [chassis] power cycle|reset|off|soft, an http call naming a power cycle or reboot), here or in
  text ssh runs on another host, is refused unless an open power-cycle intent for that host (`ttp
  machines change add <alias> "<why>" --power-cycle-at <t>`) holds now and was recorded at least
  guards.reboot_lead_s (default REBOOT_LEAD_S, never under REBOOT_LEAD_MIN_S) earlier. The recording
  project's daemon announces each intent in its chat (daemon.announce_power_cycles) within a minute.
  A ledger that cannot be read refuses. Not seen: programs a command calls in turn, an ssh chain more
  than 3 hops deep, and a sed program that writes to sysrq; a data-only heredoc is refused (fails
  safe). A device broker's own recovery is no run's command and is not checked.
guards.off, a list of rule names, turns rules off for one project; only the user's own word sets it
(coordinator.NEEDS_USER). Each refusal is one line naming its rule and setting, and is counted in the
run folder (FIRES) by rule and model; `ttp stats --guards` sums them and `ttp guards` lists the rules.
"""
from __future__ import annotations

import functools
import itertools
import json
import os
import posixpath
import re
import shlex
import subprocess
import time
from pathlib import Path

RULES = ("protected_paths", "slurm_nodes", "landing_push", "user_undo", "host_reboot")
# Rules this release ships off for every project, whatever guards.off says. user_undo comes back on only while
# `ttp guards --selftest user_undo` (COMMON_FORMS against the live ledger) passes.
PAUSED = frozenset()
OFF_KEY = "guards.off"
SLURM_KEY = "guards.slurm"
FIRES = "ruleguard.jsonl"
SLURM_PROGS = {"srun", "sbatch", "salloc", "scancel", "scontrol"}
SUBMIT_PROGS = ("srun", "sbatch", "salloc")
SRUN_VALUE_OPTS = set(
    "-A -B -c -C -d -D -e -F -G -i -J -L -m -M -N -n -o -p -q -r -S -t -T -w -x "
    "--account --acctg-freq --bb --bbf --begin --bcast-exclude --chdir --clusters --comment --constraint --container "
    "--container-id --core-spec --cores-per-socket --cpu-bind --cpu-freq --cpus-per-gpu --cpus-per-task --deadline "
    "--delay-boot --dependency --distribution --epilog --error --exclude --export --export-file --extra-node-info --gid "
    "--gpu-bind --gpu-freq --gpus --gpus-per-node --gpus-per-socket --gpus-per-task --gres --gres-flags --hint --input "
    "--job-name --jobid --licenses --mail-type --mail-user --mcs-label --mem --mem-bind --mem-per-cpu --mem-per-gpu "
    "--mincpus --mpi --msg-timeout --network --nodefile --nodelist --nodes --ntasks --ntasks-per-core --ntasks-per-gpu "
    "--ntasks-per-node --ntasks-per-socket --open-mode --output --partition --power --priority --profile --prolog --qos "
    "--relative --reservation --signal --slurmd-debug --sockets-per-node --task-epilog --task-prolog --thread-spec "
    "--threads --threads-per-core --time --time-min --tmp --tres-per-task --uid --wait --wckey".split())
PREEMPT_MODES = ("cancel", "requeue", "suspend")
PREEMPT_BASE_TABLES = 2   # the partition and running-job answers before any job or batch-script answer
JOB_ID = r"\d+(?:_\d+)?"   # a literal job id, or an array task (123_4)
JOB_UPDATE_KEYS = {"excnodelist": "exclude", "nodelist": "nodes", "reqnodelist": "nodes", "partition": "partition"}
SCANCEL_FLAG_OPTS = {"-v", "--verbose"}
SCANCEL_VALUE_OPTS = {"": "--wckey", "-A": "--account", "-M": "--clusters", "-n": "--name", "-p": "--partition",
                      "-q": "--qos", "-R": "--reservation", "-s": "--signal", "-t": "--state",
                      "-u": "--user", "-w": "--nodelist"}
QUERY_TIMEOUT_S = 15
CALLER = {"$USER", "${USER}", "$LOGNAME", "${LOGNAME}", "$(whoami)", "`whoami`", "$(id -un)", "`id -un`"}   # -u forms naming the caller
CALLER_SUBST = re.compile(r"(?:-u\s*|--user[=\s]+)\$\((?:whoami|id -un)\)")   # unquoted: split off as "$"
_ANY_SUBST = re.compile(r"(?:-u\s*|--user[=\s]+)\$\([^)]*\)")
HELD_STATES = ("drain", "drng", "down", "resv", "reserved", "maint")
PUSH_VALUE_OPTS = {"--repo", "--receive-pack", "--exec", "-o", "--push-option"}
UNDO_MIN_CHARS = 8
REBOOT_KEY = "guards.reboot_lead_s"
REBOOT_LEAD_S = 120          # an intent this old was announced: the daemon announces within a minute
REBOOT_LEAD_MIN_S = 60
HALTS = {"reboot", "poweroff", "halt", "shutdown"}
SYSTEMCTL_VALUE_OPTS = {"-H", "--host", "-M", "--machine", "-t", "--type", "-p", "--property", "-s", "--signal",
                        "--when", "--boot-loader-entry", "--message"}
SYSTEMCTL_HALTS = {"reboot", "poweroff", "halt", "kexec", "soft-reboot"}
HALT_TARGET = re.compile(r"(?:reboot|poweroff|halt|kexec|soft-reboot)\.target")
KEXEC_LOAD = {"-l", "--load", "-p", "--load-panic", "-u", "--unload", "-s", "--kexec-file-syscall"}
IPMI_HALT = re.compile(r"\bpower (?:cycle|reset|off|soft)\b|\braw 0x0*0 0x0*2\b")   # raw: chassis control
HTTP_CLIENTS = {"curl", "wget", "http", "https", "xh"}
HTTP_HALT = re.compile(r"(?i)power[-_ ]?(?:cycle|off|reset)|/reboot\b")
RAW_HALTS = (re.compile(r"/proc/sysrq-trigger"),   # write-only: any command naming it writes it
             re.compile(r"org\.freedesktop\.login1[\s\S]*\b(?:Reboot|PowerOff|Halt|KExec)\b"))


def off(cfg: dict) -> set[str]:
    v = (cfg.get("guards") or {}).get("off") if isinstance(cfg.get("guards"), dict) else None
    return {str(x) for x in v} if isinstance(v, list) else set()


def on(rule: str, cfg: dict) -> bool:
    return rule not in off(cfg)


def enforced(rule: str, cfg: dict) -> bool:
    """Whether `rule` runs: not shipped off (PAUSED) and not off in the project's settings."""
    return rule not in PAUSED and on(rule, cfg)


def fire(rule: str, why: str) -> None:
    """Count one refusal of `rule` in the run folder (its run row names the model); never raises."""
    if not (run := os.environ.get("TTP_RUN_DIR")):
        return
    rec = {"ts": round(time.time(), 3), "rule": rule, "why": why[:300]}
    try:
        with open(Path(run) / FIRES, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def fires(run_dir: Path) -> list[dict]:
    try:
        lines = (Path(run_dir) / FIRES).read_text().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("rule") in RULES:
            out.append(rec)
    return out


def counts(p, since: float, until: float) -> dict:
    """{rule: {model: fires}} over the runs started in [since, until)."""
    out: dict = {r: {} for r in RULES}
    rows = p.db.q("SELECT id, model, dir FROM runs WHERE started>=? AND started<?", (since, until))
    for r in rows:
        for rec in fires(Path(r["dir"]) if r["dir"] else p.runs / str(r["id"])):
            m = r["model"] or "unknown"
            out[rec["rule"]][m] = out[rec["rule"]].get(m, 0) + 1
    return out


def counts_text(c: dict) -> str:
    return "\n".join(f"{rule}: " + (", ".join(f"{m} {n}" for m, n in sorted(v.items())) or "0") for rule, v in c.items())


def bash_refusal(command: str, segments: list[list[str]], cfg: dict, cwd: str = "", env=None) -> str | None:
    """Why the shell `command` (its simple commands `segments`) breaks one of the rules, else None;
    the refusal is counted (fire)."""
    env = os.environ if env is None else env
    for rule, check in (("slurm_nodes", _slurm), ("landing_push", _push), ("user_undo", _undo),
                        ("host_reboot", _reboot)):
        if not enforced(rule, cfg):
            continue
        try:
            why = check(command, segments, cfg, cwd or os.getcwd(), env)
        except Exception as e:
            why = f"{rule}: the check could not run ({type(e).__name__}), so it refuses" \
                if rule in ("slurm_nodes", "host_reboot") else None
        if why:
            fire(rule, why)
            return why
    return None


# -- slurm_nodes ---------------------------------------------------------------------------------------

def _opt(args: list[str], short: str, long: str) -> list[str]:
    out = []
    for i, a in enumerate(args):
        if a in (short, long) and i + 1 < len(args):
            out.append(args[i + 1])
        elif a.startswith(long + "="):
            out.append(a.split("=", 1)[1])
        elif short and a.startswith(short) and len(a) > len(short) and not a.startswith("--"):
            out.append(a[len(short):])
    return out


def _slurm_calls(segments: list[list[str]], cwd: str | None):
    """(ssh prefix or [], the slurm call's words) for each SLURM_PROGS call, also inside ssh's command."""
    from . import glmguard, hook, pathguard
    for s in segments:
        name = os.path.basename(s[0]) if s else ""
        if name in SLURM_PROGS:
            yield [], s
        elif name == "ssh" and (remote := pathguard._ssh_remote(s[1:])):
            prefix = s[:len(s) - len(remote)]
            text = " ".join(remote)
            loops = list(glmguard._FOR_HEAD.finditer(glmguard._unquoted(text)[0]))
            if loops and all(re.fullmatch(rf"(?:{JOB_ID}\s*)+", m[2]) for m in loops):
                # Remote literal job ids expand; a remote path glob must not read the local filesystem.
                text = glmguard.literal_view(text, cwd) or text
            for r in hook._all_segments(text):
                if r and os.path.basename(r[0]) in SLURM_PROGS:
                    yield prefix, r


def _query(prefix: list[str], script: str, env, cwd: str | None = None) -> str:
    argv = [*prefix, script] if prefix else ["sh", "-c", script]
    try:
        got = subprocess.run(argv, capture_output=True, text=True, timeout=QUERY_TIMEOUT_S, env=dict(env),
                             cwd=None if prefix else cwd)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{shlex.join(argv)} timed out after {QUERY_TIMEOUT_S}s") from e
    if got.returncode:
        first = next((ln.strip() for ln in got.stderr.splitlines() if ln.strip()), "no stderr")
        raise RuntimeError(f"{shlex.join(argv)} exited {got.returncode}: {first}")
    return got.stdout


def _identity_tables(output: str, count: int) -> tuple[str, list[str]]:
    """The caller's one-word identity and exactly the expected `@@`-separated answers."""
    parts = [p.strip() for p in output.split("@@")]
    if len(parts) != count + 1 or not re.fullmatch(r"\S+", parts[0]):
        raise ValueError("the caller identity or answer sections could not be read")
    return parts[0], parts[1:]


def _scancel_jobs(args: list[str]) -> list[str]:
    """Positional job ids, excluding every option and its separated or attached value."""
    jobs = []
    options = True
    i = 0
    while i < len(args):
        a = args[i]
        if not options:
            jobs.extend(a.split(","))
        elif a == "--":
            options = False
        elif a.startswith("--"):
            option, equals, _ = a.partition("=")
            if option in SCANCEL_FLAG_OPTS:
                if equals:
                    raise ValueError(f"scancel option {option} takes no value")
            elif option not in SCANCEL_VALUE_OPTS.values():
                raise ValueError(f"unknown scancel option {option}")
            elif not equals:
                i += 1
                if i == len(args) or args[i].startswith("-"):
                    raise ValueError(f"scancel option {option} needs a value")
        elif a.startswith("-") and a != "-":
            option = next((o for o in SCANCEL_VALUE_OPTS if o and a.startswith(o)), "")
            if a not in SCANCEL_FLAG_OPTS:
                if not option:
                    raise ValueError(f"unknown scancel option {a}")
                if a == option:
                    i += 1
                    if i == len(args) or args[i].startswith("-"):
                        raise ValueError(f"scancel option {option} needs a value")
        else:
            jobs.extend(a.split(","))
        i += 1
    return jobs


def _scancel_filtered(args: list[str]) -> bool:
    """Whether a scancel call adds a selection beyond its explicit job ids and user."""
    return any(_opt(args, short, long) for short, long in SCANCEL_VALUE_OPTS.items()
               if (short, long) not in (("-s", "--signal"), ("-u", "--user")))


def _scontrol_key(arg: str, name: str) -> bool:
    """Whether an scontrol KEY=value names a key by any accepted nonempty prefix."""
    key = arg.split("=", 1)[0].lower()
    return bool(key) and name.startswith(key)


def _scontrol_node_update(args: list[str]) -> bool:
    """Whether a key names NodeName; an ambiguous prefix is a placement key only with a JobId."""
    has_job = any(_scontrol_key(a, "jobid") for a in args)
    return any(_scontrol_key(a, "nodename") and (not has_job or not any(
        _scontrol_key(a, key) for key in JOB_UPDATE_KEYS)) for a in args)


def _scontrol_args(args: list[str]) -> list[str]:
    """Action and operands after scontrol's recognized global options."""
    while args and args[0] in ("-a", "--all", "-o", "--oneliner"):
        args = args[1:]
    return args


SCONTROL_ACTIONS = ("hold", "uhold", "release", "requeue", "requeuehold", "resume", "suspend", "top", "update")
SCONTROL_ALIASES = {"holdu": "uhold"}
REQUEUE_OPTIONS = {"incomplete", "state=specialexit"}   # words of requeue and requeuehold that are not job ids


def _scontrol_actions(word: str) -> set[str]:
    """Every job action scontrol may take `word` for: it accepts a command's leading letters and the alias holdu.
    An ambiguous word gives each candidate, and the caller checks the call as all of them."""
    word = word.lower()
    if word in SCONTROL_ALIASES:
        return {SCONTROL_ALIASES[word]}
    return {a for a in SCONTROL_ACTIONS if word and a.startswith(word)}


def _job_mutation(prog: str, args: list[str]) -> list[str] | None:
    """Explicit job ids of a mutation, or None when it names no positional job id."""
    if prog == "scancel":
        return _scancel_jobs(args) or None   # user/name/node filters keep their existing checks below
    if prog != "scontrol":
        return None
    actions = _scontrol_actions(args[0]) if args else set()
    jobs, found = [], False
    if actions - {"update"}:
        found = True
        # an ambiguous word that may also be `update` leaves its KEY=value words to the update form
        jobs += [j for a in args[1:] if not ("update" in actions and "=" in a) and a.lower() not in REQUEUE_OPTIONS
                 for j in a.split(",")]
    if "update" in actions:
        ids = [j for a in args[1:] if "=" in a and _scontrol_key(a, "jobid") for j in a.split("=", 1)[1].split(",")]
        if ids or not _scontrol_node_update(args[1:]):   # a node update naming no job is no job mutation
            found = True
            jobs += ids
    return jobs if found else None


def _job_rows(job: str, fmt: str) -> str:
    """A shell read of one job's squeue rows in `fmt`; a job that ended prints nothing ('Invalid job id': no live
    holder), any other failure fails the read with squeue's error on stderr."""
    q = shlex.quote
    return (f"{{ squeue -h -j {q(job)} -o {q(fmt)} 2>/dev/null || {{ e=$(squeue -h -j {q(job)} 2>&1 >/dev/null); "
            f"case $e in *'Invalid job id'*) ;; *) echo \"${{e:-no stderr}}\" >&2; false ;; esac; }}; }}")


def _refuse_foreign_jobs(prefix: list[str], jobs: list[str], pending: bool, env, cwd: str | None = None) -> str | None:
    """None only when the queue confirms every explicit target is the caller's job, and still PENDING when
    `pending` (a placement update); a job that ended has no holder and passes unless `pending`."""
    if not jobs or any(not re.fullmatch(JOB_ID, j) for j in jobs):
        return ("slurm_nodes (guards.slurm): a job id the guard cannot resolve must be written as a literal numeric "
                "job id (for example, JobId=123), so the owner and state read can confirm every target")
    script = "id -un" + "".join(f" && echo @@ && {_job_rows(j, '%i|%u|%T')}" for j in jobs)
    try:
        me, tables = _identity_tables(_query(prefix, script, env, cwd), len(jobs))
        bad = []
        for j, table in zip(jobs, tables):
            # a row that is not `id|user|state` fails the unpacking: a ValueError, so the read refuses
            rows = [(re.sub(r"\[|\]", "", i), owner, state) for i, owner, state in (ln.split("|") for ln in table.splitlines())]
            if any(i != j and not i.startswith(f"{j}_") for i, _, _ in rows):
                raise ValueError(f"the read of job {j} returned other jobs' rows")
            if (pending and not rows) or any(owner != me or (pending and state != "PENDING") for _, owner, state in rows):
                bad.append(j)
        if bad:
            mine = "the caller's PENDING jobs; only those may change where they run" if pending else \
                "the caller's jobs; only those may be held, released, updated or cancelled"
            return f"slurm_nodes (guards.slurm): jobs {', '.join(bad)} are not all {mine}"
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as e:
        return (f"slurm_nodes (guards.slurm): the owner and state of jobs {', '.join(jobs)} could not be read, "
                f"so the mutation is refused ({type(e).__name__}: {e})")
    return None


def _hostlist(spec: str) -> list[str]:
    """Slurm host names of a list such as `n[01-03,7],m2` (empty or (null): none)."""
    out, depth, cur = [], 0, ""
    for ch in spec.strip() + ",":
        depth += (ch == "[") - (ch == "]")
        if ch == "," and not depth:
            if m := re.fullmatch(r"(.*?)\[([^\]]*)\](.*)", cur):
                for part in m.group(2).split(","):
                    lo, _, hi = part.partition("-")
                    width = len(lo)
                    for n in range(int(lo), int(hi or lo) + 1):
                        out += _hostlist(f"{m.group(1)}{str(n).zfill(width)}{m.group(3)}")
            elif cur and cur != "(null)":
                out.append(cur)
            cur = ""
        else:
            cur += ch
    return out


def _fields(text: str) -> dict[str, str]:
    """The first of each KEY=value word of one `scontrol ... -o` line."""
    out: dict[str, str] = {}
    for w in text.split():
        if "=" in w:
            out.setdefault(*w.split("=", 1))
    return out


def _preempt_spec(prog: str, args: list[str]) -> dict | None:
    """What a submit or a job update lets a job run on: partitions, -w nodes, excluded nodes and (for an
    update) the job id and the fields it sets; None when the call decides none of that."""
    if prog in SUBMIT_PROGS:
        csv = lambda short, long: [x for v in _opt(args, short, long) for x in v.split(",")]   # noqa: E731
        return {"partition": csv("-p", "--partition"), "nodes": csv("-w", "--nodelist"), "exclude": csv("-x", "--exclude"),
                "script": [a for a in args if prog == "sbatch" and not a.startswith("-")]}
    pairs = [(a.split("=", 1)[0].lower(), a.split("=", 1)[1]) for a in args if "=" in a]
    # scontrol takes a key's leading letters (Exc=, Part=) for the key: any such prefix counts as the key
    sets = {f: v for k, v in pairs for name, f in JOB_UPDATE_KEYS.items() if k and name.startswith(k)}
    job = next((a.split("=", 1)[1] for a in args if "=" in a and _scontrol_key(a, "jobid")), "")
    if args[:1] and "update" in _scontrol_actions(args[0]) and job and sets:
        return {"job": job, **{k: v.split(",") for k, v in sets.items()}}
    return None


def _starts_a_step(prog: str, args: list[str], prefix: list[str], call_envs: list) -> bool:
    """Whether the call is an srun that adds a step to a job that already runs (--jobid among srun's own
    options, or run inside an allocation here: each of `call_envs`, the env with the assignments of a call
    of these words, holds SLURM_JOB_ID) rather than starting a job: a step takes no new nodes, so nothing is
    preempted. A word that may be the program ends srun's options, so an unclear call is checked."""
    if prog != "srun":
        return False
    own = []
    for i, a in enumerate(args):
        if not a.startswith("-") and not (i and args[i - 1] in SRUN_VALUE_OPTS):
            break
        own.append(a)
    return bool(_opt(own, "", "--jobid") or (not prefix and all(e.get("SLURM_JOB_ID") for e in call_envs)))


def _preempts(prefix: list[str], spec: dict, env, cwd: str | None = None) -> str | None:
    """The nodes where the job could start by stopping another user's lower-tier job, or None. A query
    or a table that cannot be read refuses: the rule never guesses. Both reads put scontrol's global
    options before `show`, the command form used by the Slurm examples."""
    q = shlex.quote
    script = "id -un && echo @@ && scontrol -a -o show partition && echo @@ && squeue -a -h -t R -o '%N|%u|%P'"
    if spec.get("job"):
        script += f" && echo @@ && scontrol -a -o show job {q(spec['job'])}"
    elif spec.get("script"):   # the batch script's own #SBATCH lines, where the command line leaves a choice open
        script += f" && echo @@ && {{ grep -hs '^#SBATCH' {' '.join(map(q, spec['script']))}; true; }}"
    try:
        me, tables = _identity_tables(_query(prefix, script, env, cwd), PREEMPT_BASE_TABLES + bool(spec.get("job") or spec.get("script")))
        table, running, *job = tables
        parts = {f["PartitionName"]: f for f in map(_fields, table.splitlines()) if "PartitionName" in f}
        every = {n for f in parts.values() for n in _hostlist(f.get("Nodes", "")) if n != "ALL"}
        every |= {n for row in running.splitlines() for n in _hostlist(row.split("|")[0])}
        for f in parts.values():   # Nodes=ALL is every node the table and the running jobs name (none: nothing to preempt)
            if f.get("Nodes") == "ALL":
                f["Nodes"] = ",".join(sorted(every))
            elif not f.get("Nodes"):
                raise ValueError("a partition's nodes are unknown")
        cur = _fields(job[0]) if job and spec.get("job") else {}
        if spec.get("job") and "JobId" not in cur:
            raise ValueError("job unknown")
        words = [w for line in (job[0].splitlines() if job and not spec.get("job") else []) for w in line.split()[1:]]
        for key, (short, long) in {"partition": ("-p", "--partition"), "nodes": ("-w", "--nodelist"),
                                   "exclude": ("-x", "--exclude")}.items():
            if words and not spec.get(key):
                spec[key] = [x for v in _opt(words, short, long) for x in v.split(",")]
        want = {k: _hostlist(",".join(spec[k])) if k in spec else _hostlist(cur.get(field, ""))
                for k, field in (("nodes", "ReqNodeList"), ("exclude", "ExcNodeList"))}
        names = [p for p in spec["partition"] if p] if "partition" in spec else cur.get("Partition", "").split(",")
        names = [p for p in names if p] or [n for n, f in parts.items() if f.get("Default") == "YES"]
        if not names:
            raise ValueError("no partition")
        if unknown := [p for p in names if p not in parts]:
            return (f"slurm_nodes (guards.slurm): unknown partition {', '.join(unknown)}: `scontrol show partition` does not "
                    "list it, so the call is refused; name a partition the cluster lists")
        hit: dict[str, set[str]] = {}
        for name in names:
            tier = int(parts[name]["PriorityTier"])
            nodes = set(_hostlist(parts[name]["Nodes"]))
            eligible = (set(want["nodes"]) & nodes if want["nodes"] and nodes else set(want["nodes"]) or nodes) - set(want["exclude"])
            for row in running.splitlines():
                held, user, part = row.split("|")
                here = eligible & set(_hostlist(held))
                if here and user != me and int(parts[part]["PriorityTier"]) < tier \
                        and any(m in parts[part]["PreemptMode"].lower() for m in PREEMPT_MODES):
                    hit.setdefault(part, set()).update(here)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError) as e:
        return ("slurm_nodes (guards.slurm): the partitions and running jobs could not be read, so whether this call would "
                "preempt another user's job is unknown and it is refused; retry, or name nodes the queue can confirm "
                f"({type(e).__name__}: {e})")
    if hit:
        nodes = sorted(set().union(*hit.values()))
        return (f"slurm_nodes (guards.slurm): this job may start on nodes {', '.join(nodes)} where another user runs jobs in "
                f"partition {', '.join(sorted(hit))} of lower priority that Slurm would stop to start it; add those nodes "
                "to --exclude (ExcNodeList) before submitting or widening")
    return None


def _scancel_callers(command) -> bool | None:
    """Whether every unquoted `-u $(...)` inside a scancel's own text (a command's text ends at
    ; && || | or a line break) is the caller's own name; None when there is none. Read over the whole
    command: the shell parse keeps only a call's words before its first substitution. A substitution of
    another command (`squeue -u $(whoami)`) is no scancel's."""
    found = [bool(CALLER_SUBST.fullmatch(m.group(0)))
             for text in re.split(r"\s*(?:;|&&|\|\||\||\n)\s*", str(command)) if re.search(r"\bscancel\b", text)
             for m in _ANY_SUBST.finditer(text)]
    return all(found) if found else None


def _lookups(command, words) -> int:
    """How many segments of `command` only name `words` for a lookup: `command -v scontrol` runs nothing."""
    from . import hook
    n = 0
    for raw in (r for r in hook._segments(str(command), strip=False) if r):
        if hook._strip_prefix(raw) == words:
            lead = raw[:len(raw) - len(words)]
            i = next((i for i, w in enumerate(lead) if os.path.basename(w) == "command"), None)
            opts = lead[i + 1:] if i is not None else []   # only command's own options: a later -v is another wrapper's
            n += all(w.startswith("-") for w in opts) and any(w in ("-v", "-V") for w in opts)
    return n


def _job_id_may_be_dropped(raws: list[list[str]]) -> bool:
    """Another command names SLURM_JOB_ID (unset, export, declare, a bare assignment), so it may have dropped it."""
    from . import hook
    return any("SLURM_JOB_ID" in " ".join(r) and os.path.basename((hook._strip_prefix(r) or [""])[0]) not in SLURM_PROGS
               for r in raws)


def _slurm_assigned(command, env) -> dict[tuple, list]:
    """Each Slurm call's environment; an empty dict means the call may have cleared it."""
    from . import hook, pathguard
    raws = [r for r in hook._segments(str(command), strip=False) if r]
    base = {} if _job_id_may_be_dropped(raws) else env
    assigned: dict[tuple, list] = {}
    for raw in raws:
        words = hook._strip_prefix(raw)
        lead = raw[:len(raw) - len(words)]   # _strip_prefix returns a tail of raw
        # only the shell's assignments and env's NAME=value words set the env: after if, do, { ... (a loop's literal
        # view), never another wrapper's words
        start = next((i for i, w in enumerate(lead) if w not in hook.RESERVED), len(lead))
        after = lambda name: lead[next((i for i, w in enumerate(lead) if os.path.basename(w) == name), len(lead)):]
        cleared = (any(w.startswith("-") for w in after("env"))   # any env option (-u, -i, -, --unset)
                   or any(re.fullmatch(r"-\w*c\w*", w) for w in after("exec"))   # bash's exec -c: an empty env
                   or any(os.path.basename(w) in ("sudo", "doas", "su") for w in lead))   # sudo's env reset
        assigned.setdefault(tuple(words), []).append({} if cleared else pathguard._assigned(lead[start:], base))
    return assigned


def _nested_texts(segments, assigned, env, prefix=()):
    """(text, env, ssh prefix) for each string a call hands to sh -c, eval or ssh, under the env that call runs with;
    ssh's text, and the shells in it, run on its host under no local allocation, and text behind a second ssh hop
    has prefix None (its host cannot be queried). A word keeps its `\$` and `\`` from a double-quoted string, which
    the next shell reads as a bare expansion, but a single-quoted word keeps them as written: both forms are
    returned."""
    from . import hook
    forms = lambda text: dict.fromkeys([text, re.sub(r"\\([$`])", r"\1", text)])
    stripped = [hook._strip_prefix(argv) for argv in segments]
    for words in stripped:
        calls = assigned.get(tuple(words), [])
        calls = calls + [{}] * (max(stripped.count(words), 1) - len(calls))   # a nested call: its env unknown
        run_env = {k: v for k, v in env.items() if k != "SLURM_JOB_ID"} | \
            ({"SLURM_JOB_ID": calls[0]["SLURM_JOB_ID"]} if all(e.get("SLURM_JOB_ID") for e in calls) else {})
        if body := hook._shell_body(words):
            for text in forms(body):
                yield text, run_env, prefix
        elif hop := _ssh_to(words):
            hop_prefix = None if prefix != () else words[:len(words) - len(hop[1])]
            remote_env = {k: v for k, v in env.items() if k != "SLURM_JOB_ID"}
            for text in forms(" ".join(hop[1])):
                yield text, remote_env, hop_prefix
                yield from _nested_texts(hook._all_segments(text), {}, remote_env, hop_prefix)


def _slurm(command, _segments, cfg, cwd, env) -> str | None:   # _segments: bash_refusal's one rule signature
    g = cfg.get("guards") or {}
    if not g.get("slurm"):
        return None
    from . import glmguard, hook, pathguard
    command = glmguard.literal_view(command, cwd, env) or command
    inner = {k: v for k, v in env.items() if k != "SLURM_JOB_ID"} \
        if _job_id_may_be_dropped([r for r in hook._segments(str(command), strip=False) if r]) else env
    # the hook already passes the literal view; this pass serves the other callers (glmenv, deviceplan),
    # whose segments are of the command as written
    segments = hook._all_segments(hook._split(command)[0])
    assigned = _slurm_assigned(command, env)
    # $(...) and backticks run, also inside double quotes, and in the text handed to sh -c or ssh
    for text, text_env, prefix in [(command, inner, ()), *_nested_texts(segments, assigned, env)]:
        bodies = pathguard._substitutions(text)
        if prefix is None:
            if any(os.path.basename(s[0]) in SLURM_PROGS for t in (text, *bodies) for s in hook._all_segments(t)):
                return ("slurm_nodes (guards.slurm): a Slurm call behind two ssh hops runs on a host whose queue "
                        "cannot be checked, so the call is refused; run it from one hop")
            continue
        if any(re.match(r"\$(?:\(|$)|`", s[0]) for s in hook._all_segments(text)) and \
                re.search(rf"\b(?:{'|'.join(SLURM_PROGS)})\b", text):
            return ("slurm_nodes (guards.slurm): a command built from a command substitution names a Slurm program, "
                    "so what runs cannot be checked and the call is refused; write the Slurm call out")
        for body in bodies:
            if why := _slurm(shlex.join([*prefix, body]) if prefix else body, _segments, cfg, cwd, text_env):
                return why
    own = _scancel_callers(command)
    calls = list(_slurm_calls(segments, cwd))
    for prefix, words in calls:
        extra = sum(w == words for _, w in calls) > len(assigned.get(tuple(words), []))   # a nested call: its env is unknown
        prog, args = os.path.basename(words[0]), words[1:]
        if prog == "scontrol":
            args = _scontrol_args(args)
            if not args and _lookups(command, words) >= sum(w == words for _, w in calls):
                continue   # every such call is a lookup
            if not args:
                return ("slurm_nodes (guards.slurm): scontrol without an action reads its commands from stdin "
                        "(a pipe, a here-document or a terminal), which cannot be checked; give the action as arguments")
            if re.search(r"[$`]", args[0]):
                return ("slurm_nodes (guards.slurm): the scontrol action comes from a shell expansion, so it is unknown "
                        "and the call is refused; write the action out")
            if args[0].startswith("-"):
                return (f"slurm_nodes (guards.slurm): scontrol global option {args[0]} is not recognized, "
                        "so its action is unknown and the call is refused; use a supported invocation")
            low = [a.lower() for a in args]
            if "update" in _scontrol_actions(low[0]) and any(_scontrol_key(a, "nodename") for a in low) and \
                    any(_scontrol_key(a, "state") for a in low):
                return ("slurm_nodes (guards.slurm): scontrol update of a node's state changes it for every user; "
                        "leave node states to the cluster's admins")
        envs = [*assigned.get(tuple(words), [env]), *([{}] * extra)]
        try:
            targets = _job_mutation(prog, args)
        except ValueError as e:
            return f"slurm_nodes (guards.slurm): {e}; the call is refused"
        if prog == "scancel" and targets is not None and _scancel_filtered(args):
            return ("slurm_nodes (guards.slurm): scancel combines explicit job ids with other selection filters, "
                    "so the whole selection is unknown; name only the jobs whose owner and state can be confirmed")
        spec = _preempt_spec(prog, args)
        if targets is not None and (why := _refuse_foreign_jobs(prefix, targets, prog == "scontrol" and bool(spec), env, cwd)):
            return why
        specs = [{**spec, "job": job} for job in targets] if spec and targets else [spec]
        for item in specs:
            if item and not _starts_a_step(prog, args, prefix, envs) and (why := _preempts(prefix, item, env, cwd)):
                return why
        if prog == "scontrol":
            continue
        queued = prog == "sbatch" and not any(a == "-I" or a.startswith("--immediate") for a in args)
        nodes = "" if queued and g.get("slurm_queue_pinned") else ",".join(_opt(args, "-w", "--nodelist"))
        if prog == "scancel":
            users = [u for u in _opt(args, "-u", "--user")
                     if u not in CALLER and not (u == "$" and own)] + ["$"] * (own is False)
            jobs, nodes = [], ""
        else:
            users = []
            jobs = _opt(args, "", "--jobid") + [j for d in _opt(args, "-d", "--dependency") for j in re.findall(r":(\d+)", d)]
        if not nodes and not jobs and not users:
            if prog == "scancel" and targets is None and not _opt(args, "-u", "--user"):
                return ("slurm_nodes (guards.slurm): scancel must name explicit job ids or restrict its selection "
                        "to the caller, so every selected job can be checked")
            continue
        q = shlex.quote
        script = "id -un && echo @@"
        if nodes:
            script += f" && squeue -h -w {q(nodes)} -o '%u %i' && echo @@ && sinfo -h -N -n {q(nodes)} -o '%N %T'"
        for j in jobs:
            script += f" && echo @@ && {_job_rows(j, '%u %i')}"
        try:
            me, rest = _identity_tables(_query(prefix, script, env, cwd), 1 + bool(nodes) + len(jobs))
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as e:
            return (f"slurm_nodes (guards.slurm): squeue or sinfo could not tell who holds {nodes or ', '.join(jobs or users)}, "
                    "so the call is refused; name free nodes the queue can confirm, or let the scheduler pick "
                    f"({type(e).__name__}: {e})")
        node_jobs, states, job_rows = (rest[0], rest[1], rest[2:]) if nodes else ("", "", rest)
        rows = [ln.split() for part in (node_jobs, *job_rows) for ln in part.splitlines()]
        others = sorted({r[1] for r in rows if len(r) >= 2 and r[0] != me})
        held = sorted({r[0] for r in (ln.split() for ln in states.splitlines())
                       if len(r) >= 2 and any(h in r[1].lower() for h in HELD_STATES)})
        strangers = sorted({u for u in users if u != me})
        what = [f"jobs {', '.join(others)} of another user"] * bool(others) + \
               [f"nodes {', '.join(held)} drained, down or reserved"] * bool(held) + \
               [f"the jobs of user {', '.join(strangers)}"] * bool(strangers)
        if what:
            return (f"slurm_nodes (guards.slurm): {prog} onto {'; '.join(what)}; never take nodes or jobs "
                    "others hold: ask the scheduler for free nodes")
    return None


# -- landing_push --------------------------------------------------------------------------------------

def targets(cfg: dict) -> tuple[set[str], set[str]]:
    """(landing branch names, channel tags) a raw git push may not reach."""
    from . import channeltag
    from .push import fast_forward_list, mirror_list
    d = cfg.get("delivery") or {}
    pb = str(d.get("push_branch") or "").strip()
    branches = {pb, pb.partition("/")[2]} if pb else set()
    branches |= set(fast_forward_list(d.get("fast_forward_also")))
    branches |= {m["branch"] for m in mirror_list(d.get("mirror_remotes")) if m.get("branch")}
    return {b for b in branches if b}, set(channeltag.channel_tags(cfg))


def _push(command, segments, cfg, cwd, env) -> str | None:
    from . import gitguard
    branches, tags = targets(cfg)
    if not branches and not tags:
        return None
    for s in segments:
        if os.path.basename(s[0]) != "git":
            continue
        glob_, sub, rest = gitguard.split(s[1:])
        if sub != "push":
            continue
        pos, flags, i = [], [], 0
        while i < len(rest):
            a = rest[i]
            if a in PUSH_VALUE_OPTS:
                i += 1
            elif a.startswith("-"):
                flags.append(a)
            else:
                pos.append(a)
            i += 1
        dests = [r.lstrip("+").rpartition(":")[2] for r in pos[1:]]
        if not pos[1:]:
            dests = [_current_branch(glob_, cwd, env)]
        hit = [d for d in dests if d.removeprefix("refs/heads/") in branches or d.removeprefix("refs/tags/") in tags]
        if "--all" in flags or "--mirror" in flags:
            hit += sorted(branches)
        if "--tags" in flags and tags:
            hit += sorted(tags)
        if hit:
            return (f"landing_push (delivery.push_branch and its landing branches and channel tags): a raw git push "
                    f"to {hit[0]} skips the push queue's review gate; land it with `ttp push`")
    return None


def _current_branch(glob_: list[str], cwd: str, env) -> str:
    try:
        got = subprocess.run(["git", *glob_, "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, capture_output=True,
                             text=True, timeout=10, env=dict(env))
        return got.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# -- user_undo -----------------------------------------------------------------------------------------

def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\"']", "", text)).strip()


def undo_guarded(c: dict, guardable: bool = True) -> bool:
    """Whether running entry `c`'s undo is refused: user-ordered, order end not passed, an undo that acts and
    names something to match (undo_steps); `guardable` False skips that last test (the list's not-guardable mark)."""
    from . import machine_ledger
    undo = str(c.get("undo") or "")
    return bool(c.get("user_msg")) and not c.get("order_ended_at") and not machine_ledger.noop_undo(undo) \
        and len(_norm(undo)) >= UNDO_MIN_CHARS and (not guardable or bool(undo_steps(undo)))


def _scan_words(text: str) -> list[str]:
    """The words of `text`, split at blanks, brackets and `$`; a path joined to an expansion (`${d}/x`, `$(pwd)/x`)
    is read as relative (`./x`), as the folder it names is unknown, never the root or a top folder."""
    return [w for w in re.split(r"[\s,()\[\]{}`$<>]+", re.sub(r"(?<=[})`])/", "./", _norm(text))) if w]


PART_SEP = r"[;&|\n]+"   # where a command is cut into the parts _undo reads


def _undo_parts(text: str) -> list[tuple]:
    """(words, stdin files, feed) of each part of `text` between `;`, `&`, `|` and newlines: its feed is "pipe"
    after a single `|`, "heredoc" with a `<<`, else ""."""
    cut = re.split(f"({PART_SEP})", text)
    return [(_scan_words(p), _stdin_files(p), "pipe" if s == "|" else "heredoc" if "<<" in p else "")
            for p, s in zip(cut[::2], ["", *cut[1::2]])]


def _stdin_files(text: str) -> tuple:
    """The files `text` feeds on stdin (`< file`, quoted or not): not a heredoc or here-string (`<<`, `<<<`),
    a process substitution or a `<placeholder words>` in free text."""
    return tuple(f for _, f in re.findall(r"(?<![<&\d])<(?![<(&>])(?![^;&|\n<>]*[^\s\d;&|\n<>]>)\s*(['\"]?)"
                                         r"([^\s<>;&|()'\"]+)\1(?=[\s;&|()'\"]|$)", text))


@functools.cache   # one entry per ledger undo
def undo_steps(undo: str) -> tuple:
    """(words, stdin files, feed) of each simple command `undo` runs (_commands_run), its words split as the scan
    splits a command's (`sh -c 'rm x'` is sh, -c, rm, x) and cut where a command is cut into parts (PART_SEP: a
    `sed` script or inline code holding `;` is a step per piece, as a replay is cut); the stdin files are the undo's
    `< file` redirects (_stdin_files), which the segments drop; feed is that of the undo's part holding the
    step's words (_undo_parts). () when no step names an operand, a stdin file or a program by
    path: nothing distinctive is left to match, so the rule does not match the entry at all (it fails open)."""
    from . import hook, pathguard
    stdin = tuple(_norm(f) for f in _stdin_files(undo))
    parts = _undo_parts(undo)
    steps = tuple((w, stdin if not n else (), next((k for ws, _, k in parts if set(w) <= set(ws)), ""))
                  for _, argv in _commands_run(undo, hook._all_segments(hook._split(undo)[0]))
                  for n, w in enumerate(tuple(_scan_words(p)) for p in re.split(PART_SEP, " ".join(argv))) if w)
    return steps if any(pathguard._operands(list(s[1:])) or f or "/" in s[0] for s, f, _ in steps) else ()


def _runs_undo(argv: list[str], step: tuple, part: tuple = ((), ""), ran=frozenset()) -> bool:
    """Whether simple command `argv`, in a part with stdin files and feed `part` (_undo_parts), runs undo step `step`
    (undo_steps): the same program, the step's verb chain (its leading words of plain letters, whatever options
    sit between: `machines change add`) as a run of `argv`'s words (`machines add` is not it), and each of its operands one of `argv`'s
    words or inside an absolute folder one names (pathguard._inside: `/a/b` holds `/a/b/c`, not `/a/bc`); the
    script an interpreter step runs (its first operand, no shell `-c`) only as itself, never through a folder,
    and for a shell only as the script that shell runs or its `< file`, not a later word. A step
    with no operands instead needs each of its stdin files to be the part's own `< file` or the script a shell
    in the command runs (`ran`; `cat` of the script, `bash -n` and `bash -c` run no script); with none, the same
    options, the same pipe or heredoc feed as the undo's, no file of its own, and a program named by path
    among `ran`'s programs."""
    from . import devq, hook, pathguard
    if not argv or os.path.basename(argv[0]) != os.path.basename(step[0][0]):
        return False
    words, ops = pathguard._operands(argv[1:]), pathguard._operands(list(step[0][1:]))
    top = lambda w: posixpath.normpath("//" + w)   # 3+ leading slashes collapse to one, so `//a` is `/a`
    fed, kind = part
    if ops:
        prog = os.path.basename(argv[0])
        script = hook.INTERPRETER_RE.match(prog) and hook._shell_body(list(step[0])) is None
        # what a shell here runs: its script operand or `< file`; any word when its options are not understood
        runs = [*devq._interpreter_operands(argv[1:], "sh")[0][:1], *fed] if prog in hook.SHELLS else []

        def holds(n: int, s: str) -> bool:
            if n == 0 and script and s[:1] == "/":
                return top(s) in {top(w) for w in runs or words if w[:1] == "/"}
            return any(w == s or w[:1] == s[:1] == "/" and pathguard._inside(top(s), [top(w)]) for w in words)
        verbs = list(itertools.takewhile(lambda w: w.isalpha() and w.islower(), ops))
        return any(words[i:i + len(verbs)] == verbs for i in range(len(words) + 1)) \
            and all(holds(n, s) for n, s in enumerate(ops))
    if step[1]:   # any: each `< file` feeds its own step
        return any(top(f) in map(top, [*fed, *ran]) for f in step[1])
    return not fed and step[2] in ("", kind) and {w for w in argv[1:] if w not in words} == set(step[0][1:]) \
        and ("/" not in step[0][0] or top(step[0][0]) in ran)


def _undo(command, segments, cfg, cwd, env, entries=None) -> str | None:
    """Refuses a command that runs every step of a guarded entry's undo: a run of words in one of the
    command's simple commands, read as hook._split scans them (split at ; & | and newlines, comments
    included, backslash escapes and line continuations resolved), is the step's program with each of its
    operands (_runs_undo). Text that only
    records or quotes it runs nothing and passes: what _data_only drops (a heredoc of notes, echoed or
    printed text, a commit message) and the `--undo` value of `ttp machines change`. Text a program runs
    (inline code, a stdin script, `sbatch --wrap`, a launcher's argv) stays in and counts.
    An entry guards only the machines its undo runs on (_other_machine). Not read (accepted gaps): a partial undo (only some of
    its steps), relative paths or globs in the undo, a path joined to an expansion (`${PREFIX}/etc/x`)."""
    from . import devq, hook, machine_ledger, pathguard
    words = None
    for c in machine_ledger.changes(open_only=False) if entries is None else entries:
        if not undo_guarded(c):
            continue
        undo = str(c.get("undo") or "")
        if words is None:
            text = hook._split(command)[1]
            for b, e, _ in reversed(hook._pieces(text)):   # a recorded value, unless it runs a $(...) of its own
                if (argv := list(hook._first_argv(text[b:e])))[:1] and os.path.basename(argv[0]) == "ttp" \
                        and argv[1:3] == ["machines", "change"]:
                    piece = text[b:e]
                    for v in _opt(argv, "", "--undo"):
                        if not hook._runs_inside(v):
                            piece = re.sub(r"--undo(?:=|\s+)([\"']?)" + re.escape(v) + r"\1", " ", piece)
                    text = text[:b] + piece + text[e:]
            flat = text.replace("\\\n", "")   # a literal `\n` counts as a line break and as an escaped `n`
            words = [p for chunk in (*re.split(r"\\n", flat), flat) for p in _undo_parts(re.sub(r"\\(.)", r"\1", chunk))]
            runs = list(_commands_run(text, hook._all_segments(hook._split(text)[0])))
            # the programs it runs, and the script a shell runs: a program named by path matches only these
            ran = {posixpath.normpath("//" + _norm(w)) for _, a in runs
                   if a for w in [a[0]] + (devq._interpreter_operands(a[1:], "sh")[0][:1] if os.path.basename(a[0]) in hook.SHELLS
                                           and not any(re.fullmatch(r"-[a-z]*n[a-z]*", o)
                                                       for o in itertools.takewhile(lambda o: o[:1] == "-", a[1:])) else [])}
        if all(any(_runs_undo(ws[i:], st, (fed, kind), ran) for ws, fed, kind in words for i, w in enumerate(ws)
                   if os.path.basename(w) == os.path.basename(st[0][0])) for st in undo_steps(undo)) \
                and not _other_machine(c, _runs_on(runs, undo, ran), text):
            return (f"user_undo (the machine-change ledger): this runs the undo of user-ordered change "
                    f"#{c.get('id')} on {c.get('alias')} ({c.get('what')}), `{undo}`, which reverts what the user ordered; only the user's word "
                    f"undoes it, or the end their order named once it passed: record it with `ttp machines change "
                    f"edit <id> --order-ends \"<their words>\" (--order-end-at <time> | --order-end-probe "
                    f"\"<read-only cmd>\" | --order-end-msg <a later message that ended it>)`; the coordinator or user frees a bare "
                    f"undo that runs only on its box elsewhere with `ttp machines change edit <id> --undo-on <alias>`")
    return None


def _runs_on(runs: list, undo: str, ran=frozenset()) -> set:
    """The machines that may run every step of undo `undo` (each one a step runs on when none runs all), from
    the runs of `runs` (_commands_run) that run each step (_runs_undo): None this machine, "" one no word names: a Slurm submit's node, or the target of
    another launcher (pdsh, a cluster shell) that runs the step from its arguments, which may be any of them.
    A run of no step (a `cd`, an `rm` of another path) counts not; a step no run runs (it sits in inline code
    or a `--wrap`) may run where any run naming its program runs, else anywhere the command runs."""
    from . import hook
    steps = undo_steps(undo)
    local = {os.path.basename(st[0][0]) for st in steps} | hook.WRAPPERS | set(hook.SHELLS) | {"sudo"}
    far = lambda a, i: os.path.basename(a[0]) in SUBMIT_PROGS or i > 0 and os.path.basename(a[0]) not in local
    every = {"" if a and far(a, 0) else h for h, a in runs} or {None}
    per = []
    for st in steps:
        named = [(h, a, i) for h, a in runs for i, w in enumerate(a) if os.path.basename(w) == os.path.basename(st[0][0])]
        per.append({"" if far(a, i) else h for h, a, i in named if _runs_undo(a[i:], st, ran=ran)}
                   or {"" if far(a, i) else h for h, a, i in named} or every)
    some = set.union(*per) if per else every
    return set.intersection(*per) | ({""} & some) or some if per else every


def _other_machine(c: dict, hosts: set, text: str) -> bool:
    """Whether a command that runs on `hosts` (None: this machine; "": one it cannot name), its text `text`, runs
    nothing where entry `c`'s undo runs (_undo_machines): each host a machines-list entry names (machines.aliases_named),
    none of them guarded, and no word of the text names a guarded machine (a launcher such as `ttp detach
    --remote` or `srun -w` runs there). A host or alias the list does not name keeps the entry's guard."""
    from . import machines, project
    known = machines.load()
    here = machines.aliases_named(project.hostname(), known)
    mine = _undo_machines(c, known, here)
    there = [here if h is None else machines.aliases_named(h, known) for h in hosts]
    if not mine or not all(there) or any(t & mine for t in there):
        return False
    words = set(re.findall(r"[a-z0-9._-]+", text.lower()))
    return not any(machines.aliases_named(w, {a: known[a]}) for a in mine for w in words)


def _undo_machines(c: dict, known: dict, here: set) -> set:
    """The machines entry `c` guards, where its undo runs: its `undo_on` (`change add/edit --undo-on`), else
    those its undo itself names with `ssh <alias> ...`, else its alias's and this ledger's host (`here`), as
    every entry in a host's ledger was recorded there and many bare undos run there."""
    from . import hook, machines
    if on := machines.aliases_named(str(c.get("undo_on") or ""), known):
        return on
    undo = str(c.get("undo") or "")
    named = [machines.aliases_named(h, known) if h else set()
             for h, _ in _commands_run(undo, hook._all_segments(hook._split(undo)[0]))]
    return set().union(*named) if named and all(named) else machines.aliases_named(str(c.get("alias") or ""), known) | here


def undo_refusal(command: str) -> str | None:
    """Why the ledger's --auto-undo checks refuse `command` as an unattended undo: _undo's answer, over the live
    ledger. It follows PAUSED (a rule shipped off refuses nothing) but not guards.off, which is a project's
    setting for its own commands."""
    return _undo(command, [], {}, "", {}) if enforced("user_undo", {}) else None


# Everyday commands no user-ordered undo may refuse: `ttp guards --selftest user_undo` runs them against the live ledger.
COMMON_FORMS = (
    "bash run.sh", "sh ./run.sh", "bash /srv/work/run.sh", "bash -lc 'make test'", "ssh box-a bash -s < job.sh",
    "ssh box-a 'sudo -n bash -s' < /srv/work/other.sh", "sudo -n bash -c 'systemctl status box-agent'",
    "timeout 60 bash x.sh", "env A=1 bash x.sh", "nohup bash x.sh &", "sbatch --wrap 'bash x.sh'",
    "python3 -c 'print(1)'", "python3 x.py", "tmux new -d 'bash x.sh'", "echo bash", "cat run.sh",
    "git status", "git log --oneline -3", "pytest -q tests", "python3 -m pytest -q -k ruleguard tests",
    "ttp checks", "ttp machines change list",
    "ttp machines change add box-a 'scratch kept' --undo 'ssh box-a rm /srv/work/scratch' --expires 2h",
    "ttp machines change add box-a 'clocks held' --undo 'ttp machines remove box-a' --expires 7d",
    "python3 - > result.json <<'PY'\nimport json, sys\njson.dump({'summary': 'bash checks rerun on box-b, entries 12 and 13"
    " kept / unchanged'}, sys.stdout)\nPY")


def undo_selftest() -> tuple[list[dict], list[tuple[object, str]]]:
    """The guarded ledger entries, and (entry id, command) for each COMMON_FORMS command the user_undo rule,
    switched on, would refuse because of that entry."""
    from . import machine_ledger
    entries = [c for c in machine_ledger.changes(open_only=False) if undo_guarded(c)]
    return entries, [(c.get("id"), cmd) for c in entries for cmd in COMMON_FORMS if _undo(cmd, [], {}, "", {}, [c])]

# -- host_reboot ---------------------------------------------------------------------------------------

def _halt(argv: list[str]) -> bool:
    """Whether simple command `argv` reboots, halts or powers off a host."""
    from .coordfix import _ipmi_words
    name, words = (os.path.basename(argv[0]), argv[1:]) if argv else ("", [])
    plain = [w for w in words if not w.startswith("-")]
    if name in HALTS:
        return not (name == "shutdown" and "-c" in words)   # shutdown -c cancels one
    if name in ("init", "telinit"):
        return plain[:1] in (["0"], ["6"])
    if name == "systemctl":
        plain = [w for i, w in enumerate(words) if not w.startswith("-") and (i == 0 or words[i - 1] not in SYSTEMCTL_VALUE_OPTS)]
        return bool(plain) and (plain[0] in SYSTEMCTL_HALTS or plain[0] in ("start", "isolate")
                                and any(HALT_TARGET.fullmatch(w) for w in plain[1:]))
    if name == "kexec":
        return "-e" in words or "--exec" in words or not KEXEC_LOAD & set(words)
    if name == "ipmitool":
        return bool(IPMI_HALT.search(" ".join(_ipmi_words(words))))
    return name in HTTP_CLIENTS and any(HTTP_HALT.search(w) for w in words)


def _named_host(argv: list[str]) -> str | None:
    """The host an ipmitool or systemctl call acts on (-H), else None."""
    return next(iter(_opt(argv[1:], "-H", "--host")), None) \
        if argv and os.path.basename(argv[0]) in ("ipmitool", "systemctl") else None


def _url_host(argv: list[str]) -> str | None:
    if not argv or os.path.basename(argv[0]) not in HTTP_CLIENTS:
        return None
    m = next((m for w in argv[1:] if (m := re.match(r"\w+://(?:[^@/\s]*@)?([\w.-]+)", w))), None)
    return m.group(1) if m else None


def _ssh_to(argv: list[str]) -> tuple[str, list[str]] | None:
    """(the host, the remote command's words) of ssh call `argv`, else None."""
    from . import pathguard
    if not argv or os.path.basename(argv[0]) != "ssh" or (remote := pathguard._ssh_remote(argv[1:])) is None:
        return None
    return argv[len(argv) - len(remote) - 1].rsplit("@", 1)[-1], remote


def _commands_run(command: str, segments: list[list[str]], host: str | None = None, depth: int = 0,
          texts: list | None = None):
    """(host, argv) for each simple command `command` runs (its simple commands `segments`); host None is
    this one. Text ssh runs on another host, its command or a heredoc fed to it, is read as run there, and
    a heredoc a shell reads is read as run; (host, text) of each level read is added to `texts`. Not read
    (accepted gaps): ssh chains over 3 hops."""
    from . import hook
    if texts is not None:
        texts.append((host, command))
    for s in segments:
        if (hop := _ssh_to(s)) and hop[1] and depth < 3:
            text = " ".join(hop[1])
            yield from _commands_run(text, hook._all_segments(text), hop[0], depth + 1, texts)
        else:
            yield host, s
    for argv, body in hook._heredoc_readers(command):
        on, hop = host, _ssh_to(argv)
        while hop:   # ssh a sudo ssh b <<EOF: b reads it
            on, hop = hop[0], _ssh_to(list(hook._first_argv(" ".join(hop[1]))))
        if depth < 3 and (_ssh_to(argv) or os.path.basename(argv[0]) in hook.SHELLS):
            text = "\n".join(body)
            yield from _commands_run(text, hook._all_segments(hook._split(text)[0]), on, depth + 1, texts)


def _halts(command: str, segments: list[list[str]], host: str | None = None, depth: int = 0):
    """(host, the command) for each part of `command` (its simple commands `segments`) that reboots or
    powers off a host, read where it runs (_commands_run). Not read (accepted gaps): ssh chains over 3 hops, a `sed`
    program that writes to sysrq; a heredoc that only holds data and is read by a shell or ssh is refused
    (fails safe)."""
    from . import sidefx
    texts: list = []
    for on, s in _commands_run(command, segments, host, depth, texts):
        if _halt(s):
            yield _named_host(s) or _url_host(s) or on, " ".join(s)
    # sidefx._local_text drops a heredoc fed to ssh or piped on: each level is read where it runs
    for on, text in texts:
        here = sidefx._local_text(text)
        if m := next((m for r in RAW_HALTS if (m := r.search(here))), None):
            yield on, m.group(0)


def reboot_lead_s(cfg: dict) -> float:
    g = cfg.get("guards") if isinstance(cfg.get("guards"), dict) else {}
    v = g.get("reboot_lead_s")
    return max(REBOOT_LEAD_MIN_S, float(v)) if isinstance(v, (int, float)) and not isinstance(v, bool) else REBOOT_LEAD_S


def _local_names() -> list[str]:
    from . import machines, project
    mine = machines.here()
    return [n for n in ((mine[0] if mine else ""), project.hostname()) if n]


def _announced(host: str | None, lead: float, now: float) -> bool:
    """An open power-cycle intent for `host` (None: this one) holds now, was recorded `lead` ago and was
    announced in its project's chat (the daemon marks it `announced`)."""
    from . import machine_ledger as ml, machines
    names = _local_names() if host is None or host.lower() in machines.local_names() else [host]
    for c in ml.changes():
        if c.get("kind") != ml.POWER_CYCLE or now - float(c.get("added") or now) < lead or not c.get("announced"):
            continue
        start, end = ml.cycle_window(c)
        on = ml.on_machine(str(c.get("alias")))
        if start <= now <= end and any(on(n) for n in names):
            return True
    return False


def _reboot(command, segments, cfg, *_) -> str | None:   # cwd and env: unused
    found = list(_halts(command, segments))
    if not found:
        return None
    lead, now = reboot_lead_s(cfg), time.time()
    for host, what in found:
        if not _announced(host, lead, now):
            alias = host or (_local_names() or ["<alias>"])[0]
            return (f"host_reboot (the machine-change ledger): `{what[:120]}` reboots or powers off "
                    f"{host or 'this host'}, and no power-cycle intent for it was recorded at least {lead:.0f}s "
                    f"before now and announced. Record it first: `ttp machines change add {alias} \"<why>\" --power-cycle-at "
                    f"<time>`; this project's daemon announces it in its chat; then run the command inside its "
                    f"window, {lead:.0f}s or more after recording (guards.reboot_lead_s)")
    return None


def listing(cfg: dict) -> list[str]:
    """One line per rule: on or off, and what it reads (`ttp guards`)."""
    from . import checkspill, machine_ledger, pathguard
    dead = off(cfg)
    ssh_cfg = checkspill.config_paths(cfg)   # a spill host's ssh config: protected by the rule itself
    extra = [x for x in pathguard.paths(cfg) if x not in pathguard.DEFAULT_PATHS]
    branches, tags = targets(cfg)
    try:
        ordered = [str(c.get("id")) for c in machine_ledger.changes(open_only=False) if undo_guarded(c)]
    except Exception:
        ordered = []
    src = {"protected_paths": "guards.protected_paths: " + (', '.join(x for x in extra if x not in ssh_cfg) or "none")
                             + " (credential folders always)"
                             + (f"; spill hosts' ssh configs: {', '.join(ssh_cfg)}" if ssh_cfg else ""),
           "slurm_nodes": f"guards.slurm: {'on' if (cfg.get('guards') or {}).get('slurm') else 'unset'}"
                          + ("; slurm_queue_pinned: on" if (cfg.get('guards') or {}).get('slurm_queue_pinned') else ""),
           "landing_push": "delivery.push_branch, fast_forward_also, mirror_remotes, channel_tags: "
                           + (", ".join(sorted(branches | tags)) or "none"),
           "user_undo": f"user-ordered ledger entries: {', '.join(ordered) or 'none'}",
           "host_reboot": f"power-cycle intents on the ledger, recorded {reboot_lead_s(cfg):.0f}s ahead "
                          f"(guards.reboot_lead_s)"}
    return [f"{r}: {'off (this release)' if r in PAUSED else 'off (guards.off)' if r in dead else 'on'}; {src[r]}"
            for r in RULES]
