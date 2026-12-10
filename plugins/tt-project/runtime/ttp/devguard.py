# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Device reset and power commands in a tt-project run.

A run (worker or coordinator, any provider) issues none unless an open machine-change ledger entry for the
target machine has the kind in its `allows` field (`ttp machines change add <alias> ... --allows reset|power|device`)
and the machine is not marked out of service, held or paused (machine_ledger.device_refusal). The
entry's free text is never read.

A run on a broker host (a machine tagged `device`) also opens no /dev/tenstorrent node itself unless an open
change there allows `device` (open_refusal). Its sanctioned routes are a broker job, `ttp lock <device> --` and
`ttp devq` (they strip the device mask record from the command's environment), and its own Slurm allocation.

Three layers use the same decision:
1. The wrappers template/bin/{tt-smi,ipmitool,tt-device-mcp,sudo}: the project's bin folder is first on every run's PATH, so
   a tool called by name refuses a reset or power form (form) here, else execs the real tool further down PATH.
   The sudo wrapper reads what follows sudo, which is how tt-smi's own `sudo ipmitool raw` is caught.
2. runtime/sitecustomize.py: an audit hook in every run's Python (the daemon puts runtime/ on PYTHONPATH)
   refuses a subprocess, exec or spawn of a tool in a reset or power form by any path, and an open of a
   device node (open_refusal), with PermissionError.
3. The Bash PreToolUse hook (hook.device_reset) refuses the same forms named directly in a command, behind
   sudo, `sh -c` and `ssh <alias>`, for the machine the command targets.

`ttp guards --selftest device` (prove_refusals) proves the refusals with fake tools in a scratch folder.

Not covered: Python started with -I or -S or a scrubbed environment (no audit hook; an unset mask record
included), a compiled program that execs a tool by absolute path or opens a device node itself, a symlink to
a device node, a shell script that calls one by absolute path (nothing
reads its commands), and a command string handed to another program (`tt-device-mcp run '<cmd>'`).
Tests of code that can call these tools put stubs first on PATH and call them by name.
"""
from __future__ import annotations

import os
import re
import sys

TTSMI_RESET = re.compile(r"-[a-zA-Z]{0,3}r=?[\d,]*|--r(?:e(?:s(?:e(?:t)?)?)?)?(?:=.*)?|-{1,2}glx_reset\w*|"
                         r"--galaxy_6u_trays_r\w*")
IPMI_POWER_WORDS = ("power", "raw", "chassis", "mc", "bmc")   # the command word (after its options) that can power a machine
MCP_VALUE_OPTS = ("--port", "--log-dir")
SHIM_TEXT = b"ttp.devguard import"
RESET_MARK = "TTP_DEVGUARD_RESET"   # set for the real tool a wrapper let reset a device
TOOLS = ("tt-smi", "ipmitool", "tt-device-mcp")
WRAPPED = (*TOOLS, "sudo")   # the wrappers in template/bin


def form(prog: str, args: list[str]) -> str | None:
    """"reset" or "power" when `prog args` is a device reset or power form, else None. tt-smi: -r and
    --reset (and their abbreviations), the glx_reset family; ipmitool: `power` (except status), `chassis
    power`, `mc reset` and `raw`; tt-device-mcp: a reset, power or cycle subcommand."""
    prog = os.path.basename(prog)
    if prog == "tt-smi":
        return "reset" if any(TTSMI_RESET.fullmatch(a) for a in args) else None
    if prog == "ipmitool":
        from .coordfix import _ipmi_words
        words = _ipmi_words(args)
        i = next((i for i, w in enumerate(words) if w in IPMI_POWER_WORDS), None)
        if i is None:
            return None
        verbs = words[i + 1:i + 3] + ["", ""]
        if words[i] == "raw" or (words[i] == "power" and verbs[0] not in ("status", "")) or \
                (words[i] == "chassis" and verbs[0] == "power" and verbs[1] not in ("status", "")) or \
                (words[i] in ("mc", "bmc") and verbs[0] == "reset"):
            return "power"
    if prog == "tt-device-mcp":
        rest, skip = [], False
        for a in args:
            if skip or a.startswith("-"):
                skip = not skip and a in MCP_VALUE_OPTS
            else:
                rest.append(a)
        if rest and re.search(r"(?i)reset|power|cycle", rest[0]):
            return "power" if re.search(r"(?i)power|cycle", rest[0]) else "reset"
    return None


def ipmi_host(prog: str, args: list[str]) -> str | None:
    """The remote host an ipmitool call (-H) reaches, else None: its power forms are judged by that machine."""
    if os.path.basename(prog) == "ipmitool" and "-H" in args[:-1]:
        return args[args.index("-H") + 1]
    return None


def allow_refusal(kind: str, alias: str | None) -> str:
    """"" when `kind` is allowed on machine `alias`, else why not. No alias, or an unreadable ledger, refuses.
    While a tt-smi reset an open change allowed runs (RESET_MARK, set by the wrapper), the `sudo ipmitool raw`
    it issues is judged as a reset; the hold, pause and out-of-service checks still apply."""
    try:
        kind = "reset" if os.environ.get(RESET_MARK) else kind
        if not alias:
            return "its machine is not in `ttp machines list`, so no machine change can allow it"
        from . import machine_ledger
        return machine_ledger.device_refusal(alias, kind)
    except Exception as e:
        return f"the machine-change ledger could not be read ({type(e).__name__})"


def reset_refusal(prog: str, args: list[str], alias: str | None) -> str | None:
    """The refusal text when `prog args` is a device reset or power form that nothing allows on `alias`."""
    kind = form(prog, args)
    if not kind or not (reason := allow_refusal(kind, alias)):
        return None
    return (f"refused: `{os.path.basename(prog)} {' '.join(args)[:80]}` is a device {kind} command and {reason}. "
            f"A tt-project run issues none without an open machine-change entry that allows it; a machine held, "
            f"paused or out is never reset")


def open_refusal(path: str) -> str | None:
    """The refusal text when a run opens device node `path` itself on a broker host and nothing allows it: the
    run's environment still carries the device mask record (a command under `ttp lock` or `ttp devq` has it
    stripped), and no open machine change on this machine allows `device`. Slurm and DEVICE_DIR are the hook's."""
    try:
        from . import devq, machines
        if devq.MASK_RECORD not in os.environ or not (alias := machines.device_alias()):
            return None
        if not (reason := allow_refusal("device", alias)):
            return None
    except Exception as e:
        reason = f"the machine-change ledger could not be read ({type(e).__name__})"
        alias = "this machine"
    return (f"refused: opening {path} directly is not allowed in a run on {alias}, which reaches its chips through a "
            f"broker: {reason}. Use a broker job (`ttp devq`, or `ttp lock <device resource> -- <command>`) or your own "
            f"Slurm allocation")


