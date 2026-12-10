# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The bridge copy lane: bulk copies across an ssh forward share one limit on the host.

Every route from this host to a remote lab box that runs through an ssh forward on the loopback address
(or a ProxyJump through one) shares one slow link. `ttp copy rsync|scp ...` treats a copy to or from such a host
like this (config copy.*, handed to the copy as TTP_COPY_* by env()); config copy.lane is off until the release
flag copy_lane or the project turns it on:
- every such copy gets a rate cap (copy.rate_kbps, default 250 KB/s: rsync --bwlimit unless the caller set
  a lower one; scp -l) so logins keep working, and rsync --partial, with a retry loop that resumes after
  a cut (rsync exit 10, 12, 30, 35, 255);
- an upload over copy.bulk_mb (default 50 MB, measured on the local files) also takes one of copy.slots
  host-wide slots (default 1) in arrival order, for all projects; it never times out into running anyway.
Downloads and small copies skip the queue. A copy whose route does not cross a forward, a local copy and
copy.lane off run the real tool untouched.
"""
from __future__ import annotations

import ctypes
import os
import re
import shlex
import subprocess
import sys
import time

from . import netwait, util

ENV_LANE, ENV_SLOTS, ENV_BULK, ENV_RATE = "TTP_COPY_LANE", "TTP_COPY_SLOTS", "TTP_COPY_BULK_MB", "TTP_COPY_RATE_KBPS"
FLAG = "copy_lane"   # release flag (rollout.FLAGS): the lane is on in the rings that have it
MARK = "# tt-project rsync wrapper"
RESOURCE = "bridge-copy"
BULK_MB, RATE_KBPS, SLOTS = 50, 250, 1
RETRY_RC = (10, 12, 30, 35, 255)   # rsync: socket I/O, protocol stream, timeout, connection and ssh errors
TRIES, POLL_S, BACKOFF_S = 8, 2.0, 5.0
RSYNC_VALUE_LONG = {"--rsh", "--bwlimit", "--partial-dir", "--exclude", "--include", "--filter", "--files-from",
                    "--exclude-from", "--include-from", "--log-file", "--rsync-path", "--timeout", "--port",
                    "--compare-dest", "--copy-dest", "--link-dest", "--backup-dir", "--suffix", "--temp-dir",
                    "--max-size", "--min-size", "--chmod", "--chown", "--usermap", "--groupmap", "--out-format",
                    "--contimeout", "--address", "--sockopts", "--info", "--debug", "--read-batch",
                    "--write-batch", "--only-write-batch", "--block-size", "--modify-window", "--skip-compress"}
RSYNC_VALUE_SHORT = "efBMT@"   # these short rsync options take a value
SCP_VALUE_SHORT = "PilFcJoSD"


def env(cfg: dict | None) -> dict[str, str]:
    """The variables a run's or command's environment carries for a copy (config copy.*): the lane
    switch, the host-wide slots, the upload size (MB) over which a copy queues, and the rate cap (KB/s)."""
    c = (cfg or {}).get("copy")
    c = c if isinstance(c, dict) else {}
    return {ENV_LANE: "1" if str(c.get("lane", False)).strip().lower() in ("1", "true", "on", "yes") else "0",
            ENV_SLOTS: str(int(util.num_in(c.get("slots", SLOTS), 1, 64, SLOTS))),
            ENV_BULK: str(int(util.num_in(c.get("bulk_mb", BULK_MB), 0, 10 ** 7, BULK_MB))),
            ENV_RATE: str(int(util.num_in(c.get("rate_kbps", RATE_KBPS), 0, 10 ** 7, RATE_KBPS)))}


def ring_gate(cfg: dict, project: str, raw: dict | None) -> dict:
    """Apply the `copy_lane` release flag to `cfg`, in place: a project its rings cover has `copy.lane` on.
    The project's own `copy.lane` wins as written."""
    from . import rollout
    try:
        if not rollout.own_setting(raw, rollout.FLAGS[FLAG]["key"]) and rollout.on(FLAG, project, raw):
            cfg.setdefault("copy", {})["lane"] = True
    except Exception:
        pass
    return cfg


def _setting(name: str, default: int) -> int:
    return int(util.num_in(util.as_float(os.environ.get(name), default), 0, 10 ** 7, default))


