# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""AI-authorship disclosure: what a run posts where people other than the user read it, and every draft
or text it writes for the user to post anywhere, ends with a tag (delivery.ai_tag, default "[Authored by
AI]"; "" turns the guard off).

Three guards refuse a post without it, model-free; the refusal tells the run to add the tag:

- The worker `gh` wrapper (prguard.check, gh_problem here): the body of `gh issue create`,
  `gh issue comment`, `gh pr comment` and `gh pr review`, the `--comment` of `gh issue|pr close|reopen`,
  the notes of `gh release create|edit`, and a comment, review, issue, release or team discussion written
  through `gh api` (REST POST/PATCH/PUT to such an endpoint, gist comments too; a GraphQL mutation with
  a `body`). A body gh would get some other way (`--editor`, `--web`, a template) is refused with a hint
  to pass `--body-file`. PR bodies and edits of an issue's or PR's own body (`gh pr create`, `gh pr
  edit`, `gh issue edit`, the pulls and issues/<n> endpoints, createPullRequest, updatePullRequest,
  updateIssue) stay as they are: a PR already names the AI tool that made it. So do commit messages.
- The PreToolUse hook (hook.pre_tool_use, tool_problem here) on connector tools (`mcp__<server>__<tool>`)
  whose name says they post: send, post, reply, draft or create a message, comment, issue, page or
  email (Slack, Jira, Confluence, mail). Each text field (text, message, body, comment, description,
  and the like) of such a call must end with the tag. An event or invite tool counts when its input
  names guests (attendees, invitees). A direct post through the claude.ai Slack connector
  (`mcp__claude_ai_Slack__`, a tool not named draft) is exempt: the connector already labels it as
  written by Claude. Its drafts still need the tag.
- The Bash PreToolUse hook (http_problem here, also for Codex runs): a `curl` or `wget` that sends a body
  to a literal GitHub, Slack, Jira or Confluence URL that posts (HTTP_POST_URL_RE).

"Ends with" reads the last line that has text, after trailing HTML tags and comments (a hidden
`<!-- ttp -->` line may follow) and whitespace: the tag anywhere in it, any case, or a similar
disclosure ("Generated with Claude Code", "written by AI").

