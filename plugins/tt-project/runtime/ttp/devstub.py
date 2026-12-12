# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Stub device tools first on PATH, so no commit's tests can reach a real device broker, board or BMC.

Every check run (push.check_env: `ttp checks`, the push queue, post-land checks, local and spill) and
every bench, replay, grade and A/B cell (cellenv.env, benchrun.isolate) puts a folder of stubs ahead of
everything else: tt-device-mcp, tt-smi and ipmitool. Each exits 97 and says on stderr that a harness stub
refused it. A run that really needs the device says so explicitly: TTP_DEVICE_TOOLS=real (a check's own
`env` setting, a bench or replay run's own env, a cell option `device_tools`) makes the stub hand the call to the next real tool on PATH.
Stubbed is the default. Standard library only: remote_stub_lines puts the same scripts on a spill host."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

TOOLS = ("tt-device-mcp", "tt-smi", "ipmitool")
ENV = "TTP_DEVICE_TOOLS"   # "real": the stubs pass calls on to the real tools
BIN_ENV = "TTP_DEVSTUB_BIN"   # the stub folder, for a wrapper that puts its own PATH first (remotecheck.REFRONT)
EXIT = 97
NL = "\n"
STUB_MODE = 0o755
PRIVATE_MODE = 0o700
NONCE_BYTES = 8
MARK = ".ttp-devstub"   # in the stub folder, so a nested run replaces it rather than stacking a second


def stub_script(name: str) -> str:
    return (f'#!/bin/sh\nif [ "${{{ENV}:-}}" = real ]; then\n'
            '  d=$(cd "$(dirname "$0")" && pwd); p=; IFS=:\n'
            '  for x in $PATH; do [ "$x" = "$d" ] || p="$p${p:+:}$x"; done; unset IFS\n'
            f'  PATH=$p; export PATH; exec {name} "$@"\nfi\n'
            f"echo '{name}: refused by a harness stub (device tools are off in check and cell runs; "
            f"an explicit {ENV}=real lifts it)' >&2\nexit {EXIT}\n")


def write_stubs(folder: Path) -> Path:
    """`folder` holding one stub per tool (written where missing); returns it."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in TOOLS:
        if not (f := folder / name).exists():
            tmp = folder / f".{name}.{os.getpid()}.tmp"   # one per process: two first runs share a folder
            tmp.write_text(stub_script(name))
            os.chmod(tmp, STUB_MODE)
            os.replace(tmp, f)
    (folder / MARK).touch()
    return folder


def _own_folder() -> Path:
    """The shared fallback folder: this account's, in the temp dir, made private and used only if ours."""
    d = Path(tempfile.gettempdir()) / f"ttp-devstub-{os.getuid()}"
    try:
        d.mkdir(mode=PRIVATE_MODE, exist_ok=True)
        if d.is_symlink() or d.stat().st_uid != os.getuid():
            raise OSError("not ours")
        return d
    except OSError:
        return Path(tempfile.mkdtemp(prefix="ttp-devstub-"))


def front(env: dict, folder: Path | str | None = None) -> dict:
    """`env` with the stubs first on PATH (any other stub folder of an outer run replaced), BIN_ENV naming
    them. `folder`: where they live (default: the account's folder in the temp dir)."""
    try:
        bin_dir = write_stubs(Path(folder) if folder else _own_folder())
    except OSError:   # a full or unwritable folder: a private one, never a run without the stubs
        bin_dir = write_stubs(Path(tempfile.mkdtemp(prefix="ttp-devstub-")))
    rest = [d for d in env.get("PATH", os.defpath).split(os.pathsep)
            if d and d != str(bin_dir) and not os.path.exists(os.path.join(d, MARK))]
    return {**env, BIN_ENV: str(bin_dir), "PATH": os.pathsep.join([str(bin_dir), *rest])}


def remote_stub_lines(where: str) -> str:
    """Shell lines for a spill host: write the stubs into folder `where` there and put it first on PATH."""
    import secrets
    import shlex
    w = shlex.quote(where)
    out = f"mkdir -p {w}/devstub\n"
    for name in TOOLS:
        end = f"TTP_STUB_{secrets.token_hex(NONCE_BYTES)}"
        out += f"cat > {w}/devstub/{name} <<'{end}'\n{stub_script(name).rstrip(NL)}\n{end}\nchmod {STUB_MODE:o} {w}/devstub/{name}\n"
    return out + f'{BIN_ENV}="$PWD"/{w}/devstub; export {BIN_ENV}; PATH="${BIN_ENV}${{PATH:+:$PATH}}"; export PATH\n'
