# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ttp2: the command line for the user's chat and for the agents (inside a turn, project and caller come from the environment)."""
from __future__ import annotations

import argparse, fcntl, getpass, json, os, pwd, re, shlex, shutil, subprocess, sys, time

from . import budget, daemon, engine, hold, links, relay, report, route, screen, store

WHO = os.environ.get("TTP2_WHO", "")          # set inside a turn: "coordinator" or a stream's name
ENV_PROJECT = os.environ.get("TTP2_PROJECT", "")
ASKY = re.compile(r"\basks? #?\d|\byour (yes|no|go|ok|okay|word|call|answer|decision|approval|reply|pick)\b|\bwait\w* (on|for) you\b"
                  r"|\bif you (say so|agree)|(\b(should|shall|can|may) (i|we)\b|\bwant me to|\bok to|\bdo you want)[^.!\n]*\?", re.I)   # a decision


def die(msg: str):
    raise SystemExit(f"ttp2: {msg}")


def resolve(name: str | None) -> str:
    local = list(store.projects())
    if name or ENV_PROJECT or len(local) == 1:
        return name or ENV_PROJECT or local[0]
    die("which project? " + (", ".join(local) if local else "none yet: ttp2 new <name> --root <dir>"))


def text_arg(words: list[str]) -> str:
    text = " ".join(words).strip()
    if text in ("", "-"):
        text = sys.stdin.read().strip()
    if not text:
        die("empty message")
    return text


# ---------------------------------------------------------------- projects

def cmd_new(a):
    name = a.name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", name):
        die("a project name is letters, digits, '-', '_' or '.'")
    with store.locked(store.home() / "projects.json"):
        reg = store.projects()
        if a.host and a.host != store.host():
            reg[name] = {"host": a.host}
            store.write_json(store.home() / "projects.json", reg)
            argv = ["new", name, "--root", a.root] + (["--goal", a.goal] if a.goal else []) + (["--self"] if a.self_ else [])
            sys.exit(remote(a.host, argv))
        if (store.pdir(name) / "project.json").exists():
            die(f"{name} exists already")
        root = os.path.abspath(os.path.expanduser(a.root))
        if not os.path.isdir(root):
            die(f"no such folder: {root}")
        reg[name] = {"root": root}
        store.write_json(store.home() / "projects.json", reg)
    d = store.pdir(name)
    store.write_json(d / "project.json", {"name": name, "root": root, "created": store.now(), "links": {}, **({"self": True} if a.self_ else {})})
    (d / "CHARTER.md").write_text((store.LIB / "prompts" / "CHARTER.template.md").read_text().replace("{name}", name).replace(
        "{goal}", a.goal or "(the user has not said yet: ask in chat)"))
    store.write_json(store.agent_path(name, "coordinator"), {
        "name": "coordinator", "role": "coordinator", **route.load()["roles"]["coordinator"], "cwd": root, "session": engine.new_session(),
        "started": False, "status": "idle", "inbox": [], "cursor": 0, "created": store.now(), "turns": 0, "usd": 0})
    if a.goal:
        store.chat(name, "user", "say", a.goal)
        store.event(name, "user", f"New project. The user's goal: {a.goal}\nRead {d / 'CHARTER.md'}, plan, "
                    "start the streams it needs and say in chat what you started.", urgent=True)
    print(f"created {name} at {root} on {store.host()}. Charter: {d / 'CHARTER.md'}\n"
          f"talk to it: ttp2 say {name} \"...\"   hear it: ttp2 listen {name} --once")


def cmd_connect(a):
    """Reach a project that already runs on another machine from this one."""
    if remote(a.host, ["status", a.name]) != 0:
        die(f"no project {a.name} answered on {a.host}")
    with store.locked(store.home() / "projects.json"):
        reg = store.projects()
        reg[a.name] = {"host": a.host}
        store.write_json(store.home() / "projects.json", reg)
    print(f"{a.name} on {a.host} is now reachable from here: ttp2 say {a.name} \"...\"")


def cmd_ls(a):
    for name, e in sorted(store.projects().items()):
        if e.get("host") and e["host"] != store.host():
            print(f"{name}: on {e['host']}")
            continue
        cfg = store.read_json(store.pdir(name) / "project.json", {}) or {}
        ag = store.agents(name)
        run = [w for w, x in ag.items() if x["status"] == "running"]
        print(f"{name}: {cfg.get('root')}{' [paused]' if cfg.get('paused') else ''}, {len(ag) - 1} streams, " f"running: {', '.join(run) or 'nothing'}")
    print(budget.line())


def cmd_pause(a):
    name = resolve(a.project)
    with store.locked(store.pdir(name) / "project.json"):
        cfg = store.project(name)
        cfg["paused"] = a.cmd == "pause"
        store.write_json(store.pdir(name) / "project.json", cfg)
    print(f"{name}: {'paused: no new turns start; running ones finish' if cfg['paused'] else 'resumed'}")


# ---------------------------------------------------------------- chat