Messages to the user themselves (the chat relay, `ttp notify`, the web app) are not posts to others
and are never tagged: `for_user` drops a trailing tag, model-free, from every message the project sends
the user's own chats (db.post, outbound; DB.for_user on each model-written part the harness adds text after:
an ask and its recommendation, a blocked reply and its need, a user step) and from a stored hand-off's summary and message (db.dump_result),
whoever wrote it (a worker's `message` relayed verbatim once carried one into a reply). Routes the harness cannot see are left to the prompt rule: a script or another
CLI posting (python, httpie, a gh extension), a URL or body built at run time, Cursor runs (no harness
hook) and Codex connector tools (its hook gets Bash calls only), gists and connector tools whose name
says neither post nor invite (a shared document)."""
from __future__ import annotations

import json
import os
import re

KEY = "ai_tag"
SETTING = f"delivery.{KEY}"
DEFAULT = "[Authored by AI]"

# The last line of a post discloses AI authorship in other words.
SIMILAR_RE = re.compile(r"(?<![A-Za-z])(?:authored|written|drafted|generated|posted|created|made)\s+(?:by|with|using)\s+"
                        r"(?:\[?\s*)?(?:an?\s+)?(?:AI|Claude|Codex|Copilot|GPT|ChatGPT|Gemini|GLM|LLM|Cursor)(?![A-Za-z])", re.I)
TRAILING_MARKUP_RE = re.compile(r"(?:<!--(?:(?!<!--).)*?-->|</?[A-Za-z][^<>]{0,200}>|\s)+\Z", re.S)

# --- the tag and its check -------------------------------------------------------------------------


def tag(cfg: dict | None) -> str:
    """The project's tag ("" when the guard is off)."""
    v = ((cfg or {}).get("delivery") or {}).get(KEY)
    return DEFAULT if v is None else str(v).strip()


def problems(v) -> list[str]:
    if v is not None and not isinstance(v, str):
        return [f"{SETTING}: not a string (the tag a post to others ends with; \"\" turns it off)"]
    if isinstance(v, str) and "\n" in v:
        return [f"{SETTING}: one line only"]
    return []


def _last_line(body: str) -> str:
    text = body[-20000:]   # a long body's end is all that is read
    text = TRAILING_MARKUP_RE.sub("", text)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def ends_with_tag(body: str, the_tag: str) -> bool:
    last = _last_line(body)
    return the_tag.lower() in last.lower() or bool(SIMILAR_RE.search(last))


def ok(body: str, the_tag: str) -> bool:
    """Whether a post's body may go: empty, or it ends with the tag."""
    return not the_tag or not body.strip() or ends_with_tag(body, the_tag)


# What a message to the user drops at its end: the tag (the project's or the default) closing a line, or
# a similar disclosure on a line of its own or in brackets ("_Written by AI_", "(generated by Claude)").
_EDGE = r"[ \t*_~>|\-\u2013\u2014\U0001F916]*"
_LINK = r"(?:\s+Code)?\]?(?:\([^()\s]*\))?"   # "Generated with [Claude Code](https://...)"
SIMILAR_LINE_RE = re.compile(r"(?:\A|\n)" + _EDGE + r"[\[(]?\s*(?:" + SIMILAR_RE.pattern + r")" + _LINK
                             + r"\s*[\])]?[ \t*_~.]*\Z", re.I)
HIDDEN_TAIL_RE = re.compile(r"<!--(?:(?!<!--).)*?-->\s*\Z", re.S)   # a hidden `<!-- ttp -->` after the tag
SIMILAR_BRACKET_RE = re.compile(r"[ \t]*[\[(]\s*(?:" + SIMILAR_RE.pattern + r")\s*[\])][ \t*_~]*\Z", re.I)


_FENCE_RE = re.compile(r"^[ \t]*(?:```|~~~)", re.M)
_RULE_RE = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$", re.M)


def _closes_draft(body: str, at: int) -> bool:
    """The tag at `at` ends a draft the reply quotes for sharing, not the reply: on a quoted ('>') line,
    inside an open code fence, or after a '---' line with the draft's text between."""
    at += body[at:at + 1] == "\n"
    if body[body.rfind("\n", 0, at) + 1:].lstrip().startswith(">") or len(_FENCE_RE.findall(body, 0, at)) % 2:
        return True
    rules = list(_RULE_RE.finditer(body, 0, at))
    return bool(rules) and bool(body[rules[-1].end():at].strip())


def for_user(text, tags=()):
    """`text` without a trailing AI-authorship tag, for the user's own chats: the default tag, each of
    `tags` (the project's delivery.ai_tag) or a similar disclosure, at the very end only, a few deep.
    A tag inside the text stays, and so does a text that is only the tag or one closing a quoted draft."""
    if not isinstance(text, str) or not text.strip():
        return text
    pats = [re.compile(_EDGE + re.escape(t) + r"[ \t*_~.]*\Z", re.I)
            for t in dict.fromkeys(str(x).strip() for x in (DEFAULT, *tags) if x and str(x).strip())]
    pats += [SIMILAR_LINE_RE, SIMILAR_BRACKET_RE, HIDDEN_TAIL_RE]
    body, tagged = text.rstrip(), False
    for _ in range(4):
        m = next((m for pat in pats if (m := pat.search(body))), None)
        if not m or m.re is not HIDDEN_TAIL_RE and _closes_draft(body, m.start()):
            break
        tagged = tagged or m.re is not HIDDEN_TAIL_RE
        body = body[:m.start()].rstrip()
    return body if tagged and body.strip() else text


def refusal(the_tag: str, what: str = "this post") -> str:
    return (f"refused: {what} goes to people other than the user, so it ends with the AI-authorship tag "
            f"{the_tag!r} ({SETTING}). Add it as the body's last line (a hidden `<!-- ttp -->` line may "
            f"follow) and run it again")


# --- gh ---------------------------------------------------------------------------------------------

BODY_HOW = "write the body to a file and pass it with --body-file <path>"
COMMENT_VALUES = {"-b", "--body", "-F", "--body-file", "-R", "--repo"}
ISSUE_CREATE_VALUES = {"-a", "--assignee", "-b", "--body", "-F", "--body-file", "-l", "--label", "-m",
                       "--milestone", "-p", "--project", "-R", "--repo", "-t", "--title", "-T", "--template",
                       "--recover"}
CLOSE_VALUES = {"-c", "--comment", "-r", "--reason", "--duplicate-of", "-R", "--repo"}
RELEASE_VALUES = {"-n", "--notes", "-F", "--notes-file", "-t", "--title", "--target", "--tag", "--notes-start-tag",
                  "--discussion-category", "-R", "--repo"}
BODY = (("--body", "-b"), ("--body-file", "-F"))   # (inline options, file options)
# (command, sub) -> (its options that take a value, whether a body is required, where the text is)
GH_POSTS = {("issue", "create"): (ISSUE_CREATE_VALUES, True, BODY),
            ("issue", "comment"): (COMMENT_VALUES, True, BODY),
            ("pr", "comment"): (COMMENT_VALUES, True, BODY),
            ("pr", "review"): (COMMENT_VALUES, False, BODY),   # an approval without a body posts no text
            **{(c, s): (CLOSE_VALUES, False, (("--comment", "-c"), ())) for c in ("issue", "pr")
               for s in ("close", "reopen")},
            # a release's notes (--generate-notes and --notes-from-tag are GitHub's text, left alone)
            **{("release", s): (RELEASE_VALUES, False, (("--notes", "-n"), ("--notes-file", "-F")))
               for s in ("create", "edit")}}

# REST endpoints that post text others read: a new issue, issue and commit comments, PR review
# comments and reviews, releases, gist comments, team discussions. A PR's or an issue's own body
# (pulls, issues/<n>) is left alone.
API_POST_RE = re.compile(r"^/?(?:(?:repos/[^/]+/[^/]+|repositories/\d+)/(?:issues/\d+/comments|issues/comments/\d+"
                         r"|pulls/\d+/comments(?:/\d+/replies)?|pulls/comments/\d+|pulls/\d+/reviews(?:/\d+(?:/events)?)?"
                         r"|commits/[^/]+/comments|comments/\d+|issues|releases(?:/\d+)?)"
                         r"|gists/[^/]+/comments(?:/\d+)?|(?:orgs/[^/]+/)?teams/[^/]+/discussions(?:/\d+(?:/comments(?:/\d+)?)?)?)/?$")
GQL_BODY_EDIT_RE = re.compile(r"\b(?:createPullRequest|updatePullRequest|updateIssue|createCommitOnBranch)\b")
# Mutations that post text others read: a query naming one is checked even beside a body edit.
GQL_POST_RE = re.compile(r"\b(?:add\w+|submit\w+|create(?:Issue|Discussion)|update\w*Comment|"
                         r"update(?:PullRequestReview|Discussion))\s*\(")


def gh_problem(cmd: str, rest: list[str], cfg: dict, stdin_text: str | None = None,
               cwd: str | None = None) -> str | None:
    """Why `gh <cmd> <rest>` must not run for want of the tag, or None."""
    the_tag = tag(cfg)
    if not the_tag or not rest:
        return None
    if cmd == "api":
        return _api_problem(rest, the_tag, stdin_text, cwd)
    spec = GH_POSTS.get((cmd, rest[0]))
    if spec is None:
        return None
    values, required, (inline_keys, file_keys) = spec
    more = rest[1:]
    if rest[0] == "comment" and "--delete-last" in more:
        return None
    from . import prbody
    opts, _ = prbody._scan(more, values)
    files = [opts[k] for k in file_keys if k in opts]
    inline = [opts[k] for k in inline_keys if k in opts]
    what = f"`gh {cmd} {rest[0]}`"
    if files:
        try:
            body = prbody._read(files[-1], stdin_text, cwd, file_keys[0])
        except prbody._Unread as e:
            return f"refused: cannot read {e} to check it for the AI-authorship tag ({SETTING}); {BODY_HOW}"
    elif inline:
        body = inline[-1]
    elif required:
        return (f"refused: {what} posts a body this guard cannot read beforehand (--editor, --web, a template "
                f"or a prompt), and posts to others end with the AI-authorship tag {the_tag!r} ({SETTING}); "
                f"{BODY_HOW}, ending with the tag")
    else:
        return None
    return None if ok(body, the_tag) else refusal(the_tag, what)


def _api_problem(args: list[str], the_tag: str, stdin_text: str | None, cwd: str | None) -> str | None:
    from . import prbody
    from .prguard import _api_target
    endpoint, method = _api_target(args)
    graphql = prbody.is_graphql(endpoint)
    if not graphql and not (API_POST_RE.match(endpoint) and method in ("POST", "PATCH", "PUT")):
        return None
    try:
        if graphql:
            bodies = prbody.graphql_bodies_any(   # a query only editing a PR's or an issue's own body is left
                args, stdin_text, cwd, keep=lambda q: GQL_POST_RE.search(q) or not GQL_BODY_EDIT_RE.search(q))
        else:
            bodies = prbody._rest_bodies(args, stdin_text, cwd)
    except prbody._Unread as e:
        return (f"refused: cannot read {e} to check it for the AI-authorship tag ({SETTING}); pass the body "
                f"as a field (-F body=@<file>) or in an --input file")
    for body in dict.fromkeys(bodies):
        if not ok(body, the_tag):
            return refusal(the_tag, "this `gh api` post")
    return None


# --- connector tools (Claude Code PreToolUse) --------------------------------------------------------

# A connector tool's own name (after `mcp__<server>__`) that posts: a verb, then what it posts.
POST_TOOL_RE = re.compile(r"(?:send|post|reply|forward|schedule|draft|create|add|update|edit|write|publish)"
                          r"[\w-]*?(?:message|comment|issue|page|e?mail|draft|reply|post|worklog|thread)", re.I)
_READS = r"(?:get|list|search|read|fetch|find|lookup|delete|remove)"
NOT_POST_RE = re.compile(rf"(?:^|_){_READS}(?:_|$)|^{_READS}(?=[A-Z_]|$)")
# An event or invite others get only when it names guests (an event on one's own calendar is not a post).
EVENT_TOOL_RE = re.compile(r"(?:create|update|edit|add|schedule|send|quick)[\w-]*?(?:event|invit|meeting)", re.I)
# The claude.ai Slack connector labels its own posts as written by Claude; its drafts are the user's to send.
LABELLED_SERVER = "claude_ai_slack"
GUEST_KEY_RE = re.compile(r"attendee|guest|invitee|participant|recipient", re.I)
# A field of its input that carries the text people read (key words compared without case, `_` or `-`).
TEXT_KEYS = ("text", "message", "body", "comment", "description", "markdown", "html", "content")


def _text_key(key: str) -> bool:
    k = re.sub(r"[_\-\s]", "", key).lower()
    return k == "content" or any(k.endswith(w) for w in TEXT_KEYS if w != "content")


def _leaves(v) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _leaves(x)]
    if isinstance(v, list):
        return [s for x in v for s in _leaves(x)]
    return []


