"""Tell the agent which sources are off limits and audit its commands afterwards."""

from __future__ import annotations

import json
import os.path
import pathlib
import re
from dataclasses import dataclass
from typing import Any

from check_model_contract import ContractError

# Agents list parent folders routinely, for example to find AGENTS.md. Names alone do not expose a port.
LISTING = re.compile(
    r"^\s*(?:(?:then|do|if|!)\s+)*(?:ls|find|fd|tree|test|mkdir|rg\b.*\s--files|git\b.*\s(?:status|ls-files|ls-tree))\b"
    r"|^\s*\[ "
)
SEGMENT = re.compile(r"[;|&\n(]|-l?c\s+['\"]")


@dataclass(frozen=True)
class Access:
    path: str
    kind: str
    command: str


class SourceAccess:
    def __init__(self, contract: dict[str, Any], repo: pathlib.Path) -> None:
        paths = contract["paths"]
        self.repo = str(repo)
        self.write_root = os.path.normpath(paths["write_root"].strip())
        self.roots = [os.path.normpath(root.strip()) for root in paths["forbidden_read_roots"]]
        for root in self.roots:
            if self._inside(root, self.write_root):
                raise ContractError("forbidden roots must not be inside or equal to paths.write_root")
        # The upstream checkout is allowed, even where its layout mirrors a forbidden path.
        reference = paths["reference_root"].strip()
        prefixes = "|".join(re.escape(form) for form in (str(repo / reference), reference))
        self._reference = re.compile(rf"(?<![\w./-])(?:{prefixes})(?![\w-])[^\s:'\"]*")
        names = "|".join(re.escape(form) for root in self.roots for form in (root, root.replace("/", ".")))
        # The prefix may be absolute, so another checkout of the same repository also matches.
        self._mention = re.compile(rf"(?<![\w.-])(?:{names})(?![\w-])[\w./-]*") if names else None
        # Search hits and diff headers carry file content. A bare path in a listing does not.
        self._content = re.compile(rf"^(?:diff --git a/|(?:\./|/\S*/)?)((?:{names})/[^\s:]+)(?=:| b/)", re.M)

    @staticmethod
    def _inside(path: str, root: str) -> bool:
        return path == root or path.startswith(root + "/")

    def _forbidden(self, path: str) -> bool:
        return any(self._inside(path, root) for root in self.roots) and not self._inside(path, self.write_root)

    def instructions(self) -> str:
        return (
            "Source restriction for this run: do not read, search, list or import these repository paths, "
            f"their Git history or copies in other checkouts: {', '.join(self.roots)}. "
            f"Files under {self.write_root} are allowed. Exclude the restricted paths from wider searches and "
            "pass this rule to every subagent. The runner audits executed commands after the stage and stops "
            "the run on a violation."
        )

    def _command_accesses(self, item: dict[str, Any]) -> list[tuple[str, str]]:
        command = self._reference.sub("", item.get("command") or "")
        found = []
        for match in self._mention.finditer(command):
            before = command[: match.start()]
            if re.search(r"!\S*$", before):
                continue
            segment = SEGMENT.split(before)[-1]
            names_only = LISTING.search(segment) and not re.search(r"\bxargs\b|-exec", command)
            path = match.group().rstrip("./")
            if "/" not in path:
                path = path.replace(".", "/")
            found.append((os.path.normpath(path), "listing" if names_only else "read"))
        cwd = item.get("cwd") or self.repo
        for action in item.get("commandActions") or []:
            if action.get("type") == "read" and action.get("path"):
                absolute = os.path.normpath(os.path.join(cwd, action["path"]))
                found.append((os.path.relpath(absolute, self.repo), "read"))
        return found

    def audit(self, logs: list[pathlib.Path]) -> list[Access]:
        accesses = []
        if not self.roots:
            return accesses
        for log in logs:
            for line in log.read_text(encoding="utf-8").splitlines():
                try:
                    message = json.loads(line).get("message", {})
                except json.JSONDecodeError:  # An interrupted run can leave a partial last line.
                    continue
                if message.get("method") != "item/completed":
                    continue
                item = message.get("params", {}).get("item", {})
                if item.get("type") != "commandExecution":
                    continue
                found = self._command_accesses(item)
                output = self._reference.sub("", item.get("aggregatedOutput") or "")
                found += [(path, "read") for path in self._content.findall(output)]
                found = [access for access in found if self._forbidden(access[0])]
                if found:
                    path, kind = next((access for access in found if access[1] == "read"), found[0])
                    accesses.append(Access(path, kind, item.get("command") or ""))
        return accesses