def cmd_say(a):
    words = list(a.words)
    name = resolve(ENV_PROJECT or (words.pop(0) if words and words[0] in store.projects() else None))
    cfg = store.project(name)
    text = text_arg(words)
    if WHO:                                             # an agent speaks to the user
        head, sep, draft = text.partition("POST to ")
        (head,), opens = links.for_chat(cfg, head), daemon.open_asks(name)   # a draft for other people stays as written
        text = head + sep + draft                       # a decision put to the user carries its whole ask
        flat = lambda s: " ".join(re.sub(r"(?m)^> ?", "", s).split()).lower()
        m, said = ASKY.search(text.split("POST to ")[0]), flat(text.split("POST to ")[0])     # a draft for other people is theirs
        nums = {int(n) for span in re.findall(r"asks? #?\d+(?:(?:\s*,\s*|\s+(?:and|or)\s+)#?\d+)*", said) for n in re.findall(r"\d+", span)}
        qs = [q for q in opens if q["id"] in nums or (len((lab := flat(q["text"].split(":")[0])).split()) <= 3 and lab in said)]
        if m and not qs and not nums:                   # the agent's own open asks; the coordinator's word may be about any
            qs = [q for q in opens if WHO in (q["who"], "coordinator")]
        if (miss := [q for q in qs if flat(q["text"]) not in said or flat(q["default"]) not in said]) or (m and not qs and not nums):
            die(f"not sent: it puts a decision to the user ({m.group(0) if m else 'an open ask'!r}). If it is about an open ask, include it word "
                "for word:\n" + "".join(f"Ask #{q['id']}: {q['text']}\nMy recommendation: {q['default']}\n" for q in miss)
                + "If it is a new decision that could hurt people or that the user kept for themselves: ttp2 ask \"<question, with its options>\" "
                "--default \"<what you will do>\" --harm or --gate \"<their words>\". Otherwise decide yourself and say what you decided.")
        row = store.chat(name, WHO, "say", text)
        if draft:                                       # a record only: is the post needed?
            screen.measure(name, "post", WHO, draft, screen.POST)
        print(f"sent to chat as #{row['id']}")
        return
    row = store.chat(name, "user", "say", text, **({"ask": a.ask} if a.ask else {}))
    if a.ask:
        if not (q := daemon.close_ask(name, a.ask, "answered", text)):
            die(f"ask #{a.ask} is not open (ttp2 asks {name})")
        daemon.deliver(name, q["who"], f"The user answered ask #{a.ask}: {text}", sender="user")
        print(f"answer to ask #{a.ask} sent to {q['who']}")
    elif a.to:
        daemon.deliver(name, a.to, text, sender="user")
        print(f"sent to {a.to} (#{row['id']}). {daemon.busy(name, a.to)}".strip())
    else:
        store.event(name, "user", text, urgent=True, chat=row["id"])
        print(f"sent (#{row['id']}); the coordinator answers in the chat")


def cmd_note(a):
    """A word from one project's agent to another project's coordinator on this machine."""
    if not WHO:
        die("note is for agents. To talk to a project: ttp2 say <project> \"...\"")
    if a.project == ENV_PROJECT or not (store.pdir(a.project) / "project.json").exists():
        die(f"no other project {a.project!r} on this machine (ttp2 ls). For one that runs elsewhere, write it in "
            "chat as \"For <name>: ...\" and the user's side passes it on.")
    text, sender = f"{text_arg(a.words)}\n(answer with: ttp2 note {ENV_PROJECT} \"...\")", f"{ENV_PROJECT}/{WHO}"
    cursor = (store.read_json(store.agent_path(a.project, "coordinator")) or {}).get("cursor", 0)
    queued = [e["text"] for e in store.rows(store.pdir(a.project) / "events.jsonl") if e["id"] > cursor and e["kind"] == "note"]
    wake, why = (True, "--wake") if a.wake else screen.must_act(a.project, text, sender, "coordinator", queued)
    if wake is not None:
        store.event(a.project, "note", text, sender=sender, wake=wake, screen=why)
    print(f"for {a.project}'s coordinator: " + ("woken now" if wake else "goes with its next turn" if wake is not None else "not sent again") + f" ({why})")


def cmd_ask(a):
    if not WHO:
        die("ask is for agents. To talk to a project: ttp2 say <project> \"...\"")
    name = resolve(None)
    cfg = store.project(name)
    text, default = text_arg(a.words), a.default
    if not (a.harm or a.gate):       # the user decides only what could hurt people, or what they kept for themselves
        if WHO == "coordinator":
            die("not asked: nothing here can hurt people and the user set no gate on it (--gate \"<their words>\"), so decide yourself, "
                "act, and say in chat what you decided and why")
        daemon.deliver(name, "coordinator", f"{WHO} asks you to decide (the user decides only what could hurt people, or what they gated): "
                       f"{text}\nIts recommendation: {default}\nDecide and tell it: ttp2 stream tell {WHO} \"...\"", sender=WHO)
        print("sent to the coordinator to decide; go on with other work, its answer comes as a message")
        return
    text, default = links.for_chat(cfg, text, default)
    with store.locked(daemon.asks_path(name)):
        asks = store.read_json(daemon.asks_path(name), []) or []
        q = {"id": max([x["id"] for x in asks], default=0) + 1, "ts": store.now(), "who": WHO, "text": text,
             "default": default, "harm": bool(a.harm), "gate": a.gate, "status": "open", "posted": store.now()}
        asks.append(q)
        store.write_json(daemon.asks_path(name), asks)
    screen.measure(name, "ask", WHO, f"{text}\nRecommended: {default}", screen.HARM, ask=q["id"])
    rule = "This one waits for you: " + ("acting without your word could hurt someone." if a.harm else f"you kept it for yourself: {a.gate}")
    store.chat(name, WHO, "ask", f"Ask #{q['id']}: {text}\nMy recommendation: {default}\n{rule}\n"
               f"To answer: ttp2 say {name} --ask {q['id']} \"...\"", ask=q["id"])
    print(f"ask #{q['id']} is in the chat. It stays open until the user answers; work on other things.")

def cmd_asks(a):
    for q in store.read_json(daemon.asks_path(resolve(a.project)), []) or []:
        if q["status"] == "open" or a.all:
            print(f"#{q['id']} [{q['status']}] from {q['who']}, {store.fmt_age(store.now() - q['ts'])} ago: {q['text']}\n"
                  f"   recommendation: {q['default']}" + (f"\n   answer: {q.get('answer')}" if q.get("answer") else ""))


def fmt_chat(r: dict) -> str:
    return f"[#{r['id']} {store.clock(r['ts'])} {r['from']}{'' if r['kind'] == 'say' else ' ' + r['kind']}] {r['text']}"