def _text_leaves(v) -> list[str]:
    """The text of a structured field (rich text, a document tree, Slack blocks): the strings under a
    text key or `value` and the plain strings of a list, not structure (type, representation, marks)."""
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for k, x in v.items() for s in
                (([x] if _text_key(str(k)) or str(k).lower() == "value" else []) if isinstance(x, str)
                 else _text_leaves(x))]
    if isinstance(v, list):
        return [s for x in v for s in _text_leaves(x)]
    return []


def _texts(tool_input, depth: int = 0) -> list[str]:
    """The text fields of a tool's input: a string field under a text key, or a structured one (rich
    text, a document tree, a Slack `blocks` list) as one post that ends with its last text leaf."""
    out = []
    if isinstance(tool_input, dict) and depth < 4:
        for k, v in tool_input.items():
            if _text_key(str(k)) or str(k).lower() == "blocks" and isinstance(v, list):
                leaves = [s for s in _text_leaves(v) if s.strip()] or [s for s in _leaves(v) if s.strip()]
                if isinstance(v, str):
                    out += [v] if v.strip() else []
                elif leaves:
                    out.append(leaves[-1])
            elif isinstance(v, (dict, list)):
                out += _texts(v, depth + 1)
    elif isinstance(tool_input, list) and depth < 4:
        for v in tool_input:
            out += _texts(v, depth + 1)
    return out


