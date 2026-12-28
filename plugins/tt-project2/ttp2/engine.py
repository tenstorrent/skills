# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""One agent turn = one headless run of Claude Code or Codex that resumes the agent's own session.
Engines: claude and codex with the machine's own login; tt is Claude Code pointed at the bridge to a Tenstorrent-hosted model."""
from __future__ import annotations

import hashlib, json, os, re, shlex, shutil, uuid
from pathlib import Path

from . import store

NO_SESSION = ("No conversation found", "no rollout found", "session not found", "No session found")
ACCOUNT = ("spend limit", "usage limit", "hit your limit", "credit balance is too low", "can't use your claude subscription")   # Claude's answers when the whole account is out
# ... and when the sign-in has ended (CLI 2.1.356). Its warning before that, "this sign-in can end at any time ... Run claude auth login", is not here
SIGNED_OUT = re.compile(r"^(?:success: |error: |exit \d+: )*(?:failed to authenticate[.:]|not logged in\b|api error: 401\b|claude code didn't start "
                        r"because your organization sign-in has ended)|please run /login\b", re.I | re.M)


def hand_over(a: dict, spec: dict, why: str = "") -> None:
    """Move an agent to another model. Claude Code to Claude Code (hosted or not) keeps the session, a resume carries the whole context. To or
    from Codex, or when the kept session's first turn fails (daemon.after_fail): a fresh session seeded with its last report.
    A stream put on a hosted model keeps in `home` what it ran on, to go back to (daemon.off_hosted)."""
    a["inbox"] = [m for m in a["inbox"] if not m.get("moved")]
    if spec["engine"] != "tt":
        a.pop("home", None)
    elif a["engine"] != "tt":
        a["home"] = {k: a.get(k) for k in ("engine", "model", "effort")}
    if a.get("started") and {a["engine"], spec["engine"]} <= {"tt", "claude"}:
        a.update(spec, moved_kept=True, not_before=0)
        a["inbox"].insert(0, {"ts": store.now(), "from": "ttp2", "moved": True, "text": f"From this turn you run on {spec['model'] or spec['engine']}{why}. Same session: go on."})
        return
    a.update(spec, session=str(uuid.uuid4()), started=False, moved_kept=False, not_before=0)
    a["inbox"].insert(0, {"ts": store.now(), "from": "ttp2", "text": f"You take this stream over from another model{why}. Your last reports: "
                          f"ttp2 stream log {a['name']}. Last one:\n{a.get('last_result', '')[-1500:]}"})


def rules(role: str) -> Path:
    return store.LIB / "prompts" / ({"coordinator": "coordinator.md", "do": "do.md"}.get(role, "stream.md"))


def system_prompt(role: str) -> str:
    return f"{rules(role).read_text()}\nThe tt-project2 folder on this machine (its `skills/` and `prompts/`): {store.lib()}\n"


def env_for(project: str, who: str, engine: str, model_cfg: dict | None = None) -> dict:
    env = dict(os.environ, TTP2_PROJECT=project, TTP2_WHO=who, TTP2_HOME=str(store.home()), PATH=store.tool_path(),
               CLAUDE_CODE_PROMPT_CACHE_TTL=os.environ.get("CLAUDE_CODE_PROMPT_CACHE_TTL", "1h"))   # turns come minutes apart: 5 min would re-write it all
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "TTP2_TT_KEY"):
        env.pop(k, None)          # not a parent Claude session's identity, and never the TT key: agents get the bridge's token
    if engine == "tt":
        d = store.read_json(store.home() / "daemon.json", {}) or {}
        env.update(ANTHROPIC_BASE_URL=f"http://127.0.0.1:{d.get('bridge_port', 0)}", ANTHROPIC_AUTH_TOKEN=d.get("bridge_token", ""), ANTHROPIC_API_KEY="", ANTHROPIC_CUSTOM_HEADERS=f"x-ttp2-who: {project}/{who}",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    if window := (model_cfg or {}).get("context"):
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(int(window))
    return env


def argv_for(agent: dict, max_usd: float, model_cfg: dict | None = None) -> list[str]:
    engine, model, effort = agent["engine"], agent.get("model") or "", agent.get("effort") or ""
    sid, resumed = agent["session"], bool(agent.get("started"))
    if engine == "codex":
        return [shutil.which("codex") or "codex", "exec", *(["resume", sid] if resumed else []), "--json", "--skip-git-repo-check",
                "--dangerously-bypass-approvals-and-sandbox", *(["-m", model] if model else []), *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []), "-"]
    # Questions go to the coordinator or the chat (ttp2 ask): a dialog would block for good.
    return [shutil.which("claude") or "claude", "-p", "--output-format", "json", "--permission-mode", "bypassPermissions", "--append-system-prompt", system_prompt(agent["role"]),
            "--max-budget-usd", f"{max(0.5, max_usd):.2f}", *(["--model", model] if model else []), *(["--effort", effort] if effort and engine == "claude" else []),
            "--disallowedTools", "AskUserQuestion", *(["WebFetch", "WebSearch"] if engine == "tt" else []),
            *(["--resume", sid] if resumed else ["--session-id", sid])]


