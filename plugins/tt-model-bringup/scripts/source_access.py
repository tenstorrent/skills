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
        self.commits: list[str] = []
        for root in self.roots:
            if self._inside(root, self.write_root):
                raise ContractError("forbidden roots must not be inside or equal to paths.write_root")
        # The upstream checkout is allowed, even where its layout mirrors a forbidden path.
        reference = paths["reference_root"].strip()
        prefixes = "|".join(re.escape(form) for form in (str(repo / reference), reference))
        self._reference = re.compile(rf"(?<![\w./-])(?:{prefixes})(?![\w-])[^\s:'\"]*")
        self._compile()

    def _compile(self) -> None:
        names = "|".join(re.escape(form) for root in self.roots for form in (root, root.replace("/", ".")))
        # The prefix may be absolute, so another checkout of the same repository also matches.
        self._mention = re.compile(rf"(?<![\w.-])(?:{names})(?![\w-])[\w./-]*") if names else None
        # Search hits and diff headers carry file content. A bare path in a listing does not.
        self._content = re.compile(rf"^(?:diff --git a/|(?:\./|/\S*/)?)((?:{names})/[^\s:]+)(?=:| b/)", re.M)

    def reject_attempt(self, path: pathlib.Path, commits: list[str]) -> None:
        """Extend the restriction to the output of an attempt that read a forbidden source."""
        name = str(path)
        self.roots.append(os.path.relpath(name, self.repo) if self._inside(name, self.repo) else name)
        self.commits.extend(commits)
        self._compile()

    @staticmethod
    def _inside(path: str, root: str) -> bool:
        return path == root or path.startswith(root + "/")

    def _forbidden(self, path: str) -> bool:
        return any(self._inside(path, root) for root in self.roots) and not self._inside(path, self.write_root)

    def instructions(self) -> str:
        text = (
            "Source restriction for this run: do not read, search, list or import these repository paths, "
            f"their Git history or copies in other checkouts: {', '.join(self.roots)}. "
            f"Files under {self.write_root} are allowed. Exclude the restricted paths from wider searches and "
            "pass this rule to every subagent. The runner audits executed commands and rejects the attempt on a "
            "violation."
        )
        if self.commits:
            text += f" Also do not inspect these commits from a rejected attempt: {', '.join(self.commits)}."
        return text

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
        found += [(self.roots[0], "read") for sha in self.commits if re.search(rf"\b{sha[:7]}", command)]
        cwd = item.get("cwd") or self.repo
        for action in item.get("commandActions") or []:
            if action.get("type") == "read" and action.get("path"):
                absolute = os.path.normpath(os.path.join(cwd, action["path"]))
                found.append((os.path.relpath(absolute, self.repo), "read"))
        return found

    def classify(self, message: dict[str, Any]) -> Access | None:
        item = (message.get("params") or {}).get("item") or {}
        if message.get("method") != "item/completed" or item.get("type") != "commandExecution":
            return None
        output = self._reference.sub("", item.get("aggregatedOutput") or "")
        found = self._command_accesses(item) + [(path, "read") for path in self._content.findall(output)]
        found = [access for access in found if self._forbidden(access[0])]
        if not found:
            return None
        path, kind = next((access for access in found if access[1] == "read"), found[0])
        return Access(path, kind, item.get("command") or "")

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
                access = self.classify(message)
                if access:
                    accesses.append(access)
        return accesses


class AccessMonitor:
    """Follow a live stage so a forbidden read can end it early."""

    COMMAND_ITEMS = {"commandExecution", "mcpToolCall"}

    def __init__(self, access: SourceAccess) -> None:
        self.access = access
        self.read_found = False
        self.turns: dict[str, str] = {}
        self.running: set[str] = set()

    def resume_turn(self, thread_id: str, turn: dict[str, Any]) -> None:
        self.turns[thread_id] = turn["id"]
        for item in turn.get("items") or []:
            if item.get("type") in self.COMMAND_ITEMS and item.get("status") == "inProgress":
                self.running.add(item["id"])

    def observe(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "turn/started":
            self.turns[params["threadId"]] = params["turn"]["id"]
        elif method == "turn/completed":
            self.turns.pop(params["threadId"], None)
        elif method in ("item/started", "item/completed"):
            item = params["item"]
            if item["type"] in self.COMMAND_ITEMS:
                if method == "item/started":
                    self.running.add(item["id"])
                else:
                    self.running.discard(item["id"])
            found = self.access.classify(message)
            self.read_found |= found is not None and found.kind == "read"

    @property
    def can_stop(self) -> bool:
        return self.read_found and not self.running