def parse(tool: str, args: list[str]) -> tuple[list[int], dict[str, str]]:
    """(the indexes in `args` of its operands, the options given with their values) for rsync or scp: a bare
    `--` ends the options; an option that takes a value (a short one, or a long one without `=`) keeps the next word."""
    long_value = RSYNC_VALUE_LONG if tool == "rsync" else set()
    short_value = RSYNC_VALUE_SHORT if tool == "rsync" else SCP_VALUE_SHORT
    ops, given, i, ended = [], {}, 0, False
    while i < len(args):
        a = args[i]
        if ended or a == "-" or not a.startswith("-"):
            ops.append(i)
        elif a == "--":
            ended = True
        elif a.startswith("--"):
            k, eq, v = a.partition("=")
            if not eq and k in long_value and i + 1 < len(args):
                i += 1
                v = args[i]
            given[k] = v
        else:
            for n, ch in enumerate(a[1:], 1):
                given["-" + ch] = ""
                if ch in short_value:
                    rest = a[n + 1:]
                    if not rest and i + 1 < len(args):
                        i += 1
                        rest = args[i]
                    given["-" + ch] = rest
                    break
        i += 1
    return ops, given


def remote_host(operand: str) -> str | None:
    """The host of `[user@]host:path`, None for a local path, an rsync:// url or a host::module."""
    if operand.startswith(("/", "./", "../", "rsync://")) or "::" in operand:
        return None
    m = re.match(r"^(?:[^@/:]+@)?(\[[0-9a-fA-F:]+\]|[^@/:]+):", operand)
    return m.group(1) if m else None


def crosses_bridge(host: str, ssh_words: list[str] | None = None, depth: int = 3) -> bool:
    """Whether ssh reaches `host` through the loopback address: its resolved name is one (`ssh -G`, which
    reads the config and connects nowhere), or its ProxyJump or ProxyCommand names one, directly or by an alias
    whose own route does. Any trouble asking is False: the copy then runs untouched."""
    try:
        out = subprocess.run([*(ssh_words or ["ssh"]), "-G", host], capture_output=True, text=True, timeout=15,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    got = {k: v for k, _, v in (ln.partition(" ") for ln in out.splitlines())}
    if netwait.loopback(got.get("hostname", "")):
        return True
    cmd = got.get("proxycommand", "none")
    if cmd != "none":
        try:
            words = shlex.split(cmd)
        except ValueError:
            words = cmd.split()
        hop = next((netwait._ssh_target(words[i + 1:]) for i, w in enumerate(words) if os.path.basename(w) == "ssh"), "")
        if hop and depth > 0 and (netwait.loopback(hop) or crosses_bridge(hop, ssh_words, depth - 1)):
            return True
        if any(netwait.loopback(x) for w in words for x in re.split(r"[,=:]", w) if x):
            return True
    jump = got.get("proxyjump", "none")
    if jump == "none" or depth <= 0:
        return False
    return any(netwait.loopback(h := netwait._hop_host(hop)) or crosses_bridge(h, ssh_words, depth - 1)
               for hop in jump.split(","))


def local_mb(paths: list[str], over_mb: float, max_files: int = 200000) -> float:
    """The size in MB of local files and trees, counted until it passes `over_mb` (or `max_files` entries,
    counted as over): enough to say bulk or not."""
    total, seen, limit = 0, 0, over_mb * 1048576
    for p in paths:
        if os.path.isdir(p):
            walk = ((d, fs) for d, _, fs in os.walk(p))
        else:
            walk = [(os.path.dirname(p) or ".", [os.path.basename(p)])]
        for d, files in walk:
            for f in files:
                seen += 1
                try:
                    total += os.lstat(os.path.join(d, f)).st_size
                except OSError:
                    pass
                if total > limit or seen > max_files:
                    return over_mb + 1
    return total / 1048576


def _kbps(v: str) -> float | None:
    """rsync's --bwlimit value in KB/s: a number with an optional K, M or G (default K)."""
    m = re.match(r"^(\d+(?:\.\d+)?)([KMGkmg]?)(?:i?[Bb])?$", v.strip())
    return float(m.group(1)) * {"": 1, "k": 1, "m": 1024, "g": 1048576}[m.group(2).lower()] if m else None


def capped(tool: str, args: list[str], given: dict[str, str], rate: int) -> list[str]:
    """`args` with the rate cap and, for rsync, --partial: a caller's lower limit (and its own partial
    setting) stays; rsync's --bwlimit and scp's -l (kbit/s) become the cap otherwise."""
    out, found = list(args), False
    for i, a in enumerate(out):
        if tool == "rsync" and (a == "--bwlimit" or a.startswith("--bwlimit=")):
            found = True
            k = _kbps(a.partition("=")[2] if "=" in a else out[i + 1] if i + 1 < len(out) else "")
            if rate and (k is None or k == 0 or k > rate):
                if "=" in a:
                    out[i] = f"--bwlimit={rate}"
                elif i + 1 < len(out):
                    out[i + 1] = str(rate)
        elif tool == "scp" and (a == "-l" or re.fullmatch(r"-l\d+(\.\d+)?", a)):
            found = True
            joined = a != "-l"
            if rate and not 0 < util.as_float(a[2:] if joined else out[i + 1] if i + 1 < len(out) else "", 0) <= rate * 8:
                if joined:
                    out[i] = f"-l{rate * 8}"
                elif i + 1 < len(out):
                    out[i + 1] = str(rate * 8)
    pre = [] if found or not rate else ([f"--bwlimit={rate}"] if tool == "rsync" else ["-l", str(rate * 8)])
    if tool == "rsync" and not {"--partial", "--no-partial", "--partial-dir", "-P"} & set(given):
        pre.append("--partial")
    return [*pre, *out]


def real_tool(name: str) -> str | None:
    """The first `name` on PATH that is not a harness rsync wrapper (it carries MARK)."""
    for d in os.environ.get("PATH", "").split(":"):
        c = os.path.join(d or ".", name)
        if os.access(c, os.X_OK) and not os.path.isdir(c):
            try:
                with open(c, "rb") as f:
                    if MARK.encode() in f.read(600):
                        continue
            except OSError:
                pass
            return c
    return None


def _child_dies_with_us() -> None:   # PR_SET_PDEATHSIG: a killed ttp copy takes its rsync, and so the slot's use, with it
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, 15)
    except (OSError, AttributeError):
        pass