def cmd_listen(a):
    name = resolve(a.project)
    store.project(name)
    cur_p = store.pdir(name) / f"listen{'.' + re.sub(r'[^A-Za-z0-9_-]', '_', a.chat) if a.chat else ''}.cursor"
    after = a.after if a.after is not None else int(store.read_json(cur_p, 0) or 0)
    beat = (store.read_json(store.home() / "daemon.json", {}) or {}).get("beat", 0)
    if store.now() - beat > 300:
        print(f"ttp2: warning: the daemon on {store.host()} last ran {store.fmt_age(store.now() - beat)} ago (ttp2 status)", file=sys.stderr)
    t0 = store.now()
    while True:
        new = [r for r in store.rows(store.pdir(name) / "chat.jsonl") if r["id"] > after and r["from"] != "user"]
        for r in new:
            print(fmt_chat(r), flush=True)
            after = r["id"]
        if new:
            store.write_json(cur_p, after)
            if a.once:
                return
        if a.timeout and store.now() - t0 > a.timeout:
            return
        time.sleep(1.0)


def cmd_chatlog(a):
    for r in store.rows(store.pdir(resolve(a.project)) / "chat.jsonl")[-a.n:]:
        print(fmt_chat(r))


# ---------------------------------------------------------------- streams

def cmd_stream(a):
    if WHO and not a.ordered and "fable" in (a.model or a.op == "new" and not a.engine and route.pick(a.klass)[0]["model"] or "").lower():
        die("a stream runs on Fable only on the user's order: give it with --ordered \"<the user's words, chat #>\"")
    name = resolve(a.project)
    cfg = store.project(name)
    sender = WHO or "user"
    if a.op == "ls":
        print(report.header(name, cfg))
    elif a.op == "new":
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,40}", a.name) or a.name == "coordinator":
            die("a stream name is lowercase letters, digits, '-', '_' or '.'")
        if store.agent_path(name, a.name).exists():
            die(f"stream {a.name} exists: ttp2 stream tell {a.name} \"...\"")
        spec, why = route.pick(a.klass)
        if a.engine or a.model:
            spec = {"engine": a.engine or spec["engine"], "model": a.model or "", "effort": ""}
        for k in ("engine", "model", "effort"):
            if getattr(a, k):
                spec[k], why = getattr(a, k), "set by hand"
        route.model_cfg(spec["engine"], spec["model"])          # refuses a reserved model
        cwd = os.path.abspath(os.path.expanduser(a.cwd)) if a.cwd else cfg["root"]
        if a.worktree:
            cwd = str(store.home() / "wt" / name / a.name)
            r = subprocess.run(["git", "-C", cfg["root"], "worktree", "add", "-b", a.branch or f"ttp2/{a.name}", cwd] + ([a.base] if a.base else []),
                               capture_output=True, text=True)
            if r.returncode != 0:
                die(f"git worktree failed: {r.stderr.strip()[-300:]}")
        store.write_json(store.agent_path(name, a.name), {"name": a.name, "role": "stream", "goal": text_arg(a.goal), "kind": a.kind or "work", **spec,
            "class": a.klass, "cwd": cwd, "session": engine.new_session(), "started": False, "status": "idle", "created": store.now(),
            "inbox": [{"ts": store.now(), "from": sender, "text": "Begin."}], "turns": 0, "usd": 0, "prs": {}, "ordered": a.ordered})
        print(f"stream {a.name} started on {spec['engine']}:{spec.get('model')}:{spec.get('effort')} ({why}), in {cwd}")
    elif a.op == "tell":
        s, text = store.read_json(store.agent_path(name, a.name)) or {}, text_arg(a.goal)
        wake, why = (True, "--wake" if a.wake else f"it is {s.get('status')}, no wake of its own") if a.wake or s.get("status") != "waiting" else \
            screen.must_act(name, text, sender, "stream", [m["text"] for m in s.get("inbox", [])])
        if wake is not None:
            daemon.deliver(name, a.name, text, sender=sender, quiet=not wake)
        print(f"for {a.name}: " + ("it reads it at its next own wake, not woken for it" if wake is False else "not sent again" if wake is None
                                   else daemon.busy(name, a.name) or "it reads it at the start of its next turn") + f" ({why})")
    elif a.op == "log":
        metas = sorted((m for p in daemon.turn_dir(name).glob(f"*-{a.name}.json") if (m := store.read_json(p))), key=lambda m: m["started"])
        for m in metas[-a.n:]:
            print(f"--- {store.clock(m['started'])} {m['status']} ${m.get('usd', 0):.2f} {m.get('error') or ''}\n{m.get('result', '')}\n")
    elif a.op in ("stop", "resume"):
        with store.agent(name, a.name) as ag:
            if a.op == "stop":
                ag.update(status="stopped", wait=None)
            elif ag["status"] == "stopped":
                ag["status"] = "idle"
        for m in [m for m in daemon.running_turns(name) if a.op == "stop" and m["who"] == a.name]:
            (daemon.turn_dir(name) / f"{m['id']}.stop").touch()      # the daemon reads it: stopped, not failed
            daemon.kill_turn(m)
        print(f"{a.name}: {a.op} done")
    elif a.op == "set":
        with store.agent(name, a.name) as ag:
            route.model_cfg(a.engine or ag["engine"], a.model or ag.get("model"))
            ag.update({k: getattr(a, k) for k in ("engine", "model", "effort", "ordered", "kind") if getattr(a, k)})
            if a.engine or a.model:
                engine.hand_over(ag, {})
        print(f"{a.name}: now {ag['engine']}:{ag.get('model')}:{ag.get('effort')}, kind {ag.get('kind', 'work')}")


def cmd_keep(a):
    """A job that outlives the turn that starts it (all else a turn started ends with it): its own capped scope, output in a log."""
    (argv, unit), log = store.scoped(["/bin/sh", "-c", a.command], ("keep", ENV_PROJECT, WHO or "user", time.time_ns()), **store.LIMITS), a.log
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=open(log, "ab"), stderr=subprocess.STDOUT, start_new_session=True)
    while argv[0] == "systemd-run" and p.poll() is None and unit not in open(f"/proc/{p.pid}/cgroup").read():
        time.sleep(0.05)                                    # kept once it is in its own scope: before, it would end with this turn
    if p.poll():
        die(f"keep failed: exit {p.returncode}" + f", see {log}" * (log != "/dev/null"))
    print(f"kept: pid {p.pid}, output in {log}. Stop it: kill {p.pid}, or systemctl --user stop {unit}.scope")


