"""Roll a stage back to its starting point after it read a forbidden source."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import tempfile


class RecoveryError(RuntimeError):
    """The stage cannot be rolled back without risking work it does not own."""


def _git(repo: pathlib.Path, *args: str, stdin: str | None = None) -> str:
    data = None if stdin is None else os.fsencode(stdin)
    result = subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True)
    if result.returncode:
        raise RecoveryError(f"git {args[0]} failed: {os.fsdecode(result.stderr).strip()}")
    return os.fsdecode(result.stdout)


def _copy(source: pathlib.Path, target: pathlib.Path) -> None:
    shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))


class StageRecovery:
    """Snapshot of one stage's write root and repository position, kept on disk so resumes can use it."""

    def __init__(self, repo: pathlib.Path, write_root: str, log_dir: pathlib.Path, name: str) -> None:
        self.repo = repo
        self.write_root = write_root
        self.log_dir = log_dir
        self.name = name
        self.snapshot = log_dir / f"{name}.snapshot"
        self.rejected = log_dir / f"{name}.rejected"

    def _outside_changes(self) -> dict[str, list]:
        """Fingerprint uncommitted files that the stage has no permission to change."""
        own = [self.write_root]
        if self.log_dir.resolve().is_relative_to(self.repo):
            own.append(self.log_dir.resolve().relative_to(self.repo).as_posix())
        excludes = [f":(top,exclude,literal){path}" for path in own]
        output = _git(
            self.repo, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--", ":/", *excludes
        )
        changes = {}
        for entry in filter(None, output.split("\0")):
            path = self.repo / entry[3:]
            stat = path.lstat() if os.path.lexists(path) else None
            changes[entry[3:]] = [entry[:2], stat.st_size, stat.st_mtime_ns] if stat else [entry[:2]]
        return changes

    def _own_paths(self) -> str:
        return f":(top,literal){self.write_root}"

    def _intent_to_add(self) -> str:
        # Against an empty tree, both diffs list the same entries except for intent-to-add.
        empty_tree = _git(self.repo, "mktree", stdin="").strip()

        def paths(visibility: str) -> set[str]:
            output = _git(
                self.repo, "diff", "--cached", "--name-only", "--no-renames", "-z",
                visibility, empty_tree, "--", self._own_paths(),
            )
            return set(filter(None, output.split("\0")))

        intent_to_add = paths("--ita-visible-in-index") - paths("--ita-invisible-in-index")
        return "".join(path + "\0" for path in sorted(intent_to_add))

    def _restore_index(self, index: str, intent_to_add: str) -> None:
        paths = set(filter(None, intent_to_add.split("\0")))
        entries = {}
        regular = []
        for entry in filter(None, index.split("\0")):
            metadata, _, path = entry.partition("\t")
            if path in paths:
                entries[path] = metadata.split()[0]
            else:
                regular.append(entry + "\0")

        with tempfile.TemporaryDirectory(dir=self.snapshot, prefix="intent-to-add-") as temporary:
            # Let Git recreate the flags from stand-ins with the saved modes. The
            # actual worktree file may have been removed or changed since git add -N.
            for path, mode in entries.items():
                relative = pathlib.PurePosixPath(path)
                if (
                    not relative.is_relative_to(self.write_root)
                    or ".." in relative.parts
                    or mode not in {"100644", "100755", "120000"}
                ):
                    raise RecoveryError("invalid intent-to-add entry in the stage snapshot")
                stub = pathlib.Path(temporary) / relative
                stub.parent.mkdir(parents=True, exist_ok=True)
                if mode == "120000":
                    stub.symlink_to(".")
                else:
                    stub.touch()
                    stub.chmod(0o700 if mode == "100755" else 0o600)
            if entries.keys() != paths:
                raise RecoveryError("intent-to-add entry is missing from the saved index")

            _git(self.repo, "rm", "-r", "-q", "-f", "--cached", "--ignore-unmatch", "--", self._own_paths())
            _git(self.repo, "update-index", "-z", "--index-info", stdin="".join(regular))
            if paths:
                _git(
                    self.repo, "-c", "core.filemode=true", "-c", "core.symlinks=true",
                    f"--work-tree={temporary}", "--literal-pathspecs", "add", "-N", "-f",
                    "--pathspec-from-file=-", "--pathspec-file-nul", stdin=intent_to_add,
                )

    def _branch(self) -> str:
        return _git(self.repo, "rev-parse", "--symbolic-full-name", "HEAD").strip()

    def save(self) -> None:
        if self.write_root == ".":
            raise RecoveryError("forbidden_read_roots requires paths.write_root to be a subdirectory")
        if self.log_dir.resolve().is_relative_to((self.repo / self.write_root).resolve()):
            raise RecoveryError("the stage log directory must be outside paths.write_root")
        if self.snapshot.exists():
            shutil.rmtree(self.snapshot)
        state = {
            "head": _git(self.repo, "rev-parse", "HEAD").strip(),
            "branch": self._branch(),
            "outside": self._outside_changes(),
            "index": _git(self.repo, "ls-files", "--stage", "-z", "--", self._own_paths()),
            "intent_to_add": self._intent_to_add(),
        }
        self.snapshot.mkdir()
        if (self.repo / self.write_root).exists():
            _copy(self.repo / self.write_root, self.snapshot / "files")
        # Written last: a snapshot without it is incomplete and must not be restored.
        (self.snapshot / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def discard(self) -> None:
        shutil.rmtree(self.snapshot, ignore_errors=True)

    def roll_back(self) -> list[str]:
        """Set the attempt aside, restore the snapshot and return the commits the attempt made."""
        state_path = self.snapshot / "state.json"
        if not state_path.is_file():
            raise RecoveryError("the stage has no complete snapshot")
        if self.rejected.exists():
            raise RecoveryError("the stage was already restarted once")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        index = state.get("index")
        intent_to_add = state.get("intent_to_add", "")
        if not isinstance(index, str) or not isinstance(intent_to_add, str):
            raise RecoveryError("the stage snapshot has no complete Git index data")
        if "intent_to_add" not in state:
            empty_blob = _git(self.repo, "hash-object", "--stdin", stdin="").strip()
            if any(entry.partition("\t")[0].split()[1] == empty_blob for entry in index.split("\0") if entry):
                raise RecoveryError("the older snapshot cannot distinguish intent-to-add from staged empty files")
        base = state["head"]
        head = _git(self.repo, "rev-parse", "HEAD").strip()
        if self._branch() != state["branch"] or _git(self.repo, "merge-base", base, head).strip() != base:
            raise RecoveryError("the stage switched branches or rewrote history")
        exclude = f":(top,exclude,literal){self.write_root}"
        committed = _git(self.repo, "diff", "--name-only", "--no-renames", base, head, "--", ":/", exclude).splitlines()
        now = self._outside_changes()
        before = state["outside"]
        outside = sorted({*committed, *(path for path in {*now, *before} if now.get(path) != before.get(path))})
        if outside:
            raise RecoveryError(f"files changed outside {self.write_root}: {', '.join(outside[:20])}")

        self.rejected.mkdir()
        for path in list(self.log_dir.glob(f"{self.name}.*")):
            if path not in (self.snapshot, self.rejected):
                shutil.move(path, self.rejected / path.name)
        output = self.repo / self.write_root
        if output.exists():
            shutil.move(output, self.rejected / "output")
        if (self.snapshot / "files").exists():
            _copy(self.snapshot / "files", output)

        commits = _git(self.repo, "rev-list", f"{base}..{head}").split()
        if commits:
            # Every committed change is inside write_root, so the base tree is the exact state to restore.
            message = f"Restore {self.write_root} after a rejected bring-up attempt"
            restored = _git(self.repo, "commit-tree", f"{base}^{{tree}}", "-p", head, "-m", message).strip()
            _git(self.repo, "update-ref", "-m", "multigoal: restart stage", "HEAD", restored, head)
        self._restore_index(index, intent_to_add)
        return commits
