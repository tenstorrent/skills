# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A chat that listens to a project keeps listening. Its listener is a background command of the chat's Claude Code
session, so it dies when the session does (an editor reload, a Claude Code update), and nothing woke the restarted
session: on 12-21 a chat sat 10 h with messages unread. Two hooks:

  resume  (SessionStart "resume", asyncRewake): a restarted session that listened wakes by itself and starts it again.
  stop    (Stop): a turn of such a session does not end while no listener for its project runs.

`install` writes both, the link check (Stop and UserPromptSubmit) and the check for long work (handover.py) into ~/.claude/settings.json,
pointing at the installed copy, unless the tt-project2 plugin is enabled there (its hooks.json has them). Agents' own sessions (TTP2_WHO set) are left alone."""
from __future__ import annotations

import json, os, re, shlex, subprocess, sys, time
from pathlib import Path

LISTEN = re.compile(r'"command":\s*"((?:[^"\\]|\\.)*\bttp2 listen (?:[^"\\]|\\.)*)"')
LONG = "Bash|Agent|Task|Workflow|Monitor|mcp__.*tt_device.*"         # the tools that can start work which outlives a turn (handover.py)


def listener(transcript: str) -> tuple[str, str, str] | None:
    """(project, chat, the command to start it) from the last `ttp2 listen` the session ran; None if it never listened."""
    cmd = None
    with open(transcript, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "ttp2 listen" in line:
                for m in LISTEN.finditer(line):
                    cmd = json.loads(f'"{m[1]}"')
    if not cmd:
        return None
    try:
        words = shlex.split(cmd.split("ttp2 listen", 1)[1].split("|")[0].split("&&")[0].split(";")[0])
    except ValueError:
        return None
    project = next((w for i, w in enumerate(words) if not w.startswith("-") and (i == 0 or words[i - 1] not in ("--chat", "--after", "--timeout"))), "")
    chat = words[words.index("--chat") + 1] if "--chat" in words[:-1] else ""
    if not project or not re.fullmatch(r"[\w.-]+", project) or chat and not re.fullmatch(r"[\w.-]+", chat):
        return None
    return project, chat, f"ttp2 listen {project}" + (f" --chat {chat}" if chat else "") + " --once"


def running(project: str, chat: str) -> bool:
    """A ttp2 process listening to that project and chat. Only the CLI itself counts: a shell whose command merely
    mentions it (a grep, an edit) is no listener."""
    for line in subprocess.run(["ps", "-axo", "args"], capture_output=True, text=True).stdout.splitlines():
        w = line.split()
        if w and "python" in os.path.basename(w[0]).lower() and any(
                x.endswith("ttp2") and w[i + 1:i + 3] == ["listen", project] for i, x in enumerate(w)):
            if not chat or any(w[i:i + 2] == ["--chat", chat] or x == f"--chat={chat}" for i, x in enumerate(w)):
                return True
    return False


def install(lib: Path) -> str:
    path = Path.home() / ".claude" / "settings.json"
    if not path.parent.is_dir():
        return "no ~/.claude here: chat hooks not set"
    try:
        cfg = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        return f"{path} is not valid JSON: chat hooks not set"
    hooks = cfg.setdefault("hooks", {})
    for ev in list(hooks):                     # ours from an earlier install go; the rest stays as it was
        hooks[ev] = [g for g in hooks[ev] if not any("/.tt-project2/lib/" in h.get("command", "") for h in g.get("hooks", []))]
        if not hooks[ev]:
            del hooks[ev]
    if not any(k.startswith("tt-project2@") and v for k, v in (cfg.get("enabledPlugins") or {}).items()):
        run = lambda f, *a: f'python3 "{lib}/hooks/{f}"' + "".join(f" {x}" for x in a)  # noqa: E731
        hooks.setdefault("SessionStart", []).append({"matcher": "resume", "hooks": [
            {"type": "command", "command": run("keep_listening.py", "resume"), "asyncRewake": True, "timeout": 60}]})
        hooks["SessionStart"].append({"matcher": "resume|compact", "hooks": [{"type": "command", "command": run("handover.py"), "timeout": 10}]})
        hooks.setdefault("Stop", []).append({"hooks": [{"type": "command", "command": run("keep_listening.py", "stop"), "timeout": 10},
                                                       {"type": "command", "command": run("check_links.py"), "timeout": 10},
                                                       {"type": "command", "command": run("handover.py"), "timeout": 10}]})
        hooks.setdefault("PreToolUse", []).append({"matcher": "mcp__.*|Bash", "hooks": [{"type": "command", "command": run("ai_tag.py"), "timeout": 10}]})
        hooks["PreToolUse"].append({"matcher": LONG, "hooks": [{"type": "command", "command": run("handover.py"), "timeout": 10}]})
        hooks.setdefault("UserPromptSubmit", []).append({"hooks": [{"type": "command", "command": run("check_links.py", "prompt"), "timeout": 10}]})
    if not hooks:
        del cfg["hooks"]
    tmp = path.with_name(f".settings.json.{os.getpid()}")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    os.replace(tmp, path)
    return f"chat hooks in {path}" if "Stop" in hooks else "chat hooks come from the tt-project2 plugin"


def main() -> int:
    if sys.argv[1:2] == ["install"]:
        print(install(Path(sys.argv[2])))
        return 0
    d = json.load(sys.stdin)
    if os.environ.get("TTP2_WHO") or d.get("stop_hook_active") or not os.path.isfile(d.get("transcript_path") or ""):
        return 0
    got = listener(d["transcript_path"])
    if not got or running(got[0], got[1]):
        return 0
    project, _, cmd = got
    if sys.argv[1:2] == ["resume"]:
        time.sleep(float(os.environ.get("TTP2_HOOK_DELAY", "2")))      # let the restored session settle before it is woken
        if running(got[0], got[1]):
            return 0
        print(f"This chat's ttp2 listener for {project} ended with the previous session (the editor or Claude Code restarted), so the "
              f"project's messages go unseen. Start it again now as a background command: `{cmd}`. Show the user what it prints, "
              "as you do with every message, and keep restarting it after each one.", file=sys.stderr)
        return 2
    print(json.dumps({"decision": "block", "reason": f"No ttp2 listener for {project} runs, so its next message would wait unseen. "
                      f"Start it again as a background command, `{cmd}`, then end your turn. (If the user told this chat to stop "
                      "listening, say so in one line instead.)"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