def _guests(v, depth: int = 0) -> bool:
    if isinstance(v, dict) and depth < 4:
        return any(GUEST_KEY_RE.search(str(k)) and any(t.strip() for t in _leaves(x)) or _guests(x, depth + 1) for k, x in v.items())
    return isinstance(v, list) and depth < 4 and any(_guests(x, depth + 1) for x in v)


def posts(tool_name: str, tool_input=None) -> bool:
    """Whether a connector tool posts text that others read, by its name (an event or invite: when its
    input names guests)."""
    if not tool_name.startswith("mcp__"):
        return False
    parts = tool_name.split("__", 2)
    server, own = (parts[1] if len(parts) > 2 else ""), parts[-1]
    if NOT_POST_RE.search(own) or server.lower() == LABELLED_SERVER and "draft" not in own.lower():
        return False
    return bool(POST_TOOL_RE.search(own)) or bool(EVENT_TOOL_RE.search(own)) and _guests(tool_input)


def tool_problem(tool_name: str, tool_input, cfg: dict | None) -> str | None:
    """Why a connector tool call must not run for want of the tag, or None."""
    the_tag = tag(cfg)
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            tool_input = {"text": tool_input}
    if not the_tag or not posts(str(tool_name or ""), tool_input):
        return None
    for text in _texts(tool_input):
        if not ends_with_tag(text, the_tag):
            return refusal(the_tag, f"what {tool_name.split('__', 2)[-1]} posts") + \
                " (each text field: message, body, description)"
    return None