def _is_shim(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return SHIM_TEXT in f.read(4096)
    except OSError:
        return False


def real_tool_on(prog: str, path: str) -> str | None:
    """The first executable `prog` on `path` that is not one of these wrappers."""
    for d in path.split(os.pathsep):
        c = os.path.join(d, prog) if d else ""
        if os.path.isfile(c) and os.access(c, os.X_OK) and not _is_shim(c):
            return c
    return None


def sudo_refusal(args: list[str]) -> str | None:
    """The refusal text when `sudo args` runs a tool of TOOLS in a reset or power form nothing allows on this
    machine (its options, `env` and `sh -c` strings read as hook.device_reset reads them); sudo resets PATH,
    so this wrapper is what catches the `sudo ipmitool` that tt-smi's own reset runs."""
    if not any(t in a for a in args for t in TOOLS):
        return None
    import shlex
    from . import hook
    try:
        return hook.device_reset(shlex.join(["sudo", *args]))
    except Exception as e:
        return f"the machine-change ledger could not be read ({type(e).__name__})"


def main(argv: list[str]) -> int:
    """A wrapper's run: refuse a reset or power form nothing allows on this machine, else exec the real tool."""
    prog, args = os.path.basename(argv[0]), argv[1:]
    here = None
    if prog != "sudo" and form(prog, args):
        try:
            from . import heldwork, machines
            host = ipmi_host(prog, args)
            here = (machines.here() or [None])[0] if host is None else heldwork.alias_for_host(host, machines.load())
        except Exception:
            pass
    if os.environ.get("TTP_RUN_DIR"):   # a tt-project run only: the daemon's own commands pass
        if text := (sudo_refusal(args) if prog == "sudo" else reset_refusal(prog, args, here)):
            print(f"{prog} (tt-project): {text}", file=sys.stderr)
            return 1
        if prog == "tt-smi" and form(prog, args):
            os.environ[RESET_MARK] = "1"
    real = real_tool_on(prog, os.environ.get("PATH", ""))
    if not real:
        print(f"{prog}: not found on PATH", file=sys.stderr)
        return 127
    os.execv(real, [real, *args])
    return 127


FAKE = '#!/bin/sh\necho "REAL $0 $*"\n'
RUNNER = ("import json, subprocess, sys\na, e = json.load(sys.stdin)\nr = subprocess.run(a, env=e, capture_output=True, text=True, timeout=60)\n"
          "print(json.dumps([r.returncode, r.stdout, r.stderr]))")   # run under -I: this process carries no audit hook
CHILD = ("import subprocess, sys\nsubprocess.run([sys.argv[1], '-glx_reset'])\n")   # a tool called by absolute path
OPENER = ("import sitecustomize, sys\nsitecustomize.DEVICE_DIR = sys.argv[1]\nopen(sys.argv[1] + '/0').read()\n"
          "print('REAL opened')\n")   # a fake device folder stands in for /dev/tenstorrent


def prove_refusals(runtime: str | None = None) -> list[tuple[str, bool, str]]:
    """[(scenario, passed, detail)] proving the refusals with fake tools only, in a scratch folder with its own
    HOME, TTP_HOME and machine: the wrappers (found next to `runtime`: template/bin, else bin) by name, a Python
    child calling a tool by absolute path, then an allowing machine change, then a hold. No real tool, device
    or ledger is touched."""
    import json
    import shutil
    import subprocess
    import tempfile
    import time
    from pathlib import Path
    rt = Path(runtime or Path(__file__).resolve().parent.parent)
    src = next((d for d in (rt.parent / "template" / "bin", rt.parent / "bin") if (d / "tt-smi").is_file()), None)
    if src is None:
        return [("wrappers", False, f"no wrapper folder next to {rt}")]
    out: list[tuple[str, bool, str]] = []
    with tempfile.TemporaryDirectory(prefix="ttp-devguard-") as t:
        root = Path(t)
        (root / "bin").mkdir()
        (root / "fake").mkdir()
        (root / "runtime").symlink_to(rt)
        for name in WRAPPED:
            shutil.copy(src / name, root / "bin" / name)
            (root / "fake" / name).write_text(FAKE)
            for d in ("bin", "fake"):
                (root / d / name).chmod(0o755)
        (root / "child.py").write_text(CHILD)
        (root / "opener.py").write_text(OPENER)
        (root / "dev").mkdir()
        (root / "dev" / "0").write_text("")
        path = os.pathsep.join([str(root / "bin"), str(root / "fake"), "/usr/bin", "/bin"])
        env = {"PATH": path, "HOME": str(root / "home"), "XDG_CONFIG_HOME": str(root / "home" / ".config"),
               "GH_CONFIG_DIR": str(root / "home" / "gh"), "TTP_HOME": str(root / "ttp"), "TTP_HOST": "selftest-box", "TTP_RUN_DIR": str(root / "run"),
               "PYTHONPATH": str(root / "runtime"), "TTP_PYTHON": sys.executable}

        def run(argv, more=None):
            r = subprocess.run([sys.executable, "-I", "-c", RUNNER], input=json.dumps([argv, {**env, **(more or {})}]), capture_output=True,
                               text=True, timeout=90)
            rc, so, se = json.loads(r.stdout)
            return rc, ("REAL" in so), ("refused" in se), (se.strip().splitlines() or [""])[-1][:160]

        def check(name, argv, ran, more=None):
            ok_which = all(shutil.which(w, path=path) == str(root / "bin" / w) for w in WRAPPED)
            rc, real, said, err = run(argv, more)
            good = ok_which and real == ran and (rc == 0) == ran and (ran or said)
            out.append((name, good, "" if good else f"rc={rc} real tool ran={real} {err}" if ok_which else "wrapper not first on PATH"))

        def py(code):
            subprocess.run([sys.executable, "-c", code], env=env, check=True, capture_output=True, timeout=60)

        raw = ["sudo", "ipmitool", "raw", "0x30", "0x8B", "0xF", "0xFF", "0x3", "0xF"]
        py("from ttp import machines; machines.add('selftest-box', tags='device')")
        for name, argv in (("tt-smi -glx_reset by name", ["tt-smi", "-glx_reset"]), ("tt-smi -r 0 by name", ["tt-smi", "-r", "0"]),
                           ("sudo ipmitool raw by name", raw), ("ipmitool power cycle by name", ["ipmitool", "power", "cycle"]),
                           ("python child, tt-smi -glx_reset by absolute path", [sys.executable, str(root / "child.py"), str(root / "fake" / "tt-smi")])):
            check(name, argv, False)
        check("tt-smi -ls passes through", ["tt-smi", "-ls"], True)
        py(f"from ttp import machine_ledger as m; m.add_change('selftest-box', 'selftest', 'true', 'selftest', "
           f"expires={time.time() + 600}, extra={{'allows': ['reset']}})")
        check("tt-smi -glx_reset with an open allowing change", ["tt-smi", "-glx_reset"], True)
        check("ipmitool power cycle with a change that allows only reset", ["ipmitool", "power", "cycle"], False)
        from . import devq
        opener, masked = [sys.executable, str(root / "opener.py"), str(root / "dev")], {devq.MASK_RECORD: "1"}
        check("python opening a device node on a broker host", opener, False, masked)
        check("device open inside a Slurm allocation", opener, True, {**masked, "SLURM_JOB_ID": "1"})
        check("device open under the broker route (mask record stripped)", opener, True)
        py(f"from ttp import machine_ledger as m; m.add_change('selftest-box', 'selftest', 'true', 'selftest', "
           f"expires={time.time() + 600}, extra={{'allows': ['device']}})")
        check("device open with an open allowing change", opener, True, masked)
        py(f"from ttp import fleethold; fleethold.set_hold('selftest-box', 'selftest', 'user', 'user', {{'until': {time.time() + 600}}})")
        check("tt-smi -glx_reset on a held machine", ["tt-smi", "-glx_reset"], False)
        check("device open on a held machine", opener, False, masked)
    return out