def cmd_cron(a):
    """A project's scheduled job (crontab: ttp2 cron <name> "<command>"): its own scope, capped like a turn, in ttp2cron.slice so cron
    can never fill the turns' slice. What it leaves running (a detached watcher) stays in that scope, under its cap."""
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")      # cron sets none; systemd-run finds the user's bus by it
    sys.exit(subprocess.run(store.scoped(["/bin/sh", "-c", a.command], (a.name, time.time_ns()), **store.LIMITS, slice="cron")[0]).returncode)


def cmd_wait(a):
    if not WHO:
        die("wait is for agents")
    name, note = resolve(None), a.note or a.when
    if not note or (a.when and not a.cmd):
        die("say what you wait for: --note \"<what>\", or --cmd \"<command that prints the state>\" --when \"<what its output must show>\"")
    if a.when and not screen.judges():
        die("--when needs a judge, and this machine has none (ttp2 secret set jev, or a TT Cloud key): use --cmd with a check that exits 0")
    minutes = a.minutes if a.minutes else (240 if a.when else 60 if a.cmd else None)
    if not minutes or minutes > 24 * 60:
        die("give --minutes (at most 1440). With --cmd it is the time limit, default 60 (240 with --when)")
    with store.agent(name, WHO) as ag:
        ag["wait"] = {"cmd": a.cmd, "every": max(30, a.every), "next": 0, "deadline": store.now() + minutes * 60, "note": note} | ({"when": a.when} if a.when else {})
    print(f"set. End your turn now with 'STATE: waiting - {note}'. You are woken "
          + (f"when the output of `{a.cmd}` shows that {a.when}, or that it broke (read by a judge every {max(30, a.every)} s when it "
             f"changed), or after {minutes:g} min." if a.when else
             f"when `{a.cmd}` exits 0 (checked every {max(30, a.every)} s), or after {minutes:g} min." if a.cmd else f"in {minutes:g} min."))


def cmd_watch(a):
    """Checks the daemon runs on a period with no model; a new line one prints wakes the coordinator, or the stream --to."""
    p = store.pdir(name := resolve(a.project)) / "watchers.json"
    with store.locked(p):
        ws = store.read_json(p, {}) or {}
        if a.op == "add":
            m, words = re.fullmatch(r"([1-9]\d*)([mhd])", a.every or ""), a.command[a.command[:1] == ["--"]:]
            cmd = words[0] if len(words) == 1 else shlex.join(words)      # one shell line, or words to quote
            if not (m and cmd and re.fullmatch(r"[\w.-]+", a.name or "")) or a.to and a.to not in store.agents(name):
                die("usage: ttp2 watch add <name> --every <n>m|h|d [--to <stream>] -- <shell command>")
            ws[a.name] = {"cmd": cmd, "every": int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]], "next": 0, "seen": {}, "to": a.to}
        elif a.op == "rm" and ws.pop(a.name, None) is None:
            die(f"no watcher named {a.name}")
        store.write_json(p, ws)
    print("\n".join(f"{n}: every {w['every'] // 60} min, to {w.get('to') or 'coordinator'}, " + (f"last ran {store.clock(w['ran'])}, "
                     f"exit {w['code']}" if w.get("ran") else "not run yet") + f": {w['cmd']}" for n, w in sorted(ws.items())) or "no watchers")


def cmd_pr(a):
    name = resolve(a.project)
    who = a.who or WHO or die("which stream? --who")
    with store.agent(name, who) as ag:
        prs = ag.setdefault("prs", {})
        prs.setdefault(a.url, {}) if a.op == "watch" else prs.pop(a.url, None)
    print(f"{who} {'now watches' if a.op == 'watch' else 'stopped watching'} {a.url}"
          + (": new comments, check results and merges arrive as messages" if a.op == "watch" else ""))


def cmd_item(a):
    name = resolve(a.project)
    path = store.pdir(name) / "items.jsonl"
    if a.op == "add":
        print(f"item #{store.append(path, {'ts': store.now(), 'op': 'add', 'text': text_arg(a.words), 'who': a.who or WHO or 'user'})['id']} added")
    elif a.op in ("done", "drop", "reopen"):
        iid = int(a.words[0]) if a.words and a.words[0].isdigit() else die("which item? give its number")
        if not (it := report.items(name).get(iid)) or a.op == "reopen" and not (it["done"] or it["dropped"]):
            die(f"no item #{iid}" + (" that is done or dropped" if it else ""))
        if not (ev := a.evidence or a.op == "reopen" and " ".join(a.words[1:])):
            die("--evidence: the link or commit that shows it (for drop: why); reopen <n> \"<why>\"")
        store.append(path, {"ts": store.now(), "op": a.op, "item": iid, "evidence": ev, "who": a.op == "reopen" and a.who or WHO or "user"})
        if a.op == "done" and WHO and not it["done"]:
            screen.measure(name, "done", WHO, f"Item: {it['text']}\nEvidence: {ev}", screen.DONE, item=iid)
        print(f"item #{iid} {a.op}")
    else:
        for it in report.items(name).values():
            if a.all or (not it["done"] and not it["dropped"]):
                st = "done" if it["done"] else "dropped" if it["dropped"] else "open"
                print(f"#{it['id']} [{st}] {it['who']}, {store.fmt_age(store.now() - it['added'])}: {it['text']}"
                      + (f" -> {it['evidence']}" if it["evidence"] else ""))


# ---------------------------------------------------------------- status, money, models

def cmd_status(a):
    names = [a.project] if a.project else ([ENV_PROJECT] if ENV_PROJECT else store.local())
    for n in names:
        print(report.header(n, store.project(n)), "\n")
    d = store.read_json(store.home() / "daemon.json", {}) or {}
    age = store.now() - d.get("beat", 0)
    print(f"daemon: pid {d.get('pid')}, lib {os.path.basename(d.get('lib') or '')}, last beat {store.fmt_age(age)} ago"
          + ("" if age < 300 else "  <- not running?") if d.get("beat") else "daemon: not running (ttp2 daemon install)")


