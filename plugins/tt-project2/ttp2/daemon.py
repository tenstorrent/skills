# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The loop that never ends: one model-free process per machine that collects turns, keeps clocks and starts turns (DESIGN.md)."""
from __future__ import annotations

import contextlib, errno, fcntl, json, os, re, shlex, signal, subprocess, tempfile, time, traceback, uuid, zlib
from pathlib import Path

from . import budget, bridge, discover, do, engine, prwatch, relay, report, route, screen, store

TICK_S = 2.0
STATE_RE = re.compile(r"^\**STATE:\**\s*(working|waiting|done|blocked)\b[\s:.\-–—]*(.*)$", re.I | re.M)
NAMES = re.compile(r"(?<!\bask )(?<!\bchat )(?<!\buser )(?<!\bPR )(?<!hosted task )(?<![\w/])#(\d+)\b", re.I)      # "#12" for an item; not an ask, a chat line, a PR
DEFAULTS = {"debounce_s": 45,            # routine events wait this long so one coordinator turn reads several
    "auto_continue_max": 8,      # "STATE: working" turns in a row before the coordinator hears of it
    "pr_poll_s": 300, "turn_limits": store.LIMITS, "turn_timeout_s": {"coordinator": 1800, "stream": 14400}}


def setting(cfg: dict, key: str):
    d, v = DEFAULTS[key], cfg.get(key)
    return {**d, **(v if isinstance(v, dict) else {})} if isinstance(d, dict) else d if v is None else v


def log(msg: str) -> None:
    with contextlib.suppress(OSError):
        p = store.home() / "daemon.log"
        if p.exists() and p.stat().st_size > 20_000_000:
            os.replace(p, f"{p}.1")
        with open(p, "a") as f:
            f.write(f"{store.clock(fmt='%m-%d %H:%M:%S')} {msg}\n")


def turn_dir(name: str):
    d = store.pdir(name) / "turns"
    d.mkdir(parents=True, exist_ok=True)
    return d


_procs: dict = {}     # turn id -> Popen, for turns this daemon process started itself
_down: dict = {}      # turn id -> the daemon's last beat before it was down, for turns found dead when it came back
LIMIT = "claude_limit.json"     # Claude's account limit or ended sign-in on this machine: since, next probe, the error, which of the two
_forks: dict = {"n": 0, "until": 0, "since": 0, "told": set()}     # turns that could not fork: machine-wide, so one backoff
NO_TOOLS = '{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "exit 2"}]}]}}'     # refuses each call; the cache holds
FULL_S, _full = 30, {}     # a turn at its task cap this long is a runaway: a moment there is only a failed fork, which the agent sees


def running_turns(name: str) -> list[dict]:
    """Turns in flight, from the agents that say they have one."""
    metas = (store.read_json(turn_dir(name) / f"{a['turn']}.json") if a.get("turn") else None for a in store.agents(name).values())
    return [m for m in metas if m and m.get("status") == "running"]


def parents() -> dict[str, str]:
    out = subprocess.run(["sh", "-c", "ps -A -o pid= -o ppid="], capture_output=True, text=True).stdout
    return dict(line.split() for line in out.splitlines())


def inside_turn() -> bool:
    """Is this process a descendant of a running turn? Tells an agent from the user even when its environment says otherwise."""
    if not (pids := {str(m["pid"]) for n in store.local() for m in running_turns(n) if m.get("pid")}):
        return False
    parent, pid = parents(), str(os.getpid())
    while pid and pid not in pids:
        pid = parent.pop(pid, "")
    return bool(pid)


# Do messages carry the user's own word, or an order the coordinator passed on in a turn that did?
of_user = lambda messages: any("user" in (m.get("from"), m.get("for")) for m in messages)  # noqa: E731


def machine_turns() -> list[dict]:
    return [m for n in store.local() for m in running_turns(n)]


def off_hosted(name: str, a: dict, why: str, failed: bool = False) -> str:
    """Move a stream off its hosted model: to what it ran on before, else to its class's next model (failed turn: the class default). '' if none."""
    model, classes, klass = a.get("model") or route.load()["tt"]["default"], route.load()["classes"], a.get("class")
    fits = lambda s: s and s["model"] != model and ("fable" not in (s["model"] or "").lower() or a.get("ordered"))  # noqa: E731 - Fable only on the user's order
    spec, how = ((a["home"], "what it ran on before") if fits(a.get("home")) else (classes.get(klass) or classes["code"], "class default") if failed
                 else route.pick(klass or "code", {model}))
    if not fits(spec):
        return ""
    engine.hand_over(a, spec, f" ({why})")
    if spec["engine"] != "tt":
        bridge.event("paid", model, to=spec["model"], who=f"{name}/{a.get('name')}", why=why[:300])
    return f"moved from {model} to {spec['engine']}:{spec['model']}, {'same' if a.get('moved_kept') else 'new'} session ({how}): {why}"


def tt_hold(cfg: dict, a: dict) -> str:
    """Why a hosted-model (engine tt) turn may not start now; '' if it may."""
    if a.get("engine") != "tt":
        return ""
    if why := route.reserved().get(model := a.get("model") or route.load()["tt"]["default"]):
        why = f"its model is reserved ({why})"
    elif not next(bridge.line(model), None):      # with a backup the turn starts: the bridge hands it each call
        why = "no hosted model can take it now: " + "; ".join(f"{m} {o['why']}" for m, o in bridge.state().get("out", {}).items())[:400]
    if why:                                       # a stream goes on with another model, not wait out the hour
        return a.get("role") == "stream" and off_hosted(cfg.get("name", ""), a, why) or f"held: {why}"
    n, cap = sum(m["engine"] == "tt" for m in machine_turns()), bridge.turns_max()
    return f"held: {n} tt turns run on this machine, at most {cap}" if n >= cap else ""


