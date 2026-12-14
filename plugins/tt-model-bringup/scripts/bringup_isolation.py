"""Preflight restricted bring-up runs in an operator-prepared container."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
from typing import Any

from check_model_contract import ContractError


def _in_container() -> bool:
    return sys.platform == "linux" and any(
        pathlib.Path(marker).is_file() for marker in ("/.dockerenv", "/run/.containerenv")
    )


def _check_hidden(path: pathlib.Path, write_root: pathlib.Path) -> None:
    if path == write_root:
        return
    if not path.exists() and not path.is_symlink():
        return
    if path not in write_root.parents or not path.is_dir() or path.is_symlink():
        raise ContractError(f"forbidden read root is visible in the run workspace: {path}")
    for child in path.iterdir():
        _check_hidden(child, write_root)


def verify_run_isolation(contract: dict[str, Any], repo: pathlib.Path) -> None:
    paths = contract["paths"]
    forbidden = paths["forbidden_read_roots"]
    if not forbidden:
        return
    if not _in_container():
        raise ContractError("forbidden_read_roots requires an isolated Docker or Podman workspace")

    write_root = repo / paths["write_root"].strip()
    if write_root.resolve() != write_root:
        raise ContractError("paths.write_root must not use symlinks in an isolated workspace")
    git_dir = repo / ".git"
    shared_git_paths = (git_dir / "commondir", git_dir / "objects/info/alternates")
    git_overrides = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
    if (
        not git_dir.is_dir()
        or git_dir.resolve() != git_dir
        or (git_dir / "objects").resolve() != git_dir / "objects"
        or any(path.exists() or path.is_symlink() for path in shared_git_paths)
        or any(os.environ.get(name) for name in git_overrides)
    ):
        raise ContractError("isolated workspace requires its own Git repository without shared objects")

    forbidden = [pathlib.PurePosixPath(root.strip()).as_posix() for root in forbidden]
    for root in forbidden:
        path = repo / root
        if path == write_root or write_root in path.parents:
            raise ContractError("forbidden roots must not be inside or equal to paths.write_root")
        _check_hidden(path, write_root)

    # A normal checkout can still expose a deleted model through reachable Git history.
    literal = [f":(top,literal){root}" for root in forbidden]
    exclude = f":(top,exclude,literal){write_root.relative_to(repo).as_posix()}"
    result = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--all", "--reflog", "--format=%H", "--", *literal, exclude],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise ContractError("could not verify Git history in the isolated workspace")
    if result.stdout.strip():
        raise ContractError("forbidden roots are present in Git history; initialize Git from the curated workspace")