# --- direct HTTP posts (the Bash PreToolUse hook) ---------------------------------------------------

# A literal URL of an API call that posts text others read: GitHub (the REST endpoints above), Slack
# messages and webhooks, Jira issues and comments, Confluence pages and comments.
HTTP_POST_URL_RE = re.compile(
    r"^https?://(?!(?:localhost|127(?:\.\d+){3}|\[::1\]|0\.0\.0\.0)(?::\d+)?(?:[/?#]|$))"   # not a local endpoint
    r"(?:api\.github\.com/(?P<gh>[^?#]+)|(?:[\w-]+\.)?slack\.com/api/chat\.(?:postMessage|postEphemeral"
    r"|scheduleMessage|update)\b|hooks\.slack\.com/(?:services|workflows|triggers)/"
    r"|[^/?#]+(?:/[^?#]*)?/rest/api/(?:2|3|latest)/issue(?:/[^/?#]+/comment(?:/\d+)?)?/?(?:[?#]|$)"
    r"|[^/?#]+(?:/[^?#]*)?/(?:rest/api/content(?:/\d+(?:/child/comment)?)?|api/v2/(?:pages|blogposts|footer-comments"
    r"|inline-comments)(?:/\d+)?)/?(?:[?#]|$))", re.I)
CURL_DATA = {"-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode", "--json",
             "-F", "--form", "--form-string"}
WGET_DATA = {"--post-data", "--post-file", "--body-data", "--body-file"}
SHELL_EXPANSION_RE = re.compile(r"\$[{(A-Za-z_]|`")


def _file(path: str, cwd: str) -> str:
    if path in ("-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"):
        raise ValueError("stdin")
    with open(os.path.join(cwd, path), encoding="utf-8", errors="replace") as f:
        return f.read()


