# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Long work does not live in a chat (user 12-30, #182): a subagent of a chat worked on two machines, its report woke nobody, the chat was compacted,
and both stood idle for nine hours. In a session that ran `ttp2 listen`:

  PreToolUse    refuses a workflow, a background command or subagent and a job started to outlive its command, and in a subagent any command that
                does more than look at a machine. Look-ups, the listener and a subagent that ends with the turn go through, and so does work the chat
                registered with the project (`ttp2 item add --chat`, a stopgap until the project has a route to the box) and names by its number: the daemon there
                asks for its report in time, and tells the user when none comes.
  Stop          tells the session, once for each, what else still runs in the background, and holds it while a registered item is past its report time.
  SessionStart  (resume, compact) tells it what was open, from its transcript.

Agents' own sessions (TTP2_WHO set) and sessions that never listened are left alone."""
import json, os, re, sys, time
from pathlib import Path

from keep_listening import listener
from legwork import AT
from looks import acts

LOOKUPS = {"Explore", "Plan", "web-fetch", "claude-code-guide", "statusline-setup"}        # agent types that change nothing
QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'[^']*')"""
SAID = re.compile(rf"\bttp2 say\b(?:[^\n;&|\"'<]|{QUOTED})*")
HEREDOC = re.compile(r"^(?P<line>[^\n]*?)<<-?\s*[\"']?(?P<end>\w+)[\"']?(?P<rest>[^\n]*)\n(?P<body>.*?)^\s*(?P=end)[ \t]*$", re.S | re.M)
SHELLS = re.compile(r"(?:^|[;&|(\n]|\s)(?:\S*/)?(?:ssh|bash|sh|zsh|eval)\s")
TEXT = re.compile(rf"(\s(?:-\w*m|--message))[\s=]*{QUOTED}")
LISTENS = re.compile(r"(?:\b(?:export\s+)?PATH=\S+[\s;&]+)?(?<![\w-])(?:[\w.~$/{}-]*/)?ttp2 listen\b(?:\d>&\d|[^;&|\n])*")
WAITS = re.compile(r"\b(?:sleep|while|until|watch|wait|ssh)\b|\btail\b[^;&|\n]*\s-\w*[fF]")
LEAVES = re.compile(AT + r"(?:(?:nohup|setsid|disown|sbatch|at\s+now)(?=[\s;)\"']|$)|crontab\s+(?!-l)|tmux\s+new\S*\s[^;&|\n]*-\w*d|screen\s(?:[^;&|\n]*\s)?-\w*d|ttp2\s+keep\b"
                    r"|systemd-run\s(?![^;&|\n]*--(?:scope|wait|pty))|docker\s+run\s(?:[^;&|\n]*\s)?(?:-[itPq]*d|--detach)\b"
                    r"|ssh(?![^;&|\n]*\s-\w*N)\s(?:-[oipLRDFlJ]\s?\S+\s+|-\w+\s+)*-[46AaCgKknqTtvxXYy]*f)"       # -N: a tunnel, no work
                    r"|(?<![&>|\\])&(?=\s|$|[)\"'])(?!.*\bwait\b)", re.S)
MACHINE = re.compile(AT + r"(?:[\w.-]*ssh|sbatch|srun|salloc|tt-smi)(?=\s)")
BROKER = re.compile(r"mcp__.*tt_device_(job_run|exec|reset)")
HOW = ("In a chat that serves a project, work on a machine and work that outlives the turn go to the project: the chat can be closed, compacted or offline, "
       "and then nobody sees that the work stopped. Hand it over now: `ttp2 say {project} \"[Mac chat note, not typed by the user] <goal, machine, what ran so "
       "far, where the output is>\"`; the project gives it to a stream, which is woken when it ends or breaks. "
       "A box that only this machine reaches goes to the project too: this machine is then the jump host (a tunnel, `ssh -fN`, may stay open), and the message names the route. ")
KEEP = ("Only as a stopgap, until that route works, keep the work here and register it: `ttp2 item add -p {project} \"<goal>\" --chat {chat} --next \"<next step>\" --check \"<command that "
        "shows its state>\" --within <minutes to your report, at most 120>`, then name its number (#N) in the description of the call. Report on it in time (`ttp2 item report -p {project} "
        "<n> \"<state, next step>\" --within <minutes>`) and close it (`ttp2 item done -p {project} <n> --evidence <link>`): else the project wakes you, then tells the user.")
NAMELESS = "To keep work here as a stopgap, until that route works, listen with `--chat <name>` first."
ITEM = re.compile(r"\bitem #(\d+) (?:kept by chat \S+, report by (\d+)|done|drop|give|is (?!open))")        # what `ttp2 item` prints (cli.cmd_item); "is": others closed it or gave it away


def code(cmd: str) -> str:
    """The command without its texts: what a message, a commit or a file says is not run. What a shell or ssh gets is."""
    cmd = SAID.sub("ttp2 say", HEREDOC.sub(lambda m: m[0] if SHELLS.search(m["line"]) else m["line"] + m["rest"], cmd))
    cmd = TEXT.sub(r"\1 Q", cmd)
    return cmd if SHELLS.search(re.sub(QUOTED, "Q", cmd)) else re.sub(QUOTED, "Q", cmd)


def looks(cmd: str) -> bool:
    """Only a listener, or a look at what is here that ends by itself."""
    return not acts(cmd := LISTENS.sub("true", cmd)) and not WAITS.search(cmd)