def cmd_report(a):
    print(report.full(a.project or (ENV_PROJECT or None), a.days))


def cmd_budget(a):
    if a.op == "share":
        print(budget.set_share(*a.args))
    elif a.op in ("set", "raise"):
        print(budget.set_base(float(a.args[0])) if a.op == "set" else budget.raise_cap(float(a.args[0]), a.hours, a.why))
    else:
        print(budget.line())
        cfg = budget.load()
        print(f"base cap ${cfg['daily_usd']:.0f} a day for all projects on every machine, day starts {cfg['day_start']} {cfg['tz']}; "
              f"benchmarks at most {cfg['share']['bench']:.0%}, harness self-work {cfg['share']['self']:.0%}; "
              f"background work stops at {cfg['work_stop']:.0%} so the user's own messages still get answers; project budgets (a yardstick, "
              f"not a stop; in the last {budget.LAST_STRETCH:.0%} before work stops, projects under theirs go first): "
              + (", ".join(f"{k} {v:.0%}" for k, v in sorted(cfg["projects"].items())) or "none"))


def cmd_route(a):
    cfg = route.load()
    for k in [a.klass] if a.klass else cfg["classes"]:
        spec, why = route.pick(k)
        print(f"{k}: {spec['engine']}:{spec.get('model')}:{spec.get('effort')} ({why})")
    print("".join(f"reserved, never used by ttp2: {m} ({why})\n" for m, why in route.reserved(cfg).items()), end="")
    for k, rows in ({} if a.klass else cfg["bench"]).items():
        for r in rows:
            print(f"  bench {k} {r['engine']}:{r['model']}:{r.get('effort') or '-'} on {r['set']}: {r['pass']}/{r['n']} "
                  f"{'valid' if r.get('valid') else 'NOT VALID'} ({r.get('why')})")


def cmd_bench(a):
    if not 0 <= a.passed <= a.n:
        die("--pass must be between 0 and --n")
    route.model_cfg(a.engine, a.model)                                   # never benchmark a reserved model
    r, why = route.record(a.klass, {"engine": a.engine, "model": a.model, "effort": a.effort or "", "pass": a.passed, "n": a.n, "set": a.set,
                                    "origin": a.origin, "reference_pass": a.reference_pass, "ts": store.now(), "notes": a.notes or "", "secs": a.secs})
    print(f"recorded {a.engine}:{a.model} {a.passed}/{a.n} on {a.set} for class {a.klass}: "
          f"{'valid' if r['valid'] else 'NOT VALID, it is not used for routing'} ({why})")


def cmd_hold(a):
    """Machines nobody of ours touches: lent out, reserved or someone else's."""
    with store.locked(hold.path()):
        h = store.read_json(hold.path(), {}) or {}
        if a.op == "add":
            if not a.names or not a.why:
                die('usage: ttp2 hold add <every name the machine goes by>... --why "<who has it, until when>"')
            if WHO and not a.user and any(h.get(n.lower(), {}).get("by", ENV_PROJECT) != ENV_PROJECT for n in a.names):
                die("that machine is already on someone else's hold; it stays theirs")
            for n in a.names:
                h[n.lower()] = {"why": a.why.rstrip("."), "since": store.now(), "by": ENV_PROJECT if WHO and not a.user else "user", "for": a.for_}
        elif a.op == "rm":         # the user's hold the user lifts; a project's, that project or the one it lent the machine to
            if WHO and (no := [v["by"] for n in a.names if (v := h.get(n.lower())) and ENV_PROJECT not in (v["by"], v.get("for"))]):
                die(f"only {'the user' if no[0] == 'user' else no[0]} takes that machine off hold")
            for n in a.names:
                h.pop(n.lower(), None)
        if a.op != "ls":
            store.write_json(hold.path(), h)
    for n, v in sorted(h.items()):
        print(f"{n}: {v['why']} (since {store.clock(v['since'], '%m-%d')}, by {v['by']}{', for ' + v['for'] if v.get('for') else ''})")
    if not h:
        print("no machine is on hold")


def cmd_lock(a):
    """Hold a named resource (a box, a device) while a command runs; others wait their turn."""
    (d := store.home() / "locks").mkdir(parents=True, exist_ok=True)
    with open(d / re.sub(r"[^A-Za-z0-9_.-]", "_", a.resource), "a+") as f:
        if not (a.command or a.probe):
            die("usage: ttp2 lock <resource> -- <command>   |   ttp2 lock --probe <resource>")
        t0 = store.now()
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                f.seek(0)
                if a.probe:
                    print(f"held by {f.read().strip()[-200:]}")
                    sys.exit(75)
                if store.now() - t0 > a.wait:
                    die(f"{a.resource} is still held after {a.wait} s by: {f.read().strip()[-200:]}")
                time.sleep(2)
        if a.probe:
            return print("free")
        f.seek(0)
        f.truncate()
        f.write(f"{ENV_PROJECT}/{WHO or 'user'} since {store.clock()}: {shlex.join(a.command)[:150]}\n")
        f.flush()
        sys.exit(subprocess.call(a.command))


def cmd_secret(a):
    """Secrets are typed in by the user and handed to commands by name; they never pass through chat."""
    p = store.home() / "secrets.json"
    have = store.read_json(p, {}) or {}
    if a.op == "ls":
        print("\n".join(sorted(have)) or "(none)")
    elif a.op == "set":
        if WHO or not sys.stdin.isatty() or len(a.rest) != 1:
            die("usage, by the user at a terminal: ttp2 secret set <name>   (it asks for the value, hidden)")
        with store.locked(p):
            have = store.read_json(p, {}) or {}
            have[a.rest[0]] = getpass.getpass(f"{a.rest[0]}: ").strip()
            tmp = f"{p}.{os.getpid()}"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write(json.dumps(have))
            os.replace(tmp, p)
        print(f"stored {a.rest[0]} on {store.host()}")
    else:
        pairs, cmd = (a.rest[:a.rest.index("--")], a.rest[a.rest.index("--") + 1:]) if "--" in a.rest else ([], [])
        if not pairs or not cmd or not all("=" in x for x in pairs):
            die("usage: ttp2 secret run <name>=<ENV_VAR> [...] -- <command>")
        env = dict(os.environ)
        for x in pairs:
            name, var = x.split("=", 1)
            if name not in have:
                die(f"no secret named {name} on {store.host()}: the user runs `ttp2 secret set {name}` there")
            env[var] = have[name]
        sys.exit(subprocess.call(cmd, env=env))


