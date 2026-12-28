# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""gh for agents. Two jobs, then the real gh runs:
1. Every post ends with "[Authored by AI]" (user #151), a PR description with the Claude Code line alone (12-24); hooks/ai_tag.py: connectors.
2. On a machine with no GitHub login the call goes to the user's workstation (relay.py)."""
from __future__ import annotations

import contextlib, json, os, re, subprocess, sys

from . import hold, links, relay, screen

MARK, PR_MARK = "[Authored by AI]", "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
NEEDS_TEXT = {("pr", "create"), ("pr", "comment"), ("issue", "create"), ("issue", "comment")}


def text_options(noun: str, verb: str) -> tuple[dict, dict]:
    """The options of this command that carry text other people will read: (inline, from a file)."""
    ticket = noun in ("pr", "issue")
    name = ("--notes" if noun == "release" and verb in ("create", "edit") else "--comment" if ticket and verb == "close" else
            "--body" if ticket and verb in ("create", "comment", "review", "edit") else "")
    return {name: name, name[1:3]: name} if name else {}, {f"{name}-file": name, "-F": name} if name in ("--notes", "--body") else {}


def marked(text: str, pr: bool = False) -> str:
    text, mark = (re.sub(r"(?m)^\[Authored by AI\][ \t]*(\n+|\Z)", "", text), PR_MARK) if pr else (text, MARK)
    return text if ("Generated with [Claude Code]" in text if pr else text.rstrip().endswith(mark)) else f"{text.rstrip()}\n\n{mark}"


def marked_json(raw: str, pr: bool = False) -> str:
    """The JSON of a `gh api --input` call with the mark on every body in it: a review's, and its comments'."""
    try:
        return json.dumps(json.loads(raw, object_hook=lambda d: {**d, "body": marked(d["body"], pr)} if isinstance(d.get("body"), str) and d["body"].strip() else d))
    except ValueError:
        return raw


def drafts(text: str) -> str:
    """Each text under a `POST to <link>:` line with the mark, inside its code fence if it ends with one: it is pasted as it stands."""
    return "".join(p if MARK in p or not re.match(r"POST to [^\n]*https?:", p) else re.sub(r"(\s*\n```)?\s*\Z", rf"\n\n{MARK}\1\n\n", p, count=1)
                   for p in re.split(r"(?m)^(?=POST to )", text)).rstrip()


def _read(path: str) -> str:
    return sys.stdin.read() if path == "-" else open(path).read()


def fix(argv: list[str]) -> tuple[list[str], str | None]:
    """argv with the mark on every text, files read into the call, and stdin if the call needs it."""
    out, stdin, i, has_text, is_api = [], None, 0, False, argv[:1] == ["api"]
    if is_api:                                              # --field=body=x and -fbody=x as two words
        argv = [y for a in argv for y in (a.split("=", 1) if re.match(r"--((raw-)?field|input)=", a) else [a[:2], a[2:]] if re.match(r"-[fF].", a) else [a])]
    TEXT, FILES = text_options(*(argv + ["", ""])[:2])
    pr = argv[:2] in (["pr", "create"], ["pr", "edit"]) or is_api and any(re.fullmatch(r"/?repos/[^/]+/[^/]+/pulls(/\d+)?", a) for a in argv)
    opts = {**{k: (v, lambda t: marked(t, pr)) for k, v in TEXT.items()}, **{k: (v, lambda p: marked(_read(p), pr)) for k, v in FILES.items()}}
    mine = bool(os.environ.get("TTP2_USER_OK"))
    if not mine and (argv[:2] in (["pr", "ready"], ["pr", "merge"]) and "--undo" not in argv or any(
            argv[0] == "pr" and re.match(r"--(add-)?reviewer|-r$", a) or is_api and "requested_reviewers" in a
            and {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(argv) for a in argv)):
        sys.exit("ttp2 gh: taking a pull request out of draft, asking for reviewers and merging are the user's. Keep it draft and say in chat that it "
                 "is ready for review. Only where CHARTER.md gives you this repository: TTP2_USER_OK=1 gh ...; a merge from a lab box "
                 "also needs -R owner/repo, --match-head-commit <tested sha> and the repository on the user's list on the workstation (~/.tt-project2/merge-repos)")
    while i < len(argv):
        a = argv[i]
        key, eq, val = a.partition("=")
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if key in opts and (eq and key.startswith("--") or not eq and nxt is not None):
            out += [opts[key][0], opts[key][1](val if eq else nxt)]; has_text = True; i += 1 + (not eq)
        elif is_api and a in ("-f", "-F", "--field", "--raw-field") and nxt is not None and nxt.startswith("body="):
            val = nxt[5:]
            if a in ("-F", "--field") and val.startswith("@"):
                val, a = _read(val[1:]), "-f"
            out += [a, "body=" + marked(val, pr)]; i += 2
        elif is_api and a == "--input" and nxt is not None:
            stdin = marked_json(_read(nxt), pr)
            out += ["--input", "-"]; i += 2
        else:
            out.append(a); i += 1
    if tuple(argv[:2]) in NEEDS_TEXT and not has_text and "--web" not in argv:
        sys.exit(f"ttp2 gh: give the text with --body (the AI mark is added for you); --fill and the editor are not used by agents")
    if argv[:2] == ["pr", "create"] and not mine and not {"--draft", "-d"} & set(out):
        out.insert(2, "--draft")
    whole = " ".join(out) + (stdin or "")
    if is_api and "graphql" in argv and "mutation" in whole and re.search(r"\bbody\b", whole) and not (MARK in whole or PR_MARK in whole):
        sys.exit(f"ttp2 gh: a GraphQL call that posts text must end that text with {MARK}")
    return out, stdin


def for_relay(argv: list[str]) -> list[str]:
    """The workstation has no checkout, so name the repository and the branch outright."""
    git = lambda *args: links.git(".", *args).stdout.strip()  # noqa: E731
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", git("remote", "get-url", "origin"))
    branch = git("symbolic-ref", "--short", "-q", "HEAD")       # empty when no branch is checked out
    if not m or not argv:
        return argv
    owner, repo = m.groups()
    if argv[0] == "api":
        return [a.replace("{owner}", owner).replace("{repo}", repo).replace("{branch}", branch) for a in argv]
    out = list(argv)
    if argv[0] in ("pr", "issue", "run", "release", "workflow", "label", "repo") and not any(
            a in ("-R", "--repo") or a.startswith("--repo=") or re.match(r"(https?://)?github\.com/\S+$", a) for a in out):
        out += ["-R", f"{owner}/{repo}"]
    if branch and out[:2] == ["pr", "create"] and not any(a in ("--head", "-H") or a.startswith("--head=") for a in out):
        out += ["--head", branch]
    elif branch and out[0] == "pr" and out[1:2] and out[1] not in ("create", "list", "status") and (len(out) == 2 or out[2].startswith("-")):
        out.insert(2, branch)                 # "the pull request of this branch"
    return out


def comment(argv: list[str], stdin: str | None) -> tuple[str, str] | None:
    """(owner/repo#number, text) of a new comment on an issue or a pull request; None for all else: an edit, a review or a reply in one, a new ticket."""
    api = next((m for a in argv if (m := re.search(r"repos/([^/]+/[^/]+)/issues/(\d+)/comments$", a))), None) if argv[:1] == ["api"] else None
    if api and (text := next((a[5:] for a in argv if a.startswith("body=")), "") or json.loads(stdin or "{}").get("body")):
        return f"{api[1]}#{api[2]}", text
    if argv[1:2] != ["comment"] or {"--edit-last", "--delete-last"} & set(argv) or "--body" not in argv:
        return None
    text = argv.pop(argv.index("--body") + 1)
    m = re.search(r"github\.com/([^/]+/[^/]+)/\w+/(\d+)", line := " ".join(argv)) or re.search(r"(?=.*(?:-R|--repo)[ =](\S+)).*? #?(\d+)(?= |$)", line)
    return (f"{m[1]}#{m[2]}" if m else line), text


def main() -> None:
    if os.environ.get("TTP2_HOSTED") and (not re.match(r"(pr (view|list|diff|checks|status)|(issue|run|release|repo|workflow) (view|list)|search|api|auth status)\b", " ".join(sys.argv[1:]))
                                          or sys.argv[1:2] == ["api"] and re.search(r"\s(-X|--method|-f|-F|--field|--raw-field|--input|graphql)", " ".join(sys.argv))):
        sys.exit("ttp2 gh: a hosted helper only reads on GitHub: put it in your last message, the owner does it")
    argv, stdin = fix(sys.argv[1:])
    who, name = os.environ.get("TTP2_WHO"), os.environ.get("TTP2_PROJECT")
    with contextlib.suppress(Exception):                    # a check that fails stops no post
        if who and name and (new := comment([*for_relay(argv)], stdin)) and (why := screen.news(name, who, *new)):
            sys.exit(f"ttp2 gh: {why}")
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
