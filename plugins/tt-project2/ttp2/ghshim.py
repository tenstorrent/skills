# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""gh for agents. Two jobs, then the real gh runs:
1. Every post (PR, issue, comment, review) ends with "[Authored by AI]": an agent never passes as a person.
2. On a machine with no GitHub login the call goes to the user's workstation (relay.py).
"""
from __future__ import annotations

import os, re, subprocess, sys

from . import hold, relay

MARK = "[Authored by AI]"
NEEDS_TEXT = {("pr", "create"), ("pr", "comment"), ("issue", "create"), ("issue", "comment")}


def text_options(noun: str, verb: str) -> tuple[dict, dict]:
    """The options of this command that carry text other people will read: (inline, from a file)."""
    if noun == "release" and verb in ("create", "edit"):
        return {"--notes": "--notes", "-n": "--notes"}, {"--notes-file": "--notes", "-F": "--notes"}
    if noun in ("pr", "issue") and verb == "close":
        return {"--comment": "--comment", "-c": "--comment"}, {}
    if noun in ("pr", "issue") and verb in ("create", "comment", "review", "edit"):
        return {"--body": "--body", "-b": "--body"}, {"--body-file": "--body", "-F": "--body"}
    return {}, {}


def marked(text: str) -> str:
    return text if text.rstrip().endswith(MARK) else f"{text.rstrip()}\n\n{MARK}"


def _read(path: str) -> str:
    return sys.stdin.read() if path == "-" else open(path).read()


def fix(argv: list[str]) -> tuple[list[str], str | None]:
    """argv with the mark on every text, files read into the call, and stdin if the call needs it."""
    out, stdin, i, has_text = [], None, 0, False
    TEXT, FILES = text_options(*(argv + ["", ""])[:2])
    opts = {**{k: (v, marked) for k, v in TEXT.items()}, **{k: (v, lambda p: marked(_read(p))) for k, v in FILES.items()}}
    posts, is_api, mine = bool(TEXT), argv[:1] == ["api"], bool(os.environ.get("TTP2_USER_OK"))
    if not mine and (argv[:2] in (["pr", "ready"], ["pr", "merge"]) and "--undo" not in argv or any(
            argv[0] == "pr" and re.match(r"--(add-)?reviewer|-r$", a) or is_api and "requested_reviewers" in a
            and {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(argv) for a in argv)):
        sys.exit("ttp2 gh: taking a pull request out of draft, asking for reviewers and merging are the user's. Keep it draft and "
                 "say in chat that it is ready for review. Only where CHARTER.md gives you this repository: TTP2_USER_OK=1 gh ...; "
                 "a merge from a lab box also needs -R owner/repo, --match-head-commit <tested sha> and the repository "
                 "on the user's list on the workstation (~/.tt-project2/merge-repos)")
    while i < len(argv):
        a = argv[i]
        key, eq, val = a.partition("=")
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if posts and key in opts and (eq and key.startswith("--") or not eq and nxt is not None):
            out += [opts[key][0], opts[key][1](val if eq else nxt)]; has_text = True; i += 1 + (not eq)
        elif is_api and a in ("-f", "-F", "--field", "--raw-field") and nxt is not None and nxt.startswith("body="):
            val = nxt[5:]
            if a in ("-F", "--field") and val.startswith("@"):
                val, a = _read(val[1:]), "-f"
            out += [a, "body=" + marked(val)]; i += 2
        elif is_api and a == "--input" and nxt is not None:
            stdin = _read(nxt)
            out += ["--input", "-"]; i += 2
        else:
            out.append(a); i += 1
    if tuple(argv[:2]) in NEEDS_TEXT and not has_text and "--web" not in argv:
        sys.exit(f"ttp2 gh: give the text with --body (the mark {MARK} is added for you); --fill and the editor are not used by agents")
    if argv[:2] == ["pr", "create"] and not mine and not {"--draft", "-d"} & set(out):
        out.insert(2, "--draft")
    whole = " ".join(out) + (stdin or "")
    if is_api and "graphql" in argv and "mutation" in whole and re.search(r"\bbody\b", whole) and MARK not in whole:
        sys.exit(f"ttp2 gh: a GraphQL call that posts text must end that text with {MARK}")
    return out, stdin


def for_relay(argv: list[str]) -> list[str]:
    """The workstation has no checkout, so name the repository and the branch outright."""
    def git(*args):
        return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", git("remote", "get-url", "origin"))
    branch = git("symbolic-ref", "--short", "-q", "HEAD")       # empty when no branch is checked out
    if not m or not argv:
        return argv
    owner, repo = m.groups()
    if argv[0] == "api":
        return [a.replace("{owner}", owner).replace("{repo}", repo).replace("{branch}", branch) for a in argv]
    out = list(argv)
    if argv[0] in ("pr", "issue", "run", "release", "workflow", "label", "repo") and not any(
            a in ("-R", "--repo") or a.startswith("--repo=") or "github.com/" in a for a in out):
        out += ["-R", f"{owner}/{repo}"]
    if not branch:
        return out
    if out[:2] == ["pr", "create"] and not any(a in ("--head", "-H") or a.startswith("--head=") for a in out):
        out += ["--head", branch]
    elif out[0] == "pr" and out[1:2] and out[1] not in ("create", "list", "status") and (len(out) == 2 or out[2].startswith("-")):
        out.insert(2, branch)                 # "the pull request of this branch"
    return out


def main() -> None:
    argv, stdin = fix(sys.argv[1:])
    if os.environ.get("TTP2_WHO") and os.environ.get("TTP2_PROJECT") and MARK in (whole := " ".join(argv) + (stdin or "")):
        from . import screen                            # a record only: is the post needed? (imported here: a read stays light)
        screen.measure(os.environ["TTP2_PROJECT"], "post", os.environ["TTP2_WHO"], whole, screen.POST)
    gh = hold.exe("gh")
    if relay.logged_in(gh) or argv[:1] in (["auth"], ["--version"], ["version"], ["help"]) or not argv:
        if not gh:
            sys.exit("ttp2 gh: gh is not installed on this machine")
        if stdin is not None:
            sys.exit(subprocess.run([gh, *argv], input=stdin, text=True).returncode)
        os.execv(gh, [gh, *argv])
    code, out, err = relay.request("gh", {"argv": for_relay(argv), "stdin": stdin})
    sys.stdout.write(out); sys.stderr.write(err)
    sys.exit(code)