def shell_line(argv: list[str], prompt: Path, out: Path, err: Path, exit_file: Path) -> str:
    """The turn as one shell line: it outlives a daemon restart and leaves its exit code on disk."""
    i, o, e, code = (shlex.quote(str(p)) for p in (prompt, out, err, exit_file))
    return f"{shlex.join(argv)} < {i} > {o} 2> {e}; echo $? > {code}"


def first_prompt(agent: dict, body: str) -> str:
    """Rules reach a session once, at its start: Codex has no system-prompt flag, so they ride on its first message, and a resumed
    Claude session keeps its first --append-system-prompt. A session begun under older rules is told to read."""
    old, agent["rules"] = agent.get("rules"), hashlib.sha1(rules(agent["role"]).read_bytes()).hexdigest()[:12]
    if not agent.get("started"):
        return f"{system_prompt(agent['role'])}\n\n---\n\n{body}" if agent["engine"] == "codex" else body
    return body if old == agent["rules"] else ("The rules for your role changed after this session began, and a resumed session does not see that by itself. "
        f"Read {rules(agent['role'])} now, whole: it replaces the rules you started with. Then go on.\n\n---\n\n{body}")


def parse(engine: str, out_text: str, err_text: str = "", exit_code: int | None = 0) -> dict:
    """What a finished turn says: ok, result text, session id, dollars, tokens, error."""
    r = {"ok": False, "result": "", "session": "", "usd": 0.0, "in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "calls": 0,
         "error": "", "no_session": False, "billed": False, "limit": False, "models": {}, "usage": {}, "ctx": 0}   # billed: the CLI printed its result; limit: it hit its own
    if engine == "codex":
        for ev in store.jsonl(out_text.splitlines()):
            t = ev.get("type", "")
            if t == "thread.started":
                r["session"] = ev.get("thread_id", "")
            elif t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
                r["result"] = ev["item"].get("text", "")
            elif t == "turn.completed":
                u = ev.get("usage") or {}
                r["in"], r["cache_read"] = r["in"] + u.get("input_tokens", 0) - (hit := u.get("cached_input_tokens", 0)), r["cache_read"] + hit
                r["out"], r["calls"] = r["out"] + u.get("output_tokens", 0), r["calls"] + 1
            elif t in ("error", "turn.failed"):
                r["error"] = str(ev.get("message") or (ev.get("error") or {}).get("message") or ev)[:500]
        r["ok"] = bool(r["result"]) and not r["error"] and exit_code == 0
    else:
        try:
            docs = doc if isinstance(doc := json.loads(out_text), list) else [doc]
        except ValueError:
            docs = store.jsonl(out_text.splitlines())
        if res := next((d for d in reversed(docs) if isinstance(d, dict) and d.get("type") == "result"), None):
            last = ((u := res.get("usage") or {}).get("iterations") or [u])[-1]         # the last model call: how large the context is now
            models = {m: v.get("costUSD") or 0 for m, v in (res.get("modelUsage") or {}).items()}      # a/b: hosted, free, but the CLI prices it
            r.update(result=res.get("result") or "", session=res.get("session_id", ""), models=models, usage=u, billed=True, calls=int(res.get("num_turns") or 0),
                     usd=round(float(res.get("total_cost_usd") or 0) - sum(v for m, v in models.items() if "/" in m), 6), out=u.get("output_tokens", 0),
                     cache_read=u.get("cache_read_input_tokens", 0), cache_write=u.get("cache_creation_input_tokens", 0),
                     ctx=sum(v or 0 for k, v in last.items() if k.endswith("input_tokens")), limit=res.get("subtype") in ("error_max_budget_usd", "error_max_turns"),
                     ok=not res.get("is_error") and res.get("subtype", "success") == "success", **{"in": u.get("input_tokens", 0)})
            if not r["ok"]:
                r["error"] = f"{res.get('subtype', 'error')}: {(res.get('result') or '')[:400]}"
    if not r["ok"] and not r["error"]:
        r["error"] = f"exit {exit_code}: {(err_text or out_text or '').strip()[-600:] or 'no output'}"
    r["no_session"] = any(s.lower() in (r["error"] + err_text).lower() for s in NO_SESSION)
    r["account"] = "" if engine != "claude" or r["ok"] or r["limit"] else "sign-in" if SIGNED_OUT.search(r["error"] + ("" if r["billed"] else f"\n{err_text}")) else (
        "account limit" if any(s in r["error"].lower() for s in ACCOUNT) else "")          # why every Claude turn on this machine has to wait
    return r
