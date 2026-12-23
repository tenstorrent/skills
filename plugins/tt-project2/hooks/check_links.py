# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Check of the user's chat sessions: their own replies do not go through `ttp2 say`, so their references are checked here.
It never sends a reply back: the reply is already on screen, and one sent back came twice (user #129). What lacked a link is
handed to the session before its next reply (UserPromptSubmit), to give in one line. An earlier question the reply speaks of
(ask #4) is shown to the user in full below it, by the hook itself (`systemMessage`): no model turn, no second reply."""
import json, os, re, subprocess, sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB / "ttp2"))
from keep_listening import listener  # noqa: E402
from links import ASK, JIRA, PATH, linkify, unlinked  # noqa: E402


def asked(project: str, text: str) -> str:
    """The earlier questions the reply speaks of, whole, from the machine the project runs on (ttp2 goes there by itself)."""
    try:
        r = subprocess.run([sys.executable, str(LIB / "bin" / "ttp2"), "asks", project, "--missing"], input=text, capture_output=True, text=True, timeout=8)
        if not r.returncode:
            return r.stdout.strip() and f"The question this reply speaks of, from {project}:\n{r.stdout.strip()}"
    except subprocess.TimeoutExpired:
        pass
    return f"This reply speaks of an earlier question. Its full text could not be fetched now: ttp2 asks {project} --all" if ASK.search(text) else ""


def main():
    """`stop`: note what a listening chat's reply names with no link. `prompt`: hand that to the next reply, once."""
    d = json.load(sys.stdin)
    note = Path.home() / ".tt-project2" / "links-pending" / re.sub(r"[^\w-]", "", str(d.get("session_id") or "x"))
    told = note.with_name(note.name + ".told")
    if sys.argv[1:] == ["prompt"]:
        if note.is_file():
            said = " | ".join(note.read_text().split("\n")[:-1])
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": (
                f"Your earlier replies, already shown to the user, named these with no link: {said}. Start this reply with ONE line "
                "giving their links; never restate an earlier reply. If one truly has none, say so in that line. A Jira key links to "
                f"{JIRA.format(key='KEY', n='N')}, a PR, issue or commit to its GitHub page, a file to its page in its repo; what cannot "
                "be linked, or is no reference, goes in backticks.")}}))
            note.rename(told)
        return
    if os.environ.get("TTP2_WHO") or not os.path.isfile(d.get("transcript_path") or ""):
        return
    raw = open(d["transcript_path"], encoding="utf-8", errors="replace").read()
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
    text = (d.get("last_assistant_message") or "\n".join(said)).encode("utf-8", "replace").decode()      # half an emoji cannot be passed on
    if (chat := listener(d["transcript_path"])) and (full := asked(chat[0], text)):
        print(json.dumps({"systemMessage": full}))
    if told.is_file():                                                            # the reply that answers a note: its links are not checked again
        return told.unlink()
    bare = list(dict.fromkeys(linkify(text)[1] + [m["p"] for m in PATH.finditer(text) if m["p"]]))
    if (lines := unlinked(text)) or bare:
        note.parent.mkdir(parents=True, exist_ok=True)
        with open(note, "a", encoding="utf-8") as f:                              # until the user next writes; a listener's wake does not tell
            f.write(" | ".join(bare + lines) + "\n")


if __name__ == "__main__":
    main()
