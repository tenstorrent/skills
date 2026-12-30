# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""PreToolUse hook, three uses (user 12-28, #165). An Opus stream's turn (TTP2_METER: a file, one mark per call a hosted agent could have made): after FREE
of them it is refused and sent to `ttp2 do`, which starts the file anew with a "d": then AGAIN of them. `ttp2 do --by-hand` starts it with an "h", once until then. A hosted agent (TTP2_HOSTED): what cannot be undone or reaches people is refused. A hosted first reader of a wake (TTP2_HOSTED=wake) only looks: a command it may run is on a
list, here and on any box it reaches."""
import json, os, re, sys

from looks import acts

FREE, AGAIN = 10, 5             # streams worked by hand right up to 10 after each task, so the handover was a toll (12-30)
AT = (r"(?:^|[;&|(\n`{]|\$\(|\b(?:then|do|else|sudo|env|nohup|nohw|exec|time|xargs)\s|\b(?:timeout|nice)\s+\S+\s|\b(?:ssh|bash|sh|eval|srun)\b[^;&|\n]*?[\s\"'])"
      r"\s*[\"']?(?:\w+=\S*\s+)*(?:\S*/)?")
NEVER = re.compile(AT + r"(?:git\s+(?:-[Cc]\s+\S+\s+|--\S+\s+)*(?:push|pull|commit|merge|rebase|stash|clean|restore|reset|switch|cherry-pick|revert|rm|am|checkout\s+(?!-b\s)\S+|branch\s+-D|worktree\s+remove)(?![\w-])"
                   r"|tt-smi\b[^;&|\n]*\s(?:-r|--reset|-gr|-glx_reset\S*|--glx_reset\S*)\b|(?:ipmitool|reboot|shutdown|poweroff|halt|pkill|killall|scancel|sudo|mkfs\S*|dd)\b"
                   r"|systemctl\b[^;&|\n]*\s(?:stop|restart|disable|mask|kill|reboot|poweroff)\b|(?:docker|podman|kubectl)\b[^;&|\n]*\s(?:rm|rmi|stop|kill|restart|down|prune|delete)\b"
                   r"|(?:xargs\s+(?:-\S+\s+)*kill\b|kill\s+(?:-\S+\s+)*(?:-1\b|\$\(|`))|rm\s(?=[^;&|\n]*-\w*[rR])[^;&|\n]*?\s[\"']?(?!/tmp/)(?:[/~$]|\.\.)"
                   r"|find\b[^;&|\n]*\s-(?:delete|exec\s+rm)\b|rsync\b[^;&|\n]*\s--del"
                   r"|curl\b(?:[^|\n]|\\\n)*(?:slack\.com|atlassian\.net|api\.github\.com)[^;|\n]*)", re.M)


def why(d):
    tool, cmd = d.get("tool_name"), str((d.get("tool_input") or {}).get("command") or "")
    if os.environ.get("TTP2_HOSTED") == "wake" and (bad := tool in ("Edit", "Write") and "to write a file" or tool == "Bash" and acts(cmd)):
        return f"Refused: {bad}. The first reader of a wake only looks. Look another way, or leave it to the stream's own model: STATE: pass."
    if os.environ.get("TTP2_HOSTED") == "work" and tool == "Bash" and re.search(r"\b(?:ssh|scp|rsync|sbatch|srun)\b", cmd) and (bad := acts(cmd)):
        return f"Refused: {bad}. On another machine you only look; put it apart from what you do here, or leave it to the stream's own model."
    if os.environ.get("TTP2_HOSTED"):
        return tool == "Bash" and NEVER.search(cmd) and ("Refused: this cannot be undone, or reaches other people, and is the owner's to do. Go on without it; if the task "
                                                         "needs it, stop and say so in your last message.")
    if not (f := os.environ.get("TTP2_METER")) or d.get("agent_id") or tool == "Bash" and (re.match(r"\s*ttp2 |(?s:.*)(?:^|[;&|(\n])\s*(?:timeout\s+\S+\s+)?ttp2 do\s", cmd) or NEVER.search(cmd)) or (
            tool == "Read" and re.search(r"\.(png|jpe?g|webp|gif)$", str((d.get("tool_input") or {}).get("file_path")), re.I)):
        return None                                                # no meter, a subagent's call, ttp2 itself, or what a hosted agent cannot do
    with open(f, "ab") as m:
        m.write(b"x")
    with open(f, "rb") as m:
        marks = m.read()
    return marks.count(b"x") > (free := AGAIN if marks[:1] == b"d" else FREE) and (
        f"{free} tool calls by hand in a row; each re-reads your whole context at Opus prices. Hand over all the legwork that is left, not only the next step: ttp2 do \"<the task, with paths and what to "
        "report>\" --check \"<command that must exit 0>\" (Bash timeout 600000; several can run side by side). It runs free of charge on a hosted model in this folder, with your ssh logins and scripts. "
        + ("You went on by hand once already: any task handed over opens the next calls, also while it runs." if marks[:1] == b"h" else
           "Only if what is left needs your own judgement at each step, once: ttp2 do --by-hand \"<why>\", then repeat this call."))


if __name__ == "__main__":
    if reason := why(json.load(sys.stdin)):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}))