def _http_texts(opt: str, value: str, cwd: str) -> list[str]:
    """The text fields of one data option's value (JSON, form fields or a `@file`)."""
    if opt in ("--post-file", "--body-file") or value.startswith("@") and opt not in ("--data-raw", "--form-string"):
        value = _file(value if opt in WGET_DATA else value[1:], cwd)
    try:
        data = json.loads(value)
    except ValueError:
        from urllib.parse import parse_qsl
        fields = [value.partition("=")[::2]] if opt in ("-F", "--form", "--form-string", "--data-urlencode") \
            else parse_qsl(value, keep_blank_values=True)
        data = {}
        for k, v in fields:
            if opt in ("-F", "--form") and v[:1] in ("@", "<"):   # a form field's text from a file
                data[k] = _file(v[1:].split(";")[0], cwd)
                continue
            try:   # a Slack webhook's `payload=<json>`
                data[k] = json.loads(v) if k == "payload" else v
            except ValueError:
                data[k] = v
    return _texts(data) if isinstance(data, (dict, list)) else []


CURL_VALUE_SHORTS = set("AbCcDEeHKmoPQrTtUuwXxYyz")   # curl's short options that take a value (not -d, -F)


def _data_options(seg: list[str], keys: set[str]) -> list[tuple[str, str]]:
    """(option, value) of each data option in a curl or wget call: `--data x`, `--data=x`, `-dx`, `-sd x`."""
    out = []
    for i, a in enumerate(seg):
        nxt = seg[i + 1] if i + 1 < len(seg) else ""
        if a.startswith("--"):
            opt, eq, val = a.partition("=")
            if opt in keys:
                out.append((opt, val if eq else nxt))
        elif a.startswith("-") and len(a) > 1:
            for j, c in enumerate(a[1:], 1):   # a cluster of short flags: the first value option takes the rest
                if f"-{c}" in keys:
                    out.append((f"-{c}", a[j + 1:] or nxt))
                if f"-{c}" in keys or c in CURL_VALUE_SHORTS:
                    break
    return out


def http_problem(segments: list[list[str]], cwd: str, cfg: dict | None = None) -> str | None:
    """Why a curl or wget call in a Bash command must not run for want of the tag, or None: it sends a
    body to a literal posting URL (HTTP_POST_URL_RE) whose text fields do not end with it. A text
    ending in a shell expansion (`$MSG`) cannot be read beforehand and is left to the prompt rule."""
    for seg in segments:
        prog = os.path.basename(seg[0]) if seg else ""
        if prog not in ("curl", "wget"):
            continue
        urls = [m for a in seg[1:] if (m := HTTP_POST_URL_RE.match(a.removeprefix("--url=")))]
        if not urls or (urls[0]["gh"] is not None and not API_POST_RE.match(urls[0]["gh"])):
            continue
        if prog == "curl" and any(a in ("-G", "--get") for a in seg):
            continue
        keys = CURL_DATA if prog == "curl" else WGET_DATA
        the_tag = tag(project_config() if cfg is None else cfg)
        if not the_tag:
            return None
        for opt, value in _data_options(seg, keys):
            try:
                texts = _http_texts(opt, value, cwd)
            except (OSError, ValueError):
                return (f"refused: cannot read the body of this {prog} post beforehand to check it for the "
                        f"AI-authorship tag {the_tag!r} ({SETTING}); write it to a file and pass it with "
                        f"{'-d @<file>' if prog == 'curl' else '--post-file <file>'}, ending with the tag")
            for text in texts:
                if not ends_with_tag(text, the_tag) and not SHELL_EXPANSION_RE.search(_last_line(text)):
                    return refusal(the_tag, f"this {prog} post") + " (each text field: text, body, comment)"
    return None


def project_config() -> dict:
    """The run's project settings ({} outside a project)."""
    if not os.environ.get("TTP_PROJECT"):
        return {}
    from .prguard import _project_config
    return _project_config()