def cmd_push(a):
    """git push that also works on a machine with no GitHub login (the workstation pushes for it)."""
    def git(*args):
        return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()
    top, branch = git("rev-parse", "--show-toplevel"), a.branch or git("symbolic-ref", "--short", "-q", "HEAD")
    url = git("remote", "get-url", "--push", a.remote)
    if not top or not url or not branch:
        die(f"not on a branch in a git checkout with a remote named {a.remote}")
    force = ["--force-with-lease"] if a.force else []
    if relay.logged_in(hold.real("gh")) or not url.startswith(("https://github.com/", "git@github.com:")):
        sys.exit(subprocess.call(["git", "push", a.remote, branch, *force]))
    seen = git("rev-parse", "--verify", "-q", f"refs/remotes/{a.remote}/{branch}")   # what a forced push may replace
    # remote branches this one builds on: the workstation takes their history from GitHub, not from here
    merged = git("for-each-ref", "--merged", branch, "--sort=-committerdate", "--count=4",
                 "--format=%(refname:lstrip=3)", f"refs/remotes/{a.remote}").split()
    code, out, err = relay.request("push", {"path": top, "branch": branch, "url": url, "force": a.force, "expect": seen,
                                            "bases": [b for b in merged if b not in ("HEAD", branch)][:3]}, wait_s=900)
    if code == 75 and "no GitHub relay answered" in err:
        err = (f"ttp2: the workstation has not finished this push in 15 min. It may still be working on it (the first "
               f"push of a big repository copies its history once) or be asleep. Do not push again yet. Check with "
               f"`git ls-remote {a.remote} refs/heads/{branch}`, e.g. ttp2 wait --minutes 20 --note 'push of {branch}'\n")
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(code)


# ---------------------------------------------------------------- install, daemon, remote

def remote(host: str, argv: list[str]) -> int:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30",
           "-o", "ServerAliveCountMax=4", host, "$HOME/.tt-project2/bin/ttp2 " + shlex.join(argv)]
    if argv[0] != "listen":
        return subprocess.call(cmd)
    # A listener waits for hours, so a dropped connection must not end it. Its place is kept on the
    # far side, so it goes on from where it was.
    wait = 5
    while (r := subprocess.call(cmd)) == 255:
        print(f"ttp2: lost the connection to {host}; trying again in {wait} s", file=sys.stderr, flush=True)
        time.sleep(wait)
        wait = min(wait * 2, 300)
    return r


def cmd_install(a):
    if a.host:
        if subprocess.call(["rsync", "-a", "--delete", "--exclude", "__pycache__", "--exclude", ".pytest_cache",
                            f"{store.LIB}/", f"{a.host}:.tt-project2-incoming/"]) != 0:
            die(f"copy to {a.host} failed")
        sys.exit(subprocess.call(["ssh", a.host, "python3 $HOME/.tt-project2-incoming/bin/ttp2 install"]))
    home = store.home()
    if (home / "lib").resolve() in store.LIB.resolve().parents:
        die("this is the installed copy, so installing it changes nothing. Run the source's own " "script: <source>/plugins/tt-project2/bin/ttp2 install")
    version = (store.LIB / "VERSION").read_text().strip()
    dest = home / "lib" / f"{version}-{int(store.now())}"
    shutil.copytree(store.LIB, dest, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "tests"))
    cur = home / "lib" / "current"
    os.symlink(dest, tmp := home / "lib" / f".current.{os.getpid()}")
    os.replace(tmp, cur)
    (home / "bin").mkdir(exist_ok=True)
    wrapper = home / "bin" / "ttp2"
    wrapper.write_text(f'#!/bin/sh\nexec python3 "{cur}/bin/ttp2" "$@"\n')
    wrapper.chmod(0o755)
    os.makedirs(local := os.path.expanduser("~/.local/bin"), exist_ok=True)
    link = os.path.join(local, "ttp2")
    if os.path.islink(link) or not os.path.exists(link):
        if os.path.islink(link):
            os.unlink(link)
        os.symlink(wrapper, link)
    os.chmod(home, 0o700)                 # tokens and secrets live here
    for old in sorted((p for p in (home / "lib").glob("[0-9]*") if p != dest), key=lambda p: p.stat().st_mtime)[:-2]:
        shutil.rmtree(old, ignore_errors=True)
    if not budget.path().exists():
        store.write_json(budget.path(), {"daily_usd": budget.DEFAULT["daily_usd"]})
    subprocess.call([sys.executable, str(dest / "hooks" / "keep_listening.py"), "install", str(cur)])     # the user's chats keep listening
    print(f"ttp2 {version} installed on {store.host()} at {dest}. {budget.line()}\n"
          "next: ttp2 daemon install   (a running daemon moves to the new version by itself within a minute)")


def cmd_daemon(a):
    home = store.home()
    if a.op == "run":
        daemon.run()
    else:
        exe, path = home / "bin" / "ttp2", store.tool_path(ours=False)
        if not exe.exists():
            die("run `ttp2 install` first")
        if sys.platform == "darwin":
            plist = os.path.expanduser("~/Library/LaunchAgents/com.tenstorrent.ttp2.plist")
            with open(plist, "w") as f:
                f.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.tenstorrent.ttp2</string>
