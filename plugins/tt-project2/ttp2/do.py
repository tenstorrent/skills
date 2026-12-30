# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ttp2 do`: legwork from an Opus stream to a hosted agent with tools in the same folder (user 12-28, #165). The harness runs the check: a
result that fails it gets one more try, then its owner takes over. It runs on when the caller stops waiting; the result then comes as a message."""
from __future__ import annotations

import contextlib, fcntl, json, os, random, re, shlex, signal, subprocess, sys, time, uuid

from . import bridge, budget, engine, route, store

NOTE, WAIT_S, LIMIT_S = "hosted tasks", 570, 2700      # how long the caller waits; the longest try
WAKE = store.LIB / "prompts" / "wake.md"


def hook(lib=None) -> list[str]:
    """The settings that put hooks/legwork.py on a session: a hosted agent's limits, or an Opus stream's meter. The file can be gone after a
    roll-back: a stream then goes on, a hosted agent does nothing more."""
    f = shlex.quote(str((lib or store.lib()) / "hooks" / "legwork.py"))
    return ["--settings", json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash|Read|Edit|Write|Grep|Glob", "hooks": [
        {"type": "command", "command": f"[ -f {f} ] && python3 {f} || exit ${{TTP2_HOSTED:+2}}", "timeout": 10}]}]}})]


def meter(name: str, who: str):
    return store.pdir(name) / "do" / f"{who}.meter"


def metered(cfg: dict, a: dict) -> bool:
    """Is this turn's legwork counted, and sent to a hosted model past a limit? Not where none can take it, nor after `ttp2 do --off`."""
    return (a["role"] == "stream" and a["engine"] == "claude" and "opus" in (a.get("model") or "opus") and cfg.get("hosted", True)
            and route.pick("mechanical")[0]["engine"] == "tt")


def reader(cfg: dict, a: dict) -> dict | None:
    """The hosted model that takes this wake first, on a copy of the session that is never saved; None: the stream's own model does. A wait's end it only reads ("wake") or, by lot, half
    of them, also does the steps the plan spells out ("settle"), and may wait on; on other agents' messages it does the legwork ("work"). Only in jobs whose lot is "tt" (store.mark).
    After five wakes it handled in a row, and when that one's cache would run out meanwhile, the own model is next."""
    said, age = [m for m in a["inbox"] if m.get("reader")], store.now() - a.get("warm", 0)
    rest = [m for m in a["inbox"] if m["from"] != "ttp2" or not (m.get("quiet") or m["text"].startswith("Wait "))]
    reads, limit = ("work", 600) if rest else ("settle", 600) if a["inbox"] and int(a["inbox"][-1]["ts"] * 1000) % 2 else ("wake", 300)
    if (a["engine"] != "claude" or not a.get("started") or a.get("moved_kept") or not cfg.get("hosted", True) or len(said) >= 5 or 3000 < age < 3600
            or rest and all(m.get("quiet") for m in rest) or store.side(store.woke_by(a["inbox"])) == "opus" or not all(m["from"] in store.agents(cfg["name"]) and "for" not in m for m in rest)):
        return None
    spec, size = route.pick("mechanical")[0], a.get("ctx", 0) * 1.45 + 20_000           # hosted tokenizers count up to 1.4 times Claude's
    return spec | {"reader": reads, "timeout": limit} if spec["engine"] == "tt" and size < route.hosted(route.load(), spec["model"]).get("context", 0) and next(bridge.line(spec["model"], size), None) else None


