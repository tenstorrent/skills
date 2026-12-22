# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Stop hook of the user's chat sessions: their own replies do not go through `ttp2 say`, so their references are checked here."""
import json, os, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ttp2"))
from links import JIRA, PATH, linkify, unlinked  # noqa: E402



def main():
    """Block a reply that has a bare reference or path, once, in a chat session that listens to a project."""
    d = json.load(sys.stdin)
    if d.get("stop_hook_active") or os.environ.get("TTP2_WHO") or not os.path.isfile(d.get("transcript_path") or ""):
        return
    raw = open(d["transcript_path"], encoding="utf-8").read()
    if not re.search(r'"command":\s*"[^"]*\bttp2 listen\b', raw):             # only a session that listens to a project
        return
    said = []
    for line in reversed(raw.splitlines()):                                       # the reply: text since the user last spoke
        try:
            r = json.loads(line)
        except ValueError:
            continue
        c = (r.get("message") or {}).get("content")
        if r.get("type") == "user" and not (isinstance(c, list) and any(b.get("type") == "tool_result" for b in c)):
            break
        said[:0] = [b.get("text", "") for b in c if b.get("type") == "text"] if r.get("type") == "assistant" and isinstance(c, list) else []
    text = d.get("last_assistant_message") or "\n".join(said)
    bare = list(dict.fromkeys(linkify(text)[1] + [m["p"] for m in PATH.finditer(text) if m["p"]]))
    lines = unlinked(text)
    if bare or lines:
        print(json.dumps({"decision": "block", "reason": (f"add links to: {', '.join(bare)}. " if bare else "") + (
            f"These name a table, report, log, result, PR, ticket or the like with no link: {' | '.join(lines)}. Give each its link "
            "on every mention; if it truly has none, say so. " if lines else "") + f"A Jira key links to {JIRA.format(key='KEY', n='N')}, "
            "a PR, issue or commit to its GitHub page, a file to its page in its repo; "
            "what cannot be linked, or is no reference, goes in backticks."}))


if __name__ == "__main__":
    main()