def refused(d: dict) -> str:
    """What of this call may not live in a chat; '' if it may."""
    tool, args, sub = d.get("tool_name") or "", d.get("tool_input") or {}, d.get("agent_id")
    cmd = str(args.get("command") or "")
    if tool == "Workflow":
        return "a workflow runs in the background"
    if tool in ("Agent", "Task"):
        return "" if args.get("subagent_type") in LOOKUPS or args.get("run_in_background") is False else (
            "a subagent in the background outlives the turn (one that only helps with this turn's answer and touches no machine: run_in_background false)")
    if BROKER.match(tool) and (sub or tool.endswith("_bg")):
        return "a job on a machine"
    if tool not in ("Bash", "Monitor"):
        return ""
    if (args.get("run_in_background") or tool == "Monitor") and not looks(cmd):
        return "a background command outlives the turn"
    if LEAVES.search(text := code(cmd)) and acts(cmd):
        return "it starts something that runs on after the command"
    if sub and MACHINE.search(text) and (acts(cmd) or WAITS.search(re.sub(r"\bssh\b", "", text))):
        return "a subagent works on a machine, or waits for one"
    return ""


def history(transcript: str) -> tuple:
    """({id: what} of the background work a session started and has not heard the end of, {number: report time} of the items it keeps)."""
    asked, items, open_, kept = {}, set(), {}, {}
    with open(transcript, "rb") as f:                   # bytes and plain words: a transcript can be hundreds of MB
        for line in f:
            if not any(w in line for w in (b'"tool_use"', b"item #", b"backgroundTaskId", b'"isAsync"', b"async_launched", b"<task-notification>")):
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            content = r.get("content") if r.get("type") == "queue-operation" else (r.get("message") or {}).get("content") if r.get("type") in ("user", "assistant") else None
            for b in content if isinstance(content, list) else []:
                if b.get("type") == "tool_use" and b.get("name") in ("Agent", "Task", "Bash", "Workflow", "Monitor"):
                    i = b.get("input") or {}
                    items |= {b["id"]} if "ttp2 item" in str(i.get("command")) else set()
                    if not looks(str(i.get("command") or "sleep")):
                        asked[b["id"]] = f"{b['name']}: {i.get('description') or i.get('name') or i.get('command') or ''}"[:200]
                elif b.get("type") == "tool_result":
                    t = r.get("toolUseResult")
                    if b.get("tool_use_id") in items:
                        for n, due in ITEM.findall(str(t.get("stdout") if isinstance(t, dict) else t)):
                            kept.pop(n, None)
                            kept.update({n: int(due)} if due else {})
                    if b.get("tool_use_id") in asked and isinstance(t, dict) and (t.get("backgroundTaskId") or t.get("isAsync") or t.get("status") == "async_launched"):
                        open_[b["tool_use_id"]] = asked[b["tool_use_id"]]
            if isinstance(content, str) and re.search(r"<status>\w+</status>", content):
                for i in re.findall(r"<tool-use-id>([^<]+)</tool-use-id>", content):
                    open_.pop(i, None)
    return open_, kept


def names(text: str, kept: dict) -> bool:
    """Does it name an item this chat keeps?"""
    return any(n in kept for n in re.findall(r"#(\d+)\b", text))


def deny(why: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": why}}


def main():
    d = json.load(sys.stdin)
    event, path = d.get("hook_event_name"), d.get("transcript_path") or ""
    if os.environ.get("TTP2_WHO") or not os.path.isfile(path):
        return None
    what = refused(d) if event == "PreToolUse" else ""
    if event == "PreToolUse" and not what or not (got := listener(path)):
        return None
    (open_, kept), how = history(path), (HOW + (KEEP if got[1] else NAMELESS)).format(project=got[0], chat=got[1])
    if event == "PreToolUse":
        mine = kept and d.get("agent_id") or names(json.dumps(d.get("tool_input"), ensure_ascii=False), kept)       # a subagent was started for an item: its calls go through
        return None if mine else deny(f"Refused: {what}. {how}")
    if event == "SessionStart":
        if not open_ and not kept:
            return None
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "Of the work this chat had open: "
                + "; ".join([*open_.values(), *(f"item #{n}, which it keeps, report due {time.strftime('%m-%d %H:%M', time.localtime(due))}" for n, due in kept.items())])
                + ". Background work has ended if the session was restarted. Look what became of each now, and go on with it. " + how}}
    if d.get("stop_hook_active"):
        return None
    note = Path.home() / ".tt-project2" / "handover" / re.sub(r"[^\w-]", "", str(d.get("session_id") or "x"))
    told = note.read_text().split() if note.is_file() else []
    work = {t["id"]: f"{t.get('type')}: {t.get('description') or t.get('command') or ''}"[:200] for t in d.get("background_tasks") or []
            if t.get("status") == "running" and t.get("agent_type") not in LOOKUPS and not (t.get("type") == "shell" and looks(str(t.get("command"))))}
    new, late = [i for i in work if i not in told and not names(work[i], kept)], [f"#{n}" for n, due in kept.items() if due < time.time()]
    if new:
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("\n".join(told + new))
    why = ["Still running in this chat's background, watched by nobody else: " + "; ".join(work[i] for i in new) + "."] * bool(new)
    why += [f"This chat keeps item {', '.join(late)} and its time to report has passed: see how it stands, do its next step, then report or close it."] * bool(late)
    return {"decision": "block", "reason": " ".join([*why, how])} if why else None


if __name__ == "__main__":
    if out := main():
        print(json.dumps(out))
