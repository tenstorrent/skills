# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""PreToolUse hook: no agent writes as the user (user #151). Text that leaves under the user's name through a connector (Slack, Jira,
Confluence, mail, calendar, documents) or a shell command (gh, curl) ends with "[Authored by AI]", drafts too, or the call is refused with
the reason. An agent's new Jira comment or Slack message that is only progress is refused too (screen.news, user 12-24). It never rewrites
a call: a hook that does so would also have to approve it. Agents' own `gh` adds the mark and asks the same (ttp2/ghshim.py)."""
import html, json, os, re, sys

MARK = "[Authored by AI]"
PR_MARK = "Generated with [Claude Code]"        # on a pull request's description, which carries only that line (user 12-24)
SERVERS = re.compile(r"slack|atlassian|jira|confluence|gmail|google|mail|outlook|microsoft|github|linear|notion|teams|zoom", re.I)
READS = re.compile(r"(slack_)?(read|search|get|list|find|fetch|query|download|lookup|discover|show|executeRead)(_|[A-Z]|$)")
TEXT = {"message", "text", "comment", "comment_text", "commentBody", "body", "htmlBody", "description", "content", "textContent", "value"}
PARTS = {"slack_update_canvas", "update_doc", "updateConfluenceContent"}     # edits inside a text that may be the user's own
WHY = (f"Refused: this text would go out in the user's name without saying that an AI wrote it. End it with {MARK} on its own last line and call "
       "again. That holds for drafts and scheduled messages too; a pull request's description ends with the Claude Code line instead. "
       "Never write as if the user wrote it.")


def ends(text):
    """Is the mark the last thing a reader sees? HTML tags, closing markup and escapes do not count."""
    return re.sub(r"<[^<>]*>|&nbsp;|[\s*_`~>|\\]+", "", text).endswith(MARK.replace(" ", ""))


def adf(node):
    """The text of an Atlassian document, a tree of nodes."""
    return node.get("text", "") + "".join(adf(n) for n in node.get("content") or [] if isinstance(n, dict))


def texts(v, keys):
    """The texts of a call that other people will read."""
    for x in v if isinstance(v, list) else []:
        yield from texts(x, keys)
    if not isinstance(v, dict):
        return
    name = v.get("name") or v.get("id") or v.get("key")
    if "value" in v and name and name not in ("description", "environment", "comment"):      # another field of a Jira issue
        return
    for k, x in v.items():
        if isinstance(x, str) and k in keys:
            yield x
        elif isinstance(x, dict) and x.get("type") == "doc":
            yield adf(x)
        elif isinstance(x, str) and k in ("inputs", "fields", "update", "body") and x.lstrip()[:1] in ("{", "["):
            try:
                yield from texts(json.loads(x), keys)
            except ValueError:
                pass
        elif isinstance(x, (dict, list)):
            yield from texts(x, keys)


def connector(tool, args):
    server, _, verb = tool[5:].rpartition("__")
    if not SERVERS.search(server) or READS.match(verb) or verb == "update_file" or "sheet" in server.lower() or re.search("list(_record)?$", verb):
        return False                                                                         # reads, a Drive file's name, cells and list rows
    if "textContent" in args and not re.match(r"text/(plain|html|markdown)|$", str(args.get("contentMimeType") or "")):
        return False                                                                         # code or data, not prose
    keys = {"body", "comment"} if "github" in server.lower() else TEXT                       # there a message is a commit's, content a file's
    got = [t for t in texts(args, keys) if t.strip()]
    if verb in PARTS and not isinstance(args.get("body"), dict):
        return sum(map(len, got)) >= 500 and not any(MARK in t.replace("\\", "") for t in got)
    return any(not ends(t) and not (verb.endswith("pull_request") and PR_MARK in t) for t in got)


def shell(cmd, cwd):
    at = r"(?:^|[;&|(\n])\s*(?:\w+=\S*\s+)*(?:\S*/)?"
    post = not os.environ.get("TTP2_WHO") and (
        re.search(at + r"gh\s+(?:pr|issue)\s+(?:create|comment|review|edit|close)\b[^;&|]*?\s(?:-b|-F|-c|--body|--body-file|--comment|--fill)", cmd)
        and not re.search(r"\s--web\b", cmd) or re.search(at + r"gh\s+api\b[^;|]*?(?:\bbody=|\s--input\b)", cmd))
    post = post or re.search(at + r"curl\b", cmd) and re.search(
        r"hooks\.slack\.com|slack\.com/api/chat\.|atlassian\.net/\S*(?:comment|issue)|api\.github\.com/\S*(?:comments|issues|pulls|reviews)", cmd) \
        and re.search(r"\s(?:-d|-F|--data\S*|--json|--form\S*)[\s=]", cmd)
    marks = [MARK] + [PR_MARK] * bool(re.search(at + r"gh\s+(?:pr\s+(?:create|edit)\b|api\b[^;|]*?/pulls(?:/\d+)?(?=[\s\"']))", cmd))
    if not post or any(m in cmd for m in marks):
        return False
    for f in re.findall(r"(?:--body-file|--input|-F|-d|--data\S*|--json)[\s=]+[\"']?(?:body=)?@?([^\s\"';|&)]+)", cmd):
        try:
            text = open(os.path.join(cwd, os.path.expanduser(f)), encoding="utf-8", errors="replace").read()
            if any(m in text for m in marks):
                return False
        except (OSError, ValueError):
            pass
    return True


def news(tool, args):
    """Why an agent's new Jira comment or Slack message is refused (screen.news), or None. An edit goes through, and all does when the check fails."""
    who, name, jira = os.environ.get("TTP2_WHO"), os.environ.get("TTP2_PROJECT"), tool.endswith("__addOrEditJiraIssueComment")
    if not (who and name) or args.get("commentId") or not (jira or tool.endswith(("__slack_send_message", "__slack_schedule_message"))):
        return None
    text = "\n".join(texts(args, TEXT))
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        from ttp2 import screen
        return screen.news(name, who, str(args.get("issueIdOrKey") or args.get("channel_id")).rsplit("/")[-1],
                           html.unescape(re.sub(r"</?[a-zA-Z][^<>]*>", " ", text)) if jira else text, bool(args.get("thread_ts")))
    except Exception:
        return None


def main():
    d = json.load(sys.stdin)
    tool, args = str(d.get("tool_name") or ""), d.get("tool_input")
    if not isinstance(args, dict):
        return
    why = WHY if (connector(tool, args) if tool.startswith("mcp__") else tool == "Bash" and shell(str(args.get("command") or ""), d.get("cwd") or ".")) else news(tool, args)
    if why:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}))


if __name__ == "__main__":
    main()
