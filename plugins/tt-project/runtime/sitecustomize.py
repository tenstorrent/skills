# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Device reset and power commands from a run's Python (ttp/devguard.py): imported as `sitecustomize` by any
Python that has this runtime folder on its PYTHONPATH, acting only in a run (TTP_RUN_DIR set: every worker and coordinator run), script files
included. One audit hook refuses a child process (subprocess, os.exec*, os.posix_spawn, os.spawn, os.system)
whose command names tt-smi, ipmitool or tt-device-mcp (also behind sudo, env or `sh -c`) in a reset or power
form that no open machine change allows, whatever the tool's path, with PermissionError. Standard library only
until a command names one of these tools. Then it runs the host's own sitecustomize."""
import os
import shlex
import sys
import threading

TOOLS = ("tt-smi", "ipmitool", "tt-device-mcp")
ARGV = {"subprocess.Popen": (0, 1), "os.exec": (0, 1), "os.posix_spawn": (0, 1), "os.spawn": (1, 2)}   # (path, argv) indexes
busy = threading.local()   # per thread: another thread's reset is still checked


def _command_text(ev, args):
    """The child's command as shell text: its program (the path that really runs) and the rest of its argv."""
    if ev == "os.system":
        return os.fsdecode(args[0])
    path, argv = args[ARGV[ev][0]], args[ARGV[ev][1]]
    argv = [os.fsdecode(a) for a in (argv if isinstance(argv, (list, tuple)) else [argv])]
    return shlex.join([os.fsdecode(path) if path is not None else argv[0], *argv[1:]])


def _refuse_reset(ev, args):
    if getattr(busy, "on", False) or ev not in ARGV and ev != "os.system" or not os.environ.get("TTP_RUN_DIR"):
        return
    try:
        text = _command_text(ev, args)
        if not any(t in text for t in TOOLS):
            return
    except Exception:
        return
    busy.on = True
    try:
        from ttp import hook
        why = hook.device_reset(text)
    except Exception as e:
        why = f"the machine-change ledger could not be read ({type(e).__name__})"
    finally:
        busy.on = False
    if why:
        raise PermissionError(f"tt-project: {why}")


def _chain():
    """The host's own sitecustomize: the next one on sys.path."""
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for d in sys.path:
        f = os.path.join(d, "sitecustomize.py")
        if d and os.path.abspath(d) != here and os.path.isfile(f):
            spec = importlib.util.spec_from_file_location("_ttp_host_sitecustomize", f)
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
            return


if hasattr(sys, "addaudithook"):
    sys.addaudithook(_refuse_reset)
_chain()