<key>ProgramArguments</key><array><string>{exe}</string><string>daemon</string><string>run</string></array>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>{path}</string></dict>
<key>KeepAlive</key><true/><key>RunAtLoad</key><true/>
<key>StandardErrorPath</key><string>{home}/daemon.err</string>
<key>StandardOutPath</key><string>{home}/daemon.err</string>
</dict></plist>
""")
            subprocess.call(["launchctl", "bootout", f"gui/{os.getuid()}", plist], stderr=subprocess.DEVNULL)
            r = subprocess.call(["launchctl", "bootstrap", f"gui/{os.getuid()}", plist])
        else:
            unit = os.path.expanduser("~/.config/systemd/user/ttp2.service")
            os.makedirs(os.path.dirname(unit), exist_ok=True)
            open(unit, "w").write(f"[Unit]\nDescription=tt-project2 daemon\nStartLimitIntervalSec=0\n\n[Service]\nExecStart={exe} daemon run\n"
                                  f"Environment=PATH={path}\nRestart=always\nRestartSec=5\nKillMode=mixed\nOOMPolicy=continue\n"
                                  "TasksMax=4096\nMemoryMax=40%\n\n[Install]\nWantedBy=default.target\n")
            [open(os.path.join(os.path.dirname(unit), f"{sl}.slice"), "w").write("[Slice]\nTasksMax=8192\nMemoryMax=50%\n")
             for sl in ("ttp2", "ttp2coord", "ttp2cron")]           # streams together, coordinators together: streams at their caps leave coordinators room
            subprocess.call(["systemctl", "--user", "daemon-reload"])
            r = subprocess.call(["systemctl", "--user", "enable", "--now", "ttp2.service"])
            me, sh = pwd.getpwuid(os.getuid()).pw_name, str(store.LIB / "ttp2" / "watchdog.sh")   # root's timer, outside the user's manager
            ok = shutil.which("sudo") and not subprocess.run(["sudo", "-n", "sh", sh, "install", me, str(os.getuid()), home], capture_output=True).returncode
            print(f"watchdog: ttp2-watchdog-{me}.timer" if ok else "watchdog not installed, it needs root once: `sudo -v`, then `ttp2 daemon install` again")
        print("daemon installed: it starts at login and restarts if it ever exits" if r == 0 else "daemon install failed")


def forward_if_remote(argv: list[str]) -> None:
    """A command about a project that lives on another machine runs there, with the same words."""
    if WHO or not argv or argv[0] in ("new", "connect", "ls", "install", "daemon", "gh-spool", "budget", "lock", "keep", "cron", "hold", "push", "secret"):
        return
    reg = store.projects()
    for word in argv[1:4]:
        e = reg.get(word)
        if e and e.get("host") and e["host"] != store.host():
            sys.exit(remote(e["host"], argv))


def options_first(sub, argv: list[str]) -> list[str]:
    """`ttp2 say p --ask 3 yes do it` and `ttp2 say p yes do it --ask 3` must both work, and a message may start with a dash: options go first."""
    s = sub.choices.get(argv[0]) if argv else None
    if s is None or argv[0] in ("lock", "secret"):       # these pass the rest on as a command, untouched
        return argv
    known, opts, words, rest = s._option_string_actions, [], [], argv[1:]
    while rest:
        t = rest.pop(0)
        act = known.get(t.split("=", 1)[0]) if t.startswith("-") else None
        if t == "--":
            words += rest
            break
        if act is None:
            words.append(t)
            continue
        opts.append(t)
        if act.nargs != 0 and "=" not in t and rest:
            opts.append(rest.pop(0))
    return [argv[0]] + opts + (["--"] + words if words else [])


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not WHO and daemon.inside_turn():
        die("this runs inside an agent's turn but without its identity (TTP2_WHO was removed). Refused: the user's commands are the user's.")
    forward_if_remote(argv)
    p = argparse.ArgumentParser(prog="ttp2", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.set_defaults(fn=fn)
        return s
    s = add("new", cmd_new, "create a project")
    s.add_argument("name"); s.add_argument("--root", required=True); s.add_argument("--goal"); s.add_argument("--host")
    s.add_argument("--self", dest="self_", action="store_true", help="root is tt-project2's own source: this project reviews and improves the harness daily")
    s = add("connect", cmd_connect, "reach a project that runs on another machine"); s.add_argument("name"); s.add_argument("--host", required=True)
    add("ls", cmd_ls, "projects on this machine")
    for c in ("pause", "resume"):
        s = add(c, cmd_pause, f"{c} a project"); s.add_argument("project", nargs="?")
    s = add("say", cmd_say, "user: talk to a project. agent: write to the chat")
    s.add_argument("words", nargs="*"); s.add_argument("--ask", type=int, help="this answers that ask")
    s.add_argument("--to", help="send straight to one stream")
    s = add("note", cmd_note, "agent: tell another project's coordinator on this machine something")
    s.add_argument("project"); s.add_argument("words", nargs="*")
    s.add_argument("--wake", action="store_true", help="it must act before its next turn: wake it now")
    s = add("ask", cmd_ask, "agent: a decision for the user (--harm or --gate); without them it goes to the coordinator")
    s.add_argument("words", nargs="*"); s.add_argument("--default", required=True)
    s.add_argument("--harm", action="store_true", help="acting without an answer could hurt someone: wait for the user")
    s.add_argument("--gate", help="the user's own words that kept this decision for themselves")
    s = add("asks", cmd_asks, "open questions"); s.add_argument("project", nargs="?"); s.add_argument("--all", action="store_true")
    s = add("listen", cmd_listen, "print what the project says in chat")
    s.add_argument("project", nargs="?"); s.add_argument("--after", type=int); s.add_argument("--once", action="store_true")
    s.add_argument("--timeout", type=float, default=0); s.add_argument("--chat", help="a name for this chat: it keeps its own place")
    s = add("chatlog", cmd_chatlog, "the last chat lines"); s.add_argument("project", nargs="?"); s.add_argument("-n", type=int, default=30)
    s = add("stream", cmd_stream, "work streams: new, tell, ls, log, stop, resume, set")
    s.add_argument("op", choices=["new", "tell", "ls", "log", "stop", "resume", "set"]); s.add_argument("name", nargs="?")
    s.add_argument("goal", nargs="*"); s.add_argument("-p", "--project"); s.add_argument("--class", dest="klass", default="code")
    s.add_argument("--kind", choices=["work", "bench", "self"]); s.add_argument("--engine", choices=["claude", "codex", "tt"])
    s.add_argument("--model"); s.add_argument("--effort"); s.add_argument("--cwd"); s.add_argument("--worktree", action="store_true")
    s.add_argument("--base"); s.add_argument("--branch"); s.add_argument("-n", type=int, default=3); s.add_argument("--ordered")
    s.add_argument("--wake", action="store_true", help="tell: wake it now, unscreened")
    s = add("wait", cmd_wait, "agent: be woken by a check or a timer instead of polling")
    s.add_argument("--note"); s.add_argument("--cmd"); s.add_argument("--every", type=int, default=60)
    s.add_argument("--minutes", type=float); s.add_argument("--when", help="with --cmd: what its output must show, in words; a judge reads it")
    s = add("keep", cmd_keep, "agent: start a job that outlives this turn")
    s.add_argument("command"); s.add_argument("--log", default="/dev/null")
    s = add("cron", cmd_cron, "a crontab job in its own capped scope: ttp2 cron <name> \"<command>\"")
    s.add_argument("name"); s.add_argument("command")
    s = add("pr", cmd_pr, "watch a pull request for comments and check results")
    s.add_argument("op", choices=["watch", "unwatch"]); s.add_argument("url"); s.add_argument("--who"); s.add_argument("-p", "--project")
    s = add("item", cmd_item, "the work list: add, done, drop, reopen, ls")
    s.add_argument("op", choices=["add", "done", "drop", "reopen", "ls"]); s.add_argument("words", nargs="*")
    s.add_argument("--evidence"); s.add_argument("--who"); s.add_argument("--all", action="store_true"); s.add_argument("-p", "--project")
    s = add("watch", cmd_watch, "checks run on a period with no model; what they print wakes the coordinator or the stream --to")
    s.add_argument("op", choices=["add", "rm", "ls"]); s.add_argument("name", nargs="?"); s.add_argument("--every"); s.add_argument("--to")
    s.add_argument("-p", "--project"); s.add_argument("command", nargs=argparse.REMAINDER)
    s = add("status", cmd_status, "what runs, money, asks"); s.add_argument("project", nargs="?")
    s = add("report", cmd_report, "spend, deliveries and waste"); s.add_argument("project", nargs="?"); s.add_argument("--days", type=float, default=1)
    s = add("budget", cmd_budget, "the spend cap: show, set, raise")
    s.add_argument("op", nargs="?", default="show", choices=["show", "set", "raise", "share"]); s.add_argument("args", nargs="*")
    s.add_argument("--hours", type=float, default=0); s.add_argument("--why", default="")
    s = add("route", cmd_route, "which model does which class of work"); s.add_argument("klass", nargs="?")
    s = add("bench", cmd_bench, "record a benchmark result for routing")
    s.add_argument("op", choices=["record"]); s.add_argument("--class", dest="klass", required=True)
    s.add_argument("--engine", required=True); s.add_argument("--model", required=True); s.add_argument("--effort")
    s.add_argument("--pass", dest="passed", type=int, required=True); s.add_argument("--n", type=int, required=True)
    s.add_argument("--set", required=True); s.add_argument("--origin", default=""); s.add_argument("--reference-pass", type=float)
    s.add_argument("--notes"); s.add_argument("--secs", type=float, help="measured seconds per case")
    s = add("lock", cmd_lock, "hold a shared resource while a command runs")
    s.add_argument("--wait", type=int, default=3600); s.add_argument("--probe", action="store_true", help="exit 0 free, 75 held")
    s.add_argument("resource"); s.add_argument("command", nargs=argparse.REMAINDER)
    s = add("hold", cmd_hold, "machines nobody of ours touches: add <names> --why [--user | --for <borrower project>], ls, rm")
    s.add_argument("op", choices=["add", "rm", "ls"]); s.add_argument("names", nargs="*"); s.add_argument("--why"); s.add_argument("--for", dest="for_")
    s.add_argument("--user", action="store_true", help="placed on the user's word: only the user lifts it")
    s = add("secret", cmd_secret, "secrets: set (typed by the user), ls, run <name>=<ENV_VAR> -- <command>")
    s.add_argument("op", choices=["set", "ls", "run"]); s.add_argument("rest", nargs=argparse.REMAINDER)
    s = add("push", cmd_push, "git push, through the workstation when this machine has no GitHub login")
    s.add_argument("remote", nargs="?", default="origin"); s.add_argument("branch", nargs="?"); s.add_argument("--force", action="store_true")
    s = add("install", cmd_install, "install this copy here or on --host"); s.add_argument("--host")
    s = add("daemon", cmd_daemon, "run, install"); s.add_argument("op", choices=["run", "install"])
    s = add("gh-spool", relay.cmd_spool, argparse.SUPPRESS); s.add_argument("op", choices=["pull", "put", "budget"])
    a = p.parse_args(options_first(sub, argv))
    if a.cmd == "budget" and a.op != "show" and (len(a.args) != 1 + (a.op == "share") or (a.op == "raise" and not a.why)):
        die("usage: ttp2 budget set <usd> | raise <usd> --hours <n> --why <reason> | share <project> <fraction|off>")
    if WHO and ENV_PROJECT and (ran := store.agent_path(ENV_PROJECT, WHO).with_suffix(".ran")).parent.is_dir():
        open(ran, "a").write(a.fn.__name__[4:] + (f" {a.op}" if isinstance(getattr(a, "op", None), str) else "") + "\n")  # a fact for the judge
    if a.cmd == "lock" and a.command[:1] == ["--"]:
        a.command = a.command[1:]
    a.fn(a)


if __name__ == "__main__":
    main()