def claude_hold(a: dict) -> str:
    """Claude's whole account is out (org spend limit, ended sign-in): Claude turns on this machine wait and one tries every 15 min, or at
    once when the sign-in file has changed since the last try (the user signed in); hosted ones go on."""
    if a.get("engine") == "claude" and (lim := store.read_json(p := store.home() / LIMIT)):
        if any(m["engine"] == "claude" and store.now() - 120 > m["started"] > lim["since"] for m in machine_turns()):
            account_limit({"ok": True}, lim)                          # the probe has run 2 min: the account answers again
        elif store.now() < lim["probe"] and not any(f.stat().st_mtime > lim["probe"] - 900 for f in Path(
                os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").glob(".credentials.json")):
            return (f"held: Claude's {'sign-in ended' if lim.get('kind') == 'sign-in' else 'account limit'} since {store.clock(lim['since'])}; "
                    f"one Claude turn tries again at {store.clock(lim['probe'])}")
        else:
            store.write_json(p, lim | {"probe": store.now() + 900})   # this turn is the probe
    return ""


def account_limit(r: dict, lim: dict | None) -> None:
    """Claude's account limit or ended sign-in began or lifted: kept in one file, said once in every project's chat each way."""
    p, host, now, kind, err = store.home() / LIMIT, store.host(), store.now(), r.get("account"), r.get("error", "").removeprefix("success: ")[:300]
    if not (r["ok"] or kind):          # the probe failed for a reason of its own, which says nothing about the account: the next turn tries at once
        return store.write_json(p, lim | {"probe": 0})
    p.unlink(missing_ok=True) if r["ok"] else store.write_json(p, {"since": (lim or {}).get("since") or now, "probe": now + 900, "error": err, "kind": kind})
    if r["ok"]:
        budget._announce(f"Claude turns on {host} run again since {store.clock()}; they waited from {store.clock(lim['since'])} ({store.fmt_age(now - lim['since'])}) for: {lim['error'][:200]}")
    elif not lim or lim.get("kind", "account limit") != kind:
        budget._announce((f"Claude's sign-in on {host} has ended, so Claude turns there are paused since {store.clock()}. Only you can fix it: in a "
                          f"terminal on {host} run `claude auth login`, open the link it prints and paste the code back. Turns then go on by themselves"
                          if kind == "sign-in" else f"Claude turns on {host} wait since {store.clock()}: the account's limit. One Claude turn tries every "
                          "15 min") + f", and this chat says so. Hosted-model turns go on; no failure is counted. Claude's answer: {err[:200]}")


def start_turn(name: str, cfg: dict, who: str, body: str, kind: str, messages: list, allow_usd: float, reader: dict | None = None) -> None:
    """Record the turn, take its messages, then start it: a turn that runs is always on record, a message taken only once its turn is.
    With a reader (do.reader) that hosted model runs it, on an unsaved copy of the session."""
    with store.agent(name, who) as a:
        a["held"] = held = "" if reader else tt_hold(cfg, a) or claude_hold(a)          # `ttp2 stream ls` says why it waits
    if held.startswith("moved"):
        log(f"{name}/{who}: {held}")
    if held or store.now() < _forks["until"]:
        return
    bud, d = budget.load(), turn_dir(name)
    with store.agent(name, who) as a:
        role, tid, ids = a["role"], f"{int(store.now() * 1000)}-{who}", store.woke_by(messages)
        (prompt := d / f"{tid}.prompt").write_text(do.WAKE.with_name("wake.md" if reader["reader"] == "wake" else "work.md").read_text() + body if reader else engine.first_prompt(a, body))
        model_cfg = route.model_cfg((run := a | (reader or {}))["engine"], run.get("model"), role)
        argv = engine.argv_for(run, max_usd := min(allow_usd, bud["turn_usd"][role]), model_cfg) + do.hook(reader and store.LIB) * ((metered := do.metered(cfg, run) and store.side(ids) != "opus") or bool(reader))
        argv = [str(store.lib() / "bin" / "nohw"), *argv, "--no-session-persistence", "--strict-mcp-config", "--tools=Bash,Read,Grep,Glob" + ",Edit,Write" * (reader["reader"] != "wake")] if reader else argv
        line = engine.shell_line(argv, prompt, d / f"{tid}.out", d / f"{tid}.err", d / f"{tid}.exit")
        cwd = a.get("cwd") or cfg["root"]
        meta = {"id": tid, "who": who, "role": role, "kind": kind, "pid": 0, "started": store.now(), "status": "running",
                "engine": run["engine"], "model": run.get("model"), "effort": run.get("effort"), "messages": messages, "job": ids, "timeout": setting(cfg, "turn_timeout_s")[role],
                "cold": store.now() - (a.get("warm") or a.get("last_end") or store.now()) > 3600, "first": not a.get("started"), "session": a.get("session", "")} | (reader or {})
        store.write_json(d / f"{tid}.json", meta)
        env = engine.env_for(name, who, run["engine"], model_cfg) | ({"TTP2_HOSTED": reader["reader"]} if reader else {})
        of = {m.get("by") or m["from"]: store.woke_by([x for x in messages if (x.get("by") or x["from"]) == (m.get("by") or m["from"])]) for m in messages}
        env["TTP2_JOB"] = json.dumps(of | {"*": ids, "" if role == "stream" else who: ids[-1:]})
        if metered:
            (m := do.meter(name, who)).parent.mkdir(exist_ok=True)
            m.unlink(missing_ok=True)
            env["TTP2_METER"] = str(m)
        taken, cursor = [m for m in messages if not m.get("event")], a.get("cursor", 0)
        a["inbox"] = [m for m in a["inbox"] if m not in taken]
        if role == "coordinator":
            a["cursor"] = max([a.get("cursor", 0)] + [m["event"] for m in messages if m.get("event")])
        a.update(status="running", turn=tid)
    argv, meta["unit"] = store.scoped(["/bin/sh", "-c", line], (name, tid), **(store.COORD if role == "coordinator" else setting(cfg, "turn_limits")))
    try:
        proc = subprocess.Popen(argv, cwd=cwd if os.path.isdir(cwd) else cfg["root"], env=env, stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        if e.errno not in (errno.EAGAIN, errno.ENOMEM):
            return finish(name, cfg, meta, 127, f"the turn could not be started: {e}")
        [(d / f"{tid}.{ext}").unlink(missing_ok=True) for ext in ("json", "prompt")]   # as if never begun: its messages wait for the next try
        with store.agent(name, who) as a:
            a["inbox"][:0] = taken
            a.update(status="idle", turn=None, **({"cursor": cursor} if role == "coordinator" else {}))
        _forks.update(n=_forks["n"] + 1, until=store.now() + min(15 * 2 ** _forks["n"], 600), since=_forks["since"] or store.now())
        if store.now() - _forks["since"] > 600 and name not in _forks["told"]:      # a short one mends itself: only the coordinator hears of it
            _forks["told"].add(name)
            store.chat(name, "ttp2", "notice", f"No turn could start for 10 min: {e.strerror}. `ps -u $USER` on {store.host()} shows what holds the processes. Retried; told here when it works.")
        return
    if _forks["n"]:
        again = f"Turns start again; for {(store.now() - _forks['since']) / 60:.0f} min they could not fork."
        store.event(name, "alarm", again, wake=False)
        for p in _forks["told"]:
            store.chat(p, "ttp2", "notice", again)
        _forks.update(n=0, since=0, told=set())
    _procs[tid] = proc
    meta["pid"] = proc.pid
    store.write_json(d / f"{tid}.json", meta)
    log(f"{name}/{who}: turn {tid} started ({meta['engine']} {meta['model']} {meta['effort']}, {kind}, up to ${max_usd:.0f})")


def kill_turn(meta: dict) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(meta["pid"], signal.SIGTERM)
        time.sleep(2)
        store.scope_end(meta.get("unit"))
        os.killpg(meta["pid"], signal.SIGKILL)


def scope_full(unit: str | None) -> int:
    """A turn's cap when its processes have stayed at it for FULL_S: a runaway, ended before it starves the rest."""
    with contextlib.suppress(OSError, ValueError):
        cur, cap = (int((store.scope_dir(unit or "-") / f"pids.{x}").read_text()) for x in ("current", "max"))
        if cur < cap * 0.9:                                # clearly below: a runaway that replaces its children still counts as full
            _full.pop(unit, None)
        return cap * (cur >= cap and store.now() - _full.setdefault(unit, store.now()) >= FULL_S)
    return 0


def gone(meta: dict) -> bool:
    """Has the turn's process ended? Our own child is asked directly, which also clears it away."""
    if (p := _procs.get(meta["id"])) is not None:
        return p.poll() is not None
    if not meta.get("pid"):
        return True
    with contextlib.suppress(ChildProcessError):     # still our child after an update re-executed this daemon: a zombie has ended
        return os.waitpid(meta["pid"], os.WNOHANG)[0] != 0
    try:
        os.kill(meta["pid"], 0)
    except OSError as e:
        return e.errno == errno.ESRCH
    return False


def reap(name: str, cfg: dict) -> None:
    for meta in running_turns(name):
        exit_file = turn_dir(name) / f"{meta['id']}.exit"
        if exit_file.exists():
            code = exit_file.read_text().strip()
            finish(name, cfg, meta, int(code) if code.lstrip("-").isdigit() else 1, "")
        elif store.now() - meta["started"] > meta["timeout"]:
            kill_turn(meta)
            finish(name, cfg, meta, 124, f"stopped after {meta['timeout'] // 60} min, the turn's time limit")
        elif (cap := scope_full(meta.get("unit"))):
            kill_turn(meta)
            finish(name, cfg, meta, 137, f"its processes reached the cap of {cap} tasks: the turn and all it started were stopped")
        elif gone(meta) and store.now() - meta["started"] > 10:
            time.sleep(0.5)
            if not exit_file.exists():
                finish(name, cfg, meta, 137, "the turn's process was gone with no exit code (killed or reboot)")


def turn_cost(bill: dict | None, sid: str, total: float) -> tuple[float, dict]:
    """The Claude CLI prints the session's total so far. A turn costs the rise since the last bill, less the estimates already counted
    for turns that printed none (the next bill includes them). Returns the turn's cost and the new bill state."""
    if not bill or bill.get("session") != sid:
        bill = {"total": 0.0, "est": 0.0}
    rise = total - bill["total"] if total >= bill["total"] - 0.0001 else total      # a lower total: the count began again (less by a rounding: not)
    return round(max(0.0, rise - bill["est"]), 4), {"session": sid, "total": total, "est": 0.0}


def version(asked: str | None, bill: dict, models: dict) -> str:
    """The model version that ran a turn ("opus" runs a newer one after a CLI update). The CLI prints the session's cost so far per model: of
    the ones asked for, that whose cost rose most; the newest where the last bill has no such figures."""
    old, mine = bill.get("models"), [m for m in models if (asked or "") in m] or list(models)
    return max(mine, key=None if old is None else lambda m: models[m] - (old.get(m, 0) if models[m] >= old.get(m, 0) else 0), default="")


def finish(name: str, cfg: dict, meta: dict, code: int, forced_error: str) -> None:
    d, tid, who = turn_dir(name), meta["id"], meta["who"]
    left = sorted(set(store.scope_end(meta.get("unit"))))    # all a turn started ends with it, but shared ssh masters
    gone(meta), _procs.pop(tid, None)                        # leaves no zombie behind
    text = lambda ext: (d / f"{tid}.{ext}").read_text(errors="replace") if (d / f"{tid}.{ext}").exists() else ""  # noqa: E731
    r = engine.parse(meta["engine"], text("out"), text("err"), code)
    secs = (max([_down.pop(tid)] + [p.stat().st_mtime for x in ("out", "err", "exit") if (p := d / f"{tid}.{x}").exists()]) if tid in _down else store.now()) - meta["started"]
    est, ran = False, ""
    if forced_error:
        r.update(ok=False, error=forced_error, account="")
    before = store.read_json(store.agent_path(name, who)) or {}
    sid, bill = meta.get("session") or before.get("session", ""), before.get("bill")
    if meta["engine"] != "claude":
        r["usd"] = 0.0                        # hosted on our own machines, or a CLI that reports no dollars
    elif not r["billed"]:                     # it ended without printing its bill: count an estimate
        r["usd"], est = 0.0 if r["account"] else budget.estimate(meta.get("model"), secs), True
        same = bill if bill and bill.get("session") == sid else {"total": 0.0, "est": 0.0}
        bill = {**same, "session": sid, "est": round(same["est"] + r["usd"], 4)}
    else:
        ran = version(meta.get("model"), bill if bill and bill.get("session") == sid else {"models": {}} if meta.get("first") else {}, r["models"])
        r["usd"], bill = turn_cost(bill, sid, r["usd"])
        bill["models"] = r["models"]
    by_hand = not r["ok"] and (d / f"{tid}.stop").exists()     # `ttp2 stream stop` ended it, nor is TT Cloud's quota (a stream) a failure
    quota = not r["ok"] and meta["engine"] == "tt" and meta["role"] == "stream" and not next(bridge.line(meta.get("model")), None)
    r["error"] = "stopped by `ttp2 stream stop`" if by_hand else r["error"]
    if (lim := store.read_json(store.home() / LIMIT)) and meta["engine"] == "claude" and meta["started"] > lim["since"] or r["account"]:
        account_limit(r, lim)
    budget.record({"project": name, "who": who, "role": meta["role"], "kind": meta["kind"], "engine": meta["engine"], "model": meta.get("model"),
                   **({"ran": ran} if ran and r["usd"] else {}), "effort": meta.get("effort"), "usd": r["usd"], "in": r["in"], "out": r["out"], "cache_read": r["cache_read"],
                   "cache_write": r["cache_write"], "calls": r["calls"], "secs": round(secs), "ok": r["ok"], "cold": meta.get("cold", False),
                   "turn": tid, "job": meta.get("job", []), **({"est": True} if est else {}), **({"stopped": True} if by_hand or r["account"] else {})})
    meta.update(status="ok" if r["ok"] else "stopped" if by_hand else "failed", ended=store.now(), usd=r["usd"], error=r["error"], result=r["result"][-6000:])
    store.write_json(d / f"{tid}.json", meta)
    for ext in ("prompt", "exit", "stop") + (("out", "err") if r["ok"] else ()):
        (d / f"{tid}.{ext}").unlink(missing_ok=True)
    log(f"{name}/{who}: turn {tid} {'ok' if r['ok'] else 'stopped' if by_hand else 'FAILED'} in {secs / 60:.1f} min, ${r['usd']:.2f}" + ("" if r["ok"] else f": {r['error'][:200]}"))
    with store.on(meta.get("job")), store.agent(name, who) as a:
        stopped = a["status"] == "stopped"
        a.update(turn=None, last_end=store.now(), usd=round(a.get("usd", 0) + r["usd"], 4), turns=a.get("turns", 0) + 1, bill=bill)
        if (r["out"] or r["usd"]) and not meta.get("reader"):              # it reached the model (a turn refused by an outage did not): the cache lasts an hour from here
            a.update(warm=meta["started"] + secs, warms=0, ctx=r["ctx"] or a.get("ctx", 0))
        if meta.get("reader") and (not by_hand or meta["reader"] != "wake"):         # stopped, it may have changed files too
            after_read(name, cfg, a, r, meta)
        elif by_hand or quota or r["account"]:  # nothing is counted against it; what it was told is read again
            put_back(a, meta)
            a.update(status="idle", started=a.get("started") or bool(meta.get("first") and (r["usd"] > 0 or r["session"])))
        else:
            (after_ok if r["ok"] else after_limit if r["limit"] else after_fail)(name, cfg, a, r, meta)
        if stopped:
            a["status"] = "stopped"           # a stream the coordinator stopped stays stopped
        if left and a["role"] == "stream":    # told with its next turn, not woken for it
            a["inbox"].append({"ts": store.now(), "from": "ttp2", "quiet": True, "text": f"Your last turn left {', '.join(left)} running: stopped "
                               "with it. A job that must outlive its turn: `ttp2 keep \"<command>\"`."})


def after_ok(name: str, cfg: dict, a: dict, r: dict, meta: dict) -> None:
    who, result = a["name"], r["result"].strip()
    a.update(started=True, fails=0, limits=0, not_before=0, last_result=result[-6000:], moved_kept=False)
    if meta["engine"] == "codex" and r["session"]:
        a["session"] = r["session"]
    if a["role"] == "coordinator":
        a["status"] = "idle"
        return
    found, was = STATE_RE.findall(result), a.get("state")
    state, why = (found[-1][0].lower(), found[-1][1].strip()) if found else ("", "")
    woke = [m for m in meta.get("messages", []) if not m.get("quiet")]
    a.update(state=state, state_text=why, dangling=a.get("dangling", 0) * (state == "waiting"))
    tail = result[-1800:]
    if state == "working":
        a["continues"] = a.get("continues", 0) + 1
        if a["continues"] >= setting(cfg, "auto_continue_max"):
            a.update(status="blocked", continues=0)
            store.event(name, "stream_spinning", f"{who} ended {setting(cfg, 'auto_continue_max')} turns in a row still 'working'. Look at what it is doing and steer it.\nLast report:\n{tail}", who=who)
        else:
            a["status"] = "idle"
            a["inbox"].append({"ts": store.now(), "from": "ttp2", "text": "Continue." + "".join(f"\nFor item #{n}." for n in dict.fromkeys(NAMES.findall("\n".join(m["text"] for m in woke)))), "job": store.job()})
        return
    a["continues"] = 0
    if state == "waiting":
        a.update(status="waiting", dangling=0 if covered(name, i := {"id": who, "who": who, "due": None}, {who: i}, {who: a | {"status": "waiting", "dangling": 0}}) else a.get("dangling", 0) + 1)
        if n := a["dangling"]:                # nothing is set to wake it: the daemon does, each time later
            a["wait"] = {"cmd": None, "deadline": store.now() + min(1800 * 2 ** (n - 1), 86400), "job": store.job(), "note": "you ended a turn waiting with nothing set to wake you (ttp2 wait); check and go on"}
    elif state in ("done", "blocked"):
        a.update(status=state, **({"wait": None} if state == "done" else {}))
        unread = "".join(f"\nCame too late for it, from {m['from']}: {m['text']}" for m in a["inbox"] if state == "done" and m.get("quiet") and m["from"] != "ttp2")
        text, others = f"{who} is {state}: {why}\n{tail}{unread}", store.agents(name).keys() - {"coordinator"}
        calm = state == was == "done" and woke and {m.get("from") for m in woke} <= others
        store.event(name, f"stream_{state}", text, who=who,       # held: it was done already and only answered other streams
                    wake=not calm or screen.must_act(name, text, f"its stream {who}", "coordinator", [])[0])
    else:
        a["status"] = "idle"
        store.event(name, "stream_idle", f"{who} ended a turn without a STATE line.\n{tail}", who=who)


def after_read(name: str, cfg: dict, a: dict, r: dict, meta: dict) -> None:
    """A hosted first reader ended: it waits on, with a wait set, and the stream's own model reads of it with its next turn; or that model takes the wake now, with what was found."""
    msgs, state, said = meta["messages"], (re.findall(r"^\W*STATE:\W*(\w+)", r["result"], re.M) or [""])[-1].lower(), r["result"].strip()[-3500:]
    work, acts, due = meta["reader"] == "work", meta["reader"] != "wake", dict(re.findall(r"^\W*(not seen|due now):\W*(.*?)\W*$", said.lower(), re.M)) != {"not seen": "nothing", "due now": "nothing"}
    waits = state == "waiting" and a.get("wait") and not (acts and due) and not any(m["text"].startswith("Wait broken") for m in msgs)
    end = ("work failed" if work else "unread") if not r["ok"] else "worked" if work else "handled" if waits else "passed on"
    a.update(status="idle", wait=a.get("wait") if work or end == "handled" else None)
    if end == "handled":
        after_ok(name, cfg, a, r, meta)
    text = f"A hosted model ({meta['model']}) " + (
        f"was to take this wake first and failed: {r['error'][:200]}" + "\nIt may have changed files: check git status." * acts if not r["ok"] else
        f"read this wake for you{', did what your plan spells out' * acts} and waits on:\n{said}" if end == "handled" else
        f"did legwork on this first. Check git status, its diff and what a decision rests on; decide and finish it:\n{said}" if acts else
        f"looked first, changed nothing and leaves this to you. Build on what it found; check again only what a decision rests on:\n{said}")
    a["inbox"] = [*(m | {"quiet": True} if end == "handled" else m for m in msgs), {"ts": store.now(), "from": "ttp2", "reader": True, "quiet": end == "handled", "text": text}, *a["inbox"]]
    store.append(store.pdir(name) / "do.jsonl", {"ts": store.now(), "ev": "wake", "who": a["name"], "end": end, "reader": meta["reader"], "turn": meta["id"], "model": meta["model"], "secs": round(store.now() - meta["started"])})


def after_limit(name: str, cfg: dict, a: dict, r: dict, meta: dict) -> None:
    """The turn hit its own spend or step limit. Real work was paid for, so it is not retried blindly: someone decides if going on is worth it."""
    who = a["name"]
    a.update(status="blocked", started=True, fails=0, last_result=(r["result"] or a.get("last_result", ""))[-6000:], moved_kept=False)
    text = f"{who}'s turn was stopped at its limit after ${r['usd']:.2f} ({r['error'][:100]})."
    if a["role"] == "coordinator":
        n = a["limits"] = a.get("limits", 0) + 1                   # nobody above it can tell it to go on
        a.update(status="idle", not_before=store.now() + min(1800 * 2 ** n, 86400))
        store.event(name, "limit", text + " Go on from where you stopped, in smaller steps: give long reading and long work to a stream.")
    else:
        store.event(name, "stream_spinning", text + f" Look at what it is doing (ttp2 stream log {who}) and tell it to go on only if that is worth the money.", who=who)


def put_back(a: dict, meta: dict) -> None:
    a.update(inbox=[m for m in meta.get("messages", []) if not m.get("event")] + a["inbox"], looked=store.now())   # re-read next turn; no news
    if a["role"] == "coordinator":
        a["cursor"] = min([a.get("cursor", 0)] + [m["event"] - 1 for m in meta.get("messages", []) if m.get("event")])


def after_fail(name: str, cfg: dict, a: dict, r: dict, meta: dict) -> None:
    who = a["name"]
    n = a["fails"] = a.get("fails", 0) + 1
    a["status"] = "idle"
    put_back(a, meta)
    a["not_before"] = store.now() + min(60 * 2 ** n, 1800)      # every retry waits, and waits longer each time
    if meta.get("first") and (r["usd"] > 0 or r["session"]):
        a["started"] = True               # the CLI made the session before it failed: the retry resumes it
    kept, moved = a.pop("moved_kept", False), ""
    if (a["role"] == "stream" and a["engine"] == "tt" and (meta.get("engine"), meta.get("model")) == ("tt", a.get("model")) and "no exit code" not in r["error"]
            and budget.allow(a.get("kind") or "work", project=name)[0] and not (store.home() / LIMIT).exists()):       # Claude can take it now
        moved = off_hosted(name, a, f"the turn on {a.get('model') or 'the hosted model'} failed: {r['error'][:200]}", failed=True)
    if moved:
        log(f"{name}/{who}: {moved}")
    if kept and not moved or r["no_session"] or (meta.get("first") and "already in use" in r["error"]):
        a["inbox"] = [m for m in a["inbox"] if not m.get("moved")]         # a kept session that did not go on: a fresh one with the hand-off
        a.update(session=str(uuid.uuid4()), started=False, moved_kept=False)
        if not (a["inbox"] and a["inbox"][0].get("handoff")):
            a["inbox"].insert(0, {"ts": store.now(), "from": "ttp2", "handoff": True, "text": f"Your earlier session could not be resumed, so this is a new one. Your goal: {a.get('goal', '')}\nRead "
                                  f"CHARTER.md and your last reports (ttp2 stream log {who}) first." + (f"\nYour last report:\n{a.get('last_result', '')[-1500:]}" if a.get("last_result") else "")})
    if n == 3 and a["role"] == "coordinator":
        store.chat(name, "ttp2", "notice", f"The coordinator's turn failed 3 times in a row: {r['error'][:300]}\nIt keeps retrying every 30 minutes. `ttp2 status` shows more.")
    elif n == 3:
        store.event(name, "stream_failed", f"{who}'s turn failed 3 times in a row: {r['error'][:400]}\nIt retries a few more times. Fix the cause, or stop it and start a new stream.", who=who)
    elif n >= 6 and a["role"] != "coordinator" and not moved:
        a.update(status="blocked", not_before=store.now() + 86400)
        store.event(name, "stream_failed", f"{who} failed {n} turns in a row and is held for a day: {r['error'][:300]}\n`ttp2 stream tell {who} \"...\"` retries it now.", who=who)


def asks_path(name: str):
    return store.pdir(name) / "asks.json"


def open_asks(name: str, who: str | None = None) -> list[dict]:
    return [q for q in store.read_json(asks_path(name), []) or [] if q["status"] == "open" and (who is None or q["who"] == who)]


def covered(name: str, i: dict, work: dict, agents: dict, seen: tuple = ()) -> bool:
    """Will something tied to this very item move it on? Its time to report; the open item it is queued behind, itself covered; its owner's wake or turn for it.
    A wait with no "items" is for all: ttp2 set it (check and go on), or it is older than ties. What else names none is for a stream's only item."""
    who, now, key = i["who"], store.now(), i["id"]
    if (i["due"] or 0) > now or (b := work.get(i.get("behind"))) and b["id"] not in seen and covered(name, b, work, agents, (*seen, key)):
        return True
    a = agents.get(who) or {"status": "stopped"}
    if a["status"] == "stopped" or a["status"] != "running" and (a.get("not_before", 0) >= now + 1800 or a.get("dangling", 0) > 1):
        return False
    only = (stream := a["role"] == "stream") and [x["id"] for x in work.values() if x["who"] == who] == [key]
    turn = (store.read_json(turn_dir(name) / f"{a.get('turn')}.json") or {}) if stream and a["status"] == "running" else {}
    said = [m.get("text", "") for m in a["inbox"] + turn.get("messages", []) if not m.get("quiet")]
    tied = lambda x, old: isinstance(key, str) or (old if x.get("items") is None else key in x["items"])  # noqa: E731
    return bool((only or stream and turn.get("first")) and (said or a["status"] == "running") or stream and str(key) in NAMES.findall("\n".join(said))
                or (w := a.get("wait")) and tied(w, stream) or any(snap.get("errors", 0) < 6 and tied(snap, only) for snap in (a.get("prs") or {}).values())
                or any(tied(q, only) for q in open_asks(name, who)))


def stalled(name: str, cfg: dict) -> None:
    """Open work nobody moves, found with no model: an item, or a stream without one, that nothing tied to it has covered for 30 min, or whose time to report has passed.
    Its owner hears it (the coordinator, or the chat that keeps it); 30 min later the user, once, and the coordinator, again at doubling gaps up to a day."""
    now, agents, was, lines, late, work = store.now(), store.agents(name), store.read_json(p := store.pdir(name) / "stalled.json", {}) or {}, [], [], report.items(name, True)
    work |= {w: {"id": w, "who": w, "text": a.get("goal", ""), "at": a.get("last_end", 0), "due": None} for w, a in agents.items()
             if a["role"] == "stream" and a["status"] not in ("running", "done", "stopped") and w not in {i["who"] for i in work.values()}}
    told = {k: was[k] for k in map(str, work) if k in was}          # item -> [since when nothing covers it, last told, times, the item's "at"]; None: covered
    for i in work.values():
        who, due, key = i["who"], i["due"] or 0, str(i["id"])
        if covered(name, i, work, agents):
            told[key] = None if due <= now else 0         # 0: it counts from that time on
            continue
        if not (t := told.get(key)) or t[3:] != [i["at"]]:
            t = [due - 1800 if due and (t or told.get(key, 0) == 0) else now] * 2 + [0, i["at"]]
        since, last, n, _ = told[key] = t
        if now - last < min(1800 * 2 ** max(n - 1, 0), 86400) or n == 1 and agents["coordinator"]["status"] == "running":
            continue
        told[key] = [since, now, n + 1, i["at"]]
        line = (f"- #{key}, {who}, " + (f"should have reported by {store.clock(due)}" if due else f"nothing for {store.fmt_age(now - since)}")
                + (f", queued behind #{i['behind']}, " + ("which has stopped too" if i["behind"] in work else "which is closed") if i.get("behind") else "") + f": {i['text'][:600]}")
        late += [line] * (n == 1)
        if n or not who.startswith("chat "):
            lines.append(line)
        else:
            store.chat(name, "ttp2", "notice", f"[for this chat, not for the user] It is time to report on work you keep:\n{line}\nSee how it stands, do its next step, then `ttp2 item report -p {name} "
                       f"{i['id']} \"<state, next step>\" --within <minutes>`, or `ttp2 item done -p {name} {i['id']} --evidence <link>`.", chat=who[5:])
            store.write_json(p, told)
    if late:
        store.chat(name, "ttp2", "notice", "This work has stopped. Its owner was woken 30 minutes ago and nothing moved; the coordinator is woken again now:\n" + "\n".join(late))
    if lines:
        store.event(name, "stalled", "Open work that nobody moves, with nothing set for it:\n" + "\n".join(lines) + "\nMove each on now: tell its stream (say `#<n>`), start one, "
                    "`ttp2 item give <n> --who <stream>`, or close it (done, drop). To rest: its owner's `ttp2 wait --item <n>`, or `ttp2 item report <n> \"<why>\"` with `--within <minutes>` or `--behind <m>` (after item #m).")
    if told != was:
        store.write_json(p, told)         # after the messages: a stop in between repeats them, it does not lose them


def deliver(name: str, who: str, text: str, sender: str = "ttp2", quiet: bool = False, soon: bool = False, items: list | None = None):
    """A message for one agent: an event for the coordinator, an inbox line for a stream (`quiet`: goes with its next wake; `soon`: wakes it in 10 min). True: the user's word passed on, it wakes now."""
    text += "".join(f"\nFor item #{n}." for n in items or [])           # covered() reads it
    if who == "coordinator":
        return store.event(name, "message", text, sender=sender, wake=not quiet)
    passed = sender == "coordinator" and any(m["who"] == sender and of_user(m.get("messages", [])) for m in running_turns(name))
    job = store.mark(name, who, "user" if passed else sender, passed or not quiet)
    with store.agent(name, who) as a:
        a["inbox"].append({"ts": store.now(), "from": sender, "text": text} | job | ({"for": "user"} if passed else {"quiet": True} if quiet else {"after": store.now() + 600} if soon else {}))
        if sender in ("user", "coordinator") and not quiet:
            a.update(not_before=0, fails=0)   # a word from them is a reason to try again now
    return passed


def busy(name: str, who: str) -> str:
    """For a stream in a turn: since when, and how to deliver a message now. '' otherwise."""
    a = store.read_json(store.agent_path(name, who)) or {}
    m = store.read_json(turn_dir(name) / f"{a['turn']}.json") if a.get("turn") and a.get("role") == "stream" else None
    if not m or m.get("status") != "running":
        return ""
    return (f"{who} is in a turn since {store.clock(m['started'])} ({store.fmt_age(store.now() - m['started'])}) and reads messages when it ends. To deliver now: `ttp2 stream -p {name} stop {who} && "
            f"ttp2 stream -p {name} resume {who}` (kills what the turn runs in its foreground; the session is kept and the stopped turn's messages are read again).")


def close_ask(name: str, ask_id: int, status: str, answer: str) -> dict | None:
    with store.edited(asks_path(name), []) as asks:
        if q := next((x for x in asks if x["id"] == ask_id and x["status"] == "open"), None):
            q.update(status=status, answer=answer, closed=store.now())
    return q


def run_asks(name: str) -> None:
    for q in open_asks(name):          # only what could hurt people or what the user gated is asked; it waits for their word
        if store.now() - q.get("posted", q["ts"]) > 86400:
            store.chat(name, q["who"], "ask", report.ask_text(q), ask=q["id"])
            with store.edited(asks_path(name), []) as asks:
                next(x for x in asks if x["id"] == q["id"])["posted"] = store.now()


_jobs: dict = {}      # (project, who, what) -> Popen of a model-free check


def job(key, cmd: str, cwd: str, timeout: int = 120, env: dict | None = None, tasks: int = 64, memory: str = "2%"):
    """Run a shell check without blocking the loop: gh through our shim, ttp2 as the agent, never as the user. Returns None while it runs, then (code, output)."""
    if (j := _jobs.get(key)) is None:
        out = tempfile.TemporaryFile()        # a file, not a pipe: a long output must not block the check
        env = env or {**{k: v for k, v in os.environ.items() if k != "TTP2_TT_KEY"}, "PATH": store.tool_path(), "TTP2_PROJECT": key[0], "TTP2_WHO": key[1]}
        argv, unit = store.scoped(["/bin/sh", "-c", cmd], ("check", os.getpid(), time.time_ns()), tasks, memory)
        with contextlib.suppress(OSError):    # it could not fork: tried again next loop
            _jobs[key] = (subprocess.Popen(argv, cwd=cwd if os.path.isdir(cwd) else None, stdin=subprocess.DEVNULL, stdout=out,
                                           stderr=subprocess.STDOUT, env=env, start_new_session=True), store.now(), timeout, out, unit)
        return None
    p, t0, limit, out, unit = j
    if p.poll() is None:
        if store.now() - t0 <= limit:
            return None
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGKILL)
    store.scope_end(unit)                     # all of it, also what it left behind
    del _jobs[key]
    out.seek(0)
    text = out.read(4_000_000).decode(errors="replace")
    out.close()
    return (124, f"the check ran over {limit} s and was stopped") if p.returncode is None else (p.returncode, text)


def run_waits(name: str, cfg: dict) -> None:
    for who, a in store.agents(name).items():
        w = a.get("wait")
        if not w or a["status"] == "running":
            continue
        msg = None
        if store.now() >= w["deadline"]:
            msg = (f"Wait over ({w['note']})." if not w.get("cmd") else f"Wait timed out: {w['note']}. " + (
                f"The output of `{w['cmd']}` never showed it (judge: not yet)" if w.get("when") else f"The check never passed: {w['cmd']}")
                   ) + late(w["deadline"]) + (f"\nLast check output:\n{w['last']}" if w.get("last") else "")
        elif w.get("cmd") and store.now() >= w.get("next", 0):
            got = job((name, who, "wait"), w["cmd"], a.get("cwd") or cfg["root"])
            if got is None:
                continue
            out, why, now = got[1].strip(), "", store.now()
            if (seen := f"{got[0]}:{zlib.crc32(out.encode())}") == w.get("seen") and w.get("was"):       # the judge reads the output only when it changed
                verdict = w["was"]
            elif got[0] == 0 and not w.get("when"):
                verdict = "met"
            else:
                verdict, why = screen.met(name, who, w.get("when", ""), got[0], out)
                if verdict == "wait" and got[0] in (124, 255):          # it ran over its time, or ssh reached nothing
                    verdict = "blind"
            if verdict in ("wait", "blind"):
                jev = (store.read_json(store.home() / "secrets.json", {}) or {}).get("jev") and time.time() >= screen.REST["jev"]     # a hosted judge is slower: asked less often
                every, blind = max(30, w.get("every", 60)) * (1 if jev or not w.get("when") else 5), verdict == "blind"
                since, n = (w.get("since", now), w.get("told", 0)) if verdict == (w.get("was") or "wait") and (blind or seen == w.get("seen")) else (now, 0)
                tell = now - since >= (1500 if blind else 14400) * 2 ** n           # not a word more often: each is a turn
                with store.agent(name, who) as b:
                    if b.get("wait"):
                        b["wait"].update(next=now + min(every, 300), seen=seen, was=None if why.startswith("no judge") and not blind else verdict, since=since, told=n + tell, last=out[-800:])
                if tell:
                    what, then = ("reached nothing", "mend the way there or look another way") if blind else ("printed the same", "see that it can still happen")
                    with store.on(w.get("job")):
                        deliver(name, who, f"Wait {'broken' if blind else 'unchanged'}: {w['note']}. Its check has {what} for {store.fmt_age(now - since)}: {then}; "
                                f"the wait stays set.\nCheck: {w['cmd']}\nOutput:\n{out[-800:]}")
            else:
                msg = (f"Wait passed: {w['note']}" if verdict == "met" else f"Wait broken: {w['note']}. Its check's output says it broke and will "
                       "not finish by itself") + (f" ({why})" if why else "") + f".\nCheck output:\n{out[-800:]}"
        if msg:
            with store.agent(name, who) as b:
                b["wait"] = None
            with store.on(w.get("job")):
                deliver(name, who, msg, items=w.get("items"))


def run_prs(name: str, cfg: dict) -> None:
    for who, a in store.agents(name).items():
        for url, snap in (a.get("prs") or {}).items():
            if store.now() < snap.get("next", 0):
                continue
            got = job((name, who, url), prwatch.command(url), cfg["root"], 240)
            if got is None:
                continue
            new_snap, news = prwatch.diff(url, snap, got[0], got[1])
            new_snap |= {"next": store.now() + setting(cfg, "pr_poll_s"), "items": snap.get("items")}
            with store.agent(name, who) as b:
                if (b.get("prs") or {}).pop(url, None) is not None and not new_snap.get("closed"):
                    b["prs"][url] = new_snap
            if news:
                deliver(name, who, news, sender="github", items=snap.get("items"))


def run_watchers(name: str, cfg: dict) -> None:
    """`ttp2 watch`: each output line (JSON: "text", "key", "severity") is a finding; a new one wakes the coordinator or the --to stream."""
    p = store.pdir(name) / "watchers.json"
    for wn, w in (store.read_json(p, {}) or {}).items():
        if store.now() < w["next"]:
            continue
        (err := store.pdir(name) / "watch" / f"{wn}.err").parent.mkdir(exist_ok=True)
        if (got := job((name, "watch", wn, w["cmd"]), f"{{ {w['cmd']}\n}} 2>{shlex.quote(str(err))}", cfg["root"], min(3600, max(120, w["every"])))) is None:
            continue
        found = []                                              # (key, text)
        for line in filter(str.strip, got[1].splitlines()):
            o = ((store.jsonl([line]) if line.startswith("{") else []) or [{"text": line}])[0]      # JSON, else plain text
            if o.get("text") and str(o.get("severity", "")).lower() not in ("low", "info", "debug"):
                found.append((str(o.get("key") or re.sub(r"\d+", "#", str(o["text"])))[:300], str(o["text"])[:600]))
        if got[0] and not found:
            found = [(f"exit {got[0]}", f"the check failed (exit {got[0]}) and printed nothing; its stderr: {err}")]
        seen = {k: t for k, t in w["seen"].items() if store.now() - t < 86400}
        new = [t for k, t in dict(found[:500]).items() if k not in seen]
        seen = {**{k: store.now() for k, _ in found[:500]}, **seen}
        with store.edited(p, {}) as ws:
            if ws.get(wn, {}).get("cmd") != w["cmd"]:
                continue                                        # removed or replaced while it ran
            ws[wn].update(seen=seen, ran=store.now(), code=got[0], next=store.now() + w["every"])
        if new:                                                 # to its stream while it runs; held, stopped or gone: coordinator
            st = (store.read_json(store.agent_path(name, w["to"])) or {}).get("status") if w.get("to") else None
            deliver(name, w["to"] if st in ("idle", "waiting", "running") else "coordinator", f"Watcher {wn}:\n- " + "\n- ".join(new[:20])
                    + (f"\n(and {len(new) - 20} more)" if len(new) > 20 else ""), sender=f"watch:{wn}")


def keep_warm(name: str, cfg: dict, a: dict) -> None:
    """The prompt cache lasts an hour; to write it again costs 40 times a read. So an idle Claude session gets a no-op 55 min after its last model
    call, at most 24 in a row: a turn's own call, but refused every tool and never saved. One that did not mostly read the cache ends the row."""
    who, now, end = a["name"], store.now(), a.get("warm", 0) + 3600
    if new := (key := (name, who, "warm")) not in _jobs:
        if (a["engine"] != "claude" or not a.get("started") or a.get("moved_kept") or a["status"] not in ("idle", "waiting", "done") or a.get("warms", 0) >= 24
                or a.get("ctx", 0) < 30_000 or not 20 < end - now <= 300 or (a.get("wait") or {}).get("deadline", end) < end - 20    # a turn is due
                or (store.home() / LIMIT).exists() or not budget.allow(a.get("kind", "work"), project=name)[0]):
            return
    model_cfg = route.model_cfg("claude", a.get("model"), a["role"])
    argv = engine.argv_for(a, 1, model_cfg) + ["--max-turns", "1", "--no-session-persistence", "--settings", NO_TOOLS]
    got = job(key, "echo '[keep-alive] No work is asked for. Use no tools. Answer with the one word: ok' | " + shlex.join(argv),
              a.get("cwd") or cfg["root"], 120, engine.env_for(name, who, "claude", model_cfg), **setting(cfg, "turn_limits"))
    if new and key in _jobs:
        with store.agent(name, who) as b:
            b.update(warm=now, warms=b.get("warms", 0) + 1)
    if got is None:
        return
    r = engine.parse("claude", got[1], "", got[0])
    ran, read, wrote = version(a.get("model"), a.get("bill") or {}, r["models"]), r["cache_read"], r["cache_write"]
    budget.record({"project": name, "who": who, "role": a["role"], "kind": "warm", "engine": "claude", "model": a.get("model"), "ran": ran, "ok": r["ok"],
                   "usd": round(budget.call_usd(ran, r["usage"]), 4), "in": r["in"], "out": r["out"], "cache_read": read, "cache_write": wrote})
    if read <= wrote:
        log(f"{name}/{who}: a keep-warm no-op read {read} and wrote {wrote} tokens. {r['error'][:200]}")
        with store.agent(name, who) as b:         # one that reached no model kept nothing warm
            b.update(warms=24, warm=b["warm"] if wrote else b["warm"] - 3300)


def coordinator_turn(name: str, cfg: dict, a: dict) -> None:
    events = [e for e in store.rows(store.pdir(name) / "events.jsonl") if e["id"] > a.get("cursor", 0) and e.get("to", "coordinator") == "coordinator"]
    pending = events + [{"id": None, "kind": "message", "text": m["text"], "ts": m["ts"], "sender": m["from"]} for m in a.get("inbox", [])]
    woke = [e for e in pending if e.get("wake", e["kind"] != "note")]      # the others go with the next turn
    fresh = any(e["kind"] == "user" and e["ts"] > a.get("last_end", 0) for e in woke)
    if not woke:
        return keep_warm(name, cfg, a)
    if store.now() < a.get("not_before", 0) and not fresh:   # a new word from the user ends a pause
        return
    if not (urgent := any(e["kind"] == "user" for e in woke)) and store.now() - min(e["ts"] for e in woke) < setting(cfg, "debounce_s"):
        return
    ok, why, usd = budget.allow(kind := "user" if urgent else "work", engine=a["engine"], project=name)
    if not ok:
        return cap_notice(name, why, urgent)
    lines = [report.header(name, cfg), "", "New since your last turn:"]
    for e in pending:
        label = e["kind"] + (f" #{e['chat']}" if e.get("chat") else "") + (f" from {e['sender']}" if e.get("sender") else "")
        lines.append(f"- [{store.clock(e['ts'])} {label}] {e['text']}")
    over = {e.get("who") for e in events if e["kind"] == "stream_done"}       # the next word to a stream that is done is a new order
    msgs = [{"event": e["id"], "from": e.get("sender") or (e["kind"] if e in woke else "held")}
            | ({"job": e.get("job", []), "by": (by := e.get("sender") or e.get("who")) not in over and by or "-"} if e in woke else {}) for e in events] + list(a.get("inbox", []))
    start_turn(name, cfg, "coordinator", "\n".join(lines), kind, msgs, usd)


def stream_turn(name: str, cfg: dict, a: dict) -> None:
    if not any(not m.get("quiet") and m.get("after", 0) <= store.now() for m in a.get("inbox", [])):
        return keep_warm(name, cfg, a)
    if (store.now() < a.get("not_before", 0) or a["status"] == "stopped"
            or sum(m["who"] != "coordinator" for m in machine_turns()) >= budget.load()["max_parallel"] + 4 * bool(of_user(a["inbox"]))):   # 4 extra
        return
    ok, why, usd = budget.allow(kind := "user" if any(m.get("from") == "user" for m in a["inbox"]) else a.get("kind", "work"), engine=a["engine"], project=name)
    if not ok:
        return cap_notice(name, why, kind == "user")
    parts = [] if a.get("started") else [f"You are the stream `{a['name']}` of project `{name}`. Your goal:\n{a.get('goal', '')}\n"]
    parts += [f"[{store.clock(m['ts'])} from {m['from']}] {m['text']}" for m in a["inbox"]]
    if store.side(store.woke_by(a["inbox"])) == "opus" and do.metered(cfg, a):
        parts.append("(This job is in the random half that runs without hosted models, to measure what they save. `ttp2 do` is closed for it: do its legwork yourself.)")
    room = sum(m.get("engine") == "tt" for m in machine_turns()) < bridge.turns_max()
    start_turn(name, cfg, a["name"], "\n\n".join(parts), kind, a["inbox"], usd, room and do.reader(cfg, a) or None)


def once(name: str, key: str) -> bool:
    """Is this the first time today? Then it is marked as said."""
    st = store.read_json(p := store.pdir(name) / "notices.json", {}) or {}
    key, told = (day := f"{int(budget.day_start())}:") + key, [k for k in st.get("told") or [] if k.startswith(day)]
    if new := key not in told:
        store.write_json(p, st | {"told": told + [key]})
    return new


def cap_notice(name: str, why: str, for_user: bool) -> None:
    """Say in chat, once a day per rule, that money holds turns. No model is asked."""
    rule = why.split(":")[0]
    if once(name, f"cap:{rule}:{'user' if for_user else 'work'}"):
        store.chat(name, "ttp2", "notice", f"Work is held for money: {why}. {budget.line()}.\nIt resumes by itself at the day's reset. "
                   "To raise it for a while, on any machine: `ttp2 budget raise <usd> --hours <n> --why <reason>`.")


def daily(name: str, cfg: dict) -> None:
    if (over := budget.over(name)) and once(name, "over"):
        store.event(name, "budget", f"{over}. A yardstick, not a stop: work goes on while the day's total has room; "
                    f"only in its last {budget.LAST_STRETCH:.0%} do projects under their budget go first.", wake=False)
    if not once(name, "daily") or cfg.get("created", 0) > budget.day_start():       # not on its first day
        return
    text = (f"Daily self-review is due. Follow prompts/daily.md in the tt-project2 folder: {store.lib() / 'prompts' / 'daily.md'}\n\n{report.full(name, days=1)}\n\n{report.full(name, days=7)}")
    if cfg.get("self"):       # the project that owns the harness's own source also reviews the harness
        others = [n for n in store.local() if n != name]
        notes = [f"{n}: {line}" for n in others if (f := store.pdir(n) / "review.md").exists() and f.stat().st_mtime > store.now() - 86400
                 for line in f.read_text(encoding="utf-8", errors="replace").splitlines() if "HARNESS:" in line]
        text += (f"\n\nYou also own the harness itself. Then follow {store.lib() / 'prompts' / 'daily-harness.md'}\n\n"
                 + report.full(None, days=1) + "\n\nWhat projects said about the harness in the last day:\n" + ("\n".join(notes)[-6000:] or "(nothing)"))
    store.event(name, "daily", text)


def step(name: str) -> None:
    cfg = store.read_json(store.pdir(name) / "project.json")
    if cfg:
        reap(name, cfg)
    if not cfg or cfg.get("paused"):
        return
    run_asks(name)
    for check in (run_waits, run_prs, run_watchers, stalled, daily):
        try:                              # one that fails does not keep the others from looking
            check(name, cfg)
        except (Exception, SystemExit):
            log(f"{name}: {check.__name__} failed, going on\n{traceback.format_exc()}")
    for who, a in store.agents(name).items():
        if a["role"] == "stream" and a["status"] != "stopped" and (due := [x for x in a["inbox"] if not x.get("quiet") and any(
                a.get("looked", 0) < x["ts"] + s <= store.now() for s in (900, 3600))]):        # a look after 15 min and after an hour
            with store.agent(name, who) as b:
                b["looked"] = store.now()
            if any(x["from"] == "user" and (a["status"] != "running" or x["ts"] < store.now() - 3600) or screen.pressing(name, x["text"], who) for x in due):
                store.event(name, "stream_busy", f"{len(a['inbox'])} message(s) wait for {who} ({a['status']}), the oldest over 15 min. " + busy(name, who), who=who)
        if a["status"] == "running":
            m = store.read_json(turn_dir(name) / f"{a['turn']}.json") if a.get("turn") else None
            if not m or m.get("status") != "running":      # its turn is over or gone (a crash in between): heal
                with store.agent(name, who) as b:
                    b.update(status="idle", turn=None, inbox=(m or {}).get("messages", []) * bool((m or {}).get("reader")) + b["inbox"])     # a hosted first hand's: nobody else saw them
                if a["role"] != "coordinator":
                    store.event(name, "stream_idle", f"{who}'s last turn ended while the daemon was down, so its end was not processed. Check its last report: ttp2 stream log {who}", who=who)
            continue
        (keep_warm if (name, who, "warm") in _jobs else         # a no-op runs: a turn waits the few seconds it takes
         coordinator_turn if a["role"] == "coordinator" else stream_turn)(name, cfg, a)


def late(due: float) -> str:
    return f" (due {store.clock(due)}, handled late: the daemon was down or the project paused)" if store.now() - due > 600 else ""


def came_back(beat) -> None:          # after a gap in the daemon's beat, every project's coordinator hears it once
    if beat and store.now() - beat > 600:
        _down.update({m["id"]: beat for n in store.local() for m in running_turns(n) if gone(m)})
        budget._announce(f"The ttp2 daemon on {store.host()} was down from {store.clock(beat)} to {store.clock()}: asks and waits due then come late."
                         + " The watchdog restarted it." * ((w := store.home() / "watchdog.log").exists() and w.stat().st_mtime > beat), user=False)


def run() -> None:
    home = store.home()
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)                 # tokens and secrets live here: nobody else on the machine reads them
    lock = open(home / "daemon.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("ttp2: a daemon is already running on this machine")
    subprocess.run(["sh", "-c", f"sudo -n choom -n -1000 -p {os.getpid()}"], capture_output=True, stdin=subprocess.DEVNULL)   # it mends the rest
    came_back((d := store.read_json(home / "daemon.json", {}) or {}).get("beat"))
    d.update(pid=os.getpid(), started=store.now(), beat=store.now(), lib=str(store.LIB), **bridge.start(d))
    store.write_json(home / "daemon.json", d)
    log(f"daemon up, pid {os.getpid()}, lib {store.LIB}")
    last_slow, kids = 0.0, [int(k) for k, up in parents().items() if up == str(os.getpid())]     # from before an update: no Popen waits for them
    while True:
        t0, kids = store.now(), [k for k in kids if not gone({"id": "", "pid": k})]
        for name in store.local():
            try:
                step(name)
            except (Exception, SystemExit):
                log(f"{name}: step failed, going on\n{traceback.format_exc()}")
        if t0 - last_slow > 60:
            last_slow = t0
            try:
                bridge.tune(sum(m["engine"] == "tt" for m in machine_turns()) + do.taken())
                relay.start_threads()
                d["beat"] = t0
                store.write_json(home / "daemon.json", d)
                discover.daily()
                current = (home / "lib" / "current").resolve()
                if current.exists() and current != store.LIB and (current / "bin" / "ttp2").exists() and not any(k[-1] == "warm" for k in _jobs):
                    log(f"new version at {current}: restarting into it (running turns go on)")
                    os.execv(str(current / "bin" / "ttp2"), ["ttp2", "daemon", "run"])
            except Exception:
                log(f"slow checks failed, going on\n{traceback.format_exc()}")
        time.sleep(max(0.2, TICK_S - (store.now() - t0)))
