# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Worker sweep guard: hook.py and the GLM shell refuse a Bash call that walks the whole drive or a home folder,
or sizes a tree outside the task's reach. Each such walk costs minutes of disk and CPU on a host every project
shares, and on macOS pops a privacy dialog per protected folder.

Refused, through wrappers, `sh -c` and pipelines (hook._all_segments):
- find and bfs (a `-maxdepth` of 2 or less lists the top and passes), fd and fdfind, grep -r/-R, rg, ag and ack rooted at / , ~, $HOME, the home folder or a folder above
  it (knownpaths.walk_root_ok), also when they name no root and the working folder is one;
- updatedb;
- du over such a root, or over a folder outside the working folder, the temp folders, the run's folder and the
  project's known folders (`ttp paths`): `ttp du <path>` answers from a cache.
A search rooted at the project's runs folder itself (a walk of every run folder) is refused too; one run's
folder below it passes.
A path the shell builds ($X, $(...)) is not resolved and passes; so does a search inside the project tree or any
folder the task works in.
"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from . import knownpaths

SEARCHERS = {"find", "bfs", "grep", "egrep", "fgrep", "rg", "ag", "ack", "fd", "fdfind"}
FIND_FLAGS = {"-H", "-L", "-P", "-E", "-d", "-s", "-x", "-S"}
HOME_RE = re.compile(r"^(~|\$HOME|\$\{HOME\})(?=/|$)")
ADVICE = ("search below the project tree or a folder the task names, never from / or the home folder; the "
          "folders a run needs are in `ttp paths`, and a folder's size is `ttp du <path>` (a cached answer)")


def _abs(word: str, cwd: str | None, pick: bool = False) -> str | None:
    """`word` as an absolute path, or None when the shell builds it ($X, a substitution). A glob is the
    folder before its first wildcard; with `pick` (grep, rg: the words are files) a last part that names files
    (`~/*.log`) is no folder to walk."""
    word = HOME_RE.sub(os.path.expanduser("~"), word)
    if re.search(r"[$`]", word) or (cwd is None and not word.startswith("/")):
        return None
    parts = word.split("/")
    wild = next((i for i, x in enumerate(parts) if re.search(r"[*?\[]", x)), None)
    if wild is not None:
        if pick and wild == len(parts) - 1 and re.search(r"[^*?\[\]]", parts[wild]):
            return None
        word = "/".join(parts[:wild]) or ("/" if word.startswith("/") else ".")
    return os.path.normpath(os.path.join(cwd or "/", word))


def _roots(argv: list[str]) -> list[str] | None:
    """The folders a search command walks (`.` when it names none), or None when it is no recursive search."""
    name, args = os.path.basename(argv[0]), argv[1:]
    if name in ("find", "bfs"):
        roots, i = [], 0
        while i < len(args):
            if args[i] == "--":
                i += 1
            elif args[i] == "-D":
                i += 2
            elif args[i] in FIND_FLAGS or re.fullmatch(r"-O\d", args[i]):
                i += 1
            elif args[i] == "-f" and name == "bfs":
                roots += args[i + 1:i + 2]
                i += 2
            elif args[i][:1] in "-(!," and args[i] != "-":
                break
            else:
                roots.append(args[i])
                i += 1
        shallow = re.search(r"-maxdepth\s+[0-2]\b", " ".join(args))   # a listing of the top, not a sweep
        return [] if shallow else roots or ["."]
    opts = [a for a in args if a.startswith("-") and a != "-"]
    if name in ("grep", "egrep", "fgrep") and not any(
            re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z0-9]*|--(?:dereference-)?recursive|--directories=recurse", a) for a in opts) \
            and "recurse" not in args:
        return None
    given = any(re.fullmatch(r"-[a-zA-Z]*[ef][a-zA-Z0-9]*|--regexp.*|--file.*|--files", a) for a in opts)
    words = [a for a in args if not a.startswith("-") or a == "-"]
    return (words if given else words[1:]) or ["."]


def _du_roots(argv: list[str]) -> list[str]:
    return [a for a in argv[1:] if not a.startswith("-")] or ["."]


def _allowed(path: str, cwd: str | None) -> bool:
    """Whether a `du` of `path` stays in the working folder, a temp folder, the run's own or a known folder."""
    from . import project
    own = [cwd] if cwd and knownpaths.walk_root_ok(cwd) else []   # a working folder that is a root allows nothing
    own += [tempfile.gettempdir(), "/tmp", "/var/tmp", str(project.HOME_DIR), os.environ.get("TTP_RUN_DIR") or "/nonexistent"]
    if base := os.environ.get("TTP_PROJECT"):
        try:
            own += [str(v) for _, v in knownpaths.known(project.Project(base))]
        except Exception:   # a project that cannot be read leaves the working folder and temp folders
            pass
    return any(path == o or path.startswith(o.rstrip("/") + "/") for o in own if o)


def _runs_folder(path: str) -> bool:
    """Whether `path` is this project's runs folder itself (every run's folder below it, tens of thousands)."""
    if not path.endswith("/runs") or not (base := os.environ.get("TTP_PROJECT")):
        return False
    from . import project
    try:
        return Path(path) == project.Project(base).runs.absolute()
    except Exception:   # a project that cannot be read has no runs folder to name
        return False


def _after_cd(argv: list[str], cwd: str | None) -> str | None:
    """The working folder after a `cd`/`pushd` (None once it is unclear: a built or relative-from-unknown target)."""
    from . import hook
    target = hook._cd_target(argv)
    if len(argv) == 1:
        return os.path.expanduser("~")
    if target is None and HOME_RE.match(argv[-1]):
        return _abs(argv[-1], cwd)
    if target is None or (cwd is None and not os.path.isabs(target)):
        return None
    return os.path.normpath(os.path.join(cwd or "/", target))


def refusal(segments: list[list[str]], cwd: str | None) -> str | None:
    """Why one of `segments` (simple commands, wrappers stripped) is refused, else None; a `cd` before a
    search moves the working folder it is judged from."""
    for argv in segments:
        if not argv:
            continue
        name = os.path.basename(argv[0])
        if name in ("cd", "pushd"):
            cwd = _after_cd(argv, cwd)
            continue
        if name == "popd":
            cwd = None
            continue
        if name == "updatedb":
            return f"updatedb walks the whole drive; {ADVICE}"
        roots = _du_roots(argv) if name == "du" else _roots(argv) if name in SEARCHERS else None
        for word in roots or []:
            path = _abs(word, cwd, pick=name in ("grep", "egrep", "fgrep", "rg", "ag", "ack"))
            if path is None:
                continue
            if not knownpaths.walk_root_ok(path):
                return f"{name} over {path} walks the whole drive or the home folder; {ADVICE}"
            if name != "du" and _runs_folder(path):
                return (f"{name} over the runs folder walks every run's folder; search one run folder "
                        f"(state/runs/<id>) or list runs with `ttp runs`; {ADVICE}")
            if name == "du" and not _allowed(path, cwd):
                return f"du over {path}, outside this task's folders, walks a big tree; {ADVICE}"
    return None
