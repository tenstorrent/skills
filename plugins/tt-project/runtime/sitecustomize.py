# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Device reset and power commands from a run's Python (ttp/devguard.py): imported as `sitecustomize` by any
Python that has this runtime folder on its PYTHONPATH, acting only in a run (TTP_RUN_DIR set: every worker and coordinator run), script files
included. One audit hook refuses a child process (subprocess, os.exec*, os.posix_spawn, os.spawn, os.system)
whose command names tt-smi, ipmitool or tt-device-mcp (also behind sudo, env or `sh -c`) in a reset or power
form that no open machine change allows, whatever the tool's path, and an open of a path under DEVICE_DIR on a
broker host outside a Slurm allocation (devguard.open_refusal), with PermissionError. Standard library only
until a command names one of these tools or a device path is opened. Then it runs the host's own sitecustomize."""
import os
import shlex
import sys
import threading

TOOLS = ("tt-smi", "ipmitool", "tt-device-mcp")
ARGV = {"subprocess.Popen": (0, 1), "os.exec": (0, 1), "os.posix_spawn": (0, 1), "os.spawn": (1, 2)}   # (path, argv) indexes
DEVICE_DIR = "/dev/tenstorrent"   # = machines.DEVICE_NODES[0] (a test pins them equal); stdlib-only start-up keeps its own copy
busy = threading.local()   # per thread: another thread's reset is still checked


def _command_text(ev, args):
    """The child's command as shell text: its program (the path that really runs) and the rest of its argv."""
    if ev == "os.system":
        return os.fsdecode(args[0])
    path, argv = args[ARGV[ev][0]], args[ARGV[ev][1]]
    argv = [os.fsdecode(a) for a in (argv if isinstance(argv, (list, tuple)) else [argv])]
    return shlex.join([os.fsdecode(path) if path is not None else argv[0], *argv[1:]])


def _device_path(args):
    """The absolute path an `open` event opens when it is DEVICE_DIR or below it, else None."""
    try:
        p = "/" + os.path.normpath(os.path.abspath(os.fsdecode(args[0]))).lstrip("/")   # normpath keeps a leading `//`
    except (TypeError, ValueError, IndexError):
        return None
    return p if p == DEVICE_DIR or p.startswith(DEVICE_DIR + os.sep) else None


def _refuse_device_use(ev, args):
    if getattr(busy, "on", False) or not (ev == "open" or ev in ARGV or ev == "os.system") or not os.environ.get("TTP_RUN_DIR"):
        return
    try:
        if ev == "open":
            text = _device_path(args)
            if os.environ.get("SLURM_JOB_ID") or not text:
                return
        else:
            text = _command_text(ev, args)
            if not any(t in text for t in TOOLS):
                return
    except Exception:
        return
    busy.on = True
    try:
        from ttp import devguard, hook
        why = devguard.open_refusal(text) if ev == "open" else hook.device_reset(text)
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
    sys.addaudithook(_refuse_device_use)
_chain()