def _wait_turn(who: str):
    """The open slot file once it is this process's turn in arrival order; no time limit."""
    from . import locks, shared
    locks_dir = shared.root()
    paths = locks.slot_paths(locks_dir, RESOURCE, _setting(ENV_SLOTS, SLOTS))
    try:
        ticket = locks.enqueue(locks_dir, RESOURCE, who)
    except OSError:   # no queue: plain polling
        ticket = None
    told = False
    try:
        while True:
            if ticket and locks.dropped(ticket):   # the queue lost our place: line up again
                ticket = locks.enqueue(locks_dir, RESOURCE, who)
            f = (locks.take_in_turn(locks_dir, RESOURCE, ticket, paths, who, "bridge copy") if ticket
                 else locks.try_take(paths, who, "bridge copy"))
            if f:
                return f
            if not told:
                told = True
                ahead = len(locks.queued(locks_dir, RESOURCE)) - 1 if ticket else 0
                print(f"ttp copy: waiting for the bridge copy lane ({ahead} ahead; held by "
                      f"{', '.join(locks.holders_now(paths)) or 'another copy'})", file=sys.stderr, flush=True)
            time.sleep(POLL_S)
    finally:
        locks.dequeue(ticket)


def run(tool: str, args: list[str]) -> int:
    """Run `tool args` as the module says; the real tool's exit code (the last try's, after retries)."""
    real = real_tool(tool)
    if not real:
        print(f"{tool}: not found on PATH", file=sys.stderr)
        return 127
    plain = lambda: os.execv(real, [tool, *args])   # noqa: E731 (the call as it was; it does not return)
    if os.environ.get(ENV_LANE) != "1" or tool not in ("rsync", "scp"):
        return plain()
    ops, given = parse(tool, args)
    hosts = [remote_host(args[i]) for i in ops]
    if not any(hosts):
        return plain()
    try:
        ssh = shlex.split(given.get("-e") or given.get("--rsh") or os.environ.get("RSYNC_RSH", "") or "ssh") \
            if tool == "rsync" else ["ssh", *(w for f in ("-F", "-J", "-o") if f in given for w in (f, given[f]))]
    except ValueError:
        return plain()
    if tool == "scp" and {"-S", "-D"} & set(given) or not ssh or os.path.basename(ssh[0]) != "ssh":
        return plain()
    if not any(crosses_bridge(h, ssh) for h in dict.fromkeys(h for h in hosts if h)):
        return plain()
    upload = hosts[-1] is not None and not any(hosts[:-1]) and len(ops) > 1
    held = None
    if upload and (not (bulk := _setting(ENV_BULK, BULK_MB)) or
                   local_mb([args[i] for i in ops[:-1]], bulk) > bulk):
        held = _wait_turn(f"pid {os.getpid()} (ttp copy {tool})")
    try:
        argv = [real, *capped(tool, args, given, _setting(ENV_RATE, RATE_KBPS))]
        stdin_list = "-" in (given.get("--files-from"), given.get("--exclude-from"), given.get("--include-from"))
        tries = TRIES if tool == "rsync" and not stdin_list else 1
        for n in range(1, tries + 1):
            rc = subprocess.call(argv, preexec_fn=_child_dies_with_us)
            rc = 128 - rc if rc < 0 else rc   # killed by a signal: the shell's 128+signal
            if rc not in RETRY_RC or n == tries or rc == 255 and n == 3:   # a login that fails is not worth 8 tries
                return rc
            print(f"ttp copy: {tool} cut (exit {rc}); resuming, try {n + 1} of {tries}", file=sys.stderr, flush=True)
            time.sleep(min(BACKOFF_S * n, 6 * BACKOFF_S))
        return rc
    finally:
        if held is not None:
            held.close()