def grab(path, how: int):
    """The file, locked, or None: someone has it."""
    f = open(path, "w")
    try:
        fcntl.flock(f, how | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()


def slot(until: float):
    """A place on this machine, held by a file lock (it ends with the process); None when none came free in time. Four beside the hosted turns
    and as many as those may be: bridge.tune counts both, so both follow what TT Cloud takes."""
    while True:
        for i in range(4 + bridge.turns_max()):
            if f := grab(store.home() / "locks" / f"do-{i}", fcntl.LOCK_EX):
                return f
        if store.now() > until:
            return None
        time.sleep(3)


def taken() -> int:
    """How many places are taken now."""
    return sum(not grab(p, fcntl.LOCK_SH) for p in (store.home() / "locks").glob("do-*"))


def nohw(t: dict, argv: list, limit: int, text: str = "", env: dict | None = None) -> tuple[int, str, str]:
    """(exit, stdout, stderr) of one command with no chips, BMC or sudo in reach: a test suite once reset this host. All it started ends with it."""
    p = subprocess.Popen([str(store.lib() / "bin" / "nohw"), *argv], cwd=t["cwd"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = p.communicate(text.encode(), limit)
        return p.returncode, out.decode(errors="replace"), err.decode(errors="replace")
    except subprocess.TimeoutExpired:
        return 124, "", f"ran over {limit // 60} min and was stopped"
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            pids = (store.scope_dir(t["unit"]) / "cgroup.procs").read_text().split()
            for pid in pids * (str(os.getpid()) in pids):
                with contextlib.suppress(OSError):
                    int(pid) != os.getpid() and os.kill(int(pid), signal.SIGKILL)


def sh(t: dict, cmd: str, limit: int = 900) -> tuple[int, str]:
    code, out, err = nohw(t, ["/bin/sh", "-c", cmd], limit)
    return code, f"{out}{err}".rstrip()


def lot(t: dict) -> dict | None:
    """The paid model that takes this task, to compare it with the hosted one on the same kind of tasks (user 12-29, #180): each [model, effort] in `tt.lot` of models.json
    gets one in ten of those with a check, until it has 40 finished, as long as the benchmarks' share of the day has room for the dearest task."""
    model, effort = dict(enumerate(route.load()["tt"].get("lot") or [])).get(random.randrange(10), ("", ""))
    if (model and t["check"] and "ANTHROPIC_BASE_URL" not in os.environ and not (store.home() / "claude_limit.json").exists() and budget.allow("bench")[2] >= 30
            and sum(r.get("first") == model for n in store.local() for r in store.rows(store.pdir(n) / "do.jsonl")) < 40):
        return {"engine": "claude", "model": model, "effort": effort}


def attempt(t: dict, a: dict, prompt: str) -> dict:
    from . import daemon
    cfg, t0, usd = route.model_cfg(a["engine"], a["model"]), store.now(), 0.0
    env = engine.env_for(t["project"], t["who"], a["engine"], cfg) | {"TTP2_HOSTED": str(t["id"]), "CLAUDE_CODE_PROMPT_CACHE_TTL": "5m"}      # its calls come close together
    code, out, err = nohw(t, [*engine.argv_for(a, 30 - t.get("usd", 0), cfg), "--tools=Bash,Read,Edit,Write,Grep,Glob", "--strict-mcp-config", *hook(store.LIB)], LIMIT_S, prompt, env)
    r = engine.parse(a["engine"], out, err, code)
    if a["engine"] != "tt":
        usd, a["bill"] = daemon.turn_cost(a.get("bill"), a["session"], r["usd"]) if r["billed"] else (budget.estimate(a["model"], store.now() - t0), None)
        t["usd"] = round(t.get("usd", 0) + usd, 4)
    budget.record({"project": t["project"], "who": t["who"], "role": "do", "kind": "do" if a["engine"] == "tt" else "bench", "engine": a["engine"], "model": a["model"], "ok": r["ok"], "calls": r["calls"],
                   "usd": usd, "job": store.JOB.get("*", []), **{k: r[k] for k in ("in", "out", "cache_read", "cache_write")}})
    return r


def work(t: dict) -> dict:
    """The task: a try, its check, one more try. Returns how it ended, in words the owner reads."""
    (store.home() / "locks").mkdir(exist_ok=True)
    t0, told = store.now(), f"{t['task']}\n\n" + (f"The check that must pass (exit 0), run in this folder: {t['check']}" if t["check"] else "No check command: show the evidence.")
    if not (held := slot(t0 + 180)):
        return {"end": "no room", "text": "Every hosted place on this machine was busy for 3 min.", "tries": 0, "secs": 180}
    a, prompt, skip, before = {}, told, set(), sh(t, "git status --porcelain", 60)[1]
    out, paid = {"end": "no room", "text": "No hosted model can take work now.", "tries": 0}, lot(t)
    for n in (1, 2):
        if not a:
            if (spec := n == 1 and paid or route.pick("mechanical", skip)[0])["engine"] != "tt" and spec is not paid:
                break
            a = {"role": "do", "session": str(uuid.uuid4()), "started": False, **spec}
        r = attempt(t, a, prompt)
        first = not r["account"] and (first if n == 2 else route.load()["tt"].get("lot") and t["check"] and a["model"])     # whose task it counts as, if any
        out = {"model": a["model"], "first": first, "usd": t.get("usd", 0), "tries": n, "text": r["result"].strip() or r["error"], "end": "failed"}
        if not r["ok"]:                      # the turn broke: another model starts afresh
            skip.add(a["model"])
            a = {}
            continue
        code, said = sh(t, t["check"]) if t["check"] else (0, "")
        stuck = re.findall(r"RESULT:\W*(ok|stuck)", r["result"])[-1:] == ["stuck"]
        out["check"] = f"`{t['check']}` exit {code}" + f"\n{said[-1200:]}" * bool(code) if t["check"] else "none given"
        if not code:
            out["end"] = "stuck" if stuck else "passed" if t["check"] else "unchecked"
            break
        a["started"], prompt = True, f"The check failed (exit {code}): {t['check']}\n{said[-4000:]}\n\nFind out why and finish the task. Do not change the check."
    held.close()
    if (after := sh(t, "git status --porcelain", 60)[1]) != before:
        out["files"] = "\n".join(x for x in after.splitlines() if x not in before.splitlines())[:600]
    return out | {"secs": round(store.now() - t0)}


def show(t: dict, r: dict) -> str:
    head = f"Hosted task #{t['id']} {r['end']} ({r.get('model') or '-'}, {r['tries']} of 2 tries, {r['secs']} s). Check: {r.get('check', 'not run')}"
    tail = {"passed": "", "unchecked": "\nNo check ran: look at the evidence before you build on it."}.get(r["end"], "\nIt is yours now: do it yourself, from what it found.")
    return head + (f"\nNew in git status:\n{r['files']}" if r.get("files") else "") + f"\n---\n{r['text'][-3500:]}{tail}"


def run(name: str, tid: int) -> None:
    """The task's own process, apart from the turn that asked for it."""
    from . import cli, daemon                       # daemon imports the rest
    signal.signal(signal.SIGTERM, signal.default_int_handler)            # from stop(): nohw() still ends what it started
    _held = grab((p := store.pdir(name) / "do" / f"{tid}.json").with_suffix(".lock"), fcntl.LOCK_EX)       # as long as this process lives
    if "result" in (t := store.read_json(p) | {"pid": os.getpid()}):       # stopped before it began
        return
    store.write_json(p, t)
    with store.agent(name, t["who"]) as a:             # should this process die, the wait ends at its deadline
        a["wait"] = a.get("wait") or {"cmd": None, "every": 60, "next": 0, "deadline": t["ts"] + 3 * LIMIT_S, "note": NOTE, "job": store.job(), "items": cli.tie(name, t["who"])}
    try:
        r = work(t)
    except (Exception, SystemExit) as e:
        r = {"end": "failed", "text": f"{type(e).__name__}: {e}", "tries": 0, "secs": round(store.now() - t["ts"])}
    store.append(store.pdir(name) / "do.jsonl", {"ts": store.now(), "ev": "end", "task": tid, "who": t["who"], **{k: r.get(k) for k in ("end", "model", "tries", "secs", "first", "usd")}})
    store.write_json(p, t | {"result": r})
    with store.agent(name, t["who"]) as a:
        if (a.get("wait") or {}).get("note") == NOTE and not running(name, t["who"]):
            a["wait"] = None
    time.sleep(3)
    if not (store.read_json(p) or {}).get("read"):
        daemon.deliver(name, t["who"], show(t, r), soon=r["end"] == "passed" and bool(running(name, t["who"])))      # the last to end wakes it for all


def running(name: str, who: str) -> list:
    """The task files of a stream's hosted tasks that still run, or are about to."""
    return [p for p in (store.pdir(name) / "do").glob("*.json") if (t := store.read_json(p) or {}).get("who") == who and "result" not in t and (
        "pid" not in t and store.now() < t["ts"] + 60 or not grab(p.with_suffix(".lock"), fcntl.LOCK_SH))]


def stop(name: str, who: str) -> None:
    """With its stream (`ttp2 stream stop`): nothing of it edits the folder any more."""
    for p in running(name, who):
        with contextlib.suppress(OSError, KeyError):
            os.kill((t := store.read_json(p))["pid"], signal.SIGTERM)
        store.scope_end(t["unit"])
        store.write_json(p, t | {"result": {"end": "stopped"}})


def start(name: str, who: str, task: str, check: str, cwd: str) -> str:
    meter(name, who).unlink(missing_ok=True)
    row = store.append(store.pdir(name) / "do.jsonl", {"ts": store.now(), "ev": "start", "who": who, "text": task[:300], "check": check})
    argv, unit = store.scoped([sys.executable, str(store.lib() / "bin" / "ttp2"), "do", "-p", name, "--run", str(row["id"])], ("do", name, time.time_ns()), **store.LIMITS)
    t = {"id": row["id"], "ts": row["ts"], "project": name, "who": who, "task": task, "check": check, "cwd": cwd, "unit": unit}
    store.write_json(p := store.pdir(name) / "do" / f"{t['id']}.json", t)
    runner = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(p.with_suffix(".err"), "wb"), start_new_session=True)
    print(f"Hosted task #{t['id']} started. If this call is cut off, its result comes as a message.", flush=True)
    while store.now() < t["ts"] + WAIT_S:
        time.sleep(1)
        if r := (store.read_json(p) or {}).get("result"):
            store.write_json(p, t | {"result": r, "read": True})
            return show(t, r)
        if runner.poll() is not None and not (store.read_json(p) or {}).get("result"):
            return show(t, {"end": "failed", "tries": 0, "secs": round(store.now() - t["ts"]), "text": f"its process ended: {p.with_suffix('.err').read_text()[-600:]}"})
    return f"Hosted task #{t['id']} still runs. End your turn (STATE: waiting - hosted task #{t['id']}): its result wakes you."
